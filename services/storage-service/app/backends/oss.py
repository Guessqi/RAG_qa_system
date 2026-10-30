"""阿里云 OSS 后端：**stdlib 自签 OSS 签名**（默认），或复用 S3（SigV4）实现。

两种模式
--------
* ``STORAGE_OSS_S3_COMPATIBLE=false``（默认）—— **OSS 原生签名**：

      Authorization = "OSS " + accessKeyId + ":" + base64(HMAC-SHA1(secret, StringToSign))
      StringToSign  = VERB\\nContent-MD5\\nContent-Type\\nDate\\n
                      CanonicalizedOSSHeaders + CanonicalizedResource

  ``CanonicalizedOSSHeaders`` = 所有 ``x-oss-*`` 头（小写、按名排序）拼 ``name:value\\n``；
  ``CanonicalizedResource`` = ``/<bucket>/<object_key>``（可带子资源，本服务不用）。

* ``STORAGE_OSS_S3_COMPATIBLE=true`` —— 端点走 S3 协议（例如
  ``s3.oss-cn-hangzhou.aliyuncs.com`` 或自建网关），直接**复用 minio 的 SigV4 实现**，
  避免两套签名代码各自漂移。

为什么不用 oss2：本机装不了 pip 包（沙箱），而 PUT/HEAD/DELETE 三个动词 + 一个
HMAC-SHA1 用标准库就够；``authorization`` 是可复算的纯函数，``tests/selfcheck.py``
用**独立实现**（照官方 StringToSign 公式重写一遍）交叉验证。
"""

from __future__ import annotations

import base64
import dataclasses
import email.utils
import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping

from ..errors import StorageBackendError, StorageConfigError, StorageObjectNotFound
from ..keys import normalize_key
from ..settings import Settings
from .base import (
    DeleteResult,
    HttpResponse,
    HttpResponseStream,
    ObjectStat,
    ObjectStream,
    PutResult,
    StorageBackend,
    http_open,
    http_request,
)
from .minio import S3Backend, parse_endpoint

__all__ = [
    "OssBackend",
    "OssS3Backend",
    "OssSignatureResult",
    "build_oss_backend",
    "oss_authorization",
    "oss_canonicalized_headers",
    "oss_canonicalized_resource",
    "oss_sign",
    "oss_string_to_sign",
]

_CODE_RE = re.compile(r"<Code>([^<]+)</Code>")
_MESSAGE_RE = re.compile(r"<Message>([^<]*)</Message>")


# --------------------------------------------------------------------------- #
# OSS 签名：纯函数
# --------------------------------------------------------------------------- #
def oss_canonicalized_headers(headers: Mapping[str, str]) -> str:
    """``x-oss-*`` 头的小写排序拼接（值做首尾去空白）。"""
    items = [
        (str(name).lower().strip(), str(value).strip())
        for name, value in (headers or {}).items()
        if str(name).lower().startswith("x-oss-")
    ]
    items.sort()
    return "".join(f"{name}:{value}\n" for name, value in items)


def oss_canonicalized_resource(
    bucket: str, key: str = "", *, subresources: Mapping[str, Any] | None = None
) -> str:
    """``/<bucket>/<key>``（+ 排序后的子资源）。本服务只用前两段。"""
    resource = f"/{bucket}/{key}" if key else f"/{bucket}/"
    if subresources:
        query = "&".join(
            f"{name}={subresources[name]}" if subresources[name] is not None else name
            for name in sorted(subresources)
        )
        resource = f"{resource}?{query}"
    return resource


def oss_string_to_sign(
    *,
    method: str,
    content_md5: str = "",
    content_type: str = "",
    date: str = "",
    canonicalized_oss_headers: str = "",
    canonicalized_resource: str = "",
) -> str:
    """官方 StringToSign（注意 CanonicalizedOSSHeaders 与 Resource 之间**没有**分隔符）。"""
    return (
        f"{method.upper()}\n"
        f"{content_md5}\n"
        f"{content_type}\n"
        f"{date}\n"
        f"{canonicalized_oss_headers}{canonicalized_resource}"
    )


def oss_authorization(access_key_id: str, access_key_secret: str, string_to_sign: str) -> str:
    """``OSS <ak>:<base64(hmac-sha1(secret, sts))>``。"""
    signature = hmac.new(
        str(access_key_secret).encode("utf-8"),
        str(string_to_sign).encode("utf-8"),
        hashlib.sha1,  # noqa: S324 - OSS 原生签名规定用 HMAC-SHA1
    ).digest()
    return f"OSS {access_key_id}:{base64.b64encode(signature).decode('ascii')}"


@dataclass(frozen=True)
class OssSignatureResult:
    """一次 OSS 签名的中间量（便于独立复算与排障）。"""

    authorization: str
    signature: str
    string_to_sign: str
    canonicalized_oss_headers: str
    canonicalized_resource: str
    date: str


def oss_sign(
    *,
    method: str,
    access_key_id: str,
    access_key_secret: str,
    bucket: str,
    key: str = "",
    content_md5: str = "",
    content_type: str = "",
    headers: Mapping[str, str] | None = None,
    date: str | None = None,
) -> OssSignatureResult:
    """按 OSS 原生规则签名；返回可复算的中间量。"""
    stamp = date or format_oss_date()
    canonical_headers = oss_canonicalized_headers(headers or {})
    resource = oss_canonicalized_resource(bucket, key)
    sts = oss_string_to_sign(
        method=method,
        content_md5=content_md5,
        content_type=content_type,
        date=stamp,
        canonicalized_oss_headers=canonical_headers,
        canonicalized_resource=resource,
    )
    authorization = oss_authorization(access_key_id, access_key_secret, sts)
    return OssSignatureResult(
        authorization=authorization,
        signature=authorization.split(":", 1)[1],
        string_to_sign=sts,
        canonicalized_oss_headers=canonical_headers,
        canonicalized_resource=resource,
        date=stamp,
    )


def format_oss_date(timestamp: float | None = None) -> str:
    """HTTP ``Date`` 头格式（GMT 的 RFC 1123），例如 ``Thu, 17 Nov 2005 18:49:58 GMT``。"""
    return email.utils.formatdate(
        time.time() if timestamp is None else timestamp, usegmt=True
    )


# --------------------------------------------------------------------------- #
# 原生 OSS 后端
# --------------------------------------------------------------------------- #
class OssBackend(StorageBackend):
    """OSS 原生签名后端（PUT / HEAD / DELETE）。"""

    name = "oss"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        settings.require_backend()
        self.scheme, self.host, self.port, self.base_path = parse_endpoint(
            settings.oss_endpoint, secure=settings.oss_secure
        )
        self.access_key_id = settings.oss_access_key_id
        self.access_key_secret = settings.oss_access_key_secret
        self.bucket_name = settings.oss_bucket
        self.prefix = settings.oss_prefix.strip().strip("/")
        self.timeout = float(settings.backend_timeout_s)

    # -- 元信息 -------------------------------------------------------- #
    @property
    def bucket(self) -> str:
        return self.bucket_name

    @property
    def host_header(self) -> str:
        """写进 HTTP ``Host`` 头：``<bucket>.<endpoint>``（端点已带桶名时不重复）。"""
        host = self.host
        if not host.lower().startswith(f"{self.bucket_name.lower()}."):
            host = f"{self.bucket_name}.{host}"
        default_port = 443 if self.scheme == "https" else 80
        if self.port and self.port != default_port:
            host = f"{host}:{self.port}"
        return host

    @property
    def endpoint_url(self) -> str:
        """请求基准 URL：**含桶名子域**（OSS 原生形态就是 ``bucket.endpoint``）。

        ``STORAGE_OSS_ENDPOINT`` 里若已经写了桶名（``mybucket.oss-cn-...``），
        ``host_header`` 不会再拼一次。
        """
        return f"{self.scheme}://{self.host_header}{self.base_path}"

    @property
    def raw_endpoint(self) -> str:
        """不带桶名的端点（给 ``/health`` 显示配置原貌用）。"""
        default_port = 443 if self.scheme == "https" else 80
        host = self.host
        if self.port and self.port != default_port:
            host = f"{host}:{self.port}"
        return f"{self.scheme}://{host}{self.base_path}"

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "bucket": self.bucket,
            "endpoint": self.raw_endpoint,
            "host": self.host_header,
            "prefix": self.prefix,
            "secure": self.scheme == "https",
            "signature": "OSS (hmac-sha1)",
            "access_key_id_configured": bool(self.access_key_id),
            "access_key_secret_configured": bool(self.access_key_secret),
        }

    # -- 键 ------------------------------------------------------------ #
    def object_key(self, key: str) -> str:
        normalized = normalize_key(key)
        return f"{self.prefix}/{normalized}" if self.prefix else normalized

    def object_url(self, key: str) -> str:
        return f"{self.endpoint_url}/{self.object_key(key)}"

    # -- 请求 ---------------------------------------------------------- #
    def _call(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        extra: Mapping[str, str] | None = None,
        content_md5: str = "",
        content_type: str = "",
        action: str = "",
    ) -> HttpResponse:
        path = f"/{key}"
        url = f"{self.endpoint_url}{path}"
        headers: dict[str, str] = {
            "Host": self.host_header,
            "Date": format_oss_date(),
        }
        if content_type:
            headers["Content-Type"] = content_type
        if content_md5:
            headers["Content-MD5"] = content_md5
        if extra:
            headers.update({str(k): str(v) for k, v in extra.items()})
        signed = oss_sign(
            method=method,
            access_key_id=self.access_key_id,
            access_key_secret=self.access_key_secret,
            bucket=self.bucket_name,
            key=key,
            content_md5=content_md5,
            content_type=content_type,
            headers=headers,
            date=headers["Date"],
        )
        headers["Authorization"] = signed.authorization
        response = http_request(
            method, url, headers=headers, body=body or None, timeout=self.timeout
        )
        if response.status >= 500:
            raise _oss_failure(action or method, key, response)
        return response

    # -- 能力 ---------------------------------------------------------- #
    def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        *,
        sha256: str = "",
        dedup: bool = True,
    ) -> PutResult:
        object_key = self.object_key(key)
        digest = (sha256 or "").strip().lower() or hashlib.sha256(data).hexdigest()
        content_type = content_type or "application/octet-stream"
        md5_bytes = hashlib.md5(data, usedforsecurity=False).digest()
        content_md5 = base64.b64encode(md5_bytes).decode("ascii")
        local_etag = md5_bytes.hex()

        existing = self.stat(key)
        if dedup and existing is not None and _same_content(existing, len(data), local_etag):
            return self._result(
                key, data, content_type, digest,
                created=False, existed=True, etag=existing.etag,
            )

        extra: dict[str, str] = {}
        guard = dedup and existing is None
        if guard:
            # OSS 的并发保护：x-oss-forbid-overwrite 命中已存在对象时返回 409 FileAlreadyExists
            extra["x-oss-forbid-overwrite"] = "true"
        response = self._call(
            "PUT",
            object_key,
            body=data,
            extra=extra,
            content_md5=content_md5,
            content_type=content_type,
            action="上传",
        )
        if response.status in (409, 412):
            current = self.stat(key)
            if current is None:
                raise _oss_failure("上传", object_key, response)
            return self._result(
                key, data, content_type, digest,
                created=False, existed=True, etag=current.etag,
            )
        if not response.ok:
            raise _oss_failure("上传", object_key, response)
        return self._result(
            key, data, content_type, digest,
            created=True, existed=existing is not None,
            etag=response.header("ETag").strip('"') or local_etag,
        )

    def delete(self, key: str) -> DeleteResult:
        object_key = self.object_key(key)
        existing = self.stat(key)
        response = self._call("DELETE", object_key, action="删除")
        if response.status == 404:
            return DeleteResult(
                key=normalize_key(key), bucket=self.bucket, deleted=False, existed=False, backend=self.name
            )
        if not response.ok:
            raise _oss_failure("删除", object_key, response)
        return DeleteResult(
            key=normalize_key(key),
            bucket=self.bucket,
            deleted=True,
            existed=existing is not None,
            backend=self.name,
        )

    def stat(self, key: str) -> ObjectStat | None:
        object_key = self.object_key(key)
        response = self._call("HEAD", object_key, action="读取元信息")
        if response.status == 404:
            return None
        if not response.ok:
            raise _oss_failure("读取元信息", object_key, response)
        try:
            size = int(response.header("Content-Length", "0") or 0)
        except ValueError:
            size = 0
        return ObjectStat(
            key=normalize_key(key),
            size=size,
            etag=response.header("ETag").strip('"'),
            content_type=response.header("Content-Type"),
            sha256="",
            last_modified=response.header("Last-Modified"),
            backend=self.name,
        )

    def open_object(self, key: str) -> ObjectStream:
        """``GET`` 对象并保持流式读取（与 minio 后端同一套语义）。"""
        object_key = self.object_key(key)
        path = f"/{object_key}"
        url = f"{self.endpoint_url}{path}"
        headers: dict[str, str] = {
            "Host": self.host_header,
            "Date": format_oss_date(),
        }
        signed = oss_sign(
            method="GET",
            access_key_id=self.access_key_id,
            access_key_secret=self.access_key_secret,
            bucket=self.bucket_name,
            key=object_key,
            headers=headers,
            date=headers["Date"],
        )
        headers["Authorization"] = signed.authorization
        stream = http_open("GET", url, headers=headers, timeout=self.timeout)
        if stream.status == 404:
            stream.close()
            raise StorageObjectNotFound(f"OSS 下载失败：key={object_key} 不存在")
        if not stream.ok:
            failure = _oss_failure("下载", object_key, stream)
            stream.close()
            raise failure
        try:
            size = int(stream.header("Content-Length") or -1)
        except ValueError:
            size = -1
        return ObjectStream(
            key=normalize_key(key),
            bucket=self.bucket,
            content_type=stream.header("Content-Type") or "application/octet-stream",
            size=size,
            backend=self.name,
            source=stream,
            etag=stream.header("ETag").strip('"'),
        )

    # -- 内部 ---------------------------------------------------------- #
    def _result(
        self,
        key: str,
        data: bytes,
        content_type: str,
        digest: str,
        *,
        created: bool,
        existed: bool,
        etag: str,
    ) -> PutResult:
        normalized = normalize_key(key)
        return PutResult(
            key=normalized,
            bucket=self.bucket,
            size=len(data),
            sha256=digest,
            content_type=content_type,
            created=created,
            existed=existed,
            etag=etag,
            url=self.object_url(self.object_key(key)),
            backend=self.name,
        )


class OssS3Backend(S3Backend):
    """走 S3 兼容端点时的 OSS 后端（复用 minio 的 SigV4 实现，只改名字）。"""

    name = "oss"


def build_oss_backend(settings: Settings) -> StorageBackend:
    """按 ``STORAGE_OSS_S3_COMPATIBLE`` 选原生签名或复用 S3 实现。"""
    if not settings.oss_s3_compatible:
        return OssBackend(settings)
    shim = dataclasses.replace(
        settings,
        minio_endpoint=settings.oss_endpoint,
        minio_access_key=settings.oss_access_key_id,
        minio_secret_key=settings.oss_access_key_secret,
        minio_bucket=settings.oss_bucket,
        minio_secure=settings.oss_secure,
        minio_region=settings.oss_region,
        minio_path_style=settings.oss_path_style,
        minio_prefix=settings.oss_prefix,
    )
    return OssS3Backend(shim)


def _same_content(existing: ObjectStat, size: int, md5_hex: str) -> bool:
    """OSS 的 ETag 在单段上传时就是内容 MD5；分片上传带 ``-N`` 后缀时只比大小。"""
    if existing.size != size:
        return False
    etag = (existing.etag or "").strip().lower()
    if not etag or "-" in etag:
        return False
    return etag == md5_hex.lower()


def _oss_failure(
    action: str, object_key: str, response: HttpResponse | HttpResponseStream
) -> StorageBackendError:
    code = ""
    message = ""
    text = response.text()
    match = _CODE_RE.search(text)
    if match:
        code = match.group(1).strip()
    match = _MESSAGE_RE.search(text)
    if match:
        message = match.group(1).strip()
    detail = f"{response.status} {response.reason}".strip()
    if code:
        detail += f" code={code}"
    if message:
        detail += f" message={message}"
    hint = ""
    if code in ("NoSuchBucket",):
        hint = "（桶不存在：请先在 OSS 控制台建桶，本服务不自动建桶）"
    elif code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch"):
        hint = "（鉴权失败：请检查 STORAGE_OSS_ACCESS_KEY_ID / _ACCESS_KEY_SECRET / _ENDPOINT）"
    return StorageBackendError(
        f"OSS {action}失败：key={object_key}, {detail}{hint}",
        status=response.status,
        code=code or None,
    )
