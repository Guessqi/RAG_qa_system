"""DOCX 图片队列兼容包装。

真正的队列内核在 app.core.img_service.image_queue，
DOCX 专属逻辑在 image_adapter.DocxImageAdapter。

保留本模块是为了让 native_parser / blocks 的既有调用点不变：

    DocxImageTaskQueue(
        image_processor=...,
        source_path=...,
        upload_document_id=...,
        workers=...,
        max_pending=...,
        stop_on_error=...,
        prompt=...,
        image_state=...,
        attempt=...,
        batch_size=...,
    )
    .submit(ref, context=..., order_key=...)
    .submit_table_images(table=..., document=..., depth=..., table_index=...)
    .resolve()
    .close()
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.heartbeat import advance_progress
from app.core.img_service import deferred
from app.core.img_service.image_queue import ImageTaskQueue
from app.core.img_service.image_queue_models import ImageOccurrence
from app.core.utils import config

from .image_adapter import DocxImageAdapter


class DocxImageTaskQueue(ImageTaskQueue):
    """DOCX 图片队列兼容类；每个解析任务独立创建实例。"""

    def __init__(
        self,
        image_processor,
        *,
        source_path: str,
        upload_document_id: str,
        workers: int,
        max_pending: int,
        stop_on_error: bool,
        prompt: Optional[str],
        image_state,
        attempt=None,
        batch_size: int = 0,
        defer_upload: bool = False,
    ) -> None:
        self._image_processor = image_processor
        self._defer_upload = bool(defer_upload)
        self._deferred_uploads: Dict[str, Dict[str, Any]] = {}
        self._deferred_count = 0
        adapter = DocxImageAdapter(
            image_processor=image_processor,
            image_state=image_state,
            source_path=source_path,
            attempt=attempt,
            batch_size=batch_size,
        )
        super().__init__(
            adapter=adapter,
            source_path=source_path,
            document_id=upload_document_id,
            workers=workers,
            max_pending=max_pending,
            stop_on_error=stop_on_error,
            prompt=prompt,
            deduplicate_by_hash=bool(config.DOCX_IMAGE_DEDUP_BY_HASH),
        )

    def submit(
        self,
        ref: Dict[str, Any],
        *,
        context: Dict[str, Any],
        order_key: str,
    ) -> List[Dict[str, Any]]:
        if not self._defer_upload:
            return super().submit(
                ref,
                context=context,
                order_key=order_key,
            )
        return self._submit_deferred(
            ref,
            context=context,
            order_key=order_key,
        )

    def _submit_deferred(
        self,
        ref: Dict[str, Any],
        *,
        context: Dict[str, Any],
        order_key: str,
    ) -> List[Dict[str, Any]]:
        """只上传图片并返回 pending 占位，不启动识别线程。"""

        if not self._adapter.should_process(ref):
            return []
        if self._closed:
            raise RuntimeError("图片队列已关闭，禁止继续提交")

        digest = str(self._adapter.asset_digest(ref) or "").strip()
        if not digest:
            raise RuntimeError("图片 asset_digest 为空")

        sequence = self._next_occurrence
        self._next_occurrence += 1
        asset_id = (
            digest
            if self._deduplicate_by_hash
            else f"{digest}:{sequence:08d}"
        )
        occurrence_id = f"{asset_id}:{sequence:08d}"
        unique_order_key = f"{order_key}:{sequence:08d}"

        upload_meta = self._deferred_uploads.get(asset_id)
        if upload_meta is None:
            upload_meta, _ = self._image_processor.prepare_upload_asset(
                ref,
                document_id=self._document_id,
            )
            if not upload_meta:
                return []
            self._deferred_uploads[asset_id] = upload_meta
            self._adapter.on_asset_registered(asset_id)

        image_index = self._adapter.next_image_index(ref, sequence)
        placeholder = deferred.build_pending_generic_image_item(
            upload_meta=upload_meta,
            text="[图片待识别]",
            task_id=occurrence_id,
            source_type="docx_image",
            source_ref=str(ref.get("part_name") or ""),
            metadata={
                "source": self._source_path,
                "filename": Path(self._source_path).name,
                "native_parse": True,
                "parser_engine": "python-docx+deferred",
                "image_origin": "docx_media",
                "docx_image_pending": False,
                "docx_image_resolved": False,
                "docx_image_task_id": occurrence_id,
                "docx_image_asset_id": asset_id,
                "docx_image_occurrence_id": occurrence_id,
                "docx_image_order_key": unique_order_key,
                "docx_image_index": image_index,
                "docx_relationship_id": ref.get("relationship_id"),
                "docx_image_part": ref.get("part_name"),
                "docx_image_content_type": ref.get("content_type"),
                **dict(context),
            },
        )
        occurrence = ImageOccurrence(
            occurrence_id=occurrence_id,
            asset_id=asset_id,
            order_key=unique_order_key,
            image_index=image_index,
            ref=dict(ref),
            context=dict(context),
            placeholder=placeholder,
        )
        self._adapter.on_submit(occurrence)
        self._deferred_count += 1
        advance_progress(
            "docx_image_upload",
            current=self._deferred_count,
            unit="image",
        )
        return [placeholder]

    def submit_table_images(
        self,
        *,
        table,
        document,
        depth: int,
        table_index: int,
        image_context: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """提交表格单元格中的所有图片 occurrence。"""
        placeholders: List[Dict[str, Any]] = []
        seen_cells = set()
        base_context = dict(image_context or {})

        for row_index, row in enumerate(table.rows):
            for column_index, cell in enumerate(row.cells):
                marker = id(getattr(cell, "_tc", cell))
                if marker in seen_cells:
                    continue
                seen_cells.add(marker)

                for paragraph_index, paragraph in enumerate(cell.paragraphs):
                    refs = self._image_processor.extract_refs(
                        paragraph,
                        document,
                    )
                    for drawing_index, ref in enumerate(refs):
                        context = {
                            **base_context,
                            "docx_nesting_level": depth,
                            "docx_image_context": "table",
                            "docx_table_index": table_index,
                            "docx_table_row": row_index,
                            "docx_table_column": column_index,
                            "docx_table_paragraph": paragraph_index,
                            "docx_drawing_index": drawing_index,
                        }
                        order_key = (
                            f"{depth:02d}:{table_index:08d}:"
                            f"{row_index:05d}:{column_index:05d}:"
                            f"{paragraph_index:05d}:{drawing_index:03d}"
                        )
                        placeholders.extend(self.submit(
                            ref,
                            context=context,
                            order_key=order_key,
                        ))

        return placeholders


__all__ = ["DocxImageTaskQueue"]
