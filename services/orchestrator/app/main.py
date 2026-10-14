"""编排器 HTTP 入口。

需要 fastapi/uvicorn（保护性导入）：domain 逻辑与自检不依赖它们。
"""

from __future__ import annotations

import logging
from typing import Any

from ingest_contracts import IngestOptions, IngestResult, StageName, TransportError

from .pipeline import IngestPipeline, PipelineSettings
from .settings import OrchestratorSettings
from .transport import build_endpoints, build_transport

logger = logging.getLogger(__name__)

_settings = OrchestratorSettings.from_env()


def build_pipeline() -> IngestPipeline:
    endpoints = build_endpoints(
        parse=_settings.default_urls()[StageName.PARSE],
        filter_=_settings.default_urls()[StageName.FILTER],
        chunk=_settings.default_urls()[StageName.CHUNK],
        embed=_settings.default_urls()[StageName.EMBED],
        timeouts=_settings.timeouts or {},
        parse_path=_settings.parse_path,
    )
    transport = build_transport(
        _settings.transport_mode,
        endpoints,
        redis_url=_settings.redis_url or None,
        max_attempts=_settings.max_attempts,
        retry_backoff_seconds=_settings.retry_backoff_seconds,
    )
    return IngestPipeline(
        transport,
        PipelineSettings(
            fail_on_required_warning=_settings.fail_on_required_warning,
            stop_on_stage_error=_settings.stop_on_stage_error,
            unify_parser_chunking=_settings.unify_parser_chunking,
            parser_chunk_max_chars=_settings.parser_chunk_max_chars,
            chunk_index_mode=_settings.chunk_index_mode,
            table_ingest_new_pipeline=_settings.table_ingest_new_pipeline,
            table_ingest_max_chars=_settings.table_ingest_max_chars,
            embed_batch_size=_settings.embed_batch_size,
            embed_model=_settings.embed_model or None,
        ),
    )


try:  # pragma: no cover - 取决于是否装了 fastapi
    from fastapi import FastAPI, File, Form, HTTPException, UploadFile

    app = FastAPI(title="ingest-orchestrator", version="0.1.0")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "transport": _settings.transport_mode,
            "endpoints": {k.value: v for k, v in _settings.default_urls().items()},
        }

    @app.post("/v1/ingest", response_model=IngestResult)
    async def ingest(
        file: UploadFile = File(...),
        document_id: str = Form(...),
        business_domain_code: str | None = Form(default=None),
        kb_code: str | None = Form(default=None),
        level: int = Form(default=1),
        disabled: int = Form(default=1),
        is_deleted: int = Form(default=0),
        enable_filter: bool = Form(default=True),
        enable_chunk: bool = Form(default=True),
        enable_embed: bool = Form(default=True),
    ) -> IngestResult:
        content = await file.read()
        filename = file.filename or "unnamed"
        file_type = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        pipeline = build_pipeline()
        try:
            return await pipeline.run_file(
                filename=filename,
                file_type=file_type,
                content=content,
                options=IngestOptions(
                    document_id=document_id,
                    file_name=filename,
                    business_domain_code=business_domain_code,
                    kb_code=kb_code,
                    level=level,
                    disabled=disabled,
                    is_deleted=is_deleted,
                    enable_filter=enable_filter,
                    enable_chunk=enable_chunk,
                    enable_embed=enable_embed,
                    chunk_index_mode=_settings.chunk_index_mode,
                    table_ingest_new_pipeline=_settings.table_ingest_new_pipeline,
                ),
            )
        except TransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await pipeline._transport.aclose()  # noqa: SLF001 - 编排器自持传输

except ImportError:  # pragma: no cover
    app = None  # type: ignore[assignment]
    logger.info("未安装 fastapi，编排器仅提供 domain 能力（build_pipeline 可用）")
