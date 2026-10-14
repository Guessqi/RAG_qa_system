"""共享契约的自检（不依赖 pytest）。

运行：
    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src'
    & 'D:\\CompilePackage\\conda\\python.exe' tests\\test_contracts.py
"""

from __future__ import annotations

import sys

from ingest_contracts import (
    ALL_COLLECTIONS,
    DEFAULT_PORTS,
    ELEMENT_TYPE_TO_COLLECTION,
    Element,
    EmbedRequest,
    MqEnvelope,
    MqTopics,
    ParseResult,
    StageName,
    TransportError,
    counts_by_type,
)

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name} {detail}")


def main() -> int:
    print("=" * 72)
    print("ingest-contracts selfcheck")
    print("=" * 72)

    # ---- collection 映射与既有实现一致 ---------------------------------- #
    check(
        "collection 映射与原 milvus_schema 一致",
        ELEMENT_TYPE_TO_COLLECTION
        == {
            "text": "reemoon_ai_text",
            "code": "reemoon_ai_code",
            "table": "reemoon_ai_table",
            "image": "reemoon_ai_image",
        },
        str(ELEMENT_TYPE_TO_COLLECTION),
    )
    check("ALL_COLLECTIONS 4 个", len(ALL_COLLECTIONS) == 4, str(ALL_COLLECTIONS))

    # ---- content_type -> element_type 映射 ------------------------------- #
    e_table = Element(element_id="0", content_type="table", text="<table></table>")
    e_image = Element(element_id="1", content_type="image", text="x")
    e_code = Element(element_id="2", content_type="code", text="x")
    check("table → reemoon_ai_table", e_table.element_type() == "table" and e_table.collection() == "reemoon_ai_table")
    check("image → reemoon_ai_image", e_image.collection() == "reemoon_ai_image")
    check("code → reemoon_ai_code", e_code.collection() == "reemoon_ai_code")
    check("统计按 element_type", counts_by_type([e_table, e_image, e_code]) == {"table": 1, "image": 1, "code": 1})

    # ---- Element 容忍额外键（与既有解析服务互通） ------------------------ #
    raw = {
        "element_id": "0",
        "content_type": "text",
        "text": "x",
        "type": "NarrativeText",
        "doc_id": None,
        "parent_id": None,
        "metadata": {"page": 1},
        "some_future_field": 42,
    }
    try:
        e = Element.model_validate(raw)
        check("Element 容忍解析器新增字段", e.element_id == "0" and e.metadata["page"] == 1)
    except Exception as exc:  # noqa: BLE001
        check("Element 容忍解析器新增字段", False, repr(exc))

    # ---- ParseResult 容忍 elements_count --------------------------------- #
    body = {
        "status": "success",
        "document_id": "d",
        "file_type": "pdf",
        "filename": "a.pdf",
        "elements_count": 1,
        "elements": [raw],
        "warnings": [],
    }
    try:
        pr = ParseResult.model_validate(body)
        check("ParseResult 容忍 elements_count", len(pr.elements) == 1)
        check("无必需失败时 required_failures 为空", pr.required_failures() == [])
    except Exception as exc:  # noqa: BLE001
        check("ParseResult 容忍 elements_count", False, repr(exc))

    pr2 = ParseResult.model_validate(
        {
            "document_id": "d",
            "file_type": "pdf",
            "elements": [],
            "warnings": [
                {"stage": "ocr", "message": "x"},
                {"stage": "filter", "message": "y"},
            ],
        }
    )
    check(
        "只有 ocr/vlm/upload/figure 算必需失败",
        [w.stage for w in pr2.required_failures()] == ["ocr"],
        str([w.stage for w in pr2.required_failures()]),
    )

    # ---- 请求模型严格性 -------------------------------------------------- #
    strict_failed = False
    try:
        EmbedRequest(document_id="d", inputs=[], unknown_field=1)  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001
        strict_failed = True
    check("请求模型拒绝未知字段(extra=forbid)", strict_failed)

    # ---- 传输层 ---------------------------------------------------------- #
    check(
        "默认端口：parse 沿用 9998，其余 10002-10004",
        DEFAULT_PORTS[StageName.PARSE] == 9998
        and DEFAULT_PORTS[StageName.FILTER] == 10002
        and DEFAULT_PORTS[StageName.CHUNK] == 10003
        and DEFAULT_PORTS[StageName.EMBED] == 10004,
        str({k.value: v for k, v in DEFAULT_PORTS.items()}),
    )
    check("StageName.path 形如 /v1/xxx", all(s.path == f"/v1/{s.value}" for s in StageName))

    topics = MqTopics()
    check("MQ topic 命名", topics.request_topic(StageName.CHUNK) == "ingest.chunk.request"
          and topics.reply_topic(StageName.CHUNK) == "ingest.chunk.reply")

    env = MqEnvelope(stage=StageName.PARSE, payload={"a": 1})
    check("MQ 信封自动带 message_id/trace_id", bool(env.message_id) and bool(env.trace_id))
    check("MQ 信封默认 attempt=1, max_attempts=3", env.attempt == 1 and env.max_attempts == 3)

    err = TransportError(StageName.FILTER, "boom", retryable=True)
    check("TransportError 消息带阶段前缀", str(err).startswith("[filter]"))
    check("TransportError 暴露 retryable", err.retryable and err.stage == StageName.FILTER)

    print()
    print("=" * 72)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for name in FAILED:
        print(f"  FAILED: {name}")
    print("=" * 72)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
