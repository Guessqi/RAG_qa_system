"""filter-service 的 HTTP 入口（FastAPI）。

**保护性导入**：本机解释器（``D:\\CompilePackage\\conda\\python.exe``，3.13.9）没有
安装 fastapi / uvicorn，因此本模块对该依赖做 try/except 保护：

* 有 fastapi → 暴露 ``app``（ASGI 应用）与 ``create_app()``；
* 没有 fastapi → ``app = None``、``FASTAPI_AVAILABLE = False``、``IMPORT_ERROR``
  保留原因；此时 ``import app.main`` 仍然成功，``app.domain``（纯 stdlib+pydantic）
  与 ``tests/selfcheck.py`` 完全不受影响。

接口（对齐 ingest_contracts/transport.py:16-32 的 ``/v1/{stage}`` 约定）::

    POST /v1/filter   body = FilterRequest.model_dump()  ->  FilterResult.model_dump()
    GET  /health
"""

from __future__ import annotations

import logging
from typing import Any

from ingest_contracts import FilterRequest, FilterResult, Warning_

from .domain.service import run_filter
from .settings import ENV_PREFIX, FilterSettings, get_settings

logger = logging.getLogger("filter-service.main")

FASTAPI_AVAILABLE = False
IMPORT_ERROR: str | None = None
FastAPI = None  # type: ignore[assignment]
JSONResponse = None  # type: ignore[assignment]
ValidationError = None  # type: ignore[assignment]

try:  # pragma: no cover - 取决于运行环境是否装了 fastapi
    from fastapi import FastAPI  # type: ignore[no-redef]
    from fastapi.exceptions import RequestValidationError  # noqa: F401
    from fastapi.responses import JSONResponse  # type: ignore[no-redef]
    from pydantic import ValidationError  # type: ignore[no-redef]

    FASTAPI_AVAILABLE = True
except Exception as exc:  # ImportError 及其它环境异常都要能被吞掉
    IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    logger.warning(f"fastapi 不可用，仅 domain 层可用: {IMPORT_ERROR}")


def _failed_result(
    document_id: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造 ``status="failed"`` 的 FilterResult 载荷。"""
    return FilterResult(
        status="failed",
        document_id=document_id,
        elements=[],
        warnings=[
            Warning_(
                stage="filter",
                message=message,
                detail=extra or {},
            )
        ],
    ).model_dump(mode="json")


def create_app(settings: FilterSettings | None = None):
    """构造 FastAPI 应用；fastapi 缺失时抛 RuntimeError。"""
    if not FASTAPI_AVAILABLE:
        raise RuntimeError(
            f"fastapi 不可用（{IMPORT_ERROR}）。"
            f"HTTP 模式需要 `pip install fastapi uvicorn`；"
            f"domain 层（app.domain.service.run_filter）无需 fastapi。"
        )

    settings = settings or get_settings()
    api = FastAPI(
        title="reemoon ingest filter-service",
        version=settings.version,
        description="摄入链路第 2 阶段：清洗 / 截断 / 表格硬校验 / 元数据补全",
    )

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": settings.service_name,
            "version": settings.version,
            "fastapi_available": FASTAPI_AVAILABLE,
            "env_prefix": ENV_PREFIX,
            "config": settings.model_dump(mode="json"),
        }

    @api.post("/v1/filter")
    def filter_elements(request: FilterRequest):
        try:
            result = run_filter(request, settings=settings)
        except ValueError as exc:
            # fail_on_truncate 命中：拒绝静默截断（text_cleaner.py:47-51）
            logger.warning(f"[filter] 拒绝静默截断: {exc}")
            return JSONResponse(
                status_code=422,
                content=_failed_result(
                    request.document_id,
                    str(exc),
                    extra={"reason": "truncate_rejected"},
                ),
            )
        except RuntimeError as exc:
            # 硬校验 3（一进一出）不成立：流程级不变量被破坏
            logger.error(f"[filter] 硬校验失败: {exc}")
            return JSONResponse(
                status_code=500,
                content=_failed_result(
                    request.document_id,
                    str(exc),
                    extra={"reason": "one_to_one_violation"},
                ),
            )
        return JSONResponse(content=result.model_dump(mode="json"))

    return api


app = create_app() if FASTAPI_AVAILABLE else None


def main() -> None:
    """``python -m app.main``：本地起服务（需要 fastapi + uvicorn）。"""
    import uvicorn  # 局部导入：没装 uvicorn 也不影响 import app.main

    settings = get_settings()
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":  # pragma: no cover
    main()


__all__ = [
    "FASTAPI_AVAILABLE",
    "IMPORT_ERROR",
    "app",
    "create_app",
    "main",
]
