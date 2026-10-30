import html
import logging
import os
import re
import tempfile
from functools import partial
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from app.core.img_service import image_recognizer, image_uploader
from app.core.heartbeat import advance_progress
from app.core.img_service.image_uploader import ImageDeleteError
from app.core.img_service import ocr_client
from app.core.img_service import vlm_client
from app.core.utils import config
from app.core.img_service import retry

logger = logging.getLogger(__name__)


def _always_retry_pdf(_ex: BaseException) -> bool:
    """PDF 图片区域识别外层重试：异常与空结果都重试。"""
    return True

def _region_score_sort_key(region: Dict[str, Any]) -> float:
    """按区域置信度排序。"""

    return float(region.get('score') or 0.0)


def _region_reading_order_sort_key(region: Dict[str, Any]) -> tuple:
    """按区域 bbox 的纵向、横向位置排序。"""

    bbox = region.get('bbox') or [0.0, 0.0, 0.0, 0.0]
    return (bbox[1], bbox[0])


# --------------------------------------------------------------------------
# PDF 文字层表格（pdfplumber）
# --------------------------------------------------------------------------

LINE_TABLE_SETTINGS: Dict[str, Any] = {
    "vertical_strategy": "lines",
    "horizontal_strategy": "lines",
    "snap_tolerance": 3,
    "join_tolerance": 3,
    "intersection_tolerance": 5,
    "edge_min_length": 3,
}

TEXT_TABLE_SETTINGS: Dict[str, Any] = {
    "vertical_strategy": "text",
    "horizontal_strategy": "text",
    "min_words_vertical": 2,
    "min_words_horizontal": 1,
    "text_tolerance": 3,
    "intersection_tolerance": 5,
}

# 页级 VLM 的提示词
# 为什么两份：OCR 拿到文字时，VLM 应该只补语义（重复转写会与 OCR 文字重复，
# 还会挤占 PDF_PAGE_VLM_MAX_CHARS 的预算）；OCR 什么都没拿到时，
# 整页文字只能靠 VLM，必须让它转写。
PAGE_PROMPT_WITH_TEXT = (
    '这是文档扫描页。请用不超过 150 字概括这一页讲的是什么，直接给出概括。'
)

PAGE_PROMPT_NO_TEXT = (
    '这是一页文档的整页图像。请用不超过 150 字说明这一页是什么文档、'
    '包含哪些关键信息（标题、表格字段、人名、日期、金额等），直接给出说明。\n'
    '只描述图中真实存在的内容，不要编造；无法辨认的部分写成「[无法辨认]」。'
)

# 没有整页框时，页级元素的 metadata.page_label 用这个
PAGE_LEVEL_LABEL = 'page'


# --------------------------------------------------------------------------
# 页内小块图片

"""PDF 页面内图片区域的双引擎识别与回插。

两条链路：
    recognize_figures     → 页内**小块**图片：裁剪 → OCR + VLM 合并成一块
    recognize_page_level  → **整页**扫描页：只跑 VLM，产出独立的"整页语义"一条

为什么两者要分开（不能把整页也合并成一块）：
1. 一页扫描件里有标题、正文、表格，合并成一条会把段落结构压掉；
2. 下游 TextTruncator 硬截断到 1200 字符
   （reemoon-ai-sys/app/ai/ingest/text_cleaner.py:8），
   合并块的顺序是"OCR 段在前、VLM 段在后"，一页 OCR 文字轻松超过 1200，
   VLM 段会被整段砍掉 —— 花了两次推理，结果一个字都进不了库；
3. 下游"一条元素 = 一个切片"，合并会让整页只剩一个切片。

小块图片可以合并，是因为那块本身就是一个语义单元、文字量小（几十到几百字），
不受上面三条影响。

坐标说明：layout_det_res 的 bbox 与 result.width/height 是同一像素空间
（实测页面级表格框为 0,0,577,807，而 width=577, height=807），
而裁剪的原料是我们自己渲染出来的原图，两者在
OCR_MAX_SIDE 触发缩放或服务端内部缩放时尺寸不一致，所以要按比例换算。
"""
# --------------------------------------------------------------------------

def decide_figure_vlm(page_vlm_done: bool) -> bool:
    """本页的块级 VLM 是否允许运行。

    PDF_FIGURE_VLM_MODE:
        always = 照旧，每块都跑（同一页会被描述两次，慢）
        auto   = 页级 VLM 已经跑过就不再跑块级（默认）
        never  = 从不跑，小图块只做 OCR

    为什么默认 auto：页级 VLM 与块级 VLM 都在描述同一页的语义，1 个整页摘要
    + N 个块描述内容高度重叠，代价却是 1+N 次推理。
    """
    mode = str(config.PDF_FIGURE_VLM_MODE or '').strip().lower()
    if mode == 'never':
        return False
    if mode == 'auto':
        return not page_vlm_done
    return True

def recognize_figures(
    page_image_path: str,
    page_result: Dict[str, Any],
    items: List[Dict[str, Any]],
    page: int,
    allow_vlm: bool = True,
    extra_regions: Optional[List[Dict[str, Any]]] = None,
    dedup_against_page: bool = True,
    force_vlm: bool = False,
    image_queue=None,
) -> List[Dict[str, Any]]:
    """识别一页里的小块图片区域，返回合并后的元素列表（未插回）。

    Args:
        page_image_path: 该页渲染出来的原图（PNG）路径 —— 裁剪的原料
        page_result: ocr_client.recognize_page 的返回（提供版面框与坐标系尺寸）
        items: 该页已有的 OCR 文字元素（用于表格去重与文本去重）
        page: 页码（1 基）

    Returns:
        图片区域元素列表（按纵向顺序）；任何失败返回空列表，绝不抛异常
    """
    if not config.PDF_FIGURE_ENABLED:
        return []

    ocr_w = int(page_result.get('width') or 0)
    ocr_h = int(page_result.get('height') or 0)
    if ocr_w <= 0 or ocr_h <= 0:
        logger.warning('OCR 未返回坐标系尺寸，跳过图片区域: page=%s', page)
        return []

    regions = list(page_result.get('figure_regions') or [])
    regions.extend(
        _normalize_pdf_regions(extra_regions, ocr_w, ocr_h)
    )
    if not regions:
        return []

    # PDF 原生 Figure 的 score 固定为 1.0，先参与列表，后面 _dedup_overlapping 会保留它。
    regions.sort(
        key=_region_score_sort_key,
        reverse=True,
    )

    selected = _select_regions(regions, items, ocr_w, ocr_h)

    ocr_w = int(page_result.get('width') or 0)
    ocr_h = int(page_result.get('height') or 0)
    if ocr_w <= 0 or ocr_h <= 0:
        # 没有坐标系尺寸就无法换算 bbox，宁可跳过也不能瞎裁
        logger.warning('OCR 未返回坐标系尺寸，跳过图片区域: page=%s', page)
        return []

    selected = _select_regions(regions, items, ocr_w, ocr_h)
    if not selected:
        logger.info('第 %s 页没有通过筛选的图片区域（原始 %s 个）', page, len(regions))
        return []

    src_size = _image_size(page_image_path)
    if not src_size:
        return []

    # 渲染图 / OCR 坐标系的比例。通常都是 1，但 OCR_MAX_SIDE 触发缩放或服务端
    # 内部缩放时会明显不同，必须算
    scale_x = src_size[0] / float(ocr_w)
    scale_y = src_size[1] / float(ocr_h)
    logger.info(
        '第 %s 页图片区域: %s 个待处理, 渲染图 %sx%s, OCR 坐标系 %sx%s, 比例 %.3f/%.3f',
        page, len(selected), src_size[0], src_size[1], ocr_w, ocr_h, scale_x, scale_y,
    )

    # 整页文本，用于闸三「裁剪块的 OCR 段是否已被页级 OCR 收录」
    page_text = ''
    if dedup_against_page:
        page_text = ocr_client.normalize_for_match(
            '\n'.join(str(it.get('text') or '') for it in items)
        )

    figure_items: List[Dict[str, Any]] = []
    for region in selected:
        if image_queue is not None:
            placeholder_items = _submit_region_to_queue(
                image_queue=image_queue,
                page_image_path=page_image_path,
                region=region,
                page=page,
                items=items,
                allow_vlm=allow_vlm,
                force_vlm=force_vlm,
                page_text=page_text,
                scale_x=scale_x,
                scale_y=scale_y,
            )
            figure_items.extend(placeholder_items)
            continue

        crop_path = _crop_region(page_image_path, region['bbox'], scale_x, scale_y)
        if not crop_path:
            continue

        merged = None
        prepared = None
        upload_meta: Dict[str, Any] = {}
        source_ref = f"page:{page};bbox:{region['bbox']}"
        upload_first = bool(config.PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE)

        # 与 _recognize_crop 保持一致：优先复用整页 OCR，按需决定是否跑 VLM。
        known_items: Optional[List[Dict[str, Any]]] = None
        if config.PDF_FIGURE_REUSE_PAGE_OCR and items is not None:
            region_bbox = region.get('bbox')
            if _valid_bbox(region_bbox):
                known_items = _collect_region_items(
                    items, [float(v) for v in region_bbox]
                )
        vlm_on, vlm_reason = _figure_vlm_decision(
            str(region.get('label') or '').strip().lower(),
            known_items,
            allow_vlm,
            force_vlm=_is_force_vlm_region(region, force_vlm),
        )

        try:
            if upload_first:
                upload_meta = image_uploader.upload_local_image(
                    image_path=crop_path,
                    source_type="pdf_figure",
                    source_ref=source_ref,
                    filename=(
                        f"pdf_p{page}_figure"
                        f"{Path(crop_path).suffix or '.png'}"
                    ),
                    page=page,
                    bbox=[float(v) for v in region['bbox']],
                )

            try:
                merged = retry.call_with_retry(
                    partial(
                        _recognize_figure_once,
                        crop_path,
                        page,
                        known_items,
                        vlm_on,
                        vlm_reason,
                    ),
                    stage="recognize",
                    max_attempts=(
                        config.IMAGE_RECOGNIZE_MAX_ATTEMPTS
                    ),
                    delay_seconds=(
                        config.IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS
                    ),
                    backoff=config.IMAGE_RECOGNIZE_RETRY_BACKOFF,
                    should_retry=_always_retry_pdf,
                    source_type="pdf_figure",
                    source_ref=source_ref,
                )
            except Exception as ex:
                if upload_first:
                    _rollback_figure_upload(
                        upload_meta,
                        source_ref=source_ref,
                        page=page,
                        region=region,
                        recognize_error=ex,
                    )
                retry.record_failure(
                    "figure",
                    ex,
                    source_type="pdf_figure",
                    source_ref=source_ref,
                )
                raise RuntimeError(
                    f"PDF 图片区域识别失败，终止解析: "
                    f"page={page}, bbox={region.get('bbox')}"
                ) from ex

            if not merged:
                recognize_error = RuntimeError(
                    f"PDF 图片区域未产出内容: page={page}, "
                    f"bbox={region['bbox']}"
                )
                if upload_first:
                    _rollback_figure_upload(
                        upload_meta,
                        source_ref=source_ref,
                        page=page,
                        region=region,
                        recognize_error=recognize_error,
                    )
                raise RuntimeError(
                    f"PDF 图片区域未产出内容，终止解析: "
                    f"page={page}, bbox={region['bbox']}"
                ) from recognize_error

            prepared = _dedup_and_cap(merged, page_text)
            if not prepared:
                recognize_error = RuntimeError(
                    f"PDF 图片区域内容为空: page={page}, "
                    f"bbox={region['bbox']}"
                )
                if upload_first:
                    _rollback_figure_upload(
                        upload_meta,
                        source_ref=source_ref,
                        page=page,
                        region=region,
                        recognize_error=recognize_error,
                    )
                raise RuntimeError(
                    f"PDF 图片区域内容为空，终止解析: "
                    f"page={page}, bbox={region['bbox']}"
                ) from recognize_error

            if not upload_first:
                upload_meta = image_uploader.upload_local_image(
                    image_path=crop_path,
                    source_type="pdf_figure",
                    source_ref=source_ref,
                    filename=(
                        f"pdf_p{page}_figure"
                        f"{Path(crop_path).suffix or '.png'}"
                    ),
                    page=page,
                    bbox=[float(v) for v in region['bbox']],
                )
        finally:
            _remove(crop_path)

        if not prepared:
            continue

        prepared['metadata'].update({
            'page': page,
            'image_origin': 'pdf_figure',
            'figure_label': region['label'],
            'figure_score': region['score'],
            'figure_bbox': region['bbox'],
            'bbox': region['bbox'],
            **image_uploader.public_image_upload_meta(upload_meta),
        })
        figure_items.append(prepared)
        advance_progress("pdf_figure", current=page, unit="figure")
        logger.info(
            '图片区域完成: page=%s, label=%s, content_type=%s, text_len=%s',
            page, region['label'], prepared.get('content_type'), len(prepared['text']),
        )

    return figure_items


# --------------------------------------------------------------------------
# 扫描页整页 VLM
# --------------------------------------------------------------------------

def recognize_page_level(
    page_image_path: str,
    page_result: Dict[str, Any],
    items: List[Dict[str, Any]],
    page: int,
) -> List[Dict[str, Any]]:
    """扫描页整页语义识别：只跑 VLM，产出一条独立的"整页语义"元素。

    ⚠️ 凡是进了 _ocr_pdf_pages 的页都是"没有文字层"的扫描页，
    所以这里**不需要判断这一页要不要跑 VLM**，只要开关开着就跑。

    Args:
        page_image_path: 该页渲染出来的原图（PNG）路径
        page_result: ocr_client.recognize_page 的返回（提供坐标系尺寸与版面框）
        items: 该页已有的 OCR 文字元素（决定要不要让 VLM 转写）
        page: 页码（1 基）

    Returns:
        0 条或 1 条元素的列表；任何失败返回空列表，绝不抛异常
    """
    if not config.PDF_PAGE_VLM_ENABLED:
        return []

    mode = str(config.PDF_PAGE_VLM_MODE or '').strip().lower()
    if mode not in ('element', 'merge'):
        logger.info('页级 VLM 未开启（mode=%s），跳过: page=%s', mode, page)
        return []

    if not page_image_path or not os.path.exists(page_image_path):
        logger.error('渲染页不存在，跳过页级 VLM: page=%s, path=%s', page, page_image_path)
        return []

    # 整页框：只用于定位与日志。纵坐标 0，回插时落在该页最前。
    # 坐标系与 layout_det_res 一致（见模块 docstring）
    width = int(page_result.get('width') or 0)
    height = int(page_result.get('height') or 0)
    page_box = [0.0, 0.0, float(width), float(height)] if width > 0 and height > 0 else None

    # 版面框只用于标记与排查：能看出"整页就是一张图"还是"版面被切成若干块"。
    # 注意它**不**决定要不要跑 VLM
    cover = select_page_level_region(
        page_result.get('figure_regions') or [], width, height
    )
    label = cover.get('label') if cover else PAGE_LEVEL_LABEL

    # OCR 是否拿到文字，决定提示词与是否保留转写
    has_ocr_text = any(str(it.get('text') or '').strip() for it in items)
    ocr_chars = sum(len(str(it.get('text') or '').strip()) for it in items)
    if (
        config.PDF_PAGE_VLM_MIN_OCR_CHARS > 0
        and ocr_chars >= config.PDF_PAGE_VLM_MIN_OCR_CHARS
        and not config.PDF_PAGE_VLM_PROMPT
    ):
        logger.info(
            '第 %s 页 OCR 文字 %s 字（阈值 %s），VLM 无补充价值，跳过页级 VLM',
            page, ocr_chars, config.PDF_PAGE_VLM_MIN_OCR_CHARS,
        )
        return []

    prompt = config.PDF_PAGE_VLM_PROMPT or (
        PAGE_PROMPT_WITH_TEXT if has_ocr_text else PAGE_PROMPT_NO_TEXT
    )

    # 可选：把整页 OCR 文字作为上下文（默认关，见 config 注释）
    if config.PDF_PAGE_VLM_AS_OCR_CONTEXT and has_ocr_text:
        ocr_text = '\n'.join(str(it.get('text') or '') for it in items)
        prompt = _with_ocr_context(ocr_text, prompt)

    if mode == 'merge':
        # 兼容模式：整页 OCR + VLM 合并成一块（旧 IMG_MERGE_FOR_PDF_PAGES 的行为）。
        merged = image_recognizer.recognize(page_image_path, page=page, prompt=prompt)
        if not merged:
            return []
        element = merged[0]
        element.setdefault('metadata', {})
        element['metadata'].update({
            'page': page,
            'image_origin': 'pdf_page_merge',
            'page_label': label,
            'vlm_model': config.VLM_MODEL,
            'source': 'page_merge',
        })
        if page_box:
            element['metadata']['bbox'] = page_box
        logger.info('页级 VLM(merge) 完成: page=%s, text_len=%s',
                    page, len(element.get('text') or ''))
        return [element]



    result = vlm_client.describe_image(page_image_path, prompt=prompt)
    if not result:
        logger.warning('页级 VLM 未产出内容: page=%s', page)
        return []

    element = build_page_vlm_element(
        result, page=page, page_box=page_box, label=label, has_ocr_text=has_ocr_text,
    )
    if not element:
        return []

    logger.info(
        '页级 VLM 完成: page=%s, label=%s, type=%s, text_len=%s, ocr_has_text=%s',
        page, label, result.get('type'), len(element['text']), has_ocr_text,
    )
    return [element]


def _with_ocr_context(ocr_text: str, base_prompt: str) -> str:
    """把整页 OCR 文本作为上下文拼到提示词后面。

    不用 vlm_client.build_prompt_with_ocr：那个模板的话术是给"小块图片"设计的
    （"你在补充 OCR 漏掉的内容"），对整页场景不贴切；这里只做拼接与截断。
    """
    text = str(ocr_text or '').strip()
    limit = max(0, config.PDF_PAGE_VLM_MAX_CHARS) * 2
    if limit and len(text) > limit:
        text = text[:limit]
    if not text:
        return base_prompt
    return (
        f'{base_prompt}\n\n'
        '下面是 OCR 从同一页提取的文字，供你判断内容范围（不要重复输出）：\n'
        f'--- OCR 结果开始 ---\n{text}\n--- OCR 结果结束 ---'
    )


def select_page_level_region(
    regions: List[Dict[str, Any]],
    width: int,
    height: int,
) -> Optional[Dict[str, Any]]:
    """挑出"覆盖整页"的版面框；没有则返回 None。

    只用于日志与标记（这一页是"整页一张图"还是"版面被切成若干块"），
    **不用来决定是否跑页级 VLM**。

    判定：面积占页面比例 >= PDF_FIGURE_MAX_AREA_RATIO，多个则取面积最大者。
    与 recognize_figures 里"整页大框不作为小块图块"用的是同一个阈值。
    """
    if width <= 0 or height <= 0:
        return None

    page_area = float(width) * float(height)
    best: Optional[Dict[str, Any]] = None
    best_area = 0.0

    for region in regions or []:
        bbox = region.get('bbox')
        if not _valid_bbox(bbox):
            continue
        area = _area([float(v) for v in bbox])
        if area <= 0:
            continue
        if area / page_area >= config.PDF_FIGURE_MAX_AREA_RATIO and area > best_area:
            best = region
            best_area = area

    return best


def build_page_vlm_element(
    result: Dict[str, Any],
    page: int,
    page_box: Optional[List[float]],
    label: str,
    has_ocr_text: bool,
) -> Optional[Dict[str, Any]]:
    """把 VLM 结果组装成一条独立的整页语义元素。

    组装格式与 image_recognizer.merge 的 VLM 段保持一致（类型／描述／转写），
    下游看到的分段标题是同一套，排查时不用区分来源。

    区别只有一处：**转写字段只在 OCR 没拿到文字时才保留**。
    页级 OCR 已经把整页文字收进各条元素了，VLM 再转写一份就是整页重复。
    """
    lines: List[str] = []

    vlm_type = str(result.get('type') or '').strip()
    description = str(result.get('description') or '').strip()
    
    if not description:
        raise RuntimeError("页级 VLM 缺少 description，拒绝生成成功结果")
    
    if vlm_type:
        lines.append(f'类型：{vlm_type}')
    
    if config.IMG_MERGE_DESC_MAX_CHARS > 0 and len(description) > config.IMG_MERGE_DESC_MAX_CHARS:
        description = description[:config.IMG_MERGE_DESC_MAX_CHARS] + '…'
    lines.append(f'描述：{description}')
    if not lines:
        return None

    text = _cap(
        f'{image_recognizer.VLM_SECTION_HEADER}\n' + '\n'.join(lines),
        config.PDF_PAGE_VLM_MAX_CHARS,
    )
    if not text:
        return None

    metadata: Dict[str, Any] = {
        'page': page,
        # 与页级 OCR 的 pdf_page_render、小块图片的 pdf_figure 区分开
        'image_origin': 'pdf_page_vlm',
        'page_label': label,
        'vlm_model': config.VLM_MODEL,
        'vlm_type': vlm_type or None,
        'vlm_raw': result.get('raw'),
        'source': 'page_vlm',
        # 转写是否被保留，便于排查"为什么这条没有转写"
        'vlm_text_ignored': True,
    }
    if page_box:
        # 必须写 bbox：interleave 靠 metadata.bbox 的纵坐标决定插入位置
        metadata['bbox'] = page_box

    return {
        'text': text,
        'content_type': config.PDF_PAGE_VLM_CONTENT_TYPE,
        'metadata': metadata,
    }


# --------------------------------------------------------------------------
# 回插
# --------------------------------------------------------------------------

def interleave(
    items: List[Dict[str, Any]],
    figure_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """把图片块按纵向位置插回元素序列。

    规则：插到「第一个 bbox 上边比它更靠下」的元素之前；都比它靠上则追加到页末。
    页级语义元素的 bbox 覆盖整页（纵坐标 0），所以会落在该页最前。

    为什么只按纵坐标：这些文档是单栏公文/制度文件，纵坐标足以决定阅读顺序。
    ⚠️ 多栏排版下纵坐标不足以确定顺序，可能出现插入位置偏移；此时
    图片块至少不会丢，只是可能排在同栏别的段落之间。

    Args:
        items: 该页已有的元素（OCR 文字元素）
        figure_items: recognize_figures / recognize_page_level 的返回

    Returns:
        新列表（不原地改 items）
    """
    if not figure_items:
        return items

    result: List[Dict[str, Any]] = list(items)
    for figure in figure_items:
        figure_top = _bbox_top(figure)
        insert_at = len(result)
        if figure_top is not None:
            for idx, item in enumerate(result):
                item_top = _bbox_top(item)
                if item_top is not None and item_top > figure_top:
                    insert_at = idx
                    break
        result.insert(insert_at, figure)

    return result


# --------------------------------------------------------------------------
# 区域筛选（三道闸）
# --------------------------------------------------------------------------

def _normalize_pdf_regions(
    regions: Optional[List[Dict[str, Any]]],
    width: int,
    height: int,
) -> List[Dict[str, Any]]:
    """把 PDF Figure 的 bbox_norm 转成 OCR 返回图的像素坐标。"""
    out: List[Dict[str, Any]] = []
    for region in regions or []:
        item = dict(region)
        norm = item.get('bbox_norm')
        if (
            not isinstance(norm, (list, tuple))
            or len(norm) != 4
        ):
            continue

        try:
            x0, y0, x1, y1 = (float(v) for v in norm)
        except (TypeError, ValueError):
            continue

        bbox = [
            x0 * width,
            y0 * height,
            x1 * width,
            y1 * height,
        ]
        if not _valid_bbox(bbox):
            continue

        item['bbox'] = bbox
        item.setdefault('label', 'pdf_image')
        item.setdefault('score', 1.0)
        item.setdefault('source', 'pdf_image')
        item.setdefault('force', True)
        out.append(item)

    return out

def _select_regions(
    regions: List[Dict[str, Any]],
    items: List[Dict[str, Any]],
    width: int,
    height: int,
) -> List[Dict[str, Any]]:
    """从版面框里筛出真正要处理的小块图片区域。

    依次过滤：坐标非法 → 尺寸过小 → 面积过小 → 覆盖整页
    → 与表格重叠 → 互相重叠去重 → 单页数量上限。
    最后按纵向排序，方便调用方回插。
    """
    page_area = float(width) * float(height)

    # 表格块 bbox：来自 parsing_res_list 的 block_bbox
    # （经 _parse_structured_blocks 写进 metadata.bbox），用于闸二
    table_boxes: List[List[float]] = []
    for item in items:
        if item.get('content_type') != 'table':
            continue
        bbox = (item.get('metadata') or {}).get('bbox')
        if _valid_bbox(bbox):
            table_boxes.append([float(v) for v in bbox])

    skip_labels = {
        part.strip().lower()
        for part in str(config.PDF_FIGURE_SKIP_LABELS or '').split(',')
        if part.strip()
    }

    picked: List[Dict[str, Any]] = []
    for region in regions:
        if str(region.get('label') or '').strip().lower() in skip_labels:
            logger.info('区域按配置跳过（不产元素）: label=%s', region.get('label'))
            continue
        bbox = region.get('bbox')
        if not _valid_bbox(bbox):
            continue
        bbox = [float(v) for v in bbox]
        box_w = bbox[2] - bbox[0]
        box_h = bbox[3] - bbox[1]

        if box_w < config.PDF_FIGURE_MIN_PX or box_h < config.PDF_FIGURE_MIN_PX:
            logger.info('区域过小丢弃: label=%s, %sx%s', region.get('label'), box_w, box_h)
            continue

        area_ratio = (box_w * box_h) / page_area if page_area > 0 else 0.0
        if area_ratio < config.PDF_FIGURE_MIN_AREA_RATIO:
            logger.info('区域面积过小丢弃: label=%s, ratio=%.4f', region.get('label'), area_ratio)
            continue

        # 覆盖整页（扫描件）：交给页级路径（recognize_page_level）处理，
        # 这里再处理一遍会导致同一页内容成对重复
        trusted_pdf_figure = (
            bool(region.get('force'))
            or str(region.get('source') or '').strip().lower() == 'pdf_image'
        )
        if area_ratio >= config.PDF_FIGURE_MAX_AREA_RATIO and not trusted_pdf_figure:
            logger.info(
                '区域覆盖整页 %.0f%%，按页面路径处理，不作为图片区域: label=%s',
                area_ratio * 100,
                region.get('label'),
            )
            continue

        # 闸二：与表格框重叠。表格已由 parsing_res_list 的 table 块处理（含 pred_html），
        # 再当图片处理一遍就是重复。
        # 刻意用 IoU 而不是"包含判定"：实测样本里有 coordinate=0,0,577,807 的
        # 整页表格框，用包含判定会把所有图片区域都误杀
        overlapped = [
            tb for tb in table_boxes
            if _iou(bbox, tb) >= config.PDF_FIGURE_TABLE_IOU
        ]
        if overlapped and not trusted_pdf_figure:
            logger.info(
                '区域与表格重叠(%.2f)，丢弃: label=%s, bbox=%s',
                max(_iou(bbox, tb) for tb in overlapped),
                region.get('label'),
                bbox,
            )
            continue
        if overlapped and trusted_pdf_figure:
            logger.info(
                'PDF 原生 Figure 与 OCR 页框重叠，保留图片区域: label=%s, bbox=%s',
                region.get('label'),
                bbox,
            )

        region = dict(region)
        region['bbox'] = bbox
        picked.append(region)

    picked = _dedup_overlapping(picked)


    # 回插要按阅读顺序（纵向、再横向），不是置信度顺序
    picked.sort(key=_region_reading_order_sort_key)
    return picked


def _dedup_overlapping(regions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一区域被版面模型重复框出时（如 figure 与 chart 各一框），保留 score 高的。

    输入需已按 score 降序，这样"先到先得"就等于"保留最高分"。
    """
    kept: List[Dict[str, Any]] = []
    for region in regions:
        if any(_iou(region['bbox'], k['bbox']) >= config.PDF_FIGURE_DEDUP_IOU for k in kept):
            logger.info('区域重复(与已保留框高度重叠)，丢弃: label=%s', region.get('label'))
            continue
        kept.append(region)
    return kept



# 区域取文（复用整页 OCR）
def _collect_region_items(
    page_items: List[Dict[str, Any]],
    bbox: List[float],
) -> List[Dict[str, Any]]:
    """从整页 OCR 的文字元素里，挑出落在 bbox 内的那些（保持原顺序）。

    为什么直接按坐标筛、不再对裁剪图 OCR 一次：
    1. 整页 OCR（ocr_client.recognize_page）与版面框用的是同一套坐标系，
       区域内的文字本来就在返回值里；
    2. 裁剪块再 OCR 一次，结果会因断行、标点差异与整页 OCR 不同，
       随后被闸三（PDF_FIGURE_DEDUP_RATIO）判为"已被整页覆盖"并清空 ——
       等于白跑一次请求。

    判定用"中心点是否落在区域内"而不是 IoU：
    OCR 行框与版面框边界经常不齐，且两者尺寸差异大，用 IoU 会把整行文字漏掉。
    """
    hit: List[Dict[str, Any]] = []
    x0, y0, x1, y1 = (float(v) for v in bbox)
    for item in page_items or []:
        item_box = (item.get('metadata') or {}).get('bbox')
        if not _valid_bbox(item_box):
            continue
        box = [float(v) for v in item_box]
        cx = (box[0] + box[2]) / 2.0
        cy = (box[1] + box[3]) / 2.0
        if x0 <= cx <= x1 and y0 <= cy <= y1:
            hit.append(item)
    return hit


def _parse_label_set(value: Any) -> set:
    """把逗号分隔的标签配置解析为小写集合。"""
    return {
        part.strip().lower()
        for part in str(value or '').split(',')
        if part.strip()
    }


def _is_force_vlm_region(
    region: Dict[str, Any],
    force_vlm_enabled: bool,
) -> bool:
    """判断该区域是否应绕过 OCR 字数闸门并强制运行 VLM。"""
    if not force_vlm_enabled:
        return False

    label = str(region.get('label') or '').strip().lower()
    force_labels = _parse_label_set(config.PDF_FIGURE_VLM_FORCE_LABELS)
    return bool(region.get('force')) or label in force_labels


def _figure_vlm_decision(
    label: str,
    known_items: Optional[List[Dict[str, Any]]],
    allow_vlm: bool,
    force_vlm: bool = False,
) -> Tuple[bool, str]:
    """返回是否运行 VLM，以及决策原因。"""
    label = str(label or '').strip().lower()

    if not config.VLM_ENABLED:
        return False, 'vlm_disabled'

    if not allow_vlm:
        return False, 'page_vlm_already_done'

    if force_vlm:
        return True, 'force_vlm_label'

    if label in _parse_label_set(config.PDF_FIGURE_SKIP_VLM_LABELS):
        return False, 'skip_vlm_label'

    if config.PDF_FIGURE_VLM_MIN_OCR_CHARS > 0 and known_items:
        chars = sum(
            len(str(item.get('text') or '').strip())
            for item in known_items
        )
        if chars >= config.PDF_FIGURE_VLM_MIN_OCR_CHARS:
            return False, 'ocr_chars_gte_threshold'

    return True, 'auto_vlm'


def _should_run_figure_vlm(
    label: str,
    known_items: Optional[List[Dict[str, Any]]],
    allow_vlm: bool,
    force_vlm: bool = False,
) -> bool:
    """兼容原调用：只返回是否运行 VLM。"""
    return _figure_vlm_decision(
        label,
        known_items,
        allow_vlm,
        force_vlm=force_vlm,
    )[0]


# 裁剪
def _rollback_figure_upload(
    upload_meta: Dict[str, Any],
    *,
    source_ref: str,
    page: int,
    region: Dict[str, Any],
    recognize_error: BaseException,
) -> None:
    """PDF 图片区域识别失败/被去重时回滚本次新建对象。"""
    if not config.IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE:
        return
    try:
        image_uploader.rollback_uploaded_image(
            upload_meta,
            source_type="pdf_figure",
            source_ref=source_ref,
        )
    except ImageDeleteError as rollback_ex:
        raise RuntimeError(
            "PDF 图片区域识别失败且回滚删除失败: "
            f"page={page}, bbox={region.get('bbox')}, "
            f"recognize_error={recognize_error}, "
            f"rollback_error={rollback_ex}"
        ) from rollback_ex


def _recognize_figure_once(
    crop_path: str,
    page: int,
    known_items: Optional[List[Dict[str, Any]]],
    vlm_on: bool,
    vlm_reason: str,
) -> Dict[str, Any]:
    """识别一次页内裁剪图；空结果转成异常供外层重试。"""
    if not crop_path:
        raise RuntimeError(f"PDF 图片区域路径为空: page={page}")

    if str(config.PDF_FIGURE_ENGINE or '').strip().lower() == 'vlm':
        results = vlm_client.recognize(
            crop_path,
            prompt=None,
            page=page,
        )
    else:
        results = image_recognizer.recognize(
            crop_path,
            page=page,
            prompt=None,
            ocr_items=known_items,
            vlm_enabled=vlm_on,
            vlm_decision_reason=vlm_reason,
        )
    if not results:
        raise RuntimeError(
            f"PDF 图片区域未产出内容: page={page}, path={crop_path}"
        )
    return results[0]


def _image_to_png_bytes(image) -> bytes:
    """把裁剪出的 PIL 图编码成 PNG 字节，供队列 worker 使用。"""
    import io

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _crop_region_bytes(
    page_image_path: str,
    bbox: List[float],
    scale_x: float,
    scale_y: float,
) -> Optional[bytes]:
    """按 bbox 从渲染原图裁出图片区域并返回 PNG 字节。

    与 _crop_region 的裁剪参数保持一致；失败返回 None。
    """
    try:
        from PIL import Image
    except Exception as ex:
        logger.error('Pillow 不可用，无法裁剪图片区域: %s', ex)
        return None

    try:
        img = Image.open(page_image_path)
    except Exception as ex:
        logger.error('打开渲染页失败: %s, error=%s', page_image_path, ex)
        return None

    pad = max(0, config.PDF_FIGURE_CROP_PAD)
    left = int(max(0.0, bbox[0] * scale_x - pad))
    top = int(max(0.0, bbox[1] * scale_y - pad))
    right = int(min(float(img.size[0]), bbox[2] * scale_x + pad))
    bottom = int(min(float(img.size[1]), bbox[3] * scale_y + pad))

    if right - left < 2 or bottom - top < 2:
        logger.warning('裁剪区域过小或越界，跳过: bbox=%s, 裁剪=%s',
                       bbox, (left, top, right, bottom))
        return None

    try:
        crop = img.crop((left, top, right, bottom))
        if crop.mode not in ('RGB', 'L'):
            crop = crop.convert('RGB')
        logger.info('图片区域已裁剪: bbox=%s → %sx%s', bbox, crop.size[0], crop.size[1])
        return _image_to_png_bytes(crop)
    except Exception as ex:
        logger.error('裁剪图片区域失败: bbox=%s, error=%s', bbox, ex)
        return None


def _submit_region_to_queue(
    *,
    image_queue,
    page_image_path: str,
    region: Dict[str, Any],
    page: int,
    items: Optional[List[Dict[str, Any]]],
    allow_vlm: bool,
    force_vlm: bool,
    page_text: str,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> List[Dict[str, Any]]:
    """把页内图片区域提交给统一图片队列，返回占位元素列表。

    与同步链路一致：先复用整页 OCR，再决定是否跑 VLM。
    """
    known_items: Optional[List[Dict[str, Any]]] = None
    if config.PDF_FIGURE_REUSE_PAGE_OCR and items is not None:
        region_bbox = region.get('bbox')
        if _valid_bbox(region_bbox):
            known_items = _collect_region_items(
                items, [float(v) for v in region_bbox]
            )
    vlm_on, vlm_reason = _figure_vlm_decision(
        str(region.get('label') or '').strip().lower(),
        known_items,
        allow_vlm,
        force_vlm=_is_force_vlm_region(region, force_vlm),
    )
    crop_blob = _crop_region_bytes(
        page_image_path,
        region['bbox'],
        scale_x,
        scale_y,
    )
    if not crop_blob:
        return []

    return image_queue.submit(
        {
            'crop_blob': crop_blob,
            'page': page,
            'region': dict(region),
            'source_ref': f"page:{page};bbox:{region['bbox']}",
            'known_items': known_items,
            'vlm_on': vlm_on,
            'vlm_reason': vlm_reason,
            'page_text': page_text,
        },
        context={
            'page': page,
            'figure_label': region.get('label'),
            'figure_score': region.get('score'),
            'figure_bbox': region.get('bbox'),
            'bbox': region.get('bbox'),
        },
        order_key=f"{page:06d}:{region['bbox'][1]:010.3f}:{region['bbox'][0]:010.3f}",
    )


def _crop_region(
    page_image_path: str,
    bbox: List[float],
    scale_x: float,
    scale_y: float,
) -> Optional[str]:
    """按 bbox 从渲染原图裁出图片区域，保存为临时 PNG，返回路径。

    失败返回 None。调用方负责删除返回的文件。
    """
    try:
        from PIL import Image
    except Exception as ex:
        logger.error('Pillow 不可用，无法裁剪图片区域: %s', ex)
        return None

    try:
        img = Image.open(page_image_path)
    except Exception as ex:
        logger.error('打开渲染页失败: %s, error=%s', page_image_path, ex)
        return None

    # pad 按「渲染原图」像素计（不是 OCR 坐标系）
    pad = max(0, config.PDF_FIGURE_CROP_PAD)
    left = int(max(0.0, bbox[0] * scale_x - pad))
    top = int(max(0.0, bbox[1] * scale_y - pad))
    right = int(min(float(img.size[0]), bbox[2] * scale_x + pad))
    bottom = int(min(float(img.size[1]), bbox[3] * scale_y + pad))

    if right - left < 2 or bottom - top < 2:
        logger.warning('裁剪区域过小或越界，跳过: bbox=%s, 裁剪=%s',
                       bbox, (left, top, right, bottom))
        return None

    tmp_path: Optional[str] = None
    try:
        crop = img.crop((left, top, right, bottom))
        # 统一转 RGB：PNG 调色板/带 alpha 的渲染结果交给 VLM 前先归一化
        if crop.mode not in ('RGB', 'L'):
            crop = crop.convert('RGB')

        fd, tmp_path = tempfile.mkstemp(suffix='.png')
        with os.fdopen(fd, 'wb') as f:
            crop.save(f, format='PNG')

        logger.info('图片区域已裁剪: bbox=%s → %sx%s', bbox, crop.size[0], crop.size[1])
        return tmp_path
    except Exception as ex:
        logger.error('裁剪图片区域失败: bbox=%s, error=%s', bbox, ex)
        if tmp_path and os.path.exists(tmp_path):
            _remove(tmp_path)
        return None


def _recognize_crop(
    crop_path: str,
    page: int,
    region: Dict[str, Any],
    page_items: Optional[List[Dict[str, Any]]] = None,
    allow_vlm: bool = True,
    force_vlm: bool = False,
) -> Optional[Dict[str, Any]]:
    """对裁剪出的图片区域跑双引擎，返回单条合并元素（失败返回 None）。

    两种省法（都可用配置关掉）：
    1. 复用整页 OCR：区域内文字按 bbox 从整页结果里取，不再对裁剪图单独跑 OCR
    2. 按需跑 VLM：区域内文字够多时不跑，印章块永不跑
    """
    label = str(region.get('label') or '').strip().lower()
    prompt = None

    # ① 区域文字：优先从整页 OCR 结果里按 bbox 取，省一次 OCR 请求
    known_items: Optional[List[Dict[str, Any]]] = None
    if config.PDF_FIGURE_REUSE_PAGE_OCR and page_items is not None:
        bbox = region.get('bbox')
        if _valid_bbox(bbox):
            known_items = _collect_region_items(page_items, [float(v) for v in bbox])
            logger.info(
                '图片区域复用整页 OCR: label=%s, 命中 %s 个文字块, 省 1 次 OCR 请求',
                region.get('label'), len(known_items),
            )

    vlm_reason = 'not_run'

    if str(config.PDF_FIGURE_ENGINE or '').strip().lower() == 'vlm':
        # 运维显式指定只跑 VLM
        vlm_reason = 'vlm_engine_only'
        results = vlm_client.recognize(
            crop_path,
            prompt=prompt,
            page=page,
        )
    else:
        # 同时拿到是否运行 VLM 和决策原因
        vlm_on, vlm_reason = _figure_vlm_decision(
            label,
            known_items,
            allow_vlm,
            force_vlm=force_vlm,
        )

        results = image_recognizer.recognize(
            crop_path,
            page=page,
            prompt=prompt,
            ocr_items=known_items,
            vlm_enabled=vlm_on,
            vlm_decision_reason=vlm_reason,
        )

    if not results:
        return None

    merged = results[0]
    logger.info(
        '图片区域双引擎返回: label=%s, content_type=%s, text_len=%s',
        region.get('label'), merged.get('content_type'), len(merged.get('text') or ''),
    )
    return merged


# --------------------------------------------------------------------------
# 去重与截断
# --------------------------------------------------------------------------

def _dedup_and_cap(
    item: Dict[str, Any],
    page_text: str,
) -> Optional[Dict[str, Any]]:
    """闸三：丢掉已被整页 OCR 收录的 OCR 段；并对两段分别截断。

    Returns:
        处理后的元素；两段都空则返回 None（调用方丢弃该区域）
    """
    metadata = item.get('metadata') or {}
    ocr_text, vlm_text = split_sections(
        str(item.get('text') or ''),
        headerless_kind=metadata.get('text_section') or 'vlm',
    )

    # 闸三：整页 OCR 已经把图里的文字收进去了，裁剪块再留一份就是重复。
    # 判定用"覆盖率"而不是"完全包含"：裁剪图的 OCR 结果与整页 OCR 结果
    # 在断行、标点上会有细微差异，完全包含几乎永远不成立
    if ocr_text and page_text:
        coverage = _coverage(ocr_text, page_text)
        if coverage >= config.PDF_FIGURE_DEDUP_RATIO:
            logger.info('裁剪块 OCR 段已被整页文字覆盖(%.0f%%)，仅保留 VLM 段', coverage * 100)
            ocr_text = ''

    ocr_text = _cap(ocr_text, config.PDF_FIGURE_OCR_MAX_CHARS)
    vlm_text = _cap(vlm_text, config.PDF_FIGURE_VLM_MAX_CHARS)

    sections: List[str] = []
    if ocr_text:
        sections.append(f'{image_recognizer.OCR_SECTION_HEADER}\n{ocr_text}')
    if vlm_text:
        sections.append(f'{image_recognizer.VLM_SECTION_HEADER}\n{vlm_text}')

    if not sections:
        return None

    # 让 metadata 反映最终的两段内容，避免"标题写视觉模型识别、metadata 说 vlm_model=null"
    # metadata['text_sections'] = [
    #     kind for kind, body in (('ocr', ocr_text), ('vlm', vlm_text)) if body
    # ]
    section_kinds = [
        kind
        for kind, body in (('ocr', ocr_text), ('vlm', vlm_text))
        if body
    ]

    if (
        str(item.get('content_type') or '').strip().lower() == 'table'
        and (
            metadata.get('vlm_text')
            or metadata.get('vlm_description')
        )
    ):
        section_kinds.append('vlm')

    metadata['text_sections'] = list(dict.fromkeys(section_kinds))
    item['text'] = '\n\n'.join(sections)
    return item


def split_sections(text: str, headerless_kind: str = 'vlm') -> Tuple[str, str]:
    """把合并文本拆成 (OCR 段, VLM 段)，都是不含分段标题的纯正文。

    依赖 image_recognizer 的两个分段标题常量，
    所以合并格式若变动，这里要一起改 —— 这是本文件对 image_recognizer
    最脆弱的一处耦合。

    headerless_kind: 文本里没有本服务分段标题时，把它算到哪一段。
        老实现一律算 VLM（为了兼容 PDF_FIGURE_ENGINE=vlm），结果 OCR 文本
        被贴上【视觉模型识别】，还顺带绕过了闸三去重。
        调用方应按 metadata['text_section'] 传真实来源。
    """
    if not text:
        return '', ''

    if image_recognizer.VLM_SECTION_HEADER in text:
        head, tail = text.split(image_recognizer.VLM_SECTION_HEADER, 1)
        ocr_part = head.replace(image_recognizer.OCR_SECTION_HEADER, '').strip()
        return ocr_part, tail.strip()

    if image_recognizer.OCR_SECTION_HEADER in text:
        return text.replace(image_recognizer.OCR_SECTION_HEADER, '').strip(), ''

    # 没有本服务的分段标题：按调用方给的真实来源归位
    if str(headerless_kind or '').strip().lower() == 'ocr':
        return text.strip(), ''

    return '', text.strip()


def _coverage(text: str, page_text: str) -> float:
    """text 的行有多大比例能在 page_text 里找到（归一化后子串匹配）。"""
    considered = 0
    hit = 0
    for line in str(text or '').split('\n'):
        line = line.strip()
        if not line:
            continue
        probe = ocr_client.normalize_for_match(line)
        # 短行（如"1""绿"）子串匹配不可靠，不参与判定，
        # 与 ocr_client._parse_overall_ocr 的口径一致
        if len(probe) < config.OCR_MIN_MATCH_CHARS:
            continue
        considered += 1
        if probe in page_text:
            hit += 1

    if considered == 0:
        # 全是短行 → 没有判定依据，返回 0 表示"未覆盖"，宁可保留
        return 0.0
    return hit / float(considered)


def _cap(text: str, limit: int) -> str:
    """按字符数截断，超出部分用省略号结尾。limit <= 0 表示不限制。"""
    text = str(text or '').strip()
    if limit > 0 and len(text) > limit:
        return text[:limit].rstrip() + '…'
    return text


# --------------------------------------------------------------------------
# 几何与杂项
# --------------------------------------------------------------------------

def _valid_bbox(bbox: Any) -> bool:
    """四点 bbox 合法性：长度 4、可转 float、右下大于左上"""
    if not bbox or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return False
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return False
    return x1 > x0 and y1 > y0


def _area(bbox: List[float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _iou(a: List[float], b: List[float]) -> float:
    """两个 bbox 的交并比。

    刻意用 IoU 而不是"包含判定"：实测样本里存在 coordinate=0,0,577,807
    的整页表格框，用包含判定会把所有图片区域都误杀；用 IoU 时，
    小区域相对整页框的 IoU 很小（≈ 小框面积 / 整页面积），不会误杀。
    """
    x0 = max(float(a[0]), float(b[0]))
    y0 = max(float(a[1]), float(b[1]))
    x1 = min(float(a[2]), float(b[2]))
    y1 = min(float(a[3]), float(b[3]))
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    union = _area([float(v) for v in a]) + _area([float(v) for v in b]) - inter
    return inter / union if union > 0 else 0.0


def _bbox_top(item: Dict[str, Any]) -> Optional[float]:
    """取元素的纵向上边界，用于回插排序；取不到返回 None"""
    bbox = (item.get('metadata') or {}).get('bbox')
    if not _valid_bbox(bbox):
        return None
    try:
        return float(bbox[1])
    except (TypeError, ValueError):
        return None


def _image_size(path: str) -> Optional[Tuple[int, int]]:
    try:
        from PIL import Image
        with Image.open(path) as img:
            return img.size[0], img.size[1]
    except Exception as ex:
        logger.error('读取渲染页尺寸失败: %s, error=%s', path, ex)
        return None


def _remove(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass

#-------------- pdf表格解析 ----------------------- 

 
def _normalize_table_cell(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()

def _normalize_table_cell_text(value: Any) -> str:
    """单元格清洗（保留换行）：仅供「超长单元格救回正文」路径使用。

    与 _normalize_table_cell 的差别：只把行内空白压成单个空格，\n 原样保留。
    否则一整格正文会被压成一行无换行的长文本，下游无法按段落/条款切分。
    """
    if value is None:
        return ""
    text = str(value).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


def _table_rows_to_html(rows: Sequence[Sequence[Any]]) -> str:
    html_rows: List[str] = []

    for row in rows:
        cells = [
            f"<td>{html.escape(_normalize_table_cell(cell))}</td>"
            for cell in row
        ]
        html_rows.append("<tr>" + "".join(cells) + "</tr>")

    return "<table>" + "".join(html_rows) + "</table>"


def _is_usable_pdf_table(rows: Sequence[Sequence[Any]]) -> bool:
    if not rows:
        return False

    populated_rows = [
        row
        for row in rows
        if any(_normalize_table_cell(cell) for cell in row)
    ]

    if len(populated_rows) < max(1, int(config.PDFPLUMBER_TABLE_MIN_ROWS)):
        return False

    max_columns = max((len(row) for row in populated_rows), default=0)
    if max_columns < max(1, int(config.PDFPLUMBER_TABLE_MIN_COLS)):
        return False

    populated_cells = sum(
        1
        for row in populated_rows
        for cell in row
        if _normalize_table_cell(cell)
    )
    return populated_cells >=2


def _find_pdfplumber_tables(page: Any):
    line_tables = page.find_tables(table_settings=LINE_TABLE_SETTINGS)
    if line_tables:
        return line_tables, "lines"

    if not config.PDFPLUMBER_TABLE_TEXT_FALLBACK:
        return [], "none"

    text_tables = page.find_tables(table_settings=TEXT_TABLE_SETTINGS)
    return text_tables, "text"

def find_text_page_figure_regions(
    pdf_path: str,
    pages: Optional[Iterable[int]] = None,
) -> Dict[int, List[Dict[str, Any]]]:
    """查找文字层页面中的独立 PDF 图片对象。

    只返回适合单独跑 OCR/VLM 的图片区域，不处理整页扫描图。

    坐标说明：
      pdfplumber 的 image['top']/['bottom'] 已经是页面显示坐标，
      这里统一输出 bbox_norm，后续再换算到 OCR 返回的图像像素坐标。
    """
    _, figures = scan_text_pages(
        pdf_path,
        pages=pages,
        include_tables=False,
        include_figures=True,
    )
    return figures

def _find_figure_regions_from_page(
    page: Any,
    page_number: int,
    allowed_tags: set,
    include_untagged: bool,
) -> List[Dict[str, Any]]:
    """从单页 page.images 中筛出可用于 OCR/VLM 的图片区域。"""
    page_width = float(page.width or 0)
    page_height = float(page.height or 0)
    if page_width <= 0 or page_height <= 0:
        return []

    page_area = page_width * page_height
    regions: List[Dict[str, Any]] = []

    for image_index, image in enumerate(page.images or []):
        tag = str(image.get("tag") or "").strip().lower()
        if tag:
            if tag not in allowed_tags:
                continue
        elif not include_untagged:
            continue

        x0 = float(image.get("x0") or 0)
        x1 = float(image.get("x1") or 0)
        top = float(image.get("top") or 0)
        bottom = float(image.get("bottom") or 0)
        bbox = [x0, top, x1, bottom]

        if not _valid_bbox(bbox):
            continue

        box_width = bbox[2] - bbox[0]
        box_height = bbox[3] - bbox[1]
        if (
            box_width < config.PDF_TEXT_PAGE_FIGURE_MIN_SIDE
            or box_height < config.PDF_TEXT_PAGE_FIGURE_MIN_SIDE
        ):
            continue

        area_ratio = (
            box_width * box_height
        ) / page_area if page_area > 0 else 0.0
        if area_ratio < config.PDF_TEXT_PAGE_FIGURE_MIN_AREA_RATIO:
            continue
        if area_ratio >= config.PDF_TEXT_PAGE_FIGURE_MAX_AREA_RATIO:
            continue

        regions.append({
            "bbox_norm": [
                bbox[0] / page_width,
                bbox[1] / page_height,
                bbox[2] / page_width,
                bbox[3] / page_height,
            ],
            "label": tag or "pdf_image",
            "score": 1.0,
            "source": "pdf_image",
            "force": True,
            "image_index": image_index,
            "image_name": image.get("name"),
            "image_tag": tag,
            "page_size": [page_width, page_height],
        })

    logger.debug(
        "文字层 Figure 单页扫描完成: page=%s, regions=%s",
        page_number,
        len(regions),
    )
    return regions


def extract_pdf_tables(
    pdf_path: str,
    pages: Optional[Iterable[int]] = None,
) -> List[Dict[str, Any]]:
    """使用 pdfplumber 提取 PDF 文字层表格。

    只处理文字层页面；扫描页仍由现有 OCR 处理。
    """
    tables, _ = scan_text_pages(
        pdf_path,
        pages=pages,
        include_tables=True,
        include_figures=False,
    )
    return tables

def _extract_tables_from_page(
    page: Any,
    page_number: int,
    source_path: Path,
) -> List[Dict[str, Any]]:
    """提取单页表格；单表失败不影响同页其他表格。"""
    items: List[Dict[str, Any]] = []

    try:
        tables, extraction_method = _find_pdfplumber_tables(page)
    except Exception as exc:
        logger.warning(
            "pdfplumber 查找表格失败: page=%s, error=%s",
            page_number,
            exc,
        )
        return items

    for table_index, table in enumerate(tables):
        try:
            rows = table.extract() or []
        except Exception as exc:
            logger.warning(
                "pdfplumber 提取表格失败: page=%s, table=%s, error=%s",
                page_number,
                table_index,
                exc,
            )
            continue

        if not _is_usable_pdf_table(rows):
            continue

        bbox = getattr(table, "bbox", None)

        # 页眉表格误吞正文时，把超长 cell 拆成独立 text 元素，
        # 避免正文在表格去重阶段被整体删除。
        cell_max = max(
            (
                len(_normalize_table_cell(cell))
                for row in rows
                for cell in row
            ),
            default=0,
        )
        if cell_max > config.PDFPLUMBER_TABLE_CELL_MAX_CHARS:
            for row_index, row in enumerate(rows):
                for cell_index, cell in enumerate(row):
                    cell_text = _normalize_table_cell_text(cell)
                    if len(cell_text) <= config.PDFPLUMBER_TABLE_CELL_MAX_CHARS:
                        continue

                    items.append({
                        "doc_id": None,
                        "element_id": None,
                        "parent_id": None,
                        "type": "Text",
                        "content_type": "text",
                        "text": cell_text,
                        "metadata": {
                            "source": str(source_path),
                            "page": page_number,
                            # 故意留空：该文本不能再参与表格 bbox 去重。
                            "bbox": None,
                            "from_table_cell": True,
                            "extraction_engine": "pdfplumber",
                        },
                    })
                    rows[row_index][cell_index] = None

            if not _is_usable_pdf_table(rows):
                continue

        items.append({
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Table",
            "content_type": "table",
            "text": _table_rows_to_html(rows),
            "metadata": {
                "source": str(source_path),
                "page": page_number,
                "bbox": list(bbox) if bbox else None,
                "table_index": table_index,
                "row_count": len(rows),
                "column_count": max(
                    (len(row) for row in rows),
                    default=0,
                ),
                "extraction_engine": "pdfplumber",
                "extraction_method": extraction_method,
            },
        })

    return items


def _normalize_table_match_text(value: str) -> str:
    if not value:
        return ""

    without_tags = re.sub(r"<[^>]+>", "", value)
    return re.sub(r"\s+", "", without_tags)


def _bbox_overlap_ratio(text_bbox, table_bbox):
    if not text_bbox or not table_bbox:
        return 0.0

    x1 = max(float(text_bbox[0]), float(table_bbox[0]))
    y1 = max(float(text_bbox[1]), float(table_bbox[1]))
    x2 = min(float(text_bbox[2]), float(table_bbox[2]))
    y2 = min(float(text_bbox[3]), float(table_bbox[3]))

    if x2 <= x1 or y2 <= y1:
        return 0.0

    intersection = (x2 - x1) * (y2 - y1)
    text_area = (
        max(0.0, float(text_bbox[2]) - float(text_bbox[0]))
        * max(0.0, float(text_bbox[3]) - float(text_bbox[1]))
    )
    if text_area <= 0:
        return 0.0

    return intersection / text_area


def remove_text_items_duplicated_in_tables(
    text_items: List[Dict[str, Any]],
    table_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """只删除同时满足“文本命中表格”且“bbox 与表格重叠”的普通文字。"""
    if not text_items or not table_items:
        return text_items

    min_chars = max(
        1,
        int(config.PDFPLUMBER_TABLE_MIN_MATCH_CHARS),
    )
    require_bbox = bool(config.PDFPLUMBER_TABLE_DEDUP_REQUIRE_BBOX)
    overlap_threshold = float(config.PDFPLUMBER_TABLE_DEDUP_BBOX_OVERLAP)

    tables_by_page: Dict[int, List[Dict[str, Any]]] = {}
    for item in table_items:
        metadata = item.get("metadata") or {}
        page = metadata.get("page")
        if page is None:
            continue
        tables_by_page.setdefault(page, []).append(item)

    kept: List[Dict[str, Any]] = []

    dropped_log: List[str] = []
    skipped_no_bbox = 0    

    for item in text_items:
        metadata = item.get("metadata") or {}
        page = metadata.get("page")
        text_bbox = metadata.get("bbox")
        item_text = _normalize_table_match_text(item.get("text") or "")

        if len(item_text) < min_chars:
            kept.append(item)
            continue

        if require_bbox and not text_bbox:
            skipped_no_bbox += 1
            kept.append(item)
            continue

        matched = False
        for table_item in tables_by_page.get(page, []):
            table_text = _normalize_table_match_text(
                table_item.get("text") or ""
            )
            if item_text and item_text in table_text:
                table_bbox = (table_item.get("metadata") or {}).get("bbox")
                if (
                    not require_bbox
                    or not text_bbox
                    or not table_bbox
                    or _bbox_overlap_ratio(text_bbox, table_bbox)
                    >= overlap_threshold
                ):
                    matched = True
                    break

        if not matched:
            kept.append(item)
        else:
            dropped_log.append(item_text[:40])
        logger.info(
            "表格去重: 输入 %s, 删除 %s, 保留 %s（因缺 bbox 跳过 %s）",
            len(text_items), len(dropped_log), len(kept), skipped_no_bbox,
        )
    return kept

def scan_text_pages(
    pdf_path: str,
    pages: Optional[Iterable[int]] = None,
    *,
    include_tables: bool = True,
    include_figures: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[int, List[Dict[str, Any]]]]:
    tables_enabled = include_tables and config.PDFPLUMBER_TABLE_ENABLED
    figures_enabled = (
        include_figures
        and config.PDF_TEXT_PAGE_FIGURE_ENABLED
    )
    if not tables_enabled and not figures_enabled:
        return [], {}

    path = Path(pdf_path)
    if not path.is_file():
        raise RuntimeError(f"PDF 文件不存在: {pdf_path}")

    page_filter: Optional[Set[int]] = None
    if pages is not None:
        page_filter = {int(page) for page in pages if int(page) > 0}
        if not page_filter:
            return [], {}

    try:
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError("未安装 pdfplumber") from exc

    allowed_tags = {
        item.strip().lower()
        for item in str(config.PDF_TEXT_PAGE_FIGURE_TAGS or "").split(",")
        if item.strip()
    }
    include_untagged = bool(
        config.PDF_TEXT_PAGE_FIGURE_INCLUDE_UNTAGGED
    )

    table_items: List[Dict[str, Any]] = []
    figure_regions: Dict[int, List[Dict[str, Any]]] = {}

    with pdfplumber.open(str(path)) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            if page_filter is not None and page_number not in page_filter:
                continue

            if tables_enabled:
                try:
                    table_items.extend(
                        _extract_tables_from_page(
                            page=page,
                            page_number=page_number,
                            source_path=path,
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "pdfplumber 单页表格扫描失败: page=%s, error=%s",
                        page_number,
                        exc,
                    )

            if figures_enabled:
                try:
                    regions = _find_figure_regions_from_page(
                        page=page,
                        page_number=page_number,
                        allowed_tags=allowed_tags,
                        include_untagged=include_untagged,
                    )
                    if regions:
                        figure_regions[page_number] = regions
                except Exception as exc:
                    raise RuntimeError(
                        f"PDF 文字层图片区域扫描失败，终止解析: page={page_number}"
                    ) from exc

    # if (
    #     config.PDF_TEXT_PAGE_FIGURE_MAX_PAGES > 0
    #     and len(figure_regions) > config.PDF_TEXT_PAGE_FIGURE_MAX_PAGES
    # ):
    #     keep_pages = sorted(figure_regions)[
    #         :config.PDF_TEXT_PAGE_FIGURE_MAX_PAGES
    #     ]
    #     dropped_pages = sorted(set(figure_regions) - set(keep_pages))
    #     logger.warning(
    #         "文字层图片页数量 %s 超过上限 %s，忽略页面=%s",
    #         len(figure_regions),
    #         config.PDF_TEXT_PAGE_FIGURE_MAX_PAGES,
    #         dropped_pages,
    #     )
    #     figure_regions = {
    #         page: figure_regions[page]
    #         for page in keep_pages
    #     }

    logger.info(
        "PDF 文字层扫描完成: %s, 表格=%s, 图片页=%s",
        pdf_path,
        len(table_items),
        len(figure_regions),
    )
    return table_items, figure_regions


__all__ = [
    'recognize_figures', 'recognize_page_level', 'select_page_level_region',
    'build_page_vlm_element', 'interleave', 'split_sections', 'decide_figure_vlm',
    'scan_text_pages', 'extract_pdf_tables',
    'find_text_page_figure_regions',
    'remove_text_items_duplicated_in_tables',
]
