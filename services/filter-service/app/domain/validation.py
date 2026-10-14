"""表格硬校验：把入库侧（ingest）的三条硬校验前置到过滤阶段。

**原样移植**，唯一来源（只读参考，未修改）：
    ``D:\\Code\\reemoon-ai-develop\\reemoon-ai-sys\\app\\ai\\ingest\\ingest_file.py:921-968``
    （``_build_table_nodes`` 内的「硬校验 1/2/3」）

原逻辑在**入库侧**：校验失败直接 ``raise RuntimeError`` 让整单重试。过滤服务里
入库还没发生，因此本模块把它实现成**校验函数**，由 ``FilterSettings`` 决定处置：

    * ``reject_on_table_validation_error = False``（默认）→ 产出 ``Warning_``，
      元素原样保留（"返回警告"）；
    * ``reject_on_table_validation_error = True`` → 产出 ``Warning_`` 并丢弃该元素
      （``FilterStats.rejected += 1``，对应原逻辑"拒绝入库"）；
    * ``strict_table_batch = True``（默认）→ 硬校验 3（一进一出）不成立时直接抛
      ``RuntimeError``，与源实现一致（这是流程级不变量，不该被静默忽略）。

三条校验逐条对应：

硬校验 1（ingest_file.py:921-932）
    ``text.strip()`` 非空；且 ``text.lower()`` 必须含 ``"<table"``。
硬校验 2（ingest_file.py:934-952）
    ``metadata["table_text"]``：None 视作 ``""``；**必须是非空 str**（非 str → 类型非法）；
    strip 后非空；且不得被 ``TABLE_HTML_TAG_RE`` 命中（即不含表格结构 HTML 标签）。
硬校验 3（ingest_file.py:963-968）
    一个入参 doc 必须对应一个 node；过滤侧对应"输入元素数 == 输出元素数"。

校验顺序与源实现一致：**首个失败即返回**（源实现是首个失败即 raise）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ingest_contracts import Element, Warning_

from .cleaner import normalize_content_type
from .constants import TABLE_HTML_TAG_RE

__all__ = [
    "TABLE_CHECK_EMPTY_TEXT",
    "TABLE_CHECK_NOT_HTML",
    "TABLE_CHECK_TABLE_TEXT_EMPTY",
    "TABLE_CHECK_TABLE_TEXT_HTML",
    "TABLE_CHECK_TABLE_TEXT_TYPE",
    "TABLE_CHECK_NODE_COUNT",
    "TableValidationIssue",
    "validate_one_to_one",
    "validate_table_element",
]

# 校验项标识（= 源实现中三条 RuntimeError 的语义）
TABLE_CHECK_EMPTY_TEXT = "table_empty_text"
TABLE_CHECK_NOT_HTML = "table_text_not_html"
TABLE_CHECK_TABLE_TEXT_TYPE = "table_text_type_invalid"
TABLE_CHECK_TABLE_TEXT_EMPTY = "table_text_missing"
TABLE_CHECK_TABLE_TEXT_HTML = "table_text_contains_html"
TABLE_CHECK_NODE_COUNT = "table_node_count_mismatch"


@dataclass(frozen=True)
class TableValidationIssue:
    """一条表格校验失败。"""

    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_warning(self) -> Warning_:
        """转换成共享契约的 ``Warning_``（stage 固定为 ``filter``）。"""
        return Warning_(
            stage="filter",
            message=self.message,
            detail={"code": self.code, **self.detail},
        )


def _locator(index: int | None, document_id: str | None, element_id: str | None) -> str:
    """对齐源实现的 locator 文案（ingest_file.py:916-919）。

    源用 ``chunk_id``，过滤阶段还没有 chunk（切片是下一阶段），因此换成
    ``element_id`` —— 元素序号同样能唯一定位，且它正是下游 chunk_index 的来源。
    """
    return (
        f"index={index if index is not None else '-'}, "
        f"document_id={document_id or '-'}, "
        f"element_id={element_id or '-'}"
    )


def validate_table_element(
    element: Element,
    *,
    text: str | None = None,
    index: int | None = None,
    document_id: str | None = None,
) -> TableValidationIssue | None:
    """对单个 table 元素执行硬校验 1 / 硬校验 2。

    返回 ``None`` 表示通过；否则返回**首个**失败项（等价源实现的首个 raise）。

    ``text`` 允许显式传入（service 传的是已按 ``_normalize_elements`` 规则
    ``str(content).strip()`` 归一化后的正文）；不传则用 ``element.text``。
    """
    locator = _locator(index, document_id, element.element_id)
    normalized_text = (element.text if text is None else text).strip()

    # 硬校验 1：表格 text 必须是带表格结构的 HTML。
    # 空块或已被剥成纯文本的块直接拒绝入库，避免脏数据落库。
    if not normalized_text:
        return TableValidationIssue(
            code=TABLE_CHECK_EMPTY_TEXT,
            message=f"[filter] table 切片内容为空，拒绝入库: {locator}",
            detail={"element_id": element.element_id, "index": index},
        )
    if "<table" not in normalized_text.lower():
        return TableValidationIssue(
            code=TABLE_CHECK_NOT_HTML,
            message=(
                f"[filter] table 切片不是 HTML 表格，拒绝入库: {locator}, "
                f"text={normalized_text[:80]!r}"
            ),
            detail={
                "element_id": element.element_id,
                "index": index,
                "text_head": normalized_text[:80],
            },
        )

    # 硬校验 2：dense 输入必须是不含 HTML 的纯文本，且不能为空。
    # 缺失（老解析结果 / 空续块）说明解析侧分块异常，宁让整单重试也不落脏数据。
    metadata = element.metadata if isinstance(element.metadata, dict) else {}
    raw_dense_text = metadata.get("table_text")
    if raw_dense_text is None:
        raw_dense_text = ""
    if not isinstance(raw_dense_text, str):
        return TableValidationIssue(
            code=TABLE_CHECK_TABLE_TEXT_TYPE,
            message=(
                f"[filter] table_text 类型非法，期望 str: {locator}, "
                f"type={type(raw_dense_text).__name__}"
            ),
            detail={
                "element_id": element.element_id,
                "index": index,
                "table_text_type": type(raw_dense_text).__name__,
            },
        )
    dense_text = raw_dense_text.strip()
    if not dense_text:
        return TableValidationIssue(
            code=TABLE_CHECK_TABLE_TEXT_EMPTY,
            message=f"[filter] table 缺少非空 table_text，拒绝入库: {locator}",
            detail={"element_id": element.element_id, "index": index},
        )
    if TABLE_HTML_TAG_RE.search(dense_text):
        return TableValidationIssue(
            code=TABLE_CHECK_TABLE_TEXT_HTML,
            message=(
                f"[filter] table_text 仍含表格 HTML 标签，拒绝向量化: {locator}"
            ),
            detail={"element_id": element.element_id, "index": index},
        )

    return None


def validate_one_to_one(
    input_count: int,
    output_count: int,
    *,
    element_type: str = "table",
) -> TableValidationIssue | None:
    """硬校验 3：一个入参 doc 必须对应一个 node，不允许多出或丢失。（963-968）

    过滤阶段允许**空内容元素被丢弃**（``_normalize_elements`` 规则），因此调用方
    应传 ``output_count = len(输出元素) + dropped_empty + rejected``；
    这样"多出/丢失"才真正意味着流程 bug。
    """
    if output_count == input_count:
        return None
    return TableValidationIssue(
        code=TABLE_CHECK_NODE_COUNT,
        message=(
            f"[filter] {element_type} 节点数与输入不一致: "
            f"docs={input_count}, nodes={output_count}"
        ),
        detail={
            "element_type": normalize_content_type(element_type) or element_type,
            "input_count": input_count,
            "output_count": output_count,
        },
    )
