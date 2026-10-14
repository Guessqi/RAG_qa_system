"""chunk-service 配置。

环境变量前缀与其它服务一致（``INGEST_FILTER_*`` / ``INGEST_EMBED_*``）：
本服务是 **``INGEST_CHUNK_*``**。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| ``INGEST_CHUNK_SPLITTER_BACKEND`` | ``auto`` | ``auto`` / ``llama_index`` / ``fallback``（见 README「如何跑逐字节等价的 splitter」） |
| ``INGEST_CHUNK_ASCII_CHARS_PER_TOKEN`` | ``4`` | 仅降级实现用的 token 近似比例 |
| ``INGEST_CHUNK_HOST`` / ``INGEST_CHUNK_PORT`` | ``0.0.0.0`` / ``10003`` | HTTP 监听 |
| ``INGEST_CHUNK_LOG_LEVEL`` | ``INFO`` | 日志级别 |

为兼容早期版本，无前缀的 ``CHUNK_*`` 旧名仍然被接受（新名优先）。

与单体的差异（**有意为之**）：
  * 单体把 ``TABLE_INGEST_MAX_CHARS`` / ``TABLE_INGEST_NEW_PIPELINE_ENABLED``
    放在 ``app/settings/config.py:276-292`` 的进程级 APP_SETTINGS 里；
    本服务按契约把它们放在 **请求级** ``ChunkRequest`` 上
    （``table_ingest_max_chars`` / ``table_ingest_new_pipeline``），
    这样编排器可以按文档灰度切换，不需要重启服务。
    → 所以这里**不再**保留这两个开关的进程级副本，避免出现"两个真相"。
    （``table_ingest_max_chars`` 的下界保护在 ``service.run_chunk`` 里补回：
     单体是 pydantic ``ge=1200``。）
  * 新增 ``splitter_backend``：生产应装 ``llama-index-core`` 并用 ``auto``；
    ``fallback`` 仅供离线自检（见 README「SentenceSplitter」一节）。
"""

from __future__ import annotations

import os
from typing import Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field

from ingest_contracts import DEFAULT_PORTS, StageName

SplitterBackend = Literal["auto", "llama_index", "fallback"]

_DEFAULT_PORT = DEFAULT_PORTS[StageName.CHUNK]

ENV_PREFIX = "INGEST_CHUNK_"
_LEGACY_ENV_PREFIX = "CHUNK_"


def _env_value(source: Mapping[str, str], name: str) -> str | None:
    """读 ``INGEST_CHUNK_<name>``；缺失时回落到旧名 ``CHUNK_<name>``。"""
    value = source.get(f"{ENV_PREFIX}{name}")
    if value is None:
        value = source.get(f"{_LEGACY_ENV_PREFIX}{name}")
    return value


class ChunkSettings(BaseModel):
    """进程级配置（请求级参数以 :class:`ChunkRequest` 为准）。"""

    model_config = ConfigDict(extra="forbid")

    splitter_backend: SplitterBackend = Field(
        default="auto",
        description="auto=装了 llama-index-core 就用原 SentenceSplitter；fallback=强制降级实现",
    )
    ascii_chars_per_token: int = Field(
        default=4,
        ge=1,
        description="降级 token 近似的 ASCII 字符/token 比例（tiktoken cl100k 约 4）",
    )
    host: str = "0.0.0.0"
    port: int = _DEFAULT_PORT
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ChunkSettings":
        """从环境变量构造（缺省即默认值）。"""
        source = os.environ if env is None else env
        payload: dict[str, object] = {}
        if _env_value(source, "SPLITTER_BACKEND"):
            payload["splitter_backend"] = _env_value(source, "SPLITTER_BACKEND")
        if _env_value(source, "ASCII_CHARS_PER_TOKEN"):
            payload["ascii_chars_per_token"] = int(
                _env_value(source, "ASCII_CHARS_PER_TOKEN")  # type: ignore[arg-type]
            )
        if _env_value(source, "HOST"):
            payload["host"] = _env_value(source, "HOST")
        if _env_value(source, "PORT"):
            payload["port"] = int(_env_value(source, "PORT"))  # type: ignore[arg-type]
        if _env_value(source, "LOG_LEVEL"):
            payload["log_level"] = _env_value(source, "LOG_LEVEL")
        return cls(**payload)


__all__ = ["ChunkSettings", "ENV_PREFIX", "SplitterBackend"]
