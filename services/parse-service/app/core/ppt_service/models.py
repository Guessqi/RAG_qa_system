from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class PptParseOptions:
    include_notes: bool = False
    image_ocr_vlm_enabled: bool = True
    image_upload_enabled: bool = True
    max_images_per_slide: int = 0
    rasterize_vector_enabled: bool = True
    media_av_enabled: bool = False
    media_av_upload_enabled: bool = True
    media_av_transcribe_enabled: bool = True
    max_av_per_slide: int = 2
    max_av_bytes: int = 100 * 1024 * 1024
    asr_api_url: str = ""
    asr_api_key: str = ""
    asr_model: str = ""
    asr_language: str = "zh"
    asr_response_format: str = "verbose_json"
    asr_timeout_seconds: int = 600
    asr_max_attempts: int = 2
    asr_retry_delay_seconds: float = 1.0
    ffmpeg_path: str = "ffmpeg"
    ffmpeg_timeout_seconds: int = 600
    reuse_transcript_by_hash: bool = True
    strict_media_required: bool = False


@dataclass
class PptImageRef:
    slide_number: int
    slide_index: int
    slide_title: str
    shape_id: int
    shape_name: str
    shape_type: str
    shape_order: int
    media_ref: str
    payload: bytes
    mime_type: str
    suffix: str
    bbox: Optional[List[int]] = None


@dataclass
class PptAvMediaRef:
    slide_number: int
    slide_index: int
    slide_title: str
    shape_id: int
    shape_name: str
    shape_type: str
    shape_order: int
    media_order: int
    media_ref: str
    relationship_id: str
    media_kind: str
    mime_type: str
    suffix: str
    size_bytes: int
    bbox: Optional[List[int]] = None
    local_path: Optional[str] = None
    external_target: Optional[str] = None
    error: Optional[str] = None


@dataclass
class PptParseResult:
    items: List[Dict[str, Any]] = field(default_factory=list)
    image_refs: List[PptImageRef] = field(default_factory=list)
    av_refs: List[PptAvMediaRef] = field(default_factory=list)
