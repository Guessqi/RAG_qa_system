"""embed-service 的领域层（纯 Python，无 HTTP / 无数据库依赖）。

用法::

    from app.domain.service import run_embed
    from app.domain.backends import DeterministicStubBackend
    from ingest_contracts import EmbedRequest

    request = EmbedRequest(document_id="d1", inputs=[...])
    result = run_embed(request, backend=DeterministicStubBackend())

模块职责：
  * ``backends.py`` —— ``EmbeddingBackend`` 协议与三个实现（ollama / stub / null）。
  * ``payload.py``  —— ``build_payloads()``：Milvus 行载荷构造（移植 ``_document_to_dict``）。
  * ``service.py``  —— ``run_embed()``：分批、串行、组装 ``EmbedResult``。

本包**只**算向量并产出载荷；不连 Milvus、不连 MySQL、不生成 sparse_vector。
"""

from __future__ import annotations

from typing import Any


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #
class EmbedServiceError(Exception):
    """embed-service 所有可预期错误的基类。"""


class EmbeddingBackendError(EmbedServiceError):
    """后端调用失败（传输错误 / 非 2xx / 响应结构非法 / 重试耗尽）。"""


class BackendNotConfiguredError(EmbedServiceError):
    """未显式配置后端（``NullBackend``）时的 fail-loud 错误。"""


class EmbedDimensionError(EmbedServiceError, ValueError):
    """维度守卫失败：向量维度不是 1024。

    对齐来源 ingest_file.py:118-120 的硬校验语义（``ValueError``）。
    """


class PayloadContractError(EmbedServiceError, ValueError):
    """载荷构造的输入/输出违反契约（数量错位、chunk_id 错位、element_id 非法等）。"""


class SparseVectorInPayloadError(PayloadContractError):
    """载荷里出现了 ``sparse_vector``。

    sparse_vector 必须由 Milvus 服务端 BM25 Function 生成
    （milvus_schema.py:62-69），本服务一旦下发该字段就是契约违规。
    """


_LAZY_EXPORTS = {
    "EmbeddingBackend": ("app.domain.backends", "EmbeddingBackend"),
    "OllamaHttpBackend": ("app.domain.backends", "OllamaHttpBackend"),
    "DeterministicStubBackend": ("app.domain.backends", "DeterministicStubBackend"),
    "NullBackend": ("app.domain.backends", "NullBackend"),
    "build_backend": ("app.domain.backends", "build_backend"),
    "build_payloads": ("app.domain.payload", "build_payloads"),
    "PayloadOptions": ("app.domain.payload", "PayloadOptions"),
    "iter_payload_batches": ("app.domain.payload", "iter_payload_batches"),
    "milvus_pk": ("app.domain.payload", "milvus_pk"),
    "run_embed": ("app.domain.service", "run_embed"),
}

__all__ = [
    "BackendNotConfiguredError",
    "DeterministicStubBackend",
    "EmbedDimensionError",
    "EmbedServiceError",
    "EmbeddingBackend",
    "EmbeddingBackendError",
    "NullBackend",
    "OllamaHttpBackend",
    "PayloadContractError",
    "PayloadOptions",
    "SparseVectorInPayloadError",
    "build_backend",
    "build_payloads",
    "iter_payload_batches",
    "milvus_pk",
    "run_embed",
]


def __getattr__(name: str) -> Any:
    """按需（PEP 562）转发到子模块，避免 domain 包与子模块的循环导入。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(target[0])
    return getattr(module, target[1])
