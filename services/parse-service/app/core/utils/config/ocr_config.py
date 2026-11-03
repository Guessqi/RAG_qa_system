"""Ocr 配置。"""

import os

from app.core.utils.env import _get_bool, _get_float, _get_int

__all__ = [
    "OCR_ENABLED",
    "OCR_API_URL",
    "OCR_PROVIDER",
    "OCR_API_KEY",
    "OCR_API_KEY_HEADER",
    "OCR_TIMEOUT",
    "OCR_MIN_MATCH_CHARS",
    "OCR_MATCH_IGNORE_PUNCT",
    "OCR_MIN_SCORE",
    "OCR_DROP_PUNCT_ONLY",
    "OCR_DROP_SINGLE_CHAR_IN_TABLE",
    "OCR_DROP_LINES_IN_TABLE_BBOX",
    "OCR_TABLE_LINE_MIN_MATCH_CHARS",
    "OCR_TABLE_LAYOUT_FRAME_MODE",
    "OCR_TABLE_LAYOUT_COLSPAN_RATIO",
    "OCR_TABLE_LAYOUT_AREA_RATIO",
    "OCR_TABLE_LAYOUT_MIN_LINE_CHARS",
    "OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW",
    "OCR_TABLE_LAYOUT_LINE_BBOX_MODE",
    "STRUCTURED_TABLE_DROP_EMPTY_ROWS",
    "OCR_TABLE_LAYOUT_JOIN_LINES",
    "OCR_LINE_MERGE_MODE",
    "OCR_LINE_MERGE_GAP_RATIO",
    "OCR_LINE_MERGE_INDENT_RATIO",
    "OCR_RAW_FILE_MAX_BYTES",
    "OCR_MAX_SIDE",
    "OCR_MAX_IMAGE_BYTES",
    "OCR_MAX_ATTEMPTS",
    "OCR_RETRY_DELAY_SECONDS",
    "OCR_RETRY_BACKOFF",
]

# ============ OCR 服务 ============
OCR_ENABLED: bool = _get_bool('OCR_ENABLED', True)


OCR_API_URL: str = os.getenv('OCR_API_URL', 'http://10.1.85.122:8001/ocr_structure')
OCR_PROVIDER: str = os.getenv('OCR_PROVIDER', 'pp_structure')
OCR_API_KEY: str = os.getenv('OCR_API_KEY', '')
OCR_API_KEY_HEADER: str = os.getenv('OCR_API_KEY_HEADER', 'Authorization')


# 表格与公式识别较慢，超时给足；实测单张小图约 4 秒
OCR_TIMEOUT: int = _get_int('OCR_TIMEOUT', 120)


# 整页 OCR 行与结构化块去重时的最小匹配字符数：
OCR_MIN_MATCH_CHARS: int = _get_int('OCR_MIN_MATCH_CHARS', 4)


# 去重匹配时是否忽略标点（全角/半角、中英文标点一律折算掉）。
OCR_MATCH_IGNORE_PUNCT: bool = _get_bool('OCR_MATCH_IGNORE_PUNCT', True)


# 整页 OCR 行的置信度下限，低于该值直接丢弃；0 = 不过滤
OCR_MIN_SCORE: float = _get_float('OCR_MIN_SCORE', 0.7)


# 整页 OCR 行里"没有任何文字或数字"的纯标点行（/ - · …）直接丢弃
OCR_DROP_PUNCT_ONLY: bool = _get_bool('OCR_DROP_PUNCT_ONLY', True)


# 单字符行若落在表格块 bbox 内则丢弃：
OCR_DROP_SINGLE_CHAR_IN_TABLE: bool = _get_bool('OCR_DROP_SINGLE_CHAR_IN_TABLE', True)


# 整页 OCR 的行，若落在 table 块 bbox 内、且文本已出现在该表格 HTML 里，判为重复剔除。
OCR_DROP_LINES_IN_TABLE_BBOX: bool = _get_bool('OCR_DROP_LINES_IN_TABLE_BBOX', True)


# 上述剔除的最短匹配字数。1 字极易误伤（印章里的"绿"、页码"1"），默认要求 >= 2 字
OCR_TABLE_LINE_MIN_MATCH_CHARS: int = _get_int('OCR_TABLE_LINE_MIN_MATCH_CHARS', 2)


# off   = 不还原版面框，保留原 table 元素
# keep  = 旧行为，整框合成一条
# split = 旧行为，每个非空行一条
# merge = 新行为，先展开为文本单元，再走 PDF 二次合并器
OCR_TABLE_LAYOUT_FRAME_MODE: str = os.getenv('OCR_TABLE_LAYOUT_FRAME_MODE', 'merge')


# 判据一：colspan 属性值合计 / 行数。实测版面框 2.13~3.88，真表格 0.31
OCR_TABLE_LAYOUT_COLSPAN_RATIO: float = _get_float('OCR_TABLE_LAYOUT_COLSPAN_RATIO', 1.5)


# 判据二：表格 bbox 面积 / 页面积。实测版面框 92%~100%，真表格 62%
OCR_TABLE_LAYOUT_AREA_RATIO: float = _get_float('OCR_TABLE_LAYOUT_AREA_RATIO', 0.7)


# 还原成正文时，短于该长度的行丢弃（表格里常见空的合并格）
OCR_TABLE_LAYOUT_MIN_LINE_CHARS: int = _get_int('OCR_TABLE_LAYOUT_MIN_LINE_CHARS', 2)


OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW: float = _get_float('OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW', 2.5)


OCR_TABLE_LAYOUT_LINE_BBOX_MODE: str = os.getenv(
    'OCR_TABLE_LAYOUT_LINE_BBOX_MODE', 'interpolate'
)


STRUCTURED_TABLE_DROP_EMPTY_ROWS: bool = _get_bool(
    'STRUCTURED_TABLE_DROP_EMPTY_ROWS', True
)


# 版面框展开成行后，是否把被 <tr> 切开的整句并回一段。
OCR_TABLE_LAYOUT_JOIN_LINES: bool = _get_bool('OCR_TABLE_LAYOUT_JOIN_LINES', True)


# 整体 OCR 的逐行元素是否合并成段落级元素（避免每行各占一个 {} 元素）
OCR_LINE_MERGE_MODE: str = os.getenv('OCR_LINE_MERGE_MODE', 'paragraph')


# 相邻行间距 <= 行高 × 此系数才并入同一段
OCR_LINE_MERGE_GAP_RATIO: float = _get_float('OCR_LINE_MERGE_GAP_RATIO', 0.8)


# 相邻行左边界偏差 <= 行高 × 此系数才并入同一段（防跨栏/跨单元格误合）
OCR_LINE_MERGE_INDENT_RATIO: float = _get_float('OCR_LINE_MERGE_INDENT_RATIO', 1.2)


# ============ 图片处理 ============
# 缩放前原文件硬上限：防止超大文件被整体读入内存或 PIL 解压炸弹。0=不限制。
OCR_RAW_FILE_MAX_BYTES: int = _get_int(
    'OCR_RAW_FILE_MAX_BYTES',
    100 * 1024 * 1024,
)


OCR_MAX_SIDE: int = _get_int('OCR_MAX_SIDE', 4000)


OCR_MAX_IMAGE_BYTES: int = _get_int('OCR_MAX_IMAGE_BYTES', 20 * 1024 * 1024)


# ============ 图片文本识别（OCR）失败重试 ============
OCR_MAX_ATTEMPTS: int = _get_int('OCR_MAX_ATTEMPTS', 3)


OCR_RETRY_DELAY_SECONDS: float = _get_float('OCR_RETRY_DELAY_SECONDS', 1.0)


OCR_RETRY_BACKOFF: float = _get_float('OCR_RETRY_BACKOFF', 2.0)

