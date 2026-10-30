"""存储后端的公共抽象：结果对象 + 异常 + 标准库 HTTP 客户端。

三个后端（local / minio / oss）都实现同一组方法：

======================  ====================================================
方法                     语义
======================  ====================================================
``put(key, data, ...)``  写入对象；返回 ``PutResult``（含 created/existed）
``delete(key)``          删除对象；**幂等** —— 对象不存在也算成功
``stat(key)``            取元信息；不存在返回 ``None``
``open_object(key)``     **流式**读回对象；不存在抛 ``StorageObjectNotFound``
``describe()``           自描述（给 ``/health``；**不回显密钥**）
======================  ====================================================

**为什么 ``open_object`` 返回流而不是字节**：上传方（控制台）要把文档原样读回去跑
流水线，文档可以到几十 MB；``GET /v1/internal/objects/download`` 必须边读边写，
不能先 ``read()`` 到内存里再吐。``ObjectStream`` 因此只暴露 ``read(n)`` /
``iter_chunks()`` / ``close()``，``size`` 为 ``-1`` 表示"后端没给 Content-Length"
（此时 HTTP 层改用 chunked 编码）。

HTTP 一律用标准库 ``urllib``（不装 requests/boto3/minio/oss2）。有一个刻意的
选择：**显式禁用环境代理**（``ProxyHandler({})``）—— 内网 MinIO/OSS 走代理会
静默失败，这类问题最难查。
"""

from __future__ import annotations

import abc
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, ClassVar, Iterator, Mapping

from ..errors import (  # noqa: F401 - 这些异常也从 base 转出，方便 `from .base import ...`
    StorageBackendError,
    StorageConfigError,
    StorageError,
    StorageKeyError,
    StorageObjectNotFound,
)
from ..settings import Settings

__all__ = [
    "DEFAULT_STREAM_CHUNK",
    "DeleteResult",
    "HttpResponse",
    "HttpResponseStream",
    "ObjectStat",
    "ObjectStream",
    "PutResult",
    "StorageBackend",
    "StorageBackendError",
    "StorageConfigError",
    "StorageError",
    "StorageKeyError",
    "StorageObjectNotFound",
    "http_open",
    "http_request",
]

DEFAULT_STREAM_CHUNK = 64 * 1024
"""下载端点的分片大小：既不会把大对象读进内存，也不会把 syscall 打成碎片。"""


# --------------------------------------------------------------------------- #
# 结果对象
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ObjectStat:
    """一个已存在对象的元信息。"""

    key: str
    size: int
    etag: str = ""
    content_type: str = ""
    sha256: str = ""
    """只在能**精确**算出时填（本地后端读文件算；S3/OSS 的 ETag 是 MD5，不填这里）。"""

    last_modified: str = ""
    backend: str = ""


@dataclass(frozen=True)
class PutResult:
    """一次写入的结果；``created``/``existed`` 直接决定解析器的回滚行为。"""

    key: str
    bucket: str
    size: int
    sha256: str
    content_type: str
    created: bool
    """本次是否**新建**了对象；解析器只回滚 ``created=True`` 的对象。"""

    existed: bool
    """写入前对象是否已存在（去重命中时为 True）。"""

    etag: str = ""
    url: str = ""
    backend: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "bucket": self.bucket,
            "size": self.size,
            "sha256": self.sha256,
            "content_type": self.content_type,
            "created": self.created,
            "existed": self.existed,
            "etag": self.etag,
            "url": self.url,
            "backend": self.backend,
        }


@dataclass(frozen=True)
class DeleteResult:
    """一次删除的结果（幂等：对象本来就不存在时 ``existed=False`` 且不算失败）。"""

    key: str
    bucket: str
    deleted: bool
    existed: bool
    backend: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "bucket": self.bucket,
            "deleted": self.deleted,
            "existed": self.existed,
            "backend": self.backend,
        }


class ObjectStream:
    """一个**可流式读取**的对象句柄（``open_object`` 的返回值）。

    * ``size``：后端声明的字节数；``-1`` 表示未知（HTTP 层改用 chunked 编码）。
    * ``iter_chunks(n)``：按 ``n`` 字节产出，**最后一次可能不足 n**；
    * 用完必须 ``close()``（用 ``with`` 最稳）—— 本地后端持有文件句柄，
      S3/OSS 后端持有还开着的 HTTP 连接。

    这里刻意不提供 ``read_all()``：一旦有人图省事整块读，几十 MB 的文档就会
    把内存打满 —— 下载端点的整个意义就是"边读边写"。
    """

    def __init__(
        self,
        *,
        key: str,
        bucket: str,
        content_type: str,
        size: int,
        backend: str,
        source: Any,
        etag: str = "",
        chunk_size: int = DEFAULT_STREAM_CHUNK,
    ) -> None:
        self.key = key
        self.bucket = bucket
        self.content_type = content_type or "application/octet-stream"
        self.size = int(size)
        self.backend = backend
        self.etag = etag
        self.chunk_size = max(1024, int(chunk_size))
        self._source = source

    @property
    def size_known(self) -> bool:
        return self.size >= 0

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        return data or b""

    def iter_chunks(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """按分片产出对象内容（EOF 时结束；不会一次性读进内存）。"""
        step = max(1024, int(chunk_size or self.chunk_size))
        while True:
            block = self.read(step)
            if not block:
                return
            yield block

    def close(self) -> None:
        try:
            self._source.close()
        except Exception:  # noqa: BLE001 - 关闭失败不该盖住业务结果
            pass

    def __enter__(self) -> "ObjectStream":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return (
            f"<ObjectStream backend={self.backend} key={self.key} size={self.size}>"
        )


# --------------------------------------------------------------------------- #
# 标准库 HTTP（禁用环境代理）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    reason: str = ""

    def header(self, name: str, default: str = "") -> str:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return default

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self, limit: int = 2048) -> str:
        try:
            return self.body[:limit].decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 纯诊断用途
            return ""


_OPENER: urllib.request.OpenerDirector | None = None


def _opener() -> urllib.request.OpenerDirector:
    global _OPENER
    if _OPENER is None:
        context = ssl.create_default_context()
        _OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),  # 显式绕过环境代理
            urllib.request.HTTPSHandler(context=context),
        )
    return _OPENER


def http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 30.0,
) -> HttpResponse:
    """发一次 HTTP 请求；**4xx/5xx 也正常返回**（由调用方按状态码决策）。

    连接层的失败（DNS、拒绝连接、TLS、超时）转成 ``StorageBackendError``。
    """
    request = urllib.request.Request(
        url,
        data=body,
        headers={str(k): str(v) for k, v in (headers or {}).items()},
        method=method.upper(),
    )
    try:
        with _opener().open(request, timeout=float(timeout)) as response:
            return HttpResponse(
                status=int(response.status),
                headers=dict(response.headers.items()),
                body=response.read(),
                reason=str(getattr(response, "reason", "") or ""),
            )
    except urllib.error.HTTPError as ex:  # 4xx/5xx：把响应体带回去
        try:
            payload = ex.read()
        except Exception:  # noqa: BLE001
            payload = b""
        return HttpResponse(
            status=int(ex.code),
            headers=dict(ex.headers.items()) if ex.headers else {},
            body=payload,
            reason=str(ex.reason or ""),
        )
    except urllib.error.URLError as ex:
        raise StorageBackendError(
            f"{method.upper()} {url} 连接失败：{getattr(ex, 'reason', ex)}"
        ) from ex
    except TimeoutError as ex:
        raise StorageBackendError(f"{method.upper()} {url} 超时：{ex}") from ex


class HttpResponseStream:
    """``http_open`` 的返回值：状态/响应头 + **还没读完**的响应体。

    与 ``HttpResponse`` 的区别只有一个：``body`` 不再是一次性读好的 ``bytes``，
    而是 ``read(n)`` / ``iter_chunks()``。``text()`` 只用于**失败诊断**（它会把
    响应体读到上限为止，读完就没了），所以只在报错路径上调用。
    """

    def __init__(
        self,
        status: int,
        headers: Mapping[str, str],
        raw: Any,
        reason: str = "",
    ) -> None:
        self.status = int(status)
        self.headers = dict(headers or {})
        self.reason = str(reason or "")
        self._raw = raw

    def header(self, name: str, default: str = "") -> str:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return default

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        return data or b""

    def iter_chunks(self, chunk_size: int = DEFAULT_STREAM_CHUNK) -> Iterator[bytes]:
        step = max(1024, int(chunk_size))
        while True:
            block = self.read(step)
            if not block:
                return
            yield block

    def text(self, limit: int = 2048) -> str:
        """读一小段响应体做诊断（**只在失败路径用**，会消费掉响应体）。"""
        try:
            return self.read(limit).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 纯诊断用途
            return ""

    def close(self) -> None:
        try:
            self._raw.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "HttpResponseStream":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def http_open(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> HttpResponseStream:
    """发一次**流式** HTTP 请求：**4xx/5xx 也正常返回**（由调用方按状态码决策）。

    连接层的失败（DNS、拒绝连接、TLS、超时）转成 ``StorageBackendError``。
    ``urllib`` 打开响应后**不会**把 body 读完，所以大对象可以边读边写。
    """
    request = urllib.request.Request(
        url,
        headers={str(k): str(v) for k, v in (headers or {}).items()},
        method=method.upper(),
    )
    try:
        response = _opener().open(request, timeout=float(timeout))
    except urllib.error.HTTPError as ex:  # 4xx/5xx：把响应流带回去（由调用方读诊断）
        return HttpResponseStream(
            int(ex.code),
            dict(ex.headers.items()) if ex.headers else {},
            ex,
            str(ex.reason or ""),
        )
    except urllib.error.URLError as ex:
        raise StorageBackendError(
            f"{method.upper()} {url} 连接失败：{getattr(ex, 'reason', ex)}"
        ) from ex
    except TimeoutError as ex:
        raise StorageBackendError(f"{method.upper()} {url} 超时：{ex}") from ex
    return HttpResponseStream(
        int(response.status),
        dict(response.headers.items()),
        response,
        str(getattr(response, "reason", "") or ""),
    )


# --------------------------------------------------------------------------- #
# 抽象后端
# --------------------------------------------------------------------------- #
class StorageBackend(abc.ABC):
    """存储后端抽象。

    ``bucket`` 是写进响应（以及数据库 ``image_minio_bucket``）的**逻辑桶名**：
    local 后端固定为 ``"local"``，minio/oss 用真实桶名 —— 这样切后端时数据库里
    存的形态一致。
    """

    name: ClassVar[str] = "base"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # -- 元信息 -------------------------------------------------------- #
    @property
    def bucket(self) -> str:
        raise NotImplementedError

    def describe(self) -> dict[str, Any]:
        """自描述；实现里**不要**回显 secret。"""
        return {"backend": self.name, "bucket": self.bucket}

    # -- 能力 ---------------------------------------------------------- #
    @abc.abstractmethod
    def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        *,
        sha256: str = "",
        dedup: bool = True,
    ) -> PutResult:
        """写入对象。

        ``dedup=True`` 且对象已存在、内容一致时**不重写**，返回
        ``created=False, existed=True``（解析器据此不回滚别人的对象）。
        """

    @abc.abstractmethod
    def delete(self, key: str) -> DeleteResult:
        """删除对象；对象不存在也算成功（幂等），返回 ``existed=False``。"""

    @abc.abstractmethod
    def stat(self, key: str) -> ObjectStat | None:
        """取元信息；不存在返回 ``None``。"""

    @abc.abstractmethod
    def open_object(self, key: str) -> ObjectStream:
        """流式读回对象。

        对象不存在时抛 ``StorageObjectNotFound``（下载接口据此回 404）；键非法抛
        ``StorageKeyError``；后端故障抛 ``StorageBackendError``。
        **调用方负责 ``close()``。**
        """

    # -- 便捷方法 ------------------------------------------------------ #
    def exists(self, key: str) -> bool:
        return self.stat(key) is not None

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"<{type(self).__name__} backend={self.name} bucket={self.bucket}>"
