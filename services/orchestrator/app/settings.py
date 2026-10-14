"""编排器配置：全部来自环境变量（前缀 INGEST_）。"""

from __future__ import annotations

import os
from dataclasses import dataclass

from ingest_contracts import DEFAULT_PORTS, StageName


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class OrchestratorSettings:
    transport_mode: str = "http"
    host: str = "127.0.0.1"
    parse_url: str = ""
    parse_path: str = "/api/v1/extractor"
    filter_url: str = ""
    chunk_url: str = ""
    embed_url: str = ""
    redis_url: str = ""
    max_attempts: int = 1
    retry_backoff_seconds: float = 1.0
    service_port: int = 10000
    fail_on_required_warning: bool = True
    stop_on_stage_error: bool = True
    unify_parser_chunking: bool = True
    parser_chunk_max_chars: int = 1000
    chunk_index_mode: str = "parser_element_id"
    table_ingest_new_pipeline: bool = True
    table_ingest_max_chars: int = 4000
    embed_batch_size: int | None = None
    embed_model: str = ""
    timeouts: dict[StageName, float] | None = None

    @classmethod
    def from_env(cls) -> OrchestratorSettings:
        return cls(
            transport_mode=_env("INGEST_TRANSPORT", "http"),
            host=_env("INGEST_SERVICE_HOST", "127.0.0.1"),
            parse_url=_env("INGEST_PARSE_URL"),
            parse_path=_env("INGEST_PARSE_PATH", "/api/v1/extractor"),
            filter_url=_env("INGEST_FILTER_URL"),
            chunk_url=_env("INGEST_CHUNK_URL"),
            embed_url=_env("INGEST_EMBED_URL"),
            redis_url=_env("INGEST_REDIS_URL"),
            max_attempts=_env_int("INGEST_MAX_ATTEMPTS", 1),
            retry_backoff_seconds=_env_float("INGEST_RETRY_BACKOFF_SECONDS", 1.0),
            service_port=_env_int("INGEST_ORCHESTRATOR_PORT", 10000),
            fail_on_required_warning=_env_bool("INGEST_FAIL_ON_REQUIRED_WARNING", True),
            stop_on_stage_error=_env_bool("INGEST_STOP_ON_STAGE_ERROR", True),
            unify_parser_chunking=_env_bool("INGEST_UNIFY_PARSER_CHUNKING", True),
            parser_chunk_max_chars=_env_int("INGEST_PARSER_CHUNK_MAX_CHARS", 1000),
            chunk_index_mode=_env("INGEST_CHUNK_INDEX_MODE", "parser_element_id"),
            table_ingest_new_pipeline=_env_bool("INGEST_TABLE_NEW_PIPELINE", True),
            table_ingest_max_chars=_env_int("INGEST_TABLE_MAX_CHARS", 4000),
            embed_batch_size=_env_int("INGEST_EMBED_BATCH_SIZE", 0) or None,
            embed_model=_env("INGEST_EMBED_MODEL"),
            timeouts={
                StageName.PARSE: _env_float(
                    "INGEST_PARSE_TIMEOUT", 1800.0
                ),  # 对齐 FILE_PARSER_API_READ_TIMEOUT
                StageName.FILTER: _env_float("INGEST_FILTER_TIMEOUT", 300.0),
                StageName.CHUNK: _env_float("INGEST_CHUNK_TIMEOUT", 600.0),
                StageName.EMBED: _env_float("INGEST_EMBED_TIMEOUT", 600.0),
            },
        )

    def default_urls(self) -> dict[StageName, str]:
        return {
            StageName.PARSE: self.parse_url
            or f"http://{self.host}:{DEFAULT_PORTS[StageName.PARSE]}",
            StageName.FILTER: self.filter_url
            or f"http://{self.host}:{DEFAULT_PORTS[StageName.FILTER]}",
            StageName.CHUNK: self.chunk_url
            or f"http://{self.host}:{DEFAULT_PORTS[StageName.CHUNK]}",
            StageName.EMBED: self.embed_url
            or f"http://{self.host}:{DEFAULT_PORTS[StageName.EMBED]}",
        }
