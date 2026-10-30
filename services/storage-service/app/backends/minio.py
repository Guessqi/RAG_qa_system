"""S3 兼容后端（MinIO / AWS S3 / 兼容网关）：**stdlib 自签 AWS Signature V4**。

为什么自己签
------------
本机装不了 ``minio`` / ``boto3``（沙箱禁止 pip），而且这两个包对"就三个动词"
（PUT / HEAD / DELETE）来说太重。S3 是纯 REST，签名算法是公开规范，用
``hmac`` + ``hashlib`` + ``urllib`` 约 100 行就够了，还能**离线用官方向量验证**。

签名实现严格按 AWS 规范（SigV4）：
    CanonicalRequest = Method\\nCanonicalURI\\nCanonicalQueryString\\n
                       CanonicalHeaders\\nSignedHeaders\\nHashedPayload
    StringToSign     = "AWS4-HMAC-SHA256"\\n<amzdate>\\n<scope>\\nSHA256(CanonicalRequest)
    SigningKey       = HMAC(HMAC(HMAC(HMAC("AWS4"+secret, date), region), service),
                            "aws4_request")
    Authorization    = "AWS4-HMAC-SHA256 Credential=<ak>/<scope>,
                        SignedHeaders=<...>, Signature=<hex>"

正确的正确性证明：``tests/selfcheck.py`` 用 **AWS 官方 SigV4 测试套件里的
``get-vanilla`` 用例**（固定 access/secret/时间戳）比对 canonical request 的 SHA256
与最终签名 —— 不是"自己跟自己比"。

三处刻意的取舍
--------------
* **显式禁用环境代理**（``base.http_request``）：内网 MinIO 走代理必然出错。
* **去重靠 HEAD + ``If-None-Match: *``**：先 HEAD 判断是否已存在；再 PUT 时带
  ``If-None-Match: *`` 作为并发保护（S3 返回 412 即"别人刚建好"）。这样既拿到
  准确的 ``existed``，又不会把并发写变成覆盖写。
* **不自动建桶**：桶不存在时直接给出可读报错（``mc mb`` 提示），避免服务偷偷改基础设施。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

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

__all__ = [
    "S3Backend",
    "SigV4Result",
    "canonical_query_string",
    "canonical_request",
    "parse_endpoint",
    "sign_v4",
    "signing_key",
    "string_to_sign",
    "uri_encode",
]

ALGORITHM = "AWS4-HMAC-SHA256"
S3_SERVICE = "s3"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_CODE_RE = re.compile(r"<Code>([^<]+)</Code>")
_MESSAGE_RE = re.compile(r"<Message>([^<]*)</Message>")


# --------------------------------------------------------------------------- #
# SigV4：纯函数（便于用官方向量做已知答案测试）
# --------------------------------------------------------------------------- #
def _trim_header_value(value: object) -> str:
    """SigV4 要求：去掉首尾空白，并把内部连续空白压成一个空格。"""
    return " ".join(str(value).split())


def uri_encode(value: str, *, encode_slash: bool) -> str:
    """RFC 3986 百分号编码。``encode_slash=False`` 时保留 ``/``（S3 不归一化路径）。"""
    safe = "-_.~" if encode_slash else "/-_.~"
    return urllib.parse.quote(str(value), safe=safe, encoding="utf-8", errors="strict")


def canonical_query_string(params: Mapping[str, Any] | Iterable[tuple[str, Any]] | None) -> str:
    """按键名排序并各自编码的查询串（空 = 空串）。"""
    if not params:
        return ""
    items = list(params.items()) if isinstance(params, Mapping) else list(params)
    encoded = [
        (uri_encode(str(k), encode_slash=True), uri_encode(str(v), encode_slash=True))
        for k, v in items
    ]
    encoded.sort()
    return "&".join(f"{k}={v}" for k, v in encoded)


def canonical_request(
    *,
    method: str,
    canonical_uri: str,
    query: str = "",
    headers: Mapping[str, str],
    payload_hash: str,
    signed_headers: Iterable[str] | None = None,
) -> tuple[str, list[str]]:
    """构造 CanonicalRequest 文本，返回 ``(文本, 已签头名列表)``。"""
    lowered: dict[str, str] = {}
    for name, value in headers.items():
        lowered[str(name).lower().strip()] = _trim_header_value(value)
    names = sorted({str(n).lower() for n in signed_headers} if signed_headers else set(lowered))
    missing = [n for n in names if n not in lowered]
    if missing:
        raise StorageConfigError(f"待签名的请求头缺失：{missing}")
    canonical_headers = "".join(f"{name}:{lowered[name]}\n" for name in names)
    text = "\n".join(
        [
            method.upper(),
            canonical_uri,
            query,
            canonical_headers,
            ";".join(names),
            payload_hash,
        ]
    )
    return text, names


def signing_key(
    secret_key: str, date_stamp: str, region: str, service: str = S3_SERVICE
) -> bytes:
    """派生签名密钥（HMAC 链）。"""
    key = f"AWS4{secret_key}".encode("utf-8")
    for part in (date_stamp, region, service, "aws4_request"):
        key = hmac.new(key, str(part).encode("utf-8"), hashlib.sha256).digest()
    return key


def string_to_sign(amz_date: str, scope: str, canonical_request_hash: str) -> str:
    return "\n".join([ALGORITHM, amz_date, scope, canonical_request_hash])


@dataclass(frozen=True)
class SigV4Result:
    """一次签名的全部中间量（测试可逐段比对，排障时也能直接打出来）。"""

    authorization: str
    signature: str
    scope: str
    signed_headers: tuple[str, ...]
    canonical_request: str
    canonical_request_hash: str
    string_to_sign: str


def sign_v4(
    *,
    method: str,
    canonical_uri: str,
    headers: Mapping[str, str],
    access_key: str,
    secret_key: str,
    region: str,
    amz_date: str,
    payload_hash: str,
    query: str = "",
    service: str = S3_SERVICE,
    date_stamp: str | None = None,
    signed_headers: Iterable[str] | None = None,
) -> SigV4Result:
    """按 SigV4 签名，返回 ``SigV4Result``（调用方把 ``authorization`` 塞进请求头）。"""
    stamp = date_stamp or amz_date[:8]
    scope = f"{stamp}/{region}/{service}/aws4_request"
    creq, names = canonical_request(
        method=method,
        canonical_uri=canonical_uri,
        query=query,
        headers=headers,
        payload_hash=payload_hash,
        signed_headers=signed_headers,
    )
    creq_hash = hashlib.sha256(creq.encode("utf-8")).hexdigest()
    sts = string_to_sign(amz_date, scope, creq_hash)
    signature = hmac.new(
        signing_key(secret_key, stamp, region, service), sts.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    authorization = (
        f"{ALGORITHM} Credential={access_key}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return SigV4Result(
        authorization=authorization,
        signature=signature,
        scope=scope,
        signed_headers=tuple(names),
        canonical_request=creq,
        canonical_request_hash=creq_hash,
        string_to_sign=sts,
    )


# --------------------------------------------------------------------------- #
# 端点解析
# --------------------------------------------------------------------------- #
def parse_endpoint(
    endpoint: str, *, secure: bool
) -> tuple[str, str, int, str]:
    """解析 ``STORAGE_MINIO_ENDPOINT`` → ``(scheme, host, port, base_path)``。

    接受 ``127.0.0.1:9000``、``http://minio:9000``、``https://s3.example.com``
    以及带基础路径的 ``https://gw.example.com/s3``（网关挂载在子路径的场景）。
    端点自带 scheme 时以端点为准（``STORAGE_MINIO_SECURE`` 只作为无 scheme 时的默认）。
    """
    text = str(endpoint or "").strip()
    if not text:
        raise StorageConfigError("STORAGE_MINIO_ENDPOINT 为空")
    scheme = "https" if secure else "http"
    if "://" in text:
        scheme, text = text.split("://", 1)
        scheme = scheme.strip().lower() or scheme
    text = text.strip("/")
    base_path = ""
    if "/" in text:
        text, _, base_path = text.partition("/")
        base_path = "/" + base_path.strip("/")
    if not text:
        raise StorageConfigError(f"STORAGE_MINIO_ENDPOINT={endpoint!r} 无法解析出主机名")
    host = text
    port = 443 if scheme == "https" else 80
    if text.startswith("["):  # IPv6 字面量 [::1]:9000
        host, _, rest = text.partition("]")
        host = host + "]"
        if rest.startswith(":"):
            port = _parse_port(rest[1:], endpoint)
    elif ":" in text:
        host, _, port_text = text.partition(":")
        port = _parse_port(port_text, endpoint)
    if not host:
        raise StorageConfigError(f"STORAGE_MINIO_ENDPOINT={endpoint!r} 无法解析出主机名")
    return scheme, host, port, base_path


def _parse_port(text: str, endpoint: str) -> int:
    try:
        port = int(text)
    except (TypeError, ValueError) as ex:
        raise StorageConfigError(
            f"STORAGE_MINIO_ENDPOINT={endpoint!r} 的端口 {text!r} 不是数字"
        ) from ex
    if not (1 <= port <= 65535):
        raise StorageConfigError(f"STORAGE_MINIO_ENDPOINT={endpoint!r} 的端口 {port} 超出范围")
    return port


# --------------------------------------------------------------------------- #
# 后端
# --------------------------------------------------------------------------- #
class S3Backend(StorageBackend):
    """S3 兼容对象存储后端（MinIO / AWS S3 / 兼容网关）。"""

    name = "minio"
    service = S3_SERVICE

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        settings.require_backend()
        self.scheme, self.host, self.port, self.base_path = parse_endpoint(
            settings.minio_endpoint, secure=settings.minio_secure
        )
        self.access_key = settings.minio_access_key
        self.secret_key = settings.minio_secret_key
        self.bucket_name = settings.minio_bucket
        self.region = settings.minio_region or "us-east-1"
        self.path_style = bool(settings.minio_path_style)
        self.prefix = settings.minio_prefix.strip().strip("/")
        self.timeout = float(settings.backend_timeout_s)

    # -- 元信息 -------------------------------------------------------- #
    @property
    def bucket(self) -> str:
        return self.bucket_name

    @property
    def host_header(self) -> str:
        """写进 HTTP ``Host`` 头（也是签名里用的 host）的值。"""
        default_port = 443 if self.scheme == "https" else 80
        base = f"{self.bucket_name}.{self.host}" if not self.path_style else self.host
        if self.port and self.port != default_port:
            return f"{base}:{self.port}"
        return base

    @property
    def endpoint_url(self) -> str:
        default_port = 443 if self.scheme == "https" else 80
        host = self.host
        host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        if self.port and self.port != default_port:
            host = f"{host}:{self.port}"
        return f"{self.scheme}://{host}{self.base_path}"

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "bucket": self.bucket,
            "endpoint": self.endpoint_url,
            "region": self.region,
            "path_style": self.path_style,
            "prefix": self.prefix,
            "secure": self.scheme == "https",
            "access_key_configured": bool(self.access_key),
            "secret_key_configured": bool(self.secret_key),
        }

    # -- 键 ------------------------------------------------------------ #
    def object_key(self, key: str) -> str:
        normalized = normalize_key(key)
        return f"{self.prefix}/{normalized}" if self.prefix else normalized

    def object_url(self, key: str) -> str:
        path = self._request_path(key)
        return f"{self.endpoint_url}{path}"

    def _request_path(self, key: str) -> str:
        """请求路径（未编码）：path-style 带桶名，virtual-host 不带。"""
        if self.path_style:
            path = f"{self.base_path}/{self.bucket_name}/{key}"
        else:
            path = f"{self.base_path}/{key}"
        return "/" + path.lstrip("/")

    # -- 请求 ---------------------------------------------------------- #
    def _amz_date(self, now: datetime | None = None) -> str:
        stamp = now or datetime.now(timezone.utc)
        return stamp.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def _signed_headers(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        extra: Mapping[str, str] | None = None,
        amz_date: str | None = None,
    ) -> tuple[str, dict[str, str]]:
        """返回 ``(url, headers)``；headers 已含 Host / x-amz-* / Authorization。"""
        path = self._request_path(key)
        canonical = uri_encode(path, encode_slash=False)
        date = amz_date or self._amz_date()
        payload_hash = hashlib.sha256(body).hexdigest()
        headers: dict[str, str] = {
            "Host": self.host_header,
            "X-Amz-Date": date,
            "X-Amz-Content-Sha256": payload_hash,
            "Content-Type": "application/octet-stream",
        }
        if extra:
            headers.update({str(k): str(v) for k, v in extra.items()})
        result = sign_v4(
            method=method,
            canonical_uri=canonical,
            headers=headers,
            access_key=self.access_key,
            secret_key=self.secret_key,
            region=self.region,
            amz_date=date,
            payload_hash=payload_hash,
            service=self.service,
        )
        headers["Authorization"] = result.authorization
        return f"{self.endpoint_url}{path}", headers

    def _call(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        extra: Mapping[str, str] | None = None,
        action: str = "",
    ) -> HttpResponse:
        url, headers = self._signed_headers(method, key, body=body, extra=extra)
        response = http_request(method, url, headers=headers, body=body or None, timeout=self.timeout)
        if response.status >= 500:
            # 5xx 交给上层当"可重试失败"处理，但错误信息要带远端原话
            raise _remote_failure(action or method, key, response)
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
        # S3 单段上传的 ETag 就是内容 MD5；用它判断"同名对象是否同内容"（非安全用途）
        local_md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()

        existing = self.stat(key)
        if dedup and existing is not None and _same_content(existing, len(data), local_md5):
            return self._result(
                key, data, content_type, digest,
                created=False, existed=True, etag=existing.etag,
            )

        extra: dict[str, str] = {"Content-Type": content_type}
        guard = dedup and existing is None
        if guard:
            extra["If-None-Match"] = "*"  # 并发保护：别人刚建好就 412
        response = self._call("PUT", object_key, body=data, extra=extra, action="上传")
        if response.status == 501 and guard:
            # 少数兼容网关不认 If-None-Match → 退化成普通 PUT，别让上传整体失败
            extra.pop("If-None-Match", None)
            response = self._call("PUT", object_key, body=data, extra=extra, action="上传")
        if response.status in (412, 409):
            # 并发下被别人抢先建好 → 按"已存在、未新建"处理
            current = self.stat(key)
            if current is None:
                raise _remote_failure("上传", object_key, response)
            return self._result(
                key, data, content_type, digest,
                created=False, existed=True, etag=current.etag,
            )
        if not response.ok:
            raise _remote_failure("上传", object_key, response)
        return self._result(
            key, data, content_type, digest,
            created=True, existed=existing is not None,
            etag=response.header("ETag").strip('"'),
        )

    def delete(self, key: str) -> DeleteResult:
        object_key = self.object_key(key)
        existing = self.stat(key)
        response = self._call("DELETE", object_key, action="删除")
        if response.status == 404:
            return DeleteResult(
                key=normalize_key(key), bucket=self.bucket, deleted=False, existed=False, backend=self.name
            )
        if not response.ok and response.status != 204:
            raise _remote_failure("删除", object_key, response)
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
            raise _remote_failure("读取元信息", object_key, response)
        size_text = response.header("Content-Length", "0")
        try:
            size = int(size_text or 0)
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
        """``GET`` 对象并**保持响应流未读完**（大对象边读边写，不整块进内存）。"""
        object_key = self.object_key(key)
        url, headers = self._signed_headers("GET", object_key)
        stream = http_open("GET", url, headers=headers, timeout=self.timeout)
        if stream.status == 404:
            stream.close()
            raise StorageObjectNotFound(f"S3 下载失败：key={object_key} 不存在")
        if not stream.ok:
            failure = _remote_failure("下载", object_key, stream)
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


def _same_content(existing: ObjectStat, size: int, md5_hex: str) -> bool:
    """判断远端已有对象与本次内容是否**同内容**。

    S3 的 ETag 在单段上传时就是内容的 MD5；分片上传会带 ``-N`` 后缀，此时只能比
    大小。宁可保守（判为不同 → 覆盖写）也不要谎报"已存在"。
    """
    if existing.size != size:
        return False
    etag = (existing.etag or "").strip().lower()
    if not etag or "-" in etag:
        return False
    return etag == md5_hex.lower()


def _remote_failure(
    action: str, object_key: str, response: HttpResponse | HttpResponseStream
) -> StorageBackendError:
    """把远端响应变成可读报错。

    ``HttpResponse``（整个 body）与 ``HttpResponseStream``（流式，未读完）都适用：
    只用到 ``status`` / ``reason`` / ``text()`` 三个成员。注意 ``text()`` 会**消费**
    响应体，所以调用方必须在丢弃这个响应之前调用它（下载路径就是"读完诊断再 close"）。
    """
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
    if code in ("NoSuchBucket", "NoSuchBucketPolicy"):
        hint = "（桶不存在：请先用 mc mb / 控制台建桶，本服务不自动建桶）"
    elif code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch"):
        hint = "（鉴权失败：请检查 STORAGE_MINIO_ACCESS_KEY / _SECRET_KEY / _REGION）"
    elif not code and not text and response.status:
        hint = f"（远端无响应体，原始状态 {response.status}）"
    return StorageBackendError(
        f"S3 {action}失败：key={object_key}, {detail}{hint}",
        status=response.status,
        code=code or None,
    )
