"""二次切片领域服务：``run_chunk()`` 与分支决策树。

**忠实移植**（只读参考，未做任何修改）：
    ``reemoon-ai-sys/app/ai/ingest/ingest_file.py``

| 原行号 | 内容 | 本文件 |
|---|---|---|
| ``690-719`` | ``_normalize_elements``（空元素丢弃） | :func:`_normalize_elements` |
| ``806-821`` | ``_is_pre_chunked_doc`` | :func:`_is_pre_chunked_doc` |
| ``824-840`` | ``_split_docs_by_pre_chunked`` | :func:`_split_docs_by_pre_chunked` |
| ``843-894`` | ``_build_text_code_nodes``（**去掉 embedding**） | :func:`_build_text_code_nodes` |
| ``897-969`` | ``_build_table_nodes``（**去掉 embedding**，三条硬校验保留） | :func:`_build_table_nodes` |
| ``1081-1282`` | ``_process_single_collection`` 分支决策树 | :func:`_process_single_collection` |
| ``1336-1420`` | ``ingest()`` 的归一化 / 分组 / Document 构造 | :func:`run_chunk` / :func:`_build_documents` |
| ``1622-1656`` | 两道 ``element_id`` 硬闸门 | :func:`run_chunk` 尾部 |

去掉的两处（**都属于"向量化移到 embed-service"**，见 README 差异表）：

* 变换链末端的 ``emb_model``（``OllamaEmbedding``）—— 取而代之的是把
  ``dense_text`` 写进 :class:`ingest_contracts.Chunk`（table 用
  ``metadata["table_text"]``，其余用正文）；
* ``_process_single_collection`` 里的 ``missing_embedding_indexes`` 检查
  （``ingest_file.py:1239-1249``）—— 没有向量化动作了，这个"必须每个节点都有向量"
  的校验由 embed-service 承担。

其余分支判定、异常条件、``assign_chunk_ids`` / ``milvus_pk`` 的调用位置与顺序
都与原实现一致。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Sequence

from ingest_contracts import (
    DEFAULT_COLLECTION,
    ELEMENT_TYPE_TO_COLLECTION,
    Chunk,
    ChunkRequest,
    ChunkResult,
    Element,
    Warning_,
    counts_by_type,
)

from app.domain.identity import assign_chunk_ids, milvus_pk
from app.domain.metadata import (
    EMBEDDING_METADATA_KEY,
    _as_int,
    _document_to_dict,
    _resolve_source_chunk_index,
    build_embedding_metadata,
    metadata_str_for_mode,
)
from app.domain.splitters import (
    SentenceSplitterTransform,
    TextCleaner,
    TextNode,
    TextTruncator,
    get_sentence_splitter,
)
from app.domain.table_splitter import TableRowSplitter
from app.settings import ChunkSettings

logger = logging.getLogger("chunk_service.service")

# table_text 只允许出现普通文本；这里只拦解析器生成的表格结构标签，避免
# 把表格单元格中的 <token>、XML 示例等正常业务内容误判为 HTML 残留。
# （ingest_file.py:54-60 逐字照抄）
_TABLE_HTML_TAG_RE = re.compile(
    r"</?(?:table|thead|tbody|tfoot|tr|td|th|caption|colgroup|col)"
    r"(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)

# collection 名 → 元素类型。等价于原实现里 `coll_name.endswith("_code")` 之类
# 的后缀判断（``ingest_file.py:1493-1499``），因为 ELEMENT_TYPE_TO_COLLECTION 是双射。
_COLLECTION_TO_ELEMENT_TYPE: dict[str, str] = {
    collection: element_type
    for element_type, collection in ELEMENT_TYPE_TO_COLLECTION.items()
}

_VALID_CHUNK_INDEX_MODES = frozenset({"parser_element_id", "legacy"})


class ChunkError(RuntimeError):
    """二次切片硬失败。

    对应单体里 ``RuntimeError`` 的失败语义：原实现先在 ``_process_single_collection``
    内部 ``except Exception`` 记日志，再由 ``ingest()`` 包一层
    ``RuntimeError(f"Collection {coll_name} 处理失败: {error}")``（``ingest_file.py:1519``）。
    本服务不吞异常，而是在 :func:`run_chunk` 里包同样的这一层，因此
    ``run_chunk`` 抛出的 collection 级失败都是本异常（消息形状与原实现一致）。
    """


# --------------------------------------------------------------------------- #
# 归一化
# --------------------------------------------------------------------------- #
def _normalize_elements(elements: Sequence[Element]) -> list[dict[str, Any]]:
    """把请求元素归一化为 ``[{content, element_type, metadata, element_index}]``。

    对齐 ``ingest_file.py:690-719``：正文统一 ``strip()``，**空内容元素在此丢弃**
    （因此 ``parser_element_id`` 模式下"丢元素"会立刻被连续覆盖闸门拦下）。

    与单体的差异（**集成适配**）：单体链路里 ``element_id`` / ``parent_id`` 由
    ``build_chunk_metadata`` 写进 metadata（``ingest_file.py:763-772``）；
    契约 :class:`ingest_contracts.Element` 把它们放在**顶层字段**。
    这里仅在 metadata **缺失**时用顶层值回填，二者同源（``parent_id`` 是同一个
    "父元素 ID"，解析侧当前恒为 ``None``），metadata 里已有的值优先。
    """
    normalized: list[dict[str, Any]] = []
    for index, elem in enumerate(elements or []):
        content = str(getattr(elem, "text", "") or "").strip()
        if not content:
            continue

        metadata = dict(getattr(elem, "metadata", None) or {})
        element_id = getattr(elem, "element_id", None)
        if metadata.get("element_id") is None and element_id is not None:
            metadata["element_id"] = str(element_id)
        # parent_id 是 Milvus 行的顶层字段（在 _RESERVED_MILVUS_FIELDS 里，
        # 不进 metadata JSON），但它的**来源**同样是元素上的这个值。
        parent_id = getattr(elem, "parent_id", None)
        if metadata.get("parent_id") is None and parent_id is not None:
            metadata["parent_id"] = str(parent_id)

        normalized.append(
            {
                "content": content,
                "element_type": elem.element_type(),
                "metadata": metadata,
                "element_index": index,
            }
        )
    return normalized


def _build_documents(
    normalized: Sequence[Mapping[str, Any]],
    request: ChunkRequest,
    *,
    effective_level: int,
    effective_kb_code: str,
) -> list[TextNode]:
    """元素 → 节点（metadata 即最终落 Milvus 的字段来源）。

    逐行对齐 ``ingest_file.py:1386-1417``：``{**解析器元数据, file_name, document_id,
    element_type, kb_code, level, disabled, is_deleted}``，随后按
    ``EMBED_METADATA_WHITELIST`` 生成 ``embedding_metadata``。

    ``embedding_metadata`` 在本服务里**仍然生成**：一是复刻切分预算里 EMBED 模式的
    metadata 串（``interface.py:270-281``），二是它本来就不落 Milvus
    metadata JSON（``_MILVUS_INGEST_ONLY_FIELDS``）。但本服务**不**把它塞进
    :class:`Chunk` —— 对齐单体字段口径（见 README「dense_text 口径」）。
    """
    documents: list[TextNode] = []
    for elem in normalized:
        doc_metadata: dict[str, Any] = {
            **dict(elem["metadata"]),  # 解析器原始元数据（original_type / source 等）
            "file_name": request.file_name or "",
            "document_id": request.document_id,
            "element_type": elem["element_type"],
            "kb_code": effective_kb_code,
            "level": effective_level,
            "disabled": request.disabled,
            "is_deleted": request.is_deleted,
        }
        embedding_metadata = build_embedding_metadata(doc_metadata)
        if embedding_metadata:
            doc_metadata[EMBEDDING_METADATA_KEY] = embedding_metadata

        documents.append(TextNode(text=str(elem["content"]), metadata=doc_metadata))
    return documents


# --------------------------------------------------------------------------- #
# pre_chunked 分段（ingest_file.py:806-840）
# --------------------------------------------------------------------------- #
def _is_pre_chunked_doc(doc: Any) -> bool:
    """解析侧是否已完成该文档的最终切片。（``ingest_file.py:806-821``）

    Markdown 的解析与切片已全量下沉到 unstructured_parser，解析侧会给每个
    最终 chunk 写 ``pre_chunked=True``。主服务器据此跳过二次切片；旧数据
    （未带标记）继续走原有 SentenceSplitter，行为不变。
    """
    metadata = getattr(doc, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    value = metadata.get("pre_chunked")
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "t"}


def _split_docs_by_pre_chunked(
    coll_docs: Sequence[Any],
) -> list[tuple[bool, list[Any]]]:
    """按 ``pre_chunked`` 把文档切成连续段，保留原始顺序。（``ingest_file.py:824-840``）
    """
    segments: list[tuple[bool, list[Any]]] = []
    for doc in coll_docs or []:
        flag = _is_pre_chunked_doc(doc)
        if segments and segments[-1][0] == flag:
            segments[-1][1].append(doc)
        else:
            segments.append((flag, [doc]))
    return segments


# --------------------------------------------------------------------------- #
# 变换链执行（等价于 IngestionPipeline.run；见 README 差异表第 2 条）
# --------------------------------------------------------------------------- #
def _run_transformations(
    nodes: Sequence[Any],
    transformations: Sequence[Any],
) -> list[Any]:
    """顺序执行变换链。

    等价于 ``IngestionPipeline(transformations=..., documents=..., vector_store=None).run()``
    （``llama_index/core/ingestion/pipeline.py:482-599``）：docstore / vector_store 均为
    ``None`` 时，``run()`` 就是 ``for transform in transformations: nodes = transform(nodes)``，
    不做去重、不做落库、``in_place=True``（TextCleaner/TextTruncator 原地改正文）。
    """
    result: list[Any] = list(nodes)
    for transform in transformations:
        result = list(transform(result))
    return result


# --------------------------------------------------------------------------- #
# text / code（ingest_file.py:843-894，去掉 embedding）
# --------------------------------------------------------------------------- #
def _build_text_code_nodes(
    coll_docs: Sequence[Any],
    coll_type: str,
    *,
    settings: ChunkSettings,
) -> list[TextNode]:
    """text / code collection 的节点构建。

    解析侧已完成最终切片的文档（``pre_chunked=True``）只做清洗 + 截断，
    不再挂 ``SentenceSplitter``；其余文档保持原有二次切片策略。
    """
    if coll_type == "code":
        chunk_size, chunk_overlap = 1500, 0
    else:
        chunk_size, chunk_overlap = 512, 100

    nodes: list[TextNode] = []
    for is_pre_chunked, segment_docs in _split_docs_by_pre_chunked(coll_docs):
        if is_pre_chunked:
            if coll_type == "code":
                # 解析侧刻意保留的代码缩进会被 TextCleaner 的空格收敛规则
                # 折叠（"    return" → " return"），因此 pre-chunked 代码块
                # 只做截断，不再清洗。
                # （原链路的第二个组件是 emb_model，已移出本服务）
                transformations: list[Any] = [
                    TextTruncator(),
                ]
            else:
                transformations = [
                    TextCleaner(),
                    TextTruncator(),
                ]
        else:
            transformations = [
                TextCleaner(),
                SentenceSplitterTransform(
                    get_sentence_splitter(
                        chunk_size,
                        chunk_overlap,
                        backend=settings.splitter_backend,
                        ascii_chars_per_token=settings.ascii_chars_per_token,
                    )
                ),
                TextTruncator(),
            ]

        segment_nodes = _run_transformations(segment_docs, transformations)
        nodes.extend(segment_nodes or [])

    return nodes


# --------------------------------------------------------------------------- #
# table 新链路（ingest_file.py:897-969，去掉 embedding）
# --------------------------------------------------------------------------- #
def _build_table_nodes(coll_docs: Sequence[Any]) -> list[TextNode]:
    """table 新链路：解析侧已经完成分组分块，入库侧只做校验，不再二次切片。

    三条硬校验**全部保留**（原 ``RuntimeError`` → :class:`ChunkError`）：
      1. ``text`` 非空且含 ``<table``；
      2. ``table_text`` 是非空 ``str`` 且不含表格结构标签；
      3. 节点数守恒（一 doc 一 node）。
    """
    nodes: list[TextNode] = []
    for index, doc in enumerate(coll_docs):
        metadata = dict(getattr(doc, "metadata", None) or {})
        if hasattr(doc, "get_content"):
            text = str(doc.get_content() or "")
        elif hasattr(doc, "text"):
            text = str(doc.text or "")
        else:
            text = str(doc)

        document_id = str(
            metadata.get("document_id") or metadata.get("doc_id") or ""
        )
        chunk_id = str(metadata.get("chunk_id") or "")
        locator = (
            f"index={index}, document_id={document_id or '-'}, "
            f"chunk_id={chunk_id or '-'}"
        )

        # 硬校验 1：表格 text 必须是带表格结构的 HTML。
        # 空块或已被剥成纯文本的块直接拒绝入库，避免脏数据落库。
        normalized_text = text.strip()
        if not normalized_text:
            raise ChunkError(
                f"[ingest] table 切片内容为空，拒绝入库: {locator}"
            )
        if "<table" not in normalized_text.lower():
            raise ChunkError(
                f"[ingest] table 切片不是 HTML 表格，拒绝入库: {locator}, "
                f"text={normalized_text[:80]!r}"
            )

        # 硬校验 2：dense 输入必须是不含 HTML 的纯文本，且不能为空。
        # 缺失（老解析结果 / 空续块）说明解析侧分块异常，宁让整单重试也不落脏数据。
        raw_dense_text = metadata.get("table_text")
        if raw_dense_text is None:
            raw_dense_text = ""
        if not isinstance(raw_dense_text, str):
            raise ChunkError(
                f"[ingest] table_text 类型非法，期望 str: {locator}, "
                f"type={type(raw_dense_text).__name__}"
            )
        dense_text = raw_dense_text.strip()
        if not dense_text:
            raise ChunkError(
                f"[ingest] table 缺少非空 table_text，拒绝入库: {locator}"
            )
        if _TABLE_HTML_TAG_RE.search(dense_text):
            raise ChunkError(
                f"[ingest] table_text 仍含表格 HTML 标签，拒绝向量化: {locator}"
            )

        # 原实现此处是 `vector = emb_model.get_text_embedding(dense_text)`；
        # 本服务把它换成在映射阶段写入 Chunk.dense_text（同一份 dense_text）。
        nodes.append(
            TextNode(
                text=normalized_text,
                metadata=metadata,
            )
        )

    # 硬校验 3：一个入参 doc 必须对应一个 node，不允许多出或丢失。
    if len(nodes) != len(coll_docs):
        raise ChunkError(
            f"[ingest] table 节点数与输入不一致: docs={len(coll_docs)}, "
            f"nodes={len(nodes)}"
        )
    return nodes


# --------------------------------------------------------------------------- #
# 单个 collection 的分支决策树（ingest_file.py:1081-1282）
# --------------------------------------------------------------------------- #
def _process_single_collection(
    coll_name: str,
    coll_docs: Sequence[Any],
    coll_type: str,
    *,
    document_id: str,
    chunk_index_mode: str,
    table_max_chars: int,
    table_new_pipeline_enabled: bool,
    settings: ChunkSettings,
) -> dict[str, Any]:
    """处理单个 collection，生成节点数据（**只构建，不写库**）。

    原实现签名里还有 ``emb_model`` / ``milvus_client`` / ``partition`` / ``write``；
    本服务没有这两个依赖，故只保留与切片相关的参数。
    """
    result_data: dict[str, Any] = {
        "coll_name": coll_name,
        "nodes": [],
        "nodes_data": [],
        "count": 0,
        "coll_type": coll_type,
        "error": None,
    }

    logger.info(
        "[ingest] 处理 collection %s，包含 %d 个文档", coll_name, len(coll_docs)
    )
    table_new_pipeline = (
        coll_type == "table"
        and table_new_pipeline_enabled
        and chunk_index_mode == "parser_element_id"
    )
    if (
        coll_type == "table"
        and not table_new_pipeline
        and chunk_index_mode == "parser_element_id"
    ):
        raise ChunkError(
            "[ingest] parser_element_id 模式要求 table 新链路开启；"
            "禁止在入库侧二次切表格导致 element_id 重号"
        )

    if table_new_pipeline:
        res = _build_table_nodes(coll_docs)
        logger.info(
            "[ingest] table 新链路：解析侧分块直接入库，docs=%d, nodes=%d",
            len(coll_docs),
            len(res),
        )
    else:
        if coll_type in ("text", "code"):
            # text/code 按 pre_chunked 分段：
            # 解析侧最终切片只做清洗/截断；
            # 旧文档继续保留 SentenceSplitter。
            res = _build_text_code_nodes(coll_docs, coll_type, settings=settings)
            logger.info(
                "[ingest] %s collection 节点构建完成: docs=%d, nodes=%d",
                coll_type,
                len(coll_docs),
                len(res),
            )
        else:
            # 图片元素在外部解析器中已经完成 OCR + VLM 合并。
            # 对图片 collection 不再执行二次切片，严格保证一图一向量。
            if coll_type == "image":
                transformations = [
                    TextCleaner(),
                    TextTruncator(
                        fail_on_truncate=(
                            chunk_index_mode == "parser_element_id"
                        )
                    ),
                ]
                logger.info(
                    "[ingest] 图片 collection 跳过二次切片: docs=%d",
                    len(coll_docs),
                )
            elif coll_type == "table":
                transformations = [
                    TextCleaner(),
                    TableRowSplitter(
                        max_chars=table_max_chars,
                        repeat_header=True,
                        first_row_as_header=True,
                        require_header=True,
                    ),
                    TextTruncator(
                        max_text_length=table_max_chars,
                        fail_on_truncate=True,
                    ),
                ]
                logger.info(
                    "[ingest] table 旧链路按行切分: docs=%d, limit=%s",
                    len(coll_docs),
                    table_max_chars,
                )
            else:
                if chunk_index_mode == "parser_element_id":
                    transformations = [
                        TextCleaner(),
                        TextTruncator(fail_on_truncate=True),
                    ]
                    logger.info(
                        "[ingest] %s 使用解析侧切片，跳过入库二次切片: docs=%d",
                        coll_type,
                        len(coll_docs),
                    )
                else:
                    if coll_type == "code":
                        chunk_size, chunk_overlap, _chunk_min = 1500, 0, 50
                    else:
                        chunk_size, chunk_overlap, _chunk_min = 512, 100, 50

                    secondary_splitter = SentenceSplitterTransform(
                        get_sentence_splitter(
                            chunk_size,
                            chunk_overlap,
                            backend=settings.splitter_backend,
                            ascii_chars_per_token=settings.ascii_chars_per_token,
                        )
                    )
                    transformations = [
                        TextCleaner(),
                        secondary_splitter,
                        TextTruncator(),
                    ]

            logger.info("[ingest] 开始执行变换链 for %s", coll_name)
            res = _run_transformations(coll_docs, transformations)
            logger.info("[ingest] 变换链执行完成，输出节点数: %d", len(res) if res else 0)

    result_data["nodes"] = list(res)

    nodes_data: list[dict[str, Any]] = []
    for node_index, node in enumerate(res):
        try:
            node_dict = _document_to_dict(
                node,
                chunk_index=node_index,
                chunk_index_mode=chunk_index_mode,
            )
            node_dict["element_type"] = coll_type
            nodes_data.append(node_dict)
        except Exception as e:
            # 不允许静默丢节点：节点转换失败会直接造成落库缺块，
            # 此处上抛让整单失败，由上层重试而不是写入不完整数据。
            raise ChunkError(
                f"[ingest] 转换节点失败: collection={coll_name}, "
                f"node_index={node_index}, error={e}"
            ) from e

    # 原实现此处还有 `missing_embedding_indexes` 校验（ingest_file.py:1239-1249），
    # 因为本服务不做向量化，该保证移交给 embed-service。

    assigned_chunk_ids = assign_chunk_ids(
        document_id or "",
        [
            {
                "element_type": coll_type,
                "content": nd.get("text", ""),
            }
            for nd in nodes_data
        ],
    )
    for node_dict, chunk_id in zip(nodes_data, assigned_chunk_ids):
        node_dict["chunk_id"] = chunk_id
        node_dict["id"] = milvus_pk(chunk_id)

    result_data["nodes_data"] = nodes_data
    result_data["count"] = len(nodes_data)
    return result_data


# --------------------------------------------------------------------------- #
# 节点 → Chunk
# --------------------------------------------------------------------------- #
def _embed_metadata_str(
    element_type: str,
    metadata: Mapping[str, Any],
) -> str:
    """复刻 ``MetadataMode.EMBED`` 下的 metadata 串。

    单体送 Ollama 的 dense 输入是
    ``node.get_content(metadata_mode=MetadataMode.EMBED)``
    （``llama_index/core/base/embeddings/base.py:630-632``）：

    * 节点的 ``excluded_embed_metadata_keys`` 被设成"除 ``embedding_metadata``
      以外的全部键"（``ingest_file.py:1408-1411``），所以 EMBED 模式**只渲染**
      ``embedding_metadata`` 这一个键：
      ``"embedding_metadata: <build_embedding_metadata 的结果>"``
      （模板 ``{key}: {value}``、分隔符 ``\\n``，见 ``schema.py:66-67, 337-358``）；
    * 该值由 :func:`app.domain.service._build_documents` 在构造节点时算好并写进
      metadata（与单体 ``ingest_file.py:1400-1402`` 同一处），因此**优先直接用
      节点上的原值**（这才是逐字节等价的那一份）。

    节点上没有该键时（例如外部直接构造节点）才按同口径重算：
    ``build_embedding_metadata({**metadata, "element_type": element_type})``。
    """
    stored = metadata.get(EMBEDDING_METADATA_KEY)
    if isinstance(stored, str) and stored.strip():
        return metadata_str_for_mode(metadata, (EMBEDDING_METADATA_KEY,))

    rebuilt = build_embedding_metadata(
        {**dict(metadata), "element_type": element_type}
    )
    if not rebuilt:
        return ""
    return metadata_str_for_mode(
        {EMBEDDING_METADATA_KEY: rebuilt}, (EMBEDDING_METADATA_KEY,)
    )


def _dense_text_for(
    element_type: str,
    text: str,
    metadata: Mapping[str, Any],
) -> str:
    """送 dense embedding 的文本（向量化由 embed-service 执行）。

    口径与单体**逐字节对齐**：

    * ``table`` → ``metadata["table_text"].strip()``：新链路单体就是
      ``emb_model.get_text_embedding(dense_text)``（``ingest_file.py:936-954``），
      不含任何 metadata 前缀 ✅ 逐字节等价；
    * 其他（text / code / image，以及 table 旧链路的片段）→
      ``node.get_content(MetadataMode.EMBED)`` 的渲染
      = ``f"{EMBED 的 metadata 串}\\n\\n{正文}".strip()``
      （``base/embeddings/base.py:630-632`` + ``schema.py:668-683``）；
      前缀为空时退化为纯正文（不产出 ``"\\n\\n正文"``）。

    已知仍不等价的一处：table **旧链路**（``table_ingest_new_pipeline=False``）
    下 ``table_text`` 是**整张表**的纯文本、片段却是 HTML，而单体旧链路的向量输入
    是"分片 HTML 的 EMBED 渲染"（见 README 差异表）。
    """
    if element_type == "table":
        raw = metadata.get("table_text")
        dense_text = str(raw).strip() if isinstance(raw, str) else ""
        if dense_text:
            return dense_text
        logger.warning(
            "[chunk] table 切片缺少 table_text，dense_text 退回正文"
        )
        return text

    metadata_str = _embed_metadata_str(element_type, metadata)
    if not metadata_str:
        return text
    return f"{metadata_str}\n\n{text}".strip()


def _to_chunk(
    *,
    node: Any,
    row: Mapping[str, Any],
    coll_name: str,
    coll_type: str,
) -> Chunk:
    """把 ``_document_to_dict`` 的行映射成契约 ``Chunk``。

    **行的每个字段都必须有出口**（否则会在服务边界上静默丢字段）：

    * ``row["metadata"]`` → ``Chunk.metadata``：单体落 Milvus 的 metadata JSON
      （已按 ``_RESERVED_MILVUS_FIELDS`` / ``_MILVUS_INGEST_ONLY_FIELDS`` 过滤、
      已剔除空值）；
    * 行里的 Milvus **顶层**字段 → ``Chunk`` 的**同名顶层字段**：
      ``doc_id`` / ``source`` / ``kb_code`` / ``parent_id`` / ``tags`` / ``level`` /
      ``is_deleted`` / ``disabled`` / ``created_at``。

    为什么必须是顶层字段而不是塞进 ``metadata``：这些字段全在
    ``_RESERVED_MILVUS_FIELDS``（``ingest_file.py:442-450``）里，原实现的
    metadata JSON 本来就不含它们；只靠 metadata 传递就会丢掉
    （典型症状：载荷里 ``level`` 恒为 1、``kb_code`` 恒为空）。

    取值口径与 ``_document_to_dict`` 一致，**不重算**：

    * ``parent_id`` / ``tags`` / ``created_at`` 用 ``row.get(...)``：原实现会把空的
      可选字段直接从行里 pop 掉（``ingest_file.py:666-668``），行里没有 →
      契约字段取默认（``None``）；行里有 → 原值透传（注意 ``tags`` 恒为 ``[]``
      因此**几乎总被 pop**）；
    * ``doc_id`` / ``source`` / ``kb_code`` 在行里已经是 ``str``；
    * ``level`` / ``is_deleted`` / ``disabled`` 在行里已经是 ``int``，
      这里用 :func:`_as_int` 只为兜底契约默认值（对 ``int`` 幂等：
      ``_as_int(0, 1) == 0``，不会把 0 变成 1）。
    """
    text = str(row.get("text") or "")
    node_metadata = dict(getattr(node, "metadata", None) or {})
    parent_id = row.get("parent_id")
    return Chunk(
        chunk_id=str(row.get("chunk_id") or ""),
        milvus_id=int(row.get("id") or 0),
        collection=coll_name,
        element_type=coll_type,
        chunk_index=int(row.get("chunk_index") or 0),
        text=text,
        dense_text=_dense_text_for(coll_type, text, node_metadata),
        metadata=dict(row.get("metadata") or {}),
        # ---- 原 Milvus 行的其余顶层字段（逐字段对应，勿改语义） ----
        doc_id=str(row.get("doc_id") or ""),
        source=str(row.get("source") or ""),
        kb_code=str(row.get("kb_code") or ""),
        # 仅按契约类型收敛（行里的非空值原样透传；str 转换对 str 是恒等）
        parent_id=str(parent_id) if parent_id is not None else None,
        tags=row.get("tags"),
        level=_as_int(row.get("level"), 1),
        is_deleted=_as_int(row.get("is_deleted"), 0),
        disabled=_as_int(row.get("disabled"), 1),
        created_at=row.get("created_at"),
    )


# --------------------------------------------------------------------------- #
# domain 入口
# --------------------------------------------------------------------------- #
def run_chunk(
    request: ChunkRequest,
    *,
    settings: ChunkSettings | None = None,
) -> ChunkResult:
    """二次切片主入口：切片 → 分配 chunk_id/milvus_id → 两道硬闸门。

    与原 ``ingest()``（``ingest_file.py:1285-1760``）的对应关系：

    1. ``_normalize_elements`` 归一化（丢弃空内容元素）；
    2. 校验 ``chunk_index_mode``，``parser_element_id`` 模式下先逐个元素校验
       ``element_id`` 合法（``ingest_file.py:1342-1350``）；
    2b. 校验 ``table_ingest_max_chars >= 1200``（替代单体设置的 ``ge=1200``）；
    3. 空元素直接返回空结果（``1357-1371``）；
    4. 构造节点 metadata（``1386-1417``）；
    5. 按元素类型分流到 4 个 collection（``1419-1432``、``1471-1481``）；
    6. 逐 collection 构建切片（``_process_single_collection``）；
    7. ``parser_element_id`` 模式：**重复** 与 **0..n-1 连续覆盖** 两道硬闸门，
       随后按 ``chunk_index`` 升序排序（``1622-1660``）。

    本服务**不做**的：Milvus 建表/建分区/写入/快照回滚（``1436-1458``、``1662-1721``）
    与向量化 —— 都不在切片服务的职责内。
    """
    cfg = settings or ChunkSettings()

    # 1. 归一化
    normalized = _normalize_elements(request.elements)

    # 2. chunk_index_mode 校验 + element_id 预校验（顺序与 ingest_file.py:1336-1350 一致）
    if request.chunk_index_mode not in _VALID_CHUNK_INDEX_MODES:
        raise ValueError(
            f"[ingest] 未知 chunk_index_mode={request.chunk_index_mode!r}"
        )

    # 2b. 表格 HTML 入库上限的下界保护。
    # 单体的 APP_SETTINGS.TABLE_INGEST_MAX_CHARS 是 Field(default=4000, ge=1200)
    # （app/settings/config.py:279-283），而契约只在 ChunkRequest 里声明 int=4000，
    # 会放过 0/负数/过小值 —— 那些值会让 table 旧链路的分片在
    # TextTruncator(fail_on_truncate=True) 处必然报错。这里补回同一道保护。
    if request.table_ingest_max_chars < 1200:
        raise ValueError(
            "[ingest] table_ingest_max_chars 必须 >= 1200"
            "（替代单体 settings/config.py:279-283 的 pydantic ge=1200 保护）："
            f"实际={request.table_ingest_max_chars}"
        )

    if request.chunk_index_mode == "parser_element_id":
        for elem_index, elem in enumerate(normalized):
            try:
                _resolve_source_chunk_index(elem["metadata"])
            except ValueError as exc:
                raise ValueError(
                    f"[ingest] 解析元素序号非法: elem_index={elem_index}, "
                    f"error={exc}"
                ) from exc

    logger.info(
        "[ingest] 入参: document_id=%s, file_name=%r, 有效元素=%d, "
        "分区(business_domain_code)=%r, 标签(kb_code)=%r, level=%s, "
        "split_by_element_type=%s",
        request.document_id,
        request.file_name,
        len(normalized),
        request.business_domain_code,
        request.kb_code,
        request.level,
        request.split_by_element_type,
    )

    warnings: list[Warning_] = []
    partition_name = request.business_domain_code or None
    effective_level = _as_int(request.level, 1)
    effective_kb_code = request.kb_code or ""

    # 3. 空元素早退（与 ingest_file.py:1357-1371 一致：positions 在前，document_id 警告在后）
    if not normalized:
        logger.warning("[ingest] 有效元素为空，跳过二次切片")
        return ChunkResult(
            status="success",
            document_id=request.document_id,
            chunks=[],
            collection_stats={},
            element_type_counts={},
            partition_name=partition_name,
            chunk_index_mode=request.chunk_index_mode,
            warnings=warnings,
        )

    if not request.document_id:
        # 原实现这里是 log.warning（ingest_file.py:1373-1374）。
        logger.warning(
            "[ingest] 未传 document_id，chunk_id 仅按内容推导，可能与 MySQL 切片不一致"
        )
        warnings.append(
            Warning_(
                stage="chunk",
                message=(
                    "未传 document_id，chunk_id 仅按内容推导，"
                    "可能与 MySQL 切片不一致"
                ),
            )
        )

    # 元素类型统计（切片前的元素粒度；口径 = 归一化后仍保留的元素，与单体一致）
    kept_elements = [
        request.elements[elem["element_index"]] for elem in normalized
    ]
    element_type_counts = counts_by_type(kept_elements)
    logger.info("[ingest] 元素类型统计: %s", element_type_counts)

    # 4. 元素 → 节点
    documents = _build_documents(
        normalized,
        request,
        effective_level=effective_level,
        effective_kb_code=effective_kb_code,
    )

    # 5. collection 分流（split_by_element_type=False 时全部进 text collection）
    collections_to_use: list[str] = []
    if request.split_by_element_type:
        for elem in normalized:
            coll = ELEMENT_TYPE_TO_COLLECTION.get(
                elem["element_type"], DEFAULT_COLLECTION
            )
            if coll not in collections_to_use:
                collections_to_use.append(coll)
        # 4 个 collection 统一保证存在，支持后续混合类型文档
        for coll in ELEMENT_TYPE_TO_COLLECTION.values():
            if coll not in collections_to_use:
                collections_to_use.append(coll)
    else:
        collections_to_use = [DEFAULT_COLLECTION]

    collection_docs_map: dict[str, list[Any]] = {}
    for elem, doc in zip(normalized, documents):
        doc_coll = (
            ELEMENT_TYPE_TO_COLLECTION.get(
                elem["element_type"], DEFAULT_COLLECTION
            )
            if request.split_by_element_type
            else DEFAULT_COLLECTION
        )
        collection_docs_map.setdefault(doc_coll, []).append(doc)

    # 6. 逐 collection 构建（原实现的 ThreadPoolExecutor 并行不影响产出顺序：
    #    futures 按 collections_to_use 顺序收集，这里顺序执行等价）
    built_results: list[dict[str, Any]] = []
    collection_stats: dict[str, int] = {}
    for coll_name in collections_to_use:
        coll_docs = collection_docs_map.get(coll_name, [])
        if not coll_docs:
            continue

        coll_type = _COLLECTION_TO_ELEMENT_TYPE.get(coll_name, "text")
        try:
            result_data = _process_single_collection(
                coll_name,
                coll_docs,
                coll_type,
                document_id=request.document_id,
                chunk_index_mode=request.chunk_index_mode,
                table_max_chars=request.table_ingest_max_chars,
                table_new_pipeline_enabled=request.table_ingest_new_pipeline,
                settings=cfg,
            )
        except Exception as exc:
            # 对齐 ingest() 的收口方式（ingest_file.py:1519 / 1584）：
            # 原实现先在 collection 内部 except 记日志，再由 ingest() 包一层
            # RuntimeError(f"Collection {coll_name} 处理失败: {error}")。
            # 本服务不吞异常、直接包一层，保证 run_chunk 的失败面统一是 ChunkError。
            raise ChunkError(
                f"Collection {coll_name} 处理失败: {exc}"
            ) from exc
        built_results.append(result_data)
        collection_stats[coll_name] = result_data["count"]
        logger.info(
            "[ingest] Collection %s 处理完成: %d 个节点",
            coll_name,
            result_data["count"],
        )

    chunks: list[Chunk] = []
    for result_data in built_results:
        coll_name = result_data["coll_name"]
        coll_type = result_data["coll_type"]
        for node, node_dict in zip(result_data["nodes"], result_data["nodes_data"]):
            chunks.append(
                _to_chunk(
                    node=node,
                    row=node_dict,
                    coll_name=coll_name,
                    coll_type=coll_type,
                )
            )

    # 7. 两道硬闸门（ingest_file.py:1622-1656）
    if request.chunk_index_mode == "parser_element_id":
        source_indexes = [chunk.chunk_index for chunk in chunks]
        index_counts: dict[int, int] = {}
        for source_index in source_indexes:
            index_counts[source_index] = index_counts.get(source_index, 0) + 1

        duplicate_indexes = sorted(
            index for index, count in index_counts.items() if count > 1
        )
        if duplicate_indexes:
            raise ChunkError(
                "[ingest] 解析侧全局序号重复，拒绝写入 Milvus/MySQL: "
                f"document_id={request.document_id!r}, "
                f"duplicates={duplicate_indexes[:20]}"
            )

        expected_indexes = set(range(len(source_indexes)))
        actual_indexes = set(source_indexes)
        missing_indexes = sorted(expected_indexes - actual_indexes)
        extra_indexes = sorted(actual_indexes - expected_indexes)
        if missing_indexes or extra_indexes:
            raise ChunkError(
                "[ingest] 解析侧全局序号不连续，拒绝写入 Milvus/MySQL: "
                f"document_id={request.document_id!r}, "
                f"missing={missing_indexes[:20]}, "
                f"extra={extra_indexes[:20]}"
            )

        chunks.sort(key=lambda item: item.chunk_index)

    logger.info(
        "[ingest] 处理完成: 元素=%d, 切片=%d, 分布在 %d 个 collection, 分区=%r",
        len(normalized),
        len(chunks),
        len(collection_stats),
        partition_name,
    )

    return ChunkResult(
        status="success",
        document_id=request.document_id,
        chunks=chunks,
        collection_stats=collection_stats,
        element_type_counts=element_type_counts,
        partition_name=partition_name,
        chunk_index_mode=request.chunk_index_mode,
        warnings=warnings,
    )


__all__ = [
    "ChunkError",
    "_build_table_nodes",
    "_build_text_code_nodes",
    "_dense_text_for",
    "_is_pre_chunked_doc",
    "_normalize_elements",
    "_process_single_collection",
    "_split_docs_by_pre_chunked",
    "run_chunk",
]
