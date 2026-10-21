"""DOCX 图片队列适配器。"""

from __future__ import annotations

import copy
import hashlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.img_service import retry
from app.core.img_service.image_queue import ImageQueueAdapter
from app.core.img_service.image_queue_models import (
    ImageAssetResult,
    ImageOccurrence,
)
from .exceptions import DocxImageError, DocxVisualRasterError
from .long_document import DocxLongDocAttempt, record_blob_ref

logger = logging.getLogger(__name__)


class DocxImageAdapter(ImageQueueAdapter):
    """把 DOCX 图片 asset/occurrence 语义接入公共队列。"""

    def __init__(
        self,
        image_processor,
        image_state,
        *,
        source_path: str = "",
        attempt: Optional[DocxLongDocAttempt] = None,
        batch_size: int = 0,
    ) -> None:
        self._image_processor = image_processor
        self._image_state = image_state
        self._source_path = str(source_path or "")
        self._attempt = attempt
        self._batch_size = max(0, int(batch_size or 0))
        # 去重关闭时同一个 digest 会生成多个 asset_id，这里只按 digest 计资产数。
        self._registered_digests: set = set()
        self._resolve_count = 0

    def should_process(self, ref: Dict[str, Any]) -> bool:
        if ref.get("unresolved_visual"):
            return self._image_processor.handle_unresolved_visual(
                ref,
                self._image_state,
                source_path=self._source_path,
            )
        return bool(self._image_processor.should_process(ref))

    def asset_digest(self, ref: Dict[str, Any]) -> str:
        return hashlib.sha256(ref.get("blob") or b"").hexdigest()

    def next_image_index(
        self,
        ref: Dict[str, Any],
        occurrence_sequence: int,
    ) -> int:
        return int(self._image_state.next_image_index())

    def recognize_asset(
        self,
        *,
        asset_id: str,
        ref: Dict[str, Any],
        source_path: str,
        document_id: str,
        prompt: Optional[str],
    ) -> ImageAssetResult:
        retry.reset_failures()
        try:
            items, upload_meta = self._image_processor.recognize_asset(
                ref=ref,
                source_path=source_path,
                prompt=prompt,
                document_id=document_id,
            )
            return ImageAssetResult(
                asset_id=asset_id,
                items=items,
                upload_meta=upload_meta,
                failures=retry.collect_failures(),
            )
        except BaseException as ex:  # noqa: BLE001
            return ImageAssetResult(
                asset_id=asset_id,
                items=[],
                upload_meta={},
                failures=retry.collect_failures(),
                error=ex,
            )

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
            "native_parse": True,
            "parser_engine": "python-docx+queue",
            "image_origin": "docx_media",
            "docx_image_pending": True,
            "docx_image_task_id": occurrence_id,
            "docx_image_asset_id": asset_id,
            "docx_image_occurrence_id": occurrence_id,
            "docx_image_order_key": order_key,
            "docx_image_index": image_index,
            "docx_relationship_id": ref.get("relationship_id"),
            "docx_image_part": ref.get("part_name"),
            "docx_image_content_type": ref.get("content_type"),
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
        resolved_items: List[Dict[str, Any]] = []
        for item in copy.deepcopy(asset_result.items):
            metadata = item.setdefault("metadata", {})
            metadata.update(asset_result.upload_meta)
            metadata.update(occurrence.context)
            metadata.update(_occurrence_table_aliases(occurrence.context))
            metadata.update({
                "image_asset_id": occurrence.asset_id,
                "image_occurrence_id": occurrence.occurrence_id,
                "docx_image_asset_id": occurrence.asset_id,
                "docx_image_occurrence_id": occurrence.occurrence_id,
                "docx_image_index": occurrence.image_index,
                "docx_image_order_key": occurrence.order_key,
                "docx_image_pending": False,
            })
            item.setdefault("doc_id", None)
            item.setdefault("parent_id", None)
            resolved_items.append(item)
        return resolved_items

    def on_submit(self, occurrence: ImageOccurrence) -> None:
        if self._attempt is None:
            return
        self._attempt.append_image_ref({
            "asset_id": occurrence.asset_id,
            "occurrence_id": occurrence.occurrence_id,
            "order_key": occurrence.order_key,
            "image_index": occurrence.image_index,
            "context": dict(occurrence.context),
            "ref": record_blob_ref(occurrence.ref),
        })

    def on_asset_registered(self, asset_id: str) -> None:
        """首次出现的图片资产才登记，保证资产数与同步路径一致。"""
        digest = str(asset_id or "").split(":", 1)[0]
        if digest in self._registered_digests:
            return
        self._registered_digests.add(digest)
        self._image_state.register_asset()

    def on_asset_error(
        self,
        occurrence: ImageOccurrence,
        result: ImageAssetResult,
    ) -> List[Dict[str, Any]]:
        """stop_on_error=False 时保留占位文本，避免图片被静默丢弃。"""
        metadata = {
            "source": self._source_path,
            "filename": Path(self._source_path).name,
            "native_parse": True,
            "parser_engine": "python-docx+queue",
            "image_origin": "docx_media",
            "docx_image_pending": False,
            "docx_image_resolved": False,
            "docx_image_error": str(result.error or ""),
            "image_asset_id": occurrence.asset_id,
            "image_occurrence_id": occurrence.occurrence_id,
            "docx_image_asset_id": occurrence.asset_id,
            "docx_image_occurrence_id": occurrence.occurrence_id,
            "docx_image_index": occurrence.image_index,
            "docx_image_order_key": occurrence.order_key,
        }
        metadata.update(occurrence.context)
        metadata.update(_occurrence_table_aliases(occurrence.context))
        return [{
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": "[DOCX 图片解析失败]",
            "metadata": metadata,
        }]

    def on_resolve(
        self,
        occurrence: ImageOccurrence,
        result: ImageAssetResult,
        resolved: List[Dict[str, Any]],
    ) -> None:
        if self._attempt is None:
            return
        self._attempt.append_image_result({
            "asset_id": occurrence.asset_id,
            "occurrence_id": occurrence.occurrence_id,
            "upload_meta": result.upload_meta,
            "items": resolved,
        })

        self._resolve_count += 1
        if self._batch_size > 0 and self._resolve_count % self._batch_size == 0:
            logger.info(
                "DOCX 图片 occurrence 回写批次: %s",
                self._resolve_count,
            )

    def make_error(self, error: BaseException) -> BaseException:
        if isinstance(error, DocxVisualRasterError):
            return DocxVisualRasterError(str(error))
        if isinstance(error, DocxImageError):
            return DocxImageError(str(error))
        return DocxImageError(str(error))


def _occurrence_table_aliases(context: Dict[str, Any]) -> Dict[str, Any]:
    """把 docx_ 前缀的表格位置转成通用别名。"""
    aliases: Dict[str, Any] = {}
    table_index = context.get("docx_table_index")
    if table_index is not None:
        aliases["table_id"] = str(table_index)
    if context.get("docx_table_row") is not None:
        aliases["table_row"] = context.get("docx_table_row")
    if context.get("docx_table_column") is not None:
        aliases["table_column"] = context.get("docx_table_column")
    return aliases


__all__ = ["DocxImageAdapter"]
