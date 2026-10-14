"""摄入链路的公共数据模型：元素（Element）与文档标识。

对齐来源（只读参考，未修改）：
    D:\\Code\\reemoon-ai-develop\\unstructured_parser\\app\\core\\unstructured_parser.py:156-164
    D:\\Code\\reemoon-ai-develop\\reemoon-ai-sys\\app\\ai\\ingest\\file_parser.py:17-24

解析侧的元素 schema 是::

    {"doc_id": None, "element_id": "0", "parent_id": None,
     "type": "NarrativeText", "content_type": "text", "text": "...", "metadata": {...}}

本包把它固化成强类型模型，作为四个微服务之间唯一的传输形态。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# 元素类型 -> Milvus collection 的映射（对齐 milvus_schema.py:9-14）
ELEMENT_TYPE_TO_COLLECTION: dict[str, str] = {
    "text": "reemoon_ai_text",
    "code": "reemoon_ai_code",
    "table": "reemoon_ai_table",
    "image": "reemoon_ai_image",
}
DEFAULT_COLLECTION = ELEMENT_TYPE_TO_COLLECTION["text"]
ALL_COLLECTIONS: list[str] = list(ELEMENT_TYPE_TO_COLLECTION.values())

ElementType = Literal["text", "code", "table", "image"]

# 解析侧 content_type -> 主服务 element_type 的映射
# （对齐 file_parser.py:437-445）
CONTENT_TYPE_TO_ELEMENT_TYPE: dict[str, str] = {
    "table": "table",
    "image": "image",
    "code": "code",
}
DEFAULT_ELEMENT_TYPE = "text"


class Element(BaseModel):
    """一个解析元素（解析服务的输出 / 过滤与切片的输入）。

    `element_id` 是**文档内全局连续序号**，由解析侧 `_renumber_items` 生成
    （chunk_service.py:383-399），它是下游 `chunk_index` 的唯一来源，
    因此过滤与切片环节**必须保持它不变**（只允许删除元素，不允许重排）。
    """

    model_config = ConfigDict(extra="allow")

    element_id: str = Field(description="文档内全局序号，字符串形式")
    content_type: ElementType = Field(description="元素类型，决定进哪个 collection")
    text: str = Field(default="", description="元素正文")
    type: str = Field(
        default="CompositeElement",
        description="解析器原始类型名，最终落到 metadata.original_type",
    )
    doc_id: str | None = Field(default=None, description="文档 ID，通常由主链路回填")
    parent_id: str | None = Field(default=None, description="父元素 ID；当前实现恒为 None")
    metadata: dict[str, Any] = Field(default_factory=dict)

    def element_type(self) -> str:
        """主服务口径的元素类型（等价于 file_parser.py 的 element_type）。"""
        return CONTENT_TYPE_TO_ELEMENT_TYPE.get(self.content_type, DEFAULT_ELEMENT_TYPE)

    def collection(self) -> str:
        return ELEMENT_TYPE_TO_COLLECTION.get(self.element_type(), DEFAULT_COLLECTION)


def counts_by_type(elements: list[Element]) -> dict[str, int]:
    """元素类型统计（切片前的元素粒度）。"""
    counts: dict[str, int] = {}
    for element in elements:
        key = element.element_type()
        counts[key] = counts.get(key, 0) + 1
    return counts


# 解析侧打完标记后写入的字段（对齐 unstructured_parser 的
# mark_pre_chunked_chunks / _apply_ppt_chunking）
PARSER_CHUNKING_OWNER = "unstructured_parser"

# 解析侧元素的**实际**上限。注意：它**不等于** `CHUNKING_MAX_CHARACTERS`。
#
# ## 为什么必须比 `max_characters` 宽（实测推导，不是拍脑袋）
#
# 1. **邻居上下文叠加**：解析侧的 `_attach_context` 会把"前一个块的尾部 +
#    后一个块的头部"写进**正式 text**（`chunking/chunk_service.py::_overlay_neighbor_text`），
#    默认 `CHUNKING_CONTEXT_NEIGHBOR_CHARS = 100`，两侧共 +200 字符。
#    所以 `text` 可以到 `max_characters + 2*neighbor`，而**它仍是合法切片**。
# 2. **表格的自适应兜底窗口**：宽表列分组失败时
#    （`metadata['table_column_group_failed']`），`_table_chunk_options` 会把窗口抬到
#    `CHUNKING_TABLE_MAX_CHARACTERS`（默认 2000），再加同样的 +200 叠加。
#
# 实测（`scripts/measure_parser_chunking_params.py`，真实 unstructured 分块器）：
#
#     max_characters=600 → 227 个块，长度 均值 623 / 中位 662 / **最大 801**
#     表格（table_column_group_failed=True）→ 7 个块，**6 个超过 600**，最大 1552
#
# 因此：
#   * text/code 用 **1000**：高于实测上限 801 留出余量，又低于下游 `TextTruncator`
#     的 1200 —— 保证"会被静默截断的元素"仍然被守卫拦住；
#   * table 用 **2400**：等于解析侧表格窗口 2000 + 邻居叠加 200 + 余量。
DEFAULT_PARSER_CHUNK_MAX_CHARS = 1000

# 按元素类型的上限覆盖（表格的窗口更大，见上）。
DEFAULT_PARSER_CHUNK_MAX_CHARS_BY_TYPE: dict[str, int] = {"table": 2400}


class ParserChunkContractError(ValueError):
    """解析侧未按契约完成切片：有元素超过了解析侧切片上限。

    见 :func:`mark_parser_chunked` 的说明 —— 这是为了让"静默截断"变成响亮失败。
    """


def mark_parser_chunked(
    elements: list[Element],
    *,
    max_chars: int | None = DEFAULT_PARSER_CHUNK_MAX_CHARS,
    max_chars_by_type: dict[str, int] | None = None,
) -> int:
    """把「已由解析侧切片完成」这一事实**统一标注**到所有元素上。

    ## 为什么需要它

    真实解析服务对**所有格式**都调用了 ``_apply_chunking``
    （``unstructured_parser/app/core/unstructured_parser.py:63-167``：
    pdf / 图片 / doc / docx / ppt / md / txt / xlsx 以及 else 分支，**每个分支最后都
    落到 ``_apply_chunking``**），因此它返回的**每一个元素都已经是解析侧的最终切片**。

    但解析服务只在**两个出口**打了标记：``mark_pre_chunked_chunks``（仅 Markdown）
    与 ``_apply_ppt_chunking``（仅 PPT）。于是其余格式（pdf/docx/xlsx/图片/txt）回到
    主链路后会被**再切一遍**，造成两类确定的故障：

    1. **单元素文档被硬闸门拒绝** —— 一个元素被切成多块，多块继承同一个
       ``element_id`` → 下游「解析侧全局序号重复」闸门整篇拒收（重试无解）；
    2. **ASCII 密集文本被静默截断** —— 二次切片的预算是 512 **token**，而
       ``TextTruncator`` 的上限是 1200 **字符**；ASCII 下 512 token ≈ 2048 字符，
       于是每块被砍到 1200（实测 10 MB 单元素净丢失 21.6%）。

    统一标注后，下游不再二次切片，上述两类问题同时消失；切片语义收敛为
    **唯一一次、由解析侧的语义切片器（``by_title`` + 表格感知）完成**。

    ## 为什么要校验 ``max_chars``（重要）

    标注本身是"我断言解析侧已经切好了"。如果这个断言不成立
    （例如解析服务那边把 ``CHUNKING_ENABLED`` 关了，或将来新增了忘记切片的分支），
    后果是**元素被下游的 ``TextTruncator`` 静默截到 1200 字符** —— 静默丢内容，
    是最难发现的一类故障。

    所以这里在标注前先校验，超过上限就抛 :class:`ParserChunkContractError`，
    把静默截断变成**响亮失败**，并在消息里给出两条处置建议。

    Args:
        elements: 解析服务返回的元素。
        max_chars: 默认上限（``None`` 关闭校验，仅测试用）。
        max_chars_by_type: 按元素类型覆盖上限，默认
            :data:`DEFAULT_PARSER_CHUNK_MAX_CHARS_BY_TYPE`（``table -> 2400``）。
            传空 dict 可退回"一刀切"。

    Returns:
        本次**新标注**的元素个数。

    Raises:
        ParserChunkContractError: 存在超过对应上限的元素。
    """
    limits = (
        DEFAULT_PARSER_CHUNK_MAX_CHARS_BY_TYPE
        if max_chars_by_type is None
        else max_chars_by_type
    )
    if max_chars:
        oversized = [
            (index, element.element_type(), len(element.text or ""),
             int(limits.get(element.element_type(), max_chars)))
            for index, element in enumerate(elements)
            if len(element.text or "") > int(limits.get(element.element_type(), max_chars))
        ]
        if oversized:
            preview = ", ".join(f"#{i}/{t}({n}>{cap})" for i, t, n, cap in oversized[:5])
            raise ParserChunkContractError(
                "解析侧未按契约完成切片："
                f"{len(oversized)}/{len(elements)} 个元素超过其类型上限（{preview}）。"
                "直接把未切片的元素标为 pre_chunked 会被下游 TextTruncator "
                "静默截到 1200 字符，故此处拒绝继续。"
                "请二选一：①在解析服务侧确认 CHUNKING_ENABLED=true 且该格式走了 "
                "_apply_chunking；②若该格式确实不切片，请相应调大 "
                "INGEST_PARSER_CHUNK_MAX_CHARS、或关闭 "
                "INGEST_UNIFY_PARSER_CHUNKING 让下游承担切片。"
            )

    changed = 0
    for element in elements:
        metadata = element.metadata if isinstance(element.metadata, dict) else {}
        element.metadata = metadata
        if not _is_truthy(metadata.get("pre_chunked")):
            metadata["pre_chunked"] = True
            changed += 1
        if not str(metadata.get("chunking_owner") or "").strip():
            metadata["chunking_owner"] = PARSER_CHUNKING_OWNER
    return changed


def _is_truthy(value: object) -> bool:
    """兼容 bool / 1 / "true" / "yes" 等 JSON 序列化差异。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "t"}
