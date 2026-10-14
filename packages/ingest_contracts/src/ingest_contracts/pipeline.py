"""端到端摄入编排的请求/响应契约。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .stages import ChunkResult, EmbedResult, FilterResult, ParseResult, StageStatus, Warning_


class IngestOptions(BaseModel):
    """编排参数：对齐原 `document_service.ingest_from_local_file` 的入参口径。"""

    model_config = ConfigDict(extra="forbid")

    document_id: str
    file_name: str | None = None
    business_domain_code: str | None = Field(
        default=None, description="Milvus 分区名（= 业务领域 code）"
    )
    kb_code: str | None = None
    level: int = Field(default=1, description="生效密级 effective_level")
    disabled: int = 1
    is_deleted: int = 0
    total_pages: int | None = None
    file_size: int | None = None
    user_id: str | None = None

    # 阶段开关，便于灰度与单阶段重跑
    enable_filter: bool = True
    enable_chunk: bool = True
    enable_embed: bool = True

    # 透传给下游的实现细节
    chunk_index_mode: str = "parser_element_id"
    table_ingest_new_pipeline: bool = True


class IngestResult(BaseModel):
    """编排产物。

    注意：向量化服务**不落库**，因此 `payloads` 是"待写入"的 Milvus 行载荷，
    由调用方（主服务或后续 writer）决定是否写入。
    """

    model_config = ConfigDict(extra="forbid")

    status: StageStatus = "success"
    document_id: str
    parse: ParseResult | None = None
    filter: FilterResult | None = None
    chunk: ChunkResult | None = None
    embed: EmbedResult | None = None

    chunks_total: int = 0
    collection_stats: dict[str, int] = Field(default_factory=dict)
    element_type_counts: dict[str, int] = Field(default_factory=dict)
    warnings: list[Warning_] = Field(default_factory=list)
    stage_timings_ms: dict[str, float] = Field(default_factory=dict)
    trace_id: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
