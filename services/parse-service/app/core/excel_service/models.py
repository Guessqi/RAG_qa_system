"""Excel 图片解析的数据结构与常量。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


class XlsxImageKind:
    """Excel 图片来源类型。"""

    FLOATING = "floating"
    WPS_CELL = "wps_cell"
    REMOTE_URL = "remote_url"
    UNKNOWN = "unknown"


@dataclass
class XlsxParseOptions:
    """Excel 图片解析选项；None 表示使用 config 默认值。"""

    enable_images: Optional[bool] = None
    vlm_prompt: Optional[str] = None
    allow_remote: Optional[bool] = None
    table_structure: Optional[bool] = None


@dataclass
class XlsxImageRef:
    """一条 Excel 图片引用及其解析结果。"""

    sheet: str
    sheet_index: int
    row: Optional[int] = None
    col: Optional[int] = None
    order: int = 0
    kind: str = XlsxImageKind.UNKNOWN
    payload: bytes = b""
    mime_type: Optional[str] = None
    raw_ref: Optional[str] = None
    image_id: Optional[str] = None
    error: Optional[str] = None


@dataclass
class XlsxImageState:
    """单次 Excel 解析期间的图片状态。"""

    seen_hashes: set = field(default_factory=set)
    image_index: int = 0
    remote_count: int = 0
    collected_count: int = 0