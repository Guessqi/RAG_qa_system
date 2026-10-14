"""``run_embed()``：domain 入口（纯 Python，无 HTTP、无数据库）。

流程（与来源链路逐条对齐）：

1. 解析配置与模型名 —— ``EmbedRequest.model`` 为空时用服务默认模型
   （对齐 ingest_file.py:88 ``bge-m3:latest``）。
2. **确定载荷来源**（按优先级）：
   ``chunks_info``（进程内显式行来源）> ``EmbedRequest.chunks``（契约权威来源，
   由编排器下发）> 退化路径（仅够算向量）。
3. 分批 + **批间串行** 调用后端 —— 一次调用一批；批大小默认 10
   （``llama_index/core/constants.py:8``），flush 逻辑与
   ``core/base/embeddings/base.py:492-524`` 一致；``embeddings/ollama/base.py:102-110``
   证明一批 = 一次 HTTP。
4. 组装契约对象 —— ``Vector`` / ``EmbedResult``（来自 ingest_contracts，本服务不另建模型）。
5. 构造「待写入载荷」—— ``payload.build_payloads()``（``_document_to_dict`` 移植），
   并按 ``MILVUS_BATCH_SIZE=100`` 分批（只分组、**不写入**）。

关键语义（见 README §7）：

* 走 ``EmbedRequest.chunks`` 时，``text`` 严格取自 ``Chunk.text``（table 即 HTML），
  **绝不**用 ``dense_text`` 顶替；``vector`` 由 ``Chunk.dense_text`` 计算；
  ``id`` 取自 ``Chunk.milvus_id``；``chunk_index`` 直接采用 ``Chunk.chunk_index``
  （已是最终值，不再做 element_id 探测/降级）；
  ``level``/``kb_code``/``disabled``/``is_deleted``/``source``/``doc_id``/``parent_id``/
  ``tags``/``created_at`` 取自 ``Chunk`` 的**顶层字段**（``authoritative=True``），
  ``level=0`` / ``disabled=0`` 这类 falsy 值如实保留，不被默认值覆盖。
  这些字段**不能**只靠 ``Chunk.metadata`` 传递：它们都在原实现的
  ``_RESERVED_MILVUS_FIELDS``（``ingest_file.py:442-450``）里，``metadata`` 会刻意
  把它们过滤掉（这正是此前载荷 ``level`` 恒为 1、``kb_code`` 恒为空的原因）。
* ``chunks`` 与 ``inputs`` 的 ``chunk_id`` **集合必须一致**，不一致直接报错，
  不按位置静默对齐。

本函数**不会**：连 Milvus、连 MySQL、upsert/insert、生成 sparse_vector。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ingest_contracts import EmbedRequest, EmbedResult, Vector, Warning_

from app.domain import EmbedDimensionError, EmbeddingBackendError, PayloadContractError
from app.domain.backends import EmbeddingBackend
from app.domain.payload import (
    PayloadOptions,
    as_row_mapping,
    build_payloads,
    chunk_texts,
    payload_batch_sizes,
)
from app.settings import DENSE_DIM, EmbedSettings

log = logging.getLogger("embed_service.service")

STAGE = "embed"

SOURCE_CHUNKS_INFO = "chunks_info"
SOURCE_CHUNKS = "chunks"
SOURCE_DEGRADED = "degraded"

# EmbedRequest 未携带 chunks 时，载荷必然退化（或取默认值）的字段。
_LOST_CONTRACT_FIELDS: tuple[str, ...] = (
    "text（正文；表格场景应为 HTML，dense_text 是去 HTML 的纯文本）",
    "element_type",
    "chunk_index / element_id",
    "milvus_id",
    "kb_code",
    "source",
    "parent_id",
    "metadata",
    "level / disabled / is_deleted",
)


@dataclass
class _PayloadSource:
    """载荷来源解析结果。"""

    kind: str
    rows: list[dict[str, Any]]
    """与 ``request.inputs`` 同序的行来源（用于构造载荷）。"""
    embedding_texts: list[str]
    """与 ``request.inputs`` 同序的 embedding 文本（用于算向量）。"""
    options: PayloadOptions
    warnings: list[Warning_] = field(default_factory=list)
    texts_come_from: str = "request.inputs"


def run_embed(
    request: EmbedRequest,
    *,
    backend: EmbeddingBackend,
    settings: EmbedSettings | None = None,
    chunks_info: Sequence[Any] | None = None,
) -> EmbedResult:
    """向量化入口。

    Args:
        request: 契约 ``EmbedRequest``（document_id + inputs + 可选 chunks + model/batch_size）。
        backend: 可插拔后端（``OllamaHttpBackend`` / ``DeterministicStubBackend`` / ``NullBackend``）。
        settings: 运行配置；``None`` 时读环境变量。
        chunks_info: 可选的进程内行来源覆盖（优先级最高）。
            ``None`` 时按 ``request.chunks`` → 退化路径 依次回落。

    Returns:
        ``EmbedResult``：vectors（扁平）+ payloads（扁平，按 MILVUS_BATCH_SIZE 可在下游分批）。
        分批信息放在 ``warnings`` 里的**信息型**告警（契约 extra="forbid"，无额外字段可用）。
    """
    cfg = settings or EmbedSettings.from_env()
    warnings: list[Warning_] = []

    # --- 1. 模型名 ------------------------------------------------------- #
    resolved_model = cfg.resolve_model(request.model)

    inputs = list(request.inputs)
    batch_size = int(request.batch_size or cfg.batch_size)

    # --- 2. 载荷来源 ----------------------------------------------------- #
    source = _resolve_source(request, cfg, chunks_info)
    warnings.extend(source.warnings)

    if not inputs:
        warnings.append(
            Warning_(
                stage=STAGE,
                message="EmbedRequest.inputs 为空：未计算任何向量，载荷为空列表。",
                detail={"informational": True, "inputs": 0},
            )
        )

    # --- 3. 分批 + 串行调用 ---------------------------------------------- #
    vectors: list[Vector] = []
    chunks = chunk_texts(source.embedding_texts, batch_size)
    embed_batch_sizes: list[int] = []
    cursor = 0  # 全局输入下标：批间串行、批内保序，保证 Vector 与 inputs 严格对齐
    for batch_index, batch in enumerate(chunks):
        raw_vectors = backend.embed(batch, model=resolved_model)
        if len(raw_vectors) != len(batch):
            raise EmbeddingBackendError(
                f"后端返回向量条数与输入不一致：batch={batch_index}, "
                f"input={len(batch)}, vectors={len(raw_vectors)}"
            )
        embed_batch_sizes.append(len(batch))
        for text_index, raw_vector in enumerate(raw_vectors):
            item = inputs[cursor]
            cursor += 1
            values = [float(x) for x in raw_vector]
            if len(values) != DENSE_DIM:
                raise EmbedDimensionError(
                    f"不支持的 dense 向量维度: {len(values)}（仅支持 {DENSE_DIM}）；"
                    f"chunk_id={item.chunk_id!r}（batch={batch_index}, offset={text_index}）"
                )
            vectors.append(Vector(chunk_id=item.chunk_id, vector=values, dim=len(values)))

    # --- 4. 一致性告警 + 载荷 -------------------------------------------- #
    warnings.extend(_dense_text_mismatch_warnings(source, inputs))
    payloads = build_payloads(source.rows, vectors, source.options)

    # --- 5. 分批信息（只分组，不写入） ----------------------------------- #
    batch_sizes = payload_batch_sizes(len(payloads), cfg.payload_batch_size)
    warnings.append(
        Warning_(
            stage=STAGE,
            message=(
                f"载荷分批：{len(payloads)} 条 → {len(batch_sizes)} 批"
                f"（{'/'.join(str(s) for s in batch_sizes) or '-'}），"
                f"批大小 {cfg.payload_batch_size}（对齐 MILVUS_BATCH_SIZE）；"
                f"embedding 调用 {len(embed_batch_sizes)} 次（批大小 {batch_size}，批间串行）。"
            ),
            detail={
                "informational": True,
                "source": source.kind,
                "payload_batch_size": cfg.payload_batch_size,
                "payload_batches": len(batch_sizes),
                "payload_batch_sizes": batch_sizes,
                "embed_calls": len(embed_batch_sizes),
                "embed_batch_size": batch_size,
                "embed_batch_sizes": embed_batch_sizes,
                "max_parallel_batches": cfg.max_parallel_batches,
                "writes_performed": 0,
            },
        )
    )

    log.info(
        "[embed] document_id=%s source=%s model=%s vectors=%d payloads=%d batches=%s",
        request.document_id,
        source.kind,
        resolved_model,
        len(vectors),
        len(payloads),
        batch_sizes,
    )

    return EmbedResult(
        status="success",
        document_id=request.document_id,
        model=resolved_model,
        dim=DENSE_DIM,
        vectors=vectors,
        payloads=payloads,
        warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# 来源解析
# --------------------------------------------------------------------------- #
def _resolve_source(
    request: EmbedRequest,
    settings: EmbedSettings,
    chunks_info: Sequence[Any] | None,
) -> _PayloadSource:
    """按优先级决定载荷来源与 embedding 文本。"""
    inputs = list(request.inputs)

    # (1) 进程内显式行来源（最高优先级：调用方直接给定权威行）
    if chunks_info is not None:
        rows = _rows_from_chunks_info(chunks_info, inputs)
        options, source_warnings = _options_for_chunks_info(request, settings, rows)
        return _PayloadSource(
            kind=SOURCE_CHUNKS_INFO,
            rows=rows,
            embedding_texts=[item.dense_text for item in inputs],
            options=options,
            warnings=source_warnings,
            texts_come_from="request.inputs",
        )

    # (2) 契约权威来源：EmbedRequest.chunks（编排器下发 chunk-service 的 Chunk 列表）
    if request.chunks is not None:
        rows, texts = _rows_from_request_chunks(request.chunks, inputs)
        return _PayloadSource(
            kind=SOURCE_CHUNKS,
            rows=rows,
            embedding_texts=texts,
            options=PayloadOptions(
                document_id=request.document_id,
                # provided：Chunk.chunk_index 已经是 chunk-service 算好的最终值，
                # 这里**不做** element_id 探测、也**不**产生降级告警
                chunk_index_mode="provided",
                dim=settings.dim,
                # chunks 路径的契约校验：text 必须来自 Chunk.text，milvus_id 必须存在
                require_text=True,
                require_milvus_id=True,
                # Chunk 顶层字段（level/kb_code/disabled/is_deleted/source/doc_id/
                # parent_id/tags/created_at）是最终值：level=0 / disabled=0 如实保留，
                # created_at 优先取 Chunk.created_at
                authoritative=True,
            ),
            texts_come_from="request.chunks",
        )

    # (3) 退化路径：只有 chunk_id + dense_text，仅够算向量
    options = PayloadOptions(
        document_id=request.document_id,
        # 契约里没有 element_id：parser_element_id 模式会直接拒绝，故退化为按输入顺序编号
        chunk_index_mode="legacy",
        dim=settings.dim,
    )
    degraded = Warning_(
        stage=STAGE,
        message=(
            "载荷上下文退化（EmbedRequest.chunks 为 None）：本请求只带 chunk_id + dense_text，"
            "无法还原权威行字段；text 退化为 dense_text，element_type 默认 text，"
            "chunk_index 按输入顺序编号，kb_code/source/parent_id/metadata 缺失，"
            "level/disabled/is_deleted 取默认值(1/1/0)。"
            "**该路径的载荷仅适用于「只要向量、不落库」的场景，不可直接 upsert**；"
            "要落库请下发 EmbedRequest.chunks（编排器已如此实现）或传 chunks_info。"
        ),
        detail={
            "informational": False,
            "degraded": True,
            "contract_gap": (
                "EmbedRequest.chunks 为 None：本请求只带了 inputs（chunk_id + dense_text）"
            ),
            "lost_fields": list(_LOST_CONTRACT_FIELDS),
            "chunk_index_mode": "legacy",
            "writes_performed": 0,
        },
    )
    return _PayloadSource(
        kind=SOURCE_DEGRADED,
        rows=[
            {
                "chunk_id": item.chunk_id,
                "dense_text": item.dense_text,
                "text": item.dense_text,
                "document_id": None,
            }
            for item in inputs
        ],
        embedding_texts=[item.dense_text for item in inputs],
        options=options,
        warnings=[degraded],
        texts_come_from="request.inputs",
    )


def _options_for_chunks_info(
    request: EmbedRequest,
    settings: EmbedSettings,
    rows: Sequence[dict[str, Any]],
) -> tuple[PayloadOptions, list[Warning_]]:
    """``chunks_info`` 路径的选项：保留 element_id 探测与 legacy 降级语义。"""
    warnings: list[Warning_] = []
    mode = settings.chunk_index_mode

    if mode == "parser_element_id" and not _any_row_has(rows, "element_id"):
        if not _any_row_has(rows, "chunk_index"):
            # 两者皆无：无法确定文档内顺序，按 ingest_file.py:561-582 的
            # 「不静默兜底」原则直接拒绝，而不是拿输入下标伪造 chunk_index。
            raise PayloadContractError(
                "载荷行来源既没有 element_id 也没有 chunk_index，无法确定文档内顺序，"
                "拒绝构造载荷。请提供 element_id（原始解析元素）或 chunk_index"
                "（ChunkResult.chunks 即如此），或显式设置 INGEST_EMBED_CHUNK_INDEX_MODE。"
            )
        # 行来源只提供 chunk_index（契约 Chunk.chunk_index 在 parser_element_id
        # 模式下**本身就是 element_id 的解析结果**），因此这里降级为 legacy，
        # 而不是按 ingest_file.py:561-582 直接拒绝。
        mode = "legacy"
        warnings.append(
            Warning_(
                stage=STAGE,
                message=(
                    "chunk_index_mode 降级：行来源只有 chunk_index、没有 element_id，"
                    "已将 parser_element_id 降级为 legacy（直接采用来源 chunk_index）。"
                    "若来源是原始解析元素，请提供 element_id 以获得与主服务一致的编号。"
                ),
                detail={
                    "informational": True,
                    "requested_mode": settings.chunk_index_mode,
                    "effective_mode": "legacy",
                },
            )
        )

    return (
        PayloadOptions(
            document_id=request.document_id,
            chunk_index_mode=mode,
            dim=settings.dim,
        ),
        warnings,
    )


def _rows_from_chunks_info(
    chunks_info: Sequence[Any], inputs: Sequence[Any]
) -> list[dict[str, Any]]:
    """把进程内 ``chunks_info`` 归一化为与 ``inputs`` 同序的行来源。"""
    items = list(chunks_info)
    if len(items) != len(inputs):
        raise EmbeddingBackendError(
            f"chunks_info 与 request.inputs 数量不一致：chunks={len(items)}, inputs={len(inputs)}"
        )
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        row = as_row_mapping(item)
        row.setdefault("chunk_id", inputs[index].chunk_id)
        row.setdefault("dense_text", inputs[index].dense_text)
        rows.append(row)
    return rows


def _rows_from_request_chunks(
    chunks: Sequence[Any], inputs: Sequence[Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """把 ``EmbedRequest.chunks`` 归一化并按 ``inputs.chunk_id`` 对齐。

    **不按位置对齐**：先校验两侧 ``chunk_id`` 集合完全一致（且各自无重复），
    再按 ``inputs`` 顺序（= 向量顺序）取行。

    Returns:
        (与 inputs 同序的行来源, 与 inputs 同序的 embedding 文本)。
        embedding 文本取自 ``Chunk.dense_text``；为空时回落 ``inputs[i].dense_text``
        并标记，供上层告警；两者都为空则报错。

    Raises:
        PayloadContractError: chunk_id 缺失/重复、两侧集合不一致、dense_text 全空。
    """
    by_id: dict[str, dict[str, Any]] = {}
    for item in chunks:
        row = as_row_mapping(item)
        chunk_id = str(row.get("chunk_id") or "")
        if not chunk_id:
            raise PayloadContractError("EmbedRequest.chunks 中存在缺少 chunk_id 的切片")
        if chunk_id in by_id:
            raise PayloadContractError(
                f"EmbedRequest.chunks 中 chunk_id 重复: {chunk_id!r}（同一主键会互相覆盖）"
            )
        by_id[chunk_id] = row

    input_ids = [item.chunk_id for item in inputs]
    if len(set(input_ids)) != len(input_ids):
        duplicates = sorted({cid for cid in input_ids if input_ids.count(cid) > 1})
        raise PayloadContractError(f"EmbedRequest.inputs 中 chunk_id 重复: {duplicates[:5]}")

    missing_in_chunks = sorted(set(input_ids) - set(by_id))
    missing_in_inputs = sorted(set(by_id) - set(input_ids))
    if missing_in_chunks or missing_in_inputs:
        raise PayloadContractError(
            "EmbedRequest.chunks 与 inputs 的 chunk_id 集合不一致，拒绝按位置静默对齐："
            f"inputs={len(input_ids)} 条、chunks={len(by_id)} 条；"
            f"chunks 缺少 {missing_in_chunks[:5]}、inputs 缺少 {missing_in_inputs[:5]}"
        )

    rows: list[dict[str, Any]] = []
    texts: list[str] = []
    fallback_ids: list[str] = []
    for index, item in enumerate(inputs):
        row = by_id[item.chunk_id]
        rows.append(row)
        chunk_dense_text = str(row.get("dense_text") or "")
        if chunk_dense_text.strip():
            texts.append(chunk_dense_text)
        elif item.dense_text.strip():
            # 兜底：Chunk.dense_text 为空时用 inputs 的文本，避免算出空串向量
            texts.append(item.dense_text)
            fallback_ids.append(item.chunk_id)
        else:
            raise PayloadContractError(
                "chunk 的 dense_text 与 inputs[i].dense_text 均为空，无法向量化："
                f"chunk_id={item.chunk_id!r}（index={index}）"
            )
    if fallback_ids:
        log.warning(
            "[embed] %d 条 chunk 的 dense_text 为空，已回落 request.inputs.dense_text：%s",
            len(fallback_ids),
            fallback_ids[:5],
        )
    return rows, texts


# --------------------------------------------------------------------------- #
# 告警
# --------------------------------------------------------------------------- #
def _row_has(row: Any, key: str) -> bool:
    """判断行来源是否提供了某字段（顶层优先，其次 metadata 子字典）。"""
    if not isinstance(row, dict):
        row = as_row_mapping(row)
    if row.get(key) not in (None, ""):
        return True
    nested = row.get("metadata")
    if isinstance(nested, dict) and nested.get(key) not in (None, ""):
        return True
    return False


def _any_row_has(rows: Sequence[Any], key: str) -> bool:
    return any(_row_has(row, key) for row in rows)


def _dense_text_mismatch_warnings(
    source: _PayloadSource, inputs: Sequence[Any]
) -> list[Warning_]:
    """两类 dense_text 不一致告警。"""
    warnings: list[Warning_] = []

    # (a) 行来源自带的 dense_text ≠ 实际用于计算的文本（chunks_info 场景）
    row_mismatch = [
        index
        for index, (row, text) in enumerate(
            zip(source.rows, source.embedding_texts, strict=False)
        )
        if str(row.get("dense_text") or "").strip() and str(row["dense_text"]) != text
    ]
    if row_mismatch:
        warnings.append(
            Warning_(
                stage=STAGE,
                message=(
                    f"{len(row_mismatch)} 条载荷的 dense_text 与实际用于计算的文本不一致；"
                    "向量只由 embedding 输入（request.inputs / request.chunks 的 dense_text）计算。"
                ),
                detail={
                    "informational": False,
                    "dense_text_mismatch_count": len(row_mismatch),
                    "first_mismatch_index": row_mismatch[0],
                    "texts_come_from": source.texts_come_from,
                },
            )
        )

    # (b) request.inputs.dense_text 与权威来源（Chunk.dense_text）不一致 → 以 Chunk 为准
    input_mismatch = [
        index
        for index, (item, text) in enumerate(zip(inputs, source.embedding_texts, strict=False))
        if item.dense_text != text
    ]
    if input_mismatch:
        warnings.append(
            Warning_(
                stage=STAGE,
                message=(
                    f"{len(input_mismatch)} 条 request.inputs.dense_text 与权威来源"
                    f"（{source.texts_come_from}）不一致；向量已按权威来源计算，"
                    "request.inputs 中的值被忽略。请上游保证两者同源。"
                ),
                detail={
                    "informational": False,
                    "inputs_dense_text_ignored_count": len(input_mismatch),
                    "first_mismatch_index": input_mismatch[0],
                    "texts_come_from": source.texts_come_from,
                },
            )
        )

    return warnings
