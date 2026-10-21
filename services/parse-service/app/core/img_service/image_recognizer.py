import logging
from functools import partial
from typing import Any, Dict, List, Optional

from app.core.utils import config
from app.core.img_service import ocr_client
from app.core.img_service import vlm_client
from app.core.img_service import retry


logger = logging.getLogger(__name__)

"""单图双引擎识别编排。

链路：OCR（版面还原）→ VLM（语义描述）→ 合并为一个元素。

为什么合并成一个元素：
- 同一张图的内容天然属于一块，拆成多条容易被切片切散、检索时互相割裂；
- 下游（_parse_pdf 合并、主服务 file_parser 的元素遍历）都不需要区分引擎；
- metadata 里保留双引擎信息，需要时仍可拆开追溯。

设计取舍：OCR 是主、VLM 是补。OCR 的表格/版面更准，VLM 的语义描述是 OCR
拿不到的信息（"这张图在讲什么"），两者互补而非替代。
"""

# 合并后文本里的段落标记；下游若需按来源切分，可按这两个前缀过滤
OCR_SECTION_HEADER = '【OCR 识别】'
VLM_SECTION_HEADER = '【视觉模型识别】'


class EmptyImageRecognitionError(RuntimeError):
    """OCR 与 VLM 都没有产出可写入正文的内容。"""


def _merge_ocr_text(ocr_items: List[Dict[str, Any]]) -> str:
    """把 OCR 的多个块拼成一段文本，保持 ocr_client 返回的原顺序。"""
    parts: List[str] = []
    for item in ocr_items:
        text = str(item.get('text') or '').strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def _has_ocr_table_block(ocr_items: List[Dict[str, Any]]) -> bool:
    """OCR 是否返回过真正的 table 块。"""
    for item in ocr_items or []:
        if str(item.get('content_type') or '').lower() == 'table':
            return True
    return False


def _pick_content_type(ocr_items: List[Dict[str, Any]], vlm_result: Optional[Dict[str, Any]]) -> str:
    """按 OCR 优先、VLM 兜底的规则决定合并元素的 content_type。

    table 是强类型，必须由 OCR 提供 table 块后才允许输出。
    VLM 单独判定为 table 时，只把它当语义提示，不升级为正式 table：
    - OCR 有 image 块：降级为 image；
    - 否则降级为 text。

    这样可以避免“VLM 觉得像表格，但 OCR 没有表格结构”的结果进入 table
    collection，导致入库侧缺少 HTML 表格而被拒绝。
    """
    if _has_ocr_table_block(ocr_items):
        return 'table'

    if vlm_result:
        vlm_content_type = vlm_client.type_to_content_type(vlm_result)
        if vlm_content_type == 'table':
            for item in ocr_items or []:
                if str(item.get('content_type') or '').lower() == 'image':
                    logger.warning(
                        "VLM 判定为 table，但 OCR 未返回 table 块，"
                        "降级为 image"
                    )
                    return 'image'

            logger.warning(
                "VLM 判定为 table，但 OCR 未返回 table 块，"
                "降级为 text"
            )
            return 'text'

        return vlm_content_type

    # 没有 VLM 结果时，这里的内容只可能来自 OCR。
    # 原来直接返回 config.VLM_CONTENT_TYPE（默认 'image'），会把一段纯文字
    # 塞进图像库，文本检索永远命中不到，metadata 里却还写着 source='ocr+vlm'
    for item in ocr_items or []:
        if str(item.get('content_type') or '').lower() == 'image':
            return 'image'

    return 'text'

def merge(
    image_path: str,
    ocr_items: List[Dict[str, Any]],
    vlm_result: Optional[Dict[str, Any]],
    page: Optional[int] = None,
    vlm_attempted: bool = False,
    vlm_decision_reason: Optional[str] = None,
) -> List[Dict[str, Any]]:
    ocr_text = _merge_ocr_text(ocr_items)

    vlm_type = ''
    vlm_description = ''

    if vlm_result:
        vlm_type = str(vlm_result.get('type') or 'other').strip()
        vlm_description = str(vlm_result.get('description') or '').strip()

        if not vlm_description:
            raise RuntimeError(
                f"VLM 结果缺少 description，拒绝合并: image={image_path}, "
                f"type={vlm_type or 'unknown'}"
            )

    vlm_body = ''
    if vlm_description:
        if (
            config.IMG_MERGE_DESC_MAX_CHARS > 0
            and len(vlm_description) > config.IMG_MERGE_DESC_MAX_CHARS
        ):
            vlm_description = (
                vlm_description[:config.IMG_MERGE_DESC_MAX_CHARS] + '…'
            )

        vlm_body = f'说明：{vlm_description}'

    content_type = _pick_content_type(ocr_items, vlm_result)

    vlm_content_type = (
        vlm_client.type_to_content_type(vlm_result)
        if vlm_result
        else ''
    )
    content_type_downgraded_from = None
    if (
        vlm_content_type == 'table'
        and content_type != 'table'
        and not _has_ocr_table_block(ocr_items)
    ):
        content_type_downgraded_from = 'table'

    # 表格优先保留 OCR 的结构化 HTML/Markdown。
    # 其他图片优先使用 VLM 转写，其次使用 OCR，最后使用 VLM 描述。
    # if content_type == 'table':
    #     main_text = ocr_text or vlm_text or vlm_description
    # else:
    #     main_text = vlm_text or ocr_text or vlm_description
    source_parts: List[str] = []
    if ocr_text:
        source_parts.append('ocr')
    if vlm_description:
        source_parts.append('vlm')
    source = '+'.join(source_parts) if source_parts else 'none'

    if content_type == 'table':
        # 表格必须保留 OCR 的 HTML，VLM 结果继续放 metadata。
        main_text = ocr_text or vlm_body
    else:
        sections: List[str] = []
        if ocr_text:
            sections.append(f'{OCR_SECTION_HEADER}\n{ocr_text}')
        if vlm_body:
            sections.append(f'{VLM_SECTION_HEADER}\n{vlm_body}')
        main_text = '\n\n'.join(sections)

    # 记录这段正文到底来自哪个引擎：pdf_figures._dedup_and_cap 需要据此
    # 加正确的分段标题，否则 OCR 文本会被贴成【视觉模型识别】
    if ocr_text and vlm_body:
        text_section = 'mixed'
    elif vlm_body:
        text_section = 'vlm'
    elif ocr_text:
        text_section = 'ocr'
    else:
        text_section = 'vlm_description'

    main_text = main_text.strip()
    if not main_text:
        logger.info("OCR 与 VLM 均未产出可用正文: %s", image_path)
        return []

    vlm_attempted = bool(vlm_attempted or vlm_result)

    if vlm_result:
        vlm_result_status = 'success'
    elif vlm_attempted:
        vlm_result_status = 'no_result'
    else:
        vlm_result_status = 'not_run'
    
    metadata: Dict[str, Any] = {
        'image_origin': source,
        'ocr_block_count': len(ocr_items),
        'ocr_content_types': [
            item.get('content_type') for item in ocr_items
        ],
        'vlm_model': config.VLM_MODEL if vlm_result else None,
        'vlm_type': vlm_type or None,
        'vlm_attempted': vlm_attempted,
        'vlm_result_status': vlm_result_status,
        'vlm_decision_reason': vlm_decision_reason or None,
        'source': source,
        'text_section': text_section,
        'content_type_downgraded_from': content_type_downgraded_from,
        'content_type_downgrade_reason': (
            'vlm_table_without_ocr_table_block'
            if content_type_downgraded_from
            else None
        ),
    }

    if ocr_text:
        metadata['ocr_text'] = ocr_text


    if vlm_description:
        metadata['vlm_description'] = vlm_description

    # 保留图片定位信息
    for item in ocr_items:
        bbox = (item.get('metadata') or {}).get('bbox')
        if bbox:
            metadata['bbox'] = bbox
            break

    if page is not None:
        metadata['page'] = page

    return [{
        'text': main_text,
        'content_type': content_type,
        'metadata': metadata,
    }]

def recognize(
    image_path: str,
    page: Optional[int] = None,
    prompt: Optional[str] = None,
    ocr_items: Optional[List[Dict[str, Any]]] = None,
    vlm_enabled: Optional[bool] = None,
    vlm_decision_reason: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """单图双引擎识别：OCR 先跑，VLM 再跑，结果合并为一个元素。

    返回结构与 ocr_client.recognize / vlm_client.recognize 一致：[{text, content_type, metadata}]，
    但**只含一条**（两者都为空时为空列表）。

    Args:
        image_path: 本地图片路径
        page: 页码（PDF 渲染页传，图片文件不传）
        prompt: VLM 提示词覆盖
        ocr_items: 已知的 OCR 结果。传入即跳过 OCR 请求（PDF 页内小块用整页 OCR
                   的结果按 bbox 筛出来，避免对裁剪图重复识别）；
                   传 None 表示"未提供"，传空列表表示"已知区域内没有文字"
        vlm_enabled: 覆盖 config.VLM_ENABLED。None = 用配置值
    """
    if not image_path:
        return []


    if ocr_items is None:
        if config.OCR_ENABLED:
            try:
                ocr_items = ocr_client.recognize(image_path)
                logger.info(
                    "双引擎 OCR 完成: %s 块, 文件: %s",
                    len(ocr_items),
                    image_path,
                )
            except Exception as ex:
                logger.exception("双引擎 OCR 失败，拒绝当前文档: %s", image_path)
                raise RuntimeError(
                    f"图片 OCR 失败，拒绝解析: image={image_path}"
                ) from ex
        else:
            if config.STRICT_MEDIA_REQUIRED:
                raise RuntimeError(
                    f"OCR 未启用，但当前图片属于必需内容: image={image_path}"
                )
            logger.info("双引擎 OCR 未启用: %s", image_path)
            ocr_items = []
    else:
        logger.info(
            "双引擎 OCR 复用调用方结果: %s 块, 文件: %s",
            len(ocr_items),
            image_path,
        )

    # 2. VLM：语义描述。vlm_enabled 允许调用方按需关掉（如印章块、文字已够多的块）
    run_vlm = config.VLM_ENABLED if vlm_enabled is None else bool(vlm_enabled)
    vlm_attempted = False
    vlm_result: Optional[Dict[str, Any]] = None

    if run_vlm:
        vlm_attempted = True
        try:
            if config.VLM_AS_OCR_CONTEXT and ocr_items:
                prompt = vlm_client.build_prompt_with_ocr(
                    _merge_ocr_text(ocr_items),
                    prompt,
                )
            vlm_result = vlm_client.describe_image(image_path, prompt=prompt)
            if not vlm_result or not str(vlm_result.get('description') or '').strip():
                raise RuntimeError("VLM 未返回有效 description")
            logger.info(
                "双引擎 VLM 完成: type=%s, 文件: %s",
                vlm_result.get('type') or 'none',
                image_path,
            )
        except Exception as ex:
            logger.exception("双引擎 VLM 失败: %s", image_path)
            if config.STRICT_MEDIA_REQUIRED or config.VLM_FAIL_FAST:
                raise RuntimeError(
                    f"图片 VLM 失败，拒绝解析: image={image_path}"
                ) from ex
            logger.warning("VLM 失败，保留 OCR 结果: %s", image_path)
            vlm_result = None
    else:
        if vlm_enabled is None and config.STRICT_MEDIA_REQUIRED:
            raise RuntimeError(
                f"VLM 未启用，但当前图片属于必需内容: image={image_path}"
            )
        logger.info(
            "双引擎 VLM 本次跳过: %s, reason=%s",
            image_path,
            vlm_decision_reason or "caller_disabled",
        )

    merged = merge(
        image_path, ocr_items, vlm_result,
        page=page, vlm_attempted=vlm_attempted, vlm_decision_reason=vlm_decision_reason,
    )


    return merged


def recognize_with_retry(
    image_path: str,
    page: Optional[int] = None,
    prompt: Optional[str] = None,
    ocr_items: Optional[List[Dict[str, Any]]] = None,
    vlm_enabled: Optional[bool] = None,
    vlm_decision_reason: Optional[str] = None,
    source_type: str = 'image',
    source_ref: str = '',
) -> List[Dict[str, Any]]:
    """带外层重试的单图识别：空结果与异常都算一次失败尝试。

    OCR / VLM 各自的内层重试不变；这里再包一层是为了满足“识别为空
    也重试，重试耗尽后由调用方回滚本次新建的 MinIO 对象”。
    """
    return retry.call_with_retry(
        partial(
            _recognize_with_empty_check,
            image_path,
            page,
            prompt,
            ocr_items,
            vlm_enabled,
            vlm_decision_reason,
        ),
        stage="recognize",
        max_attempts=config.IMAGE_RECOGNIZE_MAX_ATTEMPTS,
        delay_seconds=config.IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS,
        backoff=config.IMAGE_RECOGNIZE_RETRY_BACKOFF,
        should_retry=_always_retry,
        source_type=source_type,
        source_ref=source_ref,
    )


def _always_retry(_ex: BaseException) -> bool:
    """识别外层重试：空结果与各类异常都进入下一次尝试。"""
    return True


def _recognize_with_empty_check(
    image_path: str,
    page: Optional[int] = None,
    prompt: Optional[str] = None,
    ocr_items: Optional[List[Dict[str, Any]]] = None,
    vlm_enabled: Optional[bool] = None,
    vlm_decision_reason: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """识别一次；空结果转成异常，供外层重试统一处理。"""
    result = recognize(
        image_path=image_path,
        page=page,
        prompt=prompt,
        ocr_items=ocr_items,
        vlm_enabled=vlm_enabled,
        vlm_decision_reason=vlm_decision_reason,
    )
    if not result:
        raise EmptyImageRecognitionError(
            f"图片 OCR/VLM 未产出内容: image={image_path}"
        )
    return result
__all__ = [
    'recognize',
    'recognize_with_retry',
    'merge',
    'OCR_SECTION_HEADER',
    'VLM_SECTION_HEADER',
    'EmptyImageRecognitionError',
]
