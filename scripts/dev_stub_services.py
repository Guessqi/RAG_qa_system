"""四个阶段的桩服务（stdlib http.server），用于在没有重依赖时联调编排器。

两种用法：

1) 只起服务（在默认端口上，供手工 curl / 联调）::

       $env:PYTHONPATH='...\\packages\\ingest_contracts\\src;...\\services\\orchestrator'
       & 'D:\\CompilePackage\\conda\\python.exe' scripts\\dev_stub_services.py --serve

2) 真机冒烟：起 4 个桩服务（端口由操作系统分配，避免占用冲突），
   用真实 HTTP 把编排器跑通，然后关闭并打印结果::

       & 'D:\\CompilePackage\\conda\\python.exe' scripts\\dev_stub_services.py --smoke

桩服务只实现契约的最小语义，用来验证"接线"是否正确（URL、multipart、JSON、
状态码、字段名），**不实现真实算法**。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ingest_contracts import IngestOptions, StageName, counts_by_type
from app.pipeline import IngestPipeline, PipelineSettings
from app.transport import HTTPTransport
from ingest_contracts import Endpoint

DIM = 1024


def _fake_vector(text: str, dim: int = DIM) -> list[float]:
    """由文本派生确定性伪向量（仅联调用）。"""
    out: list[float] = []
    counter = 0
    while len(out) < dim:
        digest = hashlib.sha256(f"{text}|{counter}".encode("utf-8")).digest()
        out.extend(b / 255.0 for b in digest)
        counter += 1
    vector = out[:dim]
    norm = sum(v * v for v in vector) ** 0.5 or 1.0
    return [v / norm for v in vector]


class _Base(BaseHTTPRequestHandler):
    stage: str = "unknown"
    protocol_version = "HTTP/1.1"

    # 静音访问日志，避免干扰冒烟输出
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _send(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self) -> None:  # noqa: N802
        if self.path.endswith("/health"):
            self._send(200, {"status": "ok", "stage": self.stage, "stub": True})
            return
        self._send(404, {"status": "failed", "message": f"未知路径 {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        raw = self._read_body()
        if self.stage == StageName.PARSE.value:
            body = self._handle_parse(raw)
        else:
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                self._send(400, {"status": "failed", "message": "请求体不是合法 JSON"})
                return
            handler = {
                StageName.FILTER.value: self._handle_filter,
                StageName.CHUNK.value: self._handle_chunk,
                StageName.EMBED.value: self._handle_embed,
            }[self.stage]
            body = handler(payload)
        self._send(200, body)

    # ---- 各阶段桩逻辑 ------------------------------------------------- #
    def _handle_parse(self, raw: bytes) -> dict[str, Any]:
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return {"status": "failed", "message": "解析阶段必须是 multipart/form-data"}
        # 从 multipart 里抠出 filename，验证接线（不做完整解析）
        filename = "unknown"
        marker = b'filename="'
        if marker in raw:
            start = raw.index(marker) + len(marker)
            end = raw.index(b'"', start)
            filename = raw[start:end].decode("utf-8", "replace")
        doc_id = "unknown"
        for token in (b"\r\n\r\ndoc-",):
            if token in raw:
                seg = raw.split(token, 1)[1]
                doc_id = "doc-" + seg.split(b"\r\n", 1)[0].decode("utf-8", "replace")
                break

        elements = [
            {
                "doc_id": doc_id,
                "element_id": "0",
                "parent_id": None,
                "type": "NarrativeText",
                "content_type": "text",
                "text": "这是第一段正文，用于联调。",
                "metadata": {"page": 1, "parser_engine": "stub"},
            },
            {
                "doc_id": doc_id,
                "element_id": "1",
                "parent_id": None,
                "type": "Table",
                "content_type": "table",
                "text": "<table><thead><tr><th>名称</th></tr></thead>"
                        "<tbody><tr><td>甲</td></tr></tbody></table>",
                "metadata": {"page": 1, "table_text": "名称: 甲"},
            },
        ]
        return {
            "status": "success",
            "filename": filename,
            "file_type": "stub",
            "elements_count": len(elements),
            "elements": elements,
            "warnings": [],
        }

    def _handle_filter(self, payload: dict[str, Any]) -> dict[str, Any]:
        dropped = 0
        kept = []
        for item in payload.get("elements", []):
            text = (item.get("text") or "").strip()
            if not text:
                dropped += 1
                continue
            item = dict(item)
            item["text"] = " ".join(text.split())
            kept.append(item)
        return {
            "status": "success",
            "document_id": payload.get("document_id"),
            "elements": kept,
            "stats": {
                "input_elements": len(payload.get("elements", [])),
                "output_elements": len(kept),
                "dropped_empty": dropped,
                "cleaned": len(kept),
                "truncated": 0,
                "rejected": 0,
            },
            "warnings": [],
        }

    def _handle_chunk(self, payload: dict[str, Any]) -> dict[str, Any]:
        collection_of = {
            "text": "reemoon_ai_text",
            "code": "reemoon_ai_code",
            "table": "reemoon_ai_table",
            "image": "reemoon_ai_image",
        }
        chunks: list[dict[str, Any]] = []
        stats: dict[str, int] = {}
        for item in payload.get("elements", []):
            etype = item.get("content_type") or "text"
            collection = collection_of.get(etype, "reemoon_ai_text")
            text = item.get("text") or ""
            chunk_id = hashlib.sha256(
                f"{payload.get('document_id')}|{etype}|{text}|0".encode("utf-8")
            ).hexdigest()[:32]
            milvus_id = int.from_bytes(
                hashlib.sha256(chunk_id.encode("utf-8")).digest()[:8], "big", signed=True
            ) % (2**63)
            chunks.append(
                {
                    "chunk_id": chunk_id,
                    "milvus_id": milvus_id,
                    "collection": collection,
                    "element_type": etype,
                    "chunk_index": int(item.get("element_id") or len(chunks)),
                    "text": text,
                    "dense_text": (item.get("metadata") or {}).get("table_text") or text,
                    "metadata": {"chunk_index": int(item.get("element_id") or 0)},
                }
            )
            stats[collection] = stats.get(collection, 0) + 1
        return {
            "status": "success",
            "document_id": payload.get("document_id"),
            "chunks": chunks,
            "collection_stats": stats,
            "element_type_counts": {},
            "partition_name": payload.get("business_domain_code"),
            "chunk_index_mode": payload.get("chunk_index_mode", "parser_element_id"),
            "warnings": [],
        }

    def _handle_embed(self, payload: dict[str, Any]) -> dict[str, Any]:
        model = payload.get("model") or "bge-m3:latest"
        vectors = []
        payloads = []
        for item in payload.get("inputs", []):
            vector = _fake_vector(item.get("dense_text") or "")
            vectors.append({"chunk_id": item["chunk_id"], "vector": vector, "dim": DIM})
            payloads.append(
                {
                    "id": 0,  # 真实实现里由 milvus_id 填充；桩里不关心
                    "vector": vector,
                    "text": item.get("dense_text") or "",
                    "chunk_id": item["chunk_id"],
                }
            )
        return {
            "status": "success",
            "document_id": payload.get("document_id"),
            "model": model,
            "dim": DIM,
            "vectors": vectors,
            "payloads": payloads,
            "warnings": [],
        }


def make_handler(stage: StageName) -> type[_Base]:
    return type(f"Stub_{stage.value}", (_Base,), {"stage": stage.value})


def start_stub_servers(host: str = "127.0.0.1") -> dict[StageName, tuple[ThreadingHTTPServer, int]]:
    """在 127.0.0.1 上给每个阶段起一个桩服务，端口由 OS 分配。"""
    servers: dict[StageName, tuple[ThreadingHTTPServer, int]] = {}
    for stage in StageName:
        server = ThreadingHTTPServer((host, 0), make_handler(stage))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers[stage] = (server, port)
    return servers


def build_endpoints_from(servers: dict[StageName, tuple[ThreadingHTTPServer, int]]) -> dict[StageName, Endpoint]:
    endpoints: dict[StageName, Endpoint] = {}
    for stage, (_server, port) in servers.items():
        # 桩服务用本项目约定路径（含解析阶段，桩实现了 /api/v1/extractor 之外的任意 POST）
        endpoints[stage] = Endpoint(
            stage=stage,
            url=f"http://127.0.0.1:{port}",
            path="/api/v1/extractor" if stage is StageName.PARSE else None,
            timeout_seconds=60.0,
        )
    return endpoints


async def run_smoke() -> int:
    servers = start_stub_servers()
    endpoints = build_endpoints_from(servers)
    print("桩服务端口：", {k.value: v[1] for k, v in servers.items()})

    transport = HTTPTransport(endpoints)
    pipeline = IngestPipeline(transport, PipelineSettings())
    result = await pipeline.run_file(
        filename="联调样例.pdf",
        file_type="pdf",
        content=b"%PDF-1.4 stub content\n%%EOF",
        options=IngestOptions(
            document_id="doc-smoke-1",
            file_name="联调样例.pdf",
            business_domain_code="domain-smoke",
            kb_code="kb-smoke",
            level=2,
        ),
    )
    await transport.aclose()

    print("\n--- 编排结果 ---")
    print("status          :", result.status)
    print("trace_id        :", result.trace_id)
    print("解析元素数      :", len(result.parse.elements) if result.parse else 0)
    print("过滤后元素数    :", len(result.filter.elements) if result.filter else 0)
    print("切片数          :", result.chunks_total)
    print("collection_stats:", result.collection_stats)
    print("向量数          :", len(result.embed.vectors) if result.embed else 0)
    print("载荷数          :", len(result.embed.payloads) if result.embed else 0)
    print("阶段耗时(ms)    :", result.stage_timings_ms)
    print("各次调用计数    :", transport.call_counts)

    checks = [
        ("status=success", result.status == "success"),
        ("解析产出 2 个元素", result.parse is not None and len(result.parse.elements) == 2),
        ("切片数=2", result.chunks_total == 2),
        ("两个 collection 都被命中", len(result.collection_stats) == 2),
        ("向量数=切片数", result.embed is not None and len(result.embed.vectors) == result.chunks_total),
        ("向量维度=1024", result.embed is not None and result.embed.dim == 1024),
        ("载荷里不含 sparse_vector",
         all("sparse_vector" not in p for p in (result.embed.payloads if result.embed else []))),
        ("四阶段各调用一次",
         transport.call_counts == {"parse": 1, "filter": 1, "chunk": 1, "embed": 1}),
    ]
    print("\n--- 断言 ---")
    failed = 0
    for name, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            failed += 1

    for server, _port in servers.values():
        server.shutdown()
        server.server_close()

    print(f"\n真机冒烟：通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


def serve_forever(host: str, ports: dict[StageName, int]) -> int:
    servers = []
    for stage, port in ports.items():
        server = ThreadingHTTPServer((host, port), make_handler(stage))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        print(f"  {stage.value:<7} http://{host}:{port}  "
              f"({stage.path if stage is not StageName.PARSE else '/api/v1/extractor'})")
    print("\n桩服务已启动，Ctrl+C 退出。")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="摄入链路四阶段桩服务")
    parser.add_argument("--smoke", action="store_true", help="起桩并用真实 HTTP 跑通编排器")
    parser.add_argument("--serve", action="store_true", help="在默认端口起桩服务")
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    if args.smoke:
        return asyncio.run(run_smoke())
    if args.serve:
        from ingest_contracts import DEFAULT_PORTS

        return serve_forever(args.host, dict(DEFAULT_PORTS))
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
