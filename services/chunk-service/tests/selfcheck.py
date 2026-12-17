"""chunk-service 离线自检（不需要 fastapi / llama_index / pymilvus）。

运行方式::

    $env:PYTHONPATH='<repo-root>\\packages\\ingest_contracts\\src;<repo-root>\\services\\chunk-service'
    & 'python' -m tests.selfcheck

覆盖两大块：

1. **行为自检**（硬编码期望值 + 分支决策树 + 两道硬闸门 + 三处硬校验），
   不依赖原仓库，任何环境都必须全绿。
2. **参考实现对照**（可选）：若 ``<reference-repo>`` 可读，则用
   ``ast`` 抽取原文件里的**原始函数体**、用 stub 顶掉 llama_index 后**真的执行原实现**，
   再与移植版逐值比对（identity / table_splitter / text_cleaner / ingest_file 片段 /
   整个 ``_process_single_collection``）。原仓库不可读时这一块打印 SKIP，不算失败。

**不修改** ``<reference-repo>`` 下任何文件（只读）。
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from ingest_contracts import ChunkRequest, Element

from app.domain.identity import (
    INT64_MAX,
    assign_chunk_ids,
    content_hash,
    make_chunk_id,
    milvus_pk,
)
from app.domain.metadata import (
    LLM_METADATA_WHITELIST,
    _RESERVED_MILVUS_FIELDS,
    _as_int,
    _document_to_dict,
    _resolve_source_chunk_index,
    splitter_metadata_str,
)
from app.domain.service import (
    ChunkError,
    _build_table_nodes,
    _build_text_code_nodes,
    _dense_text_for,
    _is_pre_chunked_doc,
    _normalize_elements,
    _process_single_collection,
    _split_docs_by_pre_chunked,
    run_chunk,
)
from app.domain.splitters import (
    FallbackSentenceSplitter,
    PassthroughSplitter,
    TextCleaner,
    TextNode,
    TextTruncator,
    approximate_token_size,
    get_sentence_splitter,
    llama_index_available,
    llama_index_probed,
)
from app.domain.table_splitter import TableRowSplitter
from app.settings import ChunkSettings

PROJECT_ROOT = Path(__file__).resolve().parents[3]
REFERENCE_REPO = Path(
    os.getenv("INGEST_REFERENCE_REPO") or PROJECT_ROOT / ".references" / "reemoon-ai-develop"
)
REF_ROOT = REFERENCE_REPO / "reemoon-ai-sys"
REF_INGEST = REF_ROOT / "app" / "ai" / "ingest"

PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []
SKIPPED: list[tuple[str, str]] = []


# --------------------------------------------------------------------------- #
# 基础设施
# --------------------------------------------------------------------------- #
def _run(name: str, fn: Any) -> None:
    try:
        fn()
    except AssertionError as exc:
        FAILED.append((name, f"AssertionError: {exc}"))
        print(f"FAIL  {name}: {exc}")
    except Exception as exc:  # noqa: BLE001
        FAILED.append((name, f"{type(exc).__name__}: {exc}"))
        print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
        traceback.print_exc()
    else:
        PASSED.append(name)
        print(f"PASS  {name}")


def _skip(name: str, reason: str) -> None:
    SKIPPED.append((name, reason))
    print(f"SKIP  {name}: {reason}")


def _eq(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"{label}\n  actual  ={actual!r}\n  expected={expected!r}")


def _raises(exc_type: type, fn: Any, label: str) -> BaseException:
    try:
        fn()
    except exc_type as exc:
        return exc
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(
            f"{label}: 期望 {exc_type.__name__}，实际 {type(exc).__name__}: {exc}"
        ) from exc
    raise AssertionError(f"{label}: 期望 {exc_type.__name__}，但没有抛错")


def _text_element(
    element_id: str,
    text: str,
    *,
    content_type: str = "text",
    metadata: dict[str, Any] | None = None,
    **extra: Any,
) -> Element:
    meta = dict(metadata or {})
    meta.setdefault("element_id", element_id)
    return Element(
        element_id=element_id,
        content_type=content_type,  # type: ignore[arg-type]
        text=text,
        metadata=meta,
        **extra,
    )


def _request(elements: list[Element], **kwargs: Any) -> ChunkRequest:
    payload: dict[str, Any] = {
        "document_id": "doc-1",
        "file_name": "a.md",
        "elements": elements,
    }
    payload.update(kwargs)
    return ChunkRequest(**payload)


TABLE_HTML = (
    "<table><thead><tr><th>col1</th><th>col2</th></tr></thead><tbody>"
    + "".join(
        f"<tr><td>r{i}c1</td><td>r{i}c2</td></tr>" for i in range(6)
    )
    + "</tbody></table>"
)
TABLE_PLAIN = "col1 | col2\n" + "\n".join(f"r{i}c1 | r{i}c2" for i in range(6))

# 用于"table 旧链路"：必须 > table_ingest_max_chars(>=1200) 才会被 TableRowSplitter 切开
BIG_TABLE_HTML = (
    "<table><thead><tr><th>col1</th><th>col2</th></tr></thead><tbody>"
    + "".join(
        f"<tr><td>row{i:02d}c1</td><td>row{i:02d}c2</td></tr>" for i in range(40)
    )
    + "</tbody></table>"
)
BIG_TABLE_PLAIN = "col1 | col2\n" + "\n".join(
    f"row{i:02d}c1 | row{i:02d}c2" for i in range(40)
)


# =========================================================================== #
# 1. chunk_id / milvus_pk：硬编码期望值（由原实现算出，见 README）
# =========================================================================== #
def test_identity_hardcoded() -> None:
    _eq(INT64_MAX, 9223372036854775807, "INT64_MAX")
    _eq(
        content_hash("hello world"),
        "2aae6c35c94fcfb415dbe95f408b9ce91ee846ed",
        "content_hash",
    )
    _eq(
        make_chunk_id("doc-1", "text", "hello world", 0),
        "33acd84832614229274cd7a89a443735",
        "make_chunk_id occurrence=0",
    )
    _eq(
        make_chunk_id("doc-1", "text", "hello world", 1),
        "efc29d67ddb7533daa4492a8e68e4ea8",
        "make_chunk_id occurrence=1",
    )
    _eq(
        make_chunk_id("doc-1", "code", "    return x\n", 0),
        "5cb81ed01f5c64510a7916bac73c51bc",
        "make_chunk_id code（缩进参与 hash）",
    )
    _eq(
        make_chunk_id("doc-1", "table", "<table>x</table>", 0),
        "0903023b4096b420cb973b54e3adf015",
        "make_chunk_id table（HTML 参与 hash）",
    )
    _eq(milvus_pk("deadbeef" * 4), 2722075922106645927, "milvus_pk 硬编码值")


def test_identity_occurrence_and_range() -> None:
    slices = [
        {"element_type": "text", "content": "aaa"},
        {"element_type": "text", "content": "bbb"},
        {"element_type": "text", "content": "aaa"},
        {"element_type": "code", "content": "aaa"},
        {"element_type": "text", "content": "aaa"},
    ]
    ids = assign_chunk_ids("doc-1", slices)
    _eq(
        ids,
        [
            "e508a727ae88305e9eb9ba5988fc12ff",
            "8c9bbeba630928e8ad9e9599cbe8f724",
            "af3158fe38a5f7f7406d2e652e39f30b",
            "78c220520789c3c9621acc2e1706b9c4",
            "d63b91aa654893e4d80df341db455ee5",
        ],
        "assign_chunk_ids 硬编码期望值",
    )
    # 同 element_type + 同内容 → occurrence 0/1/2 递增
    _eq(ids[0], make_chunk_id("doc-1", "text", "aaa", 0), "第 1 个 aaa → occurrence 0")
    _eq(ids[2], make_chunk_id("doc-1", "text", "aaa", 1), "第 2 个 aaa → occurrence 1")
    _eq(ids[4], make_chunk_id("doc-1", "text", "aaa", 2), "第 3 个 aaa → occurrence 2")
    # element_type 参与分组：code/aaa 的 occurrence 从 0 重新开始
    _eq(ids[3], make_chunk_id("doc-1", "code", "aaa", 0), "code 独立计数")
    # 不同内容不共享 occurrence
    _eq(ids[1], make_chunk_id("doc-1", "text", "bbb", 0), "bbb 独立计数")
    _eq(len(set(ids)), 5, "5 个切片 chunk_id 互不相同")

    # milvus_pk 确定性 + 落在 [0, 2**63)
    for chunk_id in ids:
        first = milvus_pk(chunk_id)
        _eq(milvus_pk(chunk_id), first, "milvus_pk 确定性")
        if not 0 <= first < 2 ** 63:
            raise AssertionError(f"milvus_pk 越界: {first}")
        _eq(isinstance(first, int), True, "milvus_pk 必须是 int")
    # 大端有符号解码 + 取模：手工复算一遍
    import hashlib

    digest = hashlib.sha256(ids[0].encode("utf-8")).digest()
    manual = int.from_bytes(digest[:8], byteorder="big", signed=True) % (2 ** 63)
    _eq(milvus_pk(ids[0]), manual, "milvus_pk 手工复算")


def test_identity_matches_reference() -> None:
    ref = _load_reference_identity()
    cases = [
        ("doc-1", "text", "hello world", 0),
        ("doc-1", "text", "hello world", 1),
        ("doc-1", "code", "    return x\n", 0),
        ("doc-1", "table", "<table><tr><td>1</td></tr></table>", 3),
        ("", "text", "", 0),
        ("doc-中文", "image", "图片 OCR 文本", 7),
        ("doc-1", "text", "a" * 5000, 12),
    ]
    for document_id, element_type, content, occurrence in cases:
        _eq(
            content_hash(content),
            ref.content_hash(content),
            f"content_hash({content[:12]!r})",
        )
        _eq(
            make_chunk_id(document_id, element_type, content, occurrence),
            ref.make_chunk_id(document_id, element_type, content, occurrence),
            f"make_chunk_id({document_id!r},{element_type},{occurrence})",
        )
    for chunk_id in [c[2] for c in cases] + ["", "0" * 32, "f" * 32]:
        _eq(milvus_pk(chunk_id), ref.milvus_pk(chunk_id), f"milvus_pk({chunk_id[:10]!r})")
    slices = [
        {"element_type": "text", "content": "aaa"},
        {"element_type": "text", "content": "aaa"},
        {"element_type": "code", "content": "aaa"},
        {"element_type": "image", "content": "aaa"},
        {"element_type": "text", "content": "bbb"},
    ]
    _eq(
        assign_chunk_ids("doc-x", slices),
        ref.assign_chunk_ids("doc-x", slices),
        "assign_chunk_ids 与参考实现一致",
    )
    _eq(INT64_MAX, ref.INT64_MAX, "INT64_MAX 与参考实现一致")


# =========================================================================== #
# 2. pre_chunked 分支
# =========================================================================== #
def test_pre_chunked_text_no_splitter() -> None:
    body = "alpha" + "\n\n\n\n" + ("word " * 800)
    text = body.strip()
    element = _text_element("0", text, metadata={"pre_chunked": True})
    result = run_chunk(_request([element]))
    _eq(len(result.chunks), 1, "pre_chunked=True 的 text 必须只有 1 个切片")
    chunk = result.chunks[0]
    if not chunk.text.startswith("alpha\n\nword"):
        raise AssertionError(
            f"清洗未生效（\\n{{3,}} 应收敛为 \\n\\n）: {chunk.text[:40]!r}"
        )
    _eq(len(chunk.text), 1200, "TextTruncator 静默截断到 1200")

    # 同一份文本，pre_chunked=False 时必须走 SentenceSplitter 并被切成多块。
    # 注意：只能在 legacy 模式下验证 —— parser_element_id 模式下 chunk_index 来自
    # element_id，一个元素被切成 N 块必然产生重复序号并被闸门拒绝（单体同样如此）。
    element2 = _text_element("0", text, metadata={"pre_chunked": False})
    result2 = run_chunk(_request([element2], chunk_index_mode="legacy"))
    if len(result2.chunks) <= 1:
        raise AssertionError(
            f"pre_chunked=False 时应二次切片，实际 {len(result2.chunks)} 块"
        )


def test_pre_chunked_code_no_cleaning() -> None:
    code = "def f():\n    return 1\n"
    element = _text_element(
        "0", code, content_type="code", metadata={"pre_chunked": True}
    )
    result = run_chunk(_request([element]))
    _eq(len(result.chunks), 1, "pre_chunked=True 的 code 只有 1 个切片")
    chunk = result.chunks[0]
    _eq(chunk.element_type, "code", "element_type")
    if "    return" not in chunk.text:
        raise AssertionError(f"code 缩进被破坏: {chunk.text!r}")
    # 反差：若真的清洗过，缩进会被折叠成 1 个空格
    cleaned = TextCleaner()._clean_text(code)
    if "    return" in cleaned:
        raise AssertionError("TextCleaner 竟然保留了 4 空格缩进，测试前提不成立")
    _eq(cleaned, "def f():\n return 1", "TextCleaner 会把缩进折叠成 1 个空格")


# =========================================================================== #
# 3. 两道硬闸门
# =========================================================================== #
def test_gate_duplicate_chunk_index() -> None:
    elements = [
        _text_element("0", "内容 A"),
        _text_element("0", "内容 B"),
    ]
    exc = _raises(ChunkError, lambda: run_chunk(_request(elements)), "重复 chunk_index")
    if "重复" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")


def test_gate_missing_and_extra_chunk_index() -> None:
    # 缺号：0,2 → missing {1}, extra {2}
    exc = _raises(
        ChunkError,
        lambda: run_chunk(
            _request([_text_element("0", "A"), _text_element("2", "C")])
        ),
        "chunk_index 缺号",
    )
    if "不连续" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")

    # 多号：0,1,5 → extra {5}
    exc2 = _raises(
        ChunkError,
        lambda: run_chunk(
            _request(
                [
                    _text_element("0", "A"),
                    _text_element("1", "B"),
                    _text_element("5", "F"),
                ]
            )
        ),
        "chunk_index 多号",
    )
    if "extra=[5]" not in str(exc2):
        raise AssertionError(f"报错文案不对: {exc2}")

    # 覆盖 0..n-1 时正常通过
    ok = run_chunk(
        _request(
            [
                _text_element("0", "A"),
                _text_element("1", "B"),
                _text_element("2", "C"),
            ]
        )
    )
    _eq([c.chunk_index for c in ok.chunks], [0, 1, 2], "连续覆盖应通过")


def test_gate_element_id_validation() -> None:
    # 缺失 element_id
    element = Element(element_id="", content_type="text", text="x", metadata={})
    exc = _raises(
        ValueError,
        lambda: run_chunk(_request([element])),
        "metadata 缺 element_id",
    )
    if "解析元素序号非法" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")
    # 负数
    exc2 = _raises(
        ValueError,
        lambda: run_chunk(_request([_text_element("-1", "x")])),
        "element_id 为负",
    )
    if "不能为负数" not in str(exc2):
        raise AssertionError(f"报错文案不对: {exc2}")
    # 非法
    exc3 = _raises(
        ValueError,
        lambda: run_chunk(_request([_text_element("abc", "x")])),
        "element_id 非法",
    )
    if "缺少合法的解析侧 element_id" not in str(exc3):
        raise AssertionError(f"报错文案不对: {exc3}")


def test_legacy_mode_uses_enumeration_index() -> None:
    elements = [
        _text_element("5", "t1"),
        _text_element("9", "c1", content_type="code"),
        _text_element("7", "t2"),
    ]
    result = run_chunk(_request(elements, chunk_index_mode="legacy"))
    # 不排序：按 collection 处理顺序（text 先出现），每 collection 内用遍历序号
    _eq(
        [(c.element_type, c.chunk_index) for c in result.chunks],
        [("text", 0), ("text", 1), ("code", 0)],
        "legacy 模式 chunk_index = 遍历序号，且不全局排序",
    )
    _eq(
        set(result.collection_stats),
        {"reemoon_ai_text", "reemoon_ai_code"},
        "legacy 模式 collection_stats",
    )


# =========================================================================== #
# 4. table
# =========================================================================== #
def test_table_new_pipeline_ok() -> None:
    element = _text_element(
        "0",
        TABLE_HTML,
        content_type="table",
        metadata={"table_text": TABLE_PLAIN},
    )
    result = run_chunk(_request([element]))
    _eq(len(result.chunks), 1, "table 新链路不二次切分")
    chunk = result.chunks[0]
    _eq(chunk.text, TABLE_HTML, "table 的 text 是 HTML")
    _eq(chunk.dense_text, TABLE_PLAIN, "table 的 dense_text 是 table_text")
    _eq(chunk.collection, "reemoon_ai_table", "table collection")
    _eq(chunk.element_type, "table", "table element_type")
    if "table_text" in chunk.metadata:
        raise AssertionError("table_text 是 _RESERVED_MILVUS_FIELDS，不应落 metadata")
    if "embedding_metadata" in chunk.metadata:
        raise AssertionError("embedding_metadata 是 ingest-only 字段，不应落 metadata")


def test_table_hard_checks() -> None:
    # 校验 1a：空 text（完整链路上会被 _normalize_elements 提前丢弃，故直接打内部函数）
    empty_node = TextNode(text="", metadata={"element_id": "0", "table_text": "x"})
    exc = _raises(ChunkError, lambda: _build_table_nodes([empty_node]), "空 text")
    if "table 切片内容为空" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")

    # 校验 1b：text 不含 <table（走完整链路）
    exc2 = _raises(
        ChunkError,
        lambda: run_chunk(
            _request(
                [
                    _text_element(
                        "0",
                        "这其实不是表格",
                        content_type="table",
                        metadata={"table_text": "x"},
                    )
                ]
            )
        ),
        "text 不含 <table",
    )
    if "不是 HTML 表格" not in str(exc2):
        raise AssertionError(f"报错文案不对: {exc2}")

    # 校验 2a：table_text 缺失
    exc3 = _raises(
        ChunkError,
        lambda: run_chunk(
            _request([_text_element("0", TABLE_HTML, content_type="table")])
        ),
        "table_text 缺失",
    )
    if "缺少非空 table_text" not in str(exc3):
        raise AssertionError(f"报错文案不对: {exc3}")

    # 校验 2b：table_text 类型非法
    exc4 = _raises(
        ChunkError,
        lambda: run_chunk(
            _request(
                [
                    _text_element(
                        "0",
                        TABLE_HTML,
                        content_type="table",
                        metadata={"table_text": 123},
                    )
                ]
            )
        ),
        "table_text 非 str",
    )
    if "table_text 类型非法" not in str(exc4):
        raise AssertionError(f"报错文案不对: {exc4}")

    # 校验 2c：table_text 含表格标签
    exc5 = _raises(
        ChunkError,
        lambda: run_chunk(
            _request(
                [
                    _text_element(
                        "0",
                        TABLE_HTML,
                        content_type="table",
                        metadata={"table_text": "<td>col1</td>"},
                    )
                ]
            )
        ),
        "table_text 含标签",
    )
    if "仍含表格 HTML 标签" not in str(exc5):
        raise AssertionError(f"报错文案不对: {exc5}")

    # 校验 3：节点守恒（一 doc 一 node），直接打内部函数恒成立
    node = TextNode(text=TABLE_HTML, metadata={"element_id": "0", "table_text": "x"})
    _eq(len(_build_table_nodes([node])), 1, "一 doc 一 node")


def test_table_legacy_path() -> None:
    # parser_element_id + 新链路关闭 → 直接抛错（禁止二次切表导致 element_id 重号）
    exc = _raises(
        ChunkError,
        lambda: run_chunk(
            _request(
                [
                    _text_element(
                        "0",
                        TABLE_HTML,
                        content_type="table",
                        metadata={"table_text": TABLE_PLAIN},
                    )
                ],
                table_ingest_new_pipeline=False,
            )
        ),
        "table 旧链路 + parser_element_id",
    )
    if "禁止在入库侧二次切表格" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")

    # legacy 模式 + 新链路关闭 → 走 TableRowSplitter 旧链路
    # （table_ingest_max_chars 有 >=1200 的下界保护，所以用 1200 + 更大的表）
    result = run_chunk(
        _request(
            [
                _text_element(
                    "0",
                    BIG_TABLE_HTML,
                    content_type="table",
                    metadata={"table_text": BIG_TABLE_PLAIN},
                )
            ],
            chunk_index_mode="legacy",
            table_ingest_new_pipeline=False,
            table_ingest_max_chars=1200,
        )
    )
    if len(result.chunks) < 2:
        raise AssertionError(
            f"旧链路应按行切成多块，实际 {len(result.chunks)} 块"
        )
    for index, chunk in enumerate(result.chunks):
        _eq(chunk.chunk_index, index, f"旧链路 chunk_index={index}")
        if "<th>col1</th>" not in chunk.text:
            raise AssertionError(f"分片 {index} 缺表头: {chunk.text[:60]!r}")
        if len(chunk.text) > 1200:
            raise AssertionError(f"分片 {index} 超过 table_ingest_max_chars: {len(chunk.text)}")
        _eq(chunk.element_type, "table", "旧链路 element_type")
        # table_text 是保留字段，不落 metadata map；dense_text 仍取它（见 README 差异表）
        if "table_text" in chunk.metadata:
            raise AssertionError("table_text 不应落 Chunk.metadata")
        _eq(chunk.dense_text, BIG_TABLE_PLAIN, "旧链路 dense_text 仍用 table_text")


def test_table_ingest_max_chars_lower_bound() -> None:
    """补回单体 pydantic ``ge=1200`` 的保护（settings/config.py:279-283）。"""
    element = _text_element(
        "0", TABLE_HTML, content_type="table", metadata={"table_text": TABLE_PLAIN}
    )
    for bad in (0, -1, 1199):
        exc = _raises(
            ValueError,
            lambda bad=bad: run_chunk(
                _request([element], table_ingest_max_chars=bad)
            ),
            f"table_ingest_max_chars={bad}",
        )
        if "table_ingest_max_chars 必须 >= 1200" not in str(exc):
            raise AssertionError(f"报错文案不对: {exc}")
    # 边界值 1200 放行
    ok = run_chunk(_request([element], table_ingest_max_chars=1200))
    _eq(len(ok.chunks), 1, "1200 是允许的下界")


def test_table_row_splitter() -> None:
    html = TABLE_HTML
    splitter = TableRowSplitter(max_chars=120)
    fragments = splitter.split_text(html)
    if len(fragments) < 2:
        raise AssertionError(f"应切成多片，实际 {len(fragments)}")
    for index, fragment in enumerate(fragments):
        if not fragment.startswith("<table>"):
            raise AssertionError(f"分片 {index} 不是合法 <table>: {fragment[:40]!r}")
        if "<thead><tr><th>col1</th>" not in fragment:
            raise AssertionError(f"分片 {index} 缺表头: {fragment[:80]!r}")
        if "<tbody>" not in fragment or "</tbody></table>" not in fragment:
            raise AssertionError(f"分片 {index} 缺 tbody: {fragment[:80]!r}")

    # 长度未超限 → 原样 1 片
    _eq(splitter.split_text("<table><tr><td>1</td></tr></table>"),
        ["<table><tr><td>1</td></tr></table>"], "未超限原样返回")

    # 缺表头 → 抛错
    no_header = "<table>" + "<tr><td>x</td><td>y</td></tr>" * 12 + "</table>"
    exc = _raises(
        ValueError,
        lambda: TableRowSplitter(max_chars=120, first_row_as_header=False).split_text(
            no_header
        ),
        "识别不出表头",
    )
    if "无法从表格 HTML" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")

    # 拆不出行 → 抛错（repeat_header=False 才不会先撞表头校验）
    exc2 = _raises(
        ValueError,
        lambda: TableRowSplitter(
            max_chars=50, repeat_header=False, first_row_as_header=False
        ).split_text("<table>" + "x" * 200 + "</table>"),
        "拆不出行",
    )
    if "无法按行切分" not in str(exc2):
        raise AssertionError(f"报错文案不对: {exc2}")

    # 单行超长 → 仍产出一个超限分片，由 TextTruncator(fail_on_truncate=True) 兜住
    huge_row = "<tr><td>" + "z" * 300 + "</td></tr>"
    long_html = "<table><thead><tr><th>h</th></tr></thead><tbody>" + huge_row + "</tbody></table>"
    fragments2 = TableRowSplitter(max_chars=100).split_text(long_html)
    _eq(len(fragments2), 1, "单行超长只产出 1 片")
    if len(fragments2[0]) <= 100:
        raise AssertionError("单行超长分片应超过 max_chars（交由截断器拒绝）")
    exc3 = _raises(
        ValueError,
        lambda: TextTruncator(max_text_length=100, fail_on_truncate=True)(
            [TextNode(text=fragments2[0])]
        ),
        "单行超长被截断器拒绝",
    )
    if "已拒绝静默截断" not in str(exc3):
        raise AssertionError(f"报错文案不对: {exc3}")

    # first_row_as_header 把首行 td→th
    excel_like = "<table>" + "<tr><td>r0</td><td>r0b</td></tr>" * 10 + "</table>"
    fragments3 = TableRowSplitter(max_chars=100).split_text(excel_like)
    if "<th>r0</th>" not in fragments3[0]:
        raise AssertionError(f"首行未转成表头: {fragments3[0][:80]!r}")


# =========================================================================== #
# 5. image / 分流 / metadata
# =========================================================================== #
def test_image_one_vector_per_element() -> None:
    element = _text_element(
        "0", "一张图的 OCR + VLM 描述", content_type="image"
    )
    result = run_chunk(_request([element]))
    _eq(len(result.chunks), 1, "一图一 chunk")
    chunk = result.chunks[0]
    _eq(chunk.collection, "reemoon_ai_image", "image collection")
    _eq(chunk.element_type, "image", "image element_type")
    # 非 table 的 dense_text = MetadataMode.EMBED 渲染（见 test_dense_text_embed_render）
    _eq(
        chunk.dense_text,
        "embedding_metadata: element_type: image\n\n一张图的 OCR + VLM 描述",
        "image dense_text = EMBED 渲染（metadata 前缀 + 正文）",
    )

    # legacy 模式：超长图片文本只静默截断，不二次切片
    long_image = _text_element("0", "图" * 2000, content_type="image")
    result2 = run_chunk(_request([long_image], chunk_index_mode="legacy"))
    _eq(len(result2.chunks), 1, "图片不二次切片")
    _eq(len(result2.chunks[0].text), 1200, "图片文本被截断到 1200")

    # parser_element_id 模式：超长图片文本在截断处被拒绝（fail_on_truncate=True）
    exc = _raises(
        ChunkError,
        lambda: run_chunk(_request([_text_element("0", "图" * 2000, content_type="image")])),
        "图片超长 + parser_element_id",
    )
    if "已拒绝静默截断" not in str(exc) or "处理失败" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")


def test_four_collections_split() -> None:
    elements = [
        _text_element("0", "正文"),
        _text_element("1", "print(1)", content_type="code"),
        _text_element(
            "2",
            TABLE_HTML,
            content_type="table",
            metadata={"table_text": TABLE_PLAIN},
        ),
        _text_element("3", "图片描述", content_type="image"),
    ]
    result = run_chunk(_request(elements, business_domain_code="domain-a"))
    _eq(
        result.collection_stats,
        {
            "reemoon_ai_text": 1,
            "reemoon_ai_code": 1,
            "reemoon_ai_table": 1,
            "reemoon_ai_image": 1,
        },
        "4 个 collection 分流",
    )
    _eq(
        result.element_type_counts,
        {"text": 1, "code": 1, "table": 1, "image": 1},
        "element_type_counts",
    )
    _eq([c.chunk_index for c in result.chunks], [0, 1, 2, 3], "chunk_index 升序（parser 模式）")
    _eq([c.element_type for c in result.chunks], ["text", "code", "table", "image"], "element_type 顺序")
    _eq(len(result.chunks), 4, "4 个切片")
    _eq(result.partition_name, "domain-a", "partition_name")
    _eq(result.chunk_index_mode, "parser_element_id", "chunk_index_mode")
    _eq(result.status, "success", "status")


def test_split_by_element_type_false() -> None:
    elements = [
        _text_element("0", "正文"),
        _text_element("1", "print(1)", content_type="code"),
    ]
    result = run_chunk(_request(elements, split_by_element_type=False))
    _eq(list(result.collection_stats), ["reemoon_ai_text"], "全进 text collection")
    _eq([c.element_type for c in result.chunks], ["text", "text"], "element_type 被 coll_type 覆盖为 text")


def test_empty_elements() -> None:
    result = run_chunk(_request([]))
    _eq(result.status, "success", "空元素 status")
    _eq(result.chunks, [], "空元素无切片")
    _eq(result.collection_stats, {}, "空元素 collection_stats")
    # 全空白内容同样被丢弃
    result2 = run_chunk(_request([_text_element("0", "   ")]))
    _eq(result2.chunks, [], "空白元素被丢弃")
    _eq(result2.element_type_counts, {}, "被丢弃的元素不进 element_type_counts")


def test_unknown_chunk_index_mode() -> None:
    request = _request([_text_element("0", "x")])
    request.chunk_index_mode = "bogus"  # type: ignore[assignment]
    exc = _raises(ValueError, lambda: run_chunk(request), "未知 chunk_index_mode")
    if "未知 chunk_index_mode" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")


def test_document_to_dict_mapping() -> None:
    node = TextNode(
        text="<table>...</table>",
        metadata={
            "element_id": "4",
            "document_id": "doc-1",
            "doc_id": "doc-1",
            "chunk_id": "",
            "kb_code": "kb-1",
            "source": "s.pdf",
            "file_name": "a.md",
            "level": 3,
            "effective_level": 2,
            "is_deleted": 1,
            "disabled": 0,
            "parent_id": "p-1",
            "element_type": "table",
            "table_text": "x",
            "embedding_metadata": "y",
            "page": 7,
            "original_type": "Table",
            "none_value": None,
        },
    )
    row = _document_to_dict(node, chunk_index=9, chunk_index_mode="parser_element_id")
    _eq(row["chunk_index"], 4, "parser_element_id 模式取 metadata.element_id")
    _eq(row["doc_id"], "doc-1", "doc_id")
    _eq(row["kb_code"], "kb-1", "kb_code")
    _eq(row["source"], "s.pdf", "source")
    _eq(row["parent_id"], "p-1", "parent_id")
    _eq(row["level"], 3, "level 优先于 effective_level")
    _eq(row["is_deleted"], 1, "is_deleted")
    _eq(row["disabled"], 0, "disabled")
    _eq(row["element_type"], "table", "element_type")
    _eq(row["text"], "<table>...</table>", "text")
    _eq(row["vector"], [], "vector 空（向量化在 embed-service）")
    if "tags" in row:
        raise AssertionError("tags=[] 是空值可选字段，应被剔除（原实现同款逻辑）")
    reserved_sample = (
        "document_id", "file_name", "table_text", "embedding_metadata",
        "level", "effective_level", "is_deleted", "disabled",
        "chunk_index", "element_type", "source", "kb_code",
        "parent_id", "doc_id",
    )
    for reserved in reserved_sample:
        if reserved not in _RESERVED_MILVUS_FIELDS and reserved != "embedding_metadata":
            raise AssertionError(f"{reserved} 应该在 _RESERVED_MILVUS_FIELDS 里")
        if reserved in row["metadata"]:
            raise AssertionError(f"{reserved} 不应出现在 metadata map 里")
    if None in row["metadata"].values():
        raise AssertionError("None 值不应进入 metadata map")
    _eq(row["metadata"]["page"], 7, "page 进 metadata")
    _eq(row["metadata"]["original_type"], "Table", "original_type 进 metadata")
    _eq("none_value" in row["metadata"], False, "None 值被剔除")
    if not isinstance(row["id"], int) or not 0 <= row["id"] < 2 ** 63:
        raise AssertionError(f"id 越界: {row['id']!r}")
    import re as _re

    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", row["created_at"]):
        raise AssertionError(f"created_at 格式不对: {row['created_at']!r}")

    # legacy 模式
    row2 = _document_to_dict(node, chunk_index=9, chunk_index_mode="legacy")
    _eq(row2["chunk_index"], 9, "legacy 模式取遍历序号")
    # 未知模式
    _raises(ValueError, lambda: _document_to_dict(node, chunk_index_mode="x"), "未知模式")

    # 空可选字段剔除：parent_id / tags 为空 → 不下发；
    # metadata 因为有 element_id（非保留字段）而保留
    bare = _document_to_dict(
        TextNode(text="x", metadata={"element_id": "0", "document_id": "d"}),
    )
    for optional in ("parent_id", "tags"):
        if optional in bare:
            raise AssertionError(f"空可选字段 {optional} 不应下发")
    _eq(bare["metadata"], {"element_id": "0"}, "非空 metadata 正常下发")
    # metadata 过滤后为空 → 整个 key 被剔除
    only_reserved = _document_to_dict(
        TextNode(
            text="x",
            metadata={
                "document_id": "d",
                "source": "s",
                "file_name": "f",
                "level": 1,
                "table_text": "t",
                "embedding_metadata": "e",
            },
        ),
        chunk_index=0,
        chunk_index_mode="legacy",
    )
    if "metadata" in only_reserved:
        raise AssertionError("过滤后为空的 metadata 不应下发")


def test_milvus_row_fields_carried_on_chunk() -> None:
    """原 Milvus 行的顶层字段必须由 ``Chunk`` 顶层承载（不能只靠 metadata）。

    这些字段都在 ``_RESERVED_MILVUS_FIELDS`` 里，本来就**不进** metadata JSON，
    所以必须逐字段透传到 ``Chunk``：否则服务边界上会静默丢字段
    （历史症状：载荷里 ``level`` 恒为 1、``kb_code`` 恒为空）。
    """
    element = _text_element(
        "0", "正文内容", metadata={"page": 5, "chapter_title": "第一章"}
    )
    request = _request(
        [element],
        document_id="doc-1",
        file_name="a.md",
        kb_code="kb-x",
        level=3,
        disabled=0,
        is_deleted=1,
    )
    result = run_chunk(request)
    _eq(len(result.chunks), 1, "1 个元素 → 1 个切片")
    chunk = result.chunks[0]

    # ---- 与入参逐字段一致（而不是契约默认值 1/1/0） ----
    _eq(chunk.kb_code, "kb-x", "kb_code 透传（不是 ''）")
    _eq(chunk.level, 3, "level 透传（不是默认 1）")
    _eq(chunk.disabled, 0, "disabled 透传（不是默认 1）")
    _eq(chunk.is_deleted, 1, "is_deleted 透传（不是默认 0）")
    _eq(chunk.doc_id, "doc-1", "doc_id == ChunkRequest.document_id")
    # source 的行内口径：metadata["source"] or metadata["file_name"]（见 _document_to_dict）
    _eq(chunk.source, "a.md", "source == ChunkRequest.file_name（没有 metadata.source 时）")

    import re as _re

    if not chunk.created_at or not _re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", chunk.created_at
    ):
        raise AssertionError(f"created_at 应为 YYYY-MM-DD HH:MM:SS: {chunk.created_at!r}")

    # 行里被 pop 掉的可选字段 → 契约取默认 None
    _eq(chunk.parent_id, None, "没有 parent_id 时取 None")
    _eq(chunk.tags, None, "tags 恒为 [] 会被 pop → None")

    # ---- 保留字段仍然**不**进 metadata JSON ----
    for reserved in (
        "kb_code", "level", "is_deleted", "disabled",
        "source", "doc_id", "parent_id", "tags", "created_at",
        "file_name", "document_id", "element_type", "chunk_index",
        "table_text", "embedding_metadata",
    ):
        if reserved in chunk.metadata:
            raise AssertionError(f"{reserved} 不应出现在 Chunk.metadata 里")
    _eq(chunk.metadata.get("page"), 5, "普通解析器元数据仍在 metadata 里")
    _eq(chunk.metadata.get("chapter_title"), "第一章", "chapter_title 仍在 metadata 里")

    # ---- 服务边界（HTTP 响应体）里也带着这些字段 ----
    dumped = result.model_dump()["chunks"][0]
    for key, expected in (
        ("doc_id", "doc-1"),
        ("source", "a.md"),
        ("kb_code", "kb-x"),
        ("level", 3),
        ("is_deleted", 1),
        ("disabled", 0),
    ):
        _eq(dumped.get(key), expected, f"model_dump()[{key!r}] 透传")
    if not dumped.get("created_at"):
        raise AssertionError("model_dump() 缺 created_at")

    # ---- metadata.source 优先于 file_name（行内口径） ----
    result2 = run_chunk(
        _request(
            [_text_element("0", "x", metadata={"source": "s.pdf"})],
            file_name="a.md",
        )
    )
    _eq(result2.chunks[0].source, "s.pdf", "metadata.source 优先于 file_name")

    # ---- parent_id 从 Element 顶层字段回填（与 element_id 同一套集成适配） ----
    element3 = Element(
        element_id="0",
        content_type="text",
        text="x",
        parent_id="p-1",
        metadata={},
    )
    result3 = run_chunk(_request([element3]))
    _eq(result3.chunks[0].parent_id, "p-1", "Element.parent_id → Chunk.parent_id")
    if "parent_id" in result3.chunks[0].metadata:
        raise AssertionError("parent_id 是保留字段，不应进 metadata")


def test_dense_text_embed_render() -> None:
    """非 table 的 ``dense_text`` 必须等于 ``MetadataMode.EMBED`` 的渲染。

    期望值是**实测**得到的（用原 ``.venv`` 的 llama-index-core，
    见 ``test_llama_index_embed_render_equivalence``）：
    ``f"{EMBED metadata 串}\\n\\n{正文}".strip()``，
    其中 metadata 串 = ``"embedding_metadata: " + build_embedding_metadata(...)``。
    """
    from app.domain.service import _dense_text_for

    # 1) 只有 element_type（最常见）
    _eq(
        _dense_text_for("text", "正文内容", {"element_type": "text", "page": 1}),
        "embedding_metadata: element_type: text\n\n正文内容",
        "text 的 dense_text",
    )
    # 2) 带 chapter_path / caption / table_header_text（whitelist 全参与、顺序固定）
    _eq(
        _dense_text_for(
            "text",
            "正文内容",
            {
                "element_type": "text",
                "chapter_title": "第一章",
                "chapter_path": "A > B",
                "caption": "图 1",
                "page": 9,
            },
        ),
        "embedding_metadata: element_type: text\nchapter_title: 第一章\n"
        "chapter_path: A > B\ncaption: 图 1\n\n正文内容",
        "带章节元数据的 dense_text（whitelist 顺序 = EMBED_METADATA_WHITELIST）",
    )
    # 3) context 优先于顶层键（build_embedding_metadata 的口径）
    _eq(
        _dense_text_for(
            "text",
            "正文",
            {
                "element_type": "text",
                "chapter_title": "顶层",
                "context": {"chapter_title": "上下文里的"},
            },
        ),
        "embedding_metadata: element_type: text\nchapter_title: 上下文里的\n\n正文",
        "context 里的字段优先",
    )
    # 4) 节点上已有 embedding_metadata（_build_documents 生成的）→ 直接用原值
    _eq(
        _dense_text_for(
            "text",
            "正文",
            {"element_type": "text", "embedding_metadata": "element_type: text\npage: 5"},
        ),
        "embedding_metadata: element_type: text\npage: 5\n\n正文",
        "节点上已算好的 embedding_metadata 优先",
    )
    # 5) 前缀为空 → 退化成纯正文（不产出 "\n\n正文"）
    _eq(_dense_text_for("", "正文", {}), "正文", "前缀为空时退化")
    # 6) table 不受影响
    _eq(
        _dense_text_for("table", "<table>x</table>", {"table_text": " x "}),
        "x",
        "table 仍用 table_text.strip()",
    )


def test_llama_index_embed_render_equivalence() -> None:
    """与真 ``TextNode.get_content(MetadataMode.EMBED)`` 逐字节比对。"""
    from llama_index.core import Document
    from llama_index.core.schema import MetadataMode

    from app.domain.metadata import EMBEDDING_METADATA_KEY
    from app.domain.service import _build_documents, _dense_text_for, _normalize_elements

    embed_key = EMBEDDING_METADATA_KEY
    samples = [
        {"page": 1},
        {"page": 2, "chapter_title": "第一章", "chapter_path": "A > B"},
        {"caption": "示意图", "page": 3, "source": "a.pdf"},
        {"section_path": ["一", "二"], "table_header_text": "列1 | 列2"},
        {"context": {"section_path": "X > Y", "caption": "表 2"}},
        {"page": 7, "chapter_title": "T", "chapter_path": "P > Q", "caption": "C",
         "section_path": "S", "table_header_text": "H"},
    ]
    for index, (content_type, extra) in enumerate(
        [(t, s) for t in ("text", "code", "image") for s in samples]
    ):
        element = _text_element("0", "正文内容", content_type=content_type, metadata=dict(extra))
        request = _request(
            [element],
            document_id="doc-1",
            file_name="a.md",
            kb_code="kb-1",
            level=2,
        )
        normalized = _normalize_elements([element])
        doc = _build_documents(
            normalized, request, effective_level=2, effective_kb_code="kb-1"
        )[0]
        meta = dict(doc.metadata)
        mine = _dense_text_for(content_type, doc.text, meta)

        # 用真 llama_index 复刻同一份 metadata 的 EMBED 渲染
        llm_doc = Document(
            text=doc.text,
            metadata=dict(meta),
            excluded_embed_metadata_keys=[k for k in meta if k != embed_key],
            excluded_llm_metadata_keys=[
                k for k in meta if k not in ("element_type", "source", "page")
            ],
        )
        real = llm_doc.get_content(metadata_mode=MetadataMode.EMBED)
        _eq(mine, real, f"dense_text 与真 EMBED 渲染逐字节一致 #{index} ({content_type})")


def test_as_int_and_source_index() -> None:
    _eq(_as_int(None, 1), 1, "_as_int(None)")
    _eq(_as_int("", 1), 1, "_as_int('')")
    _eq(_as_int("abc", 1), 1, "_as_int('abc')")
    _eq(_as_int("7", 1), 7, "_as_int('7')")
    _eq(_as_int(3, 1), 3, "_as_int(3)")
    _eq(_as_int(2.9, 1), 2, "_as_int(2.9)")
    _eq(_resolve_source_chunk_index({"element_id": "12"}), 12, "element_id 数字串")
    _eq(_resolve_source_chunk_index({"element_id": 12}), 12, "element_id int")
    _raises(ValueError, lambda: _resolve_source_chunk_index({}), "缺 element_id")
    _raises(ValueError, lambda: _resolve_source_chunk_index({"element_id": "x"}), "非法 element_id")
    _raises(ValueError, lambda: _resolve_source_chunk_index({"element_id": "-3"}), "负数 element_id")


def test_pre_chunked_helpers() -> None:
    _eq(_is_pre_chunked_doc(TextNode(text="x", metadata={"pre_chunked": True})), True, "bool True")
    _eq(_is_pre_chunked_doc(TextNode(text="x", metadata={"pre_chunked": "yes"})), True, "字符串 yes")
    _eq(_is_pre_chunked_doc(TextNode(text="x", metadata={"pre_chunked": "0"})), False, "字符串 0")
    _eq(_is_pre_chunked_doc(TextNode(text="x", metadata={})), False, "缺字段")
    docs = [
        TextNode(text="a", metadata={"pre_chunked": True}),
        TextNode(text="b", metadata={"pre_chunked": True}),
        TextNode(text="c", metadata={}),
        TextNode(text="d", metadata={"pre_chunked": True}),
    ]
    segments = _split_docs_by_pre_chunked(docs)
    _eq(
        [(flag, [d.text for d in group]) for flag, group in segments],
        [(True, ["a", "b"]), (False, ["c"]), (True, ["d"])],
        "按 pre_chunked 切连续段",
    )


def test_normalize_elements_element_id_injection() -> None:
    # 契约 Element 的 element_id 在顶层，metadata 缺失时应回填
    element = Element(element_id="3", content_type="text", text="x", metadata={})
    normalized = _normalize_elements([element])
    _eq(normalized[0]["metadata"]["element_id"], "3", "顶层 element_id 回填 metadata")
    # metadata 已有值 → 优先 metadata
    element2 = Element(
        element_id="9", content_type="text", text="x", metadata={"element_id": "3"}
    )
    _eq(
        _normalize_elements([element2])[0]["metadata"]["element_id"],
        "3",
        "metadata 里的 element_id 优先",
    )
    # 空内容丢弃 + strip
    element3 = Element(element_id="0", content_type="text", text="  x  ", metadata={})
    _eq(_normalize_elements([element3])[0]["content"], "x", "正文 strip")


# =========================================================================== #
# 6. splitter 降级实现自检
# =========================================================================== #
def test_passthrough_splitter() -> None:
    splitter = get_sentence_splitter(512, 100, backend="fallback")
    _eq(splitter.split_text("hello world"), ["hello world"], "预算内原样返回")
    _eq(splitter.split_text("  hello  "), ["hello"], "postprocess strip")
    _eq(splitter.split_text(""), [""], "空串返回 ['']（与 llama_index 一致）")
    _eq(splitter.split_text("   "), [], "纯空白被丢弃")
    short = "word " * 100  # ≈100 token < 512
    _eq(len(splitter.split_text(short)), 1, "小文本 1 块（最常见路径）")
    long_text = "word " * 800
    chunks = splitter.split_text(long_text)
    if len(chunks) <= 1:
        raise AssertionError("超预算应交给降级 splitter 切开")

    # 直通路径**绝不**调用真正的 splitter（用会抛错的替身证明）
    class _NeverCalledSplitter:
        def split_text(self, text: str) -> list[str]:
            raise AssertionError("预算内不应调用 delegate.split_text")

        def split_text_metadata_aware(self, text: str, metadata_str: str) -> list[str]:
            raise AssertionError("预算内不应调用 delegate.split_text_metadata_aware")

    passthrough = PassthroughSplitter(512, 100, delegate=_NeverCalledSplitter())
    _eq(passthrough.split_text("hello world"), ["hello world"], "预算内不碰 delegate")
    _eq(passthrough.split_text(""), [""], "空串不碰 delegate")
    _raises(
        AssertionError,
        lambda: passthrough.split_text("word " * 800),
        "超预算必须交给 delegate",
    )
    # metadata 预算扣减后不再直通
    _raises(
        AssertionError,
        lambda: PassthroughSplitter(20, 0, delegate=_NeverCalledSplitter())
        .split_text_metadata_aware("abc", "k: " + "a" * 100),
        "metadata 吃掉预算后必须交给 delegate",
    )


def test_fallback_splitter_budget() -> None:
    splitter = FallbackSentenceSplitter(chunk_size=40, chunk_overlap=10)
    text = "sentence one. " * 40
    chunks = splitter.split_text(text)
    if len(chunks) <= 1:
        raise AssertionError(f"应切成多块，实际 {len(chunks)}")
    for index, chunk in enumerate(chunks):
        if approximate_token_size(chunk) > 40:
            raise AssertionError(
                f"第 {index} 块超出预算: {approximate_token_size(chunk)} > 40"
            )
        if chunk not in text:
            raise AssertionError(f"第 {index} 块不是原文子串: {chunk[:40]!r}")
    _eq(chunks[0].startswith("sentence"), True, "首块从头开始")
    if not chunks[-1].rstrip().endswith("one."):
        raise AssertionError("末块应包含原文结尾")

    # 段落优先
    paragraphs = "\n\n\n".join([("p%d " % i) * 20 for i in range(4)])
    chunks2 = FallbackSentenceSplitter(chunk_size=30, chunk_overlap=0).split_text(paragraphs)
    if len(chunks2) < 2:
        raise AssertionError("长段落文本应切成多块")

    # metadata 比预算还长 → 抛错（与 llama_index 同款 ValueError）
    exc = _raises(
        ValueError,
        lambda: FallbackSentenceSplitter(chunk_size=10, chunk_overlap=0)
        .split_text_metadata_aware("x", "k: " + "a" * 200),
        "metadata 超预算",
    )
    if "Metadata length" not in str(exc):
        raise AssertionError(f"报错文案不对: {exc}")

    # overlap 大于 chunk_size → 构造期报错
    _raises(
        ValueError,
        lambda: FallbackSentenceSplitter(chunk_size=10, chunk_overlap=20),
        "overlap > chunk_size",
    )


def test_splitter_backend_selection() -> None:
    fallback = get_sentence_splitter(512, 100, backend="fallback")
    _eq(type(fallback.delegate).__name__, "FallbackSentenceSplitter", "强制降级")
    if llama_index_available():
        auto = get_sentence_splitter(512, 100, backend="auto")
        _eq(type(auto.delegate).__name__, "SentenceSplitter", "有 llama_index 时用原实现")
    else:
        _eq(get_sentence_splitter(512, 100, backend="auto").delegate is not None, True, "auto 降级可用")
        _raises(
            RuntimeError,
            lambda: get_sentence_splitter(512, 100, backend="llama_index"),
            "强制 llama_index 但未安装",
        )


def test_text_cleaner_and_truncator() -> None:
    node = TextNode(text="a\n\n\n\nb    c  ", metadata={})
    TextCleaner()([node])
    _eq(node.text, "a\n\nb c", "TextCleaner 折叠空行与空格")

    code_block = TextNode(text="```\nif x:\n    pass\n```", metadata={})
    TextCleaner()([code_block])
    _eq(code_block.text, "```\nif x:\n    pass\n```", "代码块跳过清洗")

    md_table = TextNode(text="| a |  b |\n| c | d |", metadata={})
    TextCleaner()([md_table])
    # 继承来的怪癖：规则 6 用 " | " 重新拼接（首尾多出空格），规则 7 只 strip 整段，
    # 因此行尾/行首会留下空格。与原实现逐字符一致（参考对照已覆盖）。
    _eq(md_table.text, "| a | b | \n | c | d |", "Markdown 表格单元格收敛空格（含继承的空格怪癖）")

    html_table = TextNode(text="<table>| a |  b |</table>", metadata={})
    TextCleaner()([html_table])
    _eq(html_table.text, "<table>| a | b |</table>", "HTML 表格跳过单元格处理")

    long_node = TextNode(text="x" * 1300, metadata={})
    TextTruncator()([long_node])
    _eq(len(long_node.text), 1200, "默认截断上限 1200")

    fail_node = TextNode(text="x" * 1300, metadata={})
    _raises(
        ValueError,
        lambda: TextTruncator(fail_on_truncate=True)([fail_node]),
        "fail_on_truncate",
    )
    skip_node = TextNode(text="x" * 1300, metadata={"content_type": "table"})
    TextTruncator(fail_on_truncate=True, skip_content_types=["table"])([skip_node])
    _eq(len(skip_node.text), 1300, "skip_content_types 生效")

    limit_node = TextNode(text="x" * 300, metadata={})
    TextTruncator(max_text_length=200)([limit_node])
    _eq(len(limit_node.text), 200, "max_text_length 覆盖默认值")


def test_llama_index_passthrough_equivalence() -> None:
    """装了 llama-index-core 时：**预算内直通路径必须与真实现逐字节一致**。

    超预算的样本会真正切分，此时打印差异（降级实现只保证自己的近似预算，
    不保证与 tiktoken 的 token 边界一致）。
    """
    cases = [
        ("short_cn", "这是一段中文正文，用来验证预算内直通路径。" * 3, 512, 100),
        ("sentences", ("First sentence here. Second follows. " * 8), 512, 100),
        ("short_code", "def f(x):\n    return x + 1\n", 1500, 0),
        ("long_en", ("word " * 900).strip(), 512, 100),
        ("long_cn", "这是一段很长的中文正文，用来触发真正的切分逻辑。" * 60, 512, 100),
    ]
    divergences: list[str] = []
    for name, text, chunk_size, chunk_overlap in cases:
        meta = {
            "element_type": "text",
            "page": 1,
            "embedding_metadata": "element_type: text",
        }
        meta_str = splitter_metadata_str(meta)
        real = get_sentence_splitter(chunk_size, chunk_overlap, backend="llama_index")
        mine = get_sentence_splitter(chunk_size, chunk_overlap, backend="fallback")
        real_chunks = real.split_text_metadata_aware(text, meta_str)
        my_chunks = mine.split_text_metadata_aware(text, meta_str)
        if len(real_chunks) == 1:
            _eq(
                my_chunks,
                real_chunks,
                f"{name}: 预算内直通必须与 llama_index 逐字节一致",
            )
        else:
            divergences.append(
                f"{name}: llama={len(real_chunks)} 块(长度{[len(c) for c in real_chunks][:6]}) "
                f"vs 降级={len(my_chunks)} 块(长度{[len(c) for c in my_chunks][:6]})"
            )
    if divergences:
        print("      · 已量化差异（真正切分时才出现，生产必须装 llama-index-core）：")
        for line in divergences:
            print(f"        - {line}")


def test_llama_index_budget_probe() -> None:
    """用真 tiktoken 度量降级实现的预算偏差（只断言 ASCII 场景不越界）。"""
    from llama_index.core.utils import get_tokenizer

    tokenizer = get_tokenizer()
    meta_str = "embedding_metadata: element_type: text"
    chunk_size = 512
    budget = chunk_size - len(tokenizer(meta_str))
    samples = {
        "ascii_prose": ("word " * 900).strip(),
        "cjk": "这是一段很长的中文正文，用来触发真正的切分逻辑。" * 60,
        "whitespace": ("x  " * 800),
    }
    for name, text in samples.items():
        chunks = FallbackSentenceSplitter(chunk_size, 100).split_text_metadata_aware(
            text, meta_str
        )
        real_sizes = [len(tokenizer(chunk)) for chunk in chunks]
        approx_sizes = [approximate_token_size(chunk) for chunk in chunks]
        print(
            f"      · {name:11s} 真token={real_sizes[:6]} 近似={approx_sizes[:6]} "
            f"预算={budget}"
        )
        if name == "ascii_prose":
            if any(size > budget for size in real_sizes):
                raise AssertionError(
                    f"ASCII 场景竟然越过真 token 预算: {real_sizes} > {budget}"
                )
        if name != "ascii_prose" and any(size > budget for size in real_sizes):
            print(
                f"        ⚠ {name} 越过真 token 预算（近似口径低估），"
                "属已知限制，见 README「SentenceSplitter」一节"
            )


def test_llama_index_metadata_budget_equivalence() -> None:
    """切分预算用的 metadata 串必须与 llama_index 自己渲染的完全一致。

    只有这条成立，"用真 SentenceSplitter 时逐字节等价"的结论才成立
    （预算 = chunk_size - len(tokenizer(metadata_str))）。
    """
    from llama_index.core import Document
    from llama_index.core.schema import MetadataMode

    embed_key = "embedding_metadata"
    cases = [
        {"element_type": "text", "page": 1},
        {"element_type": "table", "chapter_title": "第一章", "page": 3, "source": "a.md"},
        {"element_type": "code", "section_path": ["A", "B"], "page": 2},
        {"element_type": "text", "context": {"section_path": "A > B"}, "page": 5},
        {"element_type": "text", embed_key: "element_type: text\npage: 9"},
    ]
    for meta in cases:
        excluded_embed = [k for k in meta if k != embed_key]
        excluded_llm = [k for k in meta if k not in LLM_METADATA_WHITELIST]
        doc = Document(
            text="x",
            metadata=dict(meta),
            excluded_embed_metadata_keys=excluded_embed,
            excluded_llm_metadata_keys=excluded_llm,
        )
        embed_str = doc.get_metadata_str(mode=MetadataMode.EMBED)
        llm_str = doc.get_metadata_str(mode=MetadataMode.LLM)
        real = embed_str if len(embed_str) > len(llm_str) else llm_str
        _eq(
            splitter_metadata_str(meta),
            real,
            f"splitter_metadata_str({sorted(meta)}) 必须与 llama_index 一致",
        )


# =========================================================================== #
# 7. HTTP 层保护性导入
# =========================================================================== #
def test_http_layer_protective_import() -> None:
    from app import main as main_module

    health = main_module.health_payload()
    _eq(health["status"], "ok", "health status")
    _eq(health["service"], "chunk-service", "health service")
    _eq("POST /v1/chunk" in health["endpoints"], True, "health endpoints")
    if not main_module.FASTAPI_AVAILABLE:
        _raises(RuntimeError, main_module.build_app, "缺 fastapi 时 build_app")
        if main_module.app is not None:
            raise AssertionError("缺 fastapi 时 app 应为 None")


# =========================================================================== #
# 参考实现对照（可选）
# =========================================================================== #
def _load_reference_identity() -> Any:
    path = REF_INGEST / "chunk_identity.py"
    spec = importlib.util.spec_from_file_location("ref_chunk_identity", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _exec_without_imports(path: Path, ns: dict[str, Any]) -> dict[str, Any]:
    """执行原文件，但丢掉所有 import（依赖由 ns 提供）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    tree.body = [
        node
        for node in tree.body
        if not isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    ast.fix_missing_locations(tree)
    exec(compile(tree, str(path), "exec"), ns)  # noqa: S102 - 只读参考，受控执行
    return ns


def _extract_fragments(
    path: Path,
    func_names: set[str],
    assign_names: set[str],
    ns: dict[str, Any],
) -> dict[str, Any]:
    """抽取原文件里的指定函数/赋值语句并执行。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in func_names:
            body.append(node)
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(name in assign_names for name in targets):
                body.append(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in assign_names:
                body.append(node)
    module = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), "exec"), ns)  # noqa: S102
    return ns


class _NoopLog:
    def info(self, *args: Any, **kwargs: Any) -> None: ...
    def warning(self, *args: Any, **kwargs: Any) -> None: ...
    def error(self, *args: Any, **kwargs: Any) -> None: ...
    def debug(self, *args: Any, **kwargs: Any) -> None: ...


class _FakeNode:
    """同时满足原实现（from_dict/to_dict/get_content/set_content）与移植版。"""

    def __init__(
        self,
        text: str = "",
        metadata: dict[str, Any] | None = None,
        embedding: Any = None,
        id_: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.text = text
        self.metadata = dict(metadata or {})
        self.embedding = embedding
        self.id_ = id_

    def get_content(self, *args: Any, **kwargs: Any) -> str:
        return self.text

    def set_content(self, value: str) -> None:
        self.text = value

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "metadata": dict(self.metadata)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "_FakeNode":
        return cls(text=data.get("text", ""), metadata=data.get("metadata") or {})


class _FakeIngestionPipeline:
    """等价于 vector_store/docstore 均为 None 的 IngestionPipeline.run()。"""

    def __init__(
        self,
        transformations: Any = None,
        documents: Any = None,
        vector_store: Any = None,
        **kwargs: Any,
    ) -> None:
        self.transformations = list(transformations or [])
        self.documents = list(documents or [])
        self.vector_store = vector_store

    def run(self, **kwargs: Any) -> list[Any]:
        nodes: list[Any] = list(self.documents)
        for transform in self.transformations:
            nodes = list(transform(nodes))
        return nodes


class _FakeSentenceSplitter:
    """只用于验证分支结构：原实现里它做真正的切分，这里原样透传。"""

    def __init__(self, chunk_size: Any = None, chunk_overlap: Any = None, **kwargs: Any) -> None:
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def __call__(self, nodes: Any, **kwargs: Any) -> list[Any]:
        return list(nodes)


class _FakeOllamaEmbedding:
    """记录 dense 输入；原实现用它做向量化。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.dense_inputs: list[str] = []

    def get_text_embedding(self, text: str) -> list[float]:
        self.dense_inputs.append(text)
        return [0.0, 0.0]

    def __call__(self, nodes: Any, **kwargs: Any) -> list[Any]:
        for node in nodes:
            node.embedding = [0.0, 0.0]
        return list(nodes)


class _FakeMilvusClient:
    pass


@contextlib.contextmanager
def _quiet_stderr() -> Any:
    """原实现失败路径里有 ``traceback.print_exc()``，比对时静音掉。"""
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        yield buffer


class _StubTransformComponent:
    """llama_index ``TransformComponent`` 的替身：允许按关键字构造（pydantic 字段）。"""

    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


def _reference_text_cleaner() -> dict[str, Any]:
    ns: dict[str, Any] = {
        "re": __import__("re"),
        "ClassVar": __import__("typing").ClassVar,
        "List": __import__("typing").List,
        "Optional": __import__("typing").Optional,
        "TransformComponent": _StubTransformComponent,
        "Field": lambda default=None, default_factory=None, **kwargs: (
            default_factory() if default_factory is not None else default
        ),
        "log": _NoopLog(),
    }
    return _exec_without_imports(REF_INGEST / "text_cleaner.py", ns)


def _reference_table_splitter() -> dict[str, Any]:
    ns: dict[str, Any] = {
        "re": __import__("re"),
        "List": __import__("typing").List,
        "Tuple": __import__("typing").Tuple,
        "BaseNode": type("BaseNode", (), {}),
        "TransformComponent": _StubTransformComponent,
    }
    return _exec_without_imports(REF_INGEST / "table_splitter.py", ns)


def _reference_ingest_fragments() -> dict[str, Any]:
    constants_spec = importlib.util.spec_from_file_location(
        "ref_ingest_constants",
        REF_ROOT / "app" / "constants" / "ingest_metadata.py",
    )
    constants = importlib.util.module_from_spec(constants_spec)  # type: ignore[arg-type]
    constants_spec.loader.exec_module(constants)  # type: ignore[union-attr]

    ref_identity = _load_reference_identity()
    cleaner_ns = _reference_text_cleaner()
    table_ns = _reference_table_splitter()

    import typing

    ns: dict[str, Any] = {
        "re": __import__("re"),
        "datetime": __import__("datetime").datetime,
        "Any": typing.Any,
        "Dict": typing.Dict,
        "List": typing.List,
        "Optional": typing.Optional,
        "Tuple": typing.Tuple,
        "log": _NoopLog(),
        "milvus_pk": ref_identity.milvus_pk,
        "assign_chunk_ids": ref_identity.assign_chunk_ids,
        "EMBEDDING_METADATA_KEY": constants.EMBEDDING_METADATA_KEY,
        "EMBED_METADATA_WHITELIST": constants.EMBED_METADATA_WHITELIST,
        "LLM_METADATA_WHITELIST": constants.LLM_METADATA_WHITELIST,
        "METADATA_TEXT_LIMITS": constants.METADATA_TEXT_LIMITS,
        "DEFAULT_METADATA_TEXT_LIMIT": constants.DEFAULT_METADATA_TEXT_LIMIT,
        "MAX_SOURCE_ELEMENT_IDS": constants.MAX_SOURCE_ELEMENT_IDS,
        "SOURCE_ELEMENT_ID_HEAD_TAIL": constants.SOURCE_ELEMENT_ID_HEAD_TAIL,
        "MAX_LIGHT_SEQUENCE_ITEMS": constants.MAX_LIGHT_SEQUENCE_ITEMS,
        "LIGHT_CONTEXT_FIELDS": constants.LIGHT_CONTEXT_FIELDS,
        "LIGHT_METADATA_FIELDS": constants.LIGHT_METADATA_FIELDS,
        "Document": _FakeNode,
        "TextNode": _FakeNode,
        "IngestionPipeline": _FakeIngestionPipeline,
        "SentenceSplitter": _FakeSentenceSplitter,
        "OllamaEmbedding": _FakeOllamaEmbedding,
        "MilvusClient": _FakeMilvusClient,
        "TextCleaner": cleaner_ns["TextCleaner"],
        "TextTruncator": cleaner_ns["TextTruncator"],
        "TableRowSplitter": table_ns["TableRowSplitter"],
        "TABLE_INGEST_MAX_CHARS": 4000,
        "TABLE_INGEST_NEW_PIPELINE_ENABLED": True,
    }
    _extract_fragments(
        REF_INGEST / "ingest_file.py",
        {
            "_as_int",
            "_resolve_source_chunk_index",
            "_document_to_dict",
            "_build_embedding_metadata",
            "_is_pre_chunked_doc",
            "_split_docs_by_pre_chunked",
            "_build_table_nodes",
            "_build_text_code_nodes",
            "_process_single_collection",
        },
        {
            "_HTML_TAG_RE",
            "_TABLE_HTML_TAG_RE",
            "_MILVUS_INGEST_ONLY_FIELDS",
            "_RESERVED_MILVUS_FIELDS",
        },
        ns,
    )
    return ns


def test_reference_identity_and_table_splitter() -> None:
    ref = _load_reference_identity()
    _eq(INT64_MAX, ref.INT64_MAX, "INT64_MAX")
    for chunk_id in ["", "abc", "f" * 32, "0" * 32]:
        _eq(milvus_pk(chunk_id), ref.milvus_pk(chunk_id), f"milvus_pk({chunk_id!r})")

    ns = _reference_table_splitter()
    ref_splitter_cls = ns["TableRowSplitter"]

    # 纯函数逐值比对
    samples = [
        "<table><thead><tr><th>a</th></tr></thead><tbody><tr><td>1</td></tr></tbody></table>",
        "<table><tr><th>a</th></tr><tr><td>1</td></tr></table>",
        "<table><tr><td>a</td></tr><tr><td>b</td></tr></table>",
        "<table><tbody><tr><td>only</td></tr></tbody></table>",
        "<div>no table here</div>",
    ]
    from app.domain import table_splitter as mine

    for sample in samples:
        for first_row in (True, False):
            _eq(
                mine._split_rows(sample, first_row_as_header=first_row),
                ns["_split_rows"](sample, first_row_as_header=first_row),
                f"_split_rows({sample[:30]!r}, first={first_row})",
            )
        _eq(
            mine._to_header_row(sample),
            ns["_to_header_row"](sample),
            f"_to_header_row({sample[:30]!r})",
        )
        _eq(mine._plain_cells(sample), ns["_plain_cells"](sample), "plain_cells")
        _eq(
            mine._wrap("<thead>h</thead>", ["<tr><td>1</td></tr>"]),
            ns["_wrap"]("<thead>h</thead>", ["<tr><td>1</td></tr>"]),
            "_wrap",
        )

    # 类行为逐值比对（含异常文案与节点级接口）
    long_table = (
        "<table><thead><tr><th>col1</th><th>col2</th></tr></thead><tbody>"
        + "".join(f"<tr><td>r{i}c1</td><td>r{i}c2</td></tr>" for i in range(8))
        + "</tbody></table>"
    )
    no_header = "<table>" + "<tr><td>x</td><td>y</td></tr>" * 12 + "</table>"
    no_rows = "<table>" + "x" * 200 + "</table>"
    one_huge_row = (
        "<table><thead><tr><th>h</th></tr></thead><tbody><tr><td>"
        + "z" * 300
        + "</td></tr></tbody></table>"
    )
    cases = [
        (long_table, dict(max_chars=120)),
        (long_table, dict(max_chars=120, repeat_header=False)),
        (long_table, dict(max_chars=120, first_row_as_header=False)),
        (one_huge_row, dict(max_chars=100)),
        (no_header, dict(max_chars=120)),
        (no_header, dict(max_chars=120, first_row_as_header=False)),
        (no_rows, dict(max_chars=50, repeat_header=False, first_row_as_header=False)),
        ("<table><tr><td>short</td></tr></table>", dict(max_chars=2000)),
    ]
    for content, kwargs in cases:
        ref_splitter = ref_splitter_cls()
        for key, value in kwargs.items():
            setattr(ref_splitter, key, value)
        my_splitter = TableRowSplitter(**kwargs)
        my_result: Any
        try:
            my_result = my_splitter.split_text(content)
        except Exception as exc:  # noqa: BLE001
            my_result = f"{type(exc).__name__}: {exc}"
        # 原类没有 split_text（只有节点级 __call__），双方都用节点级接口比对；
        # 异常场景下再顺手校验 split_text 的文案与原 __call__ 完全一致。
        ref_nodes = _FakeNode(text=content, metadata={"k": "v"})
        my_nodes = TextNode(text=content, metadata={"k": "v"})
        try:
            ref_out = [(n.text, n.metadata) for n in ref_splitter([ref_nodes])]
        except Exception as exc:  # noqa: BLE001
            ref_out = f"{type(exc).__name__}: {exc}"
        try:
            my_out = [(n.text, n.metadata) for n in my_splitter([my_nodes])]
        except Exception as exc:  # noqa: BLE001
            my_out = f"{type(exc).__name__}: {exc}"
        _eq(my_out, ref_out, f"TableRowSplitter.__call__ {kwargs} len={len(content)}")
        if isinstance(ref_out, str):
            _eq(my_result, ref_out, f"TableRowSplitter 异常文案 {kwargs}")


def test_reference_text_cleaner() -> None:
    ns = _reference_text_cleaner()
    RefCleaner = ns["TextCleaner"]
    RefTruncator = ns["TextTruncator"]

    samples = [
        "a\n\n\n\nb",
        "line   with    spaces",
        "```\nif x:\n    pass\n```",
        "`inline code`",
        "| a |  b |\n| c | d |",
        "<table>| a |  b |</table>",
        "**bold** and __under__ and ***triple***",
        "[link](   http://x)  ",
        "  \u3000 全角空格  测试 ",
        "def f():\n    return 1",
        "",
    ]
    for sample in samples:
        ref = RefCleaner()
        mine = TextCleaner()
        ref_node = _FakeNode(text=sample)
        my_node = TextNode(text=sample)
        ref([ref_node])
        mine([my_node])
        _eq(my_node.text, ref_node.text, f"TextCleaner({sample[:24]!r})")
        _eq(
            mine._is_code_block(sample),
            ref._is_code_block(sample),
            f"_is_code_block({sample[:24]!r})",
        )
        _eq(
            mine._clean_text(sample),
            ref._clean_text(sample),
            f"_clean_text({sample[:24]!r})",
        )

    trunc_cases = [
        ("x" * 100, {}),
        ("x" * 1300, {}),
        ("x" * 1300, {"max_text_length": 200}),
        ("x" * 1300, {"fail_on_truncate": True}),
        ("x" * 1300, {"skip_content_types": ["table"]}),
        ("x" * 50, {"max_text_length": 10}),
    ]
    for text, kwargs in trunc_cases:
        ref_trunc = RefTruncator()
        for key, value in kwargs.items():
            setattr(ref_trunc, key, value)
        my_trunc = TextTruncator(**kwargs)
        ref_node = _FakeNode(text=text, metadata={"content_type": "table"})
        my_node = TextNode(text=text, metadata={"content_type": "table"})
        try:
            ref_trunc([ref_node])
            ref_out = ref_node.text
        except Exception as exc:  # noqa: BLE001
            ref_out = f"{type(exc).__name__}: {exc}"
        try:
            my_trunc([my_node])
            my_out = my_node.text
        except Exception as exc:  # noqa: BLE001
            my_out = f"{type(exc).__name__}: {exc}"
        _eq(my_out, ref_out, f"TextTruncator {kwargs} len={len(text)}")


def test_reference_ingest_fragments() -> None:
    ns = _reference_ingest_fragments()
    from app.domain import metadata as my_metadata

    # --- _as_int ---
    for value in [None, "", "abc", "7", 3, 2.9, -1, [], {}]:
        _eq(_as_int(value, 1), ns["_as_int"](value, 1), f"_as_int({value!r})")

    # --- _document_to_dict ---
    raw_metadata = {
        "element_id": "4",
        "document_id": "doc-1",
        "doc_id": "doc-1",
        "kb_code": "kb-1",
        "source": "s.pdf",
        "file_name": "a.md",
        "level": 3,
        "effective_level": 2,
        "is_deleted": 1,
        "disabled": 0,
        "parent_id": "p-1",
        "element_type": "table",
        "table_text": "x",
        "embedding_metadata": "y",
        "page": 7,
        "original_type": "Table",
        "none_value": None,
    }
    for mode, index in (("parser_element_id", 0), ("legacy", 9)):
        ref_node = _FakeNode(text="<table>..</table>", metadata=dict(raw_metadata))
        my_node = TextNode(text="<table>..</table>", metadata=dict(raw_metadata))
        ref_row = ns["_document_to_dict"](ref_node, chunk_index=index, chunk_index_mode=mode)
        my_row = _document_to_dict(my_node, chunk_index=index, chunk_index_mode=mode)
        # id 的兜底来源不同（原实现用 node.id_，本服务的轻量节点没有 id_），
        # 但两者最终都会被 assign_chunk_ids/milvus_pk 覆盖，故此处不比 id。
        ref_cmp = {k: v for k, v in ref_row.items() if k not in ("id", "created_at")}
        my_cmp = {k: v for k, v in my_row.items() if k not in ("id", "created_at")}
        _eq(my_cmp, ref_cmp, f"_document_to_dict({mode})")

    # --- _resolve_source_chunk_index 的错误文案 ---
    for bad in [{}, {"element_id": "x"}, {"element_id": "-3"}, {"element_id": None}]:
        ref_msg = None
        my_msg = None
        try:
            ns["_resolve_source_chunk_index"](bad)
        except ValueError as exc:
            ref_msg = str(exc)
        try:
            _resolve_source_chunk_index(bad)
        except ValueError as exc:
            my_msg = str(exc)
        _eq(my_msg, ref_msg, f"_resolve_source_chunk_index({bad!r}) 文案")

    # --- _is_pre_chunked_doc / _split_docs_by_pre_chunked ---
    for value in [True, False, None, "1", "true", "yes", "0", "no", "TRUE", 1, 0]:
        meta = {} if value is None else {"pre_chunked": value}
        _eq(
            _is_pre_chunked_doc(TextNode(text="x", metadata=meta)),
            ns["_is_pre_chunked_doc"](_FakeNode(text="x", metadata=meta)),
            f"_is_pre_chunked_doc({value!r})",
        )
    flags = [True, True, False, True, False, False]
    ref_docs = [_FakeNode(text=f"d{i}", metadata={"pre_chunked": f}) for i, f in enumerate(flags)]
    my_docs = [TextNode(text=f"d{i}", metadata={"pre_chunked": f}) for i, f in enumerate(flags)]
    ref_segments = [
        (flag, [d.text for d in group]) for flag, group in ns["_split_docs_by_pre_chunked"](ref_docs)
    ]
    my_segments = [
        (flag, [d.text for d in group]) for flag, group in _split_docs_by_pre_chunked(my_docs)
    ]
    _eq(my_segments, ref_segments, "_split_docs_by_pre_chunked")

    # --- _build_embedding_metadata / metadata 串 ---
    for meta in [
        {"element_type": "text", "chapter_title": "T", "page": 3, "source": "a.md"},
        {"context": {"section_path": ["A", "B"]}, "element_type": "table", "page": 1},
        {"element_type": "code"},
        {"page": 1},
        {},
    ]:
        _eq(
            my_metadata.build_embedding_metadata(meta),
            ns["_build_embedding_metadata"](meta),
            f"build_embedding_metadata({sorted(meta)})",
        )

    # --- _build_table_nodes：三条硬校验 + dense 输入 ---
    table_cases: list[tuple[dict[str, Any], str]] = [
        ({"element_id": "0", "table_text": "col\n1"}, "<table><tr><td>1</td></tr></table>"),
        ({"element_id": "0"}, "<table><tr><td>1</td></tr></table>"),
        ({"element_id": "0", "table_text": "<td>x</td>"}, "<table><tr><td>1</td></tr></table>"),
        ({"element_id": "0", "table_text": 123}, "<table><tr><td>1</td></tr></table>"),
        ({"element_id": "0", "table_text": "x"}, "not html"),
        ({"element_id": "0", "table_text": "  x  "}, "  <table><tr><td>1</td></tr></table>  "),
    ]
    for meta, text in table_cases:
        emb = _FakeOllamaEmbedding()
        ref_out: Any
        my_out: Any
        try:
            ref_nodes = ns["_build_table_nodes"]([_FakeNode(text=text, metadata=dict(meta))], emb)
            ref_out = ([(n.text, n.metadata) for n in ref_nodes], list(emb.dense_inputs))
        except Exception as exc:  # noqa: BLE001
            # 只比消息：原实现抛 RuntimeError，本服务抛 ChunkError（RuntimeError 子类）
            ref_out = ("error", str(exc))
        try:
            my_nodes = _build_table_nodes([TextNode(text=text, metadata=dict(meta))])
            my_out = (
                [(n.text, n.metadata) for n in my_nodes],
                [_dense_text_for("table", n.text, n.metadata) for n in my_nodes],
            )
        except ChunkError as exc:
            my_out = ("error", str(exc))
        _eq(my_out, ref_out, f"_build_table_nodes({meta}, {text[:20]!r})")

    # --- _build_text_code_nodes：链路结构（原实现的 SentenceSplitter 用透传 stub）---
    doc_metas = [
        {"element_id": "0", "pre_chunked": True, "page": 1},
        {"element_id": "1", "pre_chunked": True, "page": 2},
        {"element_id": "2", "page": 3},
        {"element_id": "3", "pre_chunked": "0", "page": 4},
    ]
    short_texts = ["aaa   bbb", "ccc\n\n\n\nddd", "eee", "fff"]
    for coll_type in ("text", "code"):
        emb = _FakeOllamaEmbedding()
        ref_docs = [
            _FakeNode(text=t, metadata=dict(m))
            for t, m in zip(short_texts, doc_metas)
        ]
        my_docs = [
            TextNode(text=t, metadata=dict(m))
            for t, m in zip(short_texts, doc_metas)
        ]
        ref_nodes = ns["_build_text_code_nodes"](ref_docs, coll_type, emb)
        my_nodes = _build_text_code_nodes(
            my_docs, coll_type, settings=ChunkSettings(splitter_backend="fallback")
        )
        _eq(
            [(n.text, n.metadata) for n in my_nodes],
            [(n.text, n.metadata) for n in ref_nodes],
            f"_build_text_code_nodes({coll_type}) 结构与正文",
        )

    # --- _process_single_collection：整条决策树 + 行映射 + chunk_id ---
    proc_cases = [
        ("text", "parser_element_id", True, 4000, [_text_meta("0", pre_chunked=True)]),
        ("text", "parser_element_id", True, 4000, [_text_meta("0")]),
        ("text", "legacy", True, 4000, [_text_meta("0")]),
        ("code", "parser_element_id", True, 4000, [_text_meta("0", pre_chunked=True)]),
        ("code", "legacy", True, 4000, [_text_meta("0")]),
        ("table", "parser_element_id", True, 4000, [TABLE_REF_META]),
        ("table", "parser_element_id", False, 4000, [TABLE_REF_META]),
        ("table", "legacy", False, 200, [TABLE_REF_META]),
        ("table", "legacy", True, 200, [TABLE_REF_META]),
        ("image", "parser_element_id", True, 4000, [{"element_id": "0"}]),
        ("image", "legacy", True, 4000, [{"element_id": "0"}]),
        ("other", "parser_element_id", True, 4000, [{"element_id": "0"}]),
        ("other", "legacy", True, 4000, [{"element_id": "0"}]),
    ]
    for coll_type, mode, new_pipeline, max_chars, metas in proc_cases:
        coll_name = f"reemoon_ai_{coll_type}"
        texts = [ref_text_for(coll_type)] * len(metas)
        ns["TABLE_INGEST_MAX_CHARS"] = max_chars
        ns["TABLE_INGEST_NEW_PIPELINE_ENABLED"] = new_pipeline

        emb = _FakeOllamaEmbedding()
        ref_docs = [
            _FakeNode(text=t, metadata=dict(m)) for t, m in zip(texts, metas)
        ]
        with _quiet_stderr():
            ref_result = ns["_process_single_collection"](
                coll_name,
                ref_docs,
                coll_type,
                None,
                emb,
                None,
                document_id="doc-1",
                write=False,
                chunk_index_mode=mode,
            )

        my_docs = [TextNode(text=t, metadata=dict(m)) for t, m in zip(texts, metas)]
        my_nodes_data: Any
        my_error: str | None = None
        try:
            my_result = _process_single_collection(
                coll_name,
                my_docs,
                coll_type,
                document_id="doc-1",
                chunk_index_mode=mode,
                table_max_chars=max_chars,
                table_new_pipeline_enabled=new_pipeline,
                settings=ChunkSettings(splitter_backend="fallback"),
            )
            my_nodes_data = my_result["nodes_data"]
        except Exception as exc:  # noqa: BLE001
            my_nodes_data = None
            my_error = str(exc)

        label = f"_process_single_collection({coll_type},{mode},new={new_pipeline},max={max_chars})"
        if ref_result["error"]:
            _eq(my_error, ref_result["error"], f"{label} 失败文案")
            continue
        if my_error is not None:
            raise AssertionError(f"{label}: 原实现成功，本实现报错 {my_error}")
        ref_rows = [
            {k: v for k, v in row.items() if k not in ("vector", "created_at")}
            for row in ref_result["nodes_data"]
        ]
        my_rows = [
            {k: v for k, v in row.items() if k not in ("vector", "created_at")}
            for row in my_nodes_data
        ]
        _eq(my_rows, ref_rows, label)


def _text_meta(element_id: str, **kwargs: Any) -> dict[str, Any]:
    meta = {"element_id": element_id}
    meta.update(kwargs)
    return meta


TABLE_REF_META = {
    "element_id": "0",
    "table_text": TABLE_PLAIN,
}


def ref_text_for(coll_type: str) -> str:
    if coll_type == "table":
        return TABLE_HTML
    if coll_type == "image":
        return "图片 OCR 描述"
    if coll_type == "code":
        return "print(1)"
    return "正文内容"


# =========================================================================== #
# 主流程
# =========================================================================== #
def main() -> int:
    print("=" * 78)
    print("chunk-service 离线自检")
    print(f"python      : {sys.version.split()[0]}")
    print(f"llama_index : {'已探测：可用' if llama_index_probed() else '尚未探测（惰性）'}")
    print(f"参考源码    : {REF_ROOT} ({'可读' if REF_INGEST.exists() else '不可读'})")
    print("=" * 78)

    # ---- 0. 惰性导入回归守卫（必须最先跑：此时还没有任何代码构造过 splitter） ----
    print("\n-- 0. llama_index 惰性导入（常驻内存优化）--")
    _eq(
        not llama_index_probed(),
        True,
        "import 服务模块链**没有**加载 llama_index（True=未加载，省 ~97MB）",
    )
    _eq(
        llama_index_probed(),
        False,
        "此时 llama_index_probed() 仍为 False",
    )

    print("\n-- 1. chunk_id / milvus_pk --")
    _run("identity 硬编码期望值", test_identity_hardcoded)
    _run("identity occurrence 与取值域", test_identity_occurrence_and_range)
    if REF_INGEST.exists():
        _run("identity 与参考实现逐值一致", test_identity_matches_reference)
    else:
        _skip("identity 与参考实现逐值一致", "参考源码不可读")

    print("\n-- 2. pre_chunked 分支 --")
    _run("pre_chunked text 不调用 splitter", test_pre_chunked_text_no_splitter)
    _run("pre_chunked code 不清洗", test_pre_chunked_code_no_cleaning)

    print("\n-- 3. 两道硬闸门 --")
    _run("chunk_index 重复 → 抛错", test_gate_duplicate_chunk_index)
    _run("chunk_index 缺号/多号 → 抛错", test_gate_missing_and_extra_chunk_index)
    _run("element_id 预校验", test_gate_element_id_validation)
    _run("legacy 模式用遍历序号", test_legacy_mode_uses_enumeration_index)

    print("\n-- 4. table --")
    _run("table 新链路", test_table_new_pipeline_ok)
    _run("table 硬校验（4 条可达 + 守恒）", test_table_hard_checks)
    _run("table 旧链路 + parser 模式抛错", test_table_legacy_path)
    _run("table_ingest_max_chars >= 1200 下界", test_table_ingest_max_chars_lower_bound)
    _run("TableRowSplitter", test_table_row_splitter)

    print("\n-- 5. image / 分流 / metadata --")
    _run("image 一图一向量", test_image_one_vector_per_element)
    _run("4 个 collection 分流", test_four_collections_split)
    _run("split_by_element_type=False", test_split_by_element_type_false)
    _run("空元素早退", test_empty_elements)
    _run("未知 chunk_index_mode", test_unknown_chunk_index_mode)
    _run("_document_to_dict 字段映射", test_document_to_dict_mapping)
    _run("Milvus 行顶层字段透传到 Chunk", test_milvus_row_fields_carried_on_chunk)
    _run("dense_text = EMBED 渲染（硬编码期望）", test_dense_text_embed_render)
    _run("_as_int / _resolve_source_chunk_index", test_as_int_and_source_index)
    _run("pre_chunked 辅助函数", test_pre_chunked_helpers)
    _run("_normalize_elements 回填 element_id", test_normalize_elements_element_id_injection)

    print("\n-- 6. splitter / cleaner --")
    _run("PassthroughSplitter", test_passthrough_splitter)
    _run("FallbackSentenceSplitter 预算与 overlap", test_fallback_splitter_budget)
    _run("splitter backend 选择", test_splitter_backend_selection)
    _run("TextCleaner / TextTruncator", test_text_cleaner_and_truncator)
    if llama_index_available():
        _run("llama_index 直通路径逐字节一致", test_llama_index_passthrough_equivalence)
        _run("llama_index 真 token 预算度量", test_llama_index_budget_probe)
        _run("llama_index metadata 预算串一致", test_llama_index_metadata_budget_equivalence)
        _run("llama_index EMBED 渲染逐字节一致", test_llama_index_embed_render_equivalence)
    else:
        _skip("llama_index 直通路径逐字节一致", "llama_index 不可用（本机 conda python）")
        _skip("llama_index 真 token 预算度量", "llama_index 不可用")
        _skip("llama_index metadata 预算串一致", "llama_index 不可用")
        _skip("llama_index EMBED 渲染逐字节一致", "llama_index 不可用")

    print("\n-- 7. HTTP 层 --")
    _run("保护性导入与 health", test_http_layer_protective_import)

    print("\n-- 8. 参考实现对照（可选）--")
    if REF_INGEST.exists():
        for name, fn in (
            ("参考: identity + TableRowSplitter", test_reference_identity_and_table_splitter),
            ("参考: TextCleaner / TextTruncator", test_reference_text_cleaner),
            ("参考: ingest_file 片段 + 决策树", test_reference_ingest_fragments),
        ):
            _run(name, fn)
    else:
        _skip("参考实现对照", "参考源码不可读")

    print("\n" + "=" * 78)
    print(f"通过 {len(PASSED)} / 失败 {len(FAILED)} / 跳过 {len(SKIPPED)}")
    if FAILED:
        print("\n失败项：")
        for name, reason in FAILED:
            print(f"  - {name}: {reason}")
    if SKIPPED:
        print("\n跳过项：")
        for name, reason in SKIPPED:
            print(f"  - {name}: {reason}")
    print("=" * 78)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
