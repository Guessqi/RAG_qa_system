"""四个阶段的请求/响应契约：parse -> filter -> chunk -> embed。

设计约束（来自用户决议）：
  * 解析服务**保留**它自己的切片能力，因此 parse 的产物已经是解析侧最终 chunk；
  * 过滤服务不改动元素顺序，只清洗/截断/校验并补元数据；
  * 切片服务负责"二次切片"（主服务原先的 SentenceSplitter / TableRowSplitter 分支）
    并生成 chunk_id / milvus_id；
  * 向量化服务**只算向量、不落库**，并把"可直接写入 Milvus 的行载荷"作为产物返回，
    由调用方决定是否写库。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .elements import Element

StageStatus = Literal["success", "failed", "partial"]
ChunkIndexMode = Literal["parser_element_id", "legacy"]


# --------------------------------------------------------------------------- #
# 通用
# --------------------------------------------------------------------------- #
class Warning_(BaseModel):
    """解析/过滤过程中的告警项（对齐解析服务 warnings 契约）。"""

    model_config = ConfigDict(extra="allow")

    stage: str = Field(description="失败/告警阶段：ocr/vlm/upload/figure/filter/chunk")
    message: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)


# 必需失败阶段：出现即认定整单失败（对齐 parser.py:22-44 与 file_parser.py:392-403）
REQUIRED_FAILURE_STAGES: frozenset[str] = frozenset({"ocr", "vlm", "upload", "figure"})


# --------------------------------------------------------------------------- #
# 1. 解析
# --------------------------------------------------------------------------- #
class ParseRequest(BaseModel):
    """解析请求的非文件部分。

    HTTP 形态用 multipart：`file` + `file_type` + `document_id`；
    MQ 形态则用 `source_uri` 指向共享盘/MinIO 对象，由解析服务的 fetch 适配器取件。
    """

    model_config = ConfigDict(extra="forbid")

    document_id: str
    file_type: str = Field(description="文件类型，如 pdf/docx/md")
    source_uri: str | None = Field(default=None, description="MQ 场景的取件地址")
    source_filename: str | None = None


class ParseResult(BaseModel):
    # extra=allow：解析服务（已复制的既有实现）会多带 elements_count 等键，
    # 契约必须容忍，否则无法与既有服务互通。
    model_config = ConfigDict(extra="allow")

    status: StageStatus = "success"
    # document_id 给默认值：既有解析服务的响应里**没有**这个字段
    # （其 /api/v1/extractor 只返回 status/filename/file_type/elements_count/elements/warnings），
    # 由调用方（编排器）在拿到响应后回填自己已知的 document_id。
    document_id: str = ""
    file_type: str
    filename: str | None = None
    elements: list[Element] = Field(default_factory=list)
    element_type_counts: dict[str, int] = Field(default_factory=dict)
    warnings: list[Warning_] = Field(default_factory=list)
    parser_meta: dict[str, Any] = Field(
        default_factory=dict,
        description="引擎/降级信息：parser_engine、fallback_from、fallback_reason、converted_from 等",
    )

    def required_failures(self) -> list[Warning_]:
        return [w for w in self.warnings if w.stage in REQUIRED_FAILURE_STAGES]


# --------------------------------------------------------------------------- #
# 2. 过滤
# --------------------------------------------------------------------------- #
class FilterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    file_name: str | None = None
    file_type: str = ""
    elements: list[Element]
    chunk_index_mode: ChunkIndexMode = "parser_element_id"
    embed_metadata: bool = Field(
        default=True, description="是否构造 dense embedding 用的 metadata 前缀"
    )


class FilterStats(BaseModel):
    input_elements: int = 0
    output_elements: int = 0
    dropped_empty: int = 0
    cleaned: int = 0
    truncated: int = 0
    rejected: int = 0


class FilterResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: StageStatus = "success"
    document_id: str
    elements: list[Element] = Field(default_factory=list)
    stats: FilterStats = Field(default_factory=FilterStats)
    warnings: list[Warning_] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 3. 二次切片
# --------------------------------------------------------------------------- #
class ChunkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    file_name: str | None = None
    elements: list[Element]
    business_domain_code: str | None = Field(
        default=None, description="Milvus 分区名（= 业务领域 code）"
    )
    kb_code: str | None = None
    level: int = 1
    disabled: int = 1
    is_deleted: int = 0
    chunk_index_mode: ChunkIndexMode = "parser_element_id"
    split_by_element_type: bool = True
    table_ingest_new_pipeline: bool = Field(
        default=True,
        description="table 新链路：解析侧已分块，入库侧不二次切表",
    )
    table_ingest_max_chars: int = 4000


class Chunk(BaseModel):
    """一个最终切片。

    字段是原 ``_document_to_dict``（``ingest_file.py:585-674``）产出的
    **Milvus 行**的忠实投影（去掉 ``vector``/``sparse_vector``：
    前者由向量化服务计算，后者由 Milvus 的 BM25 Function 服务端生成）。

    ⚠️ 为什么这些"看起来像元数据"的字段必须是**顶层字段**而不是塞进 ``metadata``：
    它们都在原实现的 ``_RESERVED_MILVUS_FIELDS``（``ingest_file.py:442-450``）里，
    也就是说它们**不会**进入 Milvus 的 ``metadata`` JSON。
    如果只靠 ``metadata`` 传递，``Chunk.metadata`` 会刻意把它们过滤掉，
    信息就在服务边界上丢失（表现为载荷里 ``level`` 恒为 1、``kb_code`` 恒为空）。
    """

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(description="SHA-256 前 32 位十六进制，确定性推导")
    milvus_id: int = Field(description="由 chunk_id 推导的 INT64 主键")
    collection: str
    element_type: str
    chunk_index: int = Field(description="文档内顺序，parser_element_id 模式下来自 element_id")
    text: str = Field(description="落库正文；table 为 HTML")
    dense_text: str = Field(
        default="", description="送 dense embedding 的文本（不含 HTML；表格用 table_text）"
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    # ---- 原 Milvus 行的其余顶层字段（对齐 _document_to_dict） ----
    doc_id: str = Field(default="", description="源文档 ID")
    source: str = Field(default="", description="来源文件名，落 Milvus 的 source 字段")
    kb_code: str = Field(default="", description="知识库 code，多库逗号拼接")
    parent_id: str | None = None
    tags: list[Any] | None = None
    level: int = Field(default=1, description="生效密级 effective_level")
    is_deleted: int = 0
    disabled: int = Field(default=1, description="1=启用")
    created_at: str | None = Field(
        default=None, description='形如 "YYYY-MM-DD HH:MM:SS"；为空时由向量化服务补'
    )


class ChunkResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: StageStatus = "success"
    document_id: str
    chunks: list[Chunk] = Field(default_factory=list)
    collection_stats: dict[str, int] = Field(default_factory=dict)
    element_type_counts: dict[str, int] = Field(default_factory=dict)
    partition_name: str | None = None
    chunk_index_mode: str = "parser_element_id"
    warnings: list[Warning_] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 4. 向量化（只算不落库）
# --------------------------------------------------------------------------- #
class EmbedInput(BaseModel):
    """最小向量化输入：只够算向量，不够构造载荷。"""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    dense_text: str


class EmbedRequest(BaseModel):
    """向量化请求。

    ⚠️ **`chunks` 是构造权威载荷的必需项**：

    `inputs` 只带 `chunk_id` + `dense_text`，够算向量但**不够构造可写库的载荷**。
    权威载荷需要 `text`（table 必须是 HTML）、`element_type`、`chunk_index`、
    `milvus_id`、`kb_code`、`source`、`parent_id`、`metadata`、`level/disabled/is_deleted`。
    其中最容易出错的是 `text`：table 的 `dense_text` 是**去 HTML 的纯文本**
    （对齐 `ingest_file.py:936-952`），若把它当 `text` 写库，Milvus 的 BM25 会
    对纯文本建索引，表格结构彻底丢失。

    因此编排器**必须**同时下发 `chunks`（即 chunk-service 产出的 `Chunk` 列表）。
    只传 `inputs` 时，向量化服务仍会算向量，但载荷会**退化**并在 `warnings` 里
    给出 `degraded` 与 `lost_fields`，此时载荷**不可直接写库**。
    """

    model_config = ConfigDict(extra="forbid")

    document_id: str
    inputs: list[EmbedInput]
    chunks: list[Chunk] | None = Field(
        default=None,
        description=(
            "chunk-service 产出的完整切片列表；载荷构造的权威来源。"
            "为 None 时载荷退化（仅够算向量）"
        ),
    )
    model: str | None = Field(default=None, description="为空则用服务端默认模型")
    batch_size: int | None = Field(default=None, ge=1, le=2048)


class Vector(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    vector: list[float]
    dim: int


class EmbedResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: StageStatus = "success"
    document_id: str
    model: str
    dim: int
    vectors: list[Vector] = Field(default_factory=list)
    payloads: list[dict[str, Any]] = Field(
        default_factory=list,
        description="可直接写入 Milvus 的行载荷（本服务不写库，交由调用方决策）",
    )
    warnings: list[Warning_] = Field(default_factory=list)
