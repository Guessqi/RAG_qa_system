"""Excel（xlsx）图片队列适配器。

collect() 与过滤 / 去重 / 远程下载仍在入队前完成；
队列只负责对通过过滤的图片做 OCR + VLM、占位符和回写。
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.img_service import image_recognizer, image_uploader, retry
from app.core.img_service.image_queue import ImageQueueAdapter
from app.core.img_service.image_queue_models import (
    ImageAssetResult,
    ImageOccurrence,
)
from app.core.utils import config

from .models import XlsxImageRef, XlsxParseOptions, XlsxImageState

logger = logging.getLogger(__name__)


class XlsxImageError(RuntimeError):
    """Excel 图片队列错误。"""


class XlsxImageAdapter(ImageQueueAdapter):
    """把 Excel 图片引用接入公共队列。"""

    def __init__(
        self,
        *,
        image_processor,
        state: XlsxImageState,
        options: XlsxParseOptions,
        source_path: str,
    ) -> None:
        self._image_processor = image_processor
        self._state = state
        self._options = options
        self._source_path = str(source_path or "")
        self._asset_index: Dict[str, int] = {}

    def should_process(self, ref: Dict[str, Any]) -> bool:
        image_ref = ref.get("image_ref")
        if image_ref is None:
            return False
        if not self._image_processor.should_recognize(
            image_ref, self._state, self._options
        ):
            logger.info(
                "Excel 图片跳过: sheet=%s cell=%s reason=%s",
                image_ref.sheet,
                _cell_name(image_ref),
                image_ref.error,
            )
            ref["skipped"] = True
            return False
        return True

    def asset_digest(self, ref: Dict[str, Any]) -> str:
        image_ref = ref.get("image_ref")
        payload = image_ref.payload if image_ref is not None else b""
        return hashlib.sha256(payload or b"").hexdigest()

    def next_image_index(
        self,
        ref: Dict[str, Any],
        occurrence_sequence: int,
    ) -> int:
        return int(self._state.image_index)

    def on_asset_registered(self, asset_id: str) -> None:
        """每个新图片资产推进一个序号，保证文件名与元数据一致。"""
        self._state.image_index += 1
        self._asset_index[asset_id] = int(self._state.image_index)

    def recognize_asset(
        self,
        *,
        asset_id: str,
        ref: Dict[str, Any],
        source_path: str,
        document_id: str,
        prompt: Optional[str],
    ) -> ImageAssetResult:
        image_ref: XlsxImageRef = ref.get("image_ref")
        suffix = str(ref.get("suffix") or ".png")
        image_index = self._asset_index.get(asset_id, 0)
        upload_first = bool(config.IMAGE_UPLOAD_BEFORE_RECOGNIZE)
        prompt_value = (
            self._options.vlm_prompt
            or config.XLSX_IMAGE_VLM_PROMPT
            or prompt
            or None
        )
        upload_meta: Dict[str, Any] = {}
        temp_path: Optional[str] = None

        try:
            if upload_first:
                upload_meta = self._upload_ref(
                    image_ref,
                    suffix=suffix,
                    image_index=image_index,
                )

            fd, temp_path = tempfile.mkstemp(suffix=suffix)
            with os.fdopen(fd, "wb") as handle:
                handle.write(image_ref.payload)

            if upload_first:
                recognized = image_recognizer.recognize_with_retry(
                    image_path=temp_path,
                    prompt=prompt_value,
                    source_type="xlsx_image",
                    source_ref=self._source_ref(image_ref),
                )
            else:
                recognized = image_recognizer.recognize(
                    image_path=temp_path,
                    prompt=prompt_value,
                )
                if not recognized:
                    raise XlsxImageError(
                        "Excel 图片 OCR/VLM 未产出内容: "
                        f"sheet={image_ref.sheet}, cell={_cell_name(image_ref)}"
                    )
                upload_meta = self._upload_ref(
                    image_ref,
                    suffix=suffix,
                    image_index=image_index,
                )

            public_upload_meta = image_uploader.public_image_upload_meta(
                upload_meta
            )
            items: List[Dict[str, Any]] = []
            for item in recognized:
                metadata = item.setdefault("metadata", {})

                # 表格类图片恢复 Image 语义，否则 chunking 会把它和正文混切。
                raw_content_type = str(
                    item.get("content_type") or ""
                ).strip().lower()
                if raw_content_type == "table":
                    metadata["image_table_content_type"] = "table"
                    item["type"] = "Image"
                    item["content_type"] = "image"

                metadata.update({
                    "source": self._source_path,
                    "filename": Path(self._source_path).name,
                    "parser_engine": "partition_xlsx+ocr+vlm",
                    "xlsx_image_origin": image_ref.kind,
                    "xlsx_image_index": image_index,
                    "xlsx_sheet": image_ref.sheet,
                    "xlsx_sheet_index": image_ref.sheet_index,
                    "xlsx_row": image_ref.row,
                    "xlsx_col": image_ref.col,
                    "xlsx_image_id": image_ref.image_id,
                    "xlsx_image_bytes": len(image_ref.payload),
                    "xlsx_image_mime_type": image_ref.mime_type,
                    "xlsx_image_resolved": True,
                    "xlsx_image_error": None,
                    **public_upload_meta,
                })

                caption = str(
                    metadata.get("vlm_description") or ""
                ).strip()
                if not caption:
                    caption = next(
                        (
                            line.strip()
                            for line in str(item.get("text") or "").splitlines()
                            if line.strip()
                        ),
                        "",
                    )
                if caption:
                    metadata.setdefault("caption", caption)

                item.setdefault("doc_id", None)
                item.setdefault("parent_id", None)
                items.append(item)

            return ImageAssetResult(
                asset_id=asset_id,
                items=items,
                upload_meta=public_upload_meta,
                failures=retry.collect_failures(),
            )

        except BaseException as ex:  # noqa: BLE001 - worker 结果必须回传主线程
            image_ref.error = f"xlsx_image_recognize_failed:{ex}"
            logger.warning(
                "Excel 图片 OCR/VLM 失败: sheet=%s cell=%s error=%s",
                image_ref.sheet,
                _cell_name(image_ref),
                ex,
            )
            if upload_first and upload_meta:
                self._rollback_or_raise(upload_meta, image_ref, ex)
            return ImageAssetResult(
                asset_id=asset_id,
                items=[],
                upload_meta={},
                failures=retry.collect_failures(),
                error=ex,
            )
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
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
        image_ref: XlsxImageRef = ref.get("image_ref")
        location = _cell_name(image_ref)
        resolved_index = self._asset_index.get(asset_id)
        if resolved_index is not None:
            image_index = resolved_index
        metadata = {
            "source": self._source_path,
            "filename": Path(self._source_path).name,
            "image_origin": "xlsx_image",
            "xlsx_image_origin": image_ref.kind,
            "xlsx_sheet": image_ref.sheet,
            "xlsx_sheet_index": image_ref.sheet_index,
            "xlsx_row": image_ref.row,
            "xlsx_col": image_ref.col,
            "xlsx_image_id": image_ref.image_id,
            "xlsx_image_index": image_index,
            "xlsx_image_resolved": False,
            "xlsx_image_pending": True,
            "xlsx_image_task_id": occurrence_id,
            "xlsx_image_asset_id": asset_id,
            "xlsx_image_occurrence_id": occurrence_id,
            "xlsx_image_order_key": order_key,
        }
        metadata.update(context)
        return {
            "doc_id": None,
            "element_id": None,
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": f"[Excel 图片待识别] {location}" if location else "",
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
                "xlsx_image_asset_id": occurrence.asset_id,
                "xlsx_image_occurrence_id": occurrence.occurrence_id,
                "xlsx_image_order_key": occurrence.order_key,
                "xlsx_image_resolved": True,
                "xlsx_image_error": None,
                "xlsx_image_pending": False,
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
        """stop_on_error=False 时用占位元素保留图片位置与追溯信息。"""
        image_ref: XlsxImageRef = occurrence.ref.get("image_ref")
        resolved = self._image_processor._build_image_placeholder(
            ref=image_ref,
            source_path=self._source_path,
            idx=0,
        )
        if resolved is None:
            return []
        metadata = resolved.setdefault("metadata", {})
        metadata.update(occurrence.context)
        metadata.update({
            "xlsx_image_pending": False,
            "xlsx_image_task_id": occurrence.occurrence_id,
            "image_asset_id": occurrence.asset_id,
            "image_occurrence_id": occurrence.occurrence_id,
        })
        return [resolved]

    def placeholder_task_id(self, placeholder) -> str:
        metadata = placeholder.get("metadata") or {}
        value = metadata.get("xlsx_image_task_id")
        if not value:
            raise XlsxImageError("Excel 图片占位元素缺少 task_id")
        return str(value)

    def make_error(self, error: BaseException) -> BaseException:
        return XlsxImageError(str(error))

    # ---------- 内部 ----------

    def _source_ref(self, ref: XlsxImageRef) -> str:
        return f"{ref.sheet}!{_cell_name(ref)}"

    def _upload_ref(
        self,
        ref: XlsxImageRef,
        *,
        suffix: str,
        image_index: int,
    ) -> Dict[str, Any]:
        return image_uploader.upload_image(
            data=ref.payload,
            mime_type=ref.mime_type,
            filename=Path(f"xlsx_{image_index}{suffix}").name,
            source_type="xlsx_image",
            source_ref=self._source_ref(ref),
        )

    def _rollback_or_raise(
        self,
        upload_meta: Dict[str, Any],
        ref: XlsxImageRef,
        recognize_error: BaseException,
    ) -> None:
        if not config.IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE:
            return
        try:
            image_uploader.rollback_uploaded_image(
                upload_meta,
                document_id=image_uploader.get_upload_document_id(),
                source_type="xlsx_image",
                source_ref=self._source_ref(ref),
            )
        except image_uploader.ImageDeleteError as rollback_ex:
            raise XlsxImageError(
                "Excel 图片识别失败且回滚删除失败: "
                f"sheet={ref.sheet}, cell={_cell_name(ref)}, "
                f"recognize_error={recognize_error}, "
                f"rollback_error={rollback_ex}"
            ) from rollback_ex


def _cell_name(ref: Optional[XlsxImageRef]) -> str:
    if ref is None:
        return "-"
    if ref.row is None or ref.col is None:
        return "-"
    try:
        from openpyxl.utils import get_column_letter

        return f"{get_column_letter(ref.col)}{ref.row}"
    except Exception:
        return f"r={ref.row},c={ref.col}"


__all__ = ["XlsxImageAdapter", "XlsxImageError"]
