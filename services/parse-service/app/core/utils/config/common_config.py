"""Common 配置。"""

from app.core.utils.env import _get_bool, _get_int

__all__ = [
    "UPLOAD_CHUNK_SIZE",
    "UPLOAD_MAX_BYTES",
    "STRICT_MEDIA_REQUIRED",
    "IMAGE_UPLOAD_FAIL_FAST",
    "IMAGE_SUFFIXES",
]

# ============ API 上传限制 ============
# 分块读取大小；用于流式写盘，避免一次性读完整文件。
UPLOAD_CHUNK_SIZE: int = _get_int('UPLOAD_CHUNK_SIZE', 1024 * 1024)


# 单文件最大字节数；0 表示不限制。默认 256 MiB。
UPLOAD_MAX_BYTES: int = _get_int(
    'UPLOAD_MAX_BYTES',
    800 * 1024 * 1024,
)


# 严格模式：OCR/VLM/图片上传等必需资源失败时，直接终止整份解析。
STRICT_MEDIA_REQUIRED: bool = _get_bool(
    "STRICT_MEDIA_REQUIRED",
    True,
)


# 图片上传失败是否直接抛错。严格模式下必须为 True。
IMAGE_UPLOAD_FAIL_FAST: bool = _get_bool(
    "IMAGE_UPLOAD_FAIL_FAST",
    True,
)


IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.tiff', '.tif', '.bmp', '.webp'}

