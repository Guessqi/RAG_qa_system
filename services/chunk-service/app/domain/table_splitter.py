"""表格 HTML 行感知切分（``TableRowSplitter`` 移植）。

**忠实移植**（只读参考，未做任何修改）：
    ``reemoon-ai-sys/app/ai/ingest/table_splitter.py``（全文 131 行）

普通 ``SentenceSplitter`` 按字符切 HTML 会切坏标签；本模块按 ``<tr>`` 行切分，
并在每个分片里重复表头，保证每个分片都是合法 ``<table>``。

与原实现的差异（**仅接口形态**，语义逐条对齐）：
  * 原类是 llama_index 的 ``TransformComponent``（``__call__(nodes) -> nodes``），
    本模块是**纯 python**：既能按 ``split_text(content) -> list[str]`` 单独使用，
    也保留等价的节点级 ``__call__(nodes) -> list[TextNode]``；
  * ``_clone_with`` 由 ``node.__class__.from_dict(node.to_dict())`` 改为
    ``node.__class__(text=..., metadata=...)``（本服务的轻量节点只有 text/metadata
    两个字段，克隆语义与"整节点深拷贝后 set_content"一致）。

**完全保留**：``_ROW_RE`` / ``_THEAD_RE`` / ``_HEADER_ROW_RE`` 三个正则、
``_to_header_row`` / ``_split_rows`` / ``_wrap`` / ``_plain_cells``、
表头来源优先级（``<thead>`` → 首行匹配 ``_HEADER_ROW_RE`` → ``first_row_as_header``
把首行 td→th）、按 ``<tr>`` 贪心装箱的循环、以及三处 ``ValueError`` 的触发条件与文案。
配置语义 ``max_chars`` / ``repeat_header`` / ``first_row_as_header`` / ``require_header``
默认值与原实现一致。
"""

from __future__ import annotations

import re
from typing import Any, Sequence

_ROW_RE = re.compile(r"<tr[^>]*>.*?</tr>", re.S | re.I)
_THEAD_RE = re.compile(r"<thead[^>]*>(.*?)</thead>", re.S | re.I)
_HEADER_ROW_RE = re.compile(
    r"<tr[^>]*>(?:(?!</tr>).)*?<th[^>]*>.*?</th>.*?</tr>",
    re.S | re.I,
)


def _to_header_row(row_html: str) -> str:
    """把一行 <td> 单元格转成 <th>，供重复表头使用。"""
    row = re.sub(r"<td\b", "<th", row_html, flags=re.I)
    row = re.sub(r"</td\s*>", "</th>", row, flags=re.I)
    return row


def _split_rows(
    html: str,
    first_row_as_header: bool = True,
) -> tuple[str, list[str]]:
    """拆出表头 HTML 与数据行 HTML 列表。

    Excel 经 partition_xlsx 出来的 text_as_html 没有 <thead>/<th>，
    所以默认把第 1 行当表头（first_row_as_header=True）。
    """
    thead_match = _THEAD_RE.search(html)
    rows = _ROW_RE.findall(html)

    if thead_match:
        header = thead_match.group(0)
        rows = rows[1:] if rows and rows[0] in header else rows
        return header, rows

    if rows and _HEADER_ROW_RE.match(rows[0]):
        return f"<thead>{_to_header_row(rows[0])}</thead>", rows[1:]

    if rows and first_row_as_header:
        return f"<thead>{_to_header_row(rows[0])}</thead>", rows[1:]

    return "", rows


def _wrap(header: str, rows: list[str]) -> str:
    body = "".join(rows)
    return f"<table>{header}<tbody>{body}</tbody></table>"


def _plain_cells(html: str) -> str:
    """去标签并压缩空白，用于判断表头文本是否出现在片段里。"""
    text = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", "", text)


class TableRowSplitter:
    """按行把超大表格 HTML 拆成多个合法片段。

    硬性要求：每个输出片段都必须包含表头。
    """

    # 默认值与 table_splitter.py:71-76 一致
    max_chars: int = 2000
    repeat_header: bool = True
    # Excel 的 text_as_html 没有 <thead>/<th>，默认把第 1 行当表头。
    first_row_as_header: bool = True
    # True = 输出片段缺表头时直接报错，绝不输出无表头的表格切片。
    require_header: bool = True

    def __init__(
        self,
        max_chars: int = 2000,
        repeat_header: bool = True,
        first_row_as_header: bool = True,
        require_header: bool = True,
    ) -> None:
        self.max_chars = int(max_chars)
        self.repeat_header = bool(repeat_header)
        self.first_row_as_header = bool(first_row_as_header)
        self.require_header = bool(require_header)

    # ------------------------------------------------------------------ #
    # 纯文本接口
    # ------------------------------------------------------------------ #
    def split_text(self, content: str) -> list[str]:
        """单个表格 HTML → 片段列表（长度未超限时原样返回 1 个片段）。"""
        if len(content) <= self.max_chars:
            return [content]

        header, rows = _split_rows(
            content,
            first_row_as_header=self.first_row_as_header,
        )
        if self.repeat_header and not header:
            raise ValueError(
                "【TableRowSplitter】要求每个切片含表头，但无法从表格 HTML "
                f"中识别表头: len={len(content)}"
            )
        if not rows:
            # 连行都拆不出来，交给上层显式报错
            raise ValueError(
                f"【TableRowSplitter】表格 HTML 无法按行切分: "
                f"len={len(content)}"
            )

        head = header if self.repeat_header else ""
        fragments: list[str] = []
        buffer: list[str] = []
        for row in rows:
            if buffer and len(_wrap(head, buffer + [row])) > self.max_chars:
                fragments.append(_wrap(head, buffer))
                buffer = []
            buffer.append(row)
        if buffer:
            fragments.append(_wrap(head, buffer))

        # 硬校验：每个分片都必须包含表头，否则拒绝返回。
        if self.require_header and self.repeat_header:
            header_text = _plain_cells(header)
            for fragment in fragments:
                if not header_text or header_text not in _plain_cells(fragment):
                    raise ValueError(
                        "【TableRowSplitter】输出切片缺失表头，已拒绝返回: "
                        f"header={header_text!r}, len={len(fragment)}"
                    )

        return fragments

    # ------------------------------------------------------------------ #
    # 节点级接口（等价于原 TransformComponent.__call__）
    # ------------------------------------------------------------------ #
    def __call__(self, nodes: Sequence[Any], **kwargs: Any) -> list[Any]:
        out: list[Any] = []
        for node in nodes:
            content = node.get_content()
            if len(content) <= self.max_chars:
                out.append(node)
                continue
            for fragment in self.split_text(content):
                out.append(self._clone_with(node, fragment))
        return out

    @staticmethod
    def _clone_with(node: Any, text: str) -> Any:
        """克隆节点并替换正文（原实现：``from_dict(to_dict())`` + ``set_content``）。"""
        metadata = dict(getattr(node, "metadata", None) or {})
        return node.__class__(text=text, metadata=metadata)


__all__ = [
    "TableRowSplitter",
    "_HEADER_ROW_RE",
    "_ROW_RE",
    "_THEAD_RE",
    "_plain_cells",
    "_split_rows",
    "_to_header_row",
    "_wrap",
]
