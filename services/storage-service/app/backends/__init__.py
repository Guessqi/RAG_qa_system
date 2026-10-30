"""后端工厂：``STORAGE_BACKEND`` → 具体后端实例。

两个入口：

* ``get_backend(settings)`` —— 每次新建一个实例（自检/单次调用用）。
* ``BackendProvider`` —— 服务端用的**惰性 + 缓存**包装：第一次调用时构造后端，
  构造失败抛**可读**的 ``StorageConfigError``（绝不放 ``KeyError``/``TypeError``
  出来），并被 HTTP 层映射成 503 + 明确的原因。

为什么惰性：解析器的上传/删除是"两个独立请求"，进程可能长时间没有上传；把后端
构造放在启动期可以尽早暴露配置错误（``app.server.main`` 会这么做），但**运行期**
配置被改坏时也要能继续给出可读报错，而不是崩掉整个进程。
"""

from __future__ import annotations

import threading
from typing import Any

from ..errors import StorageConfigError
from ..settings import ALLOWED_BACKENDS, Settings, load_settings
from .base import StorageBackend
from .local import LocalBackend
from .minio import S3Backend
from .oss import build_oss_backend

__all__ = ["BACKEND_FACTORIES", "BackendProvider", "get_backend", "describe_backends"]


def _local(settings: Settings) -> StorageBackend:
    return LocalBackend(settings)


def _minio(settings: Settings) -> StorageBackend:
    return S3Backend(settings)


def _oss(settings: Settings) -> StorageBackend:
    return build_oss_backend(settings)


BACKEND_FACTORIES = {
    "local": _local,
    "minio": _minio,
    "oss": _oss,
}


def get_backend(settings: Settings | None = None) -> StorageBackend:
    """按 ``STORAGE_BACKEND`` 构造后端；配置不全会抛 ``StorageConfigError``。"""
    resolved = settings if settings is not None else load_settings()
    name = (resolved.backend or "").strip().lower()
    factory = BACKEND_FACTORIES.get(name)
    if factory is None:
        raise StorageConfigError(
            f"STORAGE_BACKEND={resolved.backend!r} 不是受支持的后端；"
            f"可选：{', '.join(ALLOWED_BACKENDS)}"
        )
    return factory(resolved)


class BackendProvider:
    """惰性构造 + 线程安全缓存；失败时抛可读的 ``StorageConfigError``。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings if settings is not None else load_settings()
        self._lock = threading.Lock()
        self._backend: StorageBackend | None = None
        self._error: StorageConfigError | None = None

    @property
    def settings(self) -> Settings:
        return self._settings

    def get(self) -> StorageBackend:
        """取后端实例；构造失败会抛 ``StorageConfigError``（每次都会重试构造）。"""
        backend = self._backend
        if backend is not None:
            return backend
        with self._lock:
            if self._backend is not None:
                return self._backend
            try:
                self._backend = get_backend(self._settings)
                self._error = None
            except StorageConfigError as ex:
                self._error = ex
                raise
            except Exception as ex:  # noqa: BLE001 - 兜底：不能漏成 KeyError/TypeError
                wrapped = StorageConfigError(
                    f"STORAGE_BACKEND={self._settings.backend!r} 初始化失败："
                    f"{type(ex).__name__}: {ex}"
                )
                self._error = wrapped
                raise wrapped from ex
            return self._backend

    @property
    def last_error(self) -> StorageConfigError | None:
        """最近一次构造失败的原因（供 ``/health`` 显示）。"""
        return self._error

    def invalidate(self) -> None:
        """丢掉缓存（配置变更后调用；当前没有热重载入口，留给测试与运维脚本）。"""
        with self._lock:
            self._backend = None

    def describe(self) -> dict[str, Any]:
        """给 ``/health``：后端可用时给自描述，不可用时给可读原因。"""
        try:
            backend = self.get()
        except StorageConfigError as ex:
            return {
                "backend": self._settings.backend,
                "bucket": "",
                "available": False,
                "error": str(ex),
            }
        detail = backend.describe()
        detail["available"] = True
        return detail


def describe_backends() -> dict[str, Any]:
    """枚举支持的后端名（给 ``/health`` 的静态部分）。"""
    return {"supported": list(ALLOWED_BACKENDS)}
