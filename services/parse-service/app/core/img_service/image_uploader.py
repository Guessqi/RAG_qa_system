
from __future__ import annotations

import hashlib
import logging
import mimetypes
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Dict, List, Optional
from app.core.img_service import retry
from functools import partial

import requests

from app.core.heartbeat import begin_external_wait, end_external_wait
from app.core.img_service.image_call_gate import serialize_image_call
from app.core.utils import config

"""图片上传到 reemoon-ai-sys MinIO 的客户端。

这里不在 unstructured_parser 内直接依赖 MinIO SDK。
解析器通过 HTTP 调用 reemoon-ai-sys 的内部接口，
由主服务内部调用 get_minio_client().upload_file(...) 完成存储。
"""

logger = logging.getLogger(__name__)

_UPLOAD_DOCUMENT_ID: ContextVar[str] = ContextVar(
    "image_upload_document_id",
    default="",
)

_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tif",
}

class ImageUploadError(RuntimeError):
    """图片上传失败，当前文档不能生成成功结果。"""


class ImageDeleteError(RuntimeError, requests.exceptions.RequestException):
    """图片回滚删除失败；删除接口重试耗尽后抛出。"""


def _is_retryable_delete_exception(_ex: BaseException) -> bool:
    """回滚删除对所有失败都重试；包括 HTTP 状态与业务错误码。"""
    return True


# 只允许这些上传结果进入元素 metadata / 主服务白名单；
# object_existed / object_created 等字段仅用于解析器内部回滚判断。
_PUBLIC_IMAGE_UPLOAD_KEYS = (
    "image_upload_status",
    "image_minio_bucket",
    "image_minio_path",
    "image_upload_error",
    "page",
    "bbox",
)


def public_image_upload_meta(upload_meta: Dict[str, Any]) -> Dict[str, Any]:
    """过滤出可以写入元素 metadata 的公开上传字段。"""
    if not isinstance(upload_meta, dict):
        return {}
    return {
        key: upload_meta[key]
        for key in _PUBLIC_IMAGE_UPLOAD_KEYS
        if key in upload_meta
    }



def set_upload_context(document_id: Optional[str]) -> Token:
    """为当前请求设置 document_id。"""
    return _UPLOAD_DOCUMENT_ID.set(str(document_id or "").strip())


def reset_upload_context(token: Token) -> None:
    """恢复请求上下文，避免线程/协程之间串值。"""
    _UPLOAD_DOCUMENT_ID.reset(token)


def get_upload_document_id() -> str:
    """读取当前请求的 document_id，供主线程创建图片队列时使用。"""
    return _UPLOAD_DOCUMENT_ID.get() or ""


def _empty_result(status: str, error: Optional[str]) -> Dict[str, Any]:
    log_method = logger.info if status == "disabled" else logger.warning
    log_method("图片上传未完成: status=%s, error=%s", status, error)
    return {
        "image_upload_status": status,
        "image_upload_error": error,
    }

def _failed_upload_result(
    error: str,
    source_type: str,
    source_ref: str,
) -> Dict[str, Any]:
    """登记一次上传失败。

    严格模式下直接抛错；非严格模式才返回 metadata 失败结果。
    """
    retry.record_failure(
        "upload",
        RuntimeError(error),
        source_type=source_type,
        source_ref=source_ref,
    )

    if config.IMAGE_UPLOAD_FAIL_FAST:
        raise ImageUploadError(
            f"图片上传失败: source_type={source_type}, "
            f"source_ref={source_ref}, error={error}"
        )

    return _empty_result("failed", error)

def _safe_suffix(filename: str, mime_type: Optional[str]) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix:
        return suffix
    return _MIME_TO_EXT.get((mime_type or "").lower(), ".bin")

@serialize_image_call("upload")
def _post_image_upload(
    api_url: str,
    headers: Dict[str, str],
    filename: str,
    data: bytes,
    mime_type: str,
    document_id: str,
    source_type: str,
    source_ref: str,
    digest: str,
) -> requests.Response:
    """单次图片上传 HTTP 请求。重试由 retry.call_with_retry 负责。"""
    begin_external_wait(
        "image_upload",
        min(
            float(config.HEARTBEAT_LEASE_MAX_SECONDS),
            float(config.IMAGE_STORAGE_TIMEOUT + 10),
        ),
        reason=source_type,
    )
    try:
        response = requests.post(
            api_url,
            headers=headers,
            files={
                "file": (filename, data, mime_type),
            },
            data={
                "document_id": document_id,
                "source_type": source_type,
                "source_ref": source_ref,
                "sha256": digest,
            },
            timeout=int(config.IMAGE_STORAGE_TIMEOUT),
        )
        response.raise_for_status()
        result = response
    except Exception as ex:
        end_external_wait("image_upload", success=False, error=str(ex))
        raise
    end_external_wait("image_upload", success=True)
    return result

def upload_image(
    data: bytes,
    mime_type: Optional[str],
    filename: str,
    source_type: str,
    source_ref: str,
    document_id: Optional[str] = None,
    page: Optional[int] = None,
    bbox: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """上传图片字节，始终返回可写入 metadata 的字典。

    失败时默认不抛异常，避免图片上传问题把 OCR/VLM 解析结果整体丢掉。
    失败原因会写入 image_upload_error。
    """
    document_id = (document_id or _UPLOAD_DOCUMENT_ID.get() or "").strip()
    source_ref = str(source_ref or "")

    if not config.IMAGE_STORAGE_ENABLED:
        if config.STRICT_MEDIA_REQUIRED:
            return _failed_upload_result(
                "image_storage_disabled",
                source_type,
                source_ref,
            )
        return _empty_result("disabled", "image_storage_disabled")

    if not document_id:
        return _failed_upload_result("missing_document_id", source_type, source_ref)

    if not data:
        return _failed_upload_result("empty_image_payload", source_type, source_ref)

    max_bytes = int(config.IMAGE_STORAGE_MAX_BYTES)
    if max_bytes > 0 and len(data) > max_bytes:
        return _failed_upload_result(
            f"image_too_large:{len(data)}>{max_bytes}",
            source_type,
            source_ref,
        )

    api_url = (config.IMAGE_STORAGE_API_URL or "").strip()
    if not api_url:
        return _failed_upload_result(
            "image_storage_api_url_empty",
            source_type,
            source_ref,
        )

    token = (config.INTERNAL_IMAGE_UPLOAD_TOKEN or "").strip()
    if config.IMAGE_STORAGE_AUTH_ENABLED and not token:
        return _failed_upload_result(
            "internal_upload_token_empty",
            source_type,
            source_ref,
        )

    mime_type = (mime_type or "").strip().lower()
    if not mime_type:
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    filename = Path(filename or f"image{_safe_suffix('', mime_type)}").name
    digest = hashlib.sha256(data).hexdigest()

    headers = {}
    if config.IMAGE_STORAGE_AUTH_ENABLED and token:
        headers["X-Internal-Token"] = token

    try:
        response = retry.call_with_retry(
            partial(
                _post_image_upload,
                api_url,
                headers,
                filename,
                data,
                mime_type,
                document_id,
                source_type,
                source_ref,
                digest,
            ),
            stage="upload",
            max_attempts=config.IMAGE_STORAGE_MAX_ATTEMPTS,
            delay_seconds=config.IMAGE_STORAGE_RETRY_DELAY_SECONDS,
            backoff=config.IMAGE_STORAGE_RETRY_BACKOFF,
            should_retry=retry.is_retryable_http,
            source_type=source_type,
            source_ref=source_ref,
        )
    except requests.exceptions.RequestException as ex:
        raise ImageUploadError(
            f"图片上传请求失败: source_type={source_type}, "
            f"source_ref={source_ref}, error={ex}"
        ) from ex

    try:
        payload = response.json()
    except ValueError as ex:
        logger.warning("图片上传接口返回非 JSON: %s", ex)
        return _failed_upload_result(
            f"invalid_json:{ex}",
            source_type,
            source_ref,
        )

    if not isinstance(payload, dict):
        logger.warning(
            "图片上传接口返回类型异常: type=%s, payload=%r",
            type(payload).__name__,
            payload,
        )
        return _failed_upload_result(
            "invalid_response_shape",
            source_type,
            source_ref,
        )

    if str(payload.get("code")) != "0000":
        return _failed_upload_result(
            f"api_failed:{payload.get('msg') or payload}",
            source_type,
            source_ref,
        )

    data_payload = payload.get("data")
    if not isinstance(data_payload, dict):
        logger.warning(
            "图片上传接口 data 字段异常: type=%s, data=%r",
            type(data_payload).__name__,
            data_payload,
        )
        return _failed_upload_result(
            "invalid_data_shape",
            source_type,
            source_ref,
        )

    bucket = data_payload.get("bucket")
    object_path = data_payload.get("path") or data_payload.get("object_name")
    if not bucket or not object_path:
        return _failed_upload_result(
            "invalid_data_fields:missing_bucket_or_path",
            source_type,
            source_ref,
        )

    result = {
        "image_upload_status": "success",
        "image_minio_bucket": bucket,
        "image_minio_path": object_path,
        "image_sha256": str(data_payload.get("sha256") or digest),
        "image_size_bytes": int(data_payload.get("size") or len(data)),
        "image_mime_type": str(
            data_payload.get("mime_type") or mime_type
        ).lower(),
    }
    # 内部回滚字段：旧版主服务不返回时保持未知，宁可不删也不能误删历史对象。
    if "object_created" in data_payload:
        result["image_object_created"] = bool(data_payload.get("object_created"))
    if "object_existed" in data_payload:
        result["image_object_existed"] = bool(data_payload.get("object_existed"))
    if page is not None:
        result["page"] = page
    if bbox:
        result["bbox"] = bbox

    return result


def upload_local_image(
    image_path: str,
    source_type: str,
    source_ref: str,
    mime_type: Optional[str] = None,
    filename: Optional[str] = None,
    page: Optional[int] = None,
    bbox: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """上传本地图片文件。仅用于 PDF 页内裁剪图，不用于页级整页渲染图。"""
    path = Path(image_path)
    try:
        data = path.read_bytes()
    except OSError as ex:
        return _failed_upload_result(
            f"local_image_read_failed:{ex}",
            source_type,
            source_ref,
        )

    guessed_mime = mime_type or mimetypes.guess_type(path.name)[0]
    return upload_image(
        data=data,
        mime_type=guessed_mime,
        filename=filename or path.name,
        source_type=source_type,
        source_ref=source_ref,
        page=page,
        bbox=bbox,
    )


def _post_image_delete(
    api_url: str,
    headers: Dict[str, str],
    document_id: str,
    bucket: str,
    object_name: str,
    source_type: str,
    source_ref: str,
) -> requests.Response:
    """单次回滚删除 HTTP 请求。重试由 retry.call_with_retry 负责。"""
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
        timeout=int(config.IMAGE_STORAGE_TIMEOUT),
    )
    response.raise_for_status()
    return response


def _decode_delete_response(
    response: requests.Response,
    *,
    object_name: str,
) -> None:
    """校验删除接口的业务响应；非 0000 转成可重试异常。"""
    try:
        payload = response.json()
    except ValueError as ex:
        raise ImageDeleteError(
            f"图片回滚删除接口返回非 JSON: object_name={object_name}, error={ex}"
        ) from ex

    if not isinstance(payload, dict):
        raise ImageDeleteError(
            f"图片回滚删除接口响应结构异常: object_name={object_name}, "
            f"payload={payload!r}"
        )

    if str(payload.get("code")) != "0000":
        raise ImageDeleteError(
            f"图片回滚删除接口失败: object_name={object_name}, "
            f"msg={payload.get('msg') or payload}"
        )


def _post_image_delete_checked(
    api_url: str,
    headers: Dict[str, str],
    document_id: str,
    bucket: str,
    object_name: str,
    source_type: str,
    source_ref: str,
) -> None:
    """单次回滚删除任务：发请求并校验业务响应。"""
    response = _post_image_delete(
        api_url,
        headers,
        document_id,
        bucket,
        object_name,
        source_type,
        source_ref,
    )
    _decode_delete_response(response, object_name=object_name)


def delete_image(
    *,
    bucket: str,
    object_name: str,
    document_id: Optional[str] = None,
    source_type: str = "image",
    source_ref: str = "",
) -> None:
    """调用主服务内部接口删除本次新上传的图片对象。"""
    document_id = (document_id or _UPLOAD_DOCUMENT_ID.get() or "").strip()
    object_name = str(object_name or "").strip()
    bucket = str(bucket or "").strip()
    source_ref = str(source_ref or "")

    if not document_id:
        raise ImageDeleteError("图片回滚删除缺少 document_id")
    if not object_name:
        raise ImageDeleteError("图片回滚删除缺少 object_name")

    api_url = (config.IMAGE_STORAGE_DELETE_API_URL or "").strip()
    if not api_url:
        raise ImageDeleteError("图片回滚删除接口地址为空")

    token = (config.INTERNAL_IMAGE_UPLOAD_TOKEN or "").strip()
    if config.IMAGE_STORAGE_AUTH_ENABLED and not token:
        raise ImageDeleteError("图片回滚删除缺少内部接口令牌")

    headers = {}
    if config.IMAGE_STORAGE_AUTH_ENABLED and token:
        headers["X-Internal-Token"] = token

    try:
        retry.call_with_retry(
            partial(
                _post_image_delete_checked,
                api_url,
                headers,
                document_id,
                bucket,
                object_name,
                source_type,
                source_ref,
            ),
            stage="rollback_delete",
            max_attempts=config.IMAGE_STORAGE_DELETE_MAX_ATTEMPTS,
            delay_seconds=config.IMAGE_STORAGE_DELETE_RETRY_DELAY_SECONDS,
            backoff=config.IMAGE_STORAGE_DELETE_RETRY_BACKOFF,
            should_retry=_is_retryable_delete_exception,
            source_type=source_type,
            source_ref=source_ref,
        )
    except ImageDeleteError:
        raise
    except requests.exceptions.RequestException as ex:
        raise ImageDeleteError(
            f"图片回滚删除请求失败: object_name={object_name}, error={ex}"
        ) from ex
    except Exception as ex:
        raise ImageDeleteError(
            f"图片回滚删除异常: object_name={object_name}, error={ex}"
        ) from ex


def rollback_uploaded_image(
    upload_meta: Dict[str, Any],
    *,
    document_id: Optional[str] = None,
    source_type: str = "image",
    source_ref: str = "",
) -> bool:
    """按本次上传归属回滚对象；返回是否真正发起了删除。

    只删除本次新建的对象：旧版主服务未返回 object_created 时按未知处理，
    宁可保留对象，也不能误删历史已有图片。
    """
    if not isinstance(upload_meta, dict):
        return False
    if upload_meta.get("image_upload_status") != "success":
        return False
    if upload_meta.get("image_object_created") is not True:
        return False

    bucket = str(upload_meta.get("image_minio_bucket") or "")
    object_name = str(upload_meta.get("image_minio_path") or "")
    if not bucket or not object_name:
        raise ImageDeleteError(
            "图片回滚删除缺少 bucket/object_name: "
            f"bucket={bucket!r}, object_name={object_name!r}"
        )

    delete_image(
        bucket=bucket,
        object_name=object_name,
        document_id=document_id,
        source_type=source_type,
        source_ref=source_ref,
    )
    return True


def attach_upload_result(
    items: List[Dict[str, Any]],
    upload_meta: Dict[str, Any],
) -> Dict[str, Any]:
    """把一次图片上传结果合并到所有相关图片元素 metadata。"""
    for item in items or []:
        item.setdefault("metadata", {}).update(upload_meta)
    return upload_meta
