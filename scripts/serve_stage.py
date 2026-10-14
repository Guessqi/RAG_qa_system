"""用 stdlib http.server 把某个服务的**真实 domain 实现**暴露成 HTTP 端点。

存在的理由：本机装不上 fastapi，但四个服务的 domain 层都是纯 Python。
这个壳子只负责 HTTP 编解码，业务逻辑一律调用各服务真实的
``run_filter`` / ``run_chunk`` / ``run_embed``，因此可以用来做**真实的全链路对拍**。

用法（每个阶段一个进程，PYTHONPATH 只放该服务自己的根目录，避免 ``app`` 包名冲突）::

    # 过滤
    $env:PYTHONPATH="$contracts;$root\\services\\filter-service"
    python scripts\\serve_stage.py --stage filter --port 18002

    # 二次切片
    $env:PYTHONPATH="$contracts;$root\\services\\chunk-service"
    python scripts\\serve_stage.py --stage chunk --port 18003

    # 向量化（离线桩后端）
    $env:PYTHONPATH="$contracts;$root\\services\\embed-service"
    $env:INGEST_EMBED_BACKEND='stub'
    python scripts\\serve_stage.py --stage embed --port 18004

    # 解析（真实解析服务需要 py3.14 + unstructured 全家桶 + 远程 OCR/VLM，
    #       本机不可得，因此这里用**忠实桩**：输出结构与解析服务一致）
    python scripts\\serve_stage.py --stage parse-stub --port 18998
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# --------------------------------------------------------------------------- #
# 各阶段的真实实现（延迟导入，避免未用到的服务被加载）
# --------------------------------------------------------------------------- #
def _dispatch_filter(payload: dict[str, Any]) -> dict[str, Any]:
    from ingest_contracts import FilterRequest  # noqa: PLC0415
    from app.domain.service import run_filter  # noqa: PLC0415

    result = run_filter(FilterRequest.model_validate(payload))
    return result.model_dump(mode="json")


def _dispatch_chunk(payload: dict[str, Any]) -> dict[str, Any]:
    from ingest_contracts import ChunkRequest  # noqa: PLC0415
    from app.domain.service import run_chunk  # noqa: PLC0415

    result = run_chunk(ChunkRequest.model_validate(payload))
    return result.model_dump(mode="json")


def _dispatch_embed(payload: dict[str, Any]) -> dict[str, Any]:
    import os  # noqa: PLC0415

    from ingest_contracts import EmbedRequest  # noqa: PLC0415
    from app.domain.backends import DeterministicStubBackend, OllamaHttpBackend  # noqa: PLC0415
    from app.domain.service import run_embed  # noqa: PLC0415

    request = EmbedRequest.model_validate(payload)
    backend_name = (os.getenv("INGEST_EMBED_BACKEND") or "stub").strip().lower()
    if backend_name == "ollama":
        backend = OllamaHttpBackend.from_env()
    else:
        backend = DeterministicStubBackend()
    result = run_embed(request, backend=backend)
    return result.model_dump(mode="json")


# --------------------------------------------------------------------------- #
# 解析桩：结构与真实解析服务（POST /api/v1/extractor 的响应）一致
# --------------------------------------------------------------------------- #
TABLE_HTML = (
    "<table><thead><tr><th>名称</th><th>数量</th></tr></thead>"
    "<tbody><tr><td>甲</td><td>1</td></tr>"
    "<tr><td>乙</td><td>2</td></tr></tbody></table>"
)


def _parse_stub_elements(document_id: str) -> list[dict[str, Any]]:
    """构造能覆盖切片决策树各分支的元素（element_id 必须 0..n-1 连续）。"""

    # 注意长度：解析侧切片硬上限是 600 **字符**，而主服务 SentenceSplitter 的
    # chunk_size 是 512 **token**（中文约 1 字符 = 1 token）。因此桩必须产出
    # ≤512 字符的正文，否则会被二次切开 → 两个节点继承同一 element_id →
    # 触发 chunk-service 的「全局序号重复」硬闸门，整篇失败（见 docs/04 第 7.5 节）。
    long_text = "这是一段用于验证二次切片的中文正文，长度刻意控制在 token 预算内。" * 10
    return [
        {
            "doc_id": document_id,
            "element_id": "0",
            "parent_id": None,
            "type": "NarrativeText",
            "content_type": "text",
            "text": long_text,
            "metadata": {"page": 1, "source": "stub.pdf", "parser_engine": "stub"},
        },
        {
            "doc_id": document_id,
            "element_id": "1",
            "parent_id": None,
            "type": "Table",
            "content_type": "table",
            "text": TABLE_HTML,
            "metadata": {
                "page": 2,
                "source": "stub.pdf",
                "table_text": "名称 | 数量\n甲 | 1\n乙 | 2",
                "table_header_text": "名称 | 数量",
            },
        },
        {
            "doc_id": document_id,
            "element_id": "2",
            "parent_id": None,
            "type": "Image",
            "content_type": "image",
            "text": "【视觉模型识别】一张组织结构图，包含三个部门。",
            "metadata": {
                "page": 3,
                "source": "stub.pdf",
                "image_origin": "pdf_figure",
                "caption": "图 1 组织结构",
            },
        },
        {
            "doc_id": document_id,
            "element_id": "3",
            "parent_id": None,
            "type": "CodeSnippet",
            "content_type": "code",
            "text": "def add(a, b):\n    return    a + b",
            # 解析侧已切好的代码块：主/切片侧必须不清洗（护缩进）
            "metadata": {"page": 4, "source": "stub.pdf", "pre_chunked": True},
        },
    ]


def _dispatch_parse_stub(payload: dict[str, Any]) -> dict[str, Any]:
    elements = _parse_stub_elements(payload.get("document_id") or "")
    counts: dict[str, int] = {}
    for item in elements:
        counts[item["content_type"]] = counts.get(item["content_type"], 0) + 1
    return {
        "status": "success",
        # 真实解析服务的响应里**没有** document_id（由编排器回填）
        "filename": "stub.pdf",
        "file_type": "pdf",
        "elements_count": len(elements),
        "elements": elements,
        "warnings": [],
        "element_type_counts": counts,
    }


DISPATCH = {
    "filter": _dispatch_filter,
    "chunk": _dispatch_chunk,
    "embed": _dispatch_embed,
    "parse-stub": _dispatch_parse_stub,
}


def _parse_stub_from_multipart(raw: bytes, content_type: str) -> dict[str, Any]:
    """解析阶段收的是 multipart，不能按 JSON 解。

    只从表单里抠出 ``document_id``/``file_type``，其余交给 ``_dispatch_parse_stub``。
    """
    if "multipart/form-data" not in (content_type or ""):
        return {"status": "failed", "message": "解析阶段必须是 multipart/form-data"}

    def field(name: str) -> str:
        marker = f'name="{name}"'.encode()
        if marker not in raw:
            return ""
        tail = raw.split(marker, 1)[1]
        if b"\r\n\r\n" not in tail:
            return ""
        value = tail.split(b"\r\n\r\n", 1)[1]
        return value.split(b"\r\n", 1)[0].decode("utf-8", "replace")

    payload = {
        "document_id": field("document_id"),
        "file_type": field("file_type"),
    }
    body = _dispatch_parse_stub(payload)
    # 回填真实服务会返回的 filename（从 multipart 的 filename= 抠）
    marker = b'filename="'
    if marker in raw:
        start = raw.index(marker) + len(marker)
        body["filename"] = raw[start:raw.index(b'"', start)].decode("utf-8", "replace")
    return body


def make_handler(stage: str) -> type[BaseHTTPRequestHandler]:
    dispatch = DISPATCH[stage]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.endswith("/health"):
                self._send(200, {"status": "ok", "service": f"{stage}-service", "real_domain": True})
                return
            self._send(404, {"status": "failed", "message": f"未知路径 {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""

            # 解析阶段是 multipart，不能按 JSON 解
            if stage == "parse-stub":
                try:
                    body = _parse_stub_from_multipart(raw, self.headers.get("Content-Type", ""))
                except Exception as exc:  # noqa: BLE001
                    self._send(200, {"status": "failed", "message": f"{type(exc).__name__}: {exc}"})
                    return
                self._send(200 if body.get("status") == "success" else 400, body)
                return

            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                self._send(400, {"status": "failed", "message": "请求体不是合法 JSON"})
                return
            try:
                body = dispatch(payload)
            except Exception as exc:  # noqa: BLE001 - 统一成契约里的失败响应
                import traceback

                traceback.print_exc()
                self._send(
                    200,
                    {
                        "status": "failed",
                        "message": f"{type(exc).__name__}: {exc}",
                    },
                )
                return
            self._send(200, body)

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="把某个服务的真实 domain 实现暴露成 HTTP")
    parser.add_argument("--stage", required=True, choices=sorted(DISPATCH))
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.stage))
    try:
        import os as _os

        pid = _os.getpid()
    except Exception:  # noqa: BLE001
        pid = -1
    print(f"[{args.stage}] pid={pid} listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
