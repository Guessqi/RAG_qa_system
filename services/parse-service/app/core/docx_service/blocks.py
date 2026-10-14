import logging
from itertools import chain
from pathlib import Path
from typing import Any, Dict

from app.core.utils import config

from .chunking import DocxParagraphMerger
from .embedded_objects import DocxEmbeddedObjectProcessor
from .exceptions import (
    DocxEmbeddedObjectError,
    DocxEmbeddedObjectUnsupportedError,
)
from .paragraphs import DocxParagraphTools
from .tables import DocxTableBuilder


logger = logging.getLogger(__name__)


class DocxBlockParser:
    """按文档顺序遍历 DOCX 段落、表格与嵌套表格。"""

    def __init__(
        self,
        paragraph_tools=None,
        table_builder=None,
        embedded_processor=None,
    ):
        """初始化段落工具、表格构建器与内嵌对象处理器。"""
        self._paragraphs = paragraph_tools or DocxParagraphTools()
        self._tables = table_builder or DocxTableBuilder()
        self._embedded_objects = (
            embedded_processor or DocxEmbeddedObjectProcessor()
        )

    def walk(
        self,
        blocks,
        document,
        source_path: str,
        out,
        depth: int,
        table_index: int,
        image_processor,
        image_state,
        options,
        image_queue=None,
        section_tracker=None,
    ) -> int:
        """按文档顺序遍历块，返回下一个可用的表格序号。

        out 既可以是内存列表，也可以是 ItemSink；两者都支持 append/extend。
        image_queue 不为空时图片只登记位置，识别结果稍后回写。
        """
        # 每个块序列（文档正文 / 单元格内容）独立维护一个合并器
        merger = DocxParagraphMerger(options=options)
        batch_size = self._body_batch_size()
        paragraph_index = 0

        for block in blocks:
            # python-docx 的 Table 有 rows/columns，Paragraph 没有
            if hasattr(block, "rows"):
                # 表格会打断段落合并：先把已缓冲的段落落地
                out.extend(merger.flush())

                if self._tables.is_container_table(block):
                    # 单列正文容器表格：递归展开单元格内容
                    table_index = self._walk_container_table(
                        table=block,
                        document=document,
                        source_path=source_path,
                        out=out,
                        depth=depth,
                        table_index=table_index,
                        image_processor=image_processor,
                        image_state=image_state,
                        options=options,
                        image_queue=image_queue,
                        section_tracker=section_tracker,
                    )
                    continue

                table_index = self._emit_table(
                    table=block,
                    document=document,
                    source_path=source_path,
                    out=out,
                    depth=depth,
                    table_index=table_index,
                    image_processor=image_processor,
                    image_state=image_state,
                    options=options,
                    image_queue=image_queue,
                    section_tracker=section_tracker,
                )
                continue

            for unit in self._iter_paragraph_units(
                paragraph=block,
                document=document,
                source_path=source_path,
                depth=depth,
                paragraph_index=paragraph_index,
                image_processor=image_processor,
                image_state=image_state,
                options=options,
                image_queue=image_queue,
                section_tracker=section_tracker,
            ):
                merger.add(unit)

            paragraph_index += 1
            # 批次阈值只控制落盘频率，不限制总元素数量
            out.extend(merger.flush_if_needed(batch_size))

        # 块序列结束，落地剩余段落
        out.extend(merger.flush())
        return table_index

    def _walk_container_table(
        self,
        table,
        document,
        source_path: str,
        out,
        depth: int,
        table_index: int,
        image_processor,
        image_state,
        options,
        image_queue=None,
        section_tracker=None,
    ) -> int:
        """递归展开正文容器表格的单元格内容。"""
        seen_cells = set()

        for row in table.rows:
            for cell in row.cells:
                # 合并单元格会被多行重复引用，用 _tc 去重
                marker = id(getattr(cell, "_tc", cell))
                if marker in seen_cells:
                    continue
                seen_cells.add(marker)

                table_index = self.walk(
                    blocks=self.iter_cell_blocks(cell),
                    document=document,
                    source_path=source_path,
                    out=out,
                    depth=depth + 1,
                    table_index=table_index,
                    image_processor=image_processor,
                    image_state=image_state,
                    options=options,
                    image_queue=image_queue,
                    section_tracker=section_tracker,
                )

        return table_index

    def _emit_table(
        self,
        table,
        document,
        source_path: str,
        out,
        depth: int,
        table_index: int,
        image_processor,
        image_state,
        options,
        image_queue=None,
        section_tracker=None,
    ) -> int:
        """输出真表格的 HTML，并追加表格内图片元素。"""
        current_table_index = table_index
        html_text = self._tables.to_html(table)

        if html_text:
            metadata = {
                "source": source_path,
                "filename": Path(source_path).name,
                "native_parse": True,
                "parser_engine": "python-docx",
                "docx_table_index": current_table_index,
                "docx_nesting_level": depth,
            }
            metadata.update(self._section_metadata(section_tracker))
            out.append({
                "doc_id": None,
                "element_id": None,
                "parent_id": None,
                "type": "Table",
                "content_type": "table",
                "text": html_text,
                "metadata": metadata,
            })
            table_index = current_table_index + 1

        image_context = {
            "docx_nesting_level": depth + 1,
            "docx_image_context": "table",
            "docx_table_index": current_table_index,
        }
        image_context.update(self._section_metadata(section_tracker))

        # 单元格内嵌对象：与普通图片一样追加在表格元素之后。
        out.extend(
            self._emit_table_embedded_objects(
                table=table,
                document=document,
                image_processor=image_processor,
                image_state=image_state,
                image_queue=image_queue,
                source_path=source_path,
                depth=depth + 1,
                table_index=current_table_index,
                image_context=image_context,
                prompt=options.vlm_prompt,
            )
        )

        # 表格图片：追加在表格元素之后，保持“表格 -> 图片”的顺序
        if image_queue is not None:
            out.extend(
                image_queue.submit_table_images(
                    table=table,
                    document=document,
                    depth=depth + 1,
                    table_index=current_table_index,
                    image_context=image_context,
                )
            )
            return table_index

        out.extend(
            image_processor.recognize_table_images(
                table=table,
                document=document,
                state=image_state,
                source_path=source_path,
                depth=depth + 1,
                prompt=options.vlm_prompt,
                image_context=image_context,
            )
        )
        return table_index

    def _emit_table_embedded_objects(
        self,
        *,
        table,
        document,
        image_processor,
        image_state,
        image_queue,
        source_path: str,
        depth: int,
        table_index: int,
        image_context: Dict[str, Any],
        prompt,
    ):
        """处理表格单元格内的内嵌对象，产出结构化表格或预览图。"""
        table_refs = self._embedded_objects.extract_table_refs(
            table,
            document,
        )
        if not table_refs:
            return

        for ref_index, embedded_ref in enumerate(table_refs):
            context = {
                **dict(image_context or {}),
                "docx_nesting_level": depth,
                "docx_image_context": "table",
                "docx_table_index": table_index,
                "docx_table_row": embedded_ref.get("table_row"),
                "docx_table_column": embedded_ref.get("table_column"),
                "docx_table_paragraph": embedded_ref.get(
                    "table_paragraph"
                ),
                "docx_embedded_object_context": "table",
            }
            for unit in self._iter_embedded_object_units(
                embedded_ref=embedded_ref,
                image_processor=image_processor,
                image_state=image_state,
                image_queue=image_queue,
                source_path=source_path,
                context=context,
                drawing_index=ref_index,
                prompt=prompt,
            ):
                item = unit.get("item")
                if item is not None:
                    yield item

    def _iter_paragraph_units(
        self,
        paragraph,
        document,
        source_path: str,
        depth: int,
        paragraph_index: int,
        image_processor,
        image_state,
        options,
        image_queue=None,
        section_tracker=None,
    ):
        """把一个段落转换成若干待合并单元（文本 + 图片 + 内嵌对象）。"""
        # 引用必须在文本判空之前取出，否则“只有图片/对象、没有文字”的段落会漏。
        embedded_refs = self._embedded_objects.extract_refs(
            paragraph,
            document,
        )
        ignored_rids = {
            str(ref.get("preview_relationship_id"))
            for ref in embedded_refs
            if ref.get("preview_relationship_id")
        }
        refs = image_processor.extract_refs(
            paragraph,
            document,
            ignore_relationship_ids=ignored_rids,
        )

        text = self._paragraphs.clean_text(getattr(paragraph, "text", ""))

        if text:
            prefix, number_depth = self._paragraphs.numbering_prefix(text)
            heading = self._paragraphs.heading_level(paragraph)

            unit = {
                "kind": "text",
                "type": self._paragraphs.paragraph_type(paragraph),
                "text": text,
                "role": "title" if heading else "body",
                "heading_level": heading,
                "depth": number_depth,
                "numbering": prefix,
                "metadata": {
                    "source": source_path,
                    "filename": Path(source_path).name,
                    "native_parse": True,
                    "parser_engine": "python-docx",
                    "docx_nesting_level": depth,
                    "docx_paragraph_index": paragraph_index,
                },
            }

            if section_tracker is not None:
                section_tracker.update_from_text_unit(unit)
                unit["metadata"].update(
                    self._section_metadata(section_tracker)
                )

            yield unit

        # 内嵌对象：OLE Excel 优先转结构化表格；失败时再回退预览图 OCR+VLM。
        for embedded_index, embedded_ref in enumerate(embedded_refs):
            embedded_context = {
                "docx_nesting_level": depth,
                "docx_image_context": "paragraph",
                "docx_paragraph_index": paragraph_index,
                "docx_drawing_index": embedded_index,
                "docx_embedded_object_context": "paragraph",
            }
            embedded_context.update(self._section_metadata(section_tracker))

            for unit in self._iter_embedded_object_units(
                embedded_ref=embedded_ref,
                image_processor=image_processor,
                image_state=image_state,
                image_queue=image_queue,
                source_path=source_path,
                context=embedded_context,
                drawing_index=embedded_index,
                prompt=options.vlm_prompt,
            ):
                yield unit

        for drawing_index, ref in enumerate(refs):
            image_context = {
                "docx_nesting_level": depth,
                "docx_image_context": "paragraph",
                "docx_paragraph_index": paragraph_index,
                "docx_drawing_index": drawing_index,
            }
            image_context.update(self._section_metadata(section_tracker))

            order_key = self._paragraph_order_key(
                depth=depth,
                paragraph_index=paragraph_index,
                drawing_index=drawing_index,
            )
            for unit in self._emit_image_ref(
                ref=ref,
                image_processor=image_processor,
                image_state=image_state,
                image_queue=image_queue,
                source_path=source_path,
                context=image_context,
                order_key=order_key,
                prompt=options.vlm_prompt,
            ):
                yield unit

    def _iter_embedded_object_units(
        self,
        *,
        embedded_ref,
        image_processor,
        image_state,
        image_queue,
        source_path: str,
        context: Dict[str, Any],
        drawing_index: int,
        prompt,
    ):
        """把一个内嵌对象转成待合并单元；失败时回退预览图。"""
        try:
            embedded_items = self._embedded_objects.parse_ref(
                embedded_ref,
                source_path=source_path,
                context=context,
            )
        except DocxEmbeddedObjectUnsupportedError as ex:
            preview_ref = self._embedded_objects.to_preview_image_ref(
                embedded_ref
            )
            if not config.DOCX_EMBEDDED_FALLBACK_IMAGE or preview_ref is None:
                logger.error(
                    "DOCX 内嵌对象不支持且无可用预览图，整份拒绝: "
                    "part=%s, error=%s",
                    embedded_ref.get("ole_part_name"),
                    ex,
                )
                raise
            yield from self._iter_preview_units(
                preview_ref=preview_ref,
                image_processor=image_processor,
                image_state=image_state,
                image_queue=image_queue,
                source_path=source_path,
                context=context,
                drawing_index=drawing_index,
                prompt=prompt,
            )
            return
        except DocxEmbeddedObjectError as ex:
            preview_ref = self._embedded_objects.to_preview_image_ref(
                embedded_ref
            )
            if not config.DOCX_EMBEDDED_FALLBACK_IMAGE or preview_ref is None:
                logger.error(
                    "DOCX 内嵌对象解析失败且无预览图，整份拒绝: "
                    "part=%s, error=%s",
                    embedded_ref.get("ole_part_name"),
                    ex,
                )
                raise
            logger.warning(
                "DOCX 内嵌对象解析失败，回退预览图 OCR+VLM: "
                "part=%s, error=%s",
                embedded_ref.get("ole_part_name"),
                ex,
            )
            yield from self._iter_preview_units(
                preview_ref=preview_ref,
                image_processor=image_processor,
                image_state=image_state,
                image_queue=image_queue,
                source_path=source_path,
                context=context,
                drawing_index=drawing_index,
                prompt=prompt,
            )
            return

        for item in embedded_items:
            yield {"kind": "embedded_object", "item": item}

    def _iter_preview_units(
        self,
        *,
        preview_ref: Dict[str, Any],
        image_processor,
        image_state,
        image_queue,
        source_path: str,
        context: Dict[str, Any],
        drawing_index: int,
        prompt,
    ):
        """把 OLE 预览图当普通图片发射，完整走 OCR + VLM。"""
        order_key = self._paragraph_order_key(
            depth=int(context.get("docx_nesting_level", 0) or 0),
            paragraph_index=int(
                context.get("docx_paragraph_index", 0) or 0
            ),
            drawing_index=drawing_index,
        )
        yield from self._emit_image_ref(
            ref=preview_ref,
            image_processor=image_processor,
            image_state=image_state,
            image_queue=image_queue,
            source_path=source_path,
            context=context,
            order_key=order_key,
            prompt=prompt,
        )

    def _emit_image_ref(
        self,
        *,
        ref,
        image_processor,
        image_state,
        image_queue,
        source_path: str,
        context: Dict[str, Any],
        order_key: str,
        prompt,
    ):
        """统一普通图片与 OLE 预览图的发射路径。"""
        if image_queue is not None:
            placeholders = image_queue.submit(
                ref,
                context=context,
                order_key=order_key,
            )
            for placeholder in placeholders:
                yield {"kind": "image", "item": placeholder}
            return

        for item in image_processor.recognize(
            ref=ref,
            state=image_state,
            source_path=source_path,
            prompt=prompt,
            context=context,
        ):
            yield {"kind": "image", "item": item}

    @staticmethod
    def iter_cell_blocks(cell):
        """按顺序产出单元格内的段落和表格，避免全量 list 展开。"""
        if hasattr(cell, "iter_inner_content"):
            return cell.iter_inner_content()

        # 兼容旧版 python-docx：段落与表格分开但顺序仍可用
        return chain(cell.paragraphs, cell.tables)

    @staticmethod
    def _body_batch_size() -> int:
        """正文落盘批次大小；<=0 表示只在块序列结束时统一落盘。"""
        try:
            return int(getattr(config, "DOCX_BODY_BATCH_SIZE", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _section_metadata(section_tracker) -> Dict[str, Any]:
        """把当前章节路径写入元素或图片上下文。"""
        if section_tracker is None:
            return {}

        path = list(section_tracker.current_path() or [])
        return {
            "chapter_path": path,
            "section_path": list(path),
            "chapter_title": section_tracker.current_title() or "",
        }

    @staticmethod
    def _paragraph_order_key(
        *,
        depth: int,
        paragraph_index: int,
        drawing_index: int,
    ) -> str:
        """段落图片的稳定顺序键，格式 depth:paragraph:drawing。"""
        return (
            f"{int(depth):02d}:{int(paragraph_index):08d}:"
            f"{int(drawing_index):03d}"
        )
