"""Milvus 字段映射与 metadata 渲染（``ingest_file.py`` 相关片段移植）。

忠实移植（只读参考，**未修改**）：
  * ``ingest_file.py:436-450``  ``_MILVUS_INGEST_ONLY_FIELDS`` / ``_RESERVED_MILVUS_FIELDS``
  * ``ingest_file.py:537-546``  ``_as_int``
  * ``ingest_file.py:561-582``  ``_resolve_source_chunk_index``
  * ``ingest_file.py:585-674``  ``_document_to_dict``
  * ``ingest_file.py:722-744``  ``_build_embedding_metadata``
  * ``app/constants/ingest_metadata.py:158-173``
    ``EMBED_METADATA_WHITELIST`` / ``LLM_METADATA_WHITELIST`` / ``EMBEDDING_METADATA_KEY``

另外补了两个**只用于复刻 llama_index 预算口径**的纯函数：
:func:`metadata_str_for_mode` 与 :func:`splitter_metadata_str`，它们逐字符等价于
``llama_index.core.schema.BaseNode.get_metadata_str``（``schema.py:337-358``，
``metadata_template="{key}: {value}"``、``metadata_separator="\\n"``）与
``MetadataAwareTextSplitter._get_metadata_str``（``interface.py:270-281``：
取 EMBED / LLM 两种渲染里**较长的一个**）。

差异（仅日志）：``_document_to_dict`` 末尾原来的 ``log.info`` 降级为 ``logger.debug``
（每个切片一条 INFO 对服务来说太吵），不影响任何落库字段。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping, Sequence

from app.domain.identity import milvus_pk

logger = logging.getLogger("chunk_service.metadata")

# --------------------------------------------------------------------------- #
# 常量（app/constants/ingest_metadata.py 的相关项）
# --------------------------------------------------------------------------- #
# 仅供 LlamaIndex embedding 使用的临时 metadata key。
# 该 key 不落 Milvus metadata JSON。
EMBEDDING_METADATA_KEY = "embedding_metadata"

# 只允许这些语义型字段进入 dense embedding（原 :158-165）。
EMBED_METADATA_WHITELIST: tuple[str, ...] = (
    "element_type",
    "chapter_title",
    "chapter_path",
    "section_path",
    "caption",
    "table_header_text",
)

# 允许进入 LLM metadata 渲染的字段（原 :169-173）。
LLM_METADATA_WHITELIST: tuple[str, ...] = (
    "element_type",
    "source",
    "page",
)

# llama_index 默认模板（schema.py:66-67）。
DEFAULT_METADATA_TEMPLATE = "{key}: {value}"
METADATA_SEPARATOR = "\n"

# 仅用于 LlamaIndex 入库链路、不得写入 Milvus metadata JSON 的临时字段。
# （ingest_file.py:436-439）
_MILVUS_INGEST_ONLY_FIELDS = frozenset({
    EMBEDDING_METADATA_KEY,
})

# Milvus 记录中已占用的字段名，其余解析器元数据统一收进 metadata(map)
# （ingest_file.py:441-450，逐字照抄）
_RESERVED_MILVUS_FIELDS = frozenset({
    "id", "vector", "text", "doc_id", "chunk_id", "kb_code", "parent_id",
    "source", "file_name", "element_type", "chunk_index", "tags", "metadata",
    "level", "effective_level", "is_deleted", "disabled", "created_at",
    "business_domain_code", "business_domain_id", "knowledge_base_id",
    "document_id",
    # 解析侧表格纯文本：仅用于入库时计算 dense 向量，不落 Milvus metadata JSON。
    "table_text",
})


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int) -> int:
    """宽松转 int：None/空串/非法值统一回落默认值。（ingest_file.py:537-546）"""
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _resolve_source_chunk_index(raw_metadata: Mapping[str, Any]) -> int:
    """读取解析侧文档级全局序号；缺失或非法时拒绝入库。（ingest_file.py:561-582）"""
    value = raw_metadata.get("element_id")

    try:
        source_chunk_index = int(value)
    except (TypeError, ValueError) as exc:
        doc_id = raw_metadata.get("document_id") or raw_metadata.get("doc_id")
        chunk_id = raw_metadata.get("chunk_id")
        raise ValueError(
            "[ingest] 切片缺少合法的解析侧 element_id，拒绝入库: "
            f"doc_id={doc_id!r}, chunk_id={chunk_id!r}, "
            f"element_id={value!r}"
        ) from exc

    if source_chunk_index < 0:
        raise ValueError(
            "[ingest] 解析侧 element_id 不能为负数: "
            f"element_id={value!r}"
        )

    return source_chunk_index


# --------------------------------------------------------------------------- #
# metadata 渲染（llama_index 预算口径）
# --------------------------------------------------------------------------- #
def metadata_str_for_mode(
    metadata: Mapping[str, Any],
    allowed_keys: Sequence[str],
) -> str:
    """等价于 ``BaseNode.get_metadata_str(mode)``，allowed_keys 即"可用键集合"。

    调用方（``ingest_file.py:1408-1415``）把 ``excluded_*_metadata_keys`` 设成
    "除白名单以外的全部键"，因此可用键集合 == ``metadata.keys() ∩ allowed_keys``，
    且遍历顺序仍是 ``metadata`` 的插入顺序（``schema.py:352-358``）。
    """
    allowed = set(allowed_keys)
    return METADATA_SEPARATOR.join(
        [
            DEFAULT_METADATA_TEMPLATE.format(key=key, value=str(value))
            for key, value in metadata.items()
            if key in allowed
        ]
    )


def splitter_metadata_str(metadata: Mapping[str, Any]) -> str:
    """切分预算用的 metadata 串（``interface.py:270-281``：取较长的一个）。"""
    embed_metadata_str = metadata_str_for_mode(metadata, (EMBEDDING_METADATA_KEY,))
    llm_metadata_str = metadata_str_for_mode(metadata, LLM_METADATA_WHITELIST)

    # use the longest metadata str for splitting
    if len(embed_metadata_str) > len(llm_metadata_str):
        return embed_metadata_str
    return llm_metadata_str


def build_embedding_metadata(metadata: Mapping[str, Any]) -> str:
    """从完整 metadata 中抽取少量语义字段，供 dense embedding 使用。

    （``ingest_file.py:722-744`` 的 ``_build_embedding_metadata``）

    不修改原始 metadata，也不删除溯源字段。在本服务里它有两个用途：
      * 复刻切分预算里 EMBED 模式的 metadata 串（见 :func:`splitter_metadata_str`）；
      * 让 embed-service 能按同一口径还原单体的 dense 输入前缀。
    """
    raw_context = metadata.get("context")
    context = raw_context if isinstance(raw_context, dict) else {}
    parts: list[str] = []

    for key in EMBED_METADATA_WHITELIST:
        value = context.get(key)
        if value in (None, "", [], {}):
            value = metadata.get(key)

        if value in (None, "", [], {}):
            continue

        if isinstance(value, (list, tuple)):
            value = " > ".join(str(item) for item in value)

        parts.append(f"{key}: {value}")

    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# Milvus 行映射
# --------------------------------------------------------------------------- #
def _document_to_dict(
    node: Any,
    chunk_index: int = 0,
    chunk_index_mode: str = "parser_element_id",
) -> dict[str, Any]:
    """将 Document / TextNode 转换为可插入 Milvus 的字典。（ingest_file.py:585-674）

    字段与 ``app/schemas/reemoon_ai/milvus_store.py::MilvusStoreBase`` 对齐：
        id / vector / text / doc_id / chunk_id / kb_code / parent_id /
        source / element_type / chunk_index / tags / metadata /
        level / is_deleted / disabled / created_at

    约定（与 Worker 入库链路一致）：
        * ``kb_code``      —— 知识库标签（knowledge_base.code），多库用逗号拼接；
        * ``level``        —— 密级，默认取关联知识库密级（knowledge_base.level）；
        * 业务领域         —— 仅通过 **Milvus 分区** 隔离（分区名 = business_domain_code），
          不再写入记录字段，也不写入 ``metadata``（避免与历史 Int64 动态字段类型冲突）。
        * ``id``           —— 由 chunk_id 经 milvus_pk() 推导，与 MySQL 切片主键一一绑定。

    注意（本服务语境）：``chunk_id`` 在调用本函数时**还没有**最终值 —— 原实现里
    ``_process_single_collection`` 会在拿到 ``assign_chunk_ids`` 的结果后同时覆写
    ``chunk_id`` 与 ``id``（``ingest_file.py:1251-1263``）。本服务保持同一顺序：
    先用本函数建行，再由 service 层覆写 ``chunk_id`` / ``id``。
    """
    raw_metadata = dict(getattr(node, "metadata", None) or {})

    if chunk_index_mode == "parser_element_id":
        effective_chunk_index = _resolve_source_chunk_index(raw_metadata)
    elif chunk_index_mode == "legacy":
        effective_chunk_index = chunk_index
    else:
        raise ValueError(
            f"[ingest] 未知 chunk_index_mode={chunk_index_mode!r}"
        )

    doc_id = str(raw_metadata.get("document_id") or raw_metadata.get("doc_id") or "")
    chunk_id = str(raw_metadata.get("chunk_id") or "")

    # 主键：优先由 chunk_id 推导（与 MySQL document_chunks.id 同源），兜底用节点 id_
    pk_source = chunk_id or getattr(node, "id_", None) or str(id(node))
    id_value = milvus_pk(str(pk_source))

    embedding = getattr(node, "embedding", None) or []
    if hasattr(node, "get_content"):
        text = node.get_content()
    elif hasattr(node, "text"):
        text = node.text
    else:
        text = str(node)

    text = str(text or "")
    element_type = str(raw_metadata.get("element_type") or "text").lower()
    source = str(raw_metadata.get("source") or raw_metadata.get("file_name") or "")
    parent_id = raw_metadata.get("parent_id") or None

    # 其余解析器元数据（original_type / element_id 等）收进 metadata map；
    # 业务领域 code 已通过 Milvus 分区隔离，不再落库（仍保留在 _RESERVED_MILVUS_FIELDS 中过滤）
    extra_metadata = {
        k: v
        for k, v in raw_metadata.items()
        if k not in _RESERVED_MILVUS_FIELDS
        and k not in _MILVUS_INGEST_ONLY_FIELDS
        and v is not None
    }

    result = {
        "id": id_value,
        "vector": embedding,
        "text": text,
        "doc_id": doc_id,
        "chunk_id": chunk_id,
        "kb_code": str(
            raw_metadata.get("kb_code")
            or raw_metadata.get("knowledge_base_id")
            or ""
        ),
        "parent_id": parent_id,
        "source": source,
        "element_type": element_type,
        "chunk_index": effective_chunk_index,
        "tags": [],
        "metadata": extra_metadata,
        "level": _as_int(
            raw_metadata.get("level") or raw_metadata.get("effective_level"), 1
        ),
        "is_deleted": _as_int(raw_metadata.get("is_deleted"), 0),
        "disabled": _as_int(raw_metadata.get("disabled"), 1),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 空值可选字段不下发：Milvus 动态字段在首次写入时按值推断类型，
    # 空数组 / None 会推断失败，故直接省略（后续写入非空值时再自动建字段）
    for optional_key in ("parent_id", "tags", "metadata"):
        if not result.get(optional_key):
            result.pop(optional_key, None)

    logger.debug(
        "[_document_to_dict] doc_id=%s, chunk_id=%s, kb_code=%r, level=%s, element_type=%s",
        doc_id,
        chunk_id,
        result["kb_code"],
        result["level"],
        result["element_type"],
    )
    return result


__all__ = [
    "DEFAULT_METADATA_TEMPLATE",
    "EMBEDDING_METADATA_KEY",
    "EMBED_METADATA_WHITELIST",
    "LLM_METADATA_WHITELIST",
    "METADATA_SEPARATOR",
    "_MILVUS_INGEST_ONLY_FIELDS",
    "_RESERVED_MILVUS_FIELDS",
    "_as_int",
    "_document_to_dict",
    "_resolve_source_chunk_index",
    "build_embedding_metadata",
    "metadata_str_for_mode",
    "splitter_metadata_str",
]
