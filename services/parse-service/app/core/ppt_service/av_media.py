from __future__ import annotations

import mimetypes
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, List, Optional, Tuple

from .models import PptAvMediaRef, PptParseOptions

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MEDIA_TAGS = {"videoFile", "audioFile", "media"}
_AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma"}
_VIDEO_SUFFIXES = {".mp4", ".mov", ".avi", ".wmv", ".mkv", ".webm", ".m4v"}


def shape_bbox(shape: Any) -> Optional[List[int]]:
    try:
        left = int(getattr(shape, "left", 0) or 0)
        top = int(getattr(shape, "top", 0) or 0)
        width = int(getattr(shape, "width", 0) or 0)
        height = int(getattr(shape, "height", 0) or 0)
        return [left, top, left + width, top + height]
    except Exception:
        return None


def safe_shape_type(shape: Any) -> Any:
    """安全读取 python-pptx 的 ``shape.shape_type``。

    ``shape_type`` 是 property：当 pptx 里的形状既不是占位符、也不是
    autoshape、也不是 textbox 时（WPS / 第三方工具另存的文件常见），
    python-pptx 会直接
    ``raise NotImplementedError("Shape instance of unrecognized shape type")``。

    注意：``getattr(shape, "shape_type", None)`` 只吞 ``AttributeError``，
    吞不掉 ``NotImplementedError``，所以必须显式 try/except。
    取不到类型时返回 ``None``，让上层按「无类型」继续走
    has_table / has_text_frame / 音视频判定，而不是整份文档解析失败。
    """
    try:
        return shape.shape_type
    except (AttributeError, NotImplementedError, ValueError, KeyError):
        return None


def shape_type_name(shape: Any) -> str:
    shape_type = safe_shape_type(shape)
    if shape_type is None:
        return ""
    return str(getattr(shape_type, "name", shape_type))


def _local_name(element: Any) -> str:
    tag = getattr(element, "tag", "")
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _iter_media_elements(shape: Any) -> List[Any]:
    element = getattr(shape, "_element", None)
    if element is None:
        return []
    return [
        item for item in element.iter()
        if _local_name(item) in _MEDIA_TAGS
    ]


def _relationship_id(element: Any) -> str:
    embed = element.get(f"{{{R_NS}}}embed")
    if embed:
        return str(embed)
    link = element.get(f"{{{R_NS}}}link")
    return str(link or "")


def _get_relationship(slide: Any, relationship_id: str) -> Any:
    rels = getattr(getattr(slide, "part", None), "rels", None)
    if rels is None or not relationship_id:
        return None
    try:
        return rels[relationship_id]
    except (KeyError, TypeError):
        return None


def _part_name(relationship: Any) -> str:
    part = getattr(relationship, "target_part", None)
    partname = getattr(part, "partname", None)
    if partname is None:
        return ""
    return str(partname).lstrip("/")


def _content_type(relationship: Any, part_name: str) -> str:
    part = getattr(relationship, "target_part", None)
    mime_type = str(getattr(part, "content_type", "") or "").strip().lower()
    if mime_type:
        return mime_type
    guessed = mimetypes.guess_type(part_name)[0]
    return str(guessed or "application/octet-stream")


def _media_kind(element_name: str, mime_type: str, suffix: str) -> str:
    if element_name == "videoFile":
        return "video"
    if element_name == "audioFile":
        return "audio"
    if mime_type.startswith("video/") or suffix in _VIDEO_SUFFIXES:
        return "video"
    return "audio"


def _media_supported(media_kind: str, mime_type: str, suffix: str) -> bool:
    if media_kind == "video":
        return mime_type.startswith("video/") or suffix in _VIDEO_SUFFIXES
    return mime_type.startswith("audio/") or suffix in _AUDIO_SUFFIXES


def _extract_embedded_media(
    pptx_path: str,
    part_name: str,
    max_bytes: int,
) -> Tuple[str, int]:
    archive_name = str(part_name or "").lstrip("/")
    if not archive_name:
        raise RuntimeError("PPTX media relationship has no part name")

    suffix = Path(archive_name).suffix.lower() or ".bin"
    fd, temp_path = tempfile.mkstemp(prefix="ppt_media_", suffix=suffix)
    os.close(fd)

    try:
        with zipfile.ZipFile(pptx_path) as archive:
            info = archive.getinfo(archive_name)
            if max_bytes > 0 and info.file_size > max_bytes:
                raise ValueError(
                    f"media_too_large:{info.file_size}>{max_bytes}"
                )
            with archive.open(info) as source:
                with open(temp_path, "wb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
            return temp_path, int(info.file_size)
    except Exception:
        remove_temp(temp_path)
        raise


def remove_temp(path: Optional[str]) -> None:
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def extract_audio_with_ffmpeg(
    video_path: str,
    *,
    ffmpeg_path: str,
    timeout_seconds: int,
) -> str:
    fd, output_path = tempfile.mkstemp(prefix="ppt_av_audio_", suffix=".wav")
    os.close(fd)
    command = [
        ffmpeg_path,
        "-nostdin",
        "-y",
        "-i",
        video_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        output_path,
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=max(1, int(timeout_seconds)),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        remove_temp(output_path)
        raise RuntimeError(f"ffmpeg_failed:{exc}") from exc

    if result.returncode != 0 or not os.path.isfile(output_path):
        detail = result.stderr.decode("utf-8", errors="ignore").strip()
        remove_temp(output_path)
        raise RuntimeError(f"ffmpeg_failed:{detail[:500]}")
    return output_path


def build_av_media_refs(
    pptx_path: str,
    slide: Any,
    shape: Any,
    *,
    slide_number: int,
    slide_index: int,
    slide_title: str,
    shape_order: int,
    options: PptParseOptions,
    extract_limit: Optional[int] = None,
) -> List[PptAvMediaRef]:
    refs: List[PptAvMediaRef] = []
    remaining_extract = (
        None
        if extract_limit is None
        else max(0, int(extract_limit))
    )
    for media_order, element in enumerate(_iter_media_elements(shape), start=1):
        relationship_id = _relationship_id(element)
        relationship = _get_relationship(slide, relationship_id)
        element_name = _local_name(element)
        if relationship is None:
            refs.append(PptAvMediaRef(
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                shape_id=int(getattr(shape, "shape_id", 0) or 0),
                shape_name=str(getattr(shape, "name", "") or ""),
                shape_type=shape_type_name(shape),
                shape_order=shape_order,
                media_order=media_order,
                media_ref="",
                relationship_id=relationship_id,
                media_kind="audio",
                mime_type="application/octet-stream",
                suffix="",
                size_bytes=0,
                bbox=shape_bbox(shape),
                error="relationship_not_found",
            ))
            continue

        if bool(getattr(relationship, "is_external", False)):
            refs.append(PptAvMediaRef(
                slide_number=slide_number,
                slide_index=slide_index,
                slide_title=slide_title,
                shape_id=int(getattr(shape, "shape_id", 0) or 0),
                shape_name=str(getattr(shape, "name", "") or ""),
                shape_type=shape_type_name(shape),
                shape_order=shape_order,
                media_order=media_order,
                media_ref=str(getattr(relationship, "target_ref", "") or ""),
                relationship_id=relationship_id,
                media_kind=_media_kind(element_name, "", ""),
                mime_type="application/octet-stream",
                suffix="",
                size_bytes=0,
                bbox=shape_bbox(shape),
                external_target=str(getattr(relationship, "target_ref", "") or ""),
            ))
            continue

        part_name = _part_name(relationship)
        mime_type = _content_type(relationship, part_name)
        suffix = Path(part_name).suffix.lower()
        media_kind = _media_kind(element_name, mime_type, suffix)
        supported = _media_supported(media_kind, mime_type, suffix)
        error = None if supported else "unsupported_media_type"
        local_path = None
        size_bytes = 0

        if options.media_av_enabled and supported:
            if remaining_extract == 0:
                error = "media_limit_exceeded"
            else:
                if remaining_extract is not None:
                    remaining_extract -= 1
                try:
                    local_path, size_bytes = _extract_embedded_media(
                        pptx_path,
                        part_name,
                        options.max_av_bytes,
                    )
                except ValueError as exc:
                    error = str(exc)
                except Exception as exc:
                    error = f"media_extract_failed:{exc}"

        refs.append(PptAvMediaRef(
            slide_number=slide_number,
            slide_index=slide_index,
            slide_title=slide_title,
            shape_id=int(getattr(shape, "shape_id", 0) or 0),
            shape_name=str(getattr(shape, "name", "") or ""),
            shape_type=shape_type_name(shape),
            shape_order=shape_order,
            media_order=media_order,
            media_ref=part_name,
            relationship_id=relationship_id,
            media_kind=media_kind,
            mime_type=mime_type,
            suffix=suffix,
            size_bytes=size_bytes,
            bbox=shape_bbox(shape),
            local_path=local_path,
            error=error,
        ))

    return refs
