import logging
from dataclasses import replace
from dataclasses import replace
from pathlib import Path
import os
import re
import html
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from unstructured.partition.text import partition_text
from unstructured.partition.image import partition_image
from unstructured.partition.pdf import partition_pdf
from app.core.doc_service import DocService
from app.core.pdf_service import pdf_text_merger
from app.core.chunking import (
    ChunkOptions,
    chunk_items,
    mark_pre_chunked_chunks,
)

from app.parser.extractor_base import BaseParser 
import tempfile
import pypdfium2 as pdfium


from app.core.utils import config
from app.core.img_service import ocr_client
from app.core.img_service import vlm_client
from app.core.pdf_service import pdf_figures
from app.core.pdf_service.pdf_page_batch import PdfPageBatchProcessor    
from app.core.pdf_service.table_structure import table_element_to_structure
from app.core.pdf_service.pdf_text_merger import (
    annotate_chapter_tree,
    merge_chapter_tree,
)
from app.core.img_service import image_recognizer
from typing import Any, Dict, List, Optional, Tuple

from app.core.md_service import (
    MarkdownService,
)

from app.core.excel_service import ExcelService
from app.core.ppt_service import PptService
from app.core.txt_service import TxtService
from app.core.csv_service import CsvService


logger = logging.getLogger(__name__)


class UnstructuredParser(BaseParser):
    """基于 `unstructured` 的文件解析器实现。"""

    def __init__(self):
        super().__init__()
        self._doc_service = DocService(pdf_parser=self._parse_pdf)
        self._markdown_service = MarkdownService()
        self._excel_service = ExcelService()
        self._pdf_page_batch = PdfPageBatchProcessor()
        self._ppt_service = PptService()
        self._txt_service = TxtService()
        self._csv_service = CsvService()

    def parse(
        self,
        file_path: str,
        source_filename: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        p = Path(file_path)
        suffix = p.suffix.lower()

        # 提前分流：partition_pdf 在复杂 PDF 上会抛异常，若放在下面的 if/elif 链里，
        # 一旦抛出就整个分支跳过，连 OCR 兜底的机会都没有
        if suffix == ".pdf":
            return self._apply_chunking(self._parse_pdf(str(p)))

        # 图片同样提前分流：走 OCR + VLM 双引擎合并。
        # 原实现走 partition_image，它依赖 tesseract（本服务未安装），
        # 抽不出内容且不报错，表现为"成功但 0 元素"。
        # 用 config.IMAGE_SUFFIXES 而非硬编码集合，顺带修掉 .tif/.webp 漏判。
        if suffix in config.IMAGE_SUFFIXES:
            return self._apply_chunking(self._parse_image(str(p)))

        if suffix in {".doc", ".docx"}:
            raw_items = self._parse_office_document(str(p))
            return self._apply_chunking(
                raw_items,
                strict=True,
            )

        if suffix in {".ppt", ".pptx"}:
            items = self._ppt_service.parse(
                str(p),
                source_filename=source_filename,
            )
            items = self._finalize_items(items)
            return self._apply_ppt_chunking(items)

        if suffix == ".txt":
            items = self._txt_service.parse(
                str(p),
                source_filename=source_filename,
            )
            items = self._finalize_items(items)
            return self._apply_chunking(items, strict=True)

        if suffix == ".csv":
            items = self._csv_service.parse(
                str(p),
                source_filename=source_filename,
            )
            items = self._finalize_items(items)
            return self._apply_chunking(items, strict=True)

        if suffix == ".md":
            raw_items = self._markdown_service.parse(
                str(p),
                source_filename=source_filename,
            )
            items = self._finalize_items(raw_items)
            return self._apply_markdown_chunking(items, strict=True)
        elif suffix in {".xlsx", ".xls"}:
            # Excel 已增加宽表列分组和异常表自适应兜底；strict=True 表示
            # 切片失败时直接报错，禁止静默回退成未切片的原始大表。
            items = self._excel_service.parse(str(p))
            if source_filename:
                for item in items:
                    metadata = item.setdefault("metadata", {})
                    metadata["filename"] = source_filename
                    metadata["original_filename"] = source_filename
            return self._apply_chunking(
                items,
                strict=True,
            )
        else:
            elements = partition_text(filename=str(p),infer_table_structure=False)

        logger.info("已解析文件 %s，元素数量 %s", file_path, len(elements))
        logger.debug(
            "原始解析元素类型统计: %s",
            _element_type_counts(elements),
        )

        out: List[Dict[str, Any]] = []
        for idx, e in enumerate(elements):

            text = self._extract_text(e)

            if (not text or not text.strip()) and not _is_markdown_image_element(
                e, getattr(e, "element_type", type(e).__name__)
            ):
                continue

            etype = getattr(e, "element_type", None) or getattr(e, "__class__", type(e)).__name__
            content_type = self._classify_element(e, text)

            if content_type == "table":
                text = self._enhance_table(e, text)

            metadata = self._extract_metadata(e, file_path)
            item = {
                "doc_id": None,
                "element_id": f"{idx}",
                "parent_id": None,  # 后续 Parent 切片填充
                "type": str(etype),
                "content_type": content_type,
                "text": text,
                "metadata": metadata
            }
            out.append(item)

        return self._apply_chunking(out)

    

    def _parse_image(self, image_path: str) -> List[Dict[str, Any]]:
        """图片解析：OCR + VLM 双引擎识别，结果合并为一个元素。

        背景：原实现直接调 partition_image，它依赖 tesseract + 语言包，
        本服务容器里都没装（见 Dockerfile），所以图片一律抽不出内容且不报错。

        流程：
        1. 双引擎（image_recognizer）：OCR 版面还原 + VLM 语义描述 → 合并为一条
        2. 双引擎都为空时退回 partition_image（尽力而为）
        3. 三者都为空则明确报错，不再静默返回空
        """
        items: List[Dict[str, Any]] = []

        # 1. 双引擎
        if config.IMG_MERGE_ENABLED:
            items = image_recognizer.recognize(image_path)

        # 2. 退回原有实现
        if not items:
            logger.info("双引擎未取到内容，退回 partition_image: %s", image_path)
            try:
                elements = partition_image(filename=image_path, infer_table_structure=False)
            except Exception as ex:
                logger.warning("partition_image 失败: %s, error=%s", image_path, ex)
                elements = []

            for idx, e in enumerate(elements):
                text = self._extract_text(e)
                if not text or not text.strip():
                    continue

                etype = getattr(e, "element_type", None) or getattr(e, "__class__", type(e)).__name__
                content_type = self._classify_element(e, text)
                if content_type == "table":
                    text = self._enhance_table(e, text)

                items.append({
                    "doc_id": None,
                    "element_id": f"{idx}",
                    "parent_id": None,
                    "type": str(etype),
                    "content_type": content_type,
                    "text": text,
                    "metadata": self._extract_metadata(e, image_path),
                })

        if not items:
            raise ValueError(f"图片未解析出任何内容（OCR/VLM/partition_image 均为空）: {image_path}")

        logger.info("图片解析完成: %s, 元素数量 %s", image_path, len(items))
        items = self._fill_missing_fields(items)
        self._attach_table_structures(items)
        return items

    def _parse_markdown(
        self,
        md_path: str,
        source_filename: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """兼容旧调用：Markdown 细节统一由 MarkdownService 负责。"""
        return self._markdown_service.parse(
            md_path,
            source_filename=source_filename,
        )

    

    def _fill_missing_fields(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """补齐元素字段并重排 element_id。

        背景：ocr_client / vlm_client / image_recognizer 产出的元素只有
        text / content_type / metadata，缺 doc_id / parent_id / type。
        不补齐的话主服务 file_parser.py:313-316 会把 type 记成默认的
        'CompositeElement'、parent_id 恒为 None，
        与文字层元素的结构不一致（同一次响应里字段结构不统一，排查时很误导）。

        原来只有 _parse_image 做了这件事，PDF 路径漏了；
        抽成方法后文字层、OCR、VLM、图片区域四条路径共用。
        """
        # content_type -> type 的默认值。用 unstructured 风格的类名，
        # 让主服务按 original_type 排查时能看出这是哪一类内容
        type_by_content_type = {
            'table': 'Table',
            'image': 'Image',
            'code': 'CodeSnippet',
        }
        content_type_by_type = {
            'Table': 'table',
            'Image': 'image',
            'Code': 'code',
            'CodeSnippet': 'code',
        }

        for new_idx, item in enumerate(items):
            item['element_id'] = f"{new_idx}"
            item.setdefault('doc_id', None)
            item.setdefault('parent_id', None)

            if not item.get('content_type'):
                item['content_type'] = content_type_by_type.get(
                    str(item.get('type') or ''),
                    'text',
                )

            if not item.get('type'):
                item['type'] = type_by_content_type.get(
                    item.get('content_type'),
                    'CompositeElement',
                )

        return items

    def _attach_table_structures(self, items: List[Dict[str, Any]]) -> None:
        if not config.STRUCTURED_TABLE_ENABLED:
            return

        for item in items:
            if item.get("content_type") != "table":
                continue

            try:
                structured = table_element_to_structure(
                    item,
                    view=config.STRUCTURED_OUTPUT_DEFAULT_VIEW,
                )
            except Exception as ex:
                logger.warning(
                    "表格结构化失败，保留原始表格: page=%s, error=%s",
                    (item.get("metadata") or {}).get("page"),
                    ex,
                )
                continue

            metadata = item.setdefault("metadata", {})
            metadata["structured_table"] = structured

    def _parse_pdf(self, pdf_path: str) -> List[Dict[str, Any]]:
        """PDF 解析：文字层优先，缺页用 OCR 补齐。

        背景：原实现用 strategy="fast"，只读 PDF 文字层。扫描件/图片导出的 PDF
        没有文字层，抽出来是空的，且不报错，表现为「成功但没内容」。

        流程：
        1. partition_pdf(strategy="fast") 拿文字层元素（失败不致命）
        2. pypdfium2 取总页数
        3. 缺页 = 全部页 - 有文字的页，逐页渲染后送 OCR
        4. 文字元素与 OCR 元素按页码合并
        """
        text_items: List[Dict[str, Any]] = []
        pdf_page_count = self._get_pdf_page_count(pdf_path)

        # 1. 先取文字层；任何异常都不致命，缺页会由 OCR 兜住
        try:
            elements = partition_pdf(
                filename=pdf_path,
                strategy="fast",
                infer_table_structure=False,
            )
        except Exception as ex:
            logger.warning("PDF 文字层提取失败，将整篇走 OCR: %s, error=%s", pdf_path, ex)
            elements = []

        logger.info(
            "PDF 文字层提取完成: %s, 元素数量=%s",
            pdf_path,
            len(elements),
        )
        # 2. 复用原有元素转换逻辑，逐页记录哪些页有文字
        pages_with_text = set()
        for idx, e in enumerate(elements):
            text = self._extract_text(e)
            if not text or not text.strip():
                continue

            etype = getattr(e, "element_type", None) or getattr(e, "__class__", type(e)).__name__
            content_type = self._classify_element(e, text, detect_code=False)
            if content_type == "table":
                text = self._enhance_table(e, text)

            metadata = self._extract_metadata(e, pdf_path)
            page_no = metadata.get("page")
            if page_no is not None:
                pages_with_text.add(page_no)

            text_items.append({
                "doc_id": None,
                "element_id": f"{idx}",
                "parent_id": None,
                "type": str(etype),
                "content_type": content_type,
                "text": text,
                "metadata": metadata,
            })

        # 2.1 提取文字层表格：只处理有文字层页面，使用pdfplumber
        table_items: List[Dict[str, Any]] = []
        text_page_figure_regions: Dict[int, List[Dict[str, Any]]] = {}

        if (
            config.PDFPLUMBER_TABLE_ENABLED
            or config.PDF_TEXT_PAGE_FIGURE_ENABLED
        ) and pages_with_text:
            try:
                (
                    table_items,
                    text_page_figure_regions,
                ) = pdf_figures.scan_text_pages(
                    pdf_path,
                    pages=pages_with_text,
                    include_tables=config.PDFPLUMBER_TABLE_ENABLED,
                    include_figures=config.PDF_TEXT_PAGE_FIGURE_ENABLED,
                )
            except Exception as ex:
                logger.warning(
                    "PDF 文字层表格/图片区域扫描失败: %s, error=%s",
                    pdf_path,
                    ex,
                )
                table_items = []
                text_page_figure_regions = {}

        if table_items:
            text_items = (
                pdf_figures.remove_text_items_duplicated_in_tables(
                    text_items,
                    table_items,
                )
            )


        # # 2.2 文字层页面中的独立 Figure：
        # # DOC/DOCX 转 PDF 后的流程图页通常有页眉/标题文字，
        # # 但它们同时包含一个标记为 Figure 的图片对象。
        # # 必须把这类页面单独送入 OCR 分支，否则会被“整页有文字”规则跳过。
        # text_page_figure_regions: Dict[int, List[Dict[str, Any]]] = {}
        # if config.PDF_TEXT_PAGE_FIGURE_ENABLED and pages_with_text:
        #     try:
        #         text_page_figure_regions = pdf_figures.find_text_page_figure_regions(
        #             pdf_path,
        #             pages=pages_with_text,
        #         )
        #     except Exception as ex:
        #         logger.warning(
        #             'PDF 文字层 Figure 扫描失败: %s, error=%s',
        #             pdf_path,
        #             ex,
        #         )
        #         text_page_figure_regions = {}

        # 3. 找出没有文字的页
        scanned_pages: List[int] = []
        if pdf_page_count > 0:
            # 页码为 1 基，与 partition_pdf 的 metadata.page_number 一致（已实测）
            scanned_pages = [
                page_no for page_no in range(1, pdf_page_count + 1)
                if page_no not in pages_with_text
            ]

        if scanned_pages:
            logger.info(
                "PDF %s 共 %s 页，其中 %s 页无文字层，转 OCR: %s",
                pdf_path, pdf_page_count, len(scanned_pages), scanned_pages,
            )

        # 4. 缺页渲染 + OCR
        ocr_items = self._pdf_page_batch.process(
            pdf_path=pdf_path,
            page_numbers=scanned_pages,
            extra_figure_regions=text_page_figure_regions,
        )

        # 5. 按页码 + bbox 还原真实阅读顺序
        entries = (
            [(item, 0, order) for order, item in enumerate(text_items)]
            + [(item, 1, order) for order, item in enumerate(table_items)]
            + [(item, 2, order) for order, item in enumerate(ocr_items)]
        )

        entries.sort(
            key=_reading_order_entry_key,
        )

        out = [entry[0] for entry in entries]

        # PDF 不对外提供 code 类型，统一按正文继续排序、合并和切片。
        out = self._normalize_pdf_code_items(out)

        # 先删除页眉页脚，避免它们夹在跨页续句之间。
        out = self._drop_header_footer(out)

        # 新增：再合并跨页续句。
        out = pdf_text_merger.merge_cross_page_continuations(out)

        if config.PDF_CHAPTER_TREE_ENABLED:
            use_chapter_annotation = (
                bool(getattr(config, 'CHUNKING_ENABLED', False))
                and bool(
                    getattr(
                        config,
                        'PDF_CHAPTER_ANNOTATE_WHEN_CHUNKING',
                        True,
                    )
                )
            )
            if use_chapter_annotation:
                out = annotate_chapter_tree(out)
            else:
                out = merge_chapter_tree(out)

        self._fill_missing_fields(out)
        self._attach_table_structures(out)

        # 8. 文字层与 OCR 都为空时明确报错，不再静默返回空
        if not out:
            raise ValueError(f"PDF 未解析出任何内容（文字层与 OCR 均为空）: {pdf_path}")

        logger.info(
            "PDF 解析完成: %s, 元素数量 %s（文字 %s + 表格 %s + OCR %s）",
            pdf_path,
            len(out),
            len(text_items),
            len(table_items),
            len(ocr_items),
        )

        return out

    def _drop_header_footer(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """剔除跨页重复的页眉 / 页脚。

        - 页脚：普通文字 + 跨页重复（≥MIN_REPEAT_PAGES 页）+ bbox 落在页面底部区域
        - 页眉：同上，落在页面顶部区域
        - 页眉表格：table + 行数 ≤ TABLE_MAX_ROWS + cell 全部为短文本

        【v3 要点】页高按坐标系分开估计，**OCR 元素也参与判断**：
        - PDF 文字层 = 点坐标，用 HEADER_FOOTER_* 的同一套比例；
        - OCR / VLM 元素 = 渲染图像素坐标，页高取 metadata['ocr_page_size']。
        原来的实现因为"两套坐标不能混算"就整体跳过了 OCR 元素，结果扫描件
        （恰恰最需要过滤）一条页眉页脚都不删 —— 见 _ocr_pdf_pages 写入的
        ocr_page_size。

        页眉表格里的「文件编号 / 版本 / 生效日期」会被提取到首个保留元素的
        metadata['document_header']，避免文档级信息随表格一起丢掉。
        """
        if not config.HEADER_FOOTER_ENABLED or not items:
            return items

        # ① 按坐标系分别估计每页页高
        page_height_pdf: Dict[int, float] = {}
        page_height_ocr: Dict[int, float] = {}
        for item in items:
            md = item.get("metadata") or {}
            page, bbox = md.get("page"), md.get("bbox")
            if page is None or not bbox:
                continue
            if _is_ocr_origin_item(item):
                size = md.get("ocr_page_size") or []
                height = (
                    float(size[1])
                    if len(size) == 2 and float(size[1] or 0) > 0
                    else float(bbox[3])       # 服务没给尺寸时用本页最大底边兜底
                )
                page_height_ocr[page] = max(page_height_ocr.get(page, 0.0), height)
            else:
                page_height_pdf[page] = max(page_height_pdf.get(page, 0.0), float(bbox[3]))

        if not page_height_pdf and not page_height_ocr:
            return items

        min_pages = max(2, int(config.HEADER_FOOTER_MIN_REPEAT_PAGES))
        bottom_ratio = float(config.HEADER_FOOTER_BOTTOM_RATIO)
        top_ratio = float(config.HEADER_FOOTER_TOP_RATIO)

        # ② 统计「规范化文本 -> 出现页集合」。
        #    不再排除 OCR 元素：扫描件的页眉页脚恰恰只出现在 OCR 元素里
        seen_pages: Dict[str, set] = {}
        for item in items:
            if item.get("content_type") == "table":
                continue
            text = _normalize_repeat_text(item.get("text") or "")
            page = (item.get("metadata") or {}).get("page")
            if text and page is not None:
                seen_pages.setdefault(text, set()).add(page)

        repeated = {t for t, pages in seen_pages.items() if len(pages) >= min_pages}

        kept: List[Dict[str, Any]] = []
        dropped_footer = 0
        dropped_header = 0
        dropped_header_table = 0
        header_meta: Dict[str, str] = {}

        for item in items:
            md = item.get("metadata") or {}
            ctype = item.get("content_type")
            page, bbox = md.get("page"), md.get("bbox")

            # ③ 页眉 / 页脚：跨页重复 + 落在页面的顶部或底部区域
            if ctype != "table" and bbox:
                height = _page_height_for_item(
                    item,
                    page,
                    page_height_pdf,
                    page_height_ocr,
                )
                if height > 0:
                    text = _normalize_repeat_text(item.get("text") or "")
                    if text in repeated:
                        top, bottom = float(bbox[1]), float(bbox[3])
                        if bottom_ratio > 0 and top >= height * bottom_ratio:
                            dropped_footer += 1
                            continue
                        if top_ratio > 0 and bottom <= height * top_ratio:
                            dropped_header += 1
                            continue

            # ④ 页眉表格
            if ctype == "table" and _is_header_table(item):
                header_meta.update(_header_table_meta(item))
                dropped_header_table += 1
                continue

            kept.append(item)

        # ⑤ 文档级头信息挂到首个元素，避免信息丢失
        if header_meta and kept:
            kept[0].setdefault("metadata", {})["document_header"] = header_meta

        logger.info(
            "页眉页脚过滤: 删除页脚 %s 条, 删除页眉 %s 条, 删除页眉表格 %s 个, 剩余 %s 个元素",
            dropped_footer, dropped_header, dropped_header_table, len(kept),
        )
        return kept

    def _get_pdf_page_count(self, pdf_path: str) -> int:
        """用 pypdfium2 取 PDF 页数。

        注意：本服务没有 pymupdf/fitz，不要改用它；
        pypdfium2 也不依赖 poppler，这也是不用 pdf2image 的原因。
        """
        try:
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(pdf_path)
            try:
                return len(pdf)
            finally:
                # 必须关闭，否则进程会残留未释放的文档句柄
                pdf.close()
        except Exception as ex:
            logger.error("获取 PDF 页数失败: %s, error=%s", pdf_path, ex)
            return 0


    def _parse_office_document(
        self,
        office_path: str,
    ) -> List[Dict[str, Any]]:
        """Word 文档解析入口，具体流程委派给 doc_service。"""
        return self._finalize_items(
            self._doc_service.parse(office_path)
        )


    def _finalize_items(
        self,
        items: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """原生路径与 PDF 路径共用的收尾处理。"""
        self._fill_missing_fields(items)
        self._attach_table_structures(items)
        return items

    def _apply_chunking(
        self,
        items: List[Dict[str, Any]],
        *,
        strict: bool = False,
        options: Optional[ChunkOptions] = None,
    ) -> List[Dict[str, Any]]:
        """在所有解析分支出口执行统一字符切片。"""

        effective_options = options or ChunkOptions.from_config()
        try:
            result = chunk_items(items, effective_options)
            logger.info(
                "统一切片完成: 原始元素 %s，输出元素 %s，启用=%s，策略=%s",
                len(items),
                len(result),
                effective_options.enabled,
                effective_options.strategy,
            )
            return result
        except Exception as ex:
            logger.exception(
                "统一切片失败: strict=%s, error=%s",
                strict,
                ex,
            )
            if strict:
                # DOCX / DOC 图片与长文档链路：切片失败必须整单拒绝，
                # 不允许把未切片的原始元素当成成功结果。
                raise RuntimeError(
                    f"统一字符切片失败，拒绝返回部分结果: {ex}"
                ) from ex
            # 其他格式保持旧的容错语义：切片失败时保留原始元素。
            return items

        

    def _apply_markdown_chunking(
        self,
        items: List[Dict[str, Any]],
        *,
        strict: bool = True,
    ) -> List[Dict[str, Any]]:
        """Markdown 使用标题感知切片，并保留解析侧最终 chunk。"""
        base_options = ChunkOptions.from_config()
        options = replace(
            base_options,
            strategy=config.MD_CHUNKING_STRATEGY,
            multipage_sections=config.MD_CHUNKING_MULTIPAGE_SECTIONS,
        )
        chunked = self._apply_chunking(
            items,
            strict=strict,
            options=options,
        )
        # 只有 Markdown 在这里打"解析侧已切片"标记：主服务据此跳过 MD
        # 的二次切片；其余格式继续保留主服务原有切片行为。
        return mark_pre_chunked_chunks(chunked, options)

    def _apply_ppt_chunking(
        self,
        items: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """PPT 使用 by_title，并禁止一个 chunk 跨越多个 slide。"""
        options = replace(
            ChunkOptions.from_config(),
            strategy="by_title",
            multipage_sections=False,
        )
        result = self._apply_chunking(
            items,
            strict=True,
            options=options,
        )
        for item in result:
            metadata = item.setdefault("metadata", {})
            metadata["pre_chunked"] = True
            metadata["chunking_owner"] = "unstructured_parser"
        return result

    def _normalize_pdf_code_items(
        self,
        items: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """移除 PDF 的 code 类型，同时保留元素文本与顺序。"""
        for item in items:
            content_type = str(item.get('content_type') or '').strip().lower()
            item_type = str(item.get('type') or '').strip().lower()
            metadata = item.get('metadata')
            block_label = (
                str(metadata.get('block_label') or '').strip().lower()
                if isinstance(metadata, dict)
                else ''
            )

            if (
                content_type not in {'code', 'codesnippet'}
                and item_type not in {'code', 'codesnippet'}
                and block_label not in {'code', 'codesnippet'}
            ):
                continue

            item['content_type'] = 'text'
            item['type'] = 'NarrativeText'

            if isinstance(metadata, dict) and block_label in {'code', 'codesnippet'}:
                metadata['block_label'] = 'text'

        return items

    def _classify_element(
        self,
        e,
        text: str,
        detect_code: bool = True,
    ) -> str:
        """处理内容分类"""
        cname = str(e.__class__.__name__).lower()
        text_lower = text.lower()

        # image
        if "image" in cname or hasattr(e, "image"):
            return "image"

        # table
        if "table" in cname or hasattr(e, "cells"):
            return "table"

        # code
        if detect_code and any(keyword in text_lower for keyword in [
            "def ", "class ", "import ", "public ", "function ", "{", "};"
        ]):
            return "code"

        # list
        if "list" in cname or "listitem" in cname:
            return "text"

        return "text"
    


    def _extract_text(self, e) -> str:
        """安全提取文本"""
        try:
            if hasattr(e, "get_text"):
                return e.get_text()
            return getattr(e, "text", str(e))
        except Exception:
            return str(e)

    def _extract_metadata(self, e, file_path: str) -> Dict[str, Any]:
        """提取元数据。"""

        meta = {}
        if hasattr(e, "metadata"):
            m = e.metadata

            coordinates = getattr(m, "coordinates", None)
            coordinates_data = None
            bbox_data = None

            if coordinates is not None:
                points = getattr(coordinates, "points", None)
                system = getattr(coordinates, "system", None)

                coordinates_data = {
                    "points": [list(point) for point in points] if points else None,
                    "system": type(system).__name__ if system is not None else None,
                }

                # 统一由 points 计算 bbox；不再单独维护 bbox 变量。
                bbox_data = _points_to_bbox(points)

            meta = {
                "source": file_path,
                "page": getattr(m, "page_number", None),
                "filename": getattr(m, "filename", None),
                "coordinates": coordinates_data,
                "bbox": bbox_data,
            }

            image_url = getattr(m, "image_url", None)
            image_base64 = getattr(m, "image_base64", None)
            image_mime_type = getattr(m, "image_mime_type", None)

            if image_url or image_base64 or image_mime_type:
                meta.update({
                    "image_origin": "md_image_raw",
                    "md_image_url": image_url,
                    "md_image_mime_type": image_mime_type,
                    "md_image_base64_len": len(image_base64) if image_base64 else 0,
                })
        else:
            meta = {
                "source": file_path
            }

        return meta
    


    
    def _enhance_table(self, e, fallback_text: str) -> str:
        """增强表格语义，输出md格式的表格"""
        try:
            if hasattr(e, "metadata") and hasattr(e.metadata, "text_as_html"):
                return e.metadata.text_as_html

            if hasattr(e, "cells"):
                # 简单拼接
                rows = []
                for row in e.cells:
                    rows.append(" | ".join(map(str, row)))
                return "\n".join(rows)

        except Exception as ex:
            logger.warning("表格增强失败: %s", ex)

        return fallback_text

def _html_to_plain_text(value: str) -> str:
    """把表格 HTML / 实体转成用于向量化的纯文本。"""
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return " ".join(html.unescape(text).split())

def _points_to_bbox(points) -> Optional[List[float]]:
    """把坐标点集折算成轴对齐 bbox，格式 [x0, y0, x1, y1]。

    坐标系说明：fast 策略走 unstructured 的 pdfminer 实现，
    其 coordinates.points 取自 `rect_to_bbox`（已把 pdfminer 的左下原点翻转），
    即左上原点、y 向下增大，单位是 PDF 点（72dpi）。
    pdfplumber 的 table.bbox 同为 PDF 点、左上原点，所以两者可直接比较，
    pdf_figures 里的重叠率计算才成立。

    md/txt/xlsx 等没有 coordinates，返回 None。
    坐标点不足 2 个的退化情况同样返回 None，避免用 0 面积去算重叠率。
    """
    if not points:
        return None

    xs: List[float] = []
    ys: List[float] = []
    for point in points:
        if point is None or len(point) < 2:
            continue
        xs.append(float(point[0]))
        ys.append(float(point[1]))

    if not xs or not ys:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]

def _is_markdown_image_element(e, etype: str) -> bool:
    """判断 partition_md 产出的是否为图片元素。

    只认 Image 类型，不认"正文里恰好含图片语法"的情况：
    - 0.18.x 实测：图片 → Image；围栏代码块里的图片语法 → CodeSnippet
    - hasattr(e, "image") 是历史遗留判定（_classify_element 里也在用），保留兼容
    """
    if str(etype).lower() == "image":
        return True
    if str(e.__class__.__name__).lower() == "image":
        return True
    metadata = getattr(e, "metadata", None)
    return bool(
        getattr(metadata, "image_url", None)
        or getattr(metadata, "image_base64", None)
    )


def _item_bbox(item):
    metadata = item.get("metadata") or {}
    bbox = metadata.get("bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        return [float(value) for value in bbox[:4]]

    # 兜底：老数据 / OCR 结果没有 bbox，才从 points 现算
    return _points_to_bbox((metadata.get("coordinates") or {}).get("points"))


def _reading_order_key(page, item, source_rank, order):
    bbox = _item_bbox(item)
    if bbox is None:
        return (page, float("inf"), float("inf"), source_rank, order)
    return (page, round(bbox[1], 2), round(bbox[0], 2), source_rank, order)

def _reading_order_entry_key(entry) -> tuple:
    """PDF 元素排序键；entry 为 (item, source_rank, order)。"""

    item = entry[0]
    page = (item.get("metadata") or {}).get("page") or 0
    return _reading_order_key(
        page=page,
        item=item,
        source_rank=entry[1],
        order=entry[2],
    )


def _is_ocr_origin_item(item: Dict[str, Any]) -> bool:
    """判断元素是否来自 OCR/VLM 像素坐标系。"""

    metadata = item.get("metadata") or {}
    return (
        bool(metadata.get("image_origin"))
        and str(metadata.get("bbox_space") or "ocr") != "pdf"
    )


def _page_height_for_item(
    item: Dict[str, Any],
    page: Any,
    page_height_pdf: Dict[int, float],
    page_height_ocr: Dict[int, float],
) -> float:
    """按元素所属坐标系取页高。"""

    if _is_ocr_origin_item(item):
        return page_height_ocr.get(page, 0.0)
    return page_height_pdf.get(page, 0.0)


def _normalize_repeat_text(text: str) -> str:
    """压掉全部空白与 HTML 标签，用于「跨页是否同一内容」的比较。

    默认把数字折叠成 #：页码「4/8」「5/8」这类只有数字在变的页眉页脚，
    不折叠就永远匹配不上。用 HEADER_FOOTER_MASK_DIGITS=false 关闭。
    """
    plain = re.sub(r"<[^>]+>", "", text or "")
    plain = re.sub(r"\s+", "", plain)
    if config.HEADER_FOOTER_MASK_DIGITS:
        plain = re.sub(r"\d", "#", plain)
    return plain


def _is_header_table(item: Dict[str, Any]) -> bool:
    """页眉表格判定：行数少 + 所有 cell 都是短文本。

    真实数据表格（如修订记录表 12 行、cell 长达 272 字）会被行数与
    cell 长度双重挡掉，不会误伤。
    """
    if item.get("content_type") != "table":
        return False

    html = item.get("text") or ""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I)
    if not rows or len(rows) > int(config.HEADER_FOOTER_TABLE_MAX_ROWS):
        return False

    max_len = 0
    for row in rows:
        for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I):
            plain = re.sub(r"<[^>]+>", "", cell)
            max_len = max(max_len, len(re.sub(r"\s+", " ", plain).strip()))

    return max_len <= int(config.HEADER_FOOTER_TABLE_CELL_MAX_CHARS)


def _header_table_meta(item: Dict[str, Any]) -> Dict[str, str]:
    """从页眉表格里提取文档级信息（文件编号 / 版本 / 生效日期）。"""
    meta: Dict[str, str] = {}
    html = item.get("text") or ""

    for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", html, re.S | re.I):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cell)).strip()
        if not text:
            continue
        for key in ("文件编号", "版本", "生效日期"):
            if text.startswith(key) and key not in meta:
                meta[key] = text

    return meta

def _element_type_counts(elements) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for element in elements:
            type_name = getattr(
                element,
                "element_type",
                type(element).__name__,
            )
            key = str(type_name)
            counts[key] = counts.get(key, 0) + 1
        return counts
