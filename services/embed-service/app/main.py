"""embed-service HTTP 层（FastAPI，**保护性导入**）。

本机当前**未安装** fastapi / uvicorn（已验证），因此：

* 本模块在无 fastapi 时仍可被 import（自检用），``create_app()`` 会抛出带安装提示的
  ``RuntimeError``；
* 端点里的业务逻辑全部放在纯函数（``health_payload`` / ``model_payload`` /
  ``embed_from_mapping``）中，便于离线自检，不依赖框架。

端点::

    POST /v1/embed    body = EmbedRequest.model_dump() -> EmbedResult.model_dump()
    GET  /health      无任何网络调用；stub 后端会被显式标注
    GET  /v1/model    -> {"model": ..., "dim": 1024, "endpoint": ...}；无任何网络调用

设计要点：
  * 单例后端 —— 对齐 ingest_file.py:78-96 ``get_embedding_model()`` 的全局单例语义，
    但**构造期不联网**；预热改为 opt-in（``INGEST_EMBED_WARMUP=1``），
    使 Ollama 不可达时进程仍能启动、/health 仍可探活。
  * 端点用 **同步 def**，由 FastAPI 丢到线程池执行。原因见
    ``reemoon-ai-sys\\app\\services\\document_service.py:290-294``：
    同步阻塞调用若跑在 async 端点里会独占事件循环，导致心跳/健康检查停滞。
"""

from __future__ import annotations

import logging
from typing import Any

from ingest_contracts import EmbedRequest, EmbedResult

from app.domain.backends import EmbeddingBackend, build_backend
from app.domain.service import run_embed
from app.settings import DENSE_DIM, EmbedSettings

log = logging.getLogger("embed_service.main")

SERVICE_NAME = "embed-service"

try:  # pragma: no cover - 取决于运行环境
    from fastapi import Body, FastAPI, HTTPException

    _FASTAPI_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001 - 保护性导入：无 fastapi 时降级为纯 domain 模式
    Body = None  # type: ignore[assignment]
    FastAPI = None  # type: ignore[assignment,misc]
    HTTPException = None  # type: ignore[assignment,misc]
    _FASTAPI_IMPORT_ERROR = exc

FASTAPI_AVAILABLE = _FASTAPI_IMPORT_ERROR is None
FASTAPI_INSTALL_HINT = (
    "未安装 fastapi/uvicorn，HTTP 层不可用。本机网络安装受限，请在可联网环境执行："
    "pip install 'fastapi>=0.110' 'uvicorn>=0.27'（或 pip install -e '.[server]'）；"
    "domain 层与 tests/selfcheck.py 无需 fastapi 即可运行。"
)

# 进程级单例（对齐 ingest_file.py:63/78-96 的模块级缓存语义）
_SETTINGS_CACHE: EmbedSettings | None = None
_BACKEND_CACHE: EmbeddingBackend | None = None
_WARMUP_DONE = False


def get_settings(refresh: bool = False) -> EmbedSettings:
    global _SETTINGS_CACHE
    if _SETTINGS_CACHE is None or refresh:
        _SETTINGS_CACHE = EmbedSettings.from_env()
    return _SETTINGS_CACHE


def get_backend(settings: EmbedSettings | None = None) -> EmbeddingBackend:
    """进程级单例后端。**不发起网络调用**（httpx.Client 亦为懒建）。"""
    global _BACKEND_CACHE
    if _BACKEND_CACHE is None:
        cfg = settings or get_settings()
        _BACKEND_CACHE = build_backend(cfg)
        log.info("[embed] 后端已就绪：%s", _BACKEND_CACHE.describe())
    return _BACKEND_CACHE


def reset_singletons() -> None:
    """清空单例（供自检/测试使用）。"""
    global _SETTINGS_CACHE, _BACKEND_CACHE, _WARMUP_DONE
    if _BACKEND_CACHE is not None:
        close = getattr(_BACKEND_CACHE, "close", None)
        if callable(close):
            close()
    _SETTINGS_CACHE = None
    _BACKEND_CACHE = None
    _WARMUP_DONE = False


def maybe_warmup(settings: EmbedSettings | None = None) -> bool:
    """``INGEST_EMBED_WARMUP=1`` 时预热一次，并**吞掉异常**（对齐 ingest_file.py:91-95）。"""
    global _WARMUP_DONE
    cfg = settings or get_settings()
    if not cfg.warmup or _WARMUP_DONE:
        return False
    _WARMUP_DONE = True
    warmup = getattr(get_backend(cfg), "warmup", None)
    if not callable(warmup):
        return False
    return bool(warmup(cfg.warmup_text))


# --------------------------------------------------------------------------- #
# 纯函数端点逻辑（无框架依赖，自检可直接调用）
# --------------------------------------------------------------------------- #
def health_payload(settings: EmbedSettings | None = None, backend: EmbeddingBackend | None = None) -> dict[str, Any]:
    """``GET /health`` 响应体。**不发任何网络调用、不计算任何向量**。"""
    cfg = settings or get_settings()
    resolved = backend or get_backend(cfg)
    info = resolved.describe()
    is_stub = bool(info.get("is_stub"))
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "backend": info.get("backend"),
        "model": info.get("model"),
        "dim": cfg.dim,
        "endpoint": info.get("endpoint"),
        "is_stub": is_stub,
        "production_safe": bool(info.get("production_safe")),
        "warning": info.get("warning"),
        "embed_batch_size": cfg.batch_size,
        "payload_batch_size": cfg.payload_batch_size,
        "max_parallel_batches": cfg.max_parallel_batches,
        "max_retries": cfg.max_retries,
        "warmup_enabled": cfg.warmup,
        "writes_performed": 0,
        "milvus_connected": False,
        "mysql_connected": False,
        "notes": (
            "本服务只算向量并产出待写入载荷；不连 Milvus / MySQL，不生成 sparse_vector。"
            + (" 当前为 stub 后端：伪向量，禁止生产！" if is_stub else "")
        ),
    }


def model_payload(settings: EmbedSettings | None = None, backend: EmbeddingBackend | None = None) -> dict[str, Any]:
    """``GET /v1/model`` 响应体：``{"model", "dim", "endpoint"}``。无网络调用。"""
    cfg = settings or get_settings()
    resolved = backend or get_backend(cfg)
    info = resolved.describe()
    return {
        "model": info.get("model") or cfg.default_model,
        "dim": DENSE_DIM,
        "endpoint": info.get("endpoint"),
    }


def embed_from_mapping(
    body: dict[str, Any],
    *,
    backend: EmbeddingBackend | None = None,
    settings: EmbedSettings | None = None,
    chunks_info: Any = None,
) -> dict[str, Any]:
    """``POST /v1/embed`` 的业务逻辑：``EmbedRequest.model_dump() -> EmbedResult.model_dump()``。

    载荷来源优先级（见 ``app/domain/service.py``）：
    ``chunks_info`` 入参 > ``body["chunks"]``（编排器下发的权威 ``Chunk`` 列表）
    > 退化路径（仅够算向量，**不可直接落库**）。

    ``chunks_info`` 仅供进程内调用；HTTP 请求体请使用契约自带的 ``chunks`` 字段。
    """
    request = EmbedRequest.model_validate(body)
    cfg = settings or get_settings()
    resolved = backend or get_backend(cfg)
    result: EmbedResult = run_embed(request, backend=resolved, settings=cfg, chunks_info=chunks_info)
    return result.model_dump()


# --------------------------------------------------------------------------- #
# 应用工厂
# --------------------------------------------------------------------------- #
def create_app() -> Any:
    """构造 FastAPI 应用；无 fastapi 时抛出带安装提示的 RuntimeError。"""
    if not FASTAPI_AVAILABLE:
        raise RuntimeError(FASTAPI_INSTALL_HINT) from _FASTAPI_IMPORT_ERROR

    settings = get_settings()
    app = FastAPI(
        title=SERVICE_NAME,
        version="0.3.0",
        description=(
            "摄入链路第 4 阶段：只算向量、只产出待写入载荷；不连 Milvus / MySQL，"
            "不生成 sparse_vector。载荷权威来源为 EmbedRequest.chunks。"
        ),
    )

    if settings.warmup:
        # 预热失败不影响启动（吞异常），对齐 ingest_file.py:91-95
        maybe_warmup(settings)

    @app.get("/health")
    def health() -> dict[str, Any]:
        # 同步 def：FastAPI 会丢到线程池，避免阻塞事件循环
        return health_payload(settings)

    @app.get("/v1/model")
    def model_info() -> dict[str, Any]:
        return model_payload(settings)

    @app.post("/v1/embed")
    def embed(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return embed_from_mapping(body, settings=settings)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转 400/502，避免 500 泄露堆栈
            status_code = 400 if isinstance(exc, ValueError) else 502
            raise HTTPException(status_code=status_code, detail=f"{type(exc).__name__}: {exc}") from exc

    return app


app = None
if FASTAPI_AVAILABLE:  # pragma: no cover - 本机无 fastapi，该分支不会执行
    app = create_app()
else:
    log.warning("[embed] HTTP 层未启用：%s", FASTAPI_INSTALL_HINT)
