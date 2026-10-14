"""编排器离线自检：不依赖 fastapi / redis / 任何外部服务。

运行：
    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src;...\\services\\orchestrator'
    & 'D:\\CompilePackage\\conda\\python.exe' -m tests.selfcheck
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from ingest_contracts import (
    IngestOptions,
    MqTopics,
    ParseResult,
    StageName,
    TransportError,
    Warning_,
)
from app.pipeline import IngestPipeline, PipelineSettings
from app.transport import HTTPTransport, InMemoryBroker, MqTransport, build_endpoints

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append(name)
        print(f"  [FAIL] {name} {detail}")


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #
class ScriptedTransport:
    """按阶段返回预置响应，并记录调用。"""

    def __init__(self, responses: dict[StageName, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict]] = []
        self.files_seen: dict[str, Any] = {}

    async def call(self, stage, payload, *, files=None):  # type: ignore[no-untyped-def]
        self.calls.append((stage.value, payload))
        if files is not None:
            self.files_seen[stage.value] = files
        response = self._responses.get(stage)
        if isinstance(response, Exception):
            raise response
        if response is None:
            raise AssertionError(f"未预置 {stage.value} 的响应")
        return response

    async def aclose(self) -> None:
        return None


def element(element_id: str, content_type: str, text: str, **meta: Any) -> dict:
    return {
        "element_id": element_id,
        "content_type": content_type,
        "text": text,
        "type": "NarrativeText",
        "doc_id": None,
        "parent_id": None,
        "metadata": meta,
    }


def parse_response(elements: list[dict], warnings: list[dict] | None = None) -> dict:
    counts: dict[str, int] = {}
    for item in elements:
        counts[item["content_type"]] = counts.get(item["content_type"], 0) + 1
    return {
        "status": "success",
        "document_id": "doc-1",
        "file_type": "pdf",
        "filename": "a.pdf",
        # 故意带上既有解析服务会多返回的键，验证契约的 extra=allow
        "elements_count": len(elements),
        "elements": elements,
        "warnings": warnings or [],
    }


def chunk_response(chunks: list[dict]) -> dict:
    stats: dict[str, int] = {}
    for item in chunks:
        stats[item["collection"]] = stats.get(item["collection"], 0) + 1
    return {
        "status": "success",
        "document_id": "doc-1",
        "chunks": chunks,
        "collection_stats": stats,
        "element_type_counts": {"text": 1, "table": 1},
        "partition_name": "domain-a",
        "chunk_index_mode": "parser_element_id",
        "warnings": [],
    }


def a_chunk(chunk_id: str, collection: str, element_type: str, index: int, text: str) -> dict:
    return {
        "chunk_id": chunk_id,
        "milvus_id": index + 1000,
        "collection": collection,
        "element_type": element_type,
        "chunk_index": index,
        "text": text,
        "dense_text": text,
        "metadata": {"chunk_index": index},
    }


# --------------------------------------------------------------------------- #
# 1. 端到端编排（全链路成功）
# --------------------------------------------------------------------------- #
async def test_full_chain() -> None:
    elements = [
        element("0", "text", "正文一"),
        element("1", "table", "<table><tr><td>x</td></tr></table>", table_text="x"),
        element("2", "image", "图片描述"),
    ]
    chunks = [
        a_chunk("c1", "reemoon_ai_text", "text", 0, "正文一"),
        a_chunk("c2", "reemoon_ai_table", "table", 1, "<table><tr><td>x</td></tr></table>"),
    ]
    transport = ScriptedTransport(
        {
            StageName.PARSE: parse_response(elements),
            StageName.FILTER: {
                "status": "success",
                "document_id": "doc-1",
                "elements": elements,
                "stats": {
                    "input_elements": 3,
                    "output_elements": 3,
                    "dropped_empty": 0,
                    "cleaned": 3,
                    "truncated": 0,
                    "rejected": 0,
                },
                "warnings": [],
            },
            StageName.CHUNK: chunk_response(chunks),
            StageName.EMBED: {
                "status": "success",
                "document_id": "doc-1",
                "model": "bge-m3:latest",
                "dim": 1024,
                "vectors": [{"chunk_id": "c1", "vector": [0.0] * 1024, "dim": 1024}],
                "payloads": [{"id": 1000, "chunk_id": "c1", "vector": [0.0] * 1024}],
                "warnings": [],
            },
        }
    )
    pipeline = IngestPipeline(transport, PipelineSettings(chunk_index_mode="parser_element_id"))
    result = await pipeline.run_file(
        filename="a.pdf",
        file_type="pdf",
        content=b"%PDF-1.4 fake",
        options=IngestOptions(document_id="doc-1", file_name="a.pdf", business_domain_code="domain-a"),
    )

    check("全链路 status=success", result.status == "success", result.status)
    check("四个阶段都被调用一次", [c[0] for c in transport.calls] == ["parse", "filter", "chunk", "embed"],
          str([c[0] for c in transport.calls]))
    check("解析阶段走 multipart 上传", "parse" in transport.files_seen)
    check("上传文件名与 MIME 正确",
          transport.files_seen["parse"]["file"][0] == "a.pdf"
          and transport.files_seen["parse"]["file"][2] == "application/octet-stream")
    check("解析响应多余键被容忍(elements_count)", result.parse is not None and len(result.parse.elements) == 3)
    check("切片数=2", result.chunks_total == 2, str(result.chunks_total))
    check("collection_stats 透传", result.collection_stats == {"reemoon_ai_text": 1, "reemoon_ai_table": 1},
          str(result.collection_stats))
    check("向量化载荷透传且未落库", result.embed is not None and len(result.embed.payloads) == 1)
    check("四阶段耗时都有记录",
          set(result.stage_timings_ms) == {"parse", "filter", "chunk", "embed"}, str(result.stage_timings_ms))
    check("embed 输入使用 dense_text", transport.calls[3][1]["inputs"][1]["dense_text"].startswith("<table"))
    check("embed 请求同时下发完整 chunks（载荷才能不退化）",
          isinstance(transport.calls[3][1].get("chunks"), list)
          and len(transport.calls[3][1]["chunks"]) == 2
          and transport.calls[3][1]["chunks"][1]["text"].startswith("<table"),
          str(type(transport.calls[3][1].get("chunks"))))
    # 切片服务收到的分区/密级口径
    chunk_payload = transport.calls[2][1]
    check("分区名透传到切片服务", chunk_payload["business_domain_code"] == "domain-a")
    check("chunk_index_mode 透传", chunk_payload["chunk_index_mode"] == "parser_element_id")


# --------------------------------------------------------------------------- #
# 2. 必需失败阶段（ocr）→ 整单失败
# --------------------------------------------------------------------------- #
async def test_required_warning_fails() -> None:
    transport = ScriptedTransport(
        {
            StageName.PARSE: parse_response(
                [element("0", "text", "x")],
                warnings=[{"stage": "ocr", "message": "OCR 重试耗尽"}],
            )
        }
    )
    pipeline = IngestPipeline(transport, PipelineSettings(fail_on_required_warning=True))
    raised = None
    try:
        await pipeline.run_file(
            filename="a.pdf", file_type="pdf", content=b"x",
            options=IngestOptions(document_id="doc-1"),
        )
    except TransportError as exc:
        raised = exc
    check("ocr 必需失败 → 抛 TransportError", raised is not None)
    check("必需失败被标为可重试", raised is not None and raised.retryable)
    check("必需失败时不调用下游", [c[0] for c in transport.calls] == ["parse"])

    # 关掉开关则继续
    transport2 = ScriptedTransport(
        {
            StageName.PARSE: parse_response(
                [element("0", "text", "x")],
                warnings=[{"stage": "vlm", "message": "VLM 失败"}],
            ),
            StageName.FILTER: {"status": "success", "document_id": "d", "elements": [element("0", "text", "x")],
                               "stats": {}, "warnings": []},
            StageName.CHUNK: chunk_response([a_chunk("c1", "reemoon_ai_text", "text", 0, "x")]),
            StageName.EMBED: {"status": "success", "document_id": "d", "model": "m", "dim": 1024,
                              "vectors": [], "payloads": [], "warnings": []},
        }
    )
    pipeline2 = IngestPipeline(transport2, PipelineSettings(fail_on_required_warning=False))
    result2 = await pipeline2.run_file(
        filename="a.pdf", file_type="pdf", content=b"x", options=IngestOptions(document_id="d")
    )
    check("关闭开关后 vlm 告警不阻断", result2.status == "success")
    check("告警被带进最终结果", any(w.stage == "vlm" for w in result2.warnings))


# --------------------------------------------------------------------------- #
# 3. 空输入 / 过滤后为空
# --------------------------------------------------------------------------- #
async def test_empty_paths() -> None:
    transport = ScriptedTransport({StageName.PARSE: parse_response([])})
    pipeline = IngestPipeline(transport)
    result = await pipeline.run_file(
        filename="a.pdf", file_type="pdf", content=b"x", options=IngestOptions(document_id="d")
    )
    check("解析为空 → status=failed", result.status == "failed", result.status)
    check("解析为空时不调下游", [c[0] for c in transport.calls] == ["parse"])

    transport2 = ScriptedTransport(
        {
            StageName.PARSE: parse_response([element("0", "text", "  ")]),
            StageName.FILTER: {"status": "success", "document_id": "d", "elements": [],
                               "stats": {"input_elements": 1, "output_elements": 0, "dropped_empty": 1},
                               "warnings": []},
        }
    )
    pipeline2 = IngestPipeline(transport2)
    result2 = await pipeline2.run_file(
        filename="a.pdf", file_type="pdf", content=b"x", options=IngestOptions(document_id="d")
    )
    check("过滤后为空 → status=partial", result2.status == "partial", result2.status)
    check("过滤后为空时不切片/不向量化", [c[0] for c in transport2.calls] == ["parse", "filter"])


# --------------------------------------------------------------------------- #
# 3b. 既有解析服务的响应里没有 document_id，必须被回填
# --------------------------------------------------------------------------- #
async def test_parse_without_document_id() -> None:
    body = parse_response([element("0", "text", "x")])
    body.pop("document_id")  # 模拟既有解析服务的真实响应
    transport = ScriptedTransport(
        {
            StageName.PARSE: body,
            StageName.FILTER: {"status": "success", "document_id": "", "elements": [element("0", "text", "x")],
                               "stats": {}, "warnings": []},
            StageName.CHUNK: chunk_response([a_chunk("c1", "reemoon_ai_text", "text", 0, "x")]),
            StageName.EMBED: {"status": "success", "document_id": "", "model": "m", "dim": 1024,
                              "vectors": [], "payloads": [], "warnings": []},
        }
    )
    pipeline = IngestPipeline(transport)
    result = await pipeline.run_file(
        filename="a.pdf", file_type="pdf", content=b"x",
        options=IngestOptions(document_id="doc-real"),
    )
    check("解析响应缺 document_id 时不报错", result.status == "success", result.status)
    check("document_id 被编排器回填",
          result.parse is not None and result.parse.document_id == "doc-real",
          str(result.parse.document_id if result.parse else None))
    check("下游阶段收到回填后的 document_id",
          transport.calls[1][1]["document_id"] == "doc-real"
          and transport.calls[2][1]["document_id"] == "doc-real",
          str([c[1].get("document_id") for c in transport.calls[1:]]))


# --------------------------------------------------------------------------- #
# 3c. 统一切片口径：所有解析元素都标注 pre_chunked（切片只发生一次）
# --------------------------------------------------------------------------- #
async def test_unify_parser_chunking() -> None:
    def make_elements() -> list[dict]:
        return [
            element("0", "text", "普通元素"),
            element("1", "table", "<table><tr><td>x</td></tr></table>", table_text="x"),
            {
                **element("2", "text", "解析侧已标注的元素"),
                "metadata": {
                    "pre_chunked": True,
                    "chunking_owner": "unstructured_parser",
                    "chunking_strategy": "by_title",
                },
            },
        ]

    def build(unify: bool) -> tuple[ScriptedTransport, object]:
        transport = ScriptedTransport(
            {
                StageName.PARSE: parse_response(make_elements()),
                StageName.FILTER: {
                    "status": "success", "document_id": "doc-1", "elements": [],
                    "stats": {}, "warnings": [],
                },
            }
        )
        pipeline = IngestPipeline(
            transport,
            PipelineSettings(unify_parser_chunking=unify),
        )
        return transport, pipeline

    # ---- 开启（默认）：所有元素都被标注 ----
    transport, pipeline = build(True)
    result = await pipeline.run_file(
        filename="a.pdf", file_type="pdf", content=b"x",
        options=IngestOptions(document_id="doc-1", enable_chunk=False),
    )
    sent = transport.calls[1][1]["elements"]
    flags = [e.get("metadata", {}).get("pre_chunked") for e in sent]
    check(
        "统一切片口径：所有元素都带 pre_chunked=True",
        all(f is True for f in flags),
        str(flags),
    )
    owners = [e.get("metadata", {}).get("chunking_owner") for e in sent]
    check(
        "chunking_owner 统一为 unstructured_parser",
        all(o == "unstructured_parser" for o in owners),
        str(owners),
    )
    check(
        "解析侧原有的标记不被覆盖（幂等，保留 chunking_strategy）",
        sent[2]["metadata"].get("chunking_strategy") == "by_title",
        str(sent[2]["metadata"]),
    )
    check(
        "只统计「新标注」的数量（2 个新增 + 1 个原有）",
        result.parse is not None
        and result.parse.parser_meta.get("unified_pre_chunked") == 2
        and result.parse.parser_meta.get("unified_pre_chunked_total") == 3,
        str(result.parse.parser_meta if result.parse else None),
    )

    # ---- 关闭：回到旧口径，一个都不标注 ----
    transport2, pipeline2 = build(False)
    result2 = await pipeline2.run_file(
        filename="a.pdf", file_type="pdf", content=b"x",
        options=IngestOptions(document_id="doc-1", enable_chunk=False),
    )
    sent2 = transport2.calls[1][1]["elements"]
    flags2 = [e.get("metadata", {}).get("pre_chunked") for e in sent2]
    check(
        "unify_parser_chunking=False 时不标注（保留旧两次切片口径）",
        flags2[0] is None and flags2[1] is None and flags2[2] is True,
        str(flags2),
    )
    check(
        "关闭时不写 unified_pre_chunked（对比用）",
        result2.parse is not None and "unified_pre_chunked" not in result2.parse.parser_meta,
        str(result2.parse.parser_meta if result2.parse else None),
    )

    # ---- 契约守卫：阈值来自实测，必须容忍"合法但看起来超限"的元素 ----
    # 实测（真实 unstructured 分块器）：
    #   max_characters=600 → 正式 text 最大 801（被 _overlay_neighbor_text 叠了 +200）
    #   表格自适应兜底窗口 CHUNKING_TABLE_MAX_CHARACTERS=2000 → 最大 1552（+200 叠加）
    # 所以守卫若一刀切 600，会把真实解析输出全部判成违约。
    from ingest_contracts import ParserChunkContractError

    async def _run_guard(els: list[dict], **settings_kwargs: object) -> tuple[bool, list[str]]:
        transport = ScriptedTransport({StageName.PARSE: parse_response(els)})
        pipeline = IngestPipeline(transport, PipelineSettings(**settings_kwargs))  # type: ignore[arg-type]
        raised = False
        try:
            await pipeline.run_file(
                filename="a.txt", file_type="txt", content=b"x",
                options=IngestOptions(
                    document_id="doc-1",
                    enable_filter=False, enable_chunk=False, enable_embed=False,
                ),
            )
        except ParserChunkContractError:
            raised = True
        return raised, [c[0] for c in transport.calls]

    raised, calls = await _run_guard([element("0", "text", "x" * 2500)])
    check(
        "2500 字符的 text → 抛 ParserChunkContractError（明显不是解析输出）",
        raised,
        f"raised={raised}",
    )
    check("守卫失败时不调用下游（解析阶段就拦住）", calls == ["parse"], str(calls))

    raised, _ = await _run_guard([element("0", "text", "x" * 801)])
    check(
        "801 字符的 text 被放行（实测解析侧正式 text 最大就是 801：600 + 邻居叠加 200）",
        not raised,
        f"raised={raised}",
    )

    table_html = (
        "<table><thead><tr><th>列</th></tr></thead><tbody><tr><td>"
        + "甲" * 1500
        + "</td></tr></tbody></table>"
    )
    raised, _ = await _run_guard(
        [element("0", "table", table_html, table_text="列: 甲")]
    )
    check(
        "1500 字符的**表格**被放行（表格兜底窗口 CHUNKING_TABLE_MAX_CHARACTERS=2000）",
        not raised,
        f"raised={raised}",
    )

    raised, _ = await _run_guard(
        [element("0", "table", "<table><tr><td>" + "甲" * 3000 + "</td></tr></table>", table_text="甲")]
    )
    check("3000 字符的表格仍被拒（按类型限额，不是一刀切放水）", raised, f"raised={raised}")

    # 关掉校验 / 调大上限即可放行（给运维留出口）
    raised, _ = await _run_guard([element("0", "text", "x" * 2500)], parser_chunk_max_chars=0)
    check("parser_chunk_max_chars=0 时关闭校验（给运维留出口）", not raised, f"raised={raised}")


# --------------------------------------------------------------------------- #
# 4. 阶段开关与错误策略
# --------------------------------------------------------------------------- #
async def test_switches_and_errors() -> None:
    elements = [element("0", "text", "x")]
    base = {
        StageName.PARSE: parse_response(elements),
        StageName.FILTER: {"status": "success", "document_id": "d", "elements": elements,
                           "stats": {}, "warnings": []},
        StageName.CHUNK: chunk_response([a_chunk("c1", "reemoon_ai_text", "text", 0, "x")]),
        StageName.EMBED: {"status": "success", "document_id": "d", "model": "m", "dim": 1024,
                          "vectors": [], "payloads": [], "warnings": []},
    }

    transport = ScriptedTransport(dict(base))
    pipeline = IngestPipeline(transport)
    await pipeline.run_elements(
        elements=[],  # 会被 run_elements 覆盖为 parse_result.elements
        options=IngestOptions(document_id="d", enable_embed=False),
        parse_result=ParseResult.model_validate(parse_response(elements)),
    )
    check("enable_embed=False 时不调向量化", "embed" not in [c[0] for c in transport.calls])

    # 切片阶段失败 + stop_on_stage_error=False → 继续但记录告警
    transporting = dict(base)
    transporting[StageName.CHUNK] = TransportError(StageName.CHUNK, "切片炸了", retryable=True)
    tr3 = ScriptedTransport(transporting)
    pipeline3 = IngestPipeline(tr3, PipelineSettings(stop_on_stage_error=False))
    result3 = await pipeline3.run_file(
        filename="a.pdf", file_type="pdf", content=b"x", options=IngestOptions(document_id="d")
    )
    check("切片失败但容错 → 不抛错", result3.status == "success")
    check("切片失败被记录为告警", any(w.stage == "chunk" for w in result3.warnings))
    check("切片失败后不向量化", "embed" not in [c[0] for c in tr3.calls])

    # 默认策略下切片失败 → 抛错
    tr4 = ScriptedTransport(transporting)
    pipeline4 = IngestPipeline(tr4, PipelineSettings(stop_on_stage_error=True))
    raised = None
    try:
        await pipeline4.run_file(
            filename="a.pdf", file_type="pdf", content=b"x", options=IngestOptions(document_id="d")
        )
    except TransportError as exc:
        raised = exc
    check("默认策略下切片失败 → 抛错", raised is not None)


# --------------------------------------------------------------------------- #
# 5. HTTPTransport（用 httpx.MockTransport，离线）
# --------------------------------------------------------------------------- #
async def test_http_transport() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/api/v1/extractor"):
            return httpx.Response(200, json=parse_response([element("0", "text", "x")]))
        if path.endswith("/v1/filter"):
            return httpx.Response(200, json={"status": "success", "document_id": "d", "elements": []})
        if path.endswith("/v1/chunk"):
            return httpx.Response(500, text="boom")
        if path.endswith("/v1/embed"):
            return httpx.Response(200, json={"status": "failed", "message": "模型不可用"})
        return httpx.Response(404, text="not found")

    endpoints = build_endpoints(host="127.0.0.1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = HTTPTransport(endpoints, client=client)

    body = await transport.call(StageName.PARSE, {"file_type": "pdf", "document_id": "d"},
                               files={"file": ("a.pdf", b"%PDF", "application/octet-stream")})
    check("解析阶段用既有解析服务的真实端点 /api/v1/extractor",
          seen[-1].url.path == "/api/v1/extractor", seen[-1].url.path)
    check("解析阶段 URL 端口为解析服务原生 9998", seen[-1].url.port == 9998, str(seen[-1].url.port))
    check("其余阶段用本项目约定的 /v1/<stage>",
          endpoints[StageName.FILTER].request_path() == "/v1/filter"
          and endpoints[StageName.CHUNK].request_path() == "/v1/chunk"
          and endpoints[StageName.EMBED].request_path() == "/v1/embed")
    check("HTTP 解析阶段是 multipart",
          "multipart/form-data" in seen[-1].headers.get("content-type", ""))
    check("HTTP 解析响应可解析", body["elements"][0]["element_id"] == "0")

    body = await transport.call(StageName.FILTER, {"document_id": "d"})
    check("HTTP JSON 阶段 content-type 正确",
          "application/json" in seen[-1].headers.get("content-type", ""))
    check("HTTP JSON 阶段 URL 正确", seen[-1].url.path == "/v1/filter")

    err5xx = None
    try:
        await transport.call(StageName.CHUNK, {})
    except TransportError as exc:
        err5xx = exc
    check("5xx → TransportError", err5xx is not None)
    check("5xx 标记为可重试", err5xx is not None and err5xx.retryable)

    err_biz = None
    try:
        await transport.call(StageName.EMBED, {})
    except TransportError as exc:
        err_biz = exc
    check("status=failed → TransportError", err_biz is not None)
    check("status=failed 标记为可重试", err_biz is not None and err_biz.retryable)

    check("默认不重试（每次调用只发一次请求）", transport.call_counts["chunk"] == 1,
          str(transport.call_counts))

    # 重试语义：max_attempts=3 且 5xx
    seen.clear()
    transport_retry = HTTPTransport(endpoints, client=client, max_attempts=3, retry_backoff_seconds=0.0)
    try:
        await transport_retry.call(StageName.CHUNK, {})
    except TransportError:
        pass
    check("max_attempts=3 时重试到 3 次", transport_retry.call_counts["chunk"] == 3,
          str(transport_retry.call_counts))

    # 4xx 不重试
    seen.clear()
    transport4 = HTTPTransport(endpoints, client=client, max_attempts=3, retry_backoff_seconds=0.0)
    from ingest_contracts import Endpoint
    bad = dict(endpoints)
    bad[StageName.FILTER] = Endpoint(stage=StageName.FILTER, url="http://127.0.0.1:1/api/v1/unknown")
    transport4._endpoints = bad  # noqa: SLF001
    try:
        await transport4.call(StageName.FILTER, {})
    except TransportError:
        pass
    check("4xx 不重试（只调 1 次）", transport4.call_counts["filter"] == 1, str(transport4.call_counts))

    await client.aclose()


# --------------------------------------------------------------------------- #
# 6. MqTransport（InMemoryBroker，离线）
# --------------------------------------------------------------------------- #
async def test_mq_transport() -> None:
    topics = MqTopics()
    calls: list[dict] = []

    def on_parse(envelope: dict) -> dict:
        calls.append(envelope)
        return {"payload": {"status": "success", "document_id": "d", "elements": []}}

    broker = InMemoryBroker()
    broker.register(topics.request_topic(StageName.PARSE), on_parse)
    transport = MqTransport(broker, topics=topics)

    body = await transport.call(StageName.PARSE, {"file_type": "pdf", "document_id": "d"})
    check("MQ 请求发到正确 topic",
          broker.published[-1][0] == "ingest.parse.request", str(broker.published[-1][0]))
    check("MQ 响应 payload 被解包", body["status"] == "success")
    check("MQ 信封带 stage/payload/trace_id",
          calls[-1]["stage"] == "parse" and "trace_id" in calls[-1] and calls[-1]["payload"]["file_type"] == "pdf")

    refused = None
    try:
        await transport.call(StageName.PARSE, {}, files={"file": ("a", b"", "text/plain")})
    except TransportError as exc:
        refused = exc
    check("MQ 拒绝 multipart 上传（应改用 source_uri）", refused is not None and not refused.retryable)

    unregistered = None
    try:
        await transport.call(StageName.CHUNK, {})
    except TransportError as exc:
        unregistered = exc
    check("未注册 handler → TransportError", unregistered is not None)

    # 超时语义
    async def slow(envelope: dict) -> dict:
        await asyncio.sleep(0.2)
        return {"payload": {}}

    broker2 = InMemoryBroker()
    broker2.register(topics.request_topic(StageName.FILTER), slow)

    async def slow_request(request_topic, reply_topic, message, *, timeout):  # type: ignore[no-untyped-def]
        raise asyncio.TimeoutError

    broker2.request = slow_request  # type: ignore[assignment]
    transport2 = MqTransport(broker2)
    timed_out = None
    try:
        await transport2.call(StageName.FILTER, {})
    except TransportError as exc:
        timed_out = exc
    check("MQ 超时 → 可重试 TransportError", timed_out is not None and timed_out.retryable)


# --------------------------------------------------------------------------- #
# 7. HybridTransport（解析走 HTTP，其余走 MQ）
# --------------------------------------------------------------------------- #
async def test_hybrid_transport() -> None:
    from app.transport import HybridTransport

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=parse_response([element("0", "text", "x")]))

    endpoints = build_endpoints(host="127.0.0.1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    http_t = HTTPTransport(endpoints, client=client)

    topics = MqTopics()
    broker = InMemoryBroker()
    for stage in (StageName.FILTER, StageName.CHUNK, StageName.EMBED):
        broker.register(
            topics.request_topic(stage),
            lambda env, s=stage.value: {"payload": {"status": "success", "stage": s}},
        )
    mq_t = MqTransport(broker, topics=topics)
    hybrid = HybridTransport(http_t, mq_t)

    check("hybrid 默认把解析阶段固定走 HTTP",
          hybrid.http_stages == frozenset({StageName.PARSE}))

    await hybrid.call(StageName.PARSE, {"file_type": "pdf", "document_id": "d"},
                      files={"file": ("a.pdf", b"%PDF", "application/octet-stream")})
    check("解析阶段走 HTTP（MQ broker 未收到任何消息）", broker.published == [],
          str(broker.published))

    await hybrid.call(StageName.FILTER, {"document_id": "d"})
    check("过滤阶段走 MQ",
          len(broker.published) == 1 and broker.published[-1][0] == "ingest.filter.request",
          str([p[0] for p in broker.published]))

    await hybrid.call(StageName.CHUNK, {"document_id": "d"})
    await hybrid.call(StageName.EMBED, {"document_id": "d"})
    check("四个阶段各走各的传输",
          [p[0] for p in broker.published] == ["ingest.filter.request",
                                               "ingest.chunk.request",
                                               "ingest.embed.request"],
          str([p[0] for p in broker.published]))

    # 把需要传字节的阶段错误地路由到 MQ → 必须显式报错
    misconfigured = HybridTransport(http_t, mq_t, http_stages=frozenset())
    bad = None
    try:
        await misconfigured.call(StageName.PARSE, {}, files={"file": ("a", b"", "text/plain")})
    except TransportError as exc:
        bad = exc
    check("需要传字节的阶段被路由到 MQ → 显式报错", bad is not None)
    check("该错误标记为不可重试", bad is not None and not bad.retryable)

    await hybrid.aclose()
    await client.aclose()


# --------------------------------------------------------------------------- #
# 8. 用 hybrid 跑完整编排
# --------------------------------------------------------------------------- #
async def test_hybrid_pipeline() -> None:
    from app.transport import HybridTransport

    elements = [element("0", "text", "正文")]
    chunks = [a_chunk("c1", "reemoon_ai_text", "text", 0, "正文")]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=parse_response(elements))

    endpoints = build_endpoints(host="127.0.0.1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    http_t = HTTPTransport(endpoints, client=client)

    topics = MqTopics()
    broker = InMemoryBroker()
    broker.register(topics.request_topic(StageName.FILTER), lambda env: {
        "payload": {"status": "success", "document_id": "d", "elements": elements,
                    "stats": {}, "warnings": []}})
    broker.register(topics.request_topic(StageName.CHUNK), lambda env: {
        "payload": chunk_response(chunks)})
    broker.register(topics.request_topic(StageName.EMBED), lambda env: {
        "payload": {"status": "success", "document_id": "d", "model": "m", "dim": 1024,
                    "vectors": [], "payloads": [], "warnings": []}})
    hybrid = HybridTransport(http_t, MqTransport(broker, topics=topics))

    pipeline = IngestPipeline(hybrid)
    result = await pipeline.run_file(
        filename="a.pdf", file_type="pdf", content=b"x", options=IngestOptions(document_id="d")
    )
    check("hybrid 模式端到端 status=success", result.status == "success", result.status)
    check("hybrid 模式切片数=1", result.chunks_total == 1, str(result.chunks_total))
    check("hybrid 模式下游三步都经 MQ",
          [p[0] for p in broker.published] == ["ingest.filter.request",
                                               "ingest.chunk.request",
                                               "ingest.embed.request"],
          str([p[0] for p in broker.published]))

    await hybrid.aclose()
    await client.aclose()


# --------------------------------------------------------------------------- #
def main() -> int:
    print("=" * 72)
    print("orchestrator selfcheck（离线，无 fastapi/redis 依赖）")
    print("=" * 72)
    for title, coro in [
        ("1. 端到端编排（全链路成功）", test_full_chain()),
        ("2. 必需失败阶段（ocr/vlm）", test_required_warning_fails()),
        ("3. 空输入 / 过滤后为空", test_empty_paths()),
        ("3b. 解析响应缺 document_id 的回填", test_parse_without_document_id()),
        ("3c. 统一切片口径（所有元素标注 pre_chunked）", test_unify_parser_chunking()),
        ("4. 阶段开关与错误策略", test_switches_and_errors()),
        ("5. HTTPTransport（httpx.MockTransport）", test_http_transport()),
        ("6. MqTransport（InMemoryBroker）", test_mq_transport()),
        ("7. HybridTransport（解析走 HTTP，其余走 MQ）", test_hybrid_transport()),
        ("8. hybrid 模式端到端编排", test_hybrid_pipeline()),
    ]:
        print(f"\n{title}")
        asyncio.run(coro)

    print("\n" + "=" * 72)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        for name in FAILED:
            print(f"  FAILED: {name}")
    print("=" * 72)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
