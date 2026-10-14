"""filter-service 自检脚本（不依赖 pytest）。

运行（PowerShell）::

    $env:PYTHONPATH='D:\\Work\\dshwork\\reemoon-ingest-microservices\\packages\\ingest_contracts\\src;D:\\Work\\dshwork\\reemoon-ingest-microservices\\services\\filter-service'
    & 'D:\\CompilePackage\\conda\\python.exe' -m tests.selfcheck

覆盖内容：
    A. 契约行为：元素顺序 / 空内容丢弃 / FilterStats 计数
    B. TextCleaner 七条规则 + 代码块跳过 + 语义改写（下划线强调→星号）
    C. TextTruncator：1200 上限、截断计数、fail_on_truncate 抛错（opt-in 能力）
    D. build_chunk_metadata / build_embedding_metadata 白名单与长度上限
    E. 表格三条硬校验（缺 table_text → rejected）
    F. HTTP 层保护性导入（无 fastapi 也必须能 import app.main）
    G. **源码差分对照**：用 AST 从只读源文件里抽出原函数/原常量，逐个输入比对
       输出（源文件不可读时该项自动跳过，并打印 SKIP）
    H. 本服务源码里不应出现 `_chunk_min` / SentenceSplitter 等切片侧残留
    I. **截断默认关闭（opt-in）**：默认配置下超长 image/text/table 元素原样通过、
       `stats.truncated` 恒为 0；显式配置后截断/拒绝能力仍在（防退化关键断言）
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# 路径准备：允许不带 PYTHONPATH 直接运行
# --------------------------------------------------------------------------- #
SERVICE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = SERVICE_ROOT.parents[1]
CONTRACTS_SRC = PROJECT_ROOT / "packages" / "ingest_contracts" / "src"
for _path in (str(SERVICE_ROOT), str(CONTRACTS_SRC)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# 输出强制 UTF-8：Windows 默认控制台编码是 GBK，中文断言名会变乱码，
# 且遇到 ⚠️ 之类字符会直接抛 UnicodeEncodeError 打断自检。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 - 不支持 reconfigure 的环境（如重定向到非 TextIO）忽略
        pass

from ingest_contracts import Element, FilterRequest, FilterResult  # noqa: E402

from app.domain import constants as C  # noqa: E402
from app.domain.cleaner import TextCleaner, TextTruncator  # noqa: E402
from app.domain.metadata import (  # noqa: E402
    build_chunk_metadata,
    build_embedding_metadata,
    compact_context,
    compact_source_element_ids,
    excluded_metadata_keys,
    is_truthy_metadata_flag,
    normalize_light_metadata_value,
    sanitize_light_value,
    strip_html_tags,
)
from app.domain.service import run_filter  # noqa: E402
from app.domain.validation import (  # noqa: E402
    TABLE_CHECK_TABLE_TEXT_EMPTY,
    TABLE_CHECK_TABLE_TEXT_HTML,
    TABLE_CHECK_TABLE_TEXT_TYPE,
)
from app.settings import FilterSettings  # noqa: E402

# 只读源仓库（绝对不要修改）
SOURCE_ROOT = Path(r"D:\Code\reemoon-ai-develop\reemoon-ai-sys")
SRC_TEXT_CLEANER = SOURCE_ROOT / "app" / "ai" / "ingest" / "text_cleaner.py"
SRC_INGEST_FILE = SOURCE_ROOT / "app" / "ai" / "ingest" / "ingest_file.py"
SRC_INGEST_METADATA = SOURCE_ROOT / "app" / "constants" / "ingest_metadata.py"

# --------------------------------------------------------------------------- #
# 极简断言框架
# --------------------------------------------------------------------------- #
_PASS = 0
_FAIL = 0
_FAILED_NAMES: List[str] = []


def section(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


def check(name: str, condition: bool, detail: str = "") -> bool:
    global _PASS, _FAIL
    if condition:
        _PASS += 1
        print(f"  [PASS] {name}" + (f"  | {detail}" if detail else ""))
    else:
        _FAIL += 1
        _FAILED_NAMES.append(name)
        print(f"  [FAIL] {name}" + (f"  | {detail}" if detail else ""))
    return bool(condition)


def check_eq(name: str, actual: Any, expected: Any) -> bool:
    ok = actual == expected
    detail = f"actual={_short(actual)!r} expected={_short(expected)!r}"
    return check(name, ok, detail)


def _short(value: Any, limit: int = 160) -> Any:
    """把长对象压成便于肉眼核对的短表示。"""
    if isinstance(value, str):
        return value if len(value) <= limit else f"{value[:limit]}...<len={len(value)}>"
    if isinstance(value, (list, tuple)) and len(value) > 8:
        return f"<{type(value).__name__} len={len(value)} head={list(value[:4])!r}...>"
    if isinstance(value, dict) and len(value) > 10:
        return f"<dict len={len(value)} keys={sorted(value)[:8]!r}...>"
    return value


def check_raises(name: str, exc_type: type, fn, *, contains: str = "") -> bool:
    try:
        fn()
    except exc_type as exc:  # noqa: BLE001
        return check(name, contains in str(exc), f"raised {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        return check(
            name,
            False,
            f"raised {type(exc).__name__}: {exc} (期望 {exc_type.__name__})",
        )
    return check(name, False, f"没有抛 {exc_type.__name__}")


def check_skip(name: str, reason: str) -> None:
    print(f"  [SKIP] {name}  | {reason}")


def check_raises_bool(fn) -> bool:
    """只判断是否抛 ValueError（用于列表/三元表达式里）。"""
    try:
        fn()
    except ValueError:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


# --------------------------------------------------------------------------- #
# 构造辅助
# --------------------------------------------------------------------------- #
def el(
    element_id: str,
    text: str,
    *,
    content_type: str = "text",
    type_: str = "NarrativeText",
    metadata: Optional[Dict[str, Any]] = None,
    parent_id: Optional[str] = None,
) -> Element:
    return Element(
        element_id=element_id,
        content_type=content_type,  # type: ignore[arg-type]
        text=text,
        type=type_,
        parent_id=parent_id,
        metadata=dict(metadata or {}),
    )


def make_request(elements: List[Element], **kwargs: Any) -> FilterRequest:
    payload: Dict[str, Any] = {
        "document_id": kwargs.pop("document_id", "doc-1"),
        "file_name": kwargs.pop("file_name", "示例.md"),
        "file_type": kwargs.pop("file_type", "md"),
        "elements": elements,
    }
    payload.update(kwargs)
    return FilterRequest(**payload)


def list_element_id(result: FilterResult) -> List[str]:
    """按输出顺序列出元素 ID（下游 chunk_index 的唯一来源）。"""
    return [element.element_id for element in result.elements]


# =========================================================================== #
# A. 契约行为
# =========================================================================== #
section("A. 契约行为：元素顺序 / 空内容丢弃 / FilterStats")

request_a = make_request(
    [
        el("0", "第一段\n\n\n\n\n第二段"),
        el("1", "   \n  "),  # 空内容 → 丢弃
        el("2", "第三段", type_="Table", content_type="text"),
        el("3", ""),  # 空内容 → 丢弃
        el("4", "第四段"),
    ]
)
result_a = run_filter(request_a, settings=FilterSettings())
check_eq("A1 list_element_id() 顺序与输入一致（只删除空元素）", list_element_id(result_a), ["0", "2", "4"])
check_eq("A2 stats.input_elements", result_a.stats.input_elements, 5)
check_eq("A3 stats.output_elements", result_a.stats.output_elements, 3)
check_eq("A4 stats.dropped_empty 计数正确", result_a.stats.dropped_empty, 2)
check_eq("A5 空元素真的被删掉（不是清空正文）", [e.text for e in result_a.elements][0], "第一段\n\n第二段")
check_eq("A6 status=success（无 rejected）", result_a.status, "success")
check_eq("A7 document_id 原样回传", result_a.document_id, "doc-1")

# element_id / content_type / parent_id 不被改写
element_c = el("7", "内容", content_type="image", metadata={"page": 3})
result_c = run_filter(make_request([element_c]), settings=FilterSettings())
check("A8 element_id/content_type/parent_id 不被改写",
      result_c.elements[0].element_id == "7"
      and result_c.elements[0].content_type == "image"
      and result_c.elements[0].parent_id == element_c.parent_id)
check("A9 输入元素对象未被就地修改（无副作用）", element_c.metadata.get(C.EMBEDDING_METADATA_KEY) is None)

# embed_metadata=True 写入 embedding_metadata，False 不写
check("A10 embed_metadata=True 写入 metadata[embedding_metadata]",
      result_c.elements[0].metadata.get(C.EMBEDDING_METADATA_KEY) == "element_type: image")
result_c2 = run_filter(make_request([el("0", "x", metadata={"page": 1})]),
                       settings=FilterSettings())
check_eq("A11 embedding_metadata 键名常量", C.EMBEDDING_METADATA_KEY, "embedding_metadata")
res_no_embed = run_filter(
    make_request([el("0", "x")], embed_metadata=False), settings=FilterSettings()
)
check("A12 embed_metadata=False 不写 embedding_metadata",
      C.EMBEDDING_METADATA_KEY not in res_no_embed.elements[0].metadata)
res_embed_empty = run_filter(make_request([el("0", "x")]), settings=FilterSettings())
check("A13 元素 metadata 只新增 embedding_metadata（不注入 file_name/document_id/element_type）",
      set(res_no_embed.elements[0].metadata) == set()
      and set(res_embed_empty.elements[0].metadata) == {C.EMBEDDING_METADATA_KEY}
      and res_embed_empty.elements[0].metadata[C.EMBEDDING_METADATA_KEY] == "element_type: text",
      f"embed=False keys={sorted(res_no_embed.elements[0].metadata)}, "
      f"embed=True keys={sorted(res_embed_empty.elements[0].metadata)}")

# 空输入
result_empty = run_filter(make_request([]), settings=FilterSettings())
check_eq("A14 空输入 → 空输出且计数为 0",
         (result_empty.stats.input_elements, result_empty.stats.output_elements,
          result_empty.stats.dropped_empty, result_empty.elements),
         (0, 0, 0, []))

# 内容前后空白按 _normalize_elements 规则被 strip
result_strip = run_filter(make_request([el("0", "   前后空白   ")]), settings=FilterSettings())
check_eq("A15 正文按 _normalize_elements 规则 strip", result_strip.elements[0].text, "前后空白")


# =========================================================================== #
# B. TextCleaner
# =========================================================================== #
section("B. TextCleaner：9 条规则 / 代码块跳过 / 语义改写")

cleaner = TextCleaner()
check_eq("B1 连续 3+ 空行折叠为 2 个换行（\\n{3,}→\\n\\n）",
         cleaner._clean_text("第一段\n\n\n\n\n第二段"), "第一段\n\n第二段")
check_eq("B2 3 个连续换行折叠（边界）", cleaner._clean_text("a\n\n\nb"), "a\n\nb")
check_eq("B3 2 个换行不动", cleaner._clean_text("a\n\nb"), "a\n\nb")
check_eq("B4 行尾空白被去掉（逐行 rstrip）", cleaner._clean_text("行一   \n行二\t "), "行一\n行二")
check_eq("B5 纯空白行保留为单个空串（不删行）", cleaner._clean_text("a\n   \nb"), "a\n\nb")
check_eq("B6 行内多余空格 + 全角空格收敛为单空格",
         cleaner._clean_text("a  b\u3000c   d"), "a b c d")
check_eq("B7 markdown 链接 '](' 后空格被修（\\]\\()",
         cleaner._clean_text("[标题](   http://example.com)"), "[标题](http://example.com)")
check_eq("B8 链接跨行空格也被修（\\s 含换行）",
         cleaner._clean_text("[标题](\n   http://example.com)"), "[标题](http://example.com)")
check_eq("B9 多余星号强调折叠 ***x*** → **x**",
         cleaner._clean_text("a ***重点*** b"), "a **重点** b")
check_eq("B10 ⚠️语义改写：__x__ → **x**（下划线变星号，不是纯格式清理）",
         cleaner._clean_text("a __重点__ b"), "a **重点** b")
check_eq("B11 表格 | 单元格规整（注意：源实现规则 7 的 strip() 不逐行执行，"
         "所以'| c |'与下一行'| 1'之间会留下一个空格）",
         cleaner._clean_text("|  a |b   |  c |\n|  1 |2|3|"),
         "| a | b | c | \n | 1 | 2 | 3 |")
check_eq("B12 HTML 表格不走 | 规整（含 <table 时跳过规则 6）",
         cleaner._clean_text("<table><tr><td> a | b </td></tr></table>"),
         "<table><tr><td> a | b </td></tr></table>")
check_eq("B13 最终 strip 首尾空白", cleaner._clean_text("\n\n  a  \n\n"), "a")

code_block = "```python\n    def f():\n        return    1\n\n\n\n```"
check("B14 _is_code_block 识别围栏代码块", cleaner._is_code_block(code_block) is True)
check_eq("B15 代码块整体不被清洗（缩进 + 连续空行都保留）",
         cleaner(code_block), code_block)
check("B16 代码块内 '        return    1' 缩进未被收敛", "        return    1" in cleaner(code_block))
check("B17 代码块内 '\\n\\n\\n\\n' 未被折叠", "\n\n\n\n" in cleaner(code_block))
check_eq("B18 非围栏文本仍会被清洗", cleaner("a  b"), "a b")
check_eq("B19 短文本以 ``` 开头（len<500）也判为代码块",
         cleaner("```\n未闭合"), "```\n未闭合")
check("B20 content_type=code 时按配置跳过清洗",
      TextCleaner(skip_content_types=["code"])("a  b", content_type="code") == "a  b")
check("B21 skip_content_types 默认空（与源类同语义）", TextCleaner().skip_content_types == [])


# =========================================================================== #
# C. TextTruncator
# =========================================================================== #
section("C. TextTruncator：1200 上限 / 计数 / fail_on_truncate")

check_eq("C1 MAX_TEXT_LENGTH 常量", TextTruncator.MAX_TEXT_LENGTH, 1200)
check_eq("C2 默认上限", TextTruncator().limit, 1200)
long_text = "x" * 1300
# ⚠️ 截断是 **opt-in**（默认关闭，截断权威在 chunk-service）：必须显式给
# max_text_length 才会截断。默认关闭的回归断言见 I 组。
TRUNC_ON = FilterSettings(max_text_length=1200, skip_truncate_content_types=())
result_t = run_filter(make_request([el("0", long_text)]), settings=TRUNC_ON)
check_eq("C3 显式 TEXT_MAX_LENGTH=1200 时超 1200 → 截断到 1200", len(result_t.elements[0].text), 1200)
check_eq("C4 stats.truncated == 1", result_t.stats.truncated, 1)
check_eq("C5 截断产出 warning", any(w.detail.get("original_length") == 1300 for w in result_t.warnings), True)
check_eq("C6 截断保留元素（不丢弃）", len(result_t.elements), 1)

result_short = run_filter(make_request([el("0", "y" * 1200)]), settings=TRUNC_ON)
check_eq("C7 正好等于上限不截断", (len(result_short.elements[0].text), result_short.stats.truncated), (1200, 0))

check_raises(
    "C8 显式 FAIL_ON_TRUNCATE=true（未设上限）→ 超限抛 ValueError（阈值回落类默认 1200）",
    ValueError,
    lambda: run_filter(
        make_request([el("0", long_text)]),
        settings=FilterSettings(skip_truncate_content_types=(), fail_on_truncate=True),
    ),
    contains="已拒绝静默截断",
)
check_raises(
    "C8b FAIL_ON_TRUNCATE=true + 显式上限 → 仍抛 ValueError（原行为不变）",
    ValueError,
    lambda: run_filter(
        make_request([el("0", long_text)]),
        settings=FilterSettings(
            max_text_length=1200,
            skip_truncate_content_types=(),
            fail_on_truncate=True,
        ),
    ),
    contains="已拒绝静默截断",
)
check(
    "C9 fail_on_truncate_content_types 按类型生效（image 抛错）",
    check_raises_bool(
        lambda: run_filter(
            make_request([el("0", long_text, content_type="image")]),
            settings=FilterSettings(
                skip_truncate_content_types=(),
                fail_on_truncate_content_types=("image",),
            ),
        )
    ),
)
check(
    "C9b 同一份超长文本在 text 类型下不抛错（名单外）",
    not check_raises_bool(
        lambda: run_filter(
            make_request([el("0", long_text, content_type="text")]),
            settings=FilterSettings(
                skip_truncate_content_types=(),
                fail_on_truncate_content_types=("image",),
            ),
        )
    ),
)
long_table = "<table>" + long_text + "</table>"
check_eq("C10 显式开启截断时 skip_truncate_content_types=('table',) 依然跳过 table",
         len(run_filter(
             make_request([el("0", long_table, content_type="table",
                              metadata={"table_text": "a"})]),
             settings=FilterSettings(max_text_length=1200),
         ).elements[0].text),
         len(long_table))


# =========================================================================== #
# D. 元数据构造
# =========================================================================== #
section("D. build_chunk_metadata / build_embedding_metadata")

meta_element = el(
    "7",
    "table content",
    content_type="table",
    type_="Table",
    parent_id="6",
    metadata={
        "source": "/tmp/example.xlsx",
        "filename": "example.xlsx",
        "element_id": "7",
        "parent_id": "6",
        "original_type": "Table",
        "page": 2,
        "caption": "c" * 300,
        "ocr_text": "o" * 700,
        "vlm_description": "v" * 300,
        "table_text": "Q | A",
        "source_element_ids": ["7", "8"],
        "structured_table": {"cells": [["large"]] * 1000},
        "text_as_html": "<table><tr><td>large</td></tr></table>",
        "chapter_tree": {"children": [{"title": "large"}]},
    },
)
chunk_meta = build_chunk_metadata(meta_element)
for key in ("element_type", "original_type", "element_id", "parent_id", "source"):
    check(f"D1 build_chunk_metadata 含 {key}", key in chunk_meta, f"{key}={_short(chunk_meta.get(key))!r}")
check_eq("D2 element_type 走 Element.element_type()", chunk_meta["element_type"], "table")
check_eq("D3 element_id 来自 metadata", chunk_meta["element_id"], "7")
check_eq("D4 parent_id 来自 metadata", chunk_meta["parent_id"], "6")
check_eq("D5 ocr_text 截到 600 且尾部补 '...'",
         (chunk_meta["ocr_text"][:600] == "o" * 600, chunk_meta["ocr_text"][600:]),
         (True, "..."))
check_eq("D6 vlm_description 截到 200 且尾部补 '...'",
         (chunk_meta["vlm_description"][:200] == "v" * 200, chunk_meta["vlm_description"][200:]),
         (True, "..."))
check_eq("D7 caption 截到 200 且尾部补 '...'",
         (chunk_meta["caption"][:200] == "c" * 200, chunk_meta["caption"][200:]),
         (True, "..."))
print(f"       （实测长度：ocr_text={len(chunk_meta['ocr_text'])} "
      f"vlm_description={len(chunk_meta['vlm_description'])} caption={len(chunk_meta['caption'])}"
      f" —— 上限 + 3 个点）")
for key in ("structured_table", "text_as_html", "chapter_tree"):
    check(f"D8 大体积字段被丢弃：{key}", key not in chunk_meta)
check_eq("D9 白名单字段保留 page", chunk_meta["page"], 2)
check_eq("D10 source_element_ids 透传", chunk_meta["source_element_ids"], ["7", "8"])

# 顶层字段回落（契约差异，见 README）
fallback_meta = build_chunk_metadata(el("42", "正文", parent_id="41", metadata={}))
check_eq("D11 metadata 无 element_id 时回落到顶层 Element.element_id",
         (fallback_meta["element_id"], fallback_meta["parent_id"]), ("42", "41"))

embed_input = {
    "element_type": "text",
    "chapter_title": "Chapter 1",
    "chapter_path": ["X", "Y"],
    "table_header_text": "Q | A",
    "context": {"section_path": ["A", "B"], "caption": "Figure 1", "page": 3,
                "bbox": [1.0, 2.0, 3.0, 4.0]},
    "page": 3,
    "source": "/tmp/a.md",
    "source_element_ids": ["1", "2"],
}
embed_str = build_embedding_metadata(embed_input)
check_eq("D12 _build_embedding_metadata 只用 6 个白名单字段（顺序固定）", embed_str,
         "element_type: text\n"
         "chapter_title: Chapter 1\n"
         "chapter_path: X > Y\n"
         "section_path: A > B\n"
         "caption: Figure 1\n"
         "table_header_text: Q | A")
check_eq("D13 白名单恰好 6 项", len(C.EMBED_METADATA_WHITELIST), 6)
for banned in ("page", "bbox", "source", "source_element_ids", "document_id"):
    check(f"D14 非白名单字段不进 dense 前缀：{banned}", f"{banned}:" not in embed_str)
check_eq("D15 context 优先于顶层同名字段",
         build_embedding_metadata({"element_type": "text", "caption": "顶层",
                                   "context": {"caption": "嵌套"}}),
         "element_type: text\ncaption: 嵌套")
check_eq("D16 context 非 dict 时回落顶层",
         build_embedding_metadata({"element_type": "text", "chapter_title": "C", "context": "legacy"}),
         "element_type: text\nchapter_title: C")
check_eq("D17 LLM_METADATA_WHITELIST 原样", C.LLM_METADATA_WHITELIST, ("element_type", "source", "page"))

# 其余移植函数抽查
check_eq("D18 sanitize_light_value 收敛嵌套并去空",
         sanitize_light_value({"a": " x ", "b": None, "c": "", "d": [], "e": {"f": 1}}),
         {"a": "x", "e": {"f": 1}})
check_eq("D19 sanitize_light_value 截断超长序列（MAX_LIGHT_SEQUENCE_ITEMS=64）",
         len(sanitize_light_value(list(range(100)))), 64)
check_eq("D20 source_element_ids 超 64 → head/tail 各 16",
         (compact_source_element_ids({"source_element_ids": [str(i) for i in range(100)]})["source_element_count"],
          len(compact_source_element_ids({"source_element_ids": [str(i) for i in range(100)]})["source_element_ids_head"]),
          len(compact_source_element_ids({"source_element_ids": [str(i) for i in range(100)]})["source_element_ids_tail"])),
         (100, 16, 16))
check_eq("D21 compact_context 丢正文只留结构（入参是元素 metadata，不是 context 本身）",
         compact_context({"context": {"section_path": ["A"], "prev_text_tail": "x",
                                      "next_text_head": "y"}}),
         {"section_path": ["A"]})
check_eq("D22 is_truthy_metadata_flag", [is_truthy_metadata_flag(v) for v in (True, "true", "YES", 1, "1", "no", None, 0)],
         [True, True, True, True, True, False, False, False])
check_eq("D23 strip_html_tags 用 _HTML_TAG_RE（只删真 HTML 标签）",
         strip_html_tags("<td>a</td>"), "a")
check_eq("D23b 形如 <|设计经验|> 的占位符不被当 HTML 删除（源码注释里的坑）",
         strip_html_tags("<|设计经验|>"), "<|设计经验|>")
check_eq("D24 excluded_metadata_keys 排序输出",
         excluded_metadata_keys({"embedding_metadata": "x", "document_id": "d", "element_type": "text"},
                                (C.EMBEDDING_METADATA_KEY,)),
         ["document_id", "element_type"])
check_eq("D25 DEFAULT_METADATA_TEXT_LIMIT / METADATA_TEXT_LIMITS 原样",
         (C.DEFAULT_METADATA_TEXT_LIMIT, C.METADATA_TEXT_LIMITS["table_text"],
          C.METADATA_TEXT_LIMITS["ocr_text"], C.METADATA_TEXT_LIMITS["vlm_description"]),
         (500, 20000, 600, 200))


# =========================================================================== #
# E. 表格硬校验
# =========================================================================== #
section("E. 表格硬校验（ingest_file.py:921-968 前置）")

table_ok = el("0", "<table><tr><td>a</td></tr></table>", content_type="table",
              metadata={"table_text": "a"})
table_no_text = el("1", "<table><tr><td>a</td></tr></table>", content_type="table", metadata={})
table_bad_text = el("2", "纯文本不是 HTML 表格", content_type="table", metadata={"table_text": "a"})
table_text_html = el("3", "<table><tr><td>a</td></tr></table>", content_type="table",
                     metadata={"table_text": "<tr><td>a</td></tr>"})
table_text_type = el("4", "<table><tr><td>a</td></tr></table>", content_type="table",
                     metadata={"table_text": ["a"]})

lenient = run_filter(make_request([table_ok, table_no_text]), settings=FilterSettings())
check_eq("E1 缺 table_text：宽松模式只告警、元素保留",
         (len(lenient.elements), lenient.stats.rejected,
          [w.detail.get("code") for w in lenient.warnings]),
         (2, 0, [TABLE_CHECK_TABLE_TEXT_EMPTY]))

strict_settings = FilterSettings(reject_on_table_validation_error=True)
rejected = run_filter(make_request([table_ok, table_no_text, table_bad_text, table_text_html, table_text_type]),
                      settings=strict_settings)
check_eq("E2 缺 table_text 的元素被判 rejected", rejected.stats.rejected, 4)
check_eq("E3 rejected 元素被丢弃（只留合法表格）", list_element_id(rejected), ["0"])
check_eq("E4 status=partial（有 rejected）", rejected.status, "partial")
check_eq("E5 四个拒绝原因分别命中",
         sorted({w.detail.get("code") for w in rejected.warnings}),
         sorted({TABLE_CHECK_TABLE_TEXT_EMPTY, "table_text_not_html",
                 TABLE_CHECK_TABLE_TEXT_HTML, TABLE_CHECK_TABLE_TEXT_TYPE}))
check_eq("E6 输入 5 → 输出 1 + rejected 4（一进一出仍然守恒）",
         (rejected.stats.input_elements, rejected.stats.output_elements, rejected.stats.rejected),
         (5, 1, 4))
check_eq("E7 合法表格未被改写（HTML 表格不走 | 规整）",
         rejected.elements[0].text, "<table><tr><td>a</td></tr></table>")

# 硬校验 3：一进一出不守恒 → RuntimeError（构造不出守恒场景时至少验证函数契约）
from app.domain.validation import validate_one_to_one  # noqa: E402

check_eq("E8 validate_one_to_one 守恒时返回 None", validate_one_to_one(3, 3), None)
check("E9 validate_one_to_one 不守恒时返回 issue",
      validate_one_to_one(3, 2) is not None)
check("E10 strict_table_batch 默认 True（对齐源实现 raise 语义）",
      FilterSettings().strict_table_batch is True)


# =========================================================================== #
# F. HTTP 层保护性导入
# =========================================================================== #
section("F. HTTP 层保护性导入（无 fastapi 不影响 domain）")

import app.main as main_module  # noqa: E402

print(f"       fastapi_available={main_module.FASTAPI_AVAILABLE}, import_error={main_module.IMPORT_ERROR}")
check("F1 import app.main 不抛异常", True)
if main_module.FASTAPI_AVAILABLE:
    check("F2 fastapi 可用 → app 是 ASGI 应用", main_module.app is not None)
    routes = sorted(getattr(r, "path", "") for r in main_module.app.routes)
    check("F3 路由含 /v1/filter 与 /health", "/v1/filter" in routes and "/health" in routes, f"routes={routes}")
else:
    check("F2 fastapi 缺失 → app is None 且 IMPORT_ERROR 有值",
          main_module.app is None and bool(main_module.IMPORT_ERROR))
    check_raises("F3 fastapi 缺失 → create_app() 抛 RuntimeError 并给出安装提示",
                 RuntimeError, main_module.create_app, contains="fastapi")
    check_skip("F3b 真实 HTTP 路由", "本机未安装 fastapi，真实请求无法验证")

    # ---- F4-F8：用最小可用的假 fastapi 桩验证路由注册与两个处理函数 ----
    # （只验证 "路由接线 + 处理函数逻辑 + 错误分支"，不验证 FastAPI 自身的
    #   pydantic 请求校验，那部分属于框架行为。）
    import importlib
    import types as _types

    def _fake_fastapi_modules() -> Dict[str, Any]:
        fastapi_mod = _types.ModuleType("fastapi")

        class FakeFastAPI:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs
                self.routes: List[Tuple[str, Any]] = []

            def _register(self, path: str, fn):
                self.routes.append((path, fn))
                return fn

            def get(self, path: str, **kwargs: Any):
                return lambda fn: self._register(path, fn)

            def post(self, path: str, **kwargs: Any):
                return lambda fn: self._register(path, fn)

        class FakeJSONResponse:
            def __init__(self, content: Any = None, status_code: int = 200) -> None:
                self.content = content
                self.status_code = status_code
                self.body = json.dumps(content, ensure_ascii=False).encode("utf-8")

        fastapi_mod.FastAPI = FakeFastAPI
        responses_mod = _types.ModuleType("fastapi.responses")
        responses_mod.JSONResponse = FakeJSONResponse
        exceptions_mod = _types.ModuleType("fastapi.exceptions")

        class RequestValidationError(Exception):
            pass

        exceptions_mod.RequestValidationError = RequestValidationError
        return {
            "fastapi": fastapi_mod,
            "fastapi.responses": responses_mod,
            "fastapi.exceptions": exceptions_mod,
        }

    sys.modules.update(_fake_fastapi_modules())
    main_stub = importlib.reload(main_module)
    check("F4 装上假 fastapi 后 FASTAPI_AVAILABLE 变 True（保护性导入可双向工作）",
          main_stub.FASTAPI_AVAILABLE is True)
    stub_routes = dict(main_stub.app.routes)
    check("F5 注册了 /v1/filter 与 /health",
          sorted(stub_routes) == ["/health", "/v1/filter"], f"routes={sorted(stub_routes)}")
    health_payload = stub_routes["/health"]()
    check("F6 /health 返回 status=ok 且带生效配置（截断默认关闭）",
          health_payload["status"] == "ok"
          and health_payload["config"]["max_text_length"] is None
          and health_payload["config"]["skip_clean_content_types"] == ["code"],
          f"keys={sorted(health_payload)} | max_text_length="
          f"{health_payload['config'].get('max_text_length')!r}")

    ok_resp = stub_routes["/v1/filter"](FilterRequest(
        document_id="doc-stub", elements=[el("0", "a  b"), el("1", "  ")]
    ))
    check("F7 POST /v1/filter 正常路径：返回 FilterResult.model_dump()",
          ok_resp.status_code == 200
          and ok_resp.content["status"] == "success"
          and [e["text"] for e in ok_resp.content["elements"]] == ["a b"]
          and ok_resp.content["stats"]["dropped_empty"] == 1,
          f"status_code={ok_resp.status_code}, body={_short(ok_resp.content)}")

    strict_api = main_stub.create_app(
        FilterSettings(fail_on_truncate=True, skip_truncate_content_types=())
    )
    strict_routes = dict(strict_api.routes)
    err_resp = strict_routes["/v1/filter"](FilterRequest(
        document_id="doc-stub", elements=[el("0", "x" * 1300)]
    ))
    check("F8 fail_on_truncate 命中 → 422 + status=failed",
          err_resp.status_code == 422
          and err_resp.content["status"] == "failed"
          and err_resp.content["warnings"][0]["detail"]["reason"] == "truncate_rejected",
          f"status_code={err_resp.status_code}, reason="
          f"{err_resp.content['warnings'][0]['detail'].get('reason')}")


# =========================================================================== #
# G. 源码差分对照（AST 抽取只读源文件里的原实现）
# =========================================================================== #
section("G. 源码差分对照（只读源仓库，绝不修改）")

SOURCE_AVAILABLE = SRC_TEXT_CLEANER.is_file() and SRC_INGEST_FILE.is_file() and SRC_INGEST_METADATA.is_file()
print(f"       source_root={SOURCE_ROOT} exists={SOURCE_ROOT.is_dir()}")


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _exec_nodes(nodes: List[ast.stmt], path: Path, ns: Dict[str, Any]) -> Dict[str, Any]:
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), "exec"), ns)  # noqa: S102 - 只读源文件的对照用
    return ns


def _source_top_functions(path: Path, names: set, ns: Dict[str, Any]) -> Dict[str, Any]:
    tree = _parse(path)
    picked = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    _exec_nodes(picked, path, ns)
    return {name: ns[name] for name in names if name in ns}


def _source_class_methods(path: Path, class_name: str, names: set, ns: Dict[str, Any]) -> Dict[str, Any]:
    tree = _parse(path)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            picked = [n for n in node.body if isinstance(n, ast.FunctionDef) and n.name in names]
            _exec_nodes(picked, path, ns)
    return {name: ns[name] for name in names if name in ns}


def _source_literals(path: Path, names: set) -> Dict[str, Any]:
    tree = _parse(path)
    out: Dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in names:
                out[name] = ast.literal_eval(node.value)
    return out


def _source_assignments(path: Path, names: set, ns: Dict[str, Any]) -> Dict[str, Any]:
    tree = _parse(path)
    picked = [
        node for node in tree.body
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names
    ]
    _exec_nodes(picked, path, ns)
    return {name: ns[name] for name in names if name in ns}


if not SOURCE_AVAILABLE:
    check_skip("G1-G12 源码差分对照", f"源文件不可读: {SOURCE_ROOT}")
else:
    # ---- G1 常量逐项比对（LIGHT_METADATA_FIELDS 全量 160 项） ----
    const_names = {
        "LIGHT_METADATA_FIELDS", "LIGHT_CONTEXT_FIELDS", "EMBED_METADATA_WHITELIST",
        "LLM_METADATA_WHITELIST", "EMBEDDING_METADATA_KEY", "METADATA_TEXT_LIMITS",
        "DEFAULT_METADATA_TEXT_LIMIT", "MAX_LIGHT_SEQUENCE_ITEMS",
        "MAX_SOURCE_ELEMENT_IDS", "SOURCE_ELEMENT_ID_HEAD_TAIL",
    }
    src_consts = _source_literals(SRC_INGEST_METADATA, const_names)
    check("G1 取到源常量", len(src_consts) == len(const_names), f"got={sorted(src_consts)}")
    for name in sorted(src_consts):
        check_eq(f"G1.常量 {name} 与源文件逐项一致", getattr(C, name), src_consts[name])
    print(f"       LIGHT_METADATA_FIELDS 项数={len(C.LIGHT_METADATA_FIELDS)}"
          f"（去重后 {len(set(C.LIGHT_METADATA_FIELDS))}，源文件本身含重复项）")

    # ---- G2 正则比对 ----
    regex_ns = {"re": re}
    src_regex = _source_assignments(SRC_INGEST_FILE, {"_HTML_TAG_RE", "_TABLE_HTML_TAG_RE"}, regex_ns)
    check_eq("G2 _HTML_TAG_RE.pattern", C.HTML_TAG_RE.pattern, src_regex["_HTML_TAG_RE"].pattern)
    check_eq("G3 _HTML_TAG_RE.flags", C.HTML_TAG_RE.flags, src_regex["_HTML_TAG_RE"].flags)
    check_eq("G4 _TABLE_HTML_TAG_RE.pattern", C.TABLE_HTML_TAG_RE.pattern, src_regex["_TABLE_HTML_TAG_RE"].pattern)
    check_eq("G5 _TABLE_HTML_TAG_RE.flags", C.TABLE_HTML_TAG_RE.flags, src_regex["_TABLE_HTML_TAG_RE"].flags)

    # ---- G6 TextCleaner 行为差分 ----
    cleaner_ns: Dict[str, Any] = {"re": re}
    src_cleaner_fns = _source_class_methods(
        SRC_TEXT_CLEANER, "TextCleaner", {"_clean_text", "_is_code_block"}, cleaner_ns
    )
    dummy_self = SimpleNamespace()
    my_cleaner = TextCleaner()
    samples = [
        "",
        "   ",
        "a",
        "a\n\nb",
        "a\n\n\nb",
        "a\n\n\n\n\n\nb",
        "行一   \n行二\t \n   \n行三  ",
        "a  b\u3000\u3000c",
        "[标题](   http://example.com)",
        "[标题](\n   http://example.com)",
        "a ***重点*** b",
        "a __重点__ b",
        "___x___",
        "**x**",
        "|  a |b   |  c |\n|  1 |2|3|",
        "| a | b |\n|---|---|\n| 1 | 2 |",
        "<table><tr><td> a | b </td></tr></table>",
        "| a | <table> |\n",
        "```python\n    def f():\n        return    1\n\n\n\n```",
        "```\ncode\n```",
        "文本\n\n\n<table><tr><td>x</td></tr></table>\n\n\n尾",
        "多行\n   缩进保留  吗   \n结束",
        "\u3000全角\u3000空格\u3000",
    ]
    mismatch = [
        (t, src_cleaner_fns["_clean_text"](dummy_self, t), my_cleaner._clean_text(t))
        for t in samples
        if src_cleaner_fns["_clean_text"](dummy_self, t) != my_cleaner._clean_text(t)
    ]
    check(f"G6 _clean_text 与源实现 {len(samples)} 组输入输出全一致", not mismatch,
          f"mismatch={_short(mismatch)}")
    code_samples = ["", "```", "```a", "```\ncode\n```", "```code```", "a" * 600,
                    "```" + "a" * 600, "  ```x  ", "x```"]
    code_mismatch = [
        (t, src_cleaner_fns["_is_code_block"](dummy_self, t), my_cleaner._is_code_block(t))
        for t in code_samples
        if src_cleaner_fns["_is_code_block"](dummy_self, t) != my_cleaner._is_code_block(t)
    ]
    check(f"G7 _is_code_block 与源实现 {len(code_samples)} 组输入输出全一致", not code_mismatch,
          f"mismatch={_short(code_mismatch)}")

    # ---- G8 metadata 函数行为差分 ----
    class _ParsedElement:  # 源函数只用 .element_type / .metadata
        def __init__(self, element_type: str, metadata: Dict[str, Any]) -> None:
            self.element_type = element_type
            self.metadata = metadata

    meta_ns: Dict[str, Any] = {
        "Any": Any, "Dict": Dict, "List": List, "Optional": Optional, "Tuple": Tuple,
        "ParsedElement": _ParsedElement,
        "re": re,
        "_HTML_TAG_RE": src_regex["_HTML_TAG_RE"],
    }
    meta_ns.update(src_consts)
    meta_fn_names = {
        "_sanitize_light_value", "_normalize_light_metadata_value",
        "_compact_source_element_ids", "_compact_context", "_is_truthy_metadata_flag",
        "_strip_html_tags", "_excluded_metadata_keys", "_build_embedding_metadata",
        "build_chunk_metadata",
    }
    src_meta_fns = _source_top_functions(SRC_INGEST_FILE, meta_fn_names, meta_ns)
    check("G8 取到源 metadata 函数", len(src_meta_fns) == len(meta_fn_names),
          f"got={sorted(src_meta_fns)}")

    # G9：全部 LIGHT_METADATA_FIELDS / LIGHT_CONTEXT_FIELDS 覆盖的 build_chunk_metadata 差分
    shared_obj = object()
    generic_meta: Dict[str, Any] = {
        "source": "/tmp/x.docx", "original_type": "NarrativeText",
        "element_id": "3", "parent_id": "2",
        "source_element_ids": [str(i) for i in range(100)],
        "ocr_text": "o" * 700, "vlm_description": "v" * 700, "caption": "c" * 700,
        "table_text": "t" * 700, "table_header_text": "h" * 700, "chapter_title": "ct" * 700,
        "bbox": [1.0, 2.0, 3.0, 4.0], "source_pages": list(range(100)),
        "context": {key: ["A", "B"] for key in src_consts["LIGHT_CONTEXT_FIELDS"]},
        "opaque": shared_obj,
    }
    for key in src_consts["LIGHT_METADATA_FIELDS"]:
        generic_meta.setdefault(key, f"v-{key}" if key not in ("page", "chapter_level") else 7)
    chunk_cases = [
        generic_meta,
        {"source": "/tmp/a.xlsx", "element_id": "7", "parent_id": None, "original_type": "Table",
         "page": 2, "source_element_ids": ["7", "8"]},
        {"source": "", "element_id": "", "original_type": None, "context": {"section_path": "flat"}},
    ]
    chunk_mismatch = []
    for case in chunk_cases:
        src_out = src_meta_fns["build_chunk_metadata"](_ParsedElement("table", case))
        my_out = build_chunk_metadata(
            el(str(case.get("element_id") or "0"), "正文", content_type="table", metadata=case)
        )
        if src_out != my_out:
            chunk_mismatch.append((sorted(set(src_out) ^ set(my_out)),
                                   {k: (src_out.get(k), my_out.get(k)) for k in set(src_out) | set(my_out)
                                    if src_out.get(k) != my_out.get(k)}))
    check("G9 build_chunk_metadata 与源实现全字段一致（覆盖全部白名单字段）",
          not chunk_mismatch, f"diff={_short(chunk_mismatch)}")

    # G10：元数据辅助函数差分
    meta_value_cases = [
        ("caption", "c" * 700), ("ocr_text", "o" * 700), ("vlm_description", "v" * 700),
        ("table_text", "t" * 700), ("chapter_title", "ch" * 700), ("unknown_key", "u" * 700),
        ("page", 3), ("bbox", [1.0, 2.0]), ("page", {"a": {"b": {"c": {"d": {"e": 1}}}}}),
        ("page", None), ("page", ""), ("page", []), ("page", {}), ("page", shared_obj),
        ("page", {"x": None, "y": "", "z": [], "w": {}, "keep": 1}),
        ("page", list(range(200))), ("page", (1, 2, 3)), ("page", {"1", "2"}),
    ]
    mv_mismatch = [
        (key, value if not isinstance(value, str) or len(value) < 20 else f"<len={len(value)}>",
         src_meta_fns["_normalize_light_metadata_value"](key, value),
         normalize_light_metadata_value(key, value))
        for key, value in meta_value_cases
        if src_meta_fns["_normalize_light_metadata_value"](key, value) != normalize_light_metadata_value(key, value)
    ]
    check(f"G10 _normalize_light_metadata_value 与源实现 {len(meta_value_cases)} 组一致",
          not mv_mismatch, f"mismatch={_short(mv_mismatch)}")

    sv_cases = [None, "  x  ", 0, 1.5, True, False, {"a": 1}, [1, [2, [3, [4, [5]]]]],
                list(range(100)), shared_obj]
    sv_mismatch = [
        (repr(v), src_meta_fns["_sanitize_light_value"](v), sanitize_light_value(v))
        for v in sv_cases
        if src_meta_fns["_sanitize_light_value"](v) != sanitize_light_value(v)
    ]
    check(f"G11 _sanitize_light_value 与源实现 {len(sv_cases)} 组一致", not sv_mismatch,
          f"mismatch={_short(sv_mismatch)}")

    si_cases = [{}, {"source_element_ids": None}, {"source_element_ids": []},
                {"source_element_ids": ["a", None, "b"]},
                {"source_element_ids": [str(i) for i in range(64)]},
                {"source_element_ids": [str(i) for i in range(65)]},
                {"source_element_ids": "not-a-list"},
                {"source_element_ids": (1, 2)}]
    si_mismatch = [
        (c, src_meta_fns["_compact_source_element_ids"](c), compact_source_element_ids(c))
        for c in si_cases
        if src_meta_fns["_compact_source_element_ids"](c) != compact_source_element_ids(c)
    ]
    check("G12 _compact_source_element_ids 与源实现一致（含首尾片段分支）", not si_mismatch,
          f"mismatch={_short(si_mismatch)}")

    ctx_cases = [{}, {"context": "legacy"}, {"context": {"section_path": ["A"], "prev_text_tail": "x"}},
                 {"context": {key: f"v{i}" for i, key in enumerate(src_consts["LIGHT_CONTEXT_FIELDS"])}},
                 {"context": {key: ["A" * 700] for key in src_consts["LIGHT_CONTEXT_FIELDS"]}}]
    ctx_mismatch = [
        (c, src_meta_fns["_compact_context"](c), compact_context(c))
        for c in ctx_cases
        if src_meta_fns["_compact_context"](c) != compact_context(c)
    ]
    check("G13 _compact_context 与源实现一致", not ctx_mismatch, f"mismatch={_short(ctx_mismatch)}")

    emb_cases = [embed_input,
                 {"element_type": "text", "chapter_title": "C", "context": "legacy"},
                 {"context": {"section_path": ["A", "B"], "caption": "F", "page": 3}},
                 {"element_type": ["a", "b"], "table_header_text": ("x", "y")},
                 {"element_type": "", "chapter_path": [], "caption": None},
                 {}]
    emb_mismatch = [
        (c, src_meta_fns["_build_embedding_metadata"](c), build_embedding_metadata(c))
        for c in emb_cases
        if src_meta_fns["_build_embedding_metadata"](c) != build_embedding_metadata(c)
    ]
    check("G14 _build_embedding_metadata 与源实现一致（含 list ' > ' 连接）", not emb_mismatch,
          f"mismatch={_short(emb_mismatch)}")

    truthy_cases = [True, False, None, 0, 1, "1", "true", "TRUE", "yes", "y", "t", "no", "off", "", "x"]
    check("G15 _is_truthy_metadata_flag 与源实现一致",
          all(src_meta_fns["_is_truthy_metadata_flag"](v) == is_truthy_metadata_flag(v)
              for v in truthy_cases))
    html_cases = ["", "<td>a</td>", "<|设计经验|>", "<table><tr><td>x</td></tr></table>",
                  "a < b > c", "<br/>", "<custom-tag attr='1'>x</custom-tag>"]
    check("G16 _strip_html_tags 与源实现一致",
          all(src_meta_fns["_strip_html_tags"](v) == strip_html_tags(v) for v in html_cases))
    excl_cases = [({"embedding_metadata": "x", "a": 1}, (C.EMBEDDING_METADATA_KEY,)),
                  ({"a": 1, "b": 2}, C.LLM_METADATA_WHITELIST)]
    check("G17 _excluded_metadata_keys 与源实现一致",
          all(src_meta_fns["_excluded_metadata_keys"](m, a) == excluded_metadata_keys(m, a)
              for m, a in excl_cases))

    # ---- G18 源文件已知坑的取证 ----
    src_lines = SRC_INGEST_FILE.read_text(encoding="utf-8").splitlines()
    chunk_min_lines = [i + 1 for i, line in enumerate(src_lines) if "_chunk_min" in line]
    check("G18 源文件里确实存在 _chunk_min（切片侧遗留，本服务不应有）",
          bool(chunk_min_lines), f"_chunk_min 出现于 ingest_file.py:{chunk_min_lines}")
    for ln in chunk_min_lines:
        print(f"       源 ingest_file.py:{ln}: {src_lines[ln - 1].strip()}")
    tc_lines = SRC_TEXT_CLEANER.read_text(encoding="utf-8").splitlines()
    dup_lines = [i + 1 for i, line in enumerate(tc_lines) if "\\]\\(" in line]
    check("G19 源 text_cleaner.py 里 '\\]\\(' 正则确实写了两遍",
          len(dup_lines) == 2, f"行号={dup_lines}")
    print(f"       源 text_cleaner.py:{dup_lines[0]}: {tc_lines[dup_lines[0] - 1].strip()}")
    print(f"       源 text_cleaner.py:{dup_lines[1]}: {tc_lines[dup_lines[1] - 1].strip()}")
    ingest_lines = SRC_INGEST_FILE.read_text(encoding="utf-8").splitlines()
    dead_lines = [i + 1 for i, line in enumerate(ingest_lines)
                  if line.startswith("def _is_truthy_metadata_flag") or line.startswith("def _strip_html_tags")]
    call_sites = [
        i + 1 for i, line in enumerate(ingest_lines)
        if ("_is_truthy_metadata_flag(" in line or "_strip_html_tags(" in line)
        and not line.startswith("def ")
    ]
    check("G20 源文件里 _is_truthy_metadata_flag / _strip_html_tags 无调用点（死代码）",
          dead_lines and not call_sites,
          f"定义行={dead_lines}, 调用行={call_sites}")


# =========================================================================== #
# H. 切片侧残留检查
# =========================================================================== #
section("H. 本服务不应含切片/入库侧残留")

FORBIDDEN_TOKENS = ("_chunk_min",)
FORBIDDEN_SYMBOLS = {
    "SentenceSplitter", "TableRowSplitter", "MilvusClient", "IngestionPipeline",
    "TransformComponent", "OllamaEmbedding", "TextNode", "Document",
}
FORBIDDEN_IMPORT_ROOTS = {"llama_index", "pymilvus", "ollama", "milvus", "unstructured"}
app_sources = sorted((SERVICE_ROOT / "app").rglob("*.py"))
hits: List[str] = []
symbol_hits: List[str] = []
import_hits: List[str] = []
for path in app_sources:
    rel = path.relative_to(SERVICE_ROOT).as_posix()
    content = path.read_text(encoding="utf-8")
    for token in FORBIDDEN_TOKENS:
        if token in content:
            hits.append(f"{rel}:{token}")
    tree = _parse(path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_SYMBOLS:
            symbol_hits.append(f"{rel}:{node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_SYMBOLS:
            symbol_hits.append(f"{rel}:{node.attr}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                    import_hits.append(f"{rel}:{alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                import_hits.append(f"{rel}:{node.module}")
check(f"H1 app/ 下 {len(app_sources)} 个文件不含 _chunk_min", not hits, f"hits={hits}")
check("H2 app/ 下无切片/入库侧符号引用（AST 口径，注释里的提法不算）",
      not symbol_hits, f"hits={sorted(set(symbol_hits))}")
check("H2b app/ 下不导入 llama_index / pymilvus / ollama / unstructured",
      not import_hits, f"hits={sorted(set(import_hits))}")

# domain 层依赖检查：只允许 stdlib + pydantic + ingest_contracts
domain_imports: Dict[str, set] = {}
for path in sorted((SERVICE_ROOT / "app" / "domain").rglob("*.py")):
    tree = _parse(path)
    mods: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".")[0])
    domain_imports[path.name] = mods
allowed = {"__future__", "logging", "re", "typing", "dataclasses", "ingest_contracts", "app"}
offenders = {k: sorted(v - allowed) for k, v in domain_imports.items() if v - allowed}
check("H3 domain 层只依赖 stdlib + pydantic + ingest_contracts",
      not offenders, f"offenders={offenders} | imports={json.dumps({k: sorted(v) for k, v in domain_imports.items()}, ensure_ascii=False)}")
check("H4 domain 层无 fastapi / uvicorn 依赖",
      not any({"fastapi", "uvicorn"} & v for v in domain_imports.values()))


# =========================================================================== #
# I. 截断默认关闭（opt-in）—— 防止"掩盖 chunk-service 硬失败"再退化的关键断言
# =========================================================================== #
section("I. 截断默认关闭（默认不截断，权威在 chunk-service）")

from app.settings import get_settings, reset_settings_cache  # noqa: E402

defaults = FilterSettings()
check("I1 默认 max_text_length 为 None / truncation_enabled=False",
      (defaults.max_text_length, defaults.truncation_enabled) == (None, False),
      f"max_text_length={defaults.max_text_length!r}, enabled={defaults.truncation_enabled}")
check("I2 默认不启用「超限拒绝」（fail_on_truncate 与名单都空）",
      defaults.truncation_rejection_enabled is False)
check_eq("I3 后向兼容：显式传 1200 仍然被接受且开启截断",
         (FilterSettings(max_text_length=1200).max_text_length,
          FilterSettings(max_text_length=1200).truncation_enabled,
          FilterSettings(max_text_length=1200).effective_truncate_limit),
         (1200, True, 1200))
check_eq("I4 0 / 负数 等价于「不截断」（0 不算上限）",
         (FilterSettings(max_text_length=0).truncation_enabled,
          FilterSettings(max_text_length=-1).truncation_enabled),
         (False, False))
check_eq("I5 未设上限但 fail_on_truncate=True 时，阈值回落类默认 1200",
         FilterSettings(fail_on_truncate=True).effective_truncate_limit, 1200)

# ---- 默认配置：3000 字符元素必须原样通过（image 是关键防退化项）----
LONG3000 = "z" * 3000
img_result = run_filter(
    make_request([el("0", LONG3000, content_type="image", type_="Figure")]),
    settings=FilterSettings(),
)
check_eq("I6 默认配置：3000 字符 image 元素原样通过（长度不变）",
         len(img_result.elements[0].text), 3000)
check_eq("I7 默认配置：image 的 stats.truncated == 0", img_result.stats.truncated, 0)
check("I8 默认配置：无 truncated 告警（不会把 chunk-service 的硬失败吞掉）",
      not any(w.detail.get("original_length") for w in img_result.warnings),
      f"warnings={[w.detail for w in img_result.warnings]}")

text_result = run_filter(make_request([el("0", LONG3000)]), settings=FilterSettings())
check_eq("I9 默认配置：3000 字符 text 元素原样通过",
         (len(text_result.elements[0].text), text_result.stats.truncated), (3000, 0))

table_result = run_filter(
    make_request([el("0", "<table><tr><td>" + LONG3000 + "</td></tr></table>",
                     content_type="table", metadata={"table_text": LONG3000})]),
    settings=FilterSettings(),
)
check_eq("I10 默认配置：3000 字符 table 元素原样通过（且硬校验通过、无告警）",
         (len(table_result.elements[0].text), table_result.stats.truncated,
          len(table_result.warnings)),
         (3000 + len("<table><tr><td></td></tr></table>"), 0, 0))
check_eq("I11 默认配置下三个元素的 truncated 计数全为 0",
         (img_result.stats.truncated, text_result.stats.truncated, table_result.stats.truncated),
         (0, 0, 0))

# ---- 显式开启后能力仍在 ----
capability = run_filter(make_request([el("0", LONG3000)]),
                        settings=FilterSettings(max_text_length=1200,
                                                skip_truncate_content_types=()))
check_eq("I12 显式 TEXT_MAX_LENGTH=1200 → 仍截断且 truncated == 1（能力没被删掉）",
         (len(capability.elements[0].text), capability.stats.truncated), (1200, 1))

# ---- 环境变量口径 ----
_env_names = ("INGEST_FILTER_TEXT_MAX_LENGTH", "INGEST_FILTER_MAX_TEXT_LENGTH")
_backup = {name: os.environ.get(name) for name in _env_names}


def _set_env(value: str | None, name: str = "INGEST_FILTER_TEXT_MAX_LENGTH") -> None:
    for key in _env_names:
        os.environ.pop(key, None)
    if value is not None:
        os.environ[name] = value
    reset_settings_cache()


try:
    _set_env(None)
    check_eq("I13 环境变量未设置 → 不截断", get_settings().truncation_enabled, False)
    _set_env("")
    check_eq("I14 INGEST_FILTER_TEXT_MAX_LENGTH 为空 → 不截断",
             (get_settings().max_text_length, get_settings().truncation_enabled), (None, False))
    _set_env("0")
    check_eq("I15 INGEST_FILTER_TEXT_MAX_LENGTH=0 → 不截断",
             (get_settings().max_text_length, get_settings().truncation_enabled), (None, False))
    _set_env("1200")
    check_eq("I16 INGEST_FILTER_TEXT_MAX_LENGTH=1200 → 开启截断（上限 1200）",
             (get_settings().max_text_length, get_settings().truncation_enabled), (1200, True))
    _set_env("1500", name="INGEST_FILTER_MAX_TEXT_LENGTH")
    check_eq("I17 旧的 INGEST_FILTER_MAX_TEXT_LENGTH 仍兼容（后向兼容）",
             (get_settings().max_text_length, get_settings().truncation_enabled), (1500, True))
    _set_env("1200")
    os.environ["INGEST_FILTER_MAX_TEXT_LENGTH"] = "9999"
    check_eq("I18 新变量名优先于旧变量名",
             get_settings().max_text_length, 1200)
finally:
    _set_env(None)
    for _name, _value in _backup.items():
        if _value is not None:
            os.environ[_name] = _value
    reset_settings_cache()

check_eq("I19 收尾：恢复默认后 truncation_enabled=False / 缓存已重置",
         (get_settings().truncation_enabled, get_settings().max_text_length), (False, None))


# =========================================================================== #
# 汇总
# =========================================================================== #
section("汇总")
print(f"  PASS={_PASS}  FAIL={_FAIL}")
if _FAILED_NAMES:
    print("  失败项：")
    for name in _FAILED_NAMES:
        print(f"    - {name}")
    sys.exit(1)
print("  全部断言通过 ✅")
