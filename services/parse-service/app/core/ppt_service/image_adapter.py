"""PPT 内嵌图片队列适配器。

把 pptx 关系抽出的内嵌图片接入公共图片队列
（app.core.img_service.image_queue），只负责 PPT 的 asset / occurrence
语义，不改变识别链路：先上传 MinIO，再 OCR + VLM；识别失败或空结果时
回滚本次新建的 MinIO 对象。

同一个图片资产可在多张幻灯片重复出现，asset 级只做一次上传 + 识别，
slide / shape / bbox 等出现位置信息在 apply_occurrence 阶段按
occurrence 回写。
"""

from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from lxml import html as lxml_html

from app.core.img_service import image_recognizer, image_uploader, retry
from app.core.img_service.image_queue import ImageQueueAdapter
from app.core.img_service.image_queue_models import (
    ImageAssetResult,
    ImageOccurrence,
)

logger = logging.getLogger(__name__)


class PptImageError(RuntimeError):
    """PPT 图片队列错误。"""


def _clean_caption_value(value: Any) -> str:
    """把 caption 来源转成纯文本。

    OCR 返回的表格是 HTML，直接切片会把半截标签带进 caption；这里先转
    纯文本再截断，避免生成 `<td ...` 这类残片。
    """

    text = str(value or '').strip()
    if not text:
        return ''
    if '<' not in text or '>' not in text:
        return text
    try:
        root = lxml_html.fromstring(text)
        for node in root.xpath('.//script|.//style'):
            node.drop_tree()
        return ' '.join(root.text_content().split())
    except Exception:  # noqa: BLE001 - 清洗失败时退化到正则
        return ' '.join(re.sub(r'<[^>]+>', ' ', text).split())


def caption_for_ppt(metadata: Dict[str, Any]) -> str:
    """沿用 PptService 的 caption 取值规则。"""
    existing = str(metadata.get("caption") or "").strip()
    if existing:
        return existing
    for key in ("vlm_description", "ocr_text"):
        value = _clean_caption_value(metadata.get(key))
        if value:
            return value[:200]
    return ""


def _normalize_bbox(bbox: Any) -> Optional[List[float]]:
    if not bbox:
        return None
    try:
        return [float(value) for value in bbox]
    except (TypeError, ValueError):
        return None


def _write_temp_png(png_blob: bytes) -> str:
    fd, path = tempfile.mkstemp(prefix="ppt_image_", suffix=".png")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(png_blob)
    except Exception:
        _safe_remove(path)
        raise
    return path


def _safe_remove(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


class PptImageAdapter(ImageQueueAdapter):
    """把 PPT 内嵌图片接入公共队列。

    ref 约定字段（submit 前由 PptService 填好）：

    png_blob      栅格化后的 PNG 字节（asset 去重按该字节）
    media_ref     ppt/media/xxx 关系目标
    slide_number  1 基幻灯片序号
    slide_index   0 基幻灯片下标
    shape_id / shape_name / shape_type / shape_order
    bbox          形状 bbox（EMU，可为空）
    """

    def __init__(
        self,
        *,
        source_path: str,
        upload_document_id: str,
        image_upload_enabled: bool,
        strict_media_required: bool,
    ) -> None:
        self._source_path = str(source_path or "")
        self._upload_document_id = str(upload_document_id or "")
        self._image_upload_enabled = bool(image_upload_enabled)
        self._strict_media_required = bool(strict_media_required)

    # ---------- 队列协议 ----------

    def should_process(self, ref: Dict[str, Any]) -> bool:
        return bool(ref.get("png_blob"))

    def asset_digest(self, ref: Dict[str, Any]) -> str:
        return hashlib.sha256(ref.get("png_blob") or b"").hexdigest()

    def recognize_asset(
        self,
        *,
        asset_id: str,
        ref: Dict[str, Any],
        source_path: str,
        document_id: str,
        prompt: Optional[str],
    ) -> ImageAssetResult:
        png_blob = ref.get("png_blob") or b""
        media_ref = str(ref.get("media_ref") or "")
        page = int(ref.get("slide_number") or 0)
        bbox = _normalize_bbox(ref.get("bbox"))

        upload_meta: Dict[str, Any] = {}
        upload_created = False
        temp_path: Optional[str] = None

        try:
            if self._image_upload_enabled:
                upload_meta = image_uploader.upload_image(
                    data=png_blob,
                    mime_type="image/png",
                    filename=Path(media_ref).name or "ppt-image.png",
                    source_type="pptx_image",
                    source_ref=media_ref,
                    document_id=document_id or self._upload_document_id,
                    page=page,
                    bbox=bbox,
                )
                upload_created = (
                    upload_meta.get("image_upload_status") == "success"
                )
                if not upload_created and self._strict_media_required:
                    raise PptImageError(
                        "PPT 图片上传失败且严格媒体模式已开启"
                    )
            else:
                upload_meta = {
                    "image_upload_status": "disabled",
                    "image_upload_error": "image_upload_disabled",
                }

            temp_path = _write_temp_png(png_blob)
            recognized = image_recognizer.recognize_with_retry(
                image_path=temp_path,
                page=page,
                prompt=None,
                source_type="pptx_image",
                source_ref=media_ref,
            )
            if not recognized:
                raise PptImageError(
                    f"PPT 图片识别为空: ref={media_ref}, slide={page}"
                )

            items: List[Dict[str, Any]] = []
            for item in recognized:
                metadata = item.setdefault("metadata", {})
                metadata["parser_engine"] = "pptx-relationship"
                items.append(item)

            return ImageAssetResult(
                asset_id=asset_id,
                items=items,
                upload_meta=upload_meta,
                failures=retry.collect_failures(),
            )

        except BaseException as ex:  # noqa: BLE001 - worker 结果回传主线程
            if upload_created:
                self._rollback(
                    upload_meta,
                    document_id=document_id,
                    source_ref=media_ref,
                    page=page,
                )
            return ImageAssetResult(
                asset_id=asset_id,
                items=[],
                upload_meta={},
                failures=retry.collect_failures(),
                error=ex,
            )
        finally:
            _safe_remove(temp_path)

    def make_placeholder(
        self,
        *,
        ref: Dict[str, Any],
        context: Dict[str, Any],
        asset_id: str,
        occurrence_id: str,
        order_key: str,
        image_index: int,
    ) -> Dict[str, Any]:
        metadata = {
            "source": self._source_path,
            "filename": Path(self._source_path).name,
            "ppt_image_pending": True,
            "ppt_image_task_id": occurrence_id,
            "ppt_image_asset_id": asset_id,
            "ppt_image_occurrence_id": occurrence_id,
            "ppt_image_order_key": order_key,
        }
        metadata.update(context)
        return {
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": "",
            "metadata": metadata,
        }

    def apply_occurrence(
        self,
        asset_result: ImageAssetResult,
        occurrence: ImageOccurrence,
    ) -> List[Dict[str, Any]]:
        public_upload_meta = image_uploader.public_image_upload_meta(
            asset_result.upload_meta
        )
        resolved_items: List[Dict[str, Any]] = []
        for item in copy.deepcopy(asset_result.items):
            metadata = item.setdefault("metadata", {})
            metadata.update(public_upload_meta)
            metadata.update(occurrence.context)
            metadata.update({
                "image_asset_id": occurrence.asset_id,
                "image_occurrence_id": occurrence.occurrence_id,
                "ppt_image_asset_id": occurrence.asset_id,
                "ppt_image_occurrence_id": occurrence.occurrence_id,
                "ppt_image_order_key": occurrence.order_key,
                "ppt_image_pending": False,
            })
            metadata["caption"] = caption_for_ppt(metadata)
            item.setdefault("doc_id", None)
            item.setdefault("parent_id", None)
            resolved_items.append(item)
        return resolved_items

    def on_asset_error(
        self,
        occurrence: ImageOccurrence,
        result: ImageAssetResult,
    ) -> List[Dict[str, Any]]:
        """stop_on_error=False 时保留占位文本，避免图片被静默丢弃。"""
        metadata = {
            "source": self._source_path,
            "filename": Path(self._source_path).name,
            "ppt_image_pending": False,
            "ppt_image_resolved": False,
            "ppt_image_error": str(result.error or ""),
            "image_asset_id": occurrence.asset_id,
            "image_occurrence_id": occurrence.occurrence_id,
            "ppt_image_asset_id": occurrence.asset_id,
            "ppt_image_occurrence_id": occurrence.occurrence_id,
            "ppt_image_order_key": occurrence.order_key,
        }
        metadata.update(occurrence.context)
        return [{
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": "[PPT 图片解析失败]",
            "metadata": metadata,
        }]

    def placeholder_task_id(self, placeholder) -> str:
        metadata = placeholder.get("metadata") or {}
        value = metadata.get("ppt_image_task_id")
        if not value:
            raise PptImageError("PPT 图片占位元素缺少 task_id")
        return str(value)

    def make_error(self, error: BaseException) -> BaseException:
        return PptImageError(str(error))

    # ---------- 内部 ----------

    def _rollback(
        self,
        upload_meta: Dict[str, Any],
        *,
        document_id: str,
        source_ref: str,
        page: int,
    ) -> None:
        try:
            image_uploader.rollback_uploaded_image(
                upload_meta,
                document_id=self._upload_document_id or document_id,
                source_type="pptx_image",
                source_ref=source_ref,
            )
        except image_uploader.ImageDeleteError as rollback_ex:
            raise PptImageError(
                "PPT 图片识别失败且回滚删除失败: "
                f"slide={page}, source_ref={source_ref}, "
                f"rollback_error={rollback_ex}"
            ) from rollback_ex


__all__ = ["PptImageAdapter", "PptImageError", "caption_for_ppt"]
