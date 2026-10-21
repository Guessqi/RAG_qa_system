"""Excel 配置。"""

import os

from app.core.utils.env import _get_bool, _get_int

__all__ = [
    "XLSX_IMAGE_OCR_VLM_ENABLED",
    "XLSX_IMAGE_MAX_COUNT",
    "XLSX_IMAGE_MIN_SIDE_PX",
    "XLSX_IMAGE_MIN_AREA_PX",
    "XLSX_IMAGE_DEDUP_BY_HASH",
    "XLSX_IMAGE_VLM_PROMPT",
    "XLSX_IMAGE_ALLOW_REMOTE",
    "XLSX_IMAGE_REMOTE_MAX_BYTES",
    "XLSX_IMAGE_REMOTE_MAX_COUNT",
    "XLSX_IMAGE_REMOTE_TIMEOUT",
    "XLSX_IMAGE_KEEP_PLACEHOLDER",
    "XLSX_TABLE_STRUCTURE_ENABLED",
    "XLSX_SHEET_MARKER_ENABLED",
    "XLSX_LOG_SHEET_COUNTS",
    "XLSX_REQUIRE_ALL_SHEETS",
    "XLSX_REPAIR_INVALID_SQREF",
    "XLSX_TABLE_FIRST_ROW_AS_HEADER",
]

# ============ Excel（xlsx）图片（对齐 WeKnora 的过滤 + 本仓库 OCR/VLM）============
# 总开关：关闭后正文仍解析，图片只保留占位元素
XLSX_IMAGE_OCR_VLM_ENABLED: bool = _get_bool(
    "XLSX_IMAGE_OCR_VLM_ENABLED",
    True,
)


# 单 workbook 最多处理多少张图片，避免恶意大文件拖死 OCR/VLM
XLSX_IMAGE_MAX_COUNT: int = _get_int(
    "XLSX_IMAGE_MAX_COUNT",
    200,
)


# 最小边长，低于此值跳过
XLSX_IMAGE_MIN_SIDE_PX: int = _get_int(
    "XLSX_IMAGE_MIN_SIDE_PX",
    80,
)


# 最小像素面积，低于此值跳过
XLSX_IMAGE_MIN_AREA_PX: int = _get_int(
    "XLSX_IMAGE_MIN_AREA_PX",
    8000,
)


# 同一图片按内容 SHA-256 去重
XLSX_IMAGE_DEDUP_BY_HASH: bool = _get_bool(
    "XLSX_IMAGE_DEDUP_BY_HASH",
    True,
)


# Excel 图片专用 VLM 提示词；留空使用通用提示词
XLSX_IMAGE_VLM_PROMPT: str = os.getenv(
    "XLSX_IMAGE_VLM_PROMPT",
    "",
)


# 是否允许为 =IMAGE(url) 联网取图。默认关闭，避免 SSRF 和内网探测
XLSX_IMAGE_ALLOW_REMOTE: bool = _get_bool(
    "XLSX_IMAGE_ALLOW_REMOTE",
    False,
)


# 远程图片限制
XLSX_IMAGE_REMOTE_MAX_BYTES: int = _get_int(
    "XLSX_IMAGE_REMOTE_MAX_BYTES",
    10 * 1024 * 1024,
)


XLSX_IMAGE_REMOTE_MAX_COUNT: int = _get_int(
    "XLSX_IMAGE_REMOTE_MAX_COUNT",
    30,
)


XLSX_IMAGE_REMOTE_TIMEOUT: int = _get_int(
    "XLSX_IMAGE_REMOTE_TIMEOUT",
    15,
)


# 图片未识别时是否保留可追溯占位元素
XLSX_IMAGE_KEEP_PLACEHOLDER: bool = _get_bool(
    "XLSX_IMAGE_KEEP_PLACEHOLDER",
    True,
)


# 是否让 partition_xlsx 生成 text_as_html。
# 默认 False：先保持现有 xlsx 文本输出，单独用开关控制行为变更。
XLSX_TABLE_STRUCTURE_ENABLED: bool = _get_bool(
    "XLSX_TABLE_STRUCTURE_ENABLED",
    True,
)


# ---------- Excel 多工作表识别 ----------
# 是否在每个工作表的第一个元素前插入边界标记（Title）。
# chunk_service 以标记为硬边界：先切断上一张表的 pending，再丢弃标记。
XLSX_SHEET_MARKER_ENABLED: bool = _get_bool(
    "XLSX_SHEET_MARKER_ENABLED",
    True,
)


# 是否在日志中输出每张工作表的元素数量。
XLSX_LOG_SHEET_COUNTS: bool = _get_bool(
    "XLSX_LOG_SHEET_COUNTS",
    True,
)


# True = 只要存在「声明了但没解析出元素」的工作表就整单失败；
# False = 仅记录 warning 日志，继续返回已解析内容（灰度期默认）。
XLSX_REQUIRE_ALL_SHEETS: bool = _get_bool(
    "XLSX_REQUIRE_ALL_SHEETS",
    False,
)


# True = openpyxl 因非法 sqref（逗号分隔等）读不了时，
#        重写 worksheet XML 的 sqref 后重试一次；
# False = 直接报错，行为与改动前一致。
XLSX_REPAIR_INVALID_SQREF: bool = _get_bool(
    "XLSX_REPAIR_INVALID_SQREF",
    True,
)


# 是否把 Excel 表格首行当表头（补 <thead>），配合 repeat_table_headers。
XLSX_TABLE_FIRST_ROW_AS_HEADER: bool = _get_bool(
    "XLSX_TABLE_FIRST_ROW_AS_HEADER",
    True,
)

