"""契约层：把解析器的上传/删除契约实现成"与后端无关"的业务逻辑。

契约来源（**逐字对照** ``services/parse-service/app/core/img_service/image_uploader.py``）
-----------------------------------------------------------------------------------------

上传（``_post_image_upload`` L155-169）::

    POST <IMAGE_STORAGE_API_URL>
    headers: X-Internal-Token: <token>        # 仅当 IMAGE_STORAGE_AUTH_ENABLED 为真（L226-243）
    files:   {"file": (filename, data, mime_type)}
    data:    {document_id, source_type, source_ref, sha256}
    timeout: IMAGE_STORAGE_TIMEOUT

响应解读（``upload_image`` L267-344）::

    response.raise_for_status()                  # ← 非 2xx = 请求异常（4xx 不重试，见 retry.is_retryable_http）
    payload = response.json()                    # ← 必须是 JSON
    payload["code"] == "0000"                    # ← 否则算业务失败 api_failed:<msg>
    data = payload["data"]                       # ← 必须是 dict
    bucket = data["bucket"]                      # ← 必填
    path   = data["path"] or data["object_name"] # ← 必填（二者任一）
    sha256 / size / mime_type                    # ← 可选，缺了用客户端本地的值
    object_created / object_existed              # ← 可选，**仅用于回滚判断**（L334-338）

删除（``_post_image_delete`` L379-402 / ``_decode_delete_response`` L405-428）::

    POST <IMAGE_STORAGE_DELETE_API_URL>
    headers: X-Internal-Token: <token>
    json:    {document_id, bucket, object_name, source_type, source_ref}
    → response.raise_for_status(); payload["code"] == "0000" 才算成功

回滚语义（``rollback_uploaded_image`` L516-550）: 只有
``image_upload_status == "success"`` 且 ``image_object_created is True`` 才删 —— 所以
**去重命中时必须报 ``object_created=false``**，否则会误删别的文档正在用的对象。

``image_upload_status`` 的取值域（客户端侧，L95-125 / L202 / L295-344）
-----------------------------------------------------------------------
======================  ==========================================================
取值                     出现的场景
======================  ==========================================================
``success``              上传成功（客户端在 L325 自己写死）
``failed``               任何失败（缺 document_id / 空体 / 过大 / 非 JSON / 结构异常 /
                         ``api_failed:<msg>`` / 缺 bucket 或 path ...）
``disabled``             ``IMAGE_STORAGE_ENABLED=false`` 时的正常跳过（客户端本地态）
======================  ==========================================================

本服务**只会**返回 ``success`` 或 ``failed``（``disabled`` 是纯客户端态，不经过网络）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from .backends import BackendProvider
from .errors import (
    StorageBackendError,
    StorageConfigError,
    StorageKeyError,
    StorageObjectNotFound,
)
from .keys import render_key, safe_suffix
from .settings import PURPOSE_DOCUMENT, PURPOSE_IMAGE, Settings, resolve_purpose

__all__ = [
    "ApiResult",
    "DownloadResult",
    "StorageService",
    "UPLOAD_STATUS_VALUES",
]

UPLOAD_STATUS_VALUES = ("success", "failed", "disabled")

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ApiResult:
    """HTTP 状态 + JSON 响应体（与具体 HTTP 框架解耦，便于直接断言）。"""

    status: int
    payload: dict[str, Any]

    @property
    def code(self) -> str:
        return str(self.payload.get("code", ""))


@dataclass(frozen=True)
class DownloadResult:
    """下载成功的结果：响应头元信息 + **还没读完**的对象流。

    HTTP 层拿到它之后负责 ``stream.iter_chunks()`` → 写 socket → ``close()``。
    这个类型不是 ``ApiResult``，所以不会有人误以为它是 JSON。
    """

    status: int
    key: str
    bucket: str
    content_type: str
    size: int
    etag: str
    backend: str
    stream: Any


class StorageService:
    """把"上传/删除"两个契约动作翻译成后端调用。"""

    def __init__(
        self,
        settings: Settings,
        provider: BackendProvider | None = None,
    ) -> None:
        self.settings = settings
        self.provider = provider if provider is not None else BackendProvider(settings)

    # ------------------------------------------------------------------ #
    # 鉴权
    # ------------------------------------------------------------------ #
    def check_auth(self, token: str | None) -> ApiResult | None:
        """令牌不符时返回 401 的失败结果；通过则返回 ``None``。

        为什么是 **401（HTTP 状态）**而不是"200 + 业务错误体"：
        解析器 ``_post_image_upload`` 里先 ``response.raise_for_status()``（L169），
        再由 ``retry.is_retryable_http`` 判定 —— 401/403 属于 4xx，**不重试**，
        立刻冒泡成 ``ImageUploadError``（硬失败）。这正是"配置错了要响亮失败"的
        期望形态；返回 200+code!=0000 反而会被降级成 metadata 里的一条失败记录。
        响应体仍然给 JSON 业务错误体，便于人看日志定位。
        """
        if not self.settings.auth_enabled:
            return None
        expected = self.settings.internal_token.strip()
        provided = (token or "").strip()
        if provided and provided == expected:
            return None
        reason = "缺少 X-Internal-Token 请求头" if not provided else "X-Internal-Token 与配置不匹配"
        return self._failure(
            401,
            "401",
            f"{reason}（请让解析器与本服务的令牌一致："
            "STORAGE_INTERNAL_TOKEN / INTERNAL_IMAGE_UPLOAD_TOKEN）",
        )

    # ------------------------------------------------------------------ #
    # 上传
    # ------------------------------------------------------------------ #
    def upload(
        self,
        *,
        data: bytes,
        filename: str,
        content_type: str,
        document_id: str,
        source_type: str = "",
        source_ref: str = "",
        sha256: str = "",
        token: str | None = None,
        page: int | None = None,
        bbox: list[float] | None = None,
        purpose: str | None = None,
    ) -> ApiResult:
        """实现 ``POST {upload_path}`` 的完整语义（multipart 解析在 server.py）。

        ``purpose`` 是**可选**字段，取值见 ``settings.ALLOWED_PURPOSES``：

        * ``None``（字段没传）/ ``""`` / ``"image"`` → ``STORAGE_KEY_TEMPLATE``
          （``images/...``）。**这条路与加 purpose 之前逐字节等价**：键、响应形状、
          去重判定、状态码都不变（响应里也不会多出 ``purpose`` 字段）；
        * ``"document"`` → ``STORAGE_DOCUMENT_KEY_TEMPLATE``（``documents/...``），
          并在成功响应里回显 ``purpose``，方便调用方核对落到了哪套键模板；
        * 其它取值 → ``400 invalid_purpose``（不给默认值兜底，避免"写错了前缀还不知道"）。
        """
        denied = self.check_auth(token)
        if denied is not None:
            return denied

        # 字段缺失（None）与空串等价，都是"老行为"；未知取值才报错。
        # 注意 explicit 用的是**去空白后非空**：``purpose=``（表单里给了空值）也算"没传"，
        # 这样"不传 purpose → 响应里没有 purpose 键"这条保证不会被一个空字段破坏。
        explicit = bool(str(purpose or "").strip())
        resolved_purpose = resolve_purpose(purpose)
        if resolved_purpose is None:
            return self._failure(
                400,
                "invalid_purpose",
                f"purpose={str(purpose)!r} 不受支持；可选："
                f"{PURPOSE_IMAGE}（默认，图片键模板）、{PURPOSE_DOCUMENT}（文档键模板）",
            )

        document_id = str(document_id or "").strip()
        if not document_id:
            return self._failure(400, "missing_document_id", "缺少 document_id")
        if not data:
            return self._failure(400, "empty_image_payload", "file 字段为空")

        max_bytes = int(self.settings.max_upload_bytes)
        if max_bytes > 0 and len(data) > max_bytes:
            return self._failure(
                413,
                "image_too_large",
                f"image_too_large:{len(data)}>{max_bytes}",
            )

        digest = hashlib.sha256(data).hexdigest()
        declared = str(sha256 or "").strip().lower()
        if declared:
            if not _HEX64.match(declared):
                return self._failure(
                    400, "invalid_sha256", f"sha256={declared!r} 不是 64 位十六进制摘要"
                )
            if declared != digest:
                return self._failure(
                    400,
                    "sha256_mismatch",
                    f"声明的 sha256={declared} 与实际内容 {digest} 不一致（传输损坏？）",
                )

        resolved_content_type = (
            str(content_type or "").strip().lower() or "application/octet-stream"
        )
        suffix = safe_suffix(filename, resolved_content_type)

        try:
            key = render_key(
                self.settings.template_for_purpose(resolved_purpose),
                document_id=document_id,
                sha256=digest,
                suffix=suffix,
                filename=filename,
                source_type=source_type,
            )
        except StorageKeyError as ex:
            return self._failure(400, "invalid_object_key", str(ex))

        try:
            backend = self.provider.get()
        except StorageConfigError as ex:
            return self._failure(503, "storage_config_error", str(ex))

        try:
            result = backend.put(
                key,
                data,
                resolved_content_type,
                sha256=digest,
                dedup=bool(self.settings.dedup),
            )
        except StorageKeyError as ex:
            return self._failure(400, "invalid_object_key", str(ex))
        except StorageBackendError as ex:
            return self._failure(
                500,
                "storage_write_failed",
                f"写入 {backend.name} 失败：{ex}",
            )
        except Exception as ex:  # noqa: BLE001 - 兜底：任何后端异常都要变成可读响应
            return self._failure(
                500,
                "storage_internal_error",
                f"写入 {backend.name} 内部异常：{type(ex).__name__}: {ex}",
            )

        return self._success(
            result,
            page=page,
            bbox=bbox,
            # 只有**显式传了** purpose 才回显：不传 purpose 的响应与老版本逐字节一致。
            purpose=resolved_purpose if explicit else None,
        )

    # ------------------------------------------------------------------ #
    # 删除（回滚）
    # ------------------------------------------------------------------ #
    def delete(
        self,
        *,
        document_id: str,
        bucket: str = "",
        object_name: str = "",
        source_type: str = "",
        source_ref: str = "",
        token: str | None = None,
    ) -> ApiResult:
        """实现 ``POST {delete_path}`` 的完整语义（请求体是 JSON，不是 multipart）。"""
        denied = self.check_auth(token)
        if denied is not None:
            return denied

        document_id = str(document_id or "").strip()
        object_name = str(object_name or "").strip()
        bucket = str(bucket or "").strip()
        if not document_id:
            return self._failure(400, "missing_document_id", "缺少 document_id")
        if not object_name:
            return self._failure(400, "missing_object_name", "缺少 object_name（image_minio_path）")

        try:
            backend = self.provider.get()
        except StorageConfigError as ex:
            return self._failure(503, "storage_config_error", str(ex))

        if bucket and bucket != backend.bucket:
            # 上传时用的是另一个后端的桶名（例如上传走 local、删除时已切成 minio）：
            # **不能**拿错误的桶名去删，宁可响亮失败，也不能删错对象。
            return self._failure(
                409,
                "bucket_mismatch",
                f"请求的 bucket={bucket!r} 与当前后端逻辑桶名 {backend.bucket!r} 不一致；"
                "可能上传与回滚之间切换了 STORAGE_BACKEND，请人工确认后再删",
            )

        try:
            result = backend.delete(object_name)
        except StorageKeyError as ex:
            return self._failure(400, "invalid_object_name", str(ex))
        except StorageBackendError as ex:
            return self._failure(500, "storage_delete_failed", f"删除 {backend.name} 失败：{ex}")
        except Exception as ex:  # noqa: BLE001
            return self._failure(
                500,
                "storage_internal_error",
                f"删除 {backend.name} 内部异常：{type(ex).__name__}: {ex}",
            )

        payload = {
            "code": "0000",
            "msg": "success",
            "data": {
                "bucket": backend.bucket,
                "object_name": result.key,
                "path": result.key,
                "deleted": bool(result.deleted),
                "existed": bool(result.existed),
                "storage_backend": backend.name,
                "document_id": document_id,
                "source_type": source_type,
                "source_ref": source_ref,
            },
            # 删除接口没有 image_upload_status 语义；这里只保留"键存在"的说明字段
            "object_existed": bool(result.existed),
            "object_created": False,
        }
        # 对象本来就不存在也算成功（幂等）：解析器的重试逻辑对**所有**失败都重试
        # （``_is_retryable_delete_exception`` 恒为 True），把"已经没了"报成失败只会
        # 让回滚反复重试并最终抛 ImageDeleteError，掩盖真正的问题。
        return ApiResult(200, payload)

    # ------------------------------------------------------------------ #
    # 下载（GET /v1/internal/objects/download）
    # ------------------------------------------------------------------ #
    def download(
        self,
        *,
        key: str,
        bucket: str = "",
        token: str | None = None,
    ) -> ApiResult | DownloadResult:
        """按对象键读回原始字节（**流式**）。

        返回 ``DownloadResult``（成功）或 ``ApiResult``（失败，JSON 错误体）。
        HTTP 层按类型分派：前者写二进制 + ``Content-Length``，后者写 JSON。

        失败面与上传/删除同一套：401 令牌、400 键非法/缺失、404 对象不存在、
        409 桶不一致、500 后端失败、503 配置不可用。**404 是新增语义** ——
        上传/删除都不区分"对象不存在"（删除是幂等的），下载必须区分。
        """
        denied = self.check_auth(token)
        if denied is not None:
            return denied

        key = str(key or "").strip()
        bucket = str(bucket or "").strip()
        if not key:
            return self._failure(
                400,
                "missing_object_name",
                "缺少 key（对象键；也接受 object_name / path 作别名）",
            )

        try:
            backend = self.provider.get()
        except StorageConfigError as ex:
            return self._failure(503, "storage_config_error", str(ex))

        if bucket and bucket != backend.bucket:
            # 与删除接口同一条理由：拿错的桶去读，读到的可能是别的对象。
            return self._failure(
                409,
                "bucket_mismatch",
                f"请求的 bucket={bucket!r} 与当前后端逻辑桶名 {backend.bucket!r} 不一致；"
                "可能写入与读取之间切换了 STORAGE_BACKEND，请人工确认后再读",
            )

        try:
            stream = backend.open_object(key)
        except StorageKeyError as ex:
            return self._failure(400, "invalid_object_name", str(ex))
        except StorageObjectNotFound as ex:
            return self._failure(404, "not_found", str(ex))
        except StorageBackendError as ex:
            return self._failure(500, "storage_read_failed", f"读取 {backend.name} 失败：{ex}")
        except Exception as ex:  # noqa: BLE001
            return self._failure(
                500,
                "storage_internal_error",
                f"读取 {backend.name} 内部异常：{type(ex).__name__}: {ex}",
            )

        return DownloadResult(
            status=200,
            key=stream.key,
            bucket=backend.bucket,
            content_type=stream.content_type,
            size=int(stream.size),
            etag=str(stream.etag or ""),
            backend=backend.name,
            stream=stream,
        )

    # ------------------------------------------------------------------ #
    # 响应构造
    # ------------------------------------------------------------------ #
    def _success(
        self,
        result: Any,
        *,
        page: int | None,
        bbox: list[float] | None,
        purpose: str | None = None,
    ) -> ApiResult:
        """成功响应：``code/msg/data`` 信封 + 契约白名单字段的**扁平镜像**。

        为什么两套：解析器实际读的是 ``payload["data"]`` 里的字段（L302-338），而
        元素 metadata 用的键名是 ``image_upload_status`` / ``image_minio_bucket`` /
        ``image_minio_path`` / ``image_upload_error``（``_PUBLIC_IMAGE_UPLOAD_KEYS``
        L58-65）。这里把两组都给出，任何一侧按自己的读法都能拿到值；
        ``page`` / ``bbox`` 只能**回显**客户端随表单传来的值（上传请求里本来没有它们，
        客户端是在本地补进 metadata 的 —— 所以不给伪造的默认值）。
        """
        data: dict[str, Any] = {
            "bucket": result.bucket,
            "path": result.key,
            "object_name": result.key,
            "sha256": result.sha256,
            "size": int(result.size),
            "mime_type": result.content_type,
            "object_created": bool(result.created),
            "object_existed": bool(result.existed),
            "storage_backend": result.backend,
            "etag": result.etag,
            "url": result.url,
        }
        payload: dict[str, Any] = {
            "code": "0000",
            "msg": "success",
            "data": data,
            "image_upload_status": "success",
            "image_minio_bucket": result.bucket,
            "image_minio_path": result.key,
            "image_upload_error": None,
            "object_created": bool(result.created),
            "object_existed": bool(result.existed),
            "storage_backend": result.backend,
            "url": result.url,
        }
        if page is not None:
            payload["page"] = int(page)
            data["page"] = int(page)
        if bbox:
            payload["bbox"] = [float(v) for v in bbox]
            data["bbox"] = [float(v) for v in bbox]
        if purpose is not None:
            # 只有显式传 purpose 的调用才带这个键，老路径的响应体一个字节都不变。
            payload["purpose"] = purpose
            data["purpose"] = purpose
        return ApiResult(200, payload)

    def _failure(self, status: int, code: str, message: str) -> ApiResult:
        """失败响应：HTTP 状态表达"能不能重试"，body 给出可读原因。"""
        return ApiResult(
            status,
            {
                "code": code,
                "msg": message,
                "data": None,
                "image_upload_status": "failed",
                "image_minio_bucket": None,
                "image_minio_path": None,
                "image_upload_error": message,
                "object_created": False,
                "object_existed": False,
            },
        )

    # ------------------------------------------------------------------ #
    # 自描述
    # ------------------------------------------------------------------ #
    def health(self) -> dict[str, Any]:
        """``/health`` 的响应体：配置 + 后端可用性（只暴露"密钥是否已配"）。"""
        detail = self.provider.describe()
        return {
            "status": "ok" if detail.get("available", False) else "degraded",
            "service": "storage-service",
            "settings": self.settings.describe(),
            "backend": detail,
            "endpoints": {
                "upload": self.settings.upload_path,
                "delete": self.settings.delete_path,
                "download": self.settings.download_path,
            },
            "contract_source": (
                "services/parse-service/app/core/img_service/image_uploader.py"
            ),
        }

    def describe_key(self, document_id: str, sha256: str, *, filename: str = "",
                     content_type: str = "", source_type: str = "",
                     purpose: str = "") -> str:
        """给 ``/health``/调试用：算一下某个输入会落到哪个键（不产生副作用）。

        ``purpose="document"`` 时用文档键模板，其余用图片键模板。
        """
        suffix = safe_suffix(filename, content_type)
        return render_key(
            self.settings.template_for_purpose(
                PURPOSE_DOCUMENT if purpose == PURPOSE_DOCUMENT else PURPOSE_IMAGE
            ),
            document_id=document_id,
            sha256=sha256,
            suffix=suffix,
            filename=filename,
            source_type=source_type,
        )
