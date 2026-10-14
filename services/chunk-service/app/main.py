"""chunk-service HTTP 入口。

接口（契约 ``docs/02-接口契约.md`` §3.3，端口 10003）：

* ``POST /v1/chunk``  body = ``ChunkRequest``  → ``ChunkResult``
* ``GET  /health``

``fastapi`` / ``uvicorn`` 在目标环境里**可能没装**，因此全部保护性导入：
没装 fastapi 时本模块仍可 import（``app is None``），领域层与自检完全不受影响。
"""

from __future__ import annotations

import logging
from typing import Any

from ingest_contracts import ChunkRequest, ChunkResult, Warning_

from app import __version__
from app.domain.service import ChunkError, run_chunk
from app.settings import ChunkSettings

logger = logging.getLogger("chunk_service.main")

# --------------------------------------------------------------------------- #
# 保护性导入
# --------------------------------------------------------------------------- #
FASTAPI_AVAILABLE = False
FASTAPI_IMPORT_ERROR: str | None = None

try:  # pragma: no cover - 取决于运行环境
    from fastapi import FastAPI, HTTPException  # type: ignore

    FASTAPI_AVAILABLE = True
except Exception as exc:  # noqa: BLE001 - 缺依赖时必须能继续 import
    FASTAPI_AVAILABLE = False
    FASTAPI_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    FastAPI = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment]


def _configure_logging(settings: ChunkSettings) -> None:
    logging.basicConfig(
        level=getattr(logging, str(settings.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def health_payload(settings: ChunkSettings | None = None) -> dict[str, Any]:
    """``/health`` 的响应体（同时供离线自检调用，不需要 fastapi）。

    注意：**这里故意不触发 llama_index 探测**。探测会 `import llama_index.core`
    并加载 tiktoken 词表（实测常驻 +137 MB），而统一切片口径之后默认路径根本不需要它
    —— 不该为了一个 health 检查付出这笔内存代价。

    因此报告的是"当前缓存值 + 是否已探测过"：
    ``llama_index_probed=false`` 表示"还没用到过它"，**不代表不可用**。
    """
    from app.domain.splitters import (
        LLAMA_INDEX_AVAILABLE,
        LLAMA_INDEX_IMPORT_ERROR,
        llama_index_probed,
    )

    cfg = settings or ChunkSettings()
    probed = llama_index_probed()
    return {
        "status": "ok",
        "service": "chunk-service",
        "version": __version__,
        "fastapi_available": FASTAPI_AVAILABLE,
        "llama_index_probed": probed,
        "llama_index_available": LLAMA_INDEX_AVAILABLE,
        "llama_index_import_error": LLAMA_INDEX_IMPORT_ERROR,
        "llama_index_note": (
            "可用性已探测"
            if probed
            else "尚未探测（默认路径不需要 splitter；首次用到时才加载）"
        ),
        "splitter_backend": cfg.splitter_backend,
        "endpoints": ["POST /v1/chunk", "GET /health"],
    }


def build_app(settings: ChunkSettings | None = None) -> Any:
    """构造 FastAPI 应用（需要 fastapi）。"""
    if not FASTAPI_AVAILABLE:
        raise RuntimeError(
            "未安装 fastapi，无法构造 HTTP 应用；"
            "领域层 run_chunk() 仍可离线使用。import error: "
            f"{FASTAPI_IMPORT_ERROR}"
        )

    cfg = settings or ChunkSettings.from_env()
    _configure_logging(cfg)
    api = FastAPI(title="reemoon chunk-service", version=__version__)

    @api.get("/health")
    def health() -> dict[str, Any]:
        return health_payload(cfg)

    @api.post("/v1/chunk")
    def chunk_endpoint(payload: ChunkRequest) -> dict[str, Any]:
        """二次切片。硬失败按契约返回 HTTP 4xx（docs/02 §3.3）。"""
        try:
            result = run_chunk(payload, settings=cfg)
        except (ChunkError, ValueError) as exc:
            # 失败体里仍然带 status="failed"，便于编排器统一按 status 判定。
            failure = ChunkResult(
                status="failed",
                document_id=payload.document_id,
                chunks=[],
                collection_stats={},
                element_type_counts={},
                partition_name=payload.business_domain_code or None,
                chunk_index_mode=payload.chunk_index_mode,
                warnings=[
                    Warning_(
                        stage="chunk",
                        message=str(exc),
                        detail={"error_type": type(exc).__name__},
                    )
                ],
            )
            logger.warning("[chunk] 切片失败: %s", exc)
            raise HTTPException(
                status_code=422,
                detail=failure.model_dump(),
            ) from exc
        return result.model_dump()

    return api


if FASTAPI_AVAILABLE:  # pragma: no cover - 需要 fastapi
    app: Any = build_app()
else:  # pragma: no cover - 本机环境
    app = None


def main() -> None:  # pragma: no cover - 需要 uvicorn
    """``python -m app.main`` 启动服务。"""
    try:
        import uvicorn
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"未安装 uvicorn，无法启动 HTTP 服务: {type(exc).__name__}: {exc}"
        ) from exc

    cfg = ChunkSettings.from_env()
    _configure_logging(cfg)
    uvicorn.run(
        "app.main:app",
        host=cfg.host,
        port=cfg.port,
        log_level=str(cfg.log_level).lower(),
    )


if __name__ == "__main__":  # pragma: no cover
    main()


__all__ = [
    "FASTAPI_AVAILABLE",
    "FASTAPI_IMPORT_ERROR",
    "app",
    "build_app",
    "health_payload",
    "main",
]
