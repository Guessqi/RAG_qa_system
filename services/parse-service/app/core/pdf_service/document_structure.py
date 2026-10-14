from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Dict, List, Sequence, Tuple

from app.core.pdf_service.table_structure import table_element_to_structure


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _bbox_from_metadata(metadata: Dict[str, Any]) -> Any:
    bbox = metadata.get("bbox")
    if bbox:
        return bbox

    coordinates = metadata.get("coordinates") or {}
    points = coordinates.get("points") or []
    if not points:
        return None

    xs = [float(point[0]) for point in points if len(point) >= 2]
    ys = [float(point[1]) for point in points if len(point) >= 2]
    if not xs or not ys:
        return None

    return [min(xs), min(ys), max(xs), max(ys)]


def _block_kind(element: Dict[str, Any]) -> Tuple[str, int | None]:
    source_type = str(element.get("type") or "")
    text = _normalize_text(element.get("text") or "")

    if source_type == "Title":
        if re.match(r"^\d+(\.\d+)*[ .、]", text):
            return "heading", text.count(".") + 1
        return "title", None

    if source_type == "Footer":
        return "footer", None

    if source_type == "NarrativeText":
        return "paragraph", None

    if source_type == "Table":
        return "table", None

    return "unknown", None


def _element_to_block(element: Dict[str, Any]) -> Dict[str, Any]:
    metadata = element.get("metadata") or {}
    kind, level = _block_kind(element)

    block: Dict[str, Any] = {
        "id": f"b_{element.get('element_id')}",
        "page": metadata.get("page"),
        "kind": kind,
        "text": _normalize_text(element.get("text") or ""),
        "source_type": element.get("type"),
        "bbox": _bbox_from_metadata(metadata),
    }

    if level is not None:
        block["level"] = level

    return block


def _detect_recurring_blocks(
    blocks: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for block in blocks:
        key = block.get("text") or ""
        if key:
            grouped[key].append(block)

    recurring: List[Dict[str, Any]] = []
    recurring_ids: set[int] = set()

    for text, items in grouped.items():
        pages = sorted({
            item.get("page")
            for item in items
            if item.get("page") is not None
        })

        if len(pages) >= 2 and (
            any(item.get("kind") == "footer" for item in items)
            or len(text) >= 20
        ):
            recurring_id = f"rec_{len(recurring) + 1:03d}"
            recurring.append({
                "id": recurring_id,
                "kind": items[0].get("kind") or "repeated_text",
                "pages": pages,
                "text": text,
                "bbox": items[0].get("bbox"),
            })

            for item in items:
                recurring_ids.add(id(item))

    remaining = [
        block
        for block in blocks
        if id(block) not in recurring_ids
    ]
    return recurring, remaining


def _build_pages(
    total_pages: int,
    blocks: Sequence[Dict[str, Any]],
    tables: Sequence[Dict[str, Any]],
    recurring: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    pages: List[Dict[str, Any]] = []

    for page_number in range(1, total_pages + 1):
        pages.append({
            "page": page_number,
            "block_ids": [
                block["id"]
                for block in blocks
                if block.get("page") == page_number
            ],
            "table_ids": [
                table["id"]
                for table in tables
                if table.get("page") == page_number
            ],
            "recurring_ids": [
                item["id"]
                for item in recurring
                if page_number in (item.get("pages") or [])
            ],
        })

    return pages


def build_document_structure(
    filename: str,
    file_type: str,
    elements: Sequence[Dict[str, Any]],
    page_count: int = 0,
    view: str = "content",
) -> Dict[str, Any]:
    """把扁平 elements 转为结构化文档输出。"""
    view = view if view in {"summary", "content", "archive"} else "content"

    blocks: List[Dict[str, Any]] = []
    tables: List[Dict[str, Any]] = []

    for element in elements:
        if element.get("content_type") == "table":
            tables.append(table_element_to_structure(element, view=view))
        else:
            blocks.append(_element_to_block(element))

    recurring, blocks = _detect_recurring_blocks(blocks)

    if page_count <= 0:
        page_values = [
            int(value)
            for value in (
                [block.get("page") for block in blocks]
                + [table.get("page") for table in tables]
            )
            if value is not None
        ]
        page_count = max(page_values, default=0)

    pages = _build_pages(page_count, blocks, tables, recurring)

    if view == "summary":
        blocks = [
            {
                "id": block["id"],
                "page": block.get("page"),
                "kind": block.get("kind"),
                "level": block.get("level"),
                "text": block.get("text"),
            }
            for block in blocks
            if block.get("kind") in {"title", "heading"}
        ]

    return {
        "schema_version": "doc-structure/v1",
        "view": view,
        "document": {
            "filename": filename,
            "original_format": file_type,
            "page_count": page_count,
        },
        "recurring": recurring,
        "blocks": blocks,
        "tables": tables,
        "pages": pages,
        "quality": {
            "stats": {
                "blocks": len(blocks),
                "tables": len(tables),
                "recurring": len(recurring),
            }
        },
    }