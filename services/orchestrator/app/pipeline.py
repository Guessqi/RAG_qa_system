"""四步编排：解析 → 过滤 → 二次切片 → 向量化。

对应原单体的 `document_service.ingest_from_local_file`
（`reemoon-ai-sys/app/services/document_service.py:1714-1948`），
但把四段实现换成四次服务调用。

与原实现的差异（刻意）：
  * 原实现是"边算边写"（Milvus + MySQL 交织、失败还要补偿回滚）；
    这里向量化服务**不落库**，编排产物是"待写入载荷"，由调用方决定写库与事务；
  * 每次阶段调用有独立的耗时统计，便于定位瓶颈（原实现只能靠日志）。
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ingest_contracts import (
    DEFAULT_PARSER_CHUNK_MAX_CHARS,
    Chunk,
    ChunkRequest,
    ChunkResult,
    Element,
    EmbedInput,
    EmbedRequest,
    EmbedResult,
    FilterRequest,
    FilterResult,
    IngestOptions,
    IngestResult,
    ParseResult,
    REQUIRED_FAILURE_STAGES,
    StageName,
    Transport,
    TransportError,
    Warning_,
    mark_parser_chunked,
)

logger = logging.getLogger(__name__)


@dataclass
class PipelineSettings:
    """编排行为开关。"""

    # 解析服务返回必需失败（ocr/vlm/upload/figure）时是否整单失败。
    # 对齐 file_parser.py:392-403 —— 原实现的语义是"宁可整单失败重试"。
    fail_on_required_warning: bool = True
    # 下游阶段失败时是否继续（默认整单失败，与原实现一致）
    stop_on_stage_error: bool = True
    # **统一切片口径**：把「解析侧已完成最终切片」统一标注到所有元素上，
    # 使切片只发生一次（由解析侧的语义切片器完成），下游不再二次切片。
    #
    # 为什么默认开：解析服务对**所有格式**都调了 `_apply_chunking`，
    # 但只在 md/ppt 两个出口打了 `pre_chunked` 标记。不打标记时下游会再切一遍，
    # 造成两类确定故障：单元素文档（.txt）被序号闸门拒绝、ASCII 密集文本被静默截断
    # （详见 ingest_contracts.mark_parser_chunked 的 docstring）。
    #
    # 置 False 可回到"解析侧 + 主服务两次切片"的旧口径，仅用于对比。
    unify_parser_chunking: bool = True
    # 解析侧切片硬上限（对齐解析服务的 CHUNKING_MAX_CHARACTERS）。
    # 标注 pre_chunked 前会校验元素不超过它 —— 超过说明解析侧没按契约切片，
    # 此时必须响亮失败，否则元素会被下游 TextTruncator 静默截到 1200 字符。
    # 置 0 关闭校验（不建议）。
    parser_chunk_max_chars: int = DEFAULT_PARSER_CHUNK_MAX_CHARS
    # 透传给切片服务的实现细节
    chunk_index_mode: str = "parser_element_id"
    table_ingest_new_pipeline: bool = True
    table_ingest_max_chars: int = 4000
    # 向量化批次
    embed_batch_size: int | None = None
    embed_model: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_options(cls, options: IngestOptions) -> PipelineSettings:
        return cls(
            chunk_index_mode=options.chunk_index_mode,
            table_ingest_new_pipeline=options.table_ingest_new_pipeline,
        )


class IngestPipeline:
    """依赖 `Transport`，因此同一套逻辑既能跑 HTTP 也能跑 MQ。"""

    def __init__(
        self,
        transport: Transport,
        settings: PipelineSettings | None = None,
    ) -> None:
        self._transport = transport
        self._settings = settings or PipelineSettings()

    @property
    def settings(self) -> PipelineSettings:
        return self._settings

    # ------------------------------------------------------------------ #
    # 入口一：本地文件 → 完整四步
    # ------------------------------------------------------------------ #
    async def run_file(
        self,
        *,
        filename: str,
        file_type: str,
        content: bytes,
        options: IngestOptions,
        trace_id: str | None = None,
    ) -> IngestResult:
        trace_id = trace_id or uuid.uuid4().hex
        timings: dict[str, float] = {}
        warnings: list[Warning_] = []

        # ---- 1. 解析 -------------------------------------------------- #
        started = time.perf_counter()
        body = await self._transport.call(
            StageName.PARSE,
            {"file_type": file_type, "document_id": options.document_id},
            files={"file": (filename, content, "application/octet-stream")},
        )
        parsed = ParseResult.model_validate(body)
        # 既有解析服务的响应里没有 document_id，这里回填编排器已知的值，
        # 保证下游各阶段的 document_id 一致（chunk_id 也依赖它）。
        parsed.document_id = options.document_id or parsed.document_id
        # 统一切片口径：解析服务对**所有格式**都调了 `_apply_chunking`，
        # 但只在 md/ppt 出口打了 `pre_chunked`。统一补齐标记，使切片只发生一次。
        if self._settings.unify_parser_chunking:
            changed = mark_parser_chunked(
                parsed.elements,
                max_chars=self._settings.parser_chunk_max_chars or None,
            )
            parsed.parser_meta["unified_pre_chunked"] = changed
            parsed.parser_meta["unified_pre_chunked_total"] = len(parsed.elements)
            logger.info(
                "[orchestrator] 统一切片口径：新标注 pre_chunked 的元素 %s/%s "
                "（其余解析侧已标注）",
                changed,
                len(parsed.elements),
            )
        timings[StageName.PARSE.value] = _ms(started)
        warnings.extend(parsed.warnings)

        required = [w for w in parsed.warnings if w.stage in REQUIRED_FAILURE_STAGES]
        if required and self._settings.fail_on_required_warning:
            raise TransportError(
                StageName.PARSE,
                "解析器返回必需图片失败，禁止继续入库: "
                + ", ".join(f"{w.stage}:{w.message}" for w in required),
                retryable=True,
            )

        return await self._continue(
            parsed=parsed,
            options=options,
            trace_id=trace_id,
            timings=timings,
            warnings=warnings,
        )

    # ------------------------------------------------------------------ #
    # 入口二：已有元素（跳过解析）→ 三步
    # ------------------------------------------------------------------ #
    async def run_elements(
        self,
        *,
        elements: list[Element],
        options: IngestOptions,
        parse_result: ParseResult | None = None,
        trace_id: str | None = None,
    ) -> IngestResult:
        trace_id = trace_id or uuid.uuid4().hex
        parsed = parse_result or ParseResult(
            document_id=options.document_id,
            file_type="",
            filename=options.file_name,
            elements=elements,
        )
        parsed.elements = elements
        return await self._continue(
            parsed=parsed,
            options=options,
            trace_id=trace_id,
            timings={},
            warnings=list(parsed.warnings),
        )

    # ------------------------------------------------------------------ #
    # 共用后三步
    # ------------------------------------------------------------------ #
    async def _continue(
        self,
        *,
        parsed: ParseResult,
        options: IngestOptions,
        trace_id: str,
        timings: dict[str, float],
        warnings: list[Warning_],
    ) -> IngestResult:
        document_id = options.document_id
        elements = parsed.elements

        result = IngestResult(
            document_id=document_id,
            parse=parsed,
            trace_id=trace_id,
            element_type_counts=parsed.element_type_counts or {},
        )

        if not elements:
            result.status = "failed"
            warnings.append(Warning_(stage="parse", message="解析结果为空，未生成任何元素"))
            result.warnings = warnings
            result.stage_timings_ms = timings
            return result

        # ---- 2. 过滤 -------------------------------------------------- #
        if options.enable_filter:
            started = time.perf_counter()
            try:
                body = await self._transport.call(
                    StageName.FILTER,
                    FilterRequest(
                        document_id=document_id,
                        file_name=options.file_name or parsed.filename,
                        file_type=parsed.file_type,
                        elements=elements,
                        chunk_index_mode=self._settings.chunk_index_mode,
                    ).model_dump(mode="json"),
                )
            except TransportError as exc:
                if self._settings.stop_on_stage_error:
                    raise
                warnings.append(Warning_(stage="filter", message=str(exc)))
            else:
                filtered = FilterResult.model_validate(body)
                timings[StageName.FILTER.value] = _ms(started)
                warnings.extend(filtered.warnings)
                result.filter = filtered
                elements = filtered.elements

        if not elements:
            result.status = "partial"
            warnings.append(
                Warning_(stage="filter", message="过滤后无有效元素，跳过切片与向量化")
            )
            result.warnings = warnings
            result.stage_timings_ms = timings
            return result

        # ---- 3. 二次切片 ---------------------------------------------- #
        chunks: list[Chunk] = []
        chunk_result: ChunkResult | None = None
        if options.enable_chunk:
            started = time.perf_counter()
            try:
                body = await self._transport.call(
                    StageName.CHUNK,
                    ChunkRequest(
                        document_id=document_id,
                        file_name=options.file_name or parsed.filename,
                        elements=elements,
                        business_domain_code=options.business_domain_code,
                        kb_code=options.kb_code,
                        level=options.level,
                        disabled=options.disabled,
                        is_deleted=options.is_deleted,
                        chunk_index_mode=self._settings.chunk_index_mode,
                        table_ingest_new_pipeline=self._settings.table_ingest_new_pipeline,
                        table_ingest_max_chars=self._settings.table_ingest_max_chars,
                    ).model_dump(mode="json"),
                )
            except TransportError as exc:
                if self._settings.stop_on_stage_error:
                    raise
                warnings.append(Warning_(stage="chunk", message=str(exc)))
            else:
                chunk_result = ChunkResult.model_validate(body)
                timings[StageName.CHUNK.value] = _ms(started)
                warnings.extend(chunk_result.warnings)
                result.chunk = chunk_result
                chunks = chunk_result.chunks
                result.collection_stats = chunk_result.collection_stats
                if chunk_result.element_type_counts:
                    result.element_type_counts = chunk_result.element_type_counts

        result.chunks_total = len(chunks)

        if not chunks:
            result.warnings = warnings
            result.stage_timings_ms = timings
            return result

        # ---- 4. 向量化（只算不落库） ---------------------------------- #
        if options.enable_embed:
            started = time.perf_counter()
            try:
                body = await self._transport.call(
                    StageName.EMBED,
                    EmbedRequest(
                        document_id=document_id,
                        inputs=[
                            EmbedInput(chunk_id=c.chunk_id, dense_text=c.dense_text or c.text)
                            for c in chunks
                        ],
                        # 必须同时下发完整 chunks：只有 dense_text 的话，
                        # 载荷里的 text 会退化成 dense_text（table 的 dense_text
                        # 是去 HTML 的纯文本），产出的载荷就不能直接写库。
                        chunks=chunks,
                        model=self._settings.embed_model,
                        batch_size=self._settings.embed_batch_size,
                    ).model_dump(mode="json"),
                )
            except TransportError as exc:
                if self._settings.stop_on_stage_error:
                    raise
                warnings.append(Warning_(stage="embed", message=str(exc)))
            else:
                embedded = EmbedResult.model_validate(body)
                timings[StageName.EMBED.value] = _ms(started)
                warnings.extend(embedded.warnings)
                result.embed = embedded

        result.status = "success"
        result.warnings = warnings
        result.stage_timings_ms = timings
        logger.info(
            "[orchestrator] 完成 document_id=%s 元素=%s 切片=%s 载荷=%s 耗时=%s",
            document_id,
            len(elements),
            result.chunks_total,
            len(result.embed.payloads) if result.embed else 0,
            timings,
        )
        return result


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 3)
