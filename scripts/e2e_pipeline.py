"""全链路对拍：编排器 → 四个**真实**服务（经真实 HTTP socket）。

与 ``dev_stub_services.py --smoke`` 的区别：那个用的是假业务逻辑，
这个通过 ``serve_stage.py`` 调用各服务**真实的** ``run_filter`` / ``run_chunk`` /
``run_embed``，只有解析阶段是忠实桩（真实解析服务需要 py3.14 + unstructured
全家桶 + 远程 OCR/VLM，本机不可得）。

先按 README 的说明起四个进程，然后运行本脚本::

    $env:PYTHONPATH="$root\\packages\\ingest_contracts\\src;$root\\services\\orchestrator"
    & 'D:\\CompilePackage\\conda\\python.exe' scripts\\e2e_pipeline.py
"""

from __future__ import annotations

import asyncio
import os
import sys

from ingest_contracts import Endpoint, IngestOptions, StageName
from app.pipeline import IngestPipeline, PipelineSettings
from app.transport import HTTPTransport

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


def endpoints_from_env() -> dict[StageName, Endpoint]:
    def url(stage: StageName, env: str, default: str) -> str:
        return (os.getenv(env) or default).strip()

    return {
        StageName.PARSE: Endpoint(
            stage=StageName.PARSE,
            url=url(StageName.PARSE, "E2E_PARSE_URL", "http://127.0.0.1:18998"),
            path="/api/v1/extractor",
            timeout_seconds=60.0,
        ),
        StageName.FILTER: Endpoint(
            stage=StageName.FILTER,
            url=url(StageName.FILTER, "E2E_FILTER_URL", "http://127.0.0.1:18002"),
            timeout_seconds=60.0,
        ),
        StageName.CHUNK: Endpoint(
            stage=StageName.CHUNK,
            url=url(StageName.CHUNK, "E2E_CHUNK_URL", "http://127.0.0.1:18003"),
            timeout_seconds=60.0,
        ),
        StageName.EMBED: Endpoint(
            stage=StageName.EMBED,
            url=url(StageName.EMBED, "E2E_EMBED_URL", "http://127.0.0.1:18004"),
            timeout_seconds=120.0,
        ),
    }


async def main() -> int:
    print("=" * 72)
    print("全链路对拍（四个真实服务 + 真实 HTTP socket）")
    print("=" * 72)
    endpoints = endpoints_from_env()
    for stage, ep in endpoints.items():
        print(f"  {stage.value:<7} {ep.url}{ep.request_path()}")
    print()

    transport = HTTPTransport(endpoints, max_attempts=2, retry_backoff_seconds=0.2)
    pipeline = IngestPipeline(transport, PipelineSettings())

    document_id = "doc-e2e-1"
    ingest_options = IngestOptions(
        document_id=document_id,
        file_name="stub.pdf",
        business_domain_code="domain-e2e",
        kb_code="kb-e2e",
        level=3,
        disabled=1,
        is_deleted=0,
    )

    # ---- 预热一次：每个服务进程只处理一个请求，首个请求会带上模块导入 /
    #      正则编译 / 内部缓存冷启动的开销（实测 3ms → 190ms 的差距）。
    #      丢弃这次结果，让后面报出的 stage_timings_ms 是稳态值。 ----
    print("预热一次（丢弃结果，让耗时统计反映稳态）...")
    await pipeline.run_file(
        filename="warmup.pdf",
        file_type="pdf",
        content=b"%PDF-1.4 warmup\n%%EOF",
        options=IngestOptions(document_id="doc-e2e-warmup", file_name="warmup.pdf"),
    )
    print("预热完成。\n")

    result = await pipeline.run_file(
        filename="stub.pdf",
        file_type="pdf",
        content=b"%PDF-1.4 e2e\n%%EOF",
        options=ingest_options,
    )
    await transport.aclose()

    print("--- 编排结果 ---")
    print("status           :", result.status)
    print("解析元素数       :", len(result.parse.elements) if result.parse else 0)
    print("过滤后元素数     :", len(result.filter.elements) if result.filter else 0)
    print("parsed doc_id    :", result.parse.document_id if result.parse else None)
    print("切片数           :", result.chunks_total)
    print("collection_stats :", result.collection_stats)
    print("向量数           :", len(result.embed.vectors) if result.embed else 0)
    print("载荷数           :", len(result.embed.payloads) if result.embed else 0)
    print("阶段耗时(ms)     :", result.stage_timings_ms)
    print("调用计数         :", transport.call_counts)
    print()

    # ---------------- 断言 ---------------- #
    print("--- 断言 ---")
    check("全链路 status=success", result.status == "success", result.status)
    check(
        "四阶段各被调用 2 次（预热 1 次 + 正式 1 次）",
        transport.call_counts == {"parse": 2, "filter": 2, "chunk": 2, "embed": 2},
        str(transport.call_counts),
    )

    # 解析
    elements = result.parse.elements if result.parse else []
    check("解析产出 4 个元素", len(elements) == 4, str(len(elements)))
    check(
        "解析响应缺 document_id 时被编排器回填",
        result.parse is not None and result.parse.document_id == document_id,
        str(result.parse.document_id if result.parse else None),
    )
    check(
        "element_id 保持 0..3 连续（硬闸门要求）",
        [e.element_id for e in elements] == ["0", "1", "2", "3"],
        str([e.element_id for e in elements]),
    )

    # 过滤（真实 run_filter）
    filtered = result.filter.elements if result.filter else []
    check("过滤服务返回 4 个元素（无空元素）", len(filtered) == 4, str(len(filtered)))
    check(
        "过滤服务补了 dense 前缀（embedding_metadata）",
        all("embedding_metadata" in e.metadata for e in filtered),
        str([ "embedding_metadata" in e.metadata for e in filtered ]),
    )

    # 切片（真实 run_chunk）
    chunks = result.chunk.chunks if result.chunk else []
    check("切片数 >= 4（每类元素至少 1 块）", len(chunks) >= 4, str(len(chunks)))
    check(
        "四个 collection 都被命中",
        set(result.collection_stats) == {
            "reemoon_ai_text",
            "reemoon_ai_code",
            "reemoon_ai_table",
            "reemoon_ai_image",
        },
        str(sorted(result.collection_stats)),
    )
    check("partition_name = 业务领域 code", result.chunk.partition_name == "domain-e2e",
          str(result.chunk.partition_name if result.chunk else None))

    code_chunks = [c for c in chunks if c.element_type == "code"]
    check(
        "code 切片保留缩进（pre_chunked 不被清洗）",
        bool(code_chunks) and "    return    a + b" in code_chunks[0].text,
        repr(code_chunks[0].text[:40]) if code_chunks else "无 code 切片",
    )

    table_chunks = [c for c in chunks if c.element_type == "table"]
    check(
        "table 切片的 text 是 HTML",
        bool(table_chunks) and "<table" in table_chunks[0].text.lower(),
        (table_chunks[0].text[:40] if table_chunks else "无 table 切片"),
    )
    check(
        "table 切片的 dense_text 不含 HTML",
        bool(table_chunks) and "<table" not in table_chunks[0].dense_text.lower(),
        repr(table_chunks[0].dense_text[:40]) if table_chunks else "",
    )

    image_chunks = [c for c in chunks if c.element_type == "image"]
    check("image 一图一向量（1 个切片）", len(image_chunks) == 1, str(len(image_chunks)))

    check(
        "chunk_index 在 parser_element_id 模式下唯一且覆盖 0..n-1",
        sorted(c.chunk_index for c in chunks) == list(range(len(chunks))),
        str(sorted(c.chunk_index for c in chunks)),
    )

    # 向量化（真实 run_embed）
    embed = result.embed
    check("向量数 == 载荷数 == 切片数",
          embed is not None and len(embed.vectors) == len(embed.payloads) == len(chunks),
          f"vectors={len(embed.vectors) if embed else 0} payloads={len(embed.payloads) if embed else 0} chunks={len(chunks)}")
    check("向量维度 = 1024", embed is not None and embed.dim == 1024, str(embed.dim if embed else None))
    check(
        "载荷里不含 sparse_vector",
        embed is not None and all("sparse_vector" not in p for p in embed.payloads),
    )
    check(
        "载荷 id 与切片的 milvus_id 一一对应",
        embed is not None
        and {p.get("chunk_id") for p in embed.payloads} == {c.chunk_id for c in chunks},
    )
    by_chunk = {p.get("chunk_id"): p for p in (embed.payloads if embed else [])}
    if table_chunks:
        tp = by_chunk.get(table_chunks[0].chunk_id) or {}
        check(
            "载荷的 text 用 Chunk.text（HTML），未被 dense_text 顶替",
            "<table" in str(tp.get("text", "")).lower(),
            str(tp.get("text", ""))[:40],
        )
    check(
        "载荷 level/kb_code 取自切片请求",
        embed is not None
        and all(p.get("level") == 3 and p.get("kb_code") == "kb-e2e" for p in embed.payloads),
        str({(p.get("level"), p.get("kb_code")) for p in (embed.payloads if embed else [])}),
    )
    check(
        "载荷 created_at 形如 YYYY-MM-DD HH:MM:SS",
        embed is not None
        and all(len(str(p.get("created_at", ""))) == 19 for p in embed.payloads),
    )

    print()
    print("=" * 72)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for name in FAILED:
        print(f"  FAILED: {name}")
    print("=" * 72)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
