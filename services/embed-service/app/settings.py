"""embed-service 运行配置（纯环境变量驱动，无网络、无 IO 探测）。

对齐来源（只读参考）：
  * ``reemoon-ai-sys\\app\\ai\\ingest\\ingest_file.py:78-96``  —— 单例 OllamaEmbedding
    ``model_name="bge-m3:latest"`` + ``base_url=APP_SETTINGS.OLLAMA_URI``，构造后预热一次。
  * ``...\\ingest_file.py:112-130``  —— 维度硬校验：只支持 1024。
  * ``...\\llama_index\\core\\constants.py:8``  —— ``DEFAULT_EMBED_BATCH_SIZE = 10``。
  * ``reemoon-ai-sys\\app\\services\\document_service.py:267``  —— ``MILVUS_BATCH_SIZE = 100``。
  * ``reemoon-ai-sys\\app\\ai\\retrievals\\milvus_schema.py:4``  —— ``DENSE_DIM = 1024``。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

# --------------------------------------------------------------------------- #
# 常量（与来源逐一对齐，不做本地重定义语义）
# --------------------------------------------------------------------------- #
DENSE_DIM = 1024
"""dense 向量维度。来源：milvus_schema.py:4 ``DENSE_DIM = 1024``；只支持这一个值。"""

DEFAULT_EMBED_MODEL = "bge-m3:latest"
"""来源：ingest_file.py:88 ``model_name="bge-m3:latest"``。"""

DEFAULT_EMBED_BATCH_SIZE = 10
"""来源：``llama_index/core/constants.py:8`` DEFAULT_EMBED_BATCH_SIZE = 10。"""

MILVUS_BATCH_SIZE = 100
"""载荷分批大小。来源：document_service.py:267 MILVUS_BATCH_SIZE = 100。"""

DEFAULT_OLLAMA_URI = "http://127.0.0.1:11434"
"""兜底地址；生产必须由环境变量显式覆盖为内网 Ollama 地址。"""

BackendName = Literal["ollama", "openai", "stub", "null"]

_CHUNK_INDEX_MODES = ("parser_element_id", "legacy")

_TRUTHY = frozenset({"1", "true", "yes", "y", "t", "on"})


def _is_truthy(value: object) -> bool:
    """兼容 bool / 1 / "true" / "yes" / "on"。

    来源：ingest_file.py:547-553 ``_is_truthy_metadata_flag``。
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in _TRUTHY


def _env_str(env: Mapping[str, str], *names: str, default: str) -> str:
    for name in names:
        raw = env.get(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return default


def _env_raw(env: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        raw = env.get(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return None


def _env_int(env: Mapping[str, str], *names: str, default: int) -> int:
    raw = _env_raw(env, *names)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _env_float(env: Mapping[str, str], *names: str, default: float) -> float:
    raw = _env_raw(env, *names)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _env_bool(env: Mapping[str, str], *names: str, default: bool) -> bool:
    raw = _env_raw(env, *names)
    if raw is None:
        return default
    return _is_truthy(raw)


class EmbedSettings(BaseModel):
    """向量化服务的全部可调参数。

    ``frozen=True``：配置一经构造即只读，避免运行期被就地改写。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: BackendName = Field(
        default="ollama",
        description="ollama=本地 Ollama；openai=兼容 API；stub=离线伪向量；null=拒绝计算",
    )
    default_model: str = Field(
        default=DEFAULT_EMBED_MODEL,
        description="请求未指定 model 时使用的模型名",
    )
    ollama_uri: str = Field(
        default=DEFAULT_OLLAMA_URI,
        description="Ollama base_url，final endpoint = {ollama_uri}/api/embed",
    )
    api_url: str = Field(default="", description="OpenAI 兼容 API 基址（含 /v1 或供应商前缀）")
    api_key: SecretStr = Field(default=SecretStr(""), description="API Key；本地兼容服务可留空")
    dim: int = Field(default=DENSE_DIM, description="dense 向量维度；只允许 1024")
    batch_size: int = Field(
        default=DEFAULT_EMBED_BATCH_SIZE,
        ge=1,
        le=2048,
        description="一次 HTTP 请求携带的文本条数（对齐 LlamaIndex embed_batch_size）",
    )
    payload_batch_size: int = Field(
        default=MILVUS_BATCH_SIZE,
        ge=1,
        description="payload 分批大小（对齐 document_service.MILVUS_BATCH_SIZE）",
    )
    timeout_s: float = Field(default=60.0, gt=0, description="单次 HTTP 请求超时（秒）")
    max_retries: int = Field(
        default=0,
        ge=0,
        le=10,
        description="失败重试次数；默认 0，因为原实现（LlamaIndex/ollama client）不重试",
    )
    retry_backoff_s: float = Field(
        default=0.5, ge=0, description="重试指数退避基数（秒）：attempt n 等待 backoff * 2**n"
    )
    max_parallel_batches: Literal[1] = Field(
        default=1,
        description="批间并发度。**固定为 1**：原实现批间严格串行（base.py:492-524），此处不得放开",
    )
    warmup: bool = Field(
        default=False,
        description=(
            "是否在启动时预热一次 embedding。原实现（ingest_file.py:91-95）无条件预热；"
            "本服务默认关闭，使进程在 Ollama 不可达时也能启动、/health 与 /v1/model 保持无网络"
        ),
    )
    warmup_text: str = Field(default="warmup", description="对齐 ingest_file.py:93 的预热文本")
    chunk_index_mode: str = Field(
        default="parser_element_id",
        description=(
            "chunk_index 取值模式。parser_element_id=读解析侧 element_id（缺失即拒绝，"
            "对齐 ingest_file.py:561-582）；legacy=用来源自带的 chunk_index"
        ),
    )

    # ------------------------------------------------------------------ #
    # 校验
    # ------------------------------------------------------------------ #
    @field_validator("backend", mode="before")
    @classmethod
    def _normalize_backend(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("dim")
    @classmethod
    def _guard_dim(cls, value: int) -> int:
        """维度硬校验：只支持 1024。

        来源：ingest_file.py:118-120 —— ``if dimension != 1024: raise ValueError(
        f"不支持的 dense 向量维度: {dimension}")``。此处把「请求里传入非 1024 维期望值」
        提前到配置构造期，保证任何入口都无法携带非法维度。
        """
        if value != DENSE_DIM:
            raise ValueError(f"不支持的 dense 向量维度: {value}（仅支持 {DENSE_DIM}）")
        return value

    @field_validator("chunk_index_mode")
    @classmethod
    def _guard_chunk_index_mode(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        if normalized not in _CHUNK_INDEX_MODES:
            raise ValueError(
                f"[embed] 未知 chunk_index_mode={value!r}，可选：{list(_CHUNK_INDEX_MODES)}"
            )
        return normalized

    # ------------------------------------------------------------------ #
    # 环境变量
    # ------------------------------------------------------------------ #
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> EmbedSettings:
        """从环境变量构造配置（默认读 os.environ）。

        环境变量一览（见 README）::

            INGEST_EMBED_BACKEND       ollama | stub | null     默认 ollama
            INGEST_EMBED_MODEL         默认 bge-m3:latest
            INGEST_OLLAMA_URI / OLLAMA_URI
            INGEST_EMBED_DIM           只允许 1024
            INGEST_EMBED_BATCH_SIZE    默认 10
            INGEST_EMBED_PAYLOAD_BATCH_SIZE 默认 100
            INGEST_EMBED_TIMEOUT_S     默认 60
            INGEST_EMBED_MAX_RETRIES   默认 0
            INGEST_EMBED_RETRY_BACKOFF_S 默认 0.5
            INGEST_EMBED_WARMUP        默认 0（关闭）
            INGEST_EMBED_CHUNK_INDEX_MODE 默认 parser_element_id
        """
        source: Mapping[str, str] = os.environ if env is None else env
        return cls(
            backend=_env_str(source, "INGEST_EMBED_BACKEND", default="ollama"),
            default_model=_env_str(source, "INGEST_EMBED_MODEL", default=DEFAULT_EMBED_MODEL),
            api_url=_env_str(source, "INGEST_EMBED_API_URL", default=""),
            api_key=_env_str(source, "INGEST_EMBED_API_KEY", default=""),
            ollama_uri=_env_str(
                source,
                "INGEST_OLLAMA_URI",
                "OLLAMA_URI",
                default=DEFAULT_OLLAMA_URI,
            ),
            dim=_env_int(source, "INGEST_EMBED_DIM", default=DENSE_DIM),
            batch_size=_env_int(
                source, "INGEST_EMBED_BATCH_SIZE", default=DEFAULT_EMBED_BATCH_SIZE
            ),
            payload_batch_size=_env_int(
                source, "INGEST_EMBED_PAYLOAD_BATCH_SIZE", default=MILVUS_BATCH_SIZE
            ),
            timeout_s=_env_float(source, "INGEST_EMBED_TIMEOUT_S", default=60.0),
            max_retries=_env_int(source, "INGEST_EMBED_MAX_RETRIES", default=0),
            retry_backoff_s=_env_float(source, "INGEST_EMBED_RETRY_BACKOFF_S", default=0.5),
            warmup=_env_bool(source, "INGEST_EMBED_WARMUP", default=False),
            chunk_index_mode=_env_str(
                source, "INGEST_EMBED_CHUNK_INDEX_MODE", default="parser_element_id"
            ),
        )

    def resolve_model(self, requested: str | None) -> str:
        """请求级 model 优先，为空回落到服务默认模型（对齐契约 EmbedRequest.model 语义）。"""
        if requested is not None and str(requested).strip() != "":
            return str(requested).strip()
        return self.default_model
