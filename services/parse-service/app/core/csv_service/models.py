"""CSV 解析的数据结构与常量。"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class CsvParseOptions:
    """CSV 解析选项；None 表示取 config 默认值。"""

    encoding_candidates: Optional[List[str]] = None   # None -> config.CSV_ENCODING_CANDIDATES
    delimiter: Optional[str] = None                   # None -> 自动嗅探（config.CSV_DELIMITER）
    first_row_as_header: Optional[bool] = None        # None -> config.CSV_FIRST_ROW_AS_HEADER
    emit_table: Optional[bool] = None                 # None -> config.CSV_EMIT_TABLE
    source_filename: Optional[str] = None


@dataclass
class CsvParseResult:
    """CSV 解析结果汇总。"""

    items: List[Dict[str, Any]] = field(default_factory=list)
    row_count: int = 0        # 数据行数（不含表头）
    column_count: int = 0
    delimiter: str = ","
    has_header: bool = True