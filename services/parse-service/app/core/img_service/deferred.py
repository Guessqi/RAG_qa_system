"""图片与 PDF 页面延迟识别辅助。"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Dict, Optional

from app.core.img_service import image_uploader
from app.core.utils import config

_DEFER_MODE: ContextVar[bool] = ContextVar(
    "image_defer_mode",
    default=False,
)


def set_defer_mode(enabled: bool) -> Token:
    return _DEFER_MODE.set(bool(enabled))


def reset_defer_mode(token: Token) -> None:
    _DEFER_MODE.reset(token)


def is_defer_mode() -> bool:
    return bool(_DEFER_MODE.get())


def build_pending_image_item(
    *,
    data: bytes,
    mime_type: str,
    filename: str,
    source_type: str,
    source_ref: str,
    task_id: str,
    asset_id: str,
    occurrence_id: str,
    order_key: str,
    text: str = "[图片待识别]",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """上传真实图片资产并构造 pending 占位元素。"""

    upload_meta = image_uploader.upload_image(
        data=data,
        mime_type=mime_type,
        filename=filename,
        source_type=source_type,
        source_ref=source_ref,
    )
    if upload_meta.get("image_upload_status") != "success":
        raise RuntimeError(
            "图片延迟识别前置上传失败: "
            f"source_ref={source_ref}, "
            f"error={upload_meta.get('image_upload_error')}"
        )
    return build_pending_generic_image_item(
        upload_meta=upload_meta,
        text=text,
        task_id=task_id,
        source_type=source_type,
        source_ref=source_ref,
        metadata={
            **(metadata or {}),
            "image_asset_id": asset_id,
            "image_occurrence_id": occurrence_id,
            "image_order_key": order_key,
        },
    )


def build_pending_generic_image_item(
    *,
    upload_meta: Dict[str, Any],
    text: str,
    task_id: str,
    source_type: str,
    source_ref: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """使用已经上传的图片元数据构造 pending 元素。"""

    item_metadata: Dict[str, Any] = dict(metadata or {})
    item_metadata.update(upload_meta)
    item_metadata.update({
        "image_recognition_status": "pending",
        "image_recognition_deferred": True,
        "image_pending_placeholder": True,
        "image_recognition_kind": (
            "image"
            if source_type != "pdf_page_ocr"
            else "pdf_page_ocr"
        ),
        "image_task_id": str(task_id),
        "image_source_type": source_type,
        "image_source_ref": source_ref,
    })
    return {
        "doc_id": None,
        "element_id": None,
        "parent_id": None,
        "type": "Image",
        "content_type": "image",
        "text": text,
        "metadata": item_metadata,
    }


def build_deferred_asset_placeholder(
    *,
    occurrence_index: int,
    source_ref: str,
    text: str,
) -> Dict[str, Any]:
    """MD 图片已由主服务存入 MinIO，这里只构造第一级 pending 占位。"""

    return build_pending_generic_image_item(
        upload_meta={},
        text=text,
        task_id=f"md-image-{occurrence_index}",
        source_type="md_image",
        source_ref=source_ref,
        metadata={
            "image_occurrence_index": int(occurrence_index),
            "image_asset_id": str(occurrence_index),
            "image_occurrence_id": str(occurrence_index),
            "image_order_key": str(occurrence_index),
            "md_image_origin": "deferred_asset",
            "md_image_index": int(occurrence_index),
        },
    )


def build_pending_pdf_page_item(
    *,
    page: int,
    page_size: tuple[float, float],
    task_id: str,
    source_ref: str,
    document_id: str,
) -> Dict[str, Any]:
    """构造 PDF 扫描页 pending 元素；整页图不写入 MinIO。"""

    return {
        "doc_id": None,
        "element_id": None,
        "parent_id": None,
        "type": "Image",
        "content_type": "image",
        "text": "[PDF 页面待 OCR]",
        "metadata": {
            "page": int(page),
            "image_origin": "pdf_page_ocr",
            "pdf_page_size": [float(page_size[0]), float(page_size[1])],
            "pdf_page_source": "document_source",
            "pdf_page_source_document_id": document_id,
            "pdf_render_scale": float(config.OCR_PDF_RENDER_SCALE),
            "pdf_render_max_side": int(config.OCR_PDF_RENDER_MAX_SIDE),
            "pdf_render_jpeg_quality": int(config.OCR_PDF_JPEG_QUALITY),
            "image_storage_role": "transient_page_render",
            "image_recognition_status": "pending",
            "image_recognition_deferred": True,
            "image_pending_placeholder": True,
            "image_recognition_kind": "pdf_page_ocr",
            "image_task_id": str(task_id),
            "image_source_type": "pdf_page_ocr",
            "image_source_ref": source_ref,
        },
    }


__all__ = [
    "build_pending_generic_image_item",
    "build_pending_image_item",
    "build_pending_pdf_page_item",
    "build_deferred_asset_placeholder",
    "is_defer_mode",
    "reset_defer_mode",
    "set_defer_mode",
]
