"""Image Pipeline 配置。"""

from app.core.utils.env import _get_bool, _get_int

__all__ = [
    "IMG_MERGE_ENABLED",
    "IMG_MERGE_MIN_MATCH_CHARS",
    "IMG_MERGE_DESC_MAX_CHARS",
    "VLM_AS_OCR_CONTEXT",
    "IMAGE_QUEUE_WORKERS",
    "IMAGE_QUEUE_MAX_PENDING",
    "IMAGE_QUEUE_STOP_ON_ERROR",
    "PDF_IMAGE_QUEUE_ENABLED",
    "XLSX_IMAGE_QUEUE_ENABLED",
    "PPT_IMAGE_QUEUE_ENABLED",
]

# ============ 单图双引擎合并（OCR + VLM 合成一块）============
# 图片文件是否走"OCR + VLM 合并"，关掉则退回 ocr_client（若也关则退回 partition_image）
IMG_MERGE_ENABLED: bool = _get_bool('IMG_MERGE_ENABLED', True)


# 合并时判定"VLM 转写已被 OCR 覆盖"的最小字符数，低于此值不去重
IMG_MERGE_MIN_MATCH_CHARS: int = _get_int('IMG_MERGE_MIN_MATCH_CHARS', 4)


# VLM 描述的最大保留字符数，超出截断（防止整块过大被下游截断），0 表示不限制
IMG_MERGE_DESC_MAX_CHARS: int = _get_int('IMG_MERGE_DESC_MAX_CHARS', 1200)


# 是否把 OCR 文本作为上下文喂给 VLM（让它只做补充与纠错）
VLM_AS_OCR_CONTEXT: bool = _get_bool('VLM_AS_OCR_CONTEXT', False)


# ============ 统一图片任务队列（PDF / DOCX / XLSX 共用内核）============
# 公共内核位于 app/core/img_service/image_queue.py，各格式通过 adapter 接入。
# 只负责并发、去重、占位符和 resolve；不改变任何格式的识别链路。
# 每个解析任务独立创建队列实例，禁止模块级全局单例。

# 公共默认：worker 数。VLM 后端是单实例时建议 1。
IMAGE_QUEUE_WORKERS: int = _get_int("IMAGE_QUEUE_WORKERS", 1)


# 公共默认：最多允许多少个图片资产等待处理（背压，不是数量上限）。
IMAGE_QUEUE_MAX_PENDING: int = _get_int("IMAGE_QUEUE_MAX_PENDING", 32)


# 公共默认：任一图片资产最终失败后，是否取消其他未完成任务。
IMAGE_QUEUE_STOP_ON_ERROR: bool = _get_bool(
    "IMAGE_QUEUE_STOP_ON_ERROR",
    True,
)


# PDF 页内小块图片队列开关。默认关闭，保持同步链路不变。
# 注意：页级图片 / 扫描页永远不进该队列。
PDF_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "PDF_IMAGE_QUEUE_ENABLED",
    True,
)


# XLSX 图片队列开关。默认关闭，保持同步链路不变。
XLSX_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "XLSX_IMAGE_QUEUE_ENABLED",
    True,
)


# PPT 内嵌图片队列开关。默认开启，与 DOCX/PDF/XLSX 共用同一内核。
PPT_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "PPT_IMAGE_QUEUE_ENABLED",
    True,
)

