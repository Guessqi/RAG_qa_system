"""PDF 页内图片队列。

真正的队列内核在 app.core.img_service.image_queue，
PDF 专属逻辑在 image_adapter.PdfImageAdapter。

只给 PDF 页内小块图片使用；页级图片 / 扫描页走各自原链路。
"""

from __future__ import annotations

from app.core.img_service.image_queue import ImageTaskQueue

from .image_adapter import PdfImageAdapter


class PdfImageTaskQueue(ImageTaskQueue):
    """PDF 页内图片队列；每个解析任务独立创建实例。"""

    def __init__(
        self,
        *,
        source_path: str,
        upload_document_id: str,
        workers: int,
        max_pending: int,
        stop_on_error: bool,
    ) -> None:
        adapter = PdfImageAdapter(
            source_path=source_path,
            upload_document_id=upload_document_id,
        )
        super().__init__(
            adapter=adapter,
            source_path=source_path,
            document_id=upload_document_id,
            workers=workers,
            max_pending=max_pending,
            stop_on_error=stop_on_error,
            prompt=None,
            deduplicate_by_hash=True,
        )


__all__ = ["PdfImageTaskQueue"]
