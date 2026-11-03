import base64
import io
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import requests
from app.core.heartbeat import begin_external_wait, end_external_wait
from app.core.utils import config
from app.core.img_service import retry
from app.core.img_service.image_call_gate import serialize_image_call
from functools import partial
from PIL import Image

logger = logging.getLogger(__name__)

"""Ollama 视觉模型（VLM）客户端。

对接 qwen3-vl:2b（默认 http://10.1.85.122:11434）：
- 请求：POST /api/chat，messages[].images 传纯 base64 数组（不能带 data: 前缀）
- 响应：message.content 为模型输出；本模块要求它输出 JSON，解析失败则按纯文本兜底

与 ocr_client 的分工：OCR 做版面还原（逐块转写），VLM 做图片理解（描述语义）。
严格模式下 VLM 失败会抛 VlmClientError，不再静默返回空列表。
"""

# 默认提示词：同时要"转写文字"和"语义描述"，并要求 JSON 输出便于解析。
# 注意：要求"只输出 JSON"是必要的，模型默认会带一段解释文字。
DEFAULT_PROMPT = (
    "你是文档图片语义分析助手。请仔细识别这张图片，并且只输出一个 JSON 对象，不要输出任何解释文字。\n"
    "JSON 字段要求：\n"
    '  "type": 图片类型，取值范围：table（表格）、chart（图表）、diagram（流程图/结构图）、'
    "screenshot（截图）、seal（印章/签名）、photo（照片）、other\n"
    '  "description": 用一段中文说明这张图表达了什么，包含关键数据、关系和结论；'
    "描述必须非空。\n"
    "禁止输出 text 字段，禁止输出 Markdown 表格。"
)

# VLM 判定的图片类型 -> 本服务的 content_type
VLM_TYPE_TO_CONTENT_TYPE: Dict[str, str] = {
    'table': 'table',
    'chart': 'image',
    'diagram': 'image',
    'screenshot': 'image',
    'seal': 'image',
    'photo': 'image',
    'other': 'image',
}

# 预填模式下模型可能残留的思考标记
_THINK_TAG_RE = re.compile(r'</?think>', re.IGNORECASE)
# 用于从"被截断的 JSON"里把已经写完的 description 抠出来
_DESC_FIELD_RE = re.compile(r'"description"\s*:\s*"([^"]*)"')


class VlmClientError(RuntimeError):
    """VLM 入参准备或调用失败。"""


def _open_vlm_image(image_path: str):
    from PIL import Image, ImageOps

    with open(image_path, 'rb') as handle:
        raw = handle.read()

    image = Image.open(io.BytesIO(raw))
    image = ImageOps.exif_transpose(image)
    return raw, image


def _to_white_rgb(image):
    from PIL import Image

    if image.mode in ('RGBA', 'LA') or 'transparency' in image.info:
        rgba = image.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        return background

    return image.convert('RGB')


def _fit_image_max_side(image, max_side: int):
    from PIL import Image

    if max_side <= 0:
        return image

    width, height = image.size
    long_side = max(width, height)
    if long_side <= max_side:
        return image

    ratio = max_side / float(long_side)
    new_size = (
        max(1, int(width * ratio)),
        max(1, int(height * ratio)),
    )
    return image.resize(new_size, Image.Resampling.LANCZOS)


def _encode_jpeg(image, quality: int) -> bytes:
    buf = io.BytesIO()
    image.save(
        buf,
        format='JPEG',
        quality=quality,
        optimize=True,
        progressive=True,
    )
    return buf.getvalue()


def _read_image_bytes(image_path: str) -> bytes:
    """准备 VLM 入参图片，失败时按配置抛错或退回原图。"""
    raw = b''
    try:
        raw, image = _open_vlm_image(image_path)

        if not config.VLM_IMAGE_ENCODE_ENABLED:
            logger.info("VLM 图片编码已关闭，使用原图: %s", image_path)
            return raw

        image = _to_white_rgb(image)
        image = _fit_image_max_side(
            image,
            int(config.VLM_MAX_SIDE),
        )

        max_bytes = max(0, int(config.VLM_MAX_IMAGE_BYTES))
        base_quality = max(
            60,
            min(95, int(config.VLM_IMAGE_JPEG_QUALITY)),
        )
        quality = base_quality
        encoded = b''

        for _ in range(6):
            encoded = _encode_jpeg(image, quality)
            if max_bytes <= 0 or len(encoded) <= max_bytes:
                break

            if quality > 70:
                quality -= 5
                continue

            width, height = image.size
            if width <= 64 or height <= 64:
                break

            image = image.resize(
                (
                    max(64, int(width * 0.85)),
                    max(64, int(height * 0.85)),
                ),
                Image.Resampling.LANCZOS,
            )

        if max_bytes > 0 and len(encoded) > max_bytes:
            raise VlmClientError(
                f"VLM 图片压缩后仍超过限制: "
                f"{len(encoded)} > {max_bytes}, file={image_path}"
            )

        logger.info(
            "VLM 图片已压缩: %s, 原始=%s bytes, 输出=%s bytes, "
            "quality=%s, size=%s",
            image_path,
            len(raw),
            len(encoded),
            quality,
            image.size,
        )
        return encoded
    except Exception as ex:
        if config.VLM_FAIL_FAST:
            raise VlmClientError(
                f"VLM 图片压缩失败: {image_path}, error={ex}"
            ) from ex
        logger.warning("VLM 图片压缩失败，使用原图: %s", ex)
        return raw


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里抠出 JSON 对象。

    模型常见三种输出形态，都要能处理：
    1. 纯 JSON
    2. ```json ... ``` 包裹
    3. 前后带一句解释文字
    """
    if not text:
        return None

    candidate = text.strip()

    fence = re.search(r'```(?:json)?\s*(.*?)\s*```', candidate, re.DOTALL)
    if fence:
        candidate = fence.group(1).strip()

    start = candidate.find('{')
    end = candidate.rfind('}')
    if start == -1 or end == -1 or end <= start:
        return None

    try:
        parsed = json.loads(candidate[start:end + 1])
    except ValueError:
        return None

    return parsed if isinstance(parsed, dict) else None


def describe_image(image_path: str, prompt: Optional[str] = None) -> Dict[str, Any]:
    """让视觉模型识别单张图片。

    只返回 type、description、raw。
    只要 VLM 被要求执行，缺少 description 就视为失败。
    """
    if not config.VLM_ENABLED:
        logger.info("VLM 未启用，跳过: %s", image_path)
        return None

    if not image_path or not os.path.exists(image_path):
        raise VlmClientError(f"VLM 图片不存在: {image_path}")

    try:
        file_bytes = _read_image_bytes(image_path)
        image_b64 = base64.b64encode(file_bytes).decode('ascii')

        # 消息顺序有硬性要求：user 在前，预填的 assistant 必须在最后，
        # 渲染器只认"最后一条是 assistant"，才会走续写分支而不是重新思考
        messages: List[Dict[str, Any]] = [{
            "role": "user",
            "content": prompt or config.VLM_PROMPT or DEFAULT_PROMPT,
            # images 必须是纯 base64；带 "[image omitted]" 前缀会被 Ollama 判为非法图片
            "images": [image_b64],
        }]
        if config.VLM_PREFILL_THINK_MARKERS:
            messages.append({
                "role": "assistant",
                "content": config.VLM_THINK_PREFILL_TEXT,
            })

        payload = {
            "model": config.VLM_MODEL,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": config.VLM_TEMPERATURE,
                # 图片占用的 token 很多，num_ctx 过小会让图片被截断，表现为"模型看不见图"
                "num_ctx": config.VLM_NUM_CTX,
                "num_predict": config.VLM_MAX_TOKENS,
            },
        }
        # 实测无效：think=false/true/不传，三者输出逐字相同（见文件顶部说明）。
        # 保留仅为兼容旧环境变量，真正起作用的是上面的预填消息
        if not config.VLM_THINK:
            payload["think"] = False

        # 用 rstrip('/') 容错环境变量里误加的尾斜杠（曾出现 /ocr_structure/ 返回 404 的同类问题）
        url = config.VLM_API_URL.rstrip('/') + '/api/chat'
        if config.VLM_PROVIDER == 'openai':
            url = config.VLM_API_URL.rstrip('/') + '/chat/completions'
            with Image.open(io.BytesIO(file_bytes)) as image:
                mime = Image.MIME.get(image.format, 'image/jpeg')
            payload = {
                'model': config.VLM_MODEL,
                'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': prompt or config.VLM_PROMPT or DEFAULT_PROMPT},
                    {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{image_b64}'}},
                ]}],
                'stream': False,
                'temperature': config.VLM_TEMPERATURE,
                'max_tokens': config.VLM_MAX_TOKENS,
            }

        logger.info(
            "调用 VLM: %s, 模型: %s, 文件: %s, 大小: %s",
            url, config.VLM_MODEL, os.path.basename(image_path), len(file_bytes),
        )
        response = retry.call_with_retry(
            partial(_post_vlm_chat, url, payload),
            stage="vlm",
            max_attempts=config.VLM_MAX_ATTEMPTS,
            delay_seconds=config.VLM_RETRY_DELAY_SECONDS,
            backoff=config.VLM_RETRY_BACKOFF,
            should_retry=retry.is_retryable_http,
            source_ref=image_path,
        )
        try:
            body = response.json()
        except ValueError as ex:
            logger.error("VLM 返回非 JSON")
            if config.VLM_FAIL_FAST:
                raise VlmClientError(
                    f"VLM 返回非 JSON: file={image_path}"
                ) from ex
            return None

        if body.get('error'):
            logger.error("VLM 处理失败：服务返回 error 字段")
            if config.VLM_FAIL_FAST:
                raise VlmClientError(
                    f"VLM 处理失败: file={image_path}，请检查模型、权限和密钥"
                )
            return None

        content = ((body.get('message') or {}).get('content') or '').strip()
        if config.VLM_PROVIDER == 'openai':
            choices = body.get('choices') or []
            content = str(((choices[0].get('message') or {}).get('content') if choices else '') or '').strip()
        if not content:
            logger.warning("VLM 返回空内容: %s", image_path)
            if config.VLM_FAIL_FAST:
                raise VlmClientError(f"VLM 返回空内容: {image_path}")
            return None

        # 预填模式下模型偶尔仍会吐出思考残留标记；实测还会在尾部带几十个空行
        content = _THINK_TAG_RE.sub('', content).strip()
        if not content:
            logger.warning("VLM 正文清洗后为空: %s", image_path)
            if config.VLM_FAIL_FAST:
                raise VlmClientError(f"VLM 正文清洗后为空: {image_path}")
            return None

        parsed = _extract_json(content)
        if parsed is None:
            # 兜底一：JSON 被 num_predict 截断（2B 模型遇密集表格很常见），
            # 但 description 往往已经写完 —— 直接抠出来，避免整段 JSON 文本污染描述
            hit = _DESC_FIELD_RE.search(content)
            if hit and hit.group(1).strip():
                logger.info("VLM JSON 被截断，已抠出 description: %s", image_path)
                return {
                    'type': 'other',
                    'description': hit.group(1).strip(),
                    'raw': content,
                }
            # 兜底二：模型压根没按 JSON 输出，整段当描述用，避免把内容丢掉
            logger.info("VLM 未返回 JSON，按纯文本处理: %s", image_path)
            return {
                'type': 'other',
                'description': content,
                'raw': content,
            }

        description = str(parsed.get('description') or '').strip()
        if not description:
            raise VlmClientError(f"VLM 返回缺少 description: file={image_path}")

        return {
            'type': str(parsed.get('type') or 'other').strip().lower(),
            'description': description,
            'raw': content,
        }

    except requests.exceptions.ConnectionError as ex:
        if config.VLM_FAIL_FAST:
            raise VlmClientError(
                f"无法连接 VLM 服务: {config.VLM_API_URL}"
            ) from ex
        logger.error("无法连接 VLM 服务: %s", config.VLM_API_URL)
        return None
    except requests.exceptions.Timeout as ex:
        if config.VLM_FAIL_FAST:
            raise VlmClientError(
                f"VLM 请求超时: timeout={config.VLM_TIMEOUT}, "
                f"file={image_path}"
            ) from ex
        logger.error("VLM 请求超时（%ss）: %s", config.VLM_TIMEOUT, image_path)
        return None
    except Exception as ex:
        if config.VLM_FAIL_FAST:
            raise VlmClientError(
                f"VLM 调用异常: file={image_path}, error={ex}"
            ) from ex
        logger.error("VLM 调用异常: %s", ex)
        return None

@serialize_image_call("vlm")
def _post_vlm_chat(
    url: str,
    payload: Dict[str, Any],
) -> requests.Response:
    """单次 VLM /api/chat 请求。重试由 retry.call_with_retry 负责。"""
    begin_external_wait(
        "vlm_http",
        min(
            float(config.HEARTBEAT_LEASE_MAX_SECONDS),
            float(config.VLM_TIMEOUT + 10),
        ),
        reason="vlm_chat",
    )
    try:
        resp = requests.post(
            url,
            json=payload,
            headers=({'Authorization': 'Bearer ' + config.VLM_API_KEY}
                     if config.VLM_PROVIDER == 'openai' and config.VLM_API_KEY else {}),
            allow_redirects=False,
            timeout=config.VLM_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.error(
                "VLM 返回非 200: %s",
                resp.status_code,
            )
            if 300 <= resp.status_code < 400:
                raise VlmClientError('VLM 地址发生重定向，请填写最终 API 基址')
            resp.raise_for_status()
        result = resp
    except Exception as ex:
        end_external_wait("vlm_http", success=False, error=str(ex))
        raise
    end_external_wait("vlm_http", success=True)
    return result

def recognize(
    image_path: str,
    prompt: Optional[str] = None,
    page: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """用视觉模型识别单张图片。

    返回结构与 ocr_client.recognize 完全一致：[{text, content_type, metadata}]，
    这样调用方（_parse_pdf 的合并逻辑、_parse_image）无需区分引擎。

    Args:
        image_path: 本地图片路径
        prompt: 提示词覆盖
        page: 页码（PDF 渲染页传，图片文件不传）
    """
    result = describe_image(image_path, prompt=prompt)
    if not result:
        return []

    # 拼成一段可入库的正文：描述在前、原样文字在后
    parts: List[str] = []
    if result['description']:
        parts.append(f"【图片描述】{result['description']}")
    if not parts:
        logger.info("VLM 未产出可用内容: %s", image_path)
        return []

    content_type = VLM_TYPE_TO_CONTENT_TYPE.get(result['type']) or config.VLM_CONTENT_TYPE

    metadata: Dict[str, Any] = {
        'block_label': result['type'],
        # source 用于区分引擎，_ocr_pdf_pages 会读它写进 image_origin
        'source': 'vlm',
        'vlm_model': config.VLM_MODEL,
        'vlm_raw': result['raw'],
    }
    if page is not None:
        metadata['page'] = page

    return [{
        'text': "\n".join(parts),
        'content_type': content_type,
        'metadata': metadata,
    }]

def type_to_content_type(result: Optional[Dict[str, Any]]) -> str:
    """VLM 判定的图片类型 -> content_type；未知类型用 config 兜底。"""
    if not result:
        return config.VLM_CONTENT_TYPE
    return VLM_TYPE_TO_CONTENT_TYPE.get(
        str(result.get('type') or '').lower(),
        config.VLM_CONTENT_TYPE,
    )


def build_prompt_with_ocr(ocr_text: str, base_prompt: Optional[str] = None) -> str:
    """把 OCR 结果作为上下文拼进提示词（可选增强，由 VLM_AS_OCR_CONTEXT 控制）。

    好处：模型不必重复转写已有文字，输出更短、更快、更少幻觉；
    风险：OCR 本身有错时可能被模型"顺着错下去"，故默认关闭。
    """
    prompt = base_prompt or config.VLM_PROMPT or DEFAULT_PROMPT
    return (
        f"{prompt}\n\n"
        "补充说明：OCR 已从该图识别出以下文字，请勿重复转写；"
        "你只需补充 OCR 未能表达的信息（版面用途、图表含义、印章/签名等），"
        "并指出 OCR 明显有误之处。\n"
        f"--- OCR 结果开始 ---\n{ocr_text[:4000]}\n--- OCR 结果结束 ---"
    )


__all__ = ['describe_image', 'recognize', 'type_to_content_type', 'build_prompt_with_ocr']
