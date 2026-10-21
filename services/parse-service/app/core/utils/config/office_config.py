"""Office 配置。"""

import os
import tempfile

from app.core.utils.env import _get_bool, _get_float, _get_int

__all__ = [
    "LIBREOFFICE_PATH",
    "LIBREOFFICE_TIMEOUT",
    "OFFICE_CONVERT_TIMEOUT",
    "LIBREOFFICE_MAX_ATTEMPTS",
    "LIBREOFFICE_RETRY_DELAY_SECONDS",
    "DOC_CONVERT_TO_DOCX_ENABLED",
    "DOCX_NATIVE_PARSE_ENABLED",
    "DOCX_NATIVE_MIN_TEXT_CHARS",
    "DOCX_NATIVE_CONTAINER_TABLE_MAX_COLUMNS",
    "DOCX_NATIVE_CONTAINER_TABLE_MIN_PARAGRAPHS",
    "DOCX_NATIVE_CONTAINER_TABLE_MIN_CHARS",
    "DOCX_IMAGE_OCR_VLM_ENABLED",
    "DOCX_IMAGE_MIN_SIDE_PX",
    "DOCX_IMAGE_MIN_AREA_PX",
    "DOCX_IMAGE_DEDUP_BY_HASH",
    "DOCX_IMAGE_FAIL_FAST",
    "DOCX_IMAGE_FALLBACK_ON_FAILURE",
    "DOCX_VECTOR_RASTER_ENABLED",
    "DOCX_VECTOR_RASTER_BACKEND",
    "DOCX_VECTOR_RASTER_TIMEOUT",
    "DOCX_VECTOR_RASTER_MAX_SIDE",
    "DOCX_UNRESOLVED_VISUAL_POLICY",
    "DOCX_EMBEDDED_OBJECT_ENABLED",
    "DOCX_EMBEDDED_EXCEL_ENABLED",
    "DOCX_EMBEDDED_PREVIEW_UPLOAD_ENABLED",
    "DOCX_EMBEDDED_FALLBACK_IMAGE",
    "DOCX_EMBEDDED_FAIL_FAST",
    "DOCX_PARAGRAPH_MERGE_ENABLED",
    "DOCX_MERGE_PAGE_MAX_CHARS",
    "DOCX_LONG_DOC_ENABLED",
    "DOCX_LONG_DOC_MIN_BLOCKS",
    "DOCX_LONG_DOC_MIN_CHARS",
    "DOCX_LONG_DOC_MIN_FILE_BYTES",
    "DOCX_LONG_DOC_MIN_IMAGE_ASSETS",
    "DOCX_BODY_BATCH_SIZE",
    "DOCX_IMAGE_BATCH_SIZE",
    "DOCX_LONG_DOC_TEMP_DIR",
    "DOCX_LONG_DOC_KEEP_TEMP_ON_SUCCESS",
    "DOCX_LONG_DOC_KEEP_TEMP_ON_FAILURE",
    "DOCX_IMAGE_QUEUE_ENABLED",
    "DOCX_IMAGE_QUEUE_WORKERS",
    "DOCX_IMAGE_QUEUE_MAX_PENDING",
    "DOCX_IMAGE_QUEUE_STOP_ON_ERROR",
]

# ============ Office 文档转换（LibreOffice）============
# soffice/soffice.exe 的完整路径；留空则按 PATH 和常见安装目录查找。
LIBREOFFICE_PATH: str = os.getenv("LIBREOFFICE_PATH", "")


# 统一转换超时。新变量优先，旧 OFFICE_CONVERT_TIMEOUT 继续兼容。
LIBREOFFICE_TIMEOUT: int = _get_int(
    "LIBREOFFICE_TIMEOUT",
    _get_int("OFFICE_CONVERT_TIMEOUT", 120),
)


OFFICE_CONVERT_TIMEOUT: int = LIBREOFFICE_TIMEOUT


# 统一重试配置，Word 和 Excel 共用。
LIBREOFFICE_MAX_ATTEMPTS: int = _get_int(
    "LIBREOFFICE_MAX_ATTEMPTS",
    3,
)


LIBREOFFICE_RETRY_DELAY_SECONDS: float = _get_float(
    "LIBREOFFICE_RETRY_DELAY_SECONDS",
    0.5,
)


# .doc 是否先用 LibreOffice 转 .docx，再走 DOCX 原生解析。
# False = 跳过 .docx，直接走 .doc -> PDF -> PDF parser。
DOC_CONVERT_TO_DOCX_ENABLED: bool = _get_bool(
    "DOC_CONVERT_TO_DOCX_ENABLED",
    True,
)


# =============== docx 开关 + pdf 兜底 =====================
# 是否启用 DOCX 原生解析
DOCX_NATIVE_PARSE_ENABLED: bool = _get_bool(
    "DOCX_NATIVE_PARSE_ENABLED",
    True,
)


# 原生结果有效文字少于此值时转 PDF
DOCX_NATIVE_MIN_TEXT_CHARS: int = _get_int(
    "DOCX_NATIVE_MIN_TEXT_CHARS",
    20,
)


# 允许被识别为“正文容器”的最大列数
DOCX_NATIVE_CONTAINER_TABLE_MAX_COLUMNS: int = _get_int(
    "DOCX_NATIVE_CONTAINER_TABLE_MAX_COLUMNS",
    1,
)


# 单列表格达到此段数时视为正文容器
DOCX_NATIVE_CONTAINER_TABLE_MIN_PARAGRAPHS: int = _get_int(
    "DOCX_NATIVE_CONTAINER_TABLE_MIN_PARAGRAPHS",
    5,
)


# 单列表格有效字符达到此值时视为正文容器
DOCX_NATIVE_CONTAINER_TABLE_MIN_CHARS: int = _get_int(
    "DOCX_NATIVE_CONTAINER_TABLE_MIN_CHARS",
    300,
)


# 是否启用 DOCX 内嵌图片的 OCR+VLM
DOCX_IMAGE_OCR_VLM_ENABLED: bool = _get_bool(
    "DOCX_IMAGE_OCR_VLM_ENABLED",
    True,
)


# 图片最小边低于此值时跳过
DOCX_IMAGE_MIN_SIDE_PX: int = _get_int(
    "DOCX_IMAGE_MIN_SIDE_PX",
    80,
)


# 图片像素面积低于此值时跳过
DOCX_IMAGE_MIN_AREA_PX: int = _get_int(
    "DOCX_IMAGE_MIN_AREA_PX",
    8000,
)


# 同一图片按内容 hash 去重
DOCX_IMAGE_DEDUP_BY_HASH: bool = _get_bool(
    "DOCX_IMAGE_DEDUP_BY_HASH",
    True,
)


# 新名称：DOCX 图片识别失败时直接终止，不转 PDF。
DOCX_IMAGE_FAIL_FAST: bool = _get_bool(
    "DOCX_IMAGE_FAIL_FAST",
    True,
)


# 兼容旧环境变量，但语义改为严格失败。
DOCX_IMAGE_FALLBACK_ON_FAILURE: bool = _get_bool(
    "DOCX_IMAGE_FALLBACK_ON_FAILURE",
    DOCX_IMAGE_FAIL_FAST,
)


# ============ DOCX EMF/WMF 局部栅格化 ============
# 是否把单张 EMF/WMF 局部转成 PNG；关闭时直接报错，不把原格式送 OCR。
DOCX_VECTOR_RASTER_ENABLED: bool = _get_bool(
    "DOCX_VECTOR_RASTER_ENABLED",
    True,
)


# auto | imagemagick | libreoffice
DOCX_VECTOR_RASTER_BACKEND: str = os.getenv(
    "DOCX_VECTOR_RASTER_BACKEND",
    "auto",
)


# 单张矢量图片转换超时，单位秒。
DOCX_VECTOR_RASTER_TIMEOUT: int = _get_int(
    "DOCX_VECTOR_RASTER_TIMEOUT",
    60,
)


# 输出 PNG 最长边；超过时等比缩小。
DOCX_VECTOR_RASTER_MAX_SIDE: int = _get_int(
    "DOCX_VECTOR_RASTER_MAX_SIDE",
    4000,
)


# 没有可提取图片 relationship 的图形：skip | error。
DOCX_UNRESOLVED_VISUAL_POLICY: str = os.getenv(
    "DOCX_UNRESOLVED_VISUAL_POLICY",
    "skip",
)


# ============ DOCX 内嵌对象处理 ============
# 是否启用 w:object / o:OLEObject 解析。
DOCX_EMBEDDED_OBJECT_ENABLED: bool = _get_bool(
    "DOCX_EMBEDDED_OBJECT_ENABLED",
    True,
)


# 是否把内嵌 Excel 交给 ExcelService.parse()。
DOCX_EMBEDDED_EXCEL_ENABLED: bool = _get_bool(
    "DOCX_EMBEDDED_EXCEL_ENABLED",
    True,
)


# 是否把 OLE 预览图上传 MinIO，仅用于前端回显；不影响表格文本。
DOCX_EMBEDDED_PREVIEW_UPLOAD_ENABLED: bool = _get_bool(
    "DOCX_EMBEDDED_PREVIEW_UPLOAD_ENABLED",
    False,
)


# OLE 解析失败时是否回退预览图 OCR+VLM。
DOCX_EMBEDDED_FALLBACK_IMAGE: bool = _get_bool(
    "DOCX_EMBEDDED_FALLBACK_IMAGE",
    True,
)


# OLE 解析失败且没有可用的预览图时，是否整份失败。
# True：直接报错，禁止静默丢失；False：交给上层 PDF 兜底。
DOCX_EMBEDDED_FAIL_FAST: bool = _get_bool(
    "DOCX_EMBEDDED_FAIL_FAST",
    True,
)


# 是否启用段落合并（标题/正文/编号三级规则）
# 关闭后回到"一个 Word 段落 = 一个元素"的旧行为
DOCX_PARAGRAPH_MERGE_ENABLED: bool = _get_bool(
    "DOCX_PARAGRAPH_MERGE_ENABLED",
    True,
)


# 合并后单块的最大字符数；超过即按 段落 -> 句号 -> 分号 切分（约一页正文）
DOCX_MERGE_PAGE_MAX_CHARS: int = _get_int(
    "DOCX_MERGE_PAGE_MAX_CHARS",
    1200,
)


# ============ DOCX 长文档模式 ============
# 是否启用 DOCX 长文档临时文件与分批处理。
DOCX_LONG_DOC_ENABLED: bool = _get_bool(
    "DOCX_LONG_DOC_ENABLED",
    True,
)


# 长文档判定阈值。以下都是“进入长文档模式”的阈值，不是内容上限。
DOCX_LONG_DOC_MIN_BLOCKS: int = _get_int(
    "DOCX_LONG_DOC_MIN_BLOCKS",
    3000,
)


DOCX_LONG_DOC_MIN_CHARS: int = _get_int(
    "DOCX_LONG_DOC_MIN_CHARS",
    500000,
)


DOCX_LONG_DOC_MIN_FILE_BYTES: int = _get_int(
    "DOCX_LONG_DOC_MIN_FILE_BYTES",
    50 * 1024 * 1024,
)


DOCX_LONG_DOC_MIN_IMAGE_ASSETS: int = _get_int(
    "DOCX_LONG_DOC_MIN_IMAGE_ASSETS",
    50,
)


# 正文批次大小，只控制落盘和日志频率，不限制总元素数量。
DOCX_BODY_BATCH_SIZE: int = _get_int(
    "DOCX_BODY_BATCH_SIZE",
    200,
)


# 图片批次大小，只控制单批处理数量，不限制总图片数量。
DOCX_IMAGE_BATCH_SIZE: int = _get_int(
    "DOCX_IMAGE_BATCH_SIZE",
    10,
)


# 长文档临时目录。
DOCX_LONG_DOC_TEMP_DIR: str = os.getenv(
    "DOCX_LONG_DOC_TEMP_DIR",
    os.path.join(tempfile.gettempdir(), "unstructured_parser", "docx_long_docs"),
)


# 成功后是否保留临时目录。生产建议 False。
DOCX_LONG_DOC_KEEP_TEMP_ON_SUCCESS: bool = _get_bool(
    "DOCX_LONG_DOC_KEEP_TEMP_ON_SUCCESS",
    False,
)


# 失败后是否保留临时目录。只能用于排障，生产建议 False。
DOCX_LONG_DOC_KEEP_TEMP_ON_FAILURE: bool = _get_bool(
    "DOCX_LONG_DOC_KEEP_TEMP_ON_FAILURE",
    False,
)


# ============ DOCX 图片队列 ============
# 是否启用进程内图片任务队列。
# 首次上线可先 False，长文档功能稳定后再开启。
DOCX_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "DOCX_IMAGE_QUEUE_ENABLED",
    True,
)


# 图片 worker 数。VLM 后端是单实例时建议 1。
DOCX_IMAGE_QUEUE_WORKERS: int = _get_int(
    "DOCX_IMAGE_QUEUE_WORKERS",
    1,
)


# 最多允许多少个图片资产等待处理。
# 这不是图片数量上限，只用于背压控制。
DOCX_IMAGE_QUEUE_MAX_PENDING: int = _get_int(
    "DOCX_IMAGE_QUEUE_MAX_PENDING",
    32,
)


# 任一图片资产最终失败后，是否取消其他未完成任务。
# 严格策略下建议 True。
DOCX_IMAGE_QUEUE_STOP_ON_ERROR: bool = _get_bool(
    "DOCX_IMAGE_QUEUE_STOP_ON_ERROR",
    True,
)

