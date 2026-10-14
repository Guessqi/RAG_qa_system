from __future__ import annotations

import hashlib
import logging
import mimetypes
from functools import partial
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from app.core.img_service import image_uploader, retry
from app.core.utils import config

logger = logging.getLogger(__name__)


class MediaStorageError(RuntimeError):
    """音视频上传失败。"""


class MediaDeleteError(RuntimeError, requests.exceptions.RequestException):
    """音视频回滚删除失败。"""


_PUBLIC_MEDIA_UPLOAD_KEYS = (
    "media_upload_status",
    "media_minio_bucket",
    "media_minio_path",
    "media_upload_error",
    "media_mime_type",
    "media_size_bytes",
)


def public_media_upload_meta(upload_meta: Dict[str, Any]) -> Dict[str, Any]:
    """过滤出可以写入元素 metadata 的公开上传字段。"""
    if not isinstance(upload_meta, dict):
        return {}
    return {
        key: upload_meta[key]
        for key in _PUBLIC_MEDIA_UPLOAD_KEYS
        if key in upload_meta
    }


def _build_headers() -> Dict[str, str]:
    headers: Dict[str, str] = {}
    token = str(config.INTERNAL_IMAGE_UPLOAD_TOKEN or "").strip()
    if config.IMAGE_STORAGE_AUTH_ENABLED and token:
        headers["X-Internal-Token"] = token
    return headers


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _post_media_upload(
    api_url: str,
    headers: Dict[str, str],
    local_path: str,
    filename: str,
    mime_type: str,
    document_id: str,
    source_type: str,
    source_ref: str,
    digest: str,
) -> requests.Response:
    with Path(local_path).open("rb") as media_file:
        response = requests.post(
            api_url,
            headers=headers,
            files={"file": (filename, media_file, mime_type)},
            data={
                "document_id": document_id,
                "source_type": source_type,
                "source_ref": source_ref,
                "sha256": digest,
            },
            timeout=max(1, int(config.PPT_MEDIA_AV_STORAGE_TIMEOUT)),
        )
    response.raise_for_status()
    return response


def upload_local_media(
    local_path: str,
    *,
    mime_type: str,
    media_kind: str,
    source_type: str,
    source_ref: str,
    document_id: Optional[str] = None,
) -> Dict[str, Any]:
    """上传音频或视频文件，返回内部结果。"""
    path = Path(local_path)
    if not path.is_file():
        raise MediaStorageError(f"media file does not exist: {path.name}")

    document_id = (
        document_id or image_uploader.get_upload_document_id() or ""
    ).strip()
    if not document_id:
        raise MediaStorageError("media upload missing document_id")

    max_bytes = max(0, int(config.PPT_MEDIA_AV_MAX_BYTES))
    size_bytes = int(path.stat().st_size)
    if max_bytes and size_bytes > max_bytes:
        raise MediaStorageError(
            f"media_too_large:{size_bytes}>{max_bytes}"
        )

    api_url = str(config.PPT_MEDIA_AV_STORAGE_API_URL or "").strip()
    if not api_url:
        raise MediaStorageError("PPT_MEDIA_AV_STORAGE_API_URL is empty")

    token = str(config.INTERNAL_IMAGE_UPLOAD_TOKEN or "").strip()
    if config.IMAGE_STORAGE_AUTH_ENABLED and not token:
        raise MediaStorageError("INTERNAL_IMAGE_UPLOAD_TOKEN is empty")

    resolved_mime = str(mime_type or "").strip().lower()
    if not resolved_mime:
        resolved_mime = (
            mimetypes.guess_type(path.name)[0]
            or "application/octet-stream"
        )

    digest = _sha256_file(path)
    headers = _build_headers()
    try:
        response = retry.call_with_retry(
            partial(
                _post_media_upload,
                api_url,
                headers,
                str(path),
                path.name,
                resolved_mime,
                document_id,
                source_type,
                source_ref,
                digest,
            ),
            stage="media_upload",
            max_attempts=config.PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS,
            delay_seconds=config.PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS,
            should_retry=retry.is_retryable_http,
            source_type=source_type,
            source_ref=source_ref,
        )
    except requests.exceptions.RequestException as exc:
        raise MediaStorageError(
            f"media upload request failed: source_ref={source_ref}, error={exc}"
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise MediaStorageError(
            f"media upload response is not JSON: {exc}"
        ) from exc

    if not isinstance(payload, dict) or str(payload.get("code")) != "0000":
        message = payload.get("msg") if isinstance(payload, dict) else payload
        raise MediaStorageError(f"media upload api failed: {message}")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise MediaStorageError("media upload response data is invalid")

    bucket = str(data.get("bucket") or "").strip()
    object_name = str(
        data.get("path") or data.get("object_name") or ""
    ).strip()
    if not bucket or not object_name:
        raise MediaStorageError("media upload response missing bucket or path")

    return {
        "media_upload_status": "success",
        "media_minio_bucket": bucket,
        "media_minio_path": object_name,
        "media_mime_type": str(data.get("mime_type") or resolved_mime),
        "media_size_bytes": int(data.get("size") or size_bytes),
        "media_kind": media_kind,
        "media_sha256": digest,
        "object_created": bool(data.get("object_created")),
        "object_existed": bool(data.get("object_existed")),
    }


def _post_media_delete(
    api_url: str,
    headers: Dict[str, str],
    document_id: str,
    bucket: str,
    object_name: str,
    source_type: str,
    source_ref: str,
) -> requests.Response:
    response = requests.post(
        api_url,
        headers=headers,
        json={
            "document_id": document_id,
            "bucket": bucket,
            "object_name": object_name,
            "source_type": source_type,
            "source_ref": source_ref,
        },
        timeout=max(1, int(config.PPT_MEDIA_AV_STORAGE_TIMEOUT)),
    )
    response.raise_for_status()
    return response


def rollback_uploaded_media(
    upload_meta: Dict[str, Any],
    *,
    document_id: str,
    source_type: str,
    source_ref: str,
) -> bool:
    """只回滚本次新建的媒体对象。"""
    if not isinstance(upload_meta, dict):
        return False
    if upload_meta.get("media_upload_status") != "success":
        return False
    if upload_meta.get("object_created") is not True:
        return False

    bucket = str(upload_meta.get("media_minio_bucket") or "").strip()
    object_name = str(upload_meta.get("media_minio_path") or "").strip()
    if not bucket or not object_name:
        raise MediaDeleteError("media rollback missing bucket/object_name")

    api_url = str(
        config.PPT_MEDIA_AV_STORAGE_DELETE_API_URL or ""
    ).strip()
    if not api_url:
        raise MediaDeleteError("PPT_MEDIA_AV_STORAGE_DELETE_API_URL is empty")

    headers = _build_headers()
    response = retry.call_with_retry(
        partial(
            _post_media_delete,
            api_url,
            headers,
            document_id,
            bucket,
            object_name,
            source_type,
            source_ref,
        ),
        stage="media_rollback_delete",
        max_attempts=config.PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS,
        delay_seconds=config.PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS,
        should_retry=retry.is_retryable_http,
        source_type=source_type,
        source_ref=source_ref,
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise MediaDeleteError(
            f"media rollback response is not JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict) or str(payload.get("code")) != "0000":
        raise MediaDeleteError(f"media rollback failed: {payload!r}")
    return True
