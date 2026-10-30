"""DOCX 内嵌图片提取、筛选与 OCR + VLM 识别。"""

import hashlib
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from docx.oxml.ns import qn

from app.core.img_service import image_recognizer, image_uploader, retry
from app.core.img_service.image_uploader import (
    ImageDeleteError,
    ImageUploadError,
)
from app.core.img_service.vlm_client import VlmClientError
from app.core.utils import config

from .exceptions import DocxImageError, DocxVisualRasterError
from .vml import vml_relationship_id
from .visual_rasterizer import prepare_docx_image

logger = logging.getLogger(__name__)

# Word 显示尺寸使用 EMU，1 像素 = 9525 EMU（按 96 DPI 换算）
EMU_PER_PIXEL = 9525


class DocxImageProcessor:
    """处理 DOCX 图片关系、筛选、去重与 OCR + VLM。"""

    def extract_refs(
        self,
        paragraph,
        document,
        ignore_relationship_ids: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """提取一个段落使用的内嵌图片关系。

        ``ignore_relationship_ids`` 用于排除由内嵌对象处理器接管的
        OLE 预览图，避免同一位图进入两条业务链路。
        """
        ignored = set(ignore_relationship_ids or ())
        refs: List[Dict[str, Any]] = []

        visuals = list(self._iter_visual_units(paragraph))
        if not visuals:
            return self._extract_legacy_refs(
                paragraph,
                document,
                ignored=ignored,
            )

        for visual_index, visual in enumerate(visuals):
            visual_refs = self._extract_visual_refs(
                visual,
                document,
                ignored=ignored,
            )
            if visual_refs:
                refs.extend(visual_refs)
                continue

            refs.append(self._unresolved_visual_ref(
                visual,
                visual_index=visual_index,
            ))

        return refs

    def should_process(self, ref) -> bool:
        """判断图片是否需要进入识别流程。

        这里只做开关、空值和尺寸过滤。相同 hash 不在当前层跳过，
        由图片队列按 asset 复用识别结果。
        """
        if not config.DOCX_IMAGE_OCR_VLM_ENABLED:
            return False

        blob = ref.get("blob") or b""
        if not blob:
            return False

        width_px = int(ref.get("width_px") or 0)
        height_px = int(ref.get("height_px") or 0)
        if width_px and height_px:
            if min(width_px, height_px) < config.DOCX_IMAGE_MIN_SIDE_PX:
                return False
            if width_px * height_px < config.DOCX_IMAGE_MIN_AREA_PX:
                return False

        return True

    def handle_unresolved_visual(
        self,
        ref: Dict[str, Any],
        state,
        *,
        source_path: str = "",
    ) -> bool:
        """记录无法局部栅格化的图形；禁止图片格式问题触发 PDF。"""
        message = (
            "DOCX 图形没有可提取的图片 relationship，无法执行局部栅格化: "
            f"kind={ref.get('docx_visual_kind') or 'unknown'}, "
            f"graphic_uri={ref.get('docx_visual_graphic_uri') or ''}, "
            f"visual_index={ref.get('docx_visual_index')}, "
            f"part={ref.get('part_name')}, source={source_path}"
        )
        unresolved_policy = str(
            config.DOCX_UNRESOLVED_VISUAL_POLICY or ""
        ).strip().lower()
        if unresolved_policy == "error":
            raise DocxImageError(message)

        logger.error(message)
        if state is not None:
            state.record_unresolved_visual(message)
        return False

    def should_recognize(self, ref, state) -> bool:
        """判断同步模式下的图片是否需要执行 OCR + VLM。"""
        if not self.should_process(ref):
            return False

        digest = hashlib.sha256(ref.get("blob") or b"").hexdigest()
        is_new_asset = digest not in state.seen_hashes
        if is_new_asset:
            state.seen_hashes.add(digest)
            state.register_asset()

        if config.DOCX_IMAGE_DEDUP_BY_HASH and not is_new_asset:
            return False

        return True

    @staticmethod
    def _iter_visual_units(paragraph):
        """按文档顺序产出最外层视觉单元。

        DrawingML 的 ``a:graphicData`` 用来区分同一个 ``w:drawing`` 内的
        普通图片、SmartArt、图表等视觉对象。没有 ``a:graphicData`` 的
        ``w:drawing`` 作为回退单元；VML 则以最外层 ``w:pict`` 为单位。

        ``w:object`` 内的预览图由内嵌对象处理器接管，这里直接跳过，
        但不能因为段落里存在 ``w:object`` 而跳过其他视觉单元。
        """
        expression = (
            ".//a:graphicData[not(ancestor::a:graphicData)] | "
            ".//w:drawing[not(.//a:graphicData)] | "
            ".//w:pict[not(ancestor::w:pict)]"
        )
        for node in paragraph._p.xpath(expression):
            if DocxImageProcessor._is_embedded_object_visual(node):
                continue
            yield node

    @staticmethod
    def _is_embedded_object_visual(visual) -> bool:
        """判断视觉单元是否位于 ``w:object`` 内。"""
        try:
            return bool(visual.xpath(
                "ancestor::*[local-name()='object' and "
                "namespace-uri()='http://schemas.openxmlformats.org/"
                "wordprocessingml/2006/main']"
            ))
        except (AttributeError, TypeError, ValueError):
            return False

    def _extract_visual_refs(
        self,
        visual,
        document,
        *,
        ignored: Set[str],
    ) -> List[Dict[str, Any]]:
        """提取一个视觉单元内可上传、可识别的图片关系。"""
        refs: List[Dict[str, Any]] = []
        seen_rids: Set[str] = set()

        blip_xpath = (
            ".//*[local-name()='blip' and "
            "namespace-uri()='http://schemas.openxmlformats.org/"
            "drawingml/2006/main']"
        )
        for blip in visual.xpath(blip_xpath):
            rid = blip.get(qn("r:embed"))
            if not rid or rid in ignored or rid in seen_rids:
                continue
            seen_rids.add(rid)

            rel = document.part.rels.get(rid)
            if rel is None or not hasattr(rel, "target_part"):
                continue

            part = rel.target_part
            blob = getattr(part, "blob", None)
            if not blob:
                continue

            width_px, height_px = self._display_size_px(blip)
            refs.append({
                "relationship_id": rid,
                "blob": blob,
                "part_name": str(part.partname),
                "content_type": part.content_type,
                "width_px": width_px,
                "height_px": height_px,
            })

        # VML 图片（WPS/旧版 Word）同样进入局部栅格化链路。
        vml_image_data_xpath = (
            ".//*[local-name()='imagedata' and "
            "namespace-uri()='urn:schemas-microsoft-com:vml']"
        )
        for image_data in visual.xpath(vml_image_data_xpath):
            rid = vml_relationship_id(image_data)
            if not rid or rid in ignored or rid in seen_rids:
                continue
            seen_rids.add(rid)

            rel = document.part.rels.get(rid)
            if rel is None or not hasattr(rel, "target_part"):
                continue

            part = rel.target_part
            blob = getattr(part, "blob", None)
            if not blob:
                continue

            refs.append({
                "relationship_id": rid,
                "blob": blob,
                "part_name": str(part.partname),
                "content_type": part.content_type,
                "width_px": 0,
                "height_px": 0,
                "docx_image_source": "vml",
            })

        return refs

    def _extract_legacy_refs(
        self,
        paragraph,
        document,
        *,
        ignored: Set[str],
    ) -> List[Dict[str, Any]]:
        """兼容没有标准视觉容器、直接挂图片节点的旧文档。

        正常 OOXML 会走 ``_iter_visual_units``。该后备路径只服务旧版
        WPS、异常文档和既有测试桩，保持原有多 occurrence 与 VML 去重语义。
        """
        refs: List[Dict[str, Any]] = []
        drawing_rids: Set[str] = set()

        for blip in paragraph._p.xpath(".//a:blip"):
            rid = blip.get(qn("r:embed"))
            if not rid or rid in ignored:
                continue
            drawing_rids.add(rid)

            rel = document.part.rels.get(rid)
            if rel is None or not hasattr(rel, "target_part"):
                continue

            part = rel.target_part
            blob = getattr(part, "blob", None)
            if not blob:
                continue

            width_px, height_px = self._display_size_px(blip)
            refs.append({
                "relationship_id": rid,
                "blob": blob,
                "part_name": str(part.partname),
                "content_type": part.content_type,
                "width_px": width_px,
                "height_px": height_px,
            })

        vml_image_data_xpath = (
            ".//*[local-name()='imagedata' and "
            "namespace-uri()='urn:schemas-microsoft-com:vml']"
        )
        for image_data in paragraph._p.xpath(vml_image_data_xpath):
            rid = vml_relationship_id(image_data)
            if not rid or rid in ignored or rid in drawing_rids:
                continue

            rel = document.part.rels.get(rid)
            if rel is None or not hasattr(rel, "target_part"):
                continue

            part = rel.target_part
            blob = getattr(part, "blob", None)
            if not blob:
                continue

            refs.append({
                "relationship_id": rid,
                "blob": blob,
                "part_name": str(part.partname),
                "content_type": part.content_type,
                "width_px": 0,
                "height_px": 0,
                "docx_image_source": "vml",
            })

        return refs

    @staticmethod
    def _unresolved_visual_ref(
        visual,
        *,
        visual_index: int,
    ) -> Dict[str, Any]:
        """为无法提取图片关系的视觉单元生成诊断引用。"""
        tag = str(getattr(visual, "tag", "") or "")
        local_name = tag.rsplit("}", 1)[-1] or "visual"
        try:
            uris = visual.xpath("./@uri")
        except (AttributeError, TypeError, ValueError):
            uris = []
        graphic_uri = str(uris[0]) if uris else ""
        return {
            "unresolved_visual": True,
            "docx_visual_kind": (
                "vml" if local_name == "pict" else "drawing"
            ),
            "docx_visual_tag": local_name,
            "docx_visual_index": visual_index,
            "docx_visual_graphic_uri": graphic_uri,
            "part_name": f"word/document.xml#{local_name}[{visual_index}]",
        }

    def _upload_asset(
        self,
        ref: Dict[str, Any],
        *,
        data: bytes,
        mime_type: str,
        filename: str,
        document_id: str,
    ) -> Dict[str, Any]:
        """只把图片本体上传到主服务，失败按现有严格策略处理。"""
        upload_meta = image_uploader.upload_image(
            data=data,
            mime_type=mime_type,
            filename=filename,
            source_type="docx_image",
            source_ref=str(ref.get("part_name") or ""),
            document_id=document_id,
        )
        if upload_meta.get("image_upload_status") == "failed":
            raise DocxImageError(
                f"DOCX 图片上传失败: part={ref.get('part_name')}, "
                f"error={upload_meta.get('image_upload_error')}"
            )
        return upload_meta

    def prepare_upload_asset(
        self,
        ref: Dict[str, Any],
        *,
        document_id: str,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """仅准备并上传图片，不调用 OCR/VLM。"""

        if ref.get("unresolved_visual"):
            raise DocxImageError(
                "DOCX 延迟识别不支持未解析图形: "
                f"part={ref.get('part_name')}"
            )

        if not self.should_process(ref):
            return {}, {}

        prepared = prepare_docx_image(ref)
        source_ref = str(ref.get("part_name") or "")
        upload_meta = self._upload_asset(
            ref,
            data=prepared.data,
            mime_type=prepared.mime_type,
            filename=prepared.filename,
            document_id=document_id,
        )

        vector_meta: Dict[str, Any] = {}
        if prepared.converted:
            vector_meta = {
                "docx_image_vector_converted": True,
                "docx_image_vector_source_suffix": prepared.source_suffix,
                "docx_image_vector_converter": prepared.converter,
                "docx_image_original_part": ref.get("part_name"),
                "docx_image_original_content_type": ref.get("content_type"),
            }
        upload_meta.update({
            "docx_image_effective_content_type": prepared.mime_type,
            "docx_image_effective_filename": prepared.filename,
            "docx_image_source_ref": source_ref,
            **vector_meta,
        })
        return upload_meta, vector_meta

    def _rollback_uploaded_asset(
        self,
        upload_meta: Dict[str, Any],
        *,
        document_id: str,
        source_ref: str,
    ) -> None:
        """识别失败后删除本次新建的 MinIO 对象；删除失败直接抛出。"""
        if not config.IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE:
            return
        image_uploader.rollback_uploaded_image(
            upload_meta,
            document_id=document_id,
            source_type="docx_image",
            source_ref=source_ref,
        )

    def _rollback_or_raise(
        self,
        upload_meta: Dict[str, Any],
        *,
        document_id: str,
        source_ref: str,
        recognize_error: BaseException,
        part_name: Any,
    ) -> None:
        """回滚删除；失败时抛出同时包含识别错误与回滚错误的异常。"""
        try:
            self._rollback_uploaded_asset(
                upload_meta,
                document_id=document_id,
                source_ref=source_ref,
            )
        except ImageDeleteError as rollback_ex:
            raise DocxImageError(
                "DOCX 图片识别失败且回滚删除失败: "
                f"part={part_name}, recognize_error={recognize_error}, "
                f"rollback_error={rollback_ex}"
            ) from rollback_ex


    def recognize_asset(
        self,
        ref: Dict[str, Any],
        *,
        source_path: str,
        prompt: Optional[str],
        document_id: str,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """识别一个图片资产，不关心它在文档中出现几次。"""
        if ref.get("unresolved_visual"):
            self.handle_unresolved_visual(
                ref,
                None,
                source_path=source_path,
            )
            return [], {}

        if not self.should_process(ref):
            return [], {}

        upload_first = bool(config.IMAGE_UPLOAD_BEFORE_RECOGNIZE)
        source_ref = str(ref.get("part_name") or "")
        upload_meta: Dict[str, Any] = {}
        temp_path: Optional[str] = None
        handled = False
        vector_meta: Dict[str, Any] = {}

        try:
            try:
                prepared = prepare_docx_image(ref)
            except DocxVisualRasterError as ex:
                retry.record_failure(
                    "rasterize",
                    ex,
                    source_type="docx_image",
                    source_ref=source_ref,
                )
                raise

            if prepared.converted:
                vector_meta = {
                    "docx_image_vector_converted": True,
                    "docx_image_vector_source_suffix": prepared.source_suffix,
                    "docx_image_vector_converter": prepared.converter,
                    "docx_image_original_part": ref.get("part_name"),
                    "docx_image_original_content_type": ref.get("content_type"),
                }

            if upload_first:
                upload_meta = self._upload_asset(
                    ref,
                    data=prepared.data,
                    mime_type=prepared.mime_type,
                    filename=prepared.filename,
                    document_id=document_id,
                )

            fd, temp_path = tempfile.mkstemp(suffix=prepared.suffix)
            with os.fdopen(fd, "wb") as handle:
                handle.write(prepared.data)

            if upload_first:
                recognized = image_recognizer.recognize_with_retry(
                    image_path=temp_path,
                    prompt=prompt,
                    source_type="docx_image",
                    source_ref=source_ref,
                )
            else:
                recognized = image_recognizer.recognize(
                    image_path=temp_path,
                    prompt=prompt,
                )
                if not recognized:
                    logger.error(
                        "DOCX 图片 OCR/VLM 未产出内容，拒绝整份解析: part=%s",
                        ref.get("part_name"),
                    )
                    raise DocxImageError(
                        "DOCX 图片 OCR/VLM 未产出内容: "
                        f"part={ref.get('part_name')}, "
                        f"relationship_id={ref.get('relationship_id')}"
                    )
                upload_meta = self._upload_asset(
                    ref,
                    data=prepared.data,
                    mime_type=prepared.mime_type,
                    filename=prepared.filename,
                    document_id=document_id,
                )

            public_upload_meta = image_uploader.public_image_upload_meta(
                upload_meta
            )
            for item in recognized:
                metadata = item.setdefault("metadata", {})
                # merge() 写入的 source 表示识别引擎（ocr / vlm / ocr+vlm），
                # 这里必须先把引擎来源留档，否则会被下面的文件路径覆盖。
                engine_source = metadata.get("source") or "ocr+vlm"
                metadata.update({
                    "source": source_path,
                    "filename": Path(source_path).name,
                    "source_file": Path(source_path).name,
                    "native_parse": True,
                    "parser_engine": "python-docx+ocr+vlm",
                    "image_origin": "docx_media",
                    "image_engine": engine_source,
                })
                metadata.update(public_upload_meta)
                metadata.update({
                    "docx_image_content_type": ref.get("content_type"),
                    "docx_image_effective_content_type": prepared.mime_type,
                    "docx_image_effective_filename": prepared.filename,
                })
                metadata.update(vector_meta)
                item.setdefault("doc_id", None)
                item.setdefault("parent_id", None)

            # 只回传公开字段，内部 object_created 不能进入元素 metadata。
            return recognized, public_upload_meta

        except DocxImageError:
            raise
        except VlmClientError as ex:
            logger.error(
                "DOCX 图片 VLM 失败，拒绝整份解析: part=%s, error=%s",
                ref.get("part_name"),
                ex,
            )
            if upload_first:
                self._rollback_or_raise(
                    upload_meta,
                    document_id=document_id,
                    source_ref=source_ref,
                    recognize_error=ex,
                    part_name=ref.get("part_name"),
                )
            handled = True
            raise DocxImageError(
                f"DOCX 图片 VLM 失败: part={ref.get('part_name')}"
            ) from ex
        except ImageUploadError as ex:
            logger.error(
                "DOCX 图片上传失败，拒绝整份解析: part=%s, error=%s",
                ref.get("part_name"),
                ex,
            )
            handled = True
            raise DocxImageError(
                f"DOCX 图片上传失败: part={ref.get('part_name')}"
            ) from ex
        except Exception as ex:
            logger.exception(
                "DOCX 图片识别失败，拒绝整份解析: part=%s",
                ref.get("part_name"),
            )
            if upload_first and not handled:
                self._rollback_or_raise(
                    upload_meta,
                    document_id=document_id,
                    source_ref=source_ref,
                    recognize_error=ex,
                    part_name=ref.get("part_name"),
                )
            raise DocxImageError(
                f"DOCX 图片识别失败: part={ref.get('part_name')}"
            ) from ex
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def recognize(
        self,
        ref,
        state,
        source_path: str,
        context: Optional[Dict[str, Any]] = None,
        prompt: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """同步路径兼容入口。队列开启时不要走这里。"""
        context = context or {}

        if ref.get("unresolved_visual"):
            self.handle_unresolved_visual(
                ref,
                state,
                source_path=source_path,
            )
            return []

        if not self.should_recognize(ref, state):
            return []

        image_index = state.next_image_index()
        document_id = image_uploader.get_upload_document_id()
        recognized, _upload_meta = self.recognize_asset(
            ref=ref,
            source_path=source_path,
            prompt=prompt,
            document_id=document_id,
        )

        for item in recognized:
            metadata = item.setdefault("metadata", {})
            metadata.update({
                "docx_image_index": image_index,
                "docx_relationship_id": ref.get("relationship_id"),
                "docx_image_part": ref.get("part_name"),
                "docx_image_content_type": ref.get("content_type"),
            })
            metadata.update(context)

        return recognized

    def recognize_table_images(
        self,
        table,
        document,
        state,
        source_path: str,
        depth: int,
        prompt: Optional[str] = None,
        image_context: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """识别表格单元格中的图片，供关闭队列时的旧路径使用。"""
        items: List[Dict[str, Any]] = []
        seen_cells = set()
        base_context = dict(image_context or {})

        for row_index, row in enumerate(table.rows):
            for column_index, cell in enumerate(row.cells):
                marker = id(getattr(cell, "_tc", cell))
                if marker in seen_cells:
                    continue
                seen_cells.add(marker)

                for paragraph_index, paragraph in enumerate(cell.paragraphs):
                    for drawing_index, ref in enumerate(
                        self.extract_refs(paragraph, document)
                    ):
                        items.extend(self.recognize(
                            ref=ref,
                            state=state,
                            source_path=source_path,
                            context={
                                **base_context,
                                "docx_nesting_level": depth,
                                "docx_image_context": "table",
                                "docx_table_row": row_index,
                                "docx_table_column": column_index,
                                "docx_table_paragraph": paragraph_index,
                                "docx_drawing_index": drawing_index,
                            },
                            prompt=prompt,
                        ))

        return items

    @staticmethod
    def _display_size_px(blip):
        """从 a:blip 所在 drawing 的 wp:extent 读取显示尺寸（像素）。"""
        node = blip
        while node is not None and node.tag != qn("w:drawing"):
            node = node.getparent()

        if node is None:
            return 0, 0

        extents = node.xpath(".//wp:extent")
        if not extents:
            return 0, 0

        cx = int(extents[0].get("cx") or 0)
        cy = int(extents[0].get("cy") or 0)
        return round(cx / EMU_PER_PIXEL), round(cy / EMU_PER_PIXEL)
