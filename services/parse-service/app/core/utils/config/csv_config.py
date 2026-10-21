"""Csv 配置。"""

import os

from app.core.utils.env import _get_bool
from ._helpers import _get_list

__all__ = [
    "CSV_ENCODING_CANDIDATES",
    "CSV_DELIMITER",
    "CSV_FIRST_ROW_AS_HEADER",
    "CSV_EMIT_TABLE",
]

# ============ CSV 表格 ============
CSV_ENCODING_CANDIDATES: list[str] = _get_list(
    "CSV_ENCODING_CANDIDATES",
    ["utf-8-sig", "utf-8", "gb18030", "gb2312", "gbk", "big5"],
)


# 显式分隔符；留空则用 csv.Sniffer 在 , ; \t | 之间自动嗅探。
CSV_DELIMITER: str = os.getenv("CSV_DELIMITER", "").strip()


# 首行是否作为表头。
CSV_FIRST_ROW_AS_HEADER: bool = _get_bool(
    "CSV_FIRST_ROW_AS_HEADER",
    True,
)


# true = 产出表格元素（进 reemoon_ai_table，复用表格链路）；
# false = 产出 Markdown 文本元素（进 reemoon_ai_text，与迁移前行为一致）。
CSV_EMIT_TABLE: bool = _get_bool(
    "CSV_EMIT_TABLE",
    True,
)

