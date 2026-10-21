"""TXT 解析的数据结构与常量。"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class TxtParseOptions:
    """TXT 解析选项；None 表示取 config 默认值，与 MdParseOptions 风格一致。"""

    encoding_candidates: Optional[List[str]] = None   # None -> config.TXT_ENCODING_CANDIDATES
    source_filename: Optional[str] = None             # 原始文件名，写入 metadata.filename


@dataclass
class TxtParseResult:
    """TXT 解析结果汇总，供日志与后续扩展使用。"""

    items: List[Dict[str, Any]] = field(default_factory=list)
    text_length: int = 0
    paragraph_count: int = 0