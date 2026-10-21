"""Markdown 配置。"""

import os

from app.core.utils.env import _get_bool, _get_int
from ._helpers import _get_list

__all__ = [
    "MD_IMAGE_OCR_VLM_ENABLED",
    "MD_IMAGE_MIN_SIDE_PX",
    "MD_IMAGE_MIN_AREA_PX",
    "MD_IMAGE_DEDUP_BY_HASH",
    "MD_IMAGE_VLM_PROMPT",
    "MD_IMAGE_ALLOW_REMOTE",
    "MD_IMAGE_REMOTE_MAX_BYTES",
    "MD_IMAGE_REMOTE_MAX_COUNT",
    "MD_IMAGE_REMOTE_TIMEOUT",
    "MD_IMAGE_UNRESOLVED_KEEP_PLACEHOLDER",
    "MD_IMAGE_UPLOAD_ENABLED",
    "MD_IMAGE_RECOGNIZE_WITH_RETRY",
    "MD_TABLE_NORMALIZE_ENABLED",
    "MD_ENCODING_CANDIDATES",
    "MD_CHUNKING_STRATEGY",
    "MD_CHUNKING_MULTIPAGE_SECTIONS",
]

# ============ Markdown 图片（对齐 WeKnora：抽取 → 过滤/去重 → OCR+VLM）============
# 总开关：关闭后 md 图片仍保留占位元素，但不调用 OCR/VLM
MD_IMAGE_OCR_VLM_ENABLED: bool = _get_bool("MD_IMAGE_OCR_VLM_ENABLED", True)


# 最小边长，低于此值跳过（对齐 WeKnora minImageDimension=64，这里沿用 DOCX 的 80）
MD_IMAGE_MIN_SIDE_PX: int = _get_int("MD_IMAGE_MIN_SIDE_PX", 80)


# 最小像素面积，低于此值跳过
MD_IMAGE_MIN_AREA_PX: int = _get_int("MD_IMAGE_MIN_AREA_PX", 8000)


# 同一图片按内容 hash 去重
MD_IMAGE_DEDUP_BY_HASH: bool = _get_bool("MD_IMAGE_DEDUP_BY_HASH", True)


# md 图片专用 VLM 提示词；留空用通用提示词
MD_IMAGE_VLM_PROMPT: str = os.getenv("MD_IMAGE_VLM_PROMPT", "")


# 是否允许抓取远程 http(s) 图片。默认关闭：解析服务可能在内网，避免 SSRF
MD_IMAGE_ALLOW_REMOTE: bool = _get_bool("MD_IMAGE_ALLOW_REMOTE", False)


# 远程图片限额（对齐 WeKnora image_resolver.go:622-628）
MD_IMAGE_REMOTE_MAX_BYTES: int = _get_int("MD_IMAGE_REMOTE_MAX_BYTES", 10 * 1024 * 1024)


MD_IMAGE_REMOTE_MAX_COUNT: int = _get_int("MD_IMAGE_REMOTE_MAX_COUNT", 30)


MD_IMAGE_REMOTE_TIMEOUT: int = _get_int("MD_IMAGE_REMOTE_TIMEOUT", 15)


# 引用解析失败时是否保留占位元素（false = 静默丢弃）
MD_IMAGE_UNRESOLVED_KEEP_PLACEHOLDER: bool = _get_bool(
    "MD_IMAGE_UNRESOLVED_KEEP_PLACEHOLDER", True
)


# 解析侧上传原图。关闭后只识别不落 MinIO，仅用于本地调试。
MD_IMAGE_UPLOAD_ENABLED: bool = _get_bool(
    "MD_IMAGE_UPLOAD_ENABLED",
    True,
)


# 图片识别外层重试：空结果和异常都算一次失败尝试。
MD_IMAGE_RECOGNIZE_WITH_RETRY: bool = _get_bool(
    "MD_IMAGE_RECOGNIZE_WITH_RETRY",
    True,
)


# 解析前是否规范化 GFM 表格，跳过代码围栏。
MD_TABLE_NORMALIZE_ENABLED: bool = _get_bool(
    "MD_TABLE_NORMALIZE_ENABLED",
    True,
)


# Markdown 编码候选；前一项失败再试下一项。
# 不允许追加 latin-1：它几乎不会抛 UnicodeDecodeError，
# 会把乱码文档伪装成“解码成功”，导致错误内容进入索引。
MD_ENCODING_CANDIDATES: list[str] = _get_list(
    "MD_ENCODING_CANDIDATES",
    ["utf-8-sig", "utf-8", "gb18030", "gb2312", "gbk", "big5"],
)


# Markdown 切片使用标题感知策略。
MD_CHUNKING_STRATEGY: str = os.getenv(
    "MD_CHUNKING_STRATEGY",
    "by_title",
).strip().lower()


MD_CHUNKING_MULTIPAGE_SECTIONS: bool = _get_bool(
    "MD_CHUNKING_MULTIPAGE_SECTIONS",
    True,
)

