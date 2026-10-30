"""Markdown 独立解析服务：正文、表格、代码块、图片与章节路径。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from unstructured.partition.md import partition_md
from unstructured.partition.text import partition_text

from app.core.chunking.table_header import ensure_table_header_html
from app.core.utils import config

from .images import MdImageProcessor
from .models import MdImageRef, MdImageState, MdParseOptions
from .normalizer import (
    MD_IMAGE_MARKER_RE,
    decode_markdown,
    normalize_tables,
    sanitize_markdown_text,
    scan_code_fences,
    scan_heading_lines,
)

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


class MarkdownService:
    """把 Markdown 解析为统一元素结构，最终切片仍交给通用切片器。"""

    def __init__(
        self,
        image_processor: Optional[MdImageProcessor] = None,
    ) -> None:
        self._image_processor = image_processor or MdImageProcessor()

    def parse(
        self,
        md_path: str,
        source_filename: Optional[str] = None,
        options: Optional[MdParseOptions] = None,
    ) -> List[Dict[str, Any]]:
        """解析 Markdown，返回正文、表格、代码块和图片元素。"""
        parse_options = options or MdParseOptions()
        base_dir = str(Path(md_path).resolve().parent)
        raw_text = sanitize_markdown_text(decode_markdown(md_path))
        normalized_text = raw_text
        if config.MD_TABLE_NORMALIZE_ENABLED:
            normalized_text = normalize_tables(raw_text)

        marked_text, refs = self._image_processor.extract_refs_from_markdown(
            normalized_text,
            start_index=int(parse_options.source_offset or 0),
        )
        elements = self._partition_markdown(md_path, marked_text)
        fences = scan_code_fences(raw_text)
        headings = scan_heading_lines(raw_text)
        ref_by_index = self._build_ref_map(refs)
        state = MdImageState()
        state.image_index = int(parse_options.source_offset or 0)

        out: List[Dict[str, Any]] = []
        code_cursor = 0
        image_hits = 0

        for source_index, element in enumerate(elements):
            text = self._extract_text(element)
            if not self._has_value(text) and not self._element_has_marker(element):
                continue

            if self._is_table_element(element, text):
                table_items, used_images = self._table_items(
                    element=element,
                    text=text,
                    source_path=md_path,
                    source_filename=source_filename,
                    source_index=source_index,
                    state=state,
                    ref_by_index=ref_by_index,
                    base_dir=base_dir,
                    options=parse_options,
                )
                out.extend(table_items)
                image_hits += used_images
                continue

            if self._is_code_element(element, text):
                fence = None
                if code_cursor < len(fences):
                    fence = fences[code_cursor]
                    code_cursor += 1
                out.append(
                    self._element_to_item(
                        element=element,
                        text=text,
                        source_path=md_path,
                        source_filename=source_filename,
                        source_index=source_index,
                        code_fence=fence,
                    )
                )
                continue

            pieces = self._split_by_image_markers(text)
            for piece_type, piece in pieces:
                if piece_type == "marker":
                    image_items = self._render_image_ref(
                        ref=ref_by_index.get(piece),
                        state=state,
                        source_path=md_path,
                        source_filename=source_filename,
                        base_dir=base_dir,
                        options=parse_options,
                    )
                    out.extend(image_items)
                    if image_items:
                        image_hits += 1
                    continue

                if not self._has_value(piece):
                    continue
                out.append(
                    self._element_to_item(
                        element=element,
                        text=piece,
                        source_path=md_path,
                        source_filename=source_filename,
                        source_index=source_index,
                    )
                )

        if code_cursor < len(fences):
            logger.warning(
                "Markdown 有围栏代码块未被 partition_md 输出: file=%s, "
                "scanned=%s, matched=%s",
                md_path,
                len(fences),
                code_cursor,
            )
            for fence in fences[code_cursor:]:
                out.append(
                    self._build_code_item_from_fence(
                        fence=fence,
                        source_path=md_path,
                        source_filename=source_filename,
                    )
                )

        out = self._apply_heading_paths(
            out,
            headings,
            initial_path=list(parse_options.heading_path or []),
        )
        out = _renumber_items(
            out,
            segment_index=int(parse_options.segment_index or 0),
            source_offset=int(parse_options.source_offset or 0),
        )
        if not out:
            raise ValueError(f"Markdown 未解析出任何内容: {md_path}")

        logger.info(
            "Markdown 解析完成: %s, 元素=%s, 图片引用=%s, "
            "图片识别=%s, 代码围栏=%s, 标题=%s",
            md_path,
            len(out),
            len(refs),
            image_hits,
            len(fences),
            len(headings),
        )
        return out

    def _partition_markdown(self, md_path: str, marked_text: str):
        """优先走 partition_md，失败时退化为纯文本但保留所有图片 marker。"""
        metadata_filename = Path(md_path).name
        try:
            return partition_md(
                text=marked_text,
                metadata_filename=metadata_filename,
                infer_table_structure=False,
            )
        except Exception as ex:
            logger.warning(
                "partition_md 失败，退化为纯文本解析: %s, error=%s",
                md_path,
                ex,
            )
            return partition_text(
                text=marked_text,
                metadata_filename=metadata_filename,
                infer_table_structure=False,
            )

    def _table_items(
        self,
        *,
        element,
        text: str,
        source_path: str,
        source_filename: Optional[str],
        source_index: int,
        state: MdImageState,
        ref_by_index: Dict[int, MdImageRef],
        base_dir: str,
        options: MdParseOptions,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Markdown 表格整体保留；表格 cell 内图片放到表格后处理。"""
        items: List[Dict[str, Any]] = []
        cleaned_text, marker_indices = _strip_markers(text)
        cleaned_item = self._element_to_item(
            element=element,
            text=cleaned_text,
            source_path=source_path,
            source_filename=source_filename,
            source_index=source_index,
        )
        items.append(cleaned_item)

        image_hits = 0
        for marker_index in marker_indices:
            image_items = self._render_image_ref(
                ref=ref_by_index.get(marker_index),
                state=state,
                source_path=source_path,
                source_filename=source_filename,
                base_dir=base_dir,
                options=options,
            )
            items.extend(image_items)
            if image_items:
                image_hits += 1

        if marker_indices:
            metadata = cleaned_item.setdefault("metadata", {})
            metadata["md_table_embedded_image_count"] = len(marker_indices)

        return items, image_hits

    def _render_image_ref(
        self,
        *,
        ref: Optional[MdImageRef],
        state: MdImageState,
        source_path: str,
        source_filename: Optional[str],
        base_dir: str,
        options: MdParseOptions,
    ) -> List[Dict[str, Any]]:
        if ref is None:
            return []

        items = self._image_processor.recognize(
            ref=ref,
            state=state,
            source_path=source_path,
            base_dir=base_dir,
            options=options,
        )
        if items:
            if source_filename:
                for item in items:
                    metadata = item.setdefault("metadata", {})
                    metadata["filename"] = source_filename
                    metadata["original_filename"] = source_filename
            return items

        placeholder = self._build_placeholder(
            ref=ref,
            source_path=source_path,
            source_filename=source_filename,
        )
        return [placeholder] if placeholder is not None else []

    def _element_to_item(
        self,
        *,
        element,
        text: str,
        source_path: str,
        source_filename: Optional[str],
        source_index: int,
        code_fence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        element_type = self._element_type(element)
        content_type = self._classify_element(element, text)
        metadata = self._extract_metadata(
            element=element,
            source_path=source_path,
            source_filename=source_filename,
        )
        # Markdown 的 chunk 正文只保留自身内容：章节、图注、前后邻居只进
        # context / embedding_text，不能回写 text。否则相邻切片正文互相重复，
        # 入库后 MySQL 切片内容与 dense 向量都会被邻居文本污染。
        metadata["context_overlay_disabled"] = True

        if content_type == "table":
            table_html = self._table_html(element)
            if table_html:
                table_html, _ = _strip_markers(table_html)
                table_html = ensure_table_header_html(table_html)
                metadata["text_as_html"] = table_html
                text = table_html
            metadata["table_text"] = _html_to_text(text)
            metadata["table_id"] = f"md-table-{source_index}"

        if content_type == "code":
            fence = code_fence or {}
            code_text = str(fence.get("text") or text)
            metadata.update({
                "md_code_block": True,
                "md_code_language": fence.get("language"),
                "md_code_fence": fence.get("fence"),
                "md_code_index": fence.get("index"),
                "md_code_raw": fence.get("raw"),
                "md_code_start_line": fence.get("start_line"),
                "md_code_end_line": fence.get("end_line"),
            })
            text = code_text
            element_type = "CodeSnippet"

        return {
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": str(element_type or "CompositeElement"),
            "content_type": content_type,
            "text": text,
            "metadata": metadata,
        }

    def _build_code_item_from_fence(
        self,
        *,
        fence: Dict[str, Any],
        source_path: str,
        source_filename: Optional[str],
    ) -> Dict[str, Any]:
        metadata = {
            "source": source_path,
            "filename": source_filename or Path(source_path).name,
            "md_code_block": True,
            "md_code_language": fence.get("language"),
            "md_code_fence": fence.get("fence"),
            "md_code_index": fence.get("index"),
            "md_code_raw": fence.get("raw"),
            "md_code_start_line": fence.get("start_line"),
            "md_code_end_line": fence.get("end_line"),
            "context_overlay_disabled": True,
            "md_code_recovered": True,
        }
        if source_filename:
            metadata["original_filename"] = source_filename

        return {
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "CodeSnippet",
            "content_type": "code",
            "text": str(fence.get("text") or ""),
            "metadata": metadata,
        }

    def _build_placeholder(
        self,
        *,
        ref: MdImageRef,
        source_path: str,
        source_filename: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if not config.MD_IMAGE_UNRESOLVED_KEEP_PLACEHOLDER:
            return None

        alt = (ref.alt or "").strip()
        text = alt or f"[未识别的图片: {ref.raw_ref or 'empty ref'}]"
        metadata = {
            "source": source_path,
            "filename": source_filename or Path(source_path).name,
            "image_origin": "md_image",
            "md_image_origin": ref.kind,
            "md_image_index": ref.index,
            "md_image_ref": ref.raw_ref,
            "md_image_resolved": False,
            "md_image_error": ref.error,
            "context_overlay_disabled": True,
        }
        if source_filename:
            metadata["original_filename"] = source_filename

        return {
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": text,
            "metadata": metadata,
        }

    def _classify_element(self, element, text: str) -> str:
        if self._is_code_element(element, text):
            return "code"
        if self._is_table_element(element, text):
            return "table"

        class_name = type(element).__name__.lower()
        element_type = str(
            getattr(element, "element_type", "") or ""
        ).lower()
        metadata = getattr(element, "metadata", None)
        if (
            class_name == "image"
            or element_type == "image"
            or getattr(metadata, "image_url", None)
            or getattr(metadata, "image_base64", None)
        ):
            return "image"
        return "text"

    def _is_code_element(self, element, text: str) -> bool:
        class_name = type(element).__name__.lower()
        element_type = str(
            getattr(element, "element_type", "") or ""
        ).lower()
        return (
            class_name in {"codesnippet", "code"}
            or element_type in {"codesnippet", "code"}
        )

    def _is_table_element(self, element, text: str) -> bool:
        if self._is_code_element(element, text):
            return False
        class_name = type(element).__name__.lower()
        element_type = str(
            getattr(element, "element_type", "") or ""
        ).lower()
        return (
            class_name == "table"
            or element_type == "table"
            or hasattr(element, "cells")
            or bool(self._table_html(element))
        )

    def _table_html(self, element) -> str:
        metadata = getattr(element, "metadata", None)
        value = getattr(metadata, "text_as_html", None)
        return str(value or "").strip()

    def _extract_text(self, element) -> str:
        try:
            if hasattr(element, "get_text"):
                return str(element.get_text() or "")
            return str(getattr(element, "text", element) or "")
        except Exception:
            return str(element)

    def _element_type(self, element) -> str:
        return str(
            getattr(element, "element_type", None)
            or type(element).__name__
        )

    def _extract_metadata(
        self,
        *,
        element,
        source_path: str,
        source_filename: Optional[str],
    ) -> Dict[str, Any]:
        source_metadata = getattr(element, "metadata", None)
        metadata: Dict[str, Any] = {
            "source": source_path,
            "page": getattr(source_metadata, "page_number", None),
            "filename": (
                source_filename
                or getattr(source_metadata, "filename", None)
                or Path(source_path).name
            ),
        }
        if source_filename:
            metadata["original_filename"] = source_filename

        category_depth = getattr(source_metadata, "category_depth", None)
        if category_depth is not None:
            metadata["category_depth"] = category_depth

        image_url = getattr(source_metadata, "image_url", None)
        image_base64 = getattr(source_metadata, "image_base64", None)
        image_mime_type = getattr(source_metadata, "image_mime_type", None)
        if image_url or image_base64 or image_mime_type:
            metadata.update({
                "image_origin": "md_image_raw",
                "md_image_url": image_url,
                "md_image_mime_type": image_mime_type,
                "md_image_base64_len": (
                    len(image_base64) if image_base64 else 0
                ),
            })
        return metadata

    def _element_has_marker(self, element) -> bool:
        text = self._extract_text(element)
        if MD_IMAGE_MARKER_RE.search(text):
            return True
        table_html = self._table_html(element)
        return bool(MD_IMAGE_MARKER_RE.search(table_html))

    def _split_by_image_markers(
        self,
        text: str,
    ) -> List[Tuple[str, Any]]:
        pieces: List[Tuple[str, Any]] = []
        cursor = 0
        for match in MD_IMAGE_MARKER_RE.finditer(text):
            before = text[cursor:match.start()].strip()
            if before:
                pieces.append(("text", before))
            pieces.append(("marker", int(match.group("index"))))
            cursor = match.end()

        tail = text[cursor:].strip()
        if tail:
            pieces.append(("text", tail))
        return pieces

    def _apply_heading_paths(
        self,
        items: List[Dict[str, Any]],
        headings: List[Dict[str, Any]],
        *,
        initial_path: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        heading_cursor = 0
        stack: List[Tuple[int, str]] = [
            (index + 1, str(title))
            for index, title in enumerate(initial_path or [])
            if str(title).strip()
        ]

        for item in items:
            metadata = item.setdefault("metadata", {})
            if not self._is_heading_item(item):
                metadata["chapter_path"] = _stack_titles(stack)
                continue

            title = str(item.get("text") or "").strip()
            level = 1
            if heading_cursor < len(headings):
                heading = headings[heading_cursor]
                heading_title = str(heading.get("title") or "").strip()
                if heading_title == title:
                    level = int(heading.get("level") or 1)
                    heading_cursor += 1
                else:
                    level = int(
                        metadata.get("category_depth")
                        or 1
                    )

            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            metadata["chapter_level"] = level
            metadata["chapter_path"] = _stack_titles(stack)

        return items

    def _is_heading_item(self, item: Dict[str, Any]) -> bool:
        if str(item.get("type") or "") == "Title":
            return True
        metadata = item.get("metadata") or {}
        block_label = str(metadata.get("block_label") or "").lower()
        return block_label in {"title", "heading", "paragraph_title"}

    def _has_value(self, text: Any) -> bool:
        return bool(str(text or "").strip())

    def _build_ref_map(
        self,
        refs: Iterable[MdImageRef],
    ) -> Dict[int, MdImageRef]:
        mapping: Dict[int, MdImageRef] = {}
        for ref in refs:
            mapping[int(ref.index)] = ref
        return mapping


def _stack_titles(stack: List[Tuple[int, str]]) -> List[str]:
    titles: List[str] = []
    for _, title in stack:
        if title:
            titles.append(title)
    return titles


def _strip_markers(text: str) -> Tuple[str, List[int]]:
    marker_indices: List[int] = []
    for match in MD_IMAGE_MARKER_RE.finditer(text or ""):
        marker_indices.append(int(match.group("index")))
    return MD_IMAGE_MARKER_RE.sub("", text or ""), marker_indices


def _html_to_text(value: str) -> str:
    text = _HTML_TAG_RE.sub(" ", str(value or ""))
    return " ".join(text.split())


def _renumber_items(
    items: Iterable[Dict[str, Any]],
    *,
    segment_index: int = 0,
    source_offset: int = 0,
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in items:
        if item is None:
            continue
        normalized = dict(item)
        normalized["element_id"] = str(len(result))
        normalized.setdefault("doc_id", None)
        normalized.setdefault("parent_id", None)
        metadata = normalized.setdefault("metadata", {})
        metadata["segment_index"] = int(segment_index)
        metadata["segment_element_index"] = len(result)
        metadata["source_offset"] = int(source_offset)
        result.append(normalized)
    return result


__all__ = ["MarkdownService"]
