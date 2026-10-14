"""公共图片任务队列的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ImageOccurrence:
    """同一图片资产在文档中的一次出现。"""

    occurrence_id: str
    asset_id: str
    order_key: str
    image_index: int
    ref: Dict[str, Any]
    context: Dict[str, Any]
    placeholder: Dict[str, Any]


@dataclass
class ImageAssetResult:
    """资产级上传与识别结果。"""

    asset_id: str
    items: List[Dict[str, Any]]
    upload_meta: Dict[str, Any]
    failures: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[BaseException] = None
