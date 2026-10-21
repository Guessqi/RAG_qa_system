from __future__ import annotations

import hashlib
import html
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Sequence, Tuple
from app.core.utils import config


# 只有标签、没有内容的行（<html> <body> </body> </html> 之类）
_TAG_ONLY_RE = re.compile(
    r'^\s*</?\s*(html|body|head|meta|title|div)\b[^>]*>\s*$',
    re.I,
)

_TABLE_ROW_RE = re.compile(r'<tr[^>]*>.*?</tr>', re.S | re.I)
_TABLE_CELL_RE = re.compile(r'<t[dh][^>]*>(.*?)</t[dh]>', re.S | re.I)


class _TableHTMLParser(HTMLParser):
    """解析表格 HTML，保留单元格跨行跨列属性。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[List[Dict[str, Any]]] = []
        self._row: Optional[List[Dict[str, Any]]] = None
        self._cell: Optional[Dict[str, Any]] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        attr_map = {key.lower(): value for key, value in attrs}

        if tag == "tr":
            self._row = []
            return

        if tag in {"td", "th"} and self._row is not None:
            self._cell = {
                "rowspan": _safe_span(attr_map.get("rowspan")),
                "colspan": _safe_span(attr_map.get("colspan")),
                "text_parts": [],
                "is_header": tag == "th",
            }
            return

        if tag == "br" and self._cell is not None:
            self._cell["text_parts"].append("\n")

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell["text_parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()

        if tag in {"td", "th"} and self._cell is not None:
            text = _clean_cell_text("".join(self._cell["text_parts"]))
            self._row.append({
                "rowspan": self._cell["rowspan"],
                "colspan": self._cell["colspan"],
                "is_header": self._cell["is_header"],
                "text": text,
            })
            self._cell = None
            return

        if tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


def _safe_span(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, parsed)


def _clean_cell_text(value: str) -> str:
    text = value.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


def _normalize_for_match(value: str) -> str:
    if not value:
        return ""
    without_tags = re.sub(r"<[^>]+>", "", value)
    return re.sub(r"\s+", "", html.unescape(without_tags))


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _structured_table_id(
    metadata: Dict[str, Any],
    raw_html: str,
    element_id: Any = None,
) -> str:
    """生成结构化表格 id。

    优先使用解析器给的稳定 table_id（如 Markdown 的 md-table-3）。没有 page /
    table_index 时（Markdown、部分 Excel），原来的 ``tbl_0_0`` 会让文档内所有
    表格撞成同一个 id；这里改用「元素序号 + 表格内容指纹」兜底，既保证同一份
    文档里内容相同的两张表不会撞，又保证重复解析时 id 可复现。
    """
    existing = str(metadata.get("table_id") or "").strip()
    if existing:
        return existing

    page = metadata.get("page") or 0
    table_index = metadata.get("table_index")
    if table_index is not None:
        return f"tbl_{page}_{table_index}"

    digest = _sha256(raw_html)[:12]
    source = str(element_id or "").strip()
    if source:
        return f"tbl_{page}_{source}_{digest}"
    return f"tbl_{page}_{digest}"


def _strip_html_wrapper(value: str) -> str:
    """剥掉表格 HTML 外层的 <html><body> 包装，从 <table 开始。"""
    raw = value or ''
    match = re.search(r'<table\b', raw, re.I)
    if match:
        raw = raw[match.start():]
    return raw.strip()

def _split_html_and_trailing(text: str) -> Tuple[str, List[str]]:
    raw = _strip_html_wrapper(text or "")
    lower = raw.lower()
    end = lower.rfind("</table>")

    if end < 0:
        return raw.strip(), []

    html_part = raw[: end + len("</table>")].strip()
    trailing_raw = raw[end + len("</table>") :]
    # 只保留真正的"表格外文字"，`</body></html>` 这种纯标签不再算 trailing
    trailing = [
        line.strip()
        for line in trailing_raw.splitlines()
        if line.strip() and not _TAG_ONLY_RE.match(line.strip())
    ]
    return html_part, trailing

class _EmptyRowPruner:
    """re.sub 回调对象：删除整行单元格全空的表格行并计数。"""

    def __init__(self) -> None:
        self.dropped = 0

    def __call__(self, match: 're.Match') -> str:
        row = match.group(0)
        cells = [
            re.sub(r'<[^>]+>', '', cell).replace('&nbsp;', ' ').strip()
            for cell in _TABLE_CELL_RE.findall(row)
        ]
        if cells and any(cells):
            return row
        self.dropped += 1
        return ''


def _prune_empty_rows(raw_html: str) -> Tuple[str, int]:
    """删掉「整行单元格全空」的 <tr>，返回 (新 HTML, 删掉的行数)。
    """
    pruner = _EmptyRowPruner()
    cleaned = _TABLE_ROW_RE.sub(pruner, raw_html or '')
    return cleaned, pruner.dropped


def _parse_rows(raw_html: str) -> List[List[Dict[str, Any]]]:
    parser = _TableHTMLParser()
    parser.feed(raw_html)
    parser.close()
    return parser.rows


def _to_cells(rows):
    cells = []
    occupied = {}

    for row_index, row in enumerate(rows):
        column_index = 0

        for cell in row:
            while occupied.get((row_index, column_index)):
                column_index += 1

            rowspan = max(1, int(cell.get("rowspan") or 1))
            colspan = max(1, int(cell.get("colspan") or 1))
            text = str(cell.get("text") or "").strip()

            cells.append({
                "r": row_index,
                "c": column_index,
                "rowspan": rowspan,
                "colspan": colspan,
                "is_header": bool(cell.get("is_header")),
                "text": text,
            })

            for row_offset in range(rowspan):
                for column_offset in range(colspan):
                    occupied[(row_index + row_offset, column_index + column_offset)] = True

            column_index += colspan

    return cells


def _row_has_content(row_number: int, cells: Sequence[Dict[str, Any]]) -> bool:
    return any(
        cell.get("r") == row_number and (cell.get("text") or "").strip()
        for cell in cells
    )


def _row_segments(
    row_count: int,
    cells: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, int]], int]:
    segments: List[Dict[str, int]] = []
    empty_tail = 0
    current_kind: Optional[str] = None
    current_start = 0

    for row_number in range(row_count):
        kind = "content" if _row_has_content(row_number, cells) else "empty"

        if current_kind is None:
            current_kind = kind
            current_start = row_number
            continue

        if kind != current_kind:
            segments.append({
                "kind": current_kind,
                "start_row": current_start,
                "end_row": row_number - 1,
                "row_count": row_number - current_start,
            })
            current_kind = kind
            current_start = row_number

    if current_kind is not None:
        segments.append({
            "kind": current_kind,
            "start_row": current_start,
            "end_row": row_count - 1,
            "row_count": row_count - current_start,
        })

    if segments and segments[-1]["kind"] == "empty":
        empty_tail = int(segments[-1]["row_count"])
        segments[-1]["kind"] = "empty_tail"

    return segments, empty_tail


def _provenance(metadata: Dict[str, Any]) -> Dict[str, Any]:
    keys = [
        "page",
        "bbox",
        "table_index",
        "block_label",
        "block_id",
        "block_order",
        "image_origin",
        "extraction_engine",
        "extraction_method",
        "ocr_block_count",
        "vlm_model",
        "vlm_type",
    ]
    return {key: metadata.get(key) for key in keys if key in metadata}


def table_element_to_structure(
    item: Dict[str, Any],
    view: str = "content",
) -> Dict[str, Any]:
    """将单个 table 元素转成结构化表格。

    view:
        summary  只返回摘要
        content  返回原始 HTML、cells 和语义
        archive  返回完整原始字段和未折叠数据
    """
    view = view if view in {"summary", "content", "archive"} else "content"

    metadata = dict(item.get("metadata") or {})
    raw_html, trailing_texts = _split_html_and_trailing(item.get("text") or "")
    pruned_rows = 0
    if config.STRUCTURED_TABLE_DROP_EMPTY_ROWS:
        raw_html, pruned_rows = _prune_empty_rows(raw_html)

    # text 与 raw_html 对齐：去掉外层包装后，text 就是纯粹的一份表格 HTML，
    # raw.sha256 也能直接用它复算校验。不需要时可置 false 保持原样
    if config.STRUCTURED_TABLE_NORMALIZE_TEXT and item.get("text") != raw_html:
        item["text"] = raw_html

    rows = _parse_rows(raw_html)
    cells = _to_cells(rows)
    row_count = len(rows)
    column_count = max(
        (int(cell.get("c") or 0) + int(cell.get("colspan") or 1) for cell in cells),
        default=0,
    )
    segments, empty_tail = _row_segments(row_count, cells)

    ocr_text = metadata.pop("ocr_text", None)
    raw_ocr_text = None
    deduplicated: List[Dict[str, Any]] = []

    if ocr_text:
        if _normalize_for_match(ocr_text) == _normalize_for_match(raw_html):
            deduplicated.append({
                "source": "metadata.ocr_text",
                "reason": "same_as_raw_html",
                "sha256": _sha256(ocr_text),
            })
        else:
            raw_ocr_text = ocr_text

    bbox = metadata.get("bbox")
    table_id = _structured_table_id(metadata, raw_html, item.get("element_id"))
    search_text = " ".join(
        cell.get("text") or ""
        for row in rows
        for cell in row
        if cell.get("text")
    )

    base: Dict[str, Any] = {
        "id": table_id,
        "page": metadata.get("page"),
        "provenance": _provenance(metadata),
        "shape": {
            "row_count": row_count,
            "column_count": column_count,
            "pruned_empty_rows": pruned_rows,
            # 真实有内容的行数：按 segments 的 content 段累加。
            # 原来的 row_count - empty_tail 只排除尾部空行，把中间空行也算成内容
            # （第 1 页：真实 8 行，旧口径 22 行）
            "content_rows": sum(
                int(seg.get("row_count") or 0)
                for seg in segments
                if seg.get("kind") == "content"
            ),
            # 旧口径保留，避免下游取不到
            "non_tail_rows": row_count - empty_tail,
            "empty_tail_rows": empty_tail,
            "cell_count": len(cells),
            "colspan_count": sum(
                1 for cell in cells if int(cell.get("colspan") or 1) > 1
            ),
            "rowspan_count": sum(
                1 for cell in cells if int(cell.get("rowspan") or 1) > 1
            ),
        },
        "bbox": bbox,
        # "search_text": re.sub(r"\s+", " ", search_text).strip(),
    }

    if view == "summary":
        return base

    content_cells = [
        cell
        for cell in cells
        if not (
            empty_tail
            and int(cell.get("r") or 0) >= row_count - empty_tail
        )
    ]

    base.update({
        "raw": {
            "format": "html",
            "sha256": _sha256(raw_html),
            # "html": raw_html,
            "trailing_texts": trailing_texts,
            "ocr_text": raw_ocr_text,
        },
        # "cells": content_cells if view == "content" else cells,
        "segments": segments,
        "deduplicated": deduplicated,
        "quality": {
            "warnings": _table_warnings(segments, empty_tail, metadata),
        },
    })

    if view == "archive":
        base["original"] = {
            "text": item.get("text"),
            "metadata": dict(item.get("metadata") or {}),
        }

    return base


def _table_warnings(
    segments: Sequence[Dict[str, Any]],
    empty_tail: int,
    metadata: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """表格质量告警：尾部空行、中间空行、疑似版面框。"""
    warnings: List[Dict[str, Any]] = []

    if empty_tail:
        warnings.append({"code": "EMPTY_TRAILING_ROWS", "count": empty_tail})

    # 中间空行：往往是"整页被识别成表格"留下的版面线痕迹
    inner_empty = sum(
        int(seg.get("row_count") or 0)
        for seg in segments
        if seg.get("kind") == "empty"
    )
    if inner_empty:
        warnings.append({"code": "EMPTY_ROWS_INSIDE", "count": inner_empty})

    # 版面框特征（mode=log 时不会降级，靠这条告警提示排查）
    metrics = metadata.get("layout_metrics") or {}
    if metrics.get("colspan_ratio") and metrics.get("area_ratio"):
        if (
            metrics["colspan_ratio"] >= config.OCR_TABLE_LAYOUT_COLSPAN_RATIO
            and metrics["area_ratio"] >= config.OCR_TABLE_LAYOUT_AREA_RATIO
            and metrics.get("cells_per_row", 0.0)
            <= config.OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW
        ):
            warnings.append({
                "code": "LAYOUT_FRAME_SUSPECTED",
                "colspan_ratio": round(float(metrics["colspan_ratio"]), 2),
                "area_ratio": round(float(metrics["area_ratio"]), 2),
                "cells_per_row": round(float(metrics.get("cells_per_row") or 0), 2),
            })

    return warnings
