from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.img_service import image_recognizer, image_uploader
from app.core.utils import config
from app.core.utils.libreoffice import normalize_ppt_path

from .asr_client import AsrResult, transcribe_audio
from .av_media import extract_audio_with_ffmpeg, remove_temp
from .image_adapter import caption_for_ppt
from .image_queue import PptImageTaskQueue
from .media import rasterize_media_bytes
from .media_storage import (
    public_media_upload_meta,
    rollback_uploaded_media,
    upload_local_media,
)
from .models import (
    PptAvMediaRef,
    PptImageRef,
    PptParseOptions,
    PptParseResult,
)
from .parser import PptxParser

logger = logging.getLogger(__name__)


def _ppt_item_sort_key(item: Dict[str, Any]) -> tuple[int, int, int, str]:
    metadata = item.get("metadata") or {}
    page = int(
        metadata.get("ppt_slide_number")
        or metadata.get("page")
        or 0
    )
    shape_order = int(metadata.get("ppt_shape_order") or 0)
    media_order = int(metadata.get("ppt_media_order") or 0)
    item_kind = str(metadata.get("ppt_item_kind") or "")
    return (page, shape_order, media_order, item_kind)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class PptService:
    def __init__(self) -> None:
        self.parser = PptxParser()

    def parse(
        self,
        ppt_path: str,
        *,
        source_filename: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not config.PPT_PARSER_ENABLED:
            raise RuntimeError("PPT_PARSER_ENABLED is false")
        options = PptParseOptions(
            include_notes=config.PPT_INCLUDE_NOTES,
            image_ocr_vlm_enabled=config.PPT_IMAGE_OCR_VLM_ENABLED,
            image_upload_enabled=config.PPT_IMAGE_UPLOAD_ENABLED,
            max_images_per_slide=config.PPT_IMAGE_MAX_PER_SLIDE,
            rasterize_vector_enabled=config.PPT_RASTERIZE_VECTOR_ENABLED,
            media_av_enabled=config.PPT_MEDIA_AV_ENABLED,
            media_av_upload_enabled=config.PPT_MEDIA_AV_UPLOAD_ENABLED,
            media_av_transcribe_enabled=(
                config.PPT_MEDIA_AV_TRANSCRIBE_ENABLED
            ),
            max_av_per_slide=config.PPT_MEDIA_AV_MAX_PER_SLIDE,
            max_av_bytes=config.PPT_MEDIA_AV_MAX_BYTES,
            asr_api_url=config.PPT_MEDIA_AV_ASR_API_URL,
            asr_api_key=config.PPT_MEDIA_AV_ASR_API_KEY,
            asr_model=config.PPT_MEDIA_AV_ASR_MODEL,
            asr_language=config.PPT_MEDIA_AV_ASR_LANGUAGE,
            asr_response_format=config.PPT_MEDIA_AV_ASR_RESPONSE_FORMAT,
            asr_timeout_seconds=config.PPT_MEDIA_AV_ASR_TIMEOUT,
            asr_max_attempts=config.PPT_MEDIA_AV_ASR_MAX_ATTEMPTS,
            asr_retry_delay_seconds=(
                config.PPT_MEDIA_AV_ASR_RETRY_DELAY_SECONDS
            ),
            ffmpeg_path=config.PPT_MEDIA_AV_FFMPEG_PATH,
            ffmpeg_timeout_seconds=config.PPT_MEDIA_AV_FFMPEG_TIMEOUT,
            reuse_transcript_by_hash=(
                config.PPT_MEDIA_AV_REUSE_TRANSCRIPT_BY_HASH
            ),
            strict_media_required=config.STRICT_MEDIA_REQUIRED,
        )

        with normalize_ppt_path(ppt_path) as normalized:
            parsed = self.parser.parse(
                normalized.path,
                options=options,
            )

        items: List[Dict[str, Any]] = []
        items.extend(parsed.items)

        image_queue = self._create_image_queue(
            ppt_path,
            options=options,
        )

        try:
            if image_queue is not None:
                items.extend(
                    self._submit_image_refs(
                        image_queue,
                        parsed.image_refs,
                        options=options,
                    )
                )
            else:
                items.extend(
                    self._recognize_image_refs(
                        parsed.image_refs,
                        options=options,
                    )
                )

            items.extend(
                self._process_av_media_refs(
                    parsed.av_refs,
                    options=options,
                )
            )

            if image_queue is not None:
                resolved = image_queue.resolve()
                items = image_queue.replace_placeholders(
                    items,
                    resolved,
                    pending_key="ppt_image_pending",
                    task_id_key="ppt_image_task_id",
                )

            items.sort(key=_ppt_item_sort_key)

            if source_filename:
                for item in items:
                    metadata = item.setdefault("metadata", {})
                    metadata["filename"] = source_filename
                    metadata["original_filename"] = source_filename

            return items
        finally:
            if image_queue is not None:
                image_queue.close()

    def _create_image_queue(
        self,
        ppt_path: str,
        *,
        options: PptParseOptions,
    ) -> Optional[PptImageTaskQueue]:
        """按格式开关决定 PPT 图片是否接入公共图片队列。"""
        if not options.image_ocr_vlm_enabled:
            return None
        if not config.PPT_IMAGE_QUEUE_ENABLED:
            return None
        return PptImageTaskQueue(
            source_path=ppt_path,
            upload_document_id=image_uploader.get_upload_document_id(),
            image_upload_enabled=options.image_upload_enabled,
            strict_media_required=options.strict_media_required,
            workers=max(1, int(config.IMAGE_QUEUE_WORKERS)),
            max_pending=max(1, int(config.IMAGE_QUEUE_MAX_PENDING)),
            stop_on_error=bool(config.IMAGE_QUEUE_STOP_ON_ERROR),
        )

    def _submit_image_refs(
        self,
        image_queue: PptImageTaskQueue,
        refs: List[PptImageRef],
        *,
        options: PptParseOptions,
    ) -> List[Dict[str, Any]]:
        """把 PPT 内嵌图片提交给公共队列，返回占位元素列表。"""
        placeholders: List[Dict[str, Any]] = []
        for ref in refs:
            if not ref.payload:
                continue

            png = rasterize_media_bytes(
                ref.media_ref,
                ref.payload,
                allow_vector=options.rasterize_vector_enabled,
            )
            if not png:
                logger.warning(
                    "PPT 图片栅格化失败: slide=%s, ref=%s",
                    ref.slide_number,
                    ref.media_ref,
                )
                continue

            placeholders.extend(
                image_queue.submit(
                    {
                        "png_blob": png,
                        "media_ref": ref.media_ref,
                        "slide_number": ref.slide_number,
                        "slide_index": ref.slide_index,
                        "shape_id": ref.shape_id,
                        "shape_name": ref.shape_name,
                        "shape_type": ref.shape_type,
                        "shape_order": ref.shape_order,
                        "bbox": ref.bbox,
                    },
                    context={
                        "ppt_slide_number": ref.slide_number,
                        "ppt_slide_index": ref.slide_index,
                        "ppt_shape_id": ref.shape_id,
                        "ppt_shape_name": ref.shape_name,
                        "ppt_shape_type": ref.shape_type,
                        "ppt_shape_order": ref.shape_order,
                        "ppt_media_order": 0,
                        "ppt_media_ref": ref.media_ref,
                        "ppt_item_kind": "image",
                        "ppt_bbox": ref.bbox,
                        "page": ref.slide_number,
                    },
                    order_key=(
                        f"{ref.slide_number:06d}:"
                        f"{ref.shape_order:06d}:"
                        f"{ref.shape_id:06d}"
                    ),
                )
            )
        return placeholders

    def _recognize_image_refs(
        self,
        refs: List[PptImageRef],
        *,
        options: PptParseOptions,
    ) -> List[Dict[str, Any]]:
        if not options.image_ocr_vlm_enabled:
            return []

        items: List[Dict[str, Any]] = []
        for ref in refs:
            if not ref.payload:
                continue

            png = rasterize_media_bytes(
                ref.media_ref,
                ref.payload,
                allow_vector=options.rasterize_vector_enabled,
            )
            if not png:
                logger.warning(
                    "PPT 图片栅格化失败: slide=%s, ref=%s",
                    ref.slide_number,
                    ref.media_ref,
                )
                continue

            temp_path = self._write_temp_bytes(png, ".png")
            upload_meta: Dict[str, Any] = {}
            try:
                if options.image_upload_enabled:
                    upload_meta = image_uploader.upload_local_image(
                        temp_path,
                        source_type="pptx_image",
                        source_ref=ref.media_ref,
                        mime_type="image/png",
                        filename=Path(ref.media_ref).name or "ppt-image.png",
                        page=ref.slide_number,
                        bbox=ref.bbox,
                    )
                    if upload_meta.get("image_upload_status") != "success":
                        if options.strict_media_required:
                            raise RuntimeError(
                                "PPT 图片上传失败且严格媒体模式已开启"
                            )
                else:
                    upload_meta = {
                        "image_upload_status": "disabled",
                        "image_upload_error": "image_upload_disabled",
                    }

                try:
                    recognized = image_recognizer.recognize_with_retry(
                        image_path=temp_path,
                        page=ref.slide_number,
                        prompt=None,
                        source_type="pptx_image",
                        source_ref=ref.media_ref,
                    )
                except Exception:
                    if upload_meta.get("image_upload_status") == "success":
                        image_uploader.rollback_uploaded_image(
                            upload_meta,
                            document_id=(
                                image_uploader.get_upload_document_id()
                            ),
                            source_type="pptx_image",
                            source_ref=ref.media_ref,
                        )
                    raise

                if not recognized:
                    if upload_meta.get("image_upload_status") == "success":
                        image_uploader.rollback_uploaded_image(
                            upload_meta,
                            document_id=(
                                image_uploader.get_upload_document_id()
                            ),
                            source_type="pptx_image",
                            source_ref=ref.media_ref,
                        )
                    continue

                public_upload_meta = (
                    image_uploader.public_image_upload_meta(upload_meta)
                )
                for item in recognized:
                    metadata = item.setdefault("metadata", {})
                    metadata.update(public_upload_meta)
                    metadata.update({
                        "parser_engine": "pptx-relationship",
                        "ppt_slide_number": ref.slide_number,
                        "ppt_slide_index": ref.slide_index,
                        "ppt_shape_id": ref.shape_id,
                        "ppt_shape_name": ref.shape_name,
                        "ppt_shape_type": ref.shape_type,
                        "ppt_shape_order": ref.shape_order,
                        "ppt_media_order": 0,
                        "ppt_media_ref": ref.media_ref,
                        "ppt_item_kind": "image",
                        "ppt_bbox": ref.bbox,
                        "page": ref.slide_number,
                        "caption": self._caption_for_ppt(metadata),
                    })
                    items.append(item)
            finally:
                self._remove_temp(temp_path)

        return items

    def _process_av_media_refs(
        self,
        refs: List[PptAvMediaRef],
        *,
        options: PptParseOptions,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        transcript_cache: Dict[str, AsrResult] = {}

        for ref in refs:
            if not options.media_av_enabled:
                items.append(self._av_placeholder(ref, status="disabled"))
                self._remove_temp(ref.local_path)
                continue

            if ref.external_target:
                items.append(
                    self._av_placeholder(ref, status="external_link")
                )
                self._remove_temp(ref.local_path)
                continue

            if ref.error:
                status = (
                    "limit_exceeded"
                    if str(ref.error).startswith("media_limit_exceeded")
                    else "unsupported"
                )
                items.append(
                    self._av_placeholder(
                        ref,
                        status=status,
                        reason=ref.error,
                    )
                )
                self._remove_temp(ref.local_path)
                continue

            source_path = ref.local_path
            asr_audio_path: Optional[str] = None
            upload_meta: Dict[str, Any] = {}
            try:
                if not source_path:
                    raise RuntimeError("PPT 媒体临时文件不存在")

                if options.media_av_upload_enabled:
                    upload_meta = upload_local_media(
                        source_path,
                        mime_type=(
                            ref.mime_type or "application/octet-stream"
                        ),
                        media_kind=ref.media_kind,
                        source_type="pptx_media_av",
                        source_ref=ref.media_ref,
                    )
                else:
                    upload_meta = {
                        "media_upload_status": "disabled",
                        "media_upload_error": "media_upload_disabled",
                    }

                if not options.media_av_transcribe_enabled:
                    items.append(
                        self._av_placeholder(
                            ref,
                            status="transcription_disabled",
                            upload_meta=upload_meta,
                        )
                    )
                    continue

                asr_audio_path = source_path
                if ref.media_kind == "video":
                    asr_audio_path = extract_audio_with_ffmpeg(
                        source_path,
                        ffmpeg_path=options.ffmpeg_path,
                        timeout_seconds=options.ffmpeg_timeout_seconds,
                    )

                cache_key = self._av_transcript_cache_key(
                    ref,
                    asr_audio_path,
                    options,
                )
                asr_result = transcript_cache.get(cache_key)
                if asr_result is None:
                    asr_result = transcribe_audio(
                        asr_audio_path,
                        api_url=options.asr_api_url,
                        api_key=options.asr_api_key,
                        model=options.asr_model,
                        language=options.asr_language,
                        response_format=options.asr_response_format,
                        timeout_seconds=options.asr_timeout_seconds,
                        max_attempts=options.asr_max_attempts,
                        retry_delay_seconds=(
                            options.asr_retry_delay_seconds
                        ),
                        source_ref=ref.media_ref,
                    )
                    if options.reuse_transcript_by_hash:
                        transcript_cache[cache_key] = asr_result

                items.append(
                    self._av_asr_item(
                        ref,
                        asr_result,
                        upload_meta,
                        options=options,
                    )
                )
            except Exception as exc:
                if upload_meta.get("object_created") is True:
                    rollback_uploaded_media(
                        upload_meta,
                        document_id=image_uploader.get_upload_document_id(),
                        source_type="pptx_media_av",
                        source_ref=ref.media_ref,
                    )
                if options.strict_media_required:
                    raise
                logger.warning(
                    "PPT 音视频处理失败: slide=%s, ref=%s, error=%s",
                    ref.slide_number,
                    ref.media_ref,
                    exc,
                )
                items.append(
                    self._av_placeholder(
                        ref,
                        status="failed",
                        reason=str(exc),
                    )
                )
            finally:
                self._remove_temp(source_path)
                if asr_audio_path and asr_audio_path != source_path:
                    self._remove_temp(asr_audio_path)

        return items

    def _av_asr_item(
        self,
        ref: PptAvMediaRef,
        asr_result: AsrResult,
        upload_meta: Dict[str, Any],
        *,
        options: PptParseOptions,
    ) -> Dict[str, Any]:
        metadata = self._av_base_metadata(
            ref,
            status="success",
            reason="",
        )
        metadata.update(public_media_upload_meta(upload_meta))
        metadata.update({
            "asr_model": options.asr_model,
            "asr_language": asr_result.language or options.asr_language,
            "asr_duration_ms": asr_result.duration_ms,
            "asr_segments": asr_result.segments,
        })
        return {
            "type": "NarrativeText",
            "content_type": "text",
            "text": asr_result.text,
            "metadata": metadata,
        }

    def _av_placeholder(
        self,
        ref: PptAvMediaRef,
        *,
        status: str,
        reason: str = "",
        upload_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        metadata = self._av_base_metadata(
            ref,
            status=status,
            reason=reason,
        )
        if upload_meta:
            metadata.update(public_media_upload_meta(upload_meta))
        label = "音频" if ref.media_kind == "audio" else "视频"
        return {
            "type": "NarrativeText",
            "content_type": "text",
            "text": f"[PPT {label}媒体未解析]",
            "metadata": metadata,
        }

    def _av_base_metadata(
        self,
        ref: PptAvMediaRef,
        *,
        status: str,
        reason: str,
    ) -> Dict[str, Any]:
        chapter_path = [ref.slide_title] if ref.slide_title else []
        return {
            "page": ref.slide_number,
            "ppt_slide_number": ref.slide_number,
            "ppt_slide_index": ref.slide_index,
            "ppt_shape_id": ref.shape_id,
            "ppt_shape_name": ref.shape_name,
            "ppt_shape_type": ref.shape_type,
            "ppt_shape_order": ref.shape_order,
            "ppt_media_order": ref.media_order,
            "ppt_media_ref": ref.media_ref,
            "ppt_item_kind": "media",
            "ppt_bbox": ref.bbox,
            "media_kind": ref.media_kind,
            "media_origin": "pptx_embedded",
            "media_parse_status": status,
            "media_parse_reason": reason,
            "media_mime_type": ref.mime_type,
            "media_size_bytes": ref.size_bytes,
            "chapter_path": chapter_path,
        }

    def _av_transcript_cache_key(
        self,
        ref: PptAvMediaRef,
        audio_path: str,
        options: PptParseOptions,
    ) -> str:
        digest = _sha256_file(audio_path)
        return "|".join([
            str(ref.media_ref or ""),
            digest,
            str(options.asr_model or ""),
            str(options.asr_language or ""),
        ])

    def _caption_for_ppt(self, metadata: Dict[str, Any]) -> str:
        # 与队列路径保持同一套清洗规则，先清洗 HTML 再截断。
        return caption_for_ppt(metadata)

    def _write_temp_bytes(self, data: bytes, suffix: str) -> str:
        fd, temp_path = tempfile.mkstemp(
            prefix="ppt_image_",
            suffix=suffix,
        )
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(data)
        except Exception:
            self._remove_temp(temp_path)
            raise
        return temp_path

    def _remove_temp(self, path: Optional[str]) -> None:
        remove_temp(path)
