"""Markdown 图片解析的数据结构与常量。"""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


class MdImageKind:
    """图片引用来源类型。"""

    DATA_URI = "data_uri"        # ![alt](data:image/png;base64,...)
    LOCAL_FILE = "local_file"    # ![alt](./img/a.png) / ![alt](C:\img\a.png)
    REMOTE_URL = "remote_url"    # ![alt](https://host/a.png)
    DEFERRED_ASSET = "deferred_asset"  # reemoon-asset://{occurrence_index}
    UNRESOLVED = "unresolved"    # 未知 scheme / 文件不存在 / 超限 / 远程被禁用


@dataclass
class MdParseOptions:
    """Md 解析选项；None 表示取 config 默认值，与 DocxParseOptions 风格一致。"""

    enable_images: Optional[bool] = None   # None -> config.MD_IMAGE_OCR_VLM_ENABLED
    vlm_prompt: Optional[str] = None       # None -> config.MD_IMAGE_VLM_PROMPT
    allow_remote: Optional[bool] = None    # None -> config.MD_IMAGE_ALLOW_REMOTE
    upload_images: Optional[bool] = None   # None -> config.MD_IMAGE_UPLOAD_ENABLED
    use_retry: Optional[bool] = None       # None -> config.MD_IMAGE_RECOGNIZE_WITH_RETRY
    source_offset: int = 0                 # 外部增量解析时复用的起始图片序号
    heading_path: list[str] = field(default_factory=list)
    segment_index: int = 0
    segment_start_line: int = 0
    segment_end_line: int = 0


@dataclass
class MdImageRef:
    """一条 Markdown 图片引用及其解析结果。"""

    index: int
    alt: str
    raw_ref: str                       # 引用原始内容（URL / 路径 / data URI）
    kind: str = MdImageKind.UNRESOLVED
    payload: bytes = b""               # 解析成功后的图片字节
    mime_type: Optional[str] = None
    path: Optional[str] = None         # 本地文件解析后的绝对路径
    occurrence_index: int = -1         # MD 导入阶段图片出现顺序
    error: Optional[str] = None


@dataclass
class MdImageState:
    """单次 Markdown 解析过程中的图片状态。"""

    seen_hashes: set = field(default_factory=set)   # 内容 hash 去重
    image_index: int = 0                            # 写入 metadata 的图片序号
    remote_count: int = 0                           # 远程图片计数（限额用）
    stats: Dict[str, Any] = field(default_factory=dict)
