"""Vlm 配置。"""

import os

from app.core.utils.env import _get_bool, _get_float, _get_int

__all__ = [
    "VLM_ENABLED",
    "VLM_API_URL",
    "VLM_PROVIDER",
    "VLM_API_KEY",
    "VLM_MODEL",
    "VLM_TIMEOUT",
    "VLM_NUM_CTX",
    "VLM_MAX_TOKENS",
    "VLM_TEMPERATURE",
    "VLM_THINK",
    "VLM_MAX_SIDE",
    "VLM_CONTENT_TYPE",
    "VLM_PROMPT",
    "VLM_PREFILL_THINK_MARKERS",
    "VLM_THINK_PREFILL_TEXT",
    "VLM_IMAGE_ENCODE_ENABLED",
    "VLM_IMAGE_JPEG_QUALITY",
    "VLM_MAX_IMAGE_BYTES",
    "VLM_FAIL_FAST",
    "VLM_MAX_ATTEMPTS",
    "VLM_RETRY_DELAY_SECONDS",
    "VLM_RETRY_BACKOFF",
]

# ============ 视觉模型（VLM）============
VLM_ENABLED: bool = _get_bool('VLM_ENABLED', True)


VLM_API_URL: str = os.getenv('VLM_API_URL', 'http://10.1.85.122:11434')
VLM_PROVIDER: str = os.getenv('VLM_PROVIDER', 'ollama').strip().lower()
VLM_API_KEY: str = os.getenv('VLM_API_KEY', '')


VLM_MODEL: str = os.getenv('VLM_MODEL', 'qwen3-vl:2b')


VLM_TIMEOUT: int = _get_int('VLM_TIMEOUT', 900)


VLM_NUM_CTX: int = _get_int('VLM_NUM_CTX', 2048)


VLM_MAX_TOKENS: int = _get_int('VLM_MAX_TOKENS', 1024)


VLM_TEMPERATURE: float = _get_float('VLM_TEMPERATURE', 0.1)


# 真正起作用的是下面的预填机制，本项保留仅为兼容旧环境变量
VLM_THINK: bool = _get_bool('VLM_THINK', False)


VLM_MAX_SIDE: int = _get_int('VLM_MAX_SIDE', 1280)


VLM_CONTENT_TYPE: str = os.getenv('VLM_CONTENT_TYPE', 'image')


VLM_PROMPT: str = os.getenv('VLM_PROMPT', '')


# 绕开 qwen3-vl 强制思考
VLM_PREFILL_THINK_MARKERS: bool = _get_bool('VLM_PREFILL_THINK_MARKERS', True)


VLM_THINK_PREFILL_TEXT: str = os.getenv(
    'VLM_THINK_PREFILL_TEXT',
    'Thinking Process:\n\n\n\nFinal Answer:\n',
)


# 是否在发送 VLM 前强制重新编码图片。
# 开启后，即使原图最长边小于 VLM_MAX_SIDE，也会走 JPEG 编码。
VLM_IMAGE_ENCODE_ENABLED: bool = _get_bool(
    "VLM_IMAGE_ENCODE_ENABLED",
    True,
)


# JPEG 质量。建议 85 到 90。
VLM_IMAGE_JPEG_QUALITY: int = _get_int(
    "VLM_IMAGE_JPEG_QUALITY",
    85,
)


# 单张 VLM 入参图片的最大字节数。
# 超过时先降 JPEG 质量，再缩小最大边。
# 0 表示不做字节上限检查。
VLM_MAX_IMAGE_BYTES: int = _get_int(
    "VLM_MAX_IMAGE_BYTES",
    1024 * 1024,
)


# VLM 失败时是否直接抛错。
# 开启后，网络错误、超时、空结果、协议错误都不能被吞掉。
VLM_FAIL_FAST: bool = _get_bool(
    "VLM_FAIL_FAST",
    True,
)


# ============ 图片语义识别（VLM）失败重试 ============
# VLM 失败常是内存挤压 / 单实例排队，退避要给足。
VLM_MAX_ATTEMPTS: int = _get_int('VLM_MAX_ATTEMPTS', 3)


VLM_RETRY_DELAY_SECONDS: float = _get_float('VLM_RETRY_DELAY_SECONDS', 3.0)


VLM_RETRY_BACKOFF: float = _get_float('VLM_RETRY_BACKOFF', 2.0)

