"""PPT 内嵌图片队列。

真正的队列内核在 app.core.img_service.image_queue，
PPT 专属逻辑在 image_adapter.PptImageAdapter。

每个解析任务必须独立创建实例，禁止做成模块级全局单例。
"""

from __future__ import annotations

from app.core.img_service.image_queue import ImageTaskQueue

from .image_adapter import PptImageAdapter


class PptImageTaskQueue(ImageTaskQueue):
    """PPT 内嵌图片队列。"""

    def __init__(
        self,
        *,
        source_path: str,
        upload_document_id: str,
        image_upload_enabled: bool,
        strict_media_required: bool,
        workers: int,
        max_pending: int,
        stop_on_error: bool,
        deduplicate_by_hash: bool = True,
    ) -> None:
        adapter = PptImageAdapter(
            source_path=source_path,
            upload_document_id=upload_document_id,
            image_upload_enabled=image_upload_enabled,
            strict_media_required=strict_media_required,
        )
        super().__init__(
            adapter=adapter,
            source_path=source_path,
            document_id=upload_document_id,
            workers=workers,
            max_pending=max_pending,
            stop_on_error=stop_on_error,
            prompt=None,
            deduplicate_by_hash=deduplicate_by_hash,
        )


__all__ = ["PptImageTaskQueue"]
