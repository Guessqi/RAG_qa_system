"""DOCX 内嵌对象解析：优先把 OLE Excel 解析成结构化表格。

本模块只负责 ``w:object`` / ``o:OLEObject`` 这条链路：

1. 从段落里提取 ``w:object``，同时取 OLE 与 VML 预览图关系；
2. 把 OLE 的 xlsx/xlsm/xls bytes 写成临时文件；
3. 交给 ``ExcelService.parse()`` 产出结构化表格元素；
4. 回填 ``docx_ole_*`` 元数据。

OLE 解析失败时，预览图由调用方转成普通图片引用，仍然完整走
OCR + VLM。本模块不持有图片识别逻辑，也不把 blob 写进最终元素。
"""

from __future__ import annotations

import copy
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from docx.oxml.ns import qn

from app.core.excel_service import ExcelService, XlsxParseOptions
from app.core.utils import config
from app.core.img_service import image_uploader

from .exceptions import (
    DocxEmbeddedObjectError,
    DocxEmbeddedObjectUnsupportedError,
)
from .vml import vml_relationship_id

logger = logging.getLogger(__name__)

VML_IMAGE_TAG = "{urn:schemas-microsoft-com:vml}imagedata"
VML_SHAPE_TAG = "{urn:schemas-microsoft-com:vml}shape"
OLE_OBJECT_TAG = "{urn:schemas-microsoft-com:office:office}OLEObject"
SPREADSHEET_SUFFIXES = {".xlsx", ".xlsm", ".xls"}
SPREADSHEET_CONTENT_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
    "application/vnd.ms-excel.sheet.macroenabled.12",
}

# Word 里 VML 预览图尺寸以 pt 记录，按 96 DPI 换算成像素。
_POINTS_PER_INCH = 72.0
_PIXELS_PER_INCH = 96.0
_STYLE_LENGTH_RE = re.compile(r"(?:^|;)\s*(width|height)\s*:\s*([0-9.]+)pt")


class DocxEmbeddedObjectProcessor:
    """处理 DOCX ``w:object`` 内嵌对象；Excel OLE 优先走结构化解析。"""

    def __init__(self, excel_service: Optional[ExcelService] = None) -> None:
        self._excel_service = excel_service or ExcelService()

    # ---------- 引用提取 ----------

    def extract_refs(self, paragraph, document) -> List[Dict[str, Any]]:
        """提取段落内所有 ``w:object``，同时取 OLE 和预览图关系。"""
        refs: List[Dict[str, Any]] = []
        objects = paragraph._p.xpath(".//w:object")

        for object_index, obj in enumerate(objects):
            ole = self._find_first(obj.iter(), OLE_OBJECT_TAG)
            preview = self._find_first(obj.iter(), VML_IMAGE_TAG)

            ole_ref = self._resolve_part_ref(document, ole, "r:id")
            preview_ref = self._resolve_part_ref_by_rid(
                document,
                preview,
                vml_relationship_id(preview),
            )
            if ole_ref is None:
                continue

            refs.append({
                "object_index": object_index,
                "ole_relationship_id": ole_ref["relationship_id"],
                "ole_part_name": ole_ref["part_name"],
                "ole_blob": ole_ref["blob"],
                "ole_content_type": ole_ref["content_type"],
                "ole_prog_id": (
                    ole.get("ProgID") if ole is not None else None
                ),
                "preview_relationship_id": (
                    preview_ref["relationship_id"]
                    if preview_ref is not None else None
                ),
                "preview_part_name": (
                    preview_ref["part_name"]
                    if preview_ref is not None else None
                ),
                "preview_blob": (
                    preview_ref["blob"] if preview_ref is not None else None
                ),
                "preview_content_type": (
                    preview_ref["content_type"]
                    if preview_ref is not None else None
                ),
                "preview_width_px": (
                    preview_ref["width_px"]
                    if preview_ref is not None else 0
                ),
                "preview_height_px": (
                    preview_ref["height_px"]
                    if preview_ref is not None else 0
                ),
            })

        return refs

    def preview_part_names(self, document) -> Set[str]:
        """返回正文内全部 OLE 预览图的 part name。"""
        names: Set[str] = set()
        try:
            body = document.element.body
        except AttributeError:
            return names

        for node in body.iter():
            if node.tag != OLE_OBJECT_TAG:
                continue
            parent = node.getparent()
            if parent is None:
                continue
            preview = self._find_first(parent.iter(), VML_IMAGE_TAG)
            preview_ref = self._resolve_part_ref_by_rid(
                document,
                preview,
                vml_relationship_id(preview),
            )
            if preview_ref is not None:
                names.add(preview_ref["part_name"])

        return names

    def extract_table_refs(
        self,
        table,
        document,
    ) -> List[Dict[str, Any]]:
        """提取表格单元格内的全部内嵌对象引用。"""
        refs: List[Dict[str, Any]] = []
        seen_cells: Set[int] = set()

        for row_index, row in enumerate(table.rows):
            for column_index, cell in enumerate(row.cells):
                marker = id(getattr(cell, "_tc", cell))
                if marker in seen_cells:
                    continue
                seen_cells.add(marker)

                for paragraph_index, paragraph in enumerate(cell.paragraphs):
                    for object_index, ref in enumerate(
                        self.extract_refs(paragraph, document)
                    ):
                        ref["table_row"] = row_index
                        ref["table_column"] = column_index
                        ref["table_paragraph"] = paragraph_index
                        ref["table_object_index"] = object_index
                        refs.append(ref)

        return refs

    # ---------- 解析 ----------

    def parse_ref(
        self,
        ref: Dict[str, Any],
        *,
        source_path: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """解析一个 OLE 对象，返回内部结构化元素列表。"""
        if not config.DOCX_EMBEDDED_OBJECT_ENABLED:
            raise DocxEmbeddedObjectUnsupportedError(
                "DOCX_EMBEDDED_OBJECT_ENABLED=false"
            )

        if not self._is_spreadsheet(ref):
            raise DocxEmbeddedObjectUnsupportedError(
                "不支持的 DOCX 内嵌对象: "
                f"part={ref.get('ole_part_name')}, "
                f"content_type={ref.get('ole_content_type')}, "
                f"prog_id={ref.get('ole_prog_id')}"
            )

        items = self._parse_spreadsheet(ref)
        if not items:
            raise DocxEmbeddedObjectError(
                "DOCX 内嵌 Excel 未解析出内容: "
                f"part={ref.get('ole_part_name')}"
            )

        return self._decorate_items(
            items=items,
            ref=ref,
            source_path=source_path,
            context=context,
        )

    def to_preview_image_ref(
        self,
        ref: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """把 OLE 预览图转为 DocxImageProcessor 可处理的 image ref。"""
        blob = ref.get("preview_blob") or b""
        if not blob:
            return None
        return {
            "relationship_id": ref.get("preview_relationship_id"),
            "blob": blob,
            "part_name": ref.get("preview_part_name"),
            "content_type": ref.get("preview_content_type") or "image/png",
            "width_px": int(ref.get("preview_width_px") or 0),
            "height_px": int(ref.get("preview_height_px") or 0),
            "image_origin": "docx_ole_preview",
            "docx_ole_part": ref.get("ole_part_name"),
            "docx_ole_content_type": ref.get("ole_content_type"),
            "docx_ole_prog_id": ref.get("ole_prog_id"),
        }

    # ---------- 内部实现 ----------

    def _parse_spreadsheet(self, ref: Dict[str, Any]) -> List[Dict[str, Any]]:
        """把 OLE 的 Excel bytes 写成临时文件并交给 ExcelService。"""
        temp_path: Optional[str] = None
        try:
            temp_path = self._write_temp_spreadsheet(ref)
            return self._run_excel_parse(temp_path)
        except DocxEmbeddedObjectError:
            raise
        except Exception as ex:
            raise DocxEmbeddedObjectError(
                "DOCX 内嵌 Excel 解析失败: "
                f"part={ref.get('ole_part_name')}"
            ) from ex
        finally:
            self._remove_file(temp_path)

    def _run_excel_parse(self, temp_path: str) -> List[Dict[str, Any]]:
        return self._excel_service.parse(
            temp_path,
            options=XlsxParseOptions(
                enable_images=False,
                allow_remote=False,
                table_structure=bool(
                    config.XLSX_TABLE_STRUCTURE_ENABLED
                ),
            ),
        )

    def _is_spreadsheet(self, ref: Dict[str, Any]) -> bool:
        if not config.DOCX_EMBEDDED_EXCEL_ENABLED:
            return False
        suffix = Path(str(ref.get("ole_part_name") or "")).suffix.lower()
        content_type = str(ref.get("ole_content_type") or "").lower()
        prog_id = str(ref.get("ole_prog_id") or "").lower()
        return (
            suffix in SPREADSHEET_SUFFIXES
            or content_type in SPREADSHEET_CONTENT_TYPES
            or "spreadsheet" in content_type
            or "excel.sheet" in prog_id
        )

    @staticmethod
    def _find_first(nodes: Iterable[Any], tag: str):
        for node in nodes:
            if node.tag == tag:
                return node
        return None

    @staticmethod
    def _resolve_part_ref(
        document,
        element,
        attribute: str,
    ) -> Optional[Dict[str, Any]]:
        rid = element.get(qn(attribute)) if element is not None else None
        return DocxEmbeddedObjectProcessor._resolve_part_ref_by_rid(
            document,
            element,
            rid,
        )

    @staticmethod
    def _resolve_part_ref_by_rid(
        document,
        element,
        rid: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if not rid:
            return None
        rel = document.part.rels.get(rid)
        if rel is None or not hasattr(rel, "target_part"):
            return None
        part = rel.target_part
        return {
            "relationship_id": rid,
            "part_name": str(part.partname),
            "blob": part.blob,
            "content_type": getattr(part, "content_type", "") or "",
            "width_px": DocxEmbeddedObjectProcessor._preview_size_px(
                element, "width"
            ),
            "height_px": DocxEmbeddedObjectProcessor._preview_size_px(
                element, "height"
            ),
        }

    @staticmethod
    def _preview_size_px(preview_element, axis: str) -> int:
        """从 ``v:shape/@style`` 读取预览图显示尺寸（像素）。"""
        shape = preview_element
        while shape is not None and shape.tag != VML_SHAPE_TAG:
            shape = shape.getparent()
        if shape is None:
            return 0

        style = str(shape.get("style") or "")
        sizes = dict(_STYLE_LENGTH_RE.findall(style))
        raw = sizes.get(axis)
        if not raw:
            return 0
        try:
            points = float(raw)
        except ValueError:
            return 0
        return max(0, round(points * _PIXELS_PER_INCH / _POINTS_PER_INCH))

    @staticmethod
    def _write_temp_spreadsheet(ref: Dict[str, Any]) -> str:
        blob = ref.get("ole_blob") or b""
        if not blob:
            raise DocxEmbeddedObjectError(
                f"DOCX OLE part 内容为空: {ref.get('ole_part_name')}"
            )
        suffix = Path(str(ref.get("ole_part_name") or "")).suffix or ".xlsx"
        fd, temp_path = tempfile.mkstemp(suffix=suffix)
        with os.fdopen(fd, "wb") as handle:
            handle.write(blob)
        return temp_path

    @staticmethod
    def _remove_file(path: Optional[str]) -> None:
        if not path or not os.path.exists(path):
            return
        try:
            os.remove(path)
        except OSError:
            logger.warning("清理 OLE 临时文件失败: %s", path, exc_info=True)

    def _decorate_items(
        self,
        *,
        items: List[Dict[str, Any]],
        ref: Dict[str, Any],
        source_path: str,
        context: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        decorated: List[Dict[str, Any]] = []
        # 预览图只上传一次，供同一 OLE 产出的多个元素共用回显路径。
        preview_meta = self._upload_preview_meta(ref)
        for raw_item in items:
            item = copy.deepcopy(raw_item)
            metadata = item.setdefault("metadata", {})
            metadata.update({
                "source": source_path,
                "filename": Path(source_path).name,
                "native_parse": True,
                "parser_engine": "python-docx+excel",
            })
            # 内嵌对象标识只贴在真正的表格元素上；Excel 同时产出的
            # 标题/文本元素保持普通单元格语义，避免下游误判。
            if item.get("content_type") == "table":
                metadata.update({
                    "image_origin": "docx_ole_object",
                    "docx_embedded_object": True,
                    "docx_ole_index": ref.get("object_index"),
                    "docx_ole_part": ref.get("ole_part_name"),
                    "docx_ole_content_type": ref.get("ole_content_type"),
                    "docx_ole_prog_id": ref.get("ole_prog_id"),
                    "docx_ole_parse_status": "success",
                    "docx_ole_error": None,
                    "docx_preview_part": ref.get("preview_part_name"),
                    "docx_embedded_fallback": None,
                })
                metadata.update(preview_meta)
            metadata.update(context or {})
            item.setdefault("doc_id", None)
            item.setdefault("parent_id", None)
            item["element_id"] = None
            decorated.append(item)
        return decorated

    @staticmethod
    def _upload_preview_meta(ref: Dict[str, Any]) -> Dict[str, Any]:
        """按开关上传 OLE 预览图，仅用于前端回显，不影响表格文本。"""
        if not config.DOCX_EMBEDDED_PREVIEW_UPLOAD_ENABLED:
            return {}
        blob = ref.get("preview_blob") or b""
        if not blob:
            return {}
        upload_meta = image_uploader.upload_image(
            data=blob,
            mime_type=ref.get("preview_content_type") or "image/png",
            filename=Path(
                ref.get("preview_part_name") or "docx_ole_preview.png"
            ).name,
            source_type="docx_ole_preview",
            source_ref=str(ref.get("preview_part_name") or ""),
            document_id=image_uploader.get_upload_document_id(),
        )
        if upload_meta.get("image_upload_status") == "failed":
            raise DocxEmbeddedObjectError(
                "DOCX OLE 预览图上传失败: "
                f"part={ref.get('preview_part_name')}, "
                f"error={upload_meta.get('image_upload_error')}"
            )
        return image_uploader.public_image_upload_meta(upload_meta)


__all__ = ["DocxEmbeddedObjectProcessor"]
