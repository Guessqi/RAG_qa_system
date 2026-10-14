"""PDF 页内小块图片队列适配器。

只接普通页内图片（pdf_figure）；页级图片、扫描页永远不进队列，
它们仍走 pdf_figures.recognize_page_level / pdf_page_batch 的原链路。
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.img_service import image_recognizer, image_uploader, retry, vlm_client
from app.core.img_service.image_queue import ImageQueueAdapter
from app.core.img_service.image_queue_models import (
    ImageAssetResult,
    ImageOccurrence,
)
from app.core.utils import config

logger = logging.getLogger(__name__)


class PdfImageError(RuntimeError):
    """PDF 图片队列错误。"""


def _always_retry(_ex: BaseException) -> bool:
    """PDF 图片区域识别外层重试：异常与空结果都重试。"""
    return True


class PdfImageAdapter(ImageQueueAdapter):
    """把 PDF 页内图片裁剪结果接入公共队列。

    ref 约定字段（submit 前由 pdf_figures 填好）：

    crop_blob       裁剪后的 PNG 字节（worker 落成临时文件后识别）
    page            1 基页码
    region          版面区域（label / score / bbox）
    source_ref      page:N;bbox:[...]
    known_items     复用整页 OCR 得到的区域内文字
    vlm_on          是否跑 VLM
    vlm_reason      VLM 决策原因
    """

    def __init__(
        self,
        *,
        source_path: str,
        upload_document_id: str,
    ) -> None:
        self._source_path = str(source_path or "")
        self._upload_document_id = str(upload_document_id or "")

    def should_process(self, ref: Dict[str, Any]) -> bool:
        return bool(ref.get("crop_blob"))

    def asset_digest(self, ref: Dict[str, Any]) -> str:
        return hashlib.sha256(ref.get("crop_blob") or b"").hexdigest()

    def recognize_asset(
        self,
        *,
        asset_id: str,
        ref: Dict[str, Any],
        source_path: str,
        document_id: str,
        prompt: Optional[str],
    ) -> ImageAssetResult:
        crop_blob = ref.get("crop_blob") or b""
        page = int(ref.get("page") or 0)
        region = dict(ref.get("region") or {})
        source_ref = str(ref.get("source_ref") or "")
        known_items = ref.get("known_items")
        vlm_on = bool(ref.get("vlm_on"))
        vlm_reason = str(ref.get("vlm_reason") or "")

        upload_first = bool(config.PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE)
        upload_meta: Dict[str, Any] = {}
        crop_path: Optional[str] = None

        try:
            if upload_first:
                upload_meta = self._upload_crop(
                    crop_blob=crop_blob,
                    page=page,
                    region=region,
                    source_ref=source_ref,
                    document_id=document_id,
                )

            crop_path = _write_temp_crop(crop_blob)
            merged = retry.call_with_retry(
                partial(
                    _recognize_figure_once,
                    crop_path,
                    page,
                    known_items,
                    vlm_on,
                    vlm_reason,
                ),
                stage="recognize",
                max_attempts=int(config.IMAGE_RECOGNIZE_MAX_ATTEMPTS),
                delay_seconds=float(
                    config.IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS
                ),
                backoff=float(config.IMAGE_RECOGNIZE_RETRY_BACKOFF),
                should_retry=_always_retry,
                source_type="pdf_figure",
                source_ref=source_ref,
            )

            prepared = _prepare_figure_items(
                merged,
                page_text=str(ref.get("page_text") or ""),
            )
            if not prepared:
                raise PdfImageError(
                    f"PDF 图片区域内容为空: page={page}, "
                    f"bbox={region.get('bbox')}"
                )

            if not upload_first:
                upload_meta = self._upload_crop(
                    crop_blob=crop_blob,
                    page=page,
                    region=region,
                    source_ref=source_ref,
                    document_id=document_id,
                )

            items: List[Dict[str, Any]] = []
            for item in prepared:
                metadata = item.setdefault("metadata", {})
                metadata.update({
                    "page": page,
                    "image_origin": "pdf_figure",
                    "figure_label": region.get("label"),
                    "figure_score": region.get("score"),
                    "figure_bbox": region.get("bbox"),
                    "bbox": region.get("bbox"),
                    **image_uploader.public_image_upload_meta(upload_meta),
                })
                items.append(item)

            return ImageAssetResult(
                asset_id=asset_id,
                items=items,
                upload_meta=upload_meta,
                failures=retry.collect_failures(),
            )

        except BaseException as ex:  # noqa: BLE001 - worker 结果必须回传主线程
            if upload_first and upload_meta:
                self._rollback_upload(
                    upload_meta,
                    source_ref=source_ref,
                    page=page,
                    region=region,
                    recognize_error=ex,
                )
            retry.record_failure(
                "figure",
                ex,
                source_type="pdf_figure",
                source_ref=source_ref,
            )
            return ImageAssetResult(
                asset_id=asset_id,
                items=[],
                upload_meta={},
                failures=retry.collect_failures(),
                error=ex,
            )
        finally:
            if crop_path and os.path.exists(crop_path):
                try:
                    os.remove(crop_path)
                except OSError:
                    pass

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
        page = int(ref.get("page") or 0)
        region = dict(ref.get("region") or {})
        metadata = {
            "source": self._source_path,
            "filename": Path(self._source_path).name,
            "page": page,
            "image_origin": "pdf_figure",
            "figure_label": region.get("label"),
            "figure_score": region.get("score"),
            "figure_bbox": region.get("bbox"),
            "bbox": region.get("bbox"),
            "pdf_image_pending": True,
            "pdf_image_task_id": occurrence_id,
            "pdf_image_asset_id": asset_id,
            "pdf_image_occurrence_id": occurrence_id,
            "pdf_image_order_key": order_key,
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
        import copy

        resolved_items: List[Dict[str, Any]] = []
        for item in copy.deepcopy(asset_result.items):
            metadata = item.setdefault("metadata", {})
            metadata.update(asset_result.upload_meta)
            metadata.update(occurrence.context)
            metadata.update({
                "image_asset_id": occurrence.asset_id,
                "image_occurrence_id": occurrence.occurrence_id,
                "pdf_image_asset_id": occurrence.asset_id,
                "pdf_image_occurrence_id": occurrence.occurrence_id,
                "pdf_image_order_key": occurrence.order_key,
                "pdf_image_pending": False,
            })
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
        page = int(occurrence.context.get("page") or 0)
        bbox = occurrence.context.get("figure_bbox")
        text = "[PDF 图片解析失败]"
        if page:
            text += f" page={page}"

        metadata = {
            "source": self._source_path,
            "filename": Path(self._source_path).name,
            "page": page or None,
            "image_origin": "pdf_figure",
            "figure_bbox": bbox,
            "bbox": bbox,
            "pdf_image_pending": False,
            "pdf_image_resolved": False,
            "pdf_image_error": str(result.error or ""),
            "image_asset_id": occurrence.asset_id,
            "image_occurrence_id": occurrence.occurrence_id,
            "pdf_image_asset_id": occurrence.asset_id,
            "pdf_image_occurrence_id": occurrence.occurrence_id,
            "pdf_image_order_key": occurrence.order_key,
        }
        metadata.update(occurrence.context)
        return [{
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": text,
            "metadata": metadata,
        }]

    def placeholder_task_id(self, placeholder) -> str:
        metadata = placeholder.get("metadata") or {}
        value = metadata.get("pdf_image_task_id")
        if not value:
            raise PdfImageError("PDF 图片占位元素缺少 task_id")
        return str(value)

    def make_error(self, error: BaseException) -> BaseException:
        return PdfImageError(str(error))

    # ---------- 内部 ----------

    def _upload_crop(
        self,
        *,
        crop_blob: bytes,
        page: int,
        region: Dict[str, Any],
        source_ref: str,
        document_id: str,
    ) -> Dict[str, Any]:
        return image_uploader.upload_image(
            data=crop_blob,
            mime_type="image/png",
            filename=f"pdf_p{page}_figure.png",
            source_type="pdf_figure",
            source_ref=source_ref,
            document_id=document_id or self._upload_document_id,
            page=page,
            bbox=[float(v) for v in (region.get("bbox") or [])] or None,
        )

    def _rollback_upload(
        self,
        upload_meta: Dict[str, Any],
        *,
        source_ref: str,
        page: int,
        region: Dict[str, Any],
        recognize_error: BaseException,
    ) -> None:
        if not config.IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE:
            return
        try:
            image_uploader.rollback_uploaded_image(
                upload_meta,
                document_id=self._upload_document_id,
                source_type="pdf_figure",
                source_ref=source_ref,
            )
        except image_uploader.ImageDeleteError as rollback_ex:
            raise PdfImageError(
                "PDF 图片区域识别失败且回滚删除失败: "
                f"page={page}, bbox={region.get('bbox')}, "
                f"recognize_error={recognize_error}, "
                f"rollback_error={rollback_ex}"
            ) from rollback_ex


def _write_temp_crop(crop_blob: bytes) -> str:
    """把裁剪字节落成临时 PNG，供 OCR / VLM 读取。"""
    fd, path = tempfile.mkstemp(suffix=".png")
    with os.fdopen(fd, "wb") as handle:
        handle.write(crop_blob)
    return path


def _recognize_figure_once(
    crop_path: str,
    page: int,
    known_items: Optional[List[Dict[str, Any]]],
    vlm_on: bool,
    vlm_reason: str,
) -> Dict[str, Any]:
    """识别一次页内裁剪图；空结果转成异常供外层重试。"""
    if not crop_path:
        raise PdfImageError(f"PDF 图片区域路径为空: page={page}")

    if str(config.PDF_FIGURE_ENGINE or "").strip().lower() == "vlm":
        results = vlm_client.recognize(
            crop_path,
            prompt=None,
            page=page,
        )
    else:
        results = image_recognizer.recognize(
            crop_path,
            page=page,
            prompt=None,
            ocr_items=known_items,
            vlm_enabled=vlm_on,
            vlm_decision_reason=vlm_reason,
        )
    if not results:
        raise PdfImageError(
            f"PDF 图片区域未产出内容: page={page}, path={crop_path}"
        )
    return results[0]


def _prepare_figure_items(
    merged: Dict[str, Any],
    *,
    page_text: str,
) -> List[Dict[str, Any]]:
    """复用 pdf_figures._dedup_and_cap，保持闸三语义不变。"""
    from app.core.pdf_service import pdf_figures

    prepared = pdf_figures._dedup_and_cap(merged, page_text)
    if not prepared:
        return []
    return [prepared]


__all__ = ["PdfImageAdapter", "PdfImageError"]
