"""Milvus 行载荷构造 —— ``_document_to_dict`` 的移植。

来源（只读参考）：
  * ``reemoon-ai-sys\\app\\ai\\ingest\\ingest_file.py:585-674``  —— ``_document_to_dict``
    （字段映射的权威定义；:664-668 的「空值可选字段不下发」注释也在此）。
  * ``...\\ingest_file.py:442-450``  —— ``_RESERVED_MILVUS_FIELDS``
  * ``...\\ingest_file.py:436-439``  —— ``_MILVUS_INGEST_ONLY_FIELDS``
  * ``...\\ingest_file.py:537-544``  —— ``_as_int``
  * ``...\\ingest_file.py:561-582``  —— ``_resolve_source_chunk_index``
  * ``reemoon-ai-sys\\app\\ai\\ingest\\chunk_identity.py:28-32`` —— ``milvus_pk``
  * ``reemoon-ai-sys\\app\\services\\document_service.py:267/275-277``
    —— ``MILVUS_BATCH_SIZE = 100`` 与 ``_milvus_batches``

**本模块只构造字典，不做任何写入动作**：没有 pymilvus 依赖、没有 insert/upsert。
载荷里**永远不会有 `sparse_vector`**（由 Milvus 服务端 BM25 Function 生成，
milvus_schema.py:62-69），构造后会强制断言。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.domain import EmbedDimensionError, PayloadContractError, SparseVectorInPayloadError

DENSE_DIM = 1024
MILVUS_BATCH_SIZE = 100
CREATED_AT_FORMAT = "%Y-%m-%d %H:%M:%S"

SPARSE_FIELD = "sparse_vector"
"""sparse 字段名。来源 milvus_schema.py:7。本服务**不得**产出该字段。"""

# 空值即不下发的可选字段。来源 ingest_file.py:664-668：
# 「Milvus 动态字段在首次写入时按值推断类型，空数组 / None 会推断失败，故直接省略」。
OPTIONAL_DROPPED_FIELDS: tuple[str, ...] = ("parent_id", "tags", "metadata")

# 来源 ingest_file.py:442-450（逐条对齐，顺序按来源整理）
RESERVED_MILVUS_FIELDS = frozenset(
    {
        "id",
        "vector",
        "text",
        "doc_id",
        "chunk_id",
        "kb_code",
        "parent_id",
        "source",
        "file_name",
        "element_type",
        "chunk_index",
        "tags",
        "metadata",
        "level",
        "effective_level",
        "is_deleted",
        "disabled",
        "created_at",
        "business_domain_code",
        "business_domain_id",
        "knowledge_base_id",
        "document_id",
        # 解析侧表格纯文本：仅用于入库时计算 dense 向量，不落 Milvus metadata JSON
        "table_text",
    }
)

# 来源 ingest_file.py:436-439 + constants/ingest_metadata.py:177
MILVUS_INGEST_ONLY_FIELDS = frozenset({"embedding_metadata"})

# 本服务自身的内部键，绝不能进 metadata JSON
_INTERNAL_KEYS = frozenset({"dense_text", "milvus_id", "element_id", "is_stub", "collection"})

PAYLOAD_FIELD_ORDER: tuple[str, ...] = (
    "id",
    "vector",
    "text",
    "doc_id",
    "chunk_id",
    "kb_code",
    "parent_id",
    "source",
    "element_type",
    "chunk_index",
    "tags",
    "metadata",
    "level",
    "is_deleted",
    "disabled",
    "created_at",
)
"""载荷字段顺序，与 ingest_file.py:645-662 的 dict 顺序一致。"""


# --------------------------------------------------------------------------- #
# 选项
# --------------------------------------------------------------------------- #
class PayloadOptions(BaseModel):
    """载荷构造参数（与契约无关的内部选项对象）。"""

    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(default="", description="兜底 doc_id（来源缺失时使用）")
    chunk_index_mode: str = Field(
        default="parser_element_id",
        description=(
            "parser_element_id=读 element_id（缺失即拒绝，对齐 ingest_file.py:561-582）；"
            "legacy=用来源自带的 chunk_index；"
            "provided=同 legacy，但语义上表示「chunk_index 已是 chunk-service 的最终值」"
            "（run_embed 处理 EmbedRequest.chunks 时使用）"
        ),
    )
    dim: int = Field(default=DENSE_DIM, description="dense 维度硬校验值")
    created_at: str | None = Field(
        default=None,
        description="显式 created_at（便于重放/测试）；None 时取当前时间",
    )
    kb_code: str | None = Field(default=None, description="兜底 kb_code")
    source: str | None = Field(default=None, description="兜底 source")
    element_type: str | None = Field(default=None, description="兜底 element_type")
    level: int | None = Field(default=None, description="兜底 level")
    disabled: int | None = Field(default=None, description="兜底 disabled")
    is_deleted: int | None = Field(default=None, description="兜底 is_deleted")
    default_element_type: str = Field(default="text")
    validate_dim: bool = Field(default=True, description="是否校验向量长度 == dim")
    require_milvus_id: bool = Field(
        default=False,
        description=(
            "True=行来源必须提供 milvus_id（契约 Chunk.milvus_id），缺失即报错；"
            "False=缺失时由 chunk_id 确定性推导（chunk_identity.milvus_pk）"
        ),
    )
    require_text: bool = Field(
        default=False,
        description=(
            "True=行来源必须提供非空 text（落库正文，table 为 HTML），**不允许**回落到 dense_text；"
            "False=允许回落（对齐 _document_to_dict 的兜底语义）"
        ),
    )
    authoritative: bool = Field(
        default=False,
        description=(
            "True=行来源（契约 Chunk）的顶层字段是**最终值**："
            "level 不再走 ingest_file.py:658 的 `or` 链（该链会把 level=0 变成 1），"
            "created_at 优先取来源值，falsy 值一律如实保留。"
            "run_embed 处理 EmbedRequest.chunks 时打开"
        ),
    )


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int) -> int:
    """宽松转 int：None/空串/非法值统一回落默认值。来源 ingest_file.py:537-544。"""
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def as_row_mapping(chunk_info: Any) -> dict[str, Any]:
    """把各种「行来源」形态归一化为 dict。

    兼容：``dict`` / pydantic 模型（``model_dump``）/ 带 ``__dict__`` 的对象 /
    契约 ``Chunk``（其 ``metadata`` 会作为额外元数据来源）。
    （形态兼容思路对齐 ingest_file.py:690-719 ``_normalize_elements``。）

    ``run_embed`` 也用本函数归一化 ``EmbedRequest.chunks``，保证两条路径的
    「行来源」解释方式完全一致。
    """
    if chunk_info is None:
        return {}
    if isinstance(chunk_info, Mapping):
        return dict(chunk_info)
    dump = getattr(chunk_info, "model_dump", None)
    if callable(dump):
        return dict(dump())
    if hasattr(chunk_info, "__dict__"):
        return {k: v for k, v in vars(chunk_info).items() if not k.startswith("_")}
    raise PayloadContractError(
        f"无法把 {type(chunk_info).__name__} 解释为载荷行来源（期望映射 / pydantic 模型 / 对象）"
    )


# 兼容旧名（模块内部/外部均可见）
_as_mapping = as_row_mapping


def _flatten_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    """把 ``metadata`` 子字典摊平到顶层，使解析器元数据能被统一过滤。

    对齐来源语义：``_document_to_dict`` 拿到的是「节点 metadata」这一张扁平表；
    本服务的行来源既可能把解析器元数据摊在顶层，也可能放在 ``metadata`` 里。

    优先级（**逐字段**，不是整表覆盖）：
      1. 顶层非空值（契约 ``Chunk`` 的顶层字段，如 ``level`` / ``kb_code`` / ``source``）；
      2. 顶层为空（``None`` / ``""``）时，保留 ``metadata`` 里的同名值（兼容旧形态）。

    注意：``0`` 与 ``[]`` **不算空**——``level=0`` / ``disabled=0`` 这类"合法但 falsy"
    的值必须如实保留（用 ``in (None, "")`` 而不是 ``or`` / ``not`` 判断）。
    """
    nested = raw.get("metadata")
    if not isinstance(nested, Mapping):
        return dict(raw)

    merged = dict(nested)
    for key, value in raw.items():
        if key == "metadata":
            continue
        if value is None or value == "":
            # 顶层为空：若 metadata 里已有非空值则保留它（顶层「未提供」≠「显式清空」）
            if merged.get(key) not in (None, ""):
                continue
        merged[key] = value
    merged["metadata"] = dict(nested)
    return merged


def _resolve_source_chunk_index(raw: dict[str, Any]) -> int:
    """读取解析侧文档级全局序号；缺失或非法时**拒绝**（不静默兜底）。

    来源 ingest_file.py:561-582。
    """
    value = raw.get("element_id")
    try:
        source_chunk_index = int(value)
    except (TypeError, ValueError) as exc:
        doc_id = raw.get("document_id") or raw.get("doc_id")
        chunk_id = raw.get("chunk_id")
        raise PayloadContractError(
            "[embed] 切片缺少合法的解析侧 element_id，拒绝构造载荷: "
            f"doc_id={doc_id!r}, chunk_id={chunk_id!r}, element_id={value!r}"
        ) from exc
    if source_chunk_index < 0:
        raise PayloadContractError(
            f"[embed] 解析侧 element_id 不能为负数: element_id={value!r}"
        )
    return source_chunk_index


def milvus_pk(chunk_id: str) -> int:
    """由 chunk_id 推导 Milvus INT64 主键。来源 chunk_identity.py:28-32，逐位对齐。"""
    digest = hashlib.sha256(str(chunk_id).encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], byteorder="big", signed=True)
    return value % (2**63 - 1 + 1)


def extract_vector(vector: Any) -> list[float]:
    """从 ``Vector`` / ``{"vector": [...]}`` / 裸序列中取出向量。"""
    if hasattr(vector, "vector"):
        raw = vector.vector
    elif isinstance(vector, Mapping) and "vector" in vector:
        raw = vector["vector"]
    elif isinstance(vector, (list, tuple)):
        raw = vector
    else:
        raise PayloadContractError(
            f"无法从 {type(vector).__name__} 取出向量（期望 Vector / {{'vector': [...]}} / 序列）"
        )
    return [float(x) for x in raw]


def vector_chunk_id(vector: Any) -> str | None:
    """取出 ``Vector.chunk_id``（裸序列返回 None）。"""
    chunk_id = getattr(vector, "chunk_id", None)
    if chunk_id is None and isinstance(vector, Mapping):
        chunk_id = vector.get("chunk_id")
    return None if chunk_id is None else str(chunk_id)


def assert_no_sparse_vector(payload: Mapping[str, Any]) -> None:
    """守住「载荷绝不含 sparse_vector」这条硬约束（milvus_schema.py:62-69）。"""
    if SPARSE_FIELD in payload:
        raise SparseVectorInPayloadError(
            f"载荷违规包含 {SPARSE_FIELD}：该字段必须由 Milvus 服务端 BM25 Function "
            f"（text_to_bm25_sparse）生成，本服务不得下发。chunk_id={payload.get('chunk_id')!r}"
        )
    raw_metadata = payload.get("metadata")
    if isinstance(raw_metadata, Mapping) and SPARSE_FIELD in raw_metadata:
        raise SparseVectorInPayloadError(
            f"载荷 metadata 违规包含 {SPARSE_FIELD}: chunk_id={payload.get('chunk_id')!r}"
        )


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def build_payloads(
    chunks_info: Sequence[Any],
    vectors: Sequence[Any],
    options: PayloadOptions | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """构造「可直接 upsert 到 Milvus」的行载荷列表（**不执行写入**）。

    Args:
        chunks_info: 与 ``vectors`` 等长的行来源序列。
        vectors: 向量序列（``ingest_contracts.Vector`` / ``{"vector": [...]}`` / 裸序列）。
        options: ``PayloadOptions`` 或其等价映射。

    Returns:
        载荷字典列表，字段见 ``PAYLOAD_FIELD_ORDER``；空值可选字段不下发。

    Raises:
        PayloadContractError: 数量错位 / chunk_id 错位 / element_id 非法。
        EmbedDimensionError: 向量维度不是 ``options.dim``。
        SparseVectorInPayloadError: 载荷出现 ``sparse_vector``。
    """
    opts = _coerce_options(options)
    items = list(chunks_info)
    vecs = list(vectors)
    if len(items) != len(vecs):
        raise PayloadContractError(
            f"chunks_info 与 vectors 数量不一致：chunks={len(items)}, vectors={len(vecs)}"
        )

    payloads: list[dict[str, Any]] = []
    for index, (chunk_info, vector) in enumerate(zip(items, vecs, strict=True)):
        payload = build_payload(chunk_info, vector, opts, index=index)
        assert_no_sparse_vector(payload)
        payloads.append(payload)
    return payloads


def build_payload(
    chunk_info: Any,
    vector: Any,
    options: PayloadOptions | Mapping[str, Any] | None = None,
    *,
    index: int = 0,
) -> dict[str, Any]:
    """构造单行载荷。算法逐条对齐 ``_document_to_dict``（ingest_file.py:585-674）。"""
    opts = _coerce_options(options)
    raw = _flatten_metadata(as_row_mapping(chunk_info))
    chunk_id = str(raw.get("chunk_id") or "")
    dense_text = str(raw.get("dense_text") or "")

    # --- chunk_index --------------------------------------------------------------- #
    if opts.chunk_index_mode == "parser_element_id":
        effective_chunk_index = _resolve_source_chunk_index(raw)
    elif opts.chunk_index_mode in ("legacy", "provided"):
        # provided：chunk-service 产出的 Chunk.chunk_index 已经是最终值，直接采用
        effective_chunk_index = _as_int(raw.get("chunk_index"), index)
    else:
        raise PayloadContractError(f"[embed] 未知 chunk_index_mode={opts.chunk_index_mode!r}")

    doc_id = str(
        raw.get("document_id") or raw.get("doc_id") or opts.document_id or ""
    )

    # --- 主键：优先用来源 milvus_id，缺失则由 chunk_id 确定性推导（同源同主键） -------
    raw_milvus_id = raw.get("milvus_id")
    if raw_milvus_id is None or raw_milvus_id == "":
        if opts.require_milvus_id:
            raise PayloadContractError(
                "行来源缺少 milvus_id（契约 Chunk.milvus_id 为必填），拒绝构造载荷："
                f"chunk_id={chunk_id!r}"
            )
        id_value = milvus_pk(chunk_id)
    else:
        id_value = int(raw_milvus_id)

    # --- text：落库正文（table 为 HTML），与 dense_text 严格区分 ---------------------
    raw_text = raw.get("text")
    if raw_text is None or str(raw_text).strip() == "":
        if opts.require_text:
            # 对齐 ingest_file.py:923-927 —— 空白正文按空处理，直接拒绝
            raise PayloadContractError(
                "行来源缺少非空 text（落库正文；table 场景必须是 HTML），"
                "拒绝用 dense_text 顶替（会把去 HTML 的纯文本写进 Milvus，BM25 索引结构丢失）："
                f"chunk_id={chunk_id!r}, dense_text={dense_text[:40]!r}"
            )
        text = dense_text
    else:
        text = str(raw_text)

    element_type = str(
        raw.get("element_type") or opts.element_type or opts.default_element_type
    ).lower()
    source = str(raw.get("source") or raw.get("file_name") or opts.source or "")
    parent_id = raw.get("parent_id") or None

    # --- 其余解析器元数据收进 metadata map（业务领域靠分区隔离，不落库） -------------
    extra_metadata = {
        key: value
        for key, value in raw.items()
        if key not in RESERVED_MILVUS_FIELDS
        and key not in MILVUS_INGEST_ONLY_FIELDS
        and key not in _INTERNAL_KEYS
        and value is not None
    }

    embedding = extract_vector(vector)
    if opts.validate_dim and len(embedding) != opts.dim:
        raise EmbedDimensionError(
            f"不支持的 dense 向量维度: {len(embedding)}（仅支持 {opts.dim}）"
            f"，chunk_id={chunk_id!r}"
        )

    expected_chunk_id = vector_chunk_id(vector)
    if expected_chunk_id is not None and chunk_id and expected_chunk_id != chunk_id:
        raise PayloadContractError(
            f"vector.chunk_id 与行来源 chunk_id 错位：vector={expected_chunk_id!r}, "
            f"chunk={chunk_id!r}（index={index}）"
        )

    tags_value = raw.get("tags")
    tags: list[Any] = list(tags_value) if isinstance(tags_value, (list, tuple)) else []

    result: dict[str, Any] = {
        "id": id_value,
        "vector": embedding,
        "text": text,
        "doc_id": doc_id,
        "chunk_id": chunk_id,
        "kb_code": str(
            raw.get("kb_code") or raw.get("knowledge_base_id") or opts.kb_code or ""
        ),
        "parent_id": parent_id,
        "source": source,
        "element_type": element_type,
        "chunk_index": effective_chunk_index,
        "tags": tags,
        "metadata": extra_metadata,
        "level": _resolve_level(raw, opts),
        "is_deleted": _as_int(raw.get("is_deleted"), _as_int(opts.is_deleted, 0)),
        "disabled": _as_int(raw.get("disabled"), _as_int(opts.disabled, 1)),
        "created_at": _resolve_created_at(raw, opts),
    }

    # 空值可选字段不下发（ingest_file.py:664-668）
    for optional_key in OPTIONAL_DROPPED_FIELDS:
        if not result.get(optional_key):
            result.pop(optional_key, None)

    assert_no_sparse_vector(result)
    return result


def _resolve_level(raw: dict[str, Any], opts: PayloadOptions) -> int:
    """解析 ``level``。

    两条语义刻意不同：

    * ``authoritative``（契约 ``Chunk`` 路径）—— ``Chunk.level`` 是最终值，
      **不做** ``or`` 兜底：``level=0`` 如实保留为 0（需求明确要求不要复刻源坑）。
    * 兼容路径 —— 逐位对齐 ``ingest_file.py:658`` 的
      ``level = _as_int(level or effective_level, 1)``：``level=0`` 会被 ``or`` 吞掉变成 1。
      这是已知的源实现坑，只在非权威路径保留以维持与主服务一致的行为。
    """
    default = _as_int(opts.level, 1)
    if opts.authoritative:
        value = raw.get("level")
        if value is None:
            value = raw.get("effective_level")
        return _as_int(value, default)
    return _as_int(raw.get("level") or raw.get("effective_level"), default)


def _resolve_created_at(raw: dict[str, Any], opts: PayloadOptions) -> str:
    """解析 ``created_at``（``"%Y-%m-%d %H:%M:%S"``）。

    * ``authoritative``：优先 ``Chunk.created_at``，为空才用 ``opts.created_at`` / 当前时间；
    * 兼容路径：对齐 ``ingest_file.py:661``（恒取当前时间，允许 ``opts.created_at`` 覆盖）。
    """
    if opts.authoritative:
        from_source = str(raw.get("created_at") or "").strip()
        if from_source:
            return from_source
    return opts.created_at or datetime.now().strftime(CREATED_AT_FORMAT)


def _coerce_options(options: PayloadOptions | Mapping[str, Any] | None) -> PayloadOptions:
    if options is None:
        return PayloadOptions()
    if isinstance(options, PayloadOptions):
        return options
    if isinstance(options, Mapping):
        return PayloadOptions(**dict(options))
    raise PayloadContractError(
        f"options 类型非法：{type(options).__name__}（期望 PayloadOptions 或映射）"
    )


# --------------------------------------------------------------------------- #
# 分批（对齐 document_service.py:267/275-277）
# --------------------------------------------------------------------------- #
def iter_payload_batches(
    payloads: Sequence[dict[str, Any]], size: int = MILVUS_BATCH_SIZE
) -> list[list[dict[str, Any]]]:
    """按 ``MILVUS_BATCH_SIZE`` 切分载荷，返回批次列表（**不写入**）。

    对齐 ``document_service._milvus_batches``（:275-277）：
    ``[items[start:start+size] for start in range(0, len(items), size)]``。
    """
    if size < 1:
        raise PayloadContractError(f"分批大小必须 >= 1，收到 {size}")
    items = list(payloads)
    return [items[start : start + size] for start in range(0, len(items), size)]


def payload_batch_sizes(count: int, size: int = MILVUS_BATCH_SIZE) -> list[int]:
    """只算每批条数（250 条 + 100 → [100, 100, 50]）。"""
    if size < 1:
        raise PayloadContractError(f"分批大小必须 >= 1，收到 {size}")
    if count <= 0:
        return []
    return [min(size, count - start) for start in range(0, count, size)]


def chunk_texts(texts: Iterable[str], size: int) -> list[list[str]]:
    """把文本序列按 ``size`` 切成批（embedding 批，默认 10）。"""
    if size < 1:
        raise PayloadContractError(f"批大小必须 >= 1，收到 {size}")
    items = [str(t) for t in texts]
    return [items[start : start + size] for start in range(0, len(items), size)]
