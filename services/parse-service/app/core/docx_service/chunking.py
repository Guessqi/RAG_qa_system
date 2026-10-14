

import logging
from typing import Any, Dict, List, Optional

from app.core.utils import config

# logger = logging.getLogger(__name__)

# 句末标点：不含英文句点，避免切断 3.2.1 这类编号
_SENTENCE_MARKS = "。！？!?"
# 分句标点
_CLAUSE_MARKS = "；;"


class DocxParagraphMerger:
    """把逐段文本合并成适合下游检索的块。"""
    """DOCX 段落合并与超长切分。

    三级规则：
        一级 样式/大纲级别  标题与正文分流，标题独立成块；
        二级 编号前缀      同层不合并、跨层合并，无编号段落并入当前块；
        三级 超长切分      单块超过一页时按 段落 -> 句号 -> 分号 切分。
    """

    def __init__(self, options=None):
        """初始化合并器。"""
        self._options = options
        # 已定稿的输出元素
        self._units: List[Dict[str, Any]] = []
        # 当前正在累积的块
        self._block: List[Dict[str, Any]] = []
        # 最近一个带编号段落的层级
        self._root_depth: Optional[int] = None

    def add(self, unit: Dict[str, Any]) -> None:
        """追加一个单元；文本单元参与合并，图片等单元作为分界。"""
        if unit.get("kind") != "text":
            # 图片等非文本单元：先把当前块落地，再原样输出该单元
            self._close_block()
            self._units.append(unit["item"])
            return

        if not self._merge_enabled():
            self._close_block()
            self._units.append(self._to_element([unit]))
            return

        if unit.get("role") == "title":
            # 一级规则：标题独立成块
            self._close_block()
            self._units.extend(self._split_oversize(self._to_element([unit])))
            return

        # 二级规则：回到当前块根条目的同级或上层时另起一块
        if self._block and self._starts_new_block(unit.get("depth")):
            self._close_block()

        self._block.append(unit)

        # 块内第一个带编号段落决定根层级
        if self._root_depth is None and unit.get("depth") is not None:
            self._root_depth = unit["depth"]

    def flush(self) -> List[Dict[str, Any]]:
        """输出全部结果并清空缓冲区。"""
        self._close_block()
        units, self._units = self._units, []
        return units

    def flush_if_needed(self, batch_size: int) -> List[Dict[str, Any]]:
        """达到批次阈值时输出；阈值只控制落盘频率，不限制总量。"""
        if batch_size <= 0 or len(self._units) < batch_size:
            return []
        return self.flush()

    # ---------- 内部实现 ----------

    @staticmethod
    def _merge_enabled() -> bool:
        """段落合并总开关。"""
        return bool(getattr(config, "DOCX_PARAGRAPH_MERGE_ENABLED", True))

    def _starts_new_block(self, depth: Optional[int]) -> bool:
        """按当前块根层级判断是否另起一块。"""
        # 无编号正文：始终并入当前块
        if depth is None:
            return False

        # 当前块还没有根层级：后续段落先并入
        if self._root_depth is None:
            return False

        # 只与根层级比较，不再与上一个同级条目比较
        return depth <= self._root_depth

    def _close_block(self) -> None:
        """把当前块定稿，必要时按长度切分。"""
        if not self._block:
            return

        block, self._block = self._block, []
        root_depth, self._root_depth = self._root_depth, None
        self._units.extend(
            self._split_oversize(
                self._to_element(block, root_depth=root_depth)
            )
        )

    def _to_element(self, block: List[Dict[str, Any]],root_depth:Optional[int] = None) -> Dict[str, Any]:
        """把同一块的多个段落合并成一条元素。"""
        first = block[0]
        text = "\n".join((u.get("text") or "") for u in block if u.get("text"))

        metadata = dict(first.get("metadata") or {})
        metadata["docx_merge_role"] = first.get("role") or "body"
        metadata["docx_merge_source_paragraphs"] = len(block)
        metadata["docx_merge_rule"] = "root_subtree"

        if first.get("heading_level"):
            metadata["docx_heading_level"] = first["heading_level"]
        if first.get("depth") is not None:
            metadata["docx_merge_depth"] = first["depth"]
        if root_depth is not None:
            metadata["docx_merge_root_depth"] = root_depth
        if first.get("numbering"):
            metadata["docx_numbering_prefix"] = first["numbering"]

        return {
            "kind": "text",
            "element_type": "text",
            "type": first.get("type") or "NarrativeText",
            "content_type": "text",
            "text": text,
            "metadata": metadata,
        }

    def _split_oversize(self, unit: Dict[str, Any]) -> List[Dict[str, Any]]:
        """三级规则：超长块按 段落 -> 句号 -> 分号 切分。"""
        if bool(getattr(config, "CHUNKING_ENABLED", False)):
            # 统一字符切片开启时，DOCX 只负责结构合并；
            # 最终硬上限、软上限和 overlap 全部交给公共 chunker。
            return [unit]

        limit = int(getattr(config, "DOCX_MERGE_PAGE_MAX_CHARS", 1200) or 0)
        text = unit.get("text") or ""

        if limit <= 0 or len(text) <= limit:
            return [unit]

        pieces = split_oversize_text(text, limit)
        if len(pieces) <= 1:
            return [unit]

        result: List[Dict[str, Any]] = []
        total = len(pieces)
        for index, piece in enumerate(pieces):
            metadata = dict(unit.get("metadata") or {})
            metadata["docx_split_index"] = index
            metadata["docx_split_total"] = total

            result.append({
                "kind": "text",
                "element_type": "text",
                "type": unit.get("type") or "NarrativeText",
                "content_type": "text",
                "text": piece,
                "metadata": metadata,
            })

        return result

    


def split_oversize_text(text: str, limit: int) -> List[str]:
    """按 段落 -> 句号 -> 分号 的优先级贪心切分，每片不超过 limit 字。"""
    pieces: List[str] = []
    rest = text
    # 切点必须落在窗口后半段，避免切出碎块
    min_cut = max(1, int(limit * 0.5))

    while len(rest) > limit:
        window = rest[:limit]
        cut = _find_cut(window, ("\n", _SENTENCE_MARKS, _CLAUSE_MARKS), min_cut)

        if cut <= 0:
            # 三种分隔符都没命中：在阈值处硬切
            cut = limit

        pieces.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()

    if rest.strip():
        pieces.append(rest.strip())

    return [piece for piece in pieces if piece]


def _find_cut(window: str, separator_groups, min_cut: int) -> int:
    """按分隔符优先级从后往前找切点，返回切点之后的下标。"""
    for marks in separator_groups:
        for index in range(len(window) - 1, min_cut - 1, -1):
            if window[index] in marks:
                return index + 1
    return -1
