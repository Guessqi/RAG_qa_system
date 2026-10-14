import logging
import os
import re
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from unstructured.partition.xlsx import partition_xlsx

from app.core.pdf_service.table_structure import table_element_to_structure
from app.core.utils import config

from app.core.utils.libreoffice import normalize_excel_path
from .images import XlsxImageProcessor, is_image_function
from .images import _safe_suffix as _safe_image_suffix
from .models import XlsxImageRef, XlsxImageState, XlsxParseOptions
from .xlsx_repair import (
    is_multicellrange_error,
    repair_workbook_sqref,
)

logger = logging.getLogger(__name__)

_TABLE_OPEN_RE = re.compile(r"<table\b[^>]*>", re.I)
_ROW_RE = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S | re.I)


def _ensure_table_header_html(html: str) -> str:
    """把表格首行包装成 <thead>，让官方 chunker 能识别并重复表头。

    partition_xlsx 交给我们的 text_as_html 已经经过 HtmlTable 归一化：
    <thead> 被拆掉、<th> 被改成 <td>，导致 repeat_table_headers 失效。
    这里按「首行即表头」的业务约定重新补回表头语义。
    """
    if not html or "<table" not in html.lower():
        return html
    if "<thead" in html.lower():
        return html

    table_match = _TABLE_OPEN_RE.search(html)
    row_match = _ROW_RE.search(html)
    if not table_match or not row_match:
        return html
    if row_match.start() < table_match.end():
        return html

    header_row = row_match.group(0)
    header_row = re.sub(r"<td\b", "<th", header_row, flags=re.I)
    header_row = re.sub(r"</td\s*>", "</th>", header_row, flags=re.I)
    thead = f"<thead>{header_row}</thead>"
    return html[: row_match.start()] + thead + html[row_match.end():]



class ExcelService:
    """Excel 独立解析入口"""

    def __init__(
        self,
        image_processor: Optional[XlsxImageProcessor] = None,
    ):
        self._image_processor = image_processor or XlsxImageProcessor()

    def parse(
        self,
        excel_path: str,
        options: Optional[XlsxParseOptions] = None,
    ) -> List[Dict[str, Any]]:
        """Excel 解析完整入口；最终切片仍由 UnstructuredParser 执行。"""
        options = options or XlsxParseOptions()
        state = XlsxImageState()
        table_structure = (
            bool(config.XLSX_TABLE_STRUCTURE_ENABLED)
            if options.table_structure is None
            else bool(options.table_structure)
        )

        with (
            normalize_excel_path(excel_path) as normalized,
            ExitStack() as cleanup,
        ):
            parse_path = normalized.path

            (
                elements,
                workbook_path,
                repaired_path,
            ) = self._partition_with_sqref_retry(
                parse_path=parse_path,
                table_structure=table_structure,
                excel_path=excel_path,
            )
            if repaired_path:
                cleanup.callback(
                    self._remove_temp_file,
                    repaired_path,
                )

            # 工作簿预检：对比 workbook 声明的工作表 vs 实际解析出的工作表。
            audit = self._audit_workbook_sheets(
                workbook_path,
                elements,
            )

            # 逐工作表统计元素数，缺表时一眼可见。
            if config.XLSX_LOG_SHEET_COUNTS:
                sheet_counts: Dict[str, int] = {}
                for element in elements:
                    name = str(
                        getattr(
                            getattr(element, "metadata", None),
                            "page_name",
                            "",
                        )
                        or ""
                    )
                    if name:
                        sheet_counts[name] = sheet_counts.get(name, 0) + 1
                logger.info("Excel 各工作表元素数: %s", sheet_counts)

            if config.XLSX_REQUIRE_ALL_SHEETS and audit["missing_sheets"]:
                raise ValueError(
                    "Excel 存在未解析工作表，拒绝返回部分结果: "
                    f"missing={audit['missing_sheets']}, file={excel_path}"
                )

            out: List[Dict[str, Any]] = []
            skipped_image_functions = 0
            seen_sheets: Set[str] = set()

            for idx, element in enumerate(elements):
                # 工作表边界标记：chunk_service 据此断开 pending，
                # 保证不同工作表不会被切进同一个 chunk。
                # 必须在 is_image_function / 空文本判断之前调用，
                # 否则只有图片函数或空单元格的工作表会漏掉边界。
                marker = self._build_sheet_marker(
                    element=element,
                    source_path=excel_path,
                    idx=idx,
                    seen_sheets=seen_sheets,
                )
                if marker is not None:
                    out.append(marker)

                text = self._extract_text(element)

                # 图片函数由 XlsxImageProcessor 单独处理，不能进入正文。
                if is_image_function(text):
                    skipped_image_functions += 1
                    logger.info(
                        "跳过 Excel 图片函数串: element=%s, text=%s",
                        idx,
                        text[:120],
                    )
                    continue

                if not text or not text.strip():
                    continue

                item = self._build_text_item(
                    element=element,
                    text=text,
                    source_path=excel_path,
                    idx=idx,
                )
                out.append(item)

            # 文本和图片都使用归一化 / sqref 修复后的 XLSX；
            # metadata 仍使用用户上传的原始路径。
            refs = self._image_processor.collect(
                workbook_path,
                options=options,
            )
            image_items = self._collect_image_items(
                refs=refs,
                state=state,
                options=options,
                source_path=excel_path,
            )
            out.extend(image_items)

            out = self._finalize_items(out)

            logger.info(
                "Excel 解析完成: %s, 转换=%s, 原始元素=%s, 图片引用=%s, "
                "跳过图片函数=%s, 输出元素=%s",
                excel_path,
                normalized.converted,
                len(elements),
                len(refs),
                skipped_image_functions,
                len(out),
            )

            if not out:
                raise ValueError(
                    f"Excel 未解析出任何内容（正文与图片均为空）: {excel_path}"
                )
            return out

    def _partition_with_sqref_retry(
        self,
        *,
        parse_path: str,
        table_structure: bool,
        excel_path: str,
    ) -> Tuple[List[Any], str, Optional[str]]:
        """解析 xlsx；遇到非法 sqref 时修复一次后重试。

        返回 (elements, workbook_path, repaired_path)。repaired_path 非空时，
        调用方必须在所有后续 openpyxl 操作完成后删除它。
        """

        try:
            elements = partition_xlsx(
                filename=parse_path,
                infer_table_structure=table_structure,
            )
            return elements, parse_path, None
        except Exception as error:
            repaired_path = None
            if (
                config.XLSX_REPAIR_INVALID_SQREF
                and is_multicellrange_error(error)
            ):
                try:
                    repaired_path = repair_workbook_sqref(parse_path)
                except Exception as repair_error:
                    logger.warning(
                        "sqref 修复失败，保留原始解析错误: file=%s, error=%s",
                        excel_path,
                        repair_error,
                    )
                    repaired_path = None
                else:
                    if repaired_path is None:
                        logger.warning(
                            "检测到 MultiCellRange 错误，但未找到可规范化的 sqref: file=%s",
                            excel_path,
                        )
            elif is_multicellrange_error(error):
                logger.warning(
                    "检测到 MultiCellRange 错误，但 XLSX_REPAIR_INVALID_SQREF 已关闭: file=%s",
                    excel_path,
                )

            if not repaired_path:
                logger.error(
                    "partition_xlsx 失败: %s, error=%s",
                    excel_path,
                    error,
                    exc_info=error,
                )
                raise ValueError(
                    f"Excel 解析失败: {excel_path}"
                ) from error

            try:
                elements = partition_xlsx(
                    filename=repaired_path,
                    infer_table_structure=table_structure,
                )
            except Exception as retry_error:
                self._remove_temp_file(repaired_path)
                logger.error(
                    "partition_xlsx 修复 sqref 后仍失败: %s, error=%s",
                    excel_path,
                    retry_error,
                    exc_info=retry_error,
                )
                raise ValueError(
                    f"Excel 解析失败: {excel_path}"
                ) from retry_error

            return elements, repaired_path, repaired_path

    @staticmethod
    def _remove_temp_file(path: Optional[str]) -> None:
        if not path:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    def _build_text_item(
        self,
        element,
        text: str,
        source_path: str,
        idx: int,
    ) -> Dict[str, Any]:
        etype = (
            getattr(element, "element_type", None)
            or getattr(element, "__class__", type(element)).__name__
        )
        content_type = self._classify_element(element, text)
        if content_type == "table":
            text = self._enhance_table(element, text)
        return {
            "doc_id": None,
            "element_id": f"{idx}",
            "parent_id": None,
            "type": str(etype),
            "content_type": content_type,
            "text": text,
            "metadata": self._extract_metadata(element, source_path),
        }

    @staticmethod
    def _extract_text(element) -> str:
        try:
            if hasattr(element, "get_text"):
                return element.get_text()
            return getattr(element, "text", str(element))
        except Exception:
            return str(element)

    @staticmethod
    def _classify_element(element, text: str) -> str:
        class_name = str(element.__class__.__name__).lower()
        text_lower = (text or "").lower()
        if "image" in class_name or hasattr(element, "image"):
            return "image"
        if "table" in class_name or hasattr(element, "cells"):
            return "table"
        if any(keyword in text_lower for keyword in (
            "def ", "class ", "import ", "public ", "function ", "{", "};"
        )):
            return "code"
        return "text"

    @staticmethod
    def _enhance_table(element, fallback_text: str) -> str:
        try:
            metadata = getattr(element, "metadata", None)
            text_as_html = getattr(metadata, "text_as_html", None)
            if text_as_html:
                if config.XLSX_TABLE_FIRST_ROW_AS_HEADER:
                    return _ensure_table_header_html(text_as_html)
                return text_as_html
            cells = getattr(element, "cells", None)
            if cells:
                return "\n".join(
                    " | ".join(map(str, row)) for row in cells
                )
        except Exception as ex:
            logger.warning("Excel 表格增强失败: %s", ex)
        return fallback_text

    @staticmethod
    def _extract_metadata(element, source_path: str) -> Dict[str, Any]:
        metadata = getattr(element, "metadata", None)
        sheet_name = getattr(metadata, "page_name", None)
        sheet_index = getattr(metadata, "page_number", None)
        return {
            "source": source_path,
            "page": sheet_index,
            "filename":
                getattr(metadata, "filename", None)
                or Path(source_path).name,
            # 与 images.py 保持同一命名规范，文本/表格也带上工作表身份。
            "xlsx_sheet": sheet_name,
            "xlsx_sheet_index": sheet_index,
        }

    def _build_sheet_marker(
        self,
        element,
        source_path: str,
        idx: int,
        seen_sheets: Set[str],
    ) -> Optional[Dict[str, Any]]:
        """为每张工作表生成一个唯一的边界标记元素。

        标记本身不是文档内容：chunk_service 读到标记会先把上一张表
        切完再丢弃标记自身，从而保证不同工作表不会被合并到同一个
        chunk，也不会把「工作表：X」写进检索文本。
        """
        if not config.XLSX_SHEET_MARKER_ENABLED:
            return None

        metadata = getattr(element, "metadata", None)
        sheet_name = getattr(metadata, "page_name", None)
        if not sheet_name:
            return None

        sheet_key = str(sheet_name)
        if sheet_key in seen_sheets:
            return None
        seen_sheets.add(sheet_key)

        sheet_index = getattr(metadata, "page_number", None)
        return {
            "doc_id": None,
            "element_id": f"sheet-{idx}",
            "parent_id": None,
            "type": "Title",
            "content_type": "text",
            "text": f"工作表：{sheet_key}",
            "metadata": {
                "source": source_path,
                "filename": Path(source_path).name,
                "page": sheet_index,
                "xlsx_sheet": sheet_key,
                "xlsx_sheet_index": sheet_index,
                "xlsx_sheet_marker": True,
                "block_label": "sheet_title",
            },
        }

    def _audit_workbook_sheets(
        self,
        parse_path: str,
        elements: List[Any],
    ) -> Dict[str, Any]:
        """预检工作簿：找出声明了但没有解析出内容的工作表。

        返回结构：
        {
            "workbook_sheets": [...],   # 工作簿里声明的工作表（含图表工作表）
            "parsed_sheets":   [...],   # 实际解析出元素的工作表
            "missing_sheets":  [...],   # 声明了但没有元素的工作表
            "chart_sheets":    [...],   # 图表工作表（无单元格数据）
            "hidden_sheets":   [...],   # 隐藏 / veryHidden 工作表
        }
        """
        audit: Dict[str, Any] = {
            "workbook_sheets": [],
            "parsed_sheets": [],
            "missing_sheets": [],
            "chart_sheets": [],
            "hidden_sheets": [],
        }

        try:
            from openpyxl import load_workbook

            workbook = load_workbook(
                filename=parse_path,
                read_only=True,
                data_only=True,
            )
        except Exception as ex:
            logger.warning(
                "Excel 工作表预检失败，跳过校验: %s, error=%s",
                parse_path,
                ex,
            )
            return audit

        try:
            parsed_sheets = {
                str(
                    getattr(
                        getattr(element, "metadata", None),
                        "page_name",
                        "",
                    )
                    or ""
                )
                for element in elements
            }
            parsed_sheets.discard("")
            audit["parsed_sheets"] = sorted(parsed_sheets)

            # 普通工作表（openpyxl 的 worksheets 不含 chartsheet）
            for worksheet in workbook.worksheets:
                name = str(worksheet.title)
                audit["workbook_sheets"].append(name)
                if str(getattr(worksheet, "sheet_state", "visible")) != "visible":
                    audit["hidden_sheets"].append(name)
                if name not in parsed_sheets:
                    audit["missing_sheets"].append(name)

            # 图表工作表（无单元格数据，pandas 读不到）
            for chartsheet in workbook.chartsheets:
                name = str(chartsheet.title)
                audit["workbook_sheets"].append(name)
                audit["chart_sheets"].append(name)
                if name not in parsed_sheets:
                    audit["missing_sheets"].append(name)

            if audit["missing_sheets"]:
                logger.warning(
                    "Excel 存在未解析工作表: file=%s, workbook=%s, "
                    "parsed=%s, missing=%s, chart=%s, hidden=%s",
                    parse_path,
                    audit["workbook_sheets"],
                    audit["parsed_sheets"],
                    audit["missing_sheets"],
                    audit["chart_sheets"],
                    audit["hidden_sheets"],
                )
        finally:
            try:
                workbook.close()
            except Exception:
                pass

        return audit


    def _collect_image_items(
        self,
        *,
        refs: List[XlsxImageRef],
        state: XlsxImageState,
        options: XlsxParseOptions,
        source_path: str,
    ) -> List[Dict[str, Any]]:
        """按顺序处理图片引用；队列开启时走统一图片队列。

        队列只接通过过滤的图片；被跳过的仍按原逻辑产出占位元素。
        """
        if not refs:
            return []

        if not config.XLSX_IMAGE_QUEUE_ENABLED:
            return self._collect_image_items_sync(
                refs=refs,
                state=state,
                options=options,
                source_path=source_path,
            )

        from app.core.img_service.image_uploader import (
            get_upload_document_id,
        )

        from .image_queue import XlsxImageTaskQueue

        queue = XlsxImageTaskQueue(
            image_processor=self._image_processor,
            state=state,
            options=options,
            source_path=source_path,
            upload_document_id=get_upload_document_id(),
            workers=max(1, int(config.IMAGE_QUEUE_WORKERS)),
            max_pending=max(1, int(config.IMAGE_QUEUE_MAX_PENDING)),
            stop_on_error=bool(config.IMAGE_QUEUE_STOP_ON_ERROR),
        )

        # 每个 ref 对应一项：跳过的是现成占位元素，通过的是待 resolve 的 task_id。
        ordered: List[Any] = []
        submit_index = 0
        try:
            for ref in refs:
                if not self._image_processor.should_recognize(
                    ref, state, options
                ):
                    ordered.append(self._build_image_placeholder(
                        ref=ref,
                        source_path=source_path,
                        idx=len(ordered),
                    ))
                    continue

                items = queue.submit(
                    {
                        "image_ref": ref,
                        "suffix": _safe_image_suffix(ref),
                        "image_index": submit_index,
                    },
                    context=self._image_occurrence_context(ref),
                    order_key=f"{ref.sheet_index:05d}:{ref.order:08d}",
                )
                submit_index += 1
                for placeholder in items:
                    metadata = placeholder.get("metadata") or {}
                    task_id = str(
                        metadata.get("xlsx_image_task_id") or ""
                    )
                    ordered.append(task_id)

            resolved = queue.resolve()
        finally:
            queue.close()

        # 按收集顺序展开 resolve 结果，保持图片在文档中的顺序。
        items: List[Dict[str, Any]] = []
        for entry in ordered:
            if entry is None:
                continue
            if isinstance(entry, str):
                items.extend(resolved.get(entry, []))
            else:
                items.append(entry)
        return items

    def _collect_image_items_sync(
        self,
        *,
        refs: List[XlsxImageRef],
        state: XlsxImageState,
        options: XlsxParseOptions,
        source_path: str,
    ) -> List[Dict[str, Any]]:
        """队列关闭时的同步链路，行为与改造前一致。"""
        items: List[Dict[str, Any]] = []
        for ref in refs:
            recognized = self._image_processor.recognize(
                ref=ref,
                state=state,
                options=options,
                source_path=source_path,
            )
            if recognized:
                items.extend(recognized)
                continue

            placeholder = self._build_image_placeholder(
                ref=ref,
                source_path=source_path,
                idx=len(items),
            )
            if placeholder is not None:
                items.append(placeholder)
        return items

    @staticmethod
    def _image_occurrence_context(ref: XlsxImageRef) -> Dict[str, Any]:
        return {
            "xlsx_sheet": ref.sheet,
            "xlsx_sheet_index": ref.sheet_index,
            "xlsx_row": ref.row,
            "xlsx_col": ref.col,
            "xlsx_image_origin": ref.kind,
            "xlsx_image_id": ref.image_id,
        }

    def _build_image_placeholder(
        self,
        ref: XlsxImageRef,
        source_path: str,
        idx: int,
    ) -> Optional[Dict[str, Any]]:
        """图片未识别时保留可追溯元素；处理逻辑从 parser 原位迁入。"""
        if not config.XLSX_IMAGE_KEEP_PLACEHOLDER:
            return None

        location = ""
        if ref.row is not None and ref.col is not None:
            from openpyxl.utils import get_column_letter
            location = f"{get_column_letter(ref.col)}{ref.row}"

        text_parts = [
            "[未识别的 Excel 图片]",
            f"工作表={ref.sheet}",
        ]
        if location:
            text_parts.append(f"单元格={location}")
        if ref.image_id:
            text_parts.append(f"图片ID={ref.image_id}")
        if ref.error:
            text_parts.append(f"原因={ref.error}")

        return {
            "doc_id": None,
            "element_id": f"{idx}",
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": "，".join(text_parts),
            "metadata": {
                "source": source_path,
                "filename": Path(source_path).name,
                "image_origin": "xlsx_image",
                "xlsx_image_origin": ref.kind,
                "xlsx_sheet": ref.sheet,
                "xlsx_sheet_index": ref.sheet_index,
                "xlsx_row": ref.row,
                "xlsx_col": ref.col,
                "xlsx_image_id": ref.image_id,
                "xlsx_image_error": ref.error,
                "xlsx_image_resolved": False,
            },
        }

    @staticmethod
    def _fill_missing_fields(
        items: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        type_by_content_type = {
            "table": "Table",
            "image": "Image",
            "code": "CodeSnippet",
        }
        content_type_by_type = {
            "Table": "table",
            "Image": "image",
            "Code": "code",
            "CodeSnippet": "code",
        }
        for new_idx, item in enumerate(items):
            item["element_id"] = f"{new_idx}"
            item.setdefault("doc_id", None)
            item.setdefault("parent_id", None)
            if not item.get("content_type"):
                item["content_type"] = content_type_by_type.get(
                    str(item.get("type") or ""), "text"
                )
            if not item.get("type"):
                item["type"] = type_by_content_type.get(
                    item.get("content_type"), "CompositeElement"
                )
        return items

    @staticmethod
    def _attach_table_structures(
        items: List[Dict[str, Any]],
    ) -> None:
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
                logger.warning("Excel 表格结构化失败，保留表格: %s", ex)
                continue
            item.setdefault("metadata", {})["structured_table"] = structured

    def _finalize_items(
        self,
        items: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        self._fill_missing_fields(items)
        self._attach_table_structures(items)
        return items
