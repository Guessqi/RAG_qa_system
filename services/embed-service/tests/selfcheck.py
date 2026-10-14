"""embed-service 自检（不依赖 pytest、不依赖 fastapi、**不联网**）。

运行::

    $env:PYTHONPATH='D:\\Work\\dshwork\\reemoon-ingest-microservices\\packages\\ingest_contracts\\src;D:\\Work\\dshwork\\reemoon-ingest-microservices\\services\\embed-service'
    & 'D:\\CompilePackage\\conda\\python.exe' -m tests.selfcheck

覆盖：
  1. DeterministicStubBackend：同文本两次完全相同 / 不同文本不同 / 维度 1024 / L2 范数 ≈ 1
  2. 批量语义：11 条 + batch_size=10 → 恰好 2 次后端调用，批大小 [10, 1]（批间串行）
  3. EmbedRequest.model 为空 → 服务默认模型 bge-m3:latest
  4. 载荷：id == milvus_id、vector 长度 1024、无 sparse_vector、created_at 格式
  5. 空值可选字段不下发：parent_id/tags/metadata 键不存在
  6. level/disabled/is_deleted 的 int 化与默认值（1/1/0）
  7. 载荷分批：250 条 → 3 批（100/100/50）
  8. 维度守卫：非 1024 维期望值 / 后端返回非 1024 维 → 明确报错
  9. 附加：无网络（构造 + /health + /v1/model 零调用）、NullBackend fail-loud、
     保护性导入（无 fastapi 时 create_app 给出安装提示）、sparse_vector 注入必须报错
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import traceback
from datetime import datetime
from typing import Any, Callable

import httpx

# Windows 控制台默认 GBK，中文会乱码；在 import app.* （其导入期会打日志）之前强制 UTF-8
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):  # pragma: no cover - 重定向流可能不支持
            pass

from ingest_contracts import Chunk, EmbedInput, EmbedRequest, Vector

from app.domain import (
    BackendNotConfiguredError,
    EmbedDimensionError,
    EmbeddingBackendError,
    NullBackend,
    PayloadContractError,
    SparseVectorInPayloadError,
    build_backend,
    build_payloads,
    iter_payload_batches,
    milvus_pk,
    run_embed,
)
from app.domain.backends import (
    DENSE_DIM,
    STUB_WARNING,
    DeterministicStubBackend,
    OllamaHttpBackend,
)
from app.domain.payload import (
    CREATED_AT_FORMAT,
    MILVUS_BATCH_SIZE,
    PayloadOptions,
    assert_no_sparse_vector,
    payload_batch_sizes,
)
from app.main import (
    FASTAPI_AVAILABLE,
    embed_from_mapping,
    health_payload,
    model_payload,
    reset_singletons,
)
from app.settings import DEFAULT_EMBED_MODEL, EmbedSettings

DEFAULT_MODEL = "bge-m3:latest"
CREATED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

_RESULTS: list[tuple[bool, str, str]] = []


# --------------------------------------------------------------------------- #
# 极简断言 / 用例框架
# --------------------------------------------------------------------------- #
def check(name: str, fn: Callable[[], Any]) -> None:
    try:
        detail = fn()
    except Exception as exc:  # noqa: BLE001 - 自检需要看到真实异常
        _RESULTS.append((False, name, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name}\n       {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=4)
        return
    text = "" if detail is None else f"  -> {detail}"
    _RESULTS.append((True, name, text))
    print(f"[PASS] {name}{text}")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def expect_raises(exc_type: type[BaseException], fn: Callable[[], Any]) -> str:
    try:
        fn()
    except exc_type as exc:
        return f"{type(exc).__name__}: {exc}"
    except BaseException as exc:  # noqa: BLE001
        raise AssertionError(
            f"期望抛出 {exc_type.__name__}，实际抛出 {type(exc).__name__}: {exc}"
        ) from exc
    raise AssertionError(f"期望抛出 {exc_type.__name__}，但没有任何异常")


def make_request(
    count: int,
    *,
    batch_size: int | None = None,
    model: str | None = None,
    document_id: str = "doc-selfcheck",
    prefix: str = "text",
) -> EmbedRequest:
    return EmbedRequest(
        document_id=document_id,
        model=model,
        batch_size=batch_size,
        inputs=[
            EmbedInput(chunk_id=f"c{index:04d}", dense_text=f"{prefix}-{index}")
            for index in range(count)
        ],
    )


def stub_settings(**overrides: Any) -> EmbedSettings:
    base: dict[str, Any] = {"backend": "stub", "default_model": DEFAULT_MODEL}
    base.update(overrides)
    return EmbedSettings(**base)


def chunk_fixture(
    index: int,
    *,
    chunk_index: int | None = None,
    milvus_id: int | None = None,
    element_type: str = "text",
    text: str | None = None,
    dense_text: str | None = None,
    metadata: dict[str, Any] | None = None,
    collection: str = "reemoon_ai_text",
    **extra: Any,
) -> Chunk:
    """构造一个契约 Chunk（字段与 chunk-service 的产物一致）。

    ``**extra`` 透传 Chunk 的其余顶层字段（``level`` / ``disabled`` / ``is_deleted`` /
    ``kb_code`` / ``doc_id`` / ``source`` / ``parent_id`` / ``tags`` / ``created_at``）。
    """
    return Chunk(
        chunk_id=f"c{index:04d}",
        milvus_id=900000 + index if milvus_id is None else milvus_id,
        collection=collection,
        element_type=element_type,
        chunk_index=index if chunk_index is None else chunk_index,
        text=f"body-{index}" if text is None else text,
        dense_text=f"text-{index}" if dense_text is None else dense_text,
        metadata=dict(metadata or {}),
        **extra,
    )


def chunks_request(
    chunks: list[Chunk],
    *,
    order: list[str] | None = None,
    document_id: str = "doc-chunks",
    batch_size: int | None = None,
    inputs_dense_text: dict[str, str] | None = None,
) -> EmbedRequest:
    """由 Chunk 列表构造「inputs + chunks 同时下发」的请求（= 编排器形态）。

    ``order`` 用于打乱 inputs 顺序，验证按 chunk_id 对齐（而非按位置）。
    """
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    ids = list(order) if order is not None else [chunk.chunk_id for chunk in chunks]
    override = inputs_dense_text or {}
    return EmbedRequest(
        document_id=document_id,
        batch_size=batch_size,
        inputs=[
            EmbedInput(
                chunk_id=cid,
                dense_text=override.get(cid, by_id[cid].dense_text),
            )
            for cid in ids
        ],
        chunks=chunks,
    )


def rich_chunks_info(count: int, *, element_type: str = "text") -> list[dict[str, Any]]:
    return [
        {
            "chunk_id": f"c{index:04d}",
            "milvus_id": 900000 + index,
            "text": f"body-{index}",
            "dense_text": f"text-{index}",
            "doc_id": "doc-selfcheck",
            "element_id": str(index),
            "element_type": element_type,
            "chunk_index": index,
            "kb_code": "kb-1",
            "source": "unit-test.pdf",
            "level": "3",
            "disabled": "0",
            "is_deleted": "0",
            "parent_id": None,
            "tags": [],
            "metadata": {},
            "original_type": "NarrativeText",
        }
        for index in range(count)
    ]


# --------------------------------------------------------------------------- #
# 1. stub 向量
# --------------------------------------------------------------------------- #
def t_stub_deterministic_same() -> str:
    backend = DeterministicStubBackend()
    first = backend.vector_for("同一段文本")
    second = backend.vector_for("同一段文本")
    expect(first == second, "同一文本两次得到的向量必须逐位相同")
    expect(len(first) == DENSE_DIM, f"维度应为 {DENSE_DIM}，实际 {len(first)}")
    return f"identical={first[:3]!r}... dim={len(first)}"


def t_stub_different_texts() -> str:
    backend = DeterministicStubBackend()
    a = backend.vector_for("alpha")
    b = backend.vector_for("beta")
    expect(a != b, "不同文本必须得到不同向量")
    diff = sum(1 for x, y in zip(a, b) if x != y)
    return f"diff_positions={diff}/{DENSE_DIM}"


def t_stub_normalized() -> str:
    backend = DeterministicStubBackend()
    for text in ("", "中文文本 ~!@#", "x" * 5000):
        vec = backend.vector_for(text)
        norm = math.sqrt(sum(v * v for v in vec))
        expect(
            math.isclose(norm, 1.0, rel_tol=1e-9, abs_tol=1e-12),
            f"L2 范数应约为 1，实际 {norm!r}（text len={len(text)}）",
        )
    vec = backend.vector_for("norm-check")
    return f"L2={math.sqrt(sum(v * v for v in vec)):.15f} (dim={len(vec)})"


# --------------------------------------------------------------------------- #
# 2. 批量语义
# --------------------------------------------------------------------------- #
def t_batch_semantics_2_calls() -> str:
    backend = DeterministicStubBackend()
    request = make_request(11, batch_size=10)
    result = run_embed(request, backend=backend, settings=stub_settings())

    expect(backend.stats.calls == 2, f"应恰好 2 次调用，实际 {backend.stats.calls}")
    expect(
        backend.stats.batch_sizes == [10, 1],
        f"批大小应为 [10, 1]，实际 {backend.stats.batch_sizes}",
    )
    expect(len(result.vectors) == 11, f"向量数应为 11，实际 {len(result.vectors)}")
    expect(
        [v.chunk_id for v in result.vectors] == [f"c{i:04d}" for i in range(11)],
        "向量必须与输入顺序严格对齐",
    )
    info = _batch_warning(result)
    expect(info["embed_calls"] == 2, f"告警里的 embed_calls 应为 2，实际 {info['embed_calls']}")
    expect(
        info["max_parallel_batches"] == 1,
        "批间并发度必须固定为 1（串行，对齐 base.py:492-524）",
    )
    return f"calls={backend.stats.calls}, batch_sizes={backend.stats.batch_sizes}, serial=true"


def t_batch_default_size_10() -> str:
    backend = DeterministicStubBackend()
    run_embed(make_request(25), backend=backend, settings=stub_settings())
    expect(
        backend.stats.batch_sizes == [10, 10, 5],
        f"默认批大小应为 10，实际 {backend.stats.batch_sizes}",
    )
    return f"batch_sizes={backend.stats.batch_sizes} (DEFAULT_EMBED_BATCH_SIZE=10)"


def t_request_batch_size_overrides_settings() -> str:
    backend = DeterministicStubBackend()
    run_embed(make_request(7, batch_size=3), backend=backend, settings=stub_settings(batch_size=10))
    expect(
        backend.stats.batch_sizes == [3, 3, 1],
        f"请求级 batch_size 应生效，实际 {backend.stats.batch_sizes}",
    )
    return f"batch_sizes={backend.stats.batch_sizes}"


# --------------------------------------------------------------------------- #
# 3. 默认模型
# --------------------------------------------------------------------------- #
def t_default_model() -> str:
    backend = DeterministicStubBackend()
    result = run_embed(make_request(2), backend=backend, settings=stub_settings())
    expect(
        result.model == DEFAULT_MODEL,
        f"EmbedRequest.model 为空时应用服务默认模型 {DEFAULT_MODEL}，实际 {result.model!r}",
    )
    expect(result.dim == DENSE_DIM, f"dim 应为 {DENSE_DIM}，实际 {result.dim}")
    return f"model={result.model!r}, dim={result.dim}"


def t_explicit_model_wins() -> str:
    backend = DeterministicStubBackend()
    result = run_embed(
        make_request(1, model="custom-embed:latest"),
        backend=backend,
        settings=stub_settings(),
    )
    expect(result.model == "custom-embed:latest", f"请求级 model 应生效，实际 {result.model!r}")
    expect(
        backend.stats.models == ["custom-embed:latest"],
        f"后端应收到请求级模型名，实际 {backend.stats.models}",
    )
    return f"model={result.model!r}"


def t_env_default_model() -> str:
    settings = EmbedSettings.from_env({"INGEST_EMBED_BACKEND": "stub"})
    expect(settings.backend == "stub", f"env backend 应为 stub，实际 {settings.backend}")
    expect(
        settings.default_model == DEFAULT_MODEL,
        f"env 缺省模型应为 {DEFAULT_MODEL}，实际 {settings.default_model}",
    )
    default_settings = EmbedSettings.from_env({})
    expect(
        default_settings.backend == "ollama",
        f"未设置 env 时默认后端必须是 ollama，实际 {default_settings.backend}",
    )
    return (
        f"from_env({{}})->backend={default_settings.backend}; "
        f"from_env({{INGEST_EMBED_BACKEND: stub}})->backend={settings.backend}"
    )


# --------------------------------------------------------------------------- #
# 4. 载荷字段
# --------------------------------------------------------------------------- #
def t_payload_core_fields() -> str:
    backend = DeterministicStubBackend()
    chunks = rich_chunks_info(3)
    result = run_embed(
        make_request(3), backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    expect(len(result.payloads) == 3, f"载荷数应为 3，实际 {len(result.payloads)}")
    for index, payload in enumerate(result.payloads):
        expect(
            payload["id"] == chunks[index]["milvus_id"],
            f"id 应等于来源 milvus_id：{payload['id']} != {chunks[index]['milvus_id']}",
        )
        expect(len(payload["vector"]) == DENSE_DIM, f"vector 维度应为 {DENSE_DIM}")
        expect("sparse_vector" not in payload, "载荷不得包含 sparse_vector 键")
        expect(
            CREATED_AT_RE.match(payload["created_at"]) is not None,
            f"created_at 格式应为 YYYY-MM-DD HH:MM:SS，实际 {payload['created_at']!r}",
        )
        datetime.strptime(payload["created_at"], CREATED_AT_FORMAT)
        expect(payload["text"] == f"body-{index}", f"text 应为正文，实际 {payload['text']!r}")
        expect(payload["chunk_index"] == index, f"chunk_index 应为 {index}")
        expect(payload["element_type"] == "text", "element_type 应为 text")
        expect(payload["kb_code"] == "kb-1", f"kb_code 应为 kb-1，实际 {payload['kb_code']!r}")
        expect(
            payload["metadata"].get("original_type") == "NarrativeText",
            f"非保留字段应收进 metadata，实际 {payload['metadata']}",
        )
        expect("element_id" not in payload, "element_id 不得出现在载荷顶层")
        expect("sparse_vector" not in payload.get("metadata", {}), "metadata 不得含 sparse_vector")
    return (
        f"payloads={len(result.payloads)}, fields={sorted(result.payloads[0])}, "
        f"id/vector/created_at OK"
    )


def t_payload_id_derived_from_chunk_id() -> str:
    backend = DeterministicStubBackend()
    # 来源没有 milvus_id：必须由 chunk_id 确定性推导（chunk_identity.milvus_pk）
    chunks = [{"chunk_id": "c0000", "dense_text": "text-0", "text": "body-0", "chunk_index": 0}]
    result = run_embed(
        make_request(1), backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    expected = milvus_pk("c0000")
    expect(
        result.payloads[0]["id"] == expected,
        f"id 应由 chunk_id 推导为 {expected}，实际 {result.payloads[0]['id']}",
    )
    expect(0 <= expected <= 2**63 - 1, "milvus_pk 必须落在 INT64 正区间")
    return f"chunk_id=c0000 -> id={expected}"


def t_payload_optional_fields_dropped() -> str:
    backend = DeterministicStubBackend()
    chunks = [
        {
            "chunk_id": "c0000",
            "milvus_id": 1,
            "text": "body-0",
            "dense_text": "text-0",
            "parent_id": None,
            "tags": [],
            "metadata": {},
            "chunk_index": 0,
        }
    ]
    result = run_embed(
        make_request(1), backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    payload = result.payloads[0]
    for key in ("parent_id", "tags", "metadata"):
        expect(key not in payload, f"空值可选字段 {key!r} 不得下发，实际 {payload.get(key)!r}")
    return f"keys={sorted(payload)}"


def t_payload_optional_fields_kept_when_nonempty() -> str:
    backend = DeterministicStubBackend()
    chunks = [
        {
            "chunk_id": "c0000",
            "milvus_id": 1,
            "text": "body-0",
            "dense_text": "text-0",
            "parent_id": "p-1",
            "tags": ["a", "b"],
            "metadata": {"k": "v"},
            "level": 5,
            "chunk_index": 0,
        }
    ]
    result = run_embed(
        make_request(1), backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    payload = result.payloads[0]
    expect(payload["parent_id"] == "p-1", "非空 parent_id 应下发")
    expect(payload["tags"] == ["a", "b"], "非空 tags 应下发")
    expect(payload["metadata"].get("k") == "v", "非空 metadata 应下发")
    expect(payload["level"] == 5, f"level 应为 5，实际 {payload['level']}")
    return f"parent_id/tags/metadata/level 均下发：{payload['tags']}, level={payload['level']}"


def t_payload_int_defaults() -> str:
    backend = DeterministicStubBackend()
    chunks = [
        {
            "chunk_id": "c0000",
            "milvus_id": 1,
            "text": "body-0",
            "dense_text": "text-0",
            "level": "3",
            "disabled": "0",
            "is_deleted": "1",
            "chunk_index": 0,
        },
        {
            "chunk_id": "c0001",
            "milvus_id": 2,
            "text": "body-1",
            "dense_text": "text-1",
            "chunk_index": 1,
        },
        {
            "chunk_id": "c0002",
            "milvus_id": 3,
            "text": "body-2",
            "dense_text": "text-2",
            "level": "",
            "disabled": None,
            "is_deleted": "not-a-number",
            "chunk_index": 2,
        },
    ]
    request = EmbedRequest(
        document_id="doc-selfcheck",
        inputs=[EmbedInput(chunk_id=f"c{i:04d}", dense_text=f"text-{i}") for i in range(3)],
    )
    result = run_embed(request, backend=backend, settings=stub_settings(), chunks_info=chunks)
    first, second, third = result.payloads

    expect(first["level"] == 3 and isinstance(first["level"], int), "level='3' 应 int 化为 3")
    expect(first["disabled"] == 0, f"disabled='0' 应保留 0（不能被 `or` 吞掉），实际 {first['disabled']}")
    expect(first["is_deleted"] == 1, "is_deleted='1' 应 int 化为 1")

    expect(second["level"] == 1, f"level 缺省应为 1，实际 {second['level']}")
    expect(second["disabled"] == 1, f"disabled 缺省应为 1，实际 {second['disabled']}")
    expect(second["is_deleted"] == 0, f"is_deleted 缺省应为 0，实际 {second['is_deleted']}")

    expect(third["level"] == 1, f"level='' 应回落 1，实际 {third['level']}")
    expect(third["disabled"] == 1, f"disabled=None 应回落 1，实际 {third['disabled']}")
    expect(third["is_deleted"] == 0, f"is_deleted 非法值应回落 0，实际 {third['is_deleted']}")
    return (
        f"['3','0','1'] -> level/disabled/is_deleted={first['level']}/{first['disabled']}/"
        f"{first['is_deleted']}; 缺省 -> {second['level']}/{second['disabled']}/"
        f"{second['is_deleted']}; 非法 -> {third['level']}/{third['disabled']}/{third['is_deleted']}"
    )


def t_payload_table_text_vs_dense_text() -> str:
    backend = DeterministicStubBackend()
    dense_text = "单元格\t列头"
    chunks = [
        {
            "chunk_id": "c0000",
            "milvus_id": 7,
            "text": "<table><tr><td>单元格</td></tr></table>",
            "dense_text": dense_text,
            "element_id": "0",
            "element_type": "table",
            "metadata": {"table_text": dense_text},
        }
    ]
    request = EmbedRequest(
        document_id="doc-selfcheck",
        inputs=[EmbedInput(chunk_id="c0000", dense_text=dense_text)],
    )
    result = run_embed(
        request, backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    payload = result.payloads[0]
    expect("<table" in payload["text"], "table 场景 text 必须是 HTML（落库正文）")
    expect(
        payload["vector"] == backend.vector_for(dense_text),
        "vector 必须由 dense_text 计算，而不是 HTML text",
    )
    expect(
        payload["vector"] != backend.vector_for(payload["text"]),
        "向量不得来自 HTML 正文",
    )
    expect(
        "table_text" not in payload.get("metadata", {}),
        "table_text 属于保留字段，不得进 metadata JSON",
    )
    return (
        f"element_type={payload['element_type']}, text_is_html=True, "
        f"vector_from=dense_text(len={len(dense_text)})"
    )


def t_dense_text_mismatch_warns() -> str:
    """行来源 dense_text 与 request 不一致时必须告警（向量只由 request 决定）。"""
    backend = DeterministicStubBackend()
    chunks = [
        {
            "chunk_id": "c0000",
            "milvus_id": 1,
            "text": "body-0",
            "dense_text": "完全不同的文本",
            "element_id": "0",
        }
    ]
    result = run_embed(
        make_request(1), backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    mismatch = [
        w for w in result.warnings if w.detail.get("dense_text_mismatch_count") == 1
    ]
    expect(len(mismatch) == 1, f"应恰好 1 条 dense_text 不一致告警，实际 {len(mismatch)}")
    expect(
        result.payloads[0]["vector"] == backend.vector_for("text-0"),
        "向量必须来自 request.inputs[i].dense_text",
    )
    return f"mismatch_warning=1, vector_source=request.inputs[0].dense_text"


def t_chunk_index_mode_downgrade() -> str:
    """chunks_info 只有 chunk_index（无 element_id）时降级为 legacy 并告警。"""
    backend = DeterministicStubBackend()
    chunks = [
        {"chunk_id": "c0000", "milvus_id": 1, "text": "b0", "chunk_index": 77},
    ]
    result = run_embed(
        make_request(1), backend=backend, settings=stub_settings(), chunks_info=chunks
    )
    downgraded = [
        w for w in result.warnings if w.detail.get("effective_mode") == "legacy"
    ]
    expect(len(downgraded) == 1, f"应恰好 1 条降级告警，实际 {len(downgraded)}")
    expect(
        result.payloads[0]["chunk_index"] == 77,
        f"legacy 模式应采用来源 chunk_index=77，实际 {result.payloads[0]['chunk_index']}",
    )
    strict = expect_raises(
        ValueError,
        lambda: build_payloads(
            [{"chunk_id": "c0000", "text": "b0"}],
            [Vector(chunk_id="c0000", vector=[0.0] * DENSE_DIM, dim=DENSE_DIM)],
            PayloadOptions(chunk_index_mode="parser_element_id"),
        ),
    )
    neither = expect_raises(
        ValueError,
        lambda: run_embed(
            make_request(1),
            backend=backend,
            settings=stub_settings(),
            chunks_info=[{"chunk_id": "c0000", "text": "b0"}],
        ),
    )
    expect(
        "chunk_index" in neither and "element_id" in neither,
        f"两者皆缺时必须给出明确错误，实际 {neither!r}",
    )
    return (
        f"downgrade_warning=1, chunk_index=77；严格模式仍拒绝：{strict[:36]}...；"
        f"两者皆缺也拒绝：{neither[:36]}..."
    )


def t_payload_bypass_derives_from_request() -> str:
    """未传 chunks_info（HTTP 路径）：载荷可构造但字段退化，且必须给出告警。"""
    backend = DeterministicStubBackend()
    result = run_embed(make_request(2), backend=backend, settings=stub_settings())
    payload = result.payloads[0]
    expect(payload["text"] == "text-0", f"退化路径 text 回落到 dense_text，实际 {payload['text']!r}")
    expect(payload["chunk_index"] == 0, "退化路径 chunk_index 按输入顺序编号")
    expect(payload["doc_id"] == "doc-selfcheck", "退化路径 doc_id 取自 request.document_id")
    expect(payload["level"] == 1 and payload["disabled"] == 1 and payload["is_deleted"] == 0,
           "退化路径 level/disabled/is_deleted 取默认值")
    degraded = [
        w for w in result.warnings if w.detail.get("degraded") is True
    ]
    expect(len(degraded) == 1, f"应恰好 1 条退化告警，实际 {len(degraded)}")
    expect("chunk_id" in degraded[0].detail.get("contract_gap", ""), "告警须写明契约缺口")
    return f"degraded_warning=1, lost_fields={len(degraded[0].detail['lost_fields'])}"


# --------------------------------------------------------------------------- #
# 4b. EmbedRequest.chunks：契约权威载荷路径
# --------------------------------------------------------------------------- #
def t_chunks_text_from_chunk_not_dense() -> str:
    """传 chunks 时：payload.text 必须来自 Chunk.text（table 即 HTML），vector 来自 dense_text。

    同时验证：按 chunk_id 对齐（inputs 逆序）、chunk_index 直接采用 Chunk 的最终值、
    id 取自 Chunk.milvus_id、metadata/element_type/source 取自 Chunk。
    """
    backend = DeterministicStubBackend()
    html = "<table><tr><td>单元格</td></tr></table>"
    dense = "单元格\t列头"
    chunks = [
        chunk_fixture(
            0,
            chunk_index=77,  # 故意与位置无关：chunk-service 给的最终值
            milvus_id=4242,
            element_type="table",
            text=html,
            dense_text=dense,
            collection="reemoon_ai_table",
            # 这些是 Chunk 的顶层字段（权威值）；metadata 里故意放冲突的旧值来验证优先级
            source="unit-test.pdf",
            kb_code="kb-9",
            level=4,
            metadata={
                "source": "metadata-loses.pdf",
                "kb_code": "metadata-loses",
                "level": "9",
                "original_type": "Table",
                "table_text": dense,
            },
        ),
        chunk_fixture(1, chunk_index=5, milvus_id=4343, source="unit-test.pdf"),
    ]
    # inputs 逆序：证明按 chunk_id 对齐，而不是按位置
    request = chunks_request(chunks, order=["c0001", "c0000"])
    result = run_embed(request, backend=backend, settings=stub_settings())

    table_payload, text_payload = result.payloads
    expect(
        [p["chunk_id"] for p in result.payloads] == ["c0001", "c0000"],
        f"载荷顺序应跟随 inputs，实际 {[p['chunk_id'] for p in result.payloads]}",
    )
    expect(table_payload["id"] == 4343, f"id 应取自 Chunk.milvus_id，实际 {table_payload['id']}")
    expect(table_payload["chunk_index"] == 5, "chunk_index 应取自 Chunk.chunk_index")

    expect(
        text_payload["id"] == 4242 and text_payload["chunk_index"] == 77,
        f"逆序也必须按 chunk_id 对齐到各自的行，实际 id={text_payload['id']}, "
        f"chunk_index={text_payload['chunk_index']}",
    )
    expect(
        text_payload["text"] == html,
        f"payload.text 必须是 Chunk.text（HTML），实际 {text_payload['text']!r}",
    )
    expect(
        text_payload["vector"] == backend.vector_for(dense),
        "vector 必须由 Chunk.dense_text 计算",
    )
    expect(
        text_payload["vector"] != backend.vector_for(html),
        "vector 不得来自 Chunk.text（HTML）",
    )
    expect(text_payload["element_type"] == "table", "element_type 应取自 Chunk")
    expect(
        text_payload["source"] == "unit-test.pdf",
        f"source 应取自 Chunk 顶层（压过 metadata 里的旧值），实际 {text_payload['source']!r}",
    )
    expect(
        text_payload["kb_code"] == "kb-9",
        f"kb_code 应取自 Chunk 顶层（压过 metadata 里的旧值），实际 {text_payload['kb_code']!r}",
    )
    expect(
        text_payload["level"] == 4,
        f"level 应取自 Chunk 顶层（压过 metadata 里的 '9'），实际 {text_payload['level']}",
    )
    expect(
        text_payload["metadata"].get("original_type") == "Table",
        f"解析器元数据应进 metadata，实际 {text_payload['metadata']}",
    )
    for reserved in ("source", "kb_code", "level", "table_text"):
        expect(
            reserved not in text_payload["metadata"],
            f"保留字段 {reserved!r} 不得出现在载荷 metadata 里，实际 {text_payload['metadata']}",
        )
    expect("collection" not in text_payload, "collection 不是载荷字段")
    expect("sparse_vector" not in text_payload, "载荷不得含 sparse_vector")
    # 向量文本来自 Chunk.dense_text：给 inputs 一个不同的值也不会影响向量
    skewed = run_embed(
        chunks_request(chunks, order=["c0001", "c0000"], inputs_dense_text={"c0000": "被篡改的输入"}),
        backend=backend,
        settings=stub_settings(),
    )
    skewed_payload = [p for p in skewed.payloads if p["chunk_id"] == "c0000"][0]
    expect(
        skewed_payload["vector"] == backend.vector_for(dense),
        "即使 inputs.dense_text 不同，vector 仍必须由 Chunk.dense_text 计算",
    )
    ignored = [
        w for w in skewed.warnings if w.detail.get("inputs_dense_text_ignored_count") == 1
    ]
    expect(len(ignored) == 1, f"inputs 与 Chunk 不一致时应告警，实际 {len(ignored)}")
    return (
        f"payloads=2（inputs 逆序仍按 chunk_id 对齐）, "
        f"table.text_is_html=True, vector_from=Chunk.dense_text, id={text_payload['id']}, "
        f"chunk_index={text_payload['chunk_index']}, source/kb_code/level 均取 Chunk"
    )


def t_chunks_no_degraded_warning() -> str:
    """传 chunks 时：不再出现 degraded 告警，也不再有 lost_fields。"""
    backend = DeterministicStubBackend()
    chunks = [chunk_fixture(i, metadata={"source": "s.pdf"}) for i in range(3)]
    result = run_embed(chunks_request(chunks), backend=backend, settings=stub_settings())

    degraded = [w for w in result.warnings if w.detail.get("degraded")]
    expect(len(degraded) == 0, f"chunks 路径不得出现 degraded 告警，实际 {len(degraded)}")
    lost = [w for w in result.warnings if "lost_fields" in w.detail]
    expect(
        len(lost) == 0,
        f"chunks 路径 lost_fields 必须为空，实际 {[w.detail.get('lost_fields') for w in lost]}",
    )
    info = _batch_warning(result)
    expect(info["source"] == "chunks", f"分批告警应标注 source=chunks，实际 {info['source']}")
    expect(result.payloads[0]["text"] == "body-0", "text 不应退化为 dense_text")
    return (
        f"degraded_warnings=0, lost_fields=0, source={info['source']}, "
        f"text={result.payloads[0]['text']!r}（非 dense_text）"
    )


def t_chunks_top_level_fields_passthrough() -> str:
    """Chunk 顶层字段逐字段落到载荷，且 falsy 值不被默认值覆盖。"""
    backend = DeterministicStubBackend()
    chunk = chunk_fixture(
        0,
        milvus_id=777,
        doc_id="d1",
        source="a.pdf",
        kb_code="kb-x",
        level=3,
        disabled=0,
        is_deleted=1,
        parent_id="p-1",
        tags=["t1", "t2"],
        created_at="2026-10-14 12:00:00",
        metadata={"original_type": "NarrativeText"},
    )
    # request.document_id 故意与 chunk.doc_id 不同，验证 doc_id 优先取 Chunk
    request = chunks_request([chunk], document_id="doc-other")
    result = run_embed(request, backend=backend, settings=stub_settings())
    payload = result.payloads[0]

    expected = {
        "id": 777,
        "doc_id": "d1",
        "source": "a.pdf",
        "kb_code": "kb-x",
        "level": 3,
        "disabled": 0,
        "is_deleted": 1,
        "parent_id": "p-1",
        "tags": ["t1", "t2"],
        "created_at": "2026-10-14 12:00:00",
        "text": "body-0",
    }
    for key, want in expected.items():
        expect(
            payload.get(key) == want,
            f"{key} 应为 {want!r}，实际 {payload.get(key)!r}（载荷={payload}）",
        )
    expect(
        isinstance(payload["level"], int) and payload["level"] != 1,
        "level 不得被默认值 1 覆盖",
    )
    expect(
        payload["disabled"] == 0 and payload["is_deleted"] == 1,
        "disabled=0 必须如实保留（合法但 falsy）",
    )
    return (
        f"逐字段相等：level={payload['level']}, kb_code={payload['kb_code']!r}, "
        f"disabled={payload['disabled']}, is_deleted={payload['is_deleted']}, "
        f"source={payload['source']!r}, doc_id={payload['doc_id']!r}（≠request.document_id）, "
        f"created_at={payload['created_at']!r}, parent_id={payload['parent_id']!r}, tags={payload['tags']}"
    )


def t_chunks_level_zero_not_or_chained() -> str:
    """level=0 必须如实保留（chunks 路径不得复刻 ingest_file.py:658 的 `or` 链）。"""
    backend = DeterministicStubBackend()
    chunk = chunk_fixture(0, level=0, disabled=0, is_deleted=0)
    result = run_embed(
        chunks_request([chunk]), backend=backend, settings=stub_settings()
    )
    payload = result.payloads[0]
    expect(payload["level"] == 0, f"chunks 路径 level=0 必须保留，实际 {payload['level']}")
    expect(payload["disabled"] == 0, f"disabled=0 必须保留，实际 {payload['disabled']}")
    expect(payload["is_deleted"] == 0, f"is_deleted=0 必须保留，实际 {payload['is_deleted']}")

    # 兼容路径（chunks_info）刻意保留源实现的 or 链行为：level=0 → 1
    legacy = run_embed(
        make_request(1),
        backend=backend,
        settings=stub_settings(),
        chunks_info=[
            {"chunk_id": "c0000", "milvus_id": 1, "text": "b", "dense_text": "t",
             "chunk_index": 0, "level": 0}
        ],
    )
    expect(
        legacy.payloads[0]["level"] == 1,
        f"兼容路径应保留源 `or` 链语义（0→1），实际 {legacy.payloads[0]['level']}",
    )
    return (
        f"chunks 路径 level/disabled/is_deleted={payload['level']}/{payload['disabled']}/"
        f"{payload['is_deleted']}（0 全部保留）；兼容路径同输入 level={legacy.payloads[0]['level']}"
        f"（=源实现 or 链行为，仅旧路径保留）"
    )


def t_chunks_created_at_from_chunk() -> str:
    """chunk.created_at 非空时载荷直接沿用，不再用当前时间；为空才补 now()。"""
    backend = DeterministicStubBackend()
    fixed = "2026-10-14 12:00:00"
    with_ts = run_embed(
        chunks_request([chunk_fixture(0, created_at=fixed)]),
        backend=backend,
        settings=stub_settings(),
    )
    expect(
        with_ts.payloads[0]["created_at"] == fixed,
        f"created_at 应沿用 Chunk.created_at，实际 {with_ts.payloads[0]['created_at']!r}",
    )

    for empty in (None, ""):
        generated = run_embed(
            chunks_request([chunk_fixture(0, created_at=empty)]),
            backend=backend,
            settings=stub_settings(),
        )
        value = generated.payloads[0]["created_at"]
        expect(
            CREATED_AT_RE.match(value) is not None,
            f"Chunk.created_at={empty!r} 时应补 now()，实际 {value!r}",
        )
        datetime.strptime(value, CREATED_AT_FORMAT)
    return (
        f"chunk.created_at={fixed!r} → {with_ts.payloads[0]['created_at']!r}；"
        f"None/'' → 补 now()（格式校验通过）"
    )


def t_chunks_optional_fields_still_dropped() -> str:
    """parent_id=None / tags=[] / metadata={} 三个键仍不下发；kb_code 空串仍下发。"""
    backend = DeterministicStubBackend()
    chunk = chunk_fixture(
        0,
        parent_id=None,
        tags=[],
        metadata={},
        kb_code="",
        source="",
        doc_id="",
        level=1,
    )
    result = run_embed(chunks_request([chunk]), backend=backend, settings=stub_settings())
    payload = result.payloads[0]
    for key in ("parent_id", "tags", "metadata"):
        expect(key not in payload, f"空值可选字段 {key!r} 不得下发，实际 {payload.get(key)!r}")
    for key in ("kb_code", "source", "doc_id", "level", "disabled", "is_deleted", "created_at"):
        expect(key in payload, f"{key!r} 必须下发（含空串）")
    expect(payload["kb_code"] == "", f"kb_code 空串应下发为空串，实际 {payload['kb_code']!r}")
    expect(
        payload["doc_id"] == "doc-chunks",
        f"chunk.doc_id 为空时应回落 request.document_id，实际 {payload['doc_id']!r}",
    )
    return (
        f"parent_id/tags/metadata 均不存在；kb_code={payload['kb_code']!r} 仍下发；"
        f"doc_id 回落 request.document_id={payload['doc_id']!r}"
    )


def t_chunks_metadata_excludes_reserved() -> str:
    """载荷 metadata 只放解析器元数据：保留字段（含注入的）一律剔除。"""
    backend = DeterministicStubBackend()
    reserved_injected = {
        "kb_code": "leak-kb",
        "level": 99,
        "disabled": 5,
        "is_deleted": 7,
        "source": "leak.pdf",
        "doc_id": "leak-doc",
        "document_id": "leak-doc-2",
        "created_at": "1999-01-01 00:00:00",
        "parent_id": "leak-parent",
        "tags": ["leak"],
        "chunk_id": "leak-chunk",
        "element_type": "leak-type",
        "chunk_index": 999,
        "table_text": "leak-table",
        "embedding_metadata": "leak-embed",
        "vector": [0.0],
        "sparse_vector": None,
    }
    chunk = chunk_fixture(
        0,
        kb_code="kb-real",
        level=2,
        metadata={**reserved_injected, "original_type": "NarrativeText", "page": 3},
    )
    result = run_embed(chunks_request([chunk]), backend=backend, settings=stub_settings())
    payload = result.payloads[0]
    metadata = payload["metadata"]

    expect(metadata.get("original_type") == "NarrativeText", f"解析器元数据应保留：{metadata}")
    expect(metadata.get("page") == 3, f"普通解析器元数据应保留：{metadata}")
    for key in reserved_injected:
        if key in ("vector", "sparse_vector"):
            continue  # 见下方单独断言
        expect(
            key not in metadata,
            f"保留字段 {key!r} 不得进入载荷 metadata，实际 {metadata}",
        )
    expect("vector" not in metadata, "vector 不得进入 metadata")
    expect("sparse_vector" not in payload, "载荷不得含 sparse_vector")
    expect(
        "sparse_vector" not in metadata,
        "metadata 不得含 sparse_vector（None 值本就被剔除，这里双重确认）",
    )
    # 顶层值必须赢过被注入的 metadata 值
    expect(payload["kb_code"] == "kb-real", f"kb_code 应取顶层，实际 {payload['kb_code']!r}")
    expect(payload["level"] == 2, f"level 应取顶层，实际 {payload['level']}")
    expect(metadata == {"original_type": "NarrativeText", "page": 3}, f"metadata={metadata}")
    return (
        f"metadata={metadata}（仅解析器元数据）；注入的 {len(reserved_injected) - 2} 个保留字段"
        f"全部被剔除；顶层 kb_code/level 胜出"
    )


def t_chunks_metadata_fallback_when_top_level_empty() -> str:
    """Chunk 顶层为空（None/''）时，仍可回落到 metadata 的同名字段（兼容旧形态）。"""
    backend = DeterministicStubBackend()
    chunk = chunk_fixture(
        0,
        source="",
        kb_code="",
        parent_id=None,
        level=1,
        metadata={"source": "from-metadata.pdf", "kb_code": "kb-from-metadata", "parent_id": "pm"},
    )
    result = run_embed(chunks_request([chunk]), backend=backend, settings=stub_settings())
    payload = result.payloads[0]
    expect(
        payload["source"] == "from-metadata.pdf",
        f"顶层 source='' 应回落到 metadata，实际 {payload['source']!r}",
    )
    expect(
        payload["kb_code"] == "kb-from-metadata",
        f"顶层 kb_code='' 应回落到 metadata，实际 {payload['kb_code']!r}",
    )
    expect(payload["parent_id"] == "pm", f"顶层 parent_id=None 应回落到 metadata，实际 {payload['parent_id']!r}")
    expect(
        payload["parent_id"] != "leak-parent",
        "回落只针对空值，不应串值",
    )
    return (
        f"source={payload['source']!r}, kb_code={payload['kb_code']!r}, "
        f"parent_id={payload['parent_id']!r}（均来自 metadata 的兼容回落）"
    )


def t_degraded_path_still_warns() -> str:
    """chunks=None 时退化路径未被破坏：仍出现 degraded 告警与 lost_fields。"""
    backend = DeterministicStubBackend()
    result = run_embed(make_request(2), backend=backend, settings=stub_settings())
    degraded = [w for w in result.warnings if w.detail.get("degraded") is True]
    expect(len(degraded) == 1, f"应恰好 1 条退化告警，实际 {len(degraded)}")
    expect(
        len(degraded[0].detail.get("lost_fields") or []) == 9,
        "lost_fields 必须保留（9 类字段）",
    )
    expect(
        "chunks" in degraded[0].detail.get("contract_gap", ""),
        f"告警须写明 chunks 缺失，实际 {degraded[0].detail.get('contract_gap')!r}",
    )
    expect(
        "不落库" in degraded[0].message and "不可直接 upsert" in degraded[0].message,
        "退化告警必须写明该路径仅适用于不落库场景",
    )
    expect(_batch_warning(result)["source"] == "degraded", "分批告警应标注 source=degraded")
    return (
        f"degraded_warning=1, lost_fields={len(degraded[0].detail['lost_fields'])}, "
        f"source=degraded"
    )


def t_chunks_id_set_mismatch_rejected() -> str:
    """chunks 与 inputs 的 chunk_id 集合不一致 → 报错（不按位置静默对齐）。"""
    backend = DeterministicStubBackend()
    chunks = [chunk_fixture(0), chunk_fixture(1)]

    # inputs 少一条
    short = EmbedRequest(
        document_id="doc-mismatch",
        inputs=[EmbedInput(chunk_id="c0000", dense_text="text-0")],
        chunks=chunks,
    )
    short_message = expect_raises(
        PayloadContractError,
        lambda: run_embed(short, backend=backend, settings=stub_settings()),
    )
    expect("集合不一致" in short_message, f"错误信息应说明集合不一致，实际 {short_message!r}")

    # inputs 多一条（chunks 里没有）
    extra = EmbedRequest(
        document_id="doc-mismatch",
        inputs=[
            EmbedInput(chunk_id="c0000", dense_text="text-0"),
            EmbedInput(chunk_id="c9999", dense_text="ghost"),
        ],
        chunks=[chunk_fixture(0)],
    )
    extra_message = expect_raises(
        PayloadContractError,
        lambda: run_embed(extra, backend=backend, settings=stub_settings()),
    )
    expect("c9999" in extra_message, f"错误信息应指出缺失的 chunk_id，实际 {extra_message!r}")

    # chunk_id 数量相同但替换了一个（最容易被「按位置对齐」蒙混过去的情形）
    swapped = EmbedRequest(
        document_id="doc-mismatch",
        inputs=[
            EmbedInput(chunk_id="c0000", dense_text="text-0"),
            EmbedInput(chunk_id="c9999", dense_text="text-1"),
        ],
        chunks=chunks,
    )
    swapped_message = expect_raises(
        PayloadContractError,
        lambda: run_embed(swapped, backend=backend, settings=stub_settings()),
    )

    # chunks 内 chunk_id 重复
    duplicated = EmbedRequest(
        document_id="doc-dup",
        inputs=[EmbedInput(chunk_id="c0000", dense_text="text-0")],
        chunks=[chunk_fixture(0), chunk_fixture(0, milvus_id=1)],
    )
    dup_message = expect_raises(
        PayloadContractError,
        lambda: run_embed(duplicated, backend=backend, settings=stub_settings()),
    )
    expect("重复" in dup_message, f"重复 chunk_id 必须报错，实际 {dup_message!r}")
    return (
        f"少一条/多一条/换一条/重复 全部被拒：{short_message[:34]}...；"
        f"{dup_message[:28]}..."
    )


def t_chunks_contract_guards() -> str:
    """chunks 路径仍保留契约校验：text 空、milvus_id 缺失、sparse_vector 注入 → 报错。"""
    backend = DeterministicStubBackend()
    vector = Vector(chunk_id="c0000", vector=[0.0] * DENSE_DIM, dim=DENSE_DIM)
    strict = PayloadOptions(
        chunk_index_mode="provided", require_text=True, require_milvus_id=True
    )

    missing_id = expect_raises(
        PayloadContractError,
        lambda: build_payloads(
            [{"chunk_id": "c0000", "chunk_index": 0, "text": "t", "dense_text": "d"}],
            [vector],
            strict,
        ),
    )
    expect("milvus_id" in missing_id, f"缺 milvus_id 必须报错，实际 {missing_id!r}")

    empty_text = expect_raises(
        PayloadContractError,
        lambda: build_payloads(
            [
                {
                    "chunk_id": "c0000",
                    "milvus_id": 1,
                    "chunk_index": 0,
                    "text": "   ",
                    "dense_text": "d",
                }
            ],
            [vector],
            strict,
        ),
    )
    expect("dense_text" in empty_text, "空 text 不得回落 dense_text")

    # 走 run_embed：Chunk.text 为空（契约默认 ""）也必须报错，而不是写成 dense_text
    empty_chunk = chunk_fixture(0, text="")
    empty_request = chunks_request([empty_chunk])
    run_message = expect_raises(
        PayloadContractError,
        lambda: run_embed(empty_request, backend=backend, settings=stub_settings()),
    )

    # sparse_vector 注入（藏在 Chunk.metadata 里）也必须被抓到
    poisoned = chunk_fixture(0, metadata={"sparse_vector": {1: 0.5}})
    sparse_message = expect_raises(
        SparseVectorInPayloadError,
        lambda: run_embed(
            chunks_request([poisoned]), backend=backend, settings=stub_settings()
        ),
    )
    return (
        f"缺 milvus_id→报错；空 text→报错（{empty_text[:40]}...）；"
        f"Chunk.text=''→{run_message[:40]}...；metadata 注入 sparse→"
        f"{sparse_message[:40]}..."
    )


# --------------------------------------------------------------------------- #
# 5. 载荷分批
# --------------------------------------------------------------------------- #
def t_payload_batching_250() -> str:
    backend = DeterministicStubBackend()
    count = 250
    chunks = rich_chunks_info(count)
    request = EmbedRequest(
        document_id="doc-batch",
        batch_size=100,
        inputs=[EmbedInput(chunk_id=f"c{i:04d}", dense_text=f"text-{i}") for i in range(count)],
    )
    result = run_embed(request, backend=backend, settings=stub_settings(), chunks_info=chunks)
    batches = iter_payload_batches(result.payloads, MILVUS_BATCH_SIZE)
    sizes = [len(b) for b in batches]
    expect(sizes == [100, 100, 50], f"250 条应切成 [100, 100, 50]，实际 {sizes}")
    expect(sum(sizes) == count, "分批不得丢行")
    expect(
        [p["chunk_id"] for b in batches for p in b]
        == [p["chunk_id"] for p in result.payloads],
        "分批必须保序",
    )
    info = _batch_warning(result)
    expect(info["payload_batches"] == 3, f"告警应报告 3 批，实际 {info['payload_batches']}")
    expect(info["payload_batch_sizes"] == [100, 100, 50], "告警应报告每批条数")
    expect(info["payload_batch_size"] == 100, "批大小应为 MILVUS_BATCH_SIZE=100")
    expect(info["writes_performed"] == 0, "本服务不得执行任何写入")
    expect(
        info["embed_calls"] == 3 and backend.stats.batch_sizes == [100, 100, 50],
        f"embedding 侧也应按请求 batch_size=100 分批，实际 {backend.stats.batch_sizes}",
    )
    expect(payload_batch_sizes(0) == [], "0 条应为 0 批")
    return f"sizes={sizes}, payload_batches=3, embed_calls={info['embed_calls']}, writes_performed=0"


# --------------------------------------------------------------------------- #
# 6. 维度守卫
# --------------------------------------------------------------------------- #
def t_dim_guard_settings() -> str:
    message = expect_raises(ValueError, lambda: EmbedSettings(dim=768))
    expect("768" in message, f"错误信息应包含非法维度，实际 {message!r}")
    env_message = expect_raises(
        ValueError, lambda: EmbedSettings.from_env({"INGEST_EMBED_DIM": "1536"})
    )
    stub_message = expect_raises(ValueError, lambda: DeterministicStubBackend(dim=384))
    return f"EmbedSettings(dim=768)-> {message}"


def t_dim_guard_backend_output() -> str:
    class WrongDimBackend:
        name = "wrong-dim"
        model = DEFAULT_MODEL
        dim = 768

        def embed(self, texts, *, model=None):  # noqa: ANN001, ANN202
            return [[0.0] * 768 for _ in texts]

        def describe(self):  # noqa: ANN202
            return {"backend": self.name, "is_stub": False}

    message = expect_raises(
        EmbedDimensionError,
        lambda: run_embed(make_request(1), backend=WrongDimBackend(), settings=stub_settings()),
    )
    expect("768" in message, f"错误信息应包含实际维度，实际 {message!r}")

    class ShortBatchBackend:
        name = "short-batch"
        model = DEFAULT_MODEL
        dim = DENSE_DIM

        def embed(self, texts, *, model=None):  # noqa: ANN001, ANN202
            return [[0.0] * DENSE_DIM for _ in list(texts)[:-1]] or []

        def describe(self):  # noqa: ANN202
            return {"backend": self.name, "is_stub": False}

    batch_message = expect_raises(
        EmbeddingBackendError,
        lambda: run_embed(make_request(3, batch_size=3), backend=ShortBatchBackend(), settings=stub_settings()),
    )
    expect("条数" in batch_message, f"条数不一致必须报错，实际 {batch_message!r}")
    return f"wrong_dim={message}"


# --------------------------------------------------------------------------- #
# 7. 附加：无网络、fail-loud、sparse 断言、保护性导入
# --------------------------------------------------------------------------- #
def t_ollama_wire_format_mock() -> str:
    """用 httpx.MockTransport 离线验证生产后端的请求/响应形态（**不联网**）。

    对齐 ``llama_index/embeddings/ollama/base.py:102-110``：
    ``client.embed(model=..., input=[texts...])`` → ``POST /api/embed``，响应取 ``embeddings``。
    """
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append({"url": str(request.url), "body": body})
        return httpx.Response(
            200, json={"embeddings": [[0.5] * DENSE_DIM for _ in body["input"]]}
        )

    backend = OllamaHttpBackend(
        model=DEFAULT_MODEL,
        base_url="http://ollama.internal:11434/",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = run_embed(
        make_request(3, batch_size=2),
        backend=backend,
        settings=EmbedSettings(backend="ollama"),
    )
    expect(len(seen) == 2, f"3 条 + batch_size=2 应发 2 次请求，实际 {len(seen)}")
    expect(
        all(item["url"] == "http://ollama.internal:11434/api/embed" for item in seen),
        f"端点应为 /api/embed，实际 {[item['url'] for item in seen]}",
    )
    expect(
        seen[0]["body"] == {"model": DEFAULT_MODEL, "input": ["text-0", "text-1"]},
        f"请求体应为 {{model, input:[...]}}，实际 {seen[0]['body']}",
    )
    expect(
        seen[1]["body"]["input"] == ["text-2"],
        f"末批应为 1 条，实际 {seen[1]['body']['input']}",
    )
    expect(len(result.vectors[0].vector) == DENSE_DIM, "应解析出 1024 维向量")
    expect(result.payloads[0]["vector"] == [0.5] * DENSE_DIM, "载荷应带上响应里的向量")

    # 响应条数不符必须报错（不能让错位向量静默落库）
    bad = OllamaHttpBackend(
        model=DEFAULT_MODEL,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"embeddings": [[0.1] * DENSE_DIM]})
            )
        ),
    )
    mismatch = expect_raises(
        EmbeddingBackendError,
        lambda: run_embed(make_request(2), backend=bad, settings=EmbedSettings(backend="ollama")),
    )
    return (
        f"requests={len(seen)}, url={seen[0]['url']}, body_keys={sorted(seen[0]['body'])}, "
        f"input_batches={[len(i['body']['input']) for i in seen]}；条数不符被拒"
    )


def t_ollama_retry_policy() -> str:
    """重试策略：默认 0 次（对齐原实现无重试）；显式开启后按指数退避重试。"""
    attempts = {"count": 0}

    def failing(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"embeddings": [[0.25] * DENSE_DIM]})

    no_retry = OllamaHttpBackend(
        model=DEFAULT_MODEL,
        max_retries=0,
        client=httpx.Client(transport=httpx.MockTransport(failing)),
    )
    message = expect_raises(
        EmbeddingBackendError,
        lambda: no_retry.embed(["x"]),
    )
    expect(attempts["count"] == 1, f"默认不重试：应只尝试 1 次，实际 {attempts['count']}")

    attempts["count"] = 0
    with_retry = OllamaHttpBackend(
        model=DEFAULT_MODEL,
        max_retries=1,
        retry_backoff_s=0.0,
        client=httpx.Client(transport=httpx.MockTransport(failing)),
    )
    vectors = with_retry.embed(["x"])
    expect(attempts["count"] == 2, f"开启重试后应尝试 2 次，实际 {attempts['count']}")
    expect(len(vectors[0]) == DENSE_DIM, "重试成功后应返回向量")

    # 4xx（非 429）不重试：请求本身有问题，重试无意义
    attempts["count"] = 0
    client_error = OllamaHttpBackend(
        model=DEFAULT_MODEL,
        max_retries=3,
        retry_backoff_s=0.0,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(404, text="model not found")
            )
        ),
    )
    expect_raises(EmbeddingBackendError, lambda: client_error.embed(["x"]))
    expect(attempts["count"] == 0, "404 不应触发重试")
    return (
        f"max_retries=0 -> 1 attempt（{message[:40]}...）；max_retries=1 -> 2 attempts 成功；"
        "404 不重试"
    )


def t_no_network_on_construct_and_meta() -> str:
    reset_singletons()
    settings = EmbedSettings.from_env(
        {
            "INGEST_EMBED_BACKEND": "ollama",
            "INGEST_OLLAMA_URI": "http://127.0.0.1:11434",
        }
    )
    backend = build_backend(settings)
    expect(isinstance(backend, OllamaHttpBackend), f"应构造 ollama 后端，实际 {type(backend)}")
    expect(backend.stats.calls == 0, "构造后端不得发起任何调用")
    expect(backend.endpoint == "http://127.0.0.1:11434/api/embed", f"endpoint={backend.endpoint}")

    health = health_payload(settings, backend)
    model_info = model_payload(settings, backend)
    expect(backend.stats.calls == 0, "/health 与 /v1/model 不得发起任何调用")
    expect(health["writes_performed"] == 0, "/health 必须声明零写入")
    expect(health["milvus_connected"] is False and health["mysql_connected"] is False,
           "/health 必须声明未连 Milvus / MySQL")
    expect(model_info["dim"] == 1024, f"/v1/model dim 应为 1024，实际 {model_info['dim']}")
    expect(set(model_info) == {"model", "dim", "endpoint"}, f"/v1/model 键集合={sorted(model_info)}")
    backend.close()
    return (
        f"calls_after_health_and_model={backend.stats.calls}, "
        f"/v1/model={model_info}"
    )


def t_health_marks_stub() -> str:
    settings = stub_settings()
    backend = build_backend(settings)
    health = health_payload(settings, backend)
    expect(health["is_stub"] is True, "/health 必须标注 is_stub")
    expect(health["production_safe"] is False, "/health 必须标注 production_safe=False")
    expect(
        STUB_WARNING.split("；")[0][:20] in (health["warning"] or ""),
        f"/health 必须携带 stub 警告，实际 {health['warning']!r}",
    )
    model_info = model_payload(settings, backend)
    expect(
        str(model_info["endpoint"]).startswith("stub://"),
        f"stub 后端 endpoint 应可辨识，实际 {model_info['endpoint']!r}",
    )
    return f"is_stub={health['is_stub']}, production_safe={health['production_safe']}, endpoint={model_info['endpoint']!r}"


def t_null_backend_fails_loud() -> str:
    backend = NullBackend()
    message = expect_raises(
        BackendNotConfiguredError,
        lambda: run_embed(make_request(1), backend=backend, settings=stub_settings()),
    )
    built = build_backend(EmbedSettings.from_env({"INGEST_EMBED_BACKEND": "null"}))
    expect(isinstance(built, NullBackend), f"env null 应构造 NullBackend，实际 {type(built)}")
    return f"NullBackend -> {message[:80]}..."


def t_sparse_vector_injection_rejected() -> str:
    backend = DeterministicStubBackend()
    chunks = [
        {
            "chunk_id": "c0000",
            "milvus_id": 1,
            "text": "body-0",
            "dense_text": "text-0",
            "sparse_vector": {1: 0.5},
            "chunk_index": 0,
        }
    ]
    message = expect_raises(
        SparseVectorInPayloadError,
        lambda: run_embed(
            make_request(1), backend=backend, settings=stub_settings(), chunks_info=chunks
        ),
    )

    # 直接守守卫：即使值是空数组（最容易被忽略的形态）也必须拒绝
    direct = expect_raises(
        SparseVectorInPayloadError,
        lambda: assert_no_sparse_vector({"chunk_id": "c0000", "sparse_vector": []}),
    )
    nested = expect_raises(
        SparseVectorInPayloadError,
        lambda: assert_no_sparse_vector({"chunk_id": "c0000", "metadata": {"sparse_vector": {}}}),
    )
    return f"载荷注入被拒：{message[:60]}...；空数组被拒：{direct[:40]}...；metadata 内嵌被拒：{nested[:40]}..."


def t_chunk_id_misalignment_rejected() -> str:
    vector = Vector(chunk_id="other-id", vector=[0.0] * DENSE_DIM, dim=DENSE_DIM)
    message = expect_raises(
        ValueError,
        lambda: build_payloads(
            [{"chunk_id": "c0000", "text": "t", "dense_text": "t"}],
            [vector],
            PayloadOptions(chunk_index_mode="legacy"),
        ),
    )
    count_message = expect_raises(
        ValueError,
        lambda: build_payloads(
            [{"chunk_id": "c0000"}], [], PayloadOptions(chunk_index_mode="legacy")
        ),
    )
    return f"chunk_id 错位被拒：{message[:60]}...；数量错位被拒：{count_message[:40]}..."


def t_element_id_required_in_parser_mode() -> str:
    message = expect_raises(
        ValueError,
        lambda: build_payloads(
            [{"chunk_id": "c0000", "text": "t", "dense_text": "t"}],
            [Vector(chunk_id="c0000", vector=[0.0] * DENSE_DIM, dim=DENSE_DIM)],
            PayloadOptions(chunk_index_mode="parser_element_id"),
        ),
    )
    expect("element_id" in message, f"错误信息应指出缺失 element_id，实际 {message!r}")
    payload = build_payloads(
        [{"chunk_id": "c0000", "text": "t", "dense_text": "t", "element_id": "42"}],
        [Vector(chunk_id="c0000", vector=[0.0] * DENSE_DIM, dim=DENSE_DIM)],
        PayloadOptions(chunk_index_mode="parser_element_id"),
    )[0]
    expect(payload["chunk_index"] == 42, f"parser 模式 chunk_index 应取 element_id，实际 {payload['chunk_index']}")
    return f"缺 element_id 被拒；element_id=42 -> chunk_index=42"


def t_http_layer_protective_import() -> str:
    if FASTAPI_AVAILABLE:  # pragma: no cover - 本机未安装 fastapi
        from app.main import create_app

        app = create_app()
        expect(app is not None, "create_app 应返回应用实例")
        return "fastapi 可用，create_app() 构造成功"
    from app.main import create_app

    message = expect_raises(RuntimeError, create_app)
    expect("fastapi" in message, f"错误信息应提示安装 fastapi，实际 {message!r}")
    body = embed_from_mapping(
        make_request(2).model_dump(),
        backend=DeterministicStubBackend(),
        settings=stub_settings(),
    )
    expect(body["model"] == DEFAULT_MODEL, "embed_from_mapping 应返回 EmbedResult.model_dump()")
    expect(len(body["payloads"]) == 2, "embed_from_mapping 应产出载荷")
    expect("sparse_vector" not in body["payloads"][0], "载荷不得含 sparse_vector")
    return f"fastapi 缺失时 create_app()-> {message[:50]}...；纯 logic 端点仍可用（payloads={len(body['payloads'])}）"


def t_payloads_carry_no_write_actions() -> str:
    """载荷里不得出现写入/连接相关的任何痕迹。"""
    backend = DeterministicStubBackend()
    result = run_embed(make_request(2), backend=backend, settings=stub_settings())
    forbidden = ("sparse_vector", "collection", "partition", "insert", "upsert", "flush")
    for payload in result.payloads:
        for key in forbidden:
            expect(key not in payload, f"载荷不得包含 {key!r}")
    source = _read_module_sources()
    for name, text in source.items():
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith(("import ", "from ")):
                continue
            for token in ("pymilvus", "milvus", "mysql", "sqlalchemy", "pymysql"):
                expect(
                    token not in stripped,
                    f"{name} 不得 import {token!r}（本服务不落库）：{stripped!r}",
                )
    return f"payload keys={sorted(result.payloads[0])}; domain 层 import 无 pymilvus/mysql"


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _batch_warning(result: Any) -> dict[str, Any]:
    for warning in result.warnings:
        detail = warning.detail or {}
        if "payload_batches" in detail:
            return detail
    raise AssertionError("未找到载荷分批信息告警")


def _read_module_sources() -> dict[str, str]:
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sources: dict[str, str] = {}
    for relative in ("app/domain/backends.py", "app/domain/payload.py", "app/domain/service.py"):
        with open(os.path.join(base, relative), encoding="utf-8") as handle:
            sources[relative] = handle.read().lower()
    return sources


TESTS: list[tuple[str, Callable[[], Any]]] = [
    ("stub: 同文本两次完全相同的 1024 维向量", t_stub_deterministic_same),
    ("stub: 不同文本得到不同向量", t_stub_different_texts),
    ("stub: L2 范数 ≈ 1（归一化）", t_stub_normalized),
    ("批量: 11 条 + batch_size=10 → 恰好 2 次调用，批间串行", t_batch_semantics_2_calls),
    ("批量: 默认批大小 = 10（DEFAULT_EMBED_BATCH_SIZE）", t_batch_default_size_10),
    ("批量: 请求级 batch_size 覆盖服务默认值", t_request_batch_size_overrides_settings),
    ("模型: EmbedRequest.model 为空 → 默认 bge-m3:latest", t_default_model),
    ("模型: 请求级 model 优先", t_explicit_model_wins),
    ("配置: 默认后端 ollama / env 可切 stub", t_env_default_model),
    ("载荷: id==milvus_id、vector 1024、无 sparse_vector、created_at 格式", t_payload_core_fields),
    ("载荷: 缺 milvus_id 时由 chunk_id 确定性推导主键", t_payload_id_derived_from_chunk_id),
    ("载荷: 空值可选字段（parent_id/tags/metadata）不下发", t_payload_optional_fields_dropped),
    ("载荷: 非空可选字段正常下发", t_payload_optional_fields_kept_when_nonempty),
    ("载荷: level/disabled/is_deleted int 化与默认值 1/1/0", t_payload_int_defaults),
    ("载荷: table 用 dense_text 算向量、text 保留 HTML", t_payload_table_text_vs_dense_text),
    ("载荷: 行来源 dense_text 与 request 不一致必须告警", t_dense_text_mismatch_warns),
    ("载荷: 只有 chunk_index 时降级 legacy 并告警（严格模式仍拒绝）", t_chunk_index_mode_downgrade),
    ("载荷: 未传 chunks_info 时退化并给出契约缺口告警", t_payload_bypass_derives_from_request),
    ("chunks: text 取自 Chunk.text（table=HTML）、vector 取自 Chunk.dense_text", t_chunks_text_from_chunk_not_dense),
    ("chunks: 无 degraded 告警、lost_fields 为空（source=chunks）", t_chunks_no_degraded_warning),
    ("chunks: chunks 与 inputs 的 chunk_id 集合不一致 → 报错", t_chunks_id_set_mismatch_rejected),
    ("chunks: 契约校验保留（空 text / 缺 milvus_id / sparse 注入）", t_chunks_contract_guards),
    ("chunks: 顶层字段逐字段透传（level/kb_code/disabled/is_deleted/source/doc_id/created_at/parent_id/tags）", t_chunks_top_level_fields_passthrough),
    ("chunks: level=0 / disabled=0 如实保留（不复刻源 `or` 链）", t_chunks_level_zero_not_or_chained),
    ("chunks: created_at 取 Chunk 值，为空才补 now()", t_chunks_created_at_from_chunk),
    ("chunks: parent_id=None/tags=[]/metadata={} 仍不下发，kb_code 空串仍下发", t_chunks_optional_fields_still_dropped),
    ("chunks: 载荷 metadata 剔除保留字段（含注入）", t_chunks_metadata_excludes_reserved),
    ("chunks: 顶层为空时可回落 metadata（兼容旧形态）", t_chunks_metadata_fallback_when_top_level_empty),
    ("退化路径: chunks=None 时 degraded 告警与 lost_fields 仍在", t_degraded_path_still_warns),
    ("载荷分批: 250 条 → 3 批（100/100/50），零写入", t_payload_batching_250),
    ("维度守卫: EmbedSettings/from_env/stub 非 1024 维 → 报错", t_dim_guard_settings),
    ("维度守卫: 后端返回非 1024 维 / 条数不符 → 报错", t_dim_guard_backend_output),
    ("Ollama 形态: MockTransport 验证 /api/embed 请求与响应（离线）", t_ollama_wire_format_mock),
    ("Ollama 重试: 默认 0 次，显式开启后重试、4xx 不重试", t_ollama_retry_policy),
    ("无网络: 构造后端 + /health + /v1/model 零调用", t_no_network_on_construct_and_meta),
    ("无网络: /health 明确标注 stub 且 production_safe=False", t_health_marks_stub),
    ("NullBackend: fail-loud 拒绝计算", t_null_backend_fails_loud),
    ("硬约束: 载荷出现 sparse_vector 必须报错", t_sparse_vector_injection_rejected),
    ("契约: chunk_id/数量错位必须报错", t_chunk_id_misalignment_rejected),
    ("契约: parser_element_id 模式缺 element_id 必须报错", t_element_id_required_in_parser_mode),
    ("HTTP 层: 无 fastapi 时保护性导入 + 给出安装提示", t_http_layer_protective_import),
    ("硬约束: 载荷与 domain 层不含任何写入/连接痕迹", t_payloads_carry_no_write_actions),
]


def main() -> int:
    print("=" * 78)
    print("embed-service selfcheck（离线：不连 Ollama / 不连 Milvus / 不连 MySQL）")
    print(f"python   : {sys.version.split()[0]} ({sys.executable})")
    print(f"fastapi  : {'已安装' if FASTAPI_AVAILABLE else '未安装（HTTP 层保护性跳过）'}")
    print("=" * 78)
    for name, fn in TESTS:
        check(name, fn)

    passed = sum(1 for ok, _, _ in _RESULTS if ok)
    failed = len(_RESULTS) - passed
    print("-" * 78)
    print(f"总计 {len(_RESULTS)} 项：通过 {passed}，失败 {failed}")
    if failed:
        print("失败项：")
        for ok, name, detail in _RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
    print("=" * 78)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
