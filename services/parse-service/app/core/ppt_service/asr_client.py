from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from functools import partial

import requests

from app.core.img_service import retry


class AsrError(RuntimeError):
    """ASR 调用失败或返回空文本。"""


@dataclass
class AsrResult:
    text: str
    language: str = ""
    duration_ms: Optional[int] = None
    segments: List[Dict[str, Any]] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


def _build_headers(api_key: str) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    token = str(api_key or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _post_asr(
    audio_path: str,
    *,
    api_url: str,
    api_key: str,
    model: str,
    language: str,
    response_format: str,
    timeout_seconds: int,
) -> requests.Response:
    path = Path(audio_path)
    with path.open("rb") as audio_file:
        files = {"file": (path.name, audio_file, "audio/wav")}
        data: Dict[str, str] = {}
        if model:
            data["model"] = model
        if language:
            data["language"] = language
        if response_format:
            data["response_format"] = response_format
        response = requests.post(
            api_url,
            headers=_build_headers(api_key),
            files=files,
            data=data,
            timeout=max(1, int(timeout_seconds)),
        )
    response.raise_for_status()
    return response


def _duration_ms(payload: Dict[str, Any]) -> Optional[int]:
    value = payload.get("duration_ms")
    if value is None:
        value = payload.get("duration")
        if value is not None:
            try:
                return int(float(value) * 1000)
            except (TypeError, ValueError):
                return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_response(response: requests.Response) -> AsrResult:
    try:
        payload = response.json()
    except ValueError:
        text = str(response.text or "").strip()
        if not text:
            raise AsrError("ASR response is empty")
        return AsrResult(text=text)

    if not isinstance(payload, dict):
        raise AsrError("ASR JSON response is not an object")

    text = str(payload.get("text") or "").strip()
    if not text:
        raise AsrError("ASR JSON response has no non-empty text")

    raw_segments = payload.get("segments")
    segments = raw_segments if isinstance(raw_segments, list) else []
    return AsrResult(
        text=text,
        language=str(payload.get("language") or "").strip(),
        duration_ms=_duration_ms(payload),
        segments=segments,
        raw=payload,
    )


def transcribe_audio(
    audio_path: str,
    *,
    api_url: str,
    api_key: str,
    model: str,
    language: str,
    response_format: str,
    timeout_seconds: int,
    max_attempts: int,
    retry_delay_seconds: float,
    source_ref: str,
) -> AsrResult:
    url = str(api_url or "").strip()
    if not url:
        raise AsrError("PPT_MEDIA_AV_ASR_API_URL is empty")
    if not Path(audio_path).is_file():
        raise AsrError(f"ASR audio file does not exist: {audio_path}")

    response = retry.call_with_retry(
        partial(
            _post_asr,
            audio_path,
            api_url=url,
            api_key=api_key,
            model=model,
            language=language,
            response_format=response_format,
            timeout_seconds=timeout_seconds,
        ),
        stage="asr",
        max_attempts=max_attempts,
        delay_seconds=retry_delay_seconds,
        should_retry=retry.is_retryable_http,
        source_type="pptx_media_av",
        source_ref=source_ref,
    )
    return _parse_response(response)
