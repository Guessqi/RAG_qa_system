from __future__ import annotations

import html
import logging
import mimetypes
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from .av_media import (
    build_av_media_refs,
    safe_shape_type,
    shape_bbox,
    shape_type_name,
)
from .models import (
    PptAvMediaRef,
    PptImageRef,
    PptParseOptions,
    PptParseResult,
)

logger = logging.getLogger(__name__)

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _local_name(element: Any) -> str:
    tag = getattr(element, "tag", "")
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _shape_sort_key(shape: Any) -> Tuple[int, int, int]:
    return (
        int(getattr(shape, "top", 0) or 0),
        int(getattr(shape, "left", 0) or 0),
        int(getattr(shape, "shape_id", 0) or 0),
    )


def _relationship_id(element: Any) -> str:
    embed = element.get(f"{{{R_NS}}}embed")
    if embed:
        return str(embed)
    link = element.get(f"{{{R_NS}}}link")
    return str(link or "")


def _get_relationship(slide: Any, relationship_id: str) -> Any:
    rels = getattr(getattr(slide, "part", None), "rels", None)
    if rels is None or not relationship_id:
        return None
    try:
        return rels[relationship_id]
    except (KeyError, TypeError):
        return None


class PptxParser:
    """按 slide、shape 阅读顺序解析 PPTX，但不在本类上传或调用 ASR。"""

    def __init__(self, pptx_path: str = "") -> None:
        self._pptx_path = str(pptx_path)

    def parse(
        self,
        pptx_path: str,
        *,
        options: PptParseOptions,
    ) -> PptParseResult:
        self._pptx_path = str(pptx_path)
        presentation = Presentation(self._pptx_path)
        result = PptParseResult()

        for slide_index, slide in enumerate(presentation.slides):
            slide_number = slide_index + 1
            slide_result = self._parse_slide(
                slide,
                slide_number=slide_number,
                slide_index=slide_index,
                options=options,
            )
            result.items.extend(slide_result.items)
            result.image_refs.extend(slide_result.image_refs)
            result.av_refs.extend(slide_result.av_refs)

        return result

    def _parse_slide(
        self,
        slide: Any,
        *,
        slide_number: int,
        slide_index: int,
        options: PptParseOptions,
    ) -> PptParseResult:
        result = PptParseResult()
        slide_title = self._slide_title(slide)
        order_counter = [0]
        media_counters = {"image": 0, "av": 0}
        shapes = sorted(slide.shapes, key=_shape_sort_key)

        for shape in shapes:
            shape_order = order_counter[0]
            order_counter[0] += 1
            result.items.extend(
                self._parse_shape(
                    slide,
                    shape,
                    slide_number=slide_number,
                    slide_index=slide_index,
                    slide_title=slide_title,
                    shape_order=shape_order,
                    order_counter=order_counter,
                    media_counters=media_counters,
                    options=options,
                    image_refs=result.image_refs,
                    av_refs=result.av_refs,
                )
            )

        if options.include_notes:
            result.items.extend(
                self._parse_notes(
                    slide,
                    slide_number=slide_number,
                    slide_index=slide_index,
                    slide_title=slide_title,
                )
            )

        return result

    def _parse_shape(
        self,
        slide: Any,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
        order_counter: List[int],
        media_counters: Dict[str, int],
        options: PptParseOptions,
        image_refs: List[PptImageRef],
        av_refs: List[PptAvMediaRef],
    ) -> List[Dict[str, Any]]:
        """形状级兜底：单个形状解析失败只写占位项，不中断整份 PPT。"""
        try:
            return self._classify_shape(
                slide,
                shape,
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                shape_order=shape_order,
                order_counter=order_counter,
                media_counters=media_counters,
                options=options,
                image_refs=image_refs,
                av_refs=av_refs,
            )
        except Exception as exc:  # noqa: BLE001 - 形状级兜底，必须吞掉
            logger.warning(
                "PPT 形状解析失败，已写入占位项: slide=%s, shape_id=%s, "
                "name=%s, error=%s: %s",
                slide_number,
                getattr(shape, "shape_id", 0),
                getattr(shape, "name", ""),
                type(exc).__name__,
                exc,
            )
            return [
                self._placeholder_item(
                    shape,
                    slide_number=slide_number,
                    slide_index=slide_index,
                    slide_title=slide_title,
                    shape_order=shape_order,
                    reason=f"parse_error:{type(exc).__name__}",
                )
            ]

    def _classify_shape(
        self,
        slide: Any,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
        order_counter: List[int],
        media_counters: Dict[str, int],
        options: PptParseOptions,
        image_refs: List[PptImageRef],
        av_refs: List[PptAvMediaRef],
    ) -> List[Dict[str, Any]]:
        if safe_shape_type(shape) == MSO_SHAPE_TYPE.GROUP:
            return self._parse_group(
                slide,
                shape,
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                order_counter=order_counter,
                media_counters=media_counters,
                options=options,
                image_refs=image_refs,
                av_refs=av_refs,
            )

        if self._is_title_shape(slide, shape):
            return self._title_items(
                shape,
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                shape_order=shape_order,
            )

        if bool(getattr(shape, "has_table", False)):
            return [
                self._table_item(
                    shape,
                    slide_number=slide_number,
                    slide_index=slide_index,
                    slide_title=slide_title,
                    shape_order=shape_order,
                )
            ]

        if safe_shape_type(shape) == MSO_SHAPE_TYPE.PICTURE:
            media_counters["image"] += 1
            if (
                options.max_images_per_slide > 0
                and media_counters["image"] > options.max_images_per_slide
            ):
                logger.info(
                    "PPT 图片超过单页上限: slide=%s, limit=%s",
                    slide_number,
                    options.max_images_per_slide,
                )
                return []
            image_ref = self._picture_ref(
                slide,
                shape,
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                shape_order=shape_order,
            )
            if image_ref is not None:
                image_refs.append(image_ref)
            return []

        extract_limit: Optional[int] = None
        if options.max_av_per_slide > 0:
            extract_limit = max(
                0,
                options.max_av_per_slide - media_counters["av"],
            )
        media_refs = build_av_media_refs(
            self._pptx_path,
            slide,
            shape,
            slide_number=slide_number,
            slide_index=slide_index,
            slide_title=slide_title,
            shape_order=shape_order,
            options=options,
            extract_limit=extract_limit,
        )
        if media_refs:
            media_counters["av"] += len(media_refs)
            av_refs.extend(media_refs)
            return []

        if bool(getattr(shape, "has_text_frame", False)):
            return self._text_items(
                shape,
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                shape_order=shape_order,
            )

        if safe_shape_type(shape) is None:
            # 类型无法识别的形状：即使抽不出任何内容，也写一条占位项，
            # 便于定位问题文件，而不是静默丢弃。
            return [
                self._placeholder_item(
                    shape,
                    slide_number=slide_number,
                    slide_index=slide_index,
                    slide_title=slide_title,
                    shape_order=shape_order,
                    reason="unrecognized_shape_type",
                )
            ]

        return []

    def _placeholder_item(
        self,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
        reason: str,
    ) -> Dict[str, Any]:
        """为无法解析 / 无法归类的形状生成占位项，避免整份 PPT 解析失败。"""
        shape_id = int(getattr(shape, "shape_id", 0) or 0)
        shape_name = str(getattr(shape, "name", "") or "")
        chapter_path = [slide_title] if slide_title else []
        return {
            "type": "UncategorizedText",
            "content_type": "text",
            "text": f"[无法解析的PPT形状] shape_id={shape_id}, name={shape_name}",
            "metadata": {
                "page": slide_number,
                "ppt_slide_number": slide_number,
                "ppt_slide_index": slide_index,
                "ppt_shape_id": shape_id,
                "ppt_shape_name": shape_name,
                "ppt_shape_type": shape_type_name(shape),
                "ppt_shape_order": shape_order,
                "ppt_media_order": 0,
                "ppt_item_kind": "unrecognized_shape",
                "ppt_unrecognized_shape": True,
                "ppt_unrecognized_reason": reason,
                "ppt_bbox": shape_bbox(shape),
                "chapter_path": chapter_path,
            },
        }

    def _parse_group(
        self,
        slide: Any,
        group_shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        order_counter: List[int],
        media_counters: Dict[str, int],
        options: PptParseOptions,
        image_refs: List[PptImageRef],
        av_refs: List[PptAvMediaRef],
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for child in sorted(group_shape.shapes, key=_shape_sort_key):
            shape_order = order_counter[0]
            order_counter[0] += 1
            items.extend(
                self._parse_shape(
                    slide,
                    child,
                    slide_number=slide_number,
                    slide_index=slide_index,
                    slide_title=slide_title,
                    shape_order=shape_order,
                    order_counter=order_counter,
                    media_counters=media_counters,
                    options=options,
                    image_refs=image_refs,
                    av_refs=av_refs,
                )
            )
        return items

    def _slide_title(self, slide: Any) -> str:
        title_shape = getattr(slide.shapes, "title", None)
        if title_shape is None:
            return ""
        return str(getattr(title_shape, "text", "") or "").strip()

    def _is_title_shape(self, slide: Any, shape: Any) -> bool:
        title_shape = getattr(slide.shapes, "title", None)
        if title_shape is None:
            return False
        return int(getattr(title_shape, "shape_id", 0) or 0) == int(
            getattr(shape, "shape_id", 0) or 0
        )

    def _title_items(
        self,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
    ) -> List[Dict[str, Any]]:
        title = str(getattr(shape, "text", "") or "").strip()
        if not title:
            return []
        return [{
            "type": "Title",
            "content_type": "text",
            "text": title,
            "metadata": {
                "page": slide_number,
                "ppt_slide_number": slide_number,
                "ppt_slide_index": slide_index,
                "ppt_shape_id": int(getattr(shape, "shape_id", 0) or 0),
                "ppt_shape_name": str(getattr(shape, "name", "") or ""),
                "ppt_shape_type": shape_type_name(shape),
                "ppt_shape_order": shape_order,
                "ppt_media_order": 0,
                "ppt_item_kind": "title",
                "ppt_bbox": shape_bbox(shape),
                "chapter_path": [title],
            },
        }]

    def _text_items(
        self,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        text_frame = getattr(shape, "text_frame", None)
        if text_frame is None:
            return items

        for paragraph_index, paragraph in enumerate(text_frame.paragraphs):
            text = str(getattr(paragraph, "text", "") or "").strip()
            if not text:
                continue
            level = int(getattr(paragraph, "level", 0) or 0)
            if level > 0:
                text = f"- {text}"
            element_type = "ListItem" if level > 0 else "NarrativeText"
            chapter_path = [slide_title] if slide_title else []
            items.append({
                "type": element_type,
                "content_type": "text",
                "text": text,
                "metadata": {
                    "page": slide_number,
                    "ppt_slide_number": slide_number,
                    "ppt_slide_index": slide_index,
                    "ppt_shape_id": int(getattr(shape, "shape_id", 0) or 0),
                    "ppt_shape_name": str(getattr(shape, "name", "") or ""),
                    "ppt_shape_type": shape_type_name(shape),
                    "ppt_shape_order": shape_order,
                    "ppt_media_order": 0,
                    "ppt_paragraph_index": paragraph_index,
                    "ppt_item_kind": "text",
                    "ppt_bbox": shape_bbox(shape),
                    "chapter_path": chapter_path,
                },
            })
        return items

    def _iter_table_rows(
        self,
        table: Any,
    ) -> Iterable[Tuple[int, List[Any]]]:
        """按物理行产出单元格；行内跳过被合并占位的单元格。"""
        for row_index, row in enumerate(table.rows):
            visible_cells = [
                cell
                for cell in row.cells
                if not bool(getattr(cell, "is_spanned", False))
            ]
            yield row_index, visible_cells

    def _cell_text(self, cell: Any) -> str:
        text_frame = getattr(cell, "text_frame", None)
        if text_frame is None:
            return str(getattr(cell, "text", "") or "").strip()
        paragraphs = [
            str(getattr(paragraph, "text", "") or "").strip()
            for paragraph in text_frame.paragraphs
        ]
        return "\n".join(part for part in paragraphs if part)

    def _table_to_html(self, table: Any) -> str:
        rows: List[str] = []
        for row_index, row_cells in self._iter_table_rows(table):
            cells: List[str] = []
            for cell in row_cells:
                tag = "th" if row_index == 0 else "td"
                attrs: List[str] = []
                if bool(getattr(cell, "is_merge_origin", False)):
                    span_width = int(getattr(cell, "span_width", 1) or 1)
                    span_height = int(getattr(cell, "span_height", 1) or 1)
                    if span_width > 1:
                        attrs.append(f'colspan="{span_width}"')
                    if span_height > 1:
                        attrs.append(f'rowspan="{span_height}"')
                attr_text = f" {' '.join(attrs)}" if attrs else ""
                value = html.escape(self._cell_text(cell)).replace(
                    "\n",
                    "<br/>",
                )
                cells.append(f"<{tag}{attr_text}>{value}</{tag}>")
            rows.append("<tr>" + "".join(cells) + "</tr>")
        return "<table>" + "".join(rows) + "</table>"

    def _table_to_text(self, table: Any) -> str:
        lines: List[str] = []
        for _row_index, row_cells in self._iter_table_rows(table):
            values = [
                " ".join(self._cell_text(cell).split())
                for cell in row_cells
            ]
            if any(values):
                lines.append(" | ".join(values))
        return "\n".join(lines)

    def _table_item(
        self,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
    ) -> Dict[str, Any]:
        table_html = self._table_to_html(shape.table)
        table_text = self._table_to_text(shape.table)
        table_id = f"ppt-{slide_number}-{int(getattr(shape, 'shape_id', 0) or 0)}"
        chapter_path = [slide_title] if slide_title else []
        return {
            "type": "Table",
            "content_type": "table",
            "text": table_html,
            "metadata": {
                "table_text": table_text,
                "text_as_html": table_html,
                "table_id": table_id,
                "page": slide_number,
                "ppt_slide_number": slide_number,
                "ppt_slide_index": slide_index,
                "ppt_shape_id": int(getattr(shape, "shape_id", 0) or 0),
                "ppt_shape_name": str(getattr(shape, "name", "") or ""),
                "ppt_shape_type": shape_type_name(shape),
                "ppt_shape_order": shape_order,
                "ppt_media_order": 0,
                "ppt_item_kind": "table",
                "ppt_bbox": shape_bbox(shape),
                "chapter_path": chapter_path,
            },
        }

    def _picture_ref(
        self,
        slide: Any,
        shape: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
        shape_order: int,
    ) -> Optional[PptImageRef]:
        element = getattr(shape, "_element", None)
        blip = None
        if element is not None:
            for node in element.iter():
                if _local_name(node) == "blip":
                    blip = node
                    break
        if blip is None:
            return None

        relationship_id = _relationship_id(blip)
        relationship = _get_relationship(slide, relationship_id)
        if relationship is None:
            return None
        if bool(getattr(relationship, "is_external", False)):
            return None

        part = getattr(relationship, "target_part", None)
        partname = getattr(part, "partname", None)
        media_ref = str(partname).lstrip("/") if partname is not None else ""
        payload = bytes(getattr(part, "blob", b"") or b"")
        mime_type = str(getattr(part, "content_type", "") or "").lower()
        if not mime_type:
            mime_type = (
                mimetypes.guess_type(media_ref)[0]
                or "application/octet-stream"
            )
        suffix = Path(media_ref).suffix.lower()
        if not payload:
            return None

        return PptImageRef(
            slide_number=slide_number,
            slide_index=slide_index,
            slide_title=slide_title,
            shape_id=int(getattr(shape, "shape_id", 0) or 0),
            shape_name=str(getattr(shape, "name", "") or ""),
            shape_type=shape_type_name(shape),
            shape_order=shape_order,
            media_ref=media_ref,
            payload=payload,
            mime_type=mime_type,
            suffix=suffix,
            bbox=shape_bbox(shape),
        )

    def _parse_notes(
        self,
        slide: Any,
        *,
        slide_number: int,
        slide_index: int,
        slide_title: str,
    ) -> List[Dict[str, Any]]:
        if not bool(getattr(slide, "has_notes_slide", False)):
            return []
        notes_slide = slide.notes_slide
        notes_frame = getattr(notes_slide, "notes_text_frame", None)
        notes_text = str(
            getattr(notes_frame, "text", "") or ""
        ).strip()
        if not notes_text:
            return []
        chapter_path = [slide_title] if slide_title else []
        return [{
            "type": "NarrativeText",
            "content_type": "text",
            "text": notes_text,
            "metadata": {
                "page": slide_number,
                "ppt_notes": True,
                "ppt_slide_number": slide_number,
                "ppt_slide_index": slide_index,
                "ppt_shape_order": 10 ** 9,
                "ppt_media_order": 0,
                "ppt_item_kind": "notes",
                "chapter_path": chapter_path,
            },
        }]
