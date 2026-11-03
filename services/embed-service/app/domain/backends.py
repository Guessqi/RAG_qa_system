"""可插拔向量化后端。

协议固定为「一次调用 = 一次后端请求 = 一批文本」，批的切分由 ``service.run_embed``
负责；这与 LlamaIndex ``get_text_embedding_batch`` 的形态一致：

  * ``llama_index/core/base/embeddings/base.py:492-524``
    —— 攒够 ``embed_batch_size``（默认 10，``core/constants.py:8``）就 flush 一次，
    **批间串行 for 循环**，无并发；
  * ``llama_index/embeddings/ollama/base.py:102-110``
    —— flush 时调 ``client.embed(model=..., input=[texts...])``，即一次 HTTP 打一批。

三个实现：
  * ``OllamaHttpBackend``        —— 生产实现，httpx 直连 ``POST {base_url}/api/embed``。
  * ``DeterministicStubBackend`` —— 离线确定性伪向量，**禁止生产**。
  * ``NullBackend``              —— 拒绝计算，强制显式配置。
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

from app.domain import BackendNotConfiguredError, EmbeddingBackendError

log = logging.getLogger("embed_service.backends")

DENSE_DIM = 1024
DEFAULT_EMBED_MODEL = "bge-m3:latest"
STUB_WARNING = (
    "DeterministicStubBackend 产出的是由 SHA-256 派生的确定性**伪向量**，"
    "与 bge-m3 语义无关；仅可用于无网络自检与本地联调，**绝不可用于生产检索**。"
)
NULL_WARNING = (
    "NullBackend 不计算任何向量；仅用于强制显式配置，说明当前进程未配置向量化后端。"
)


@runtime_checkable
class EmbeddingBackend(Protocol):
    """向量化后端协议（结构化子类型，无需继承）。

    ``embed()`` 接收「一批」文本，返回与之等长、顺序一致的向量列表。
    实现**不得**在内部再切批：切批语义由 service 统一控制，便于限流与观测。
    """

    name: str
    model: str
    dim: int

    def embed(self, texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
        """计算一批文本的 dense 向量。空输入必须返回 ``[]``。"""
        ...

    def describe(self) -> dict[str, Any]:
        """机器可读的后端元信息（供 /health、/v1/model 使用，**不得发起网络调用**）。"""
        ...


class _CallStats:
    """后端调用计数，供自检与观测使用（不发网络请求、不影响行为）。"""

    __slots__ = ("calls", "batch_sizes", "texts_total", "models")

    def __init__(self) -> None:
        self.calls = 0
        self.batch_sizes: list[int] = []
        self.texts_total = 0
        self.models: list[str] = []

    def record(self, size: int, model: str) -> None:
        self.calls += 1
        self.batch_sizes.append(size)
        self.texts_total += size
        self.models.append(model)

    def reset(self) -> None:
        self.calls = 0
        self.batch_sizes = []
        self.texts_total = 0
        self.models = []

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "batch_sizes": list(self.batch_sizes),
            "texts_total": self.texts_total,
        }


# --------------------------------------------------------------------------- #
# 1. 生产实现：httpx 直连 Ollama
# --------------------------------------------------------------------------- #
class OllamaHttpBackend:
    """用 httpx 直接调 Ollama ``/api/embed``。

    请求形态与 LlamaIndex ``OllamaEmbedding.get_general_text_embeddings`` 一致
    （``embeddings/ollama/base.py:102-110``）：``{"model": ..., "input": [texts...]}``，
    响应取 ``embeddings`` 字段。

    重试策略：**默认 0 次**（``max_retries=0``）。原实现没有任何重试——LlamaIndex 的
    ``get_text_embedding_batch`` 是裸调用，ollama-python 客户端也不重试；因此默认保持
    「不重试」以免伪装成比原实现更可靠。若要开启，请显式设置
    ``INGEST_EMBED_MAX_RETRIES``，并注意重试会放大内存（整批文本仍在手）与尾延迟。
    """

    name = "ollama"

    def __init__(
        self,
        *,
        model: str = DEFAULT_EMBED_MODEL,
        base_url: str = "http://127.0.0.1:11434",
        dim: int = DENSE_DIM,
        timeout_s: float = 60.0,
        max_retries: int = 0,
        retry_backoff_s: float = 0.5,
        client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self.base_url = _normalize_base_url(base_url)
        self.dim = dim
        self.timeout_s = float(timeout_s)
        self.max_retries = int(max_retries)
        self.retry_backoff_s = float(retry_backoff_s)
        self.stats = _CallStats()
        self._client = client
        self._owns_client = client is None

    # -- 生命周期 ---------------------------------------------------------- #
    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/api/embed"

    def _get_client(self) -> httpx.Client:
        """懒建 client（复用连接池）。构造期**不**发起任何网络调用。"""
        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout_s)
        return self._client

    def close(self) -> None:
        if self._client is not None and self._owns_client:
            self._client.close()
            self._client = None

    # -- 计算 -------------------------------------------------------------- #
    def embed(self, texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
        payload_texts = [str(t) for t in texts]
        if not payload_texts:
            return []

        use_model = model or self.model
        body = {"model": use_model, "input": payload_texts}

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._get_client().post(self.endpoint, json=body)
                response.raise_for_status()
                data = response.json()
            except httpx.HTTPStatusError as exc:
                last_error = exc
                status = exc.response.status_code
                # 只对服务端/限流错误重试；4xx（除 429）是请求本身有问题，重试无意义
                if status < 500 and status != 429:
                    raise EmbeddingBackendError(
                        f"Ollama 返回 {status}：{exc.response.text[:200]!r} "
                        f"(endpoint={self.endpoint}, model={use_model})"
                    ) from exc
            except httpx.HTTPError as exc:
                last_error = exc
            except ValueError as exc:  # json 解析失败
                raise EmbeddingBackendError(
                    f"Ollama 响应不是合法 JSON (endpoint={self.endpoint}, model={use_model})"
                ) from exc
            else:
                vectors = _extract_embeddings(data, endpoint=self.endpoint)
                if len(vectors) != len(payload_texts):
                    raise EmbeddingBackendError(
                        f"Ollama 返回向量条数与输入不一致：input={len(payload_texts)}, "
                        f"embeddings={len(vectors)} (endpoint={self.endpoint})"
                    )
                self.stats.record(len(payload_texts), use_model)
                return vectors

            if attempt < self.max_retries:
                delay = self.retry_backoff_s * (2**attempt)
                log.warning(
                    "[embed] 第 %d 次调用失败，%.2fs 后重试：%s", attempt + 1, delay, last_error
                )
                if delay > 0:
                    time.sleep(delay)

        raise EmbeddingBackendError(
            f"Ollama 调用失败（已重试 {self.max_retries} 次）：{last_error!r} "
            f"(endpoint={self.endpoint}, model={use_model})"
        ) from last_error

    def warmup(self, text: str = "warmup") -> bool:
        """预热：算一次并**吞掉异常**。

        对齐 ingest_file.py:91-95 —— ``try: model.get_text_embedding("warmup")
        except Exception: pass``。返回是否预热成功（原实现不返回，仅用于日志）。
        """
        try:
            self.embed([text])
            log.info("[embed] 预热成功：model=%s endpoint=%s", self.model, self.endpoint)
            return True
        except Exception as exc:  # noqa: BLE001 —— 与原实现一致，预热失败不得阻断启动
            log.warning("[embed] 预热失败（已忽略）：%r", exc)
            return False

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "model": self.model,
            "dim": self.dim,
            "endpoint": self.endpoint,
            "timeout_s": self.timeout_s,
            "max_retries": self.max_retries,
            "retry_backoff_s": self.retry_backoff_s,
            "is_stub": False,
            "production_safe": True,
            "warning": None,
            "stats": self.stats.as_dict(),
        }


def _normalize_base_url(base_url: str) -> str:
    normalized = str(base_url or "").strip().rstrip("/")
    # 容忍误配成 ".../api" 或 ".../api/embed"
    for suffix in ("/api/embed", "/api"):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
            break
    return normalized


class OpenAIHttpBackend(OllamaHttpBackend):
    """OpenAI 兼容 embeddings；本地 vLLM 等可不带 Key，云端携带 Bearer。"""
    name = 'openai'

    def __init__(self, *, api_key: str = '', **kwargs):
        # Ollama 的 URL 归一化不能用于供应商路径。
        base_url = str(kwargs.pop('base_url')).strip().rstrip('/')
        if not base_url.startswith(('http://', 'https://')):
            raise ValueError('INGEST_EMBED_API_URL 必须是 HTTP(S) 基址')
        if base_url.endswith('/embeddings'):
            base_url = base_url[:-len('/embeddings')]
        super().__init__(base_url=base_url, **kwargs)
        self.base_url = base_url
        self._api_key = api_key

    @property
    def endpoint(self) -> str:
        return self.base_url + '/embeddings'

    def embed(self, texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
        if not texts:
            return []
        chosen = model or self.model
        headers = {'Authorization': 'Bearer ' + self._api_key} if self._api_key else {}
        for attempt in range(self.max_retries + 1):
            try:
                response = self._get_client().post(self.endpoint, headers=headers,
                    json={'model': chosen, 'input': list(texts), 'encoding_format': 'float'})
                response.raise_for_status()
                rows = response.json().get('data')
                if not isinstance(rows, list) or len(rows) != len(texts):
                    raise ValueError('vector count mismatch')
                indexes = [row.get('index') for row in rows]
                if any(type(index) is not int for index in indexes) or sorted(indexes) != list(range(len(texts))):
                    raise ValueError('vector indexes invalid')
                vectors = [[float(x) for x in row['embedding']] for row in sorted(rows, key=lambda row: row['index'])]
                if any(len(v) != self.dim or any(not math.isfinite(x) for x in v) for v in vectors):
                    raise ValueError('vector dimension or values invalid')
                self.stats.record(len(texts), chosen)
                return vectors
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if (status < 500 and status != 429) or attempt >= self.max_retries:
                    raise EmbeddingBackendError(f'模型 API 返回 HTTP {status}；检查权限、模型和密钥') from None
            except httpx.HTTPError:
                if attempt >= self.max_retries:
                    raise EmbeddingBackendError('模型 API 连接失败或超时') from None
            except (ValueError, TypeError, KeyError, AttributeError):
                raise EmbeddingBackendError('模型 API 向量响应无效：请核对条数、索引和 1024 维要求') from None
            if self.retry_backoff_s:
                time.sleep(self.retry_backoff_s * (2 ** attempt))
        raise EmbeddingBackendError('模型 API 调用失败')


def _extract_embeddings(data: Any, *, endpoint: str) -> list[list[float]]:
    """从 Ollama ``/api/embed`` 响应中取 ``embeddings`` 字段。"""
    if not isinstance(data, dict):
        raise EmbeddingBackendError(f"Ollama 响应结构非法（非对象）：{type(data).__name__}")
    raw = data.get("embeddings")
    if raw is None:
        raise EmbeddingBackendError(
            f"Ollama 响应缺少 embeddings 字段 (endpoint={endpoint}, keys={sorted(data)})"
        )
    if not isinstance(raw, list):
        raise EmbeddingBackendError(f"Ollama embeddings 字段不是数组：{type(raw).__name__}")
    vectors: list[list[float]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, (list, tuple)):
            raise EmbeddingBackendError(
                f"Ollama embeddings[{index}] 不是数组：{type(item).__name__}"
            )
        vectors.append([float(x) for x in item])
    return vectors


# --------------------------------------------------------------------------- #
# 2. 离线实现：确定性伪向量（禁止生产）
# --------------------------------------------------------------------------- #
class DeterministicStubBackend:
    """离线 stub：由文本 SHA-256 派生**确定性 1024 维伪向量**并做 L2 归一化。

    用途：无网络自检、本地联调、契约/载荷回归。**绝不可用于生产检索**——
    向量与 bge-m3 语义无关，检索结果无意义。

    向量可由 4 字节大端无符号整数映射到 [-1, 1] 后归一化得到，实现为纯整数运算，
    因此在任何 Python / 平台上结果逐位一致（不依赖 numpy 版本或浮点库行为）。
    """

    name = "stub"
    is_stub = True

    def __init__(self, *, model: str = DEFAULT_EMBED_MODEL, dim: int = DENSE_DIM) -> None:
        if dim != DENSE_DIM:
            raise ValueError(f"不支持的 dense 向量维度: {dim}（仅支持 {DENSE_DIM}）")
        self.model = model
        self.dim = dim
        self.stats = _CallStats()

    def embed(self, texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
        items = [str(t) for t in texts]
        use_model = model or self.model
        self.stats.record(len(items), use_model)
        return [self.vector_for(text) for text in items]

    def vector_for(self, text: str) -> list[float]:
        """确定性伪向量（同一文本恒等，不同文本几乎必然不同）。"""
        return deterministic_stub_vector(text, self.dim)

    def warmup(self, text: str = "warmup") -> bool:
        self.embed([text])
        return True

    def close(self) -> None:  # 与 OllamaHttpBackend 接口对齐
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "model": self.model,
            "dim": self.dim,
            "endpoint": "stub://deterministic-sha256",
            "is_stub": True,
            "production_safe": False,
            "warning": STUB_WARNING,
            "stats": self.stats.as_dict(),
        }


def deterministic_stub_vector(text: str, dim: int = DENSE_DIM) -> list[float]:
    """SHA-256 扩展 → 大端 uint32 → [-1, 1] → L2 归一化。"""
    needed = dim * 4
    raw = bytearray()
    counter = 0
    prefix = "embed-service-stub-v1|"
    while len(raw) < needed:
        raw.extend(hashlib.sha256(f"{prefix}{counter}|{text}".encode("utf-8")).digest())
        counter += 1

    values: list[float] = []
    scale = float(0xFFFFFFFF)
    for index in range(dim):
        chunk = bytes(raw[index * 4 : index * 4 + 4])
        unsigned = int.from_bytes(chunk, byteorder="big", signed=False)
        values.append((unsigned / scale) * 2.0 - 1.0)

    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0.0:  # 实际不可能，兜底避免除零
        values[0] = 1.0
        norm = 1.0
    return [value / norm for value in values]


# --------------------------------------------------------------------------- #
# 3. 空实现：强制显式配置
# --------------------------------------------------------------------------- #
class NullBackend:
    """不做任何计算，直接报错。用于「宁可失败也不要算错」的部署形态。"""

    name = "null"
    is_stub = False

    def __init__(self, *, model: str = DEFAULT_EMBED_MODEL, dim: int = DENSE_DIM) -> None:
        self.model = model
        self.dim = dim
        self.stats = _CallStats()

    def embed(self, texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
        raise BackendNotConfiguredError(
            "NullBackend 已选中（INGEST_EMBED_BACKEND=null）：未显式配置向量化后端，拒绝计算。"
            "请设置 INGEST_EMBED_BACKEND=ollama（生产）或 =stub（仅离线自检）。"
        )

    def warmup(self, text: str = "warmup") -> bool:
        return False

    def close(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "model": self.model,
            "dim": self.dim,
            "endpoint": None,
            "is_stub": False,
            "production_safe": False,
            "warning": NULL_WARNING,
            "stats": self.stats.as_dict(),
        }


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #
def build_backend(settings: Any) -> EmbeddingBackend:
    """按 ``EmbedSettings.backend`` 构造后端；构造期不发起网络调用。"""
    name = getattr(settings, "backend", "ollama")
    model = getattr(settings, "default_model", DEFAULT_EMBED_MODEL)
    dim = int(getattr(settings, "dim", DENSE_DIM))

    if name == "stub":
        log.warning("[embed] 使用 DeterministicStubBackend：%s", STUB_WARNING)
        return DeterministicStubBackend(model=model, dim=dim)
    if name == "null":
        return NullBackend(model=model, dim=dim)
    if name == 'openai':
        key = getattr(settings, 'api_key', '')
        return OpenAIHttpBackend(model=model, dim=dim,
            base_url=getattr(settings, 'api_url', ''),
            api_key=key.get_secret_value() if hasattr(key, 'get_secret_value') else str(key),
            timeout_s=settings.timeout_s, max_retries=settings.max_retries,
            retry_backoff_s=settings.retry_backoff_s)
    if name == "ollama":
        return OllamaHttpBackend(
            model=model,
            base_url=getattr(settings, "ollama_uri", "http://127.0.0.1:11434"),
            dim=dim,
            timeout_s=float(getattr(settings, "timeout_s", 60.0)),
            max_retries=int(getattr(settings, "max_retries", 0)),
            retry_backoff_s=float(getattr(settings, "retry_backoff_s", 0.5)),
        )
    raise ValueError(f"未知 INGEST_EMBED_BACKEND={name!r}，可选：ollama | openai | stub | null")
