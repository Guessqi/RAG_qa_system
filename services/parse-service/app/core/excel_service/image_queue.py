"""Excel（xlsx）图片队列。

真正的队列内核在 app.core.img_service.image_queue，
Excel 专属逻辑在 image_adapter.XlsxImageAdapter。
"""

from __future__ import annotations

from app.core.img_service.image_queue import ImageTaskQueue

from .image_adapter import XlsxImageAdapter
from .models import XlsxParseOptions, XlsxImageState


class XlsxImageTaskQueue(ImageTaskQueue):
    """Excel 图片队列；每个解析任务独立创建实例。"""

    def __init__(
        self,
        *,
        image_processor,
        state: XlsxImageState,
        options: XlsxParseOptions,
        source_path: str,
        upload_document_id: str,
        workers: int,
        max_pending: int,
        stop_on_error: bool,
    ) -> None:
        adapter = XlsxImageAdapter(
            image_processor=image_processor,
            state=state,
            options=options,
            source_path=source_path,
        )
        super().__init__(
            adapter=adapter,
            source_path=source_path,
            document_id=upload_document_id,
            workers=workers,
            max_pending=max_pending,
            stop_on_error=stop_on_error,
            prompt=options.vlm_prompt,
            deduplicate_by_hash=False,
        )


__all__ = ["XlsxImageTaskQueue"]
