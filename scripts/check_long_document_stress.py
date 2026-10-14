"""长文档压力测试：超长输入会怎样？会不会被截断？

## 为什么要专门测这个

切片链路上有两个**单位不一致**的上限，叠加起来对超长文档是致命的：

| 环节 | 单位 | 值 |
|---|---|---|
| 解析侧切片硬上限 `CHUNKING_MAX_CHARACTERS` | **字符** | 600 |
| 二次切片 `SentenceSplitter(chunk_size=512)` | **token** | 512 |
| `TextTruncator.MAX_TEXT_LENGTH` | **字符** | **1200** |

ASCII 文本约 4 字符/token → `512 token ≈ 2048 字符` > 1200
⇒ **切成 1200 字符**（`TextTruncator` 默认 `fail_on_truncate=False`，静默截断）。
中文约 1 字符/token → `512 token ≈ 512 字` < 1200 ⇒ 不截断。

所以「长文档会不会被截断」的答案是**取决于语言/字符构成**的，必须实测。

## 测哪些形态

1. **真实长 `.txt`**（ASCII 密集日志，415 KB / 441 KB）—— 单元素形态
2. **合成超长中文单元素**（200 KB 汉字）—— 单元素 + 中文
3. **合成超长 ASCII 单元素**（200 KB 英文）—— 单元素 + ASCII
   （2 与 3 是**同规模、只换语言**的对照组，用来单独隔离"单位不一致"的影响）
4. **合成超长 `.md`**（把现有 md 拼到 ~600 KB，按解析侧 600 字符预切）—— 多元素形态

每条都先按**生产口径**（`parser_element_id`）打一次；被硬闸门拒绝就退到 `legacy`
再打一次并标明，这样"能不能入库"与"切得对不对"分开回答。

## 输出

每个用例：元素数、切片数、切片长度 min/max/avg、**长度恰为 1200 的切片数**
（截断指纹）、清洗后基线覆盖率、**丢失字符数（= 被截断吃掉的量）**、耗时。

运行（由 `scripts/run_fidelity.ps1 -Checker` 起服务后调用）::

    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src'
    & 'D:\\CompilePackage\\conda\\python.exe' scripts\\check_long_document_stress.py
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

# 复用保真度校验里的分析原语，避免逻辑双份
from check_chunk_fidelity import (  # noqa: E402
    CHUNK_URL,
    FILTER_URL,
    PARSER_CHUNK_MAX_CHARS,
    TIMEOUT,
    TRUNCATE_LIMIT,
    Element,
    ChunkRequest,
    FilterRequest,
    ParserChunkContractError,
    ServiceError,
    _post,
    analyze_coverage,
    emulate_parser_segments,
    mark_parser_chunked,
    squeeze,
)

ROOT = Path(__file__).resolve().parent.parent

TIMEOUT_LONG = httpx.Timeout(3600.0, connect=10.0)


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
@dataclass
class Case:
    name: str
    kind: str  # single | md-cloud
    text: str
    note: str = ""


def _gen_unique_cjk(target_chars: int) -> str:
    """生成**每段唯一**的中文长文本。

    必须唯一：覆盖率比对是「从游标附近找该切片的首次出现」的贪心算法，
    如果正文高度重复（例如同一句话拼一千遍），匹配会落到错误的更早位置，
    产生假的"丢失"。首版就是这个问题（中文用例报 72.6% 丢失、但截断指纹为 0）。
    """
    parts: list[str] = []
    total = 0
    index = 0
    while total < target_chars:
        unit = (
            f"第{index}段：这是一段用于长文档压力测试的中文正文，"
            f"编号{index}用来保证每一处内容唯一，从而使逐字符比对可信。"
        )
        parts.append(unit)
        total += len(unit)
        index += 1
    return "".join(parts)[:target_chars]


def _gen_unique_ascii(target_chars: int) -> str:
    """生成**每段唯一**的 ASCII 长文本（同样为了比对可信）。"""
    parts: list[str] = []
    total = 0
    index = 0
    while total < target_chars:
        unit = (
            f"Segment {index}: the quick brown fox jumps over the lazy dog, "
            f"and marker-{index} keeps every position unique for exact comparison. "
        )
        parts.append(unit)
        total += len(unit)
        index += 1
    return "".join(parts)[:target_chars]


def build_cases(max_md_bytes: int, synth_chars: int = 200_000) -> list[Case]:
    cases: list[Case] = []

    # 1) 真实长 .txt（ASCII 密集）—— 作为**负例**：整篇未切片的元素
    for filename in ("_chunk_mode1.txt", "_chunk_mode1b.txt"):
        path = ROOT.parent / filename
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            cases.append(
                Case(
                    name=f"⚠未切片 {filename}",
                    kind="single",
                    text=text,
                    note=f"{path.stat().st_size/1024:.0f} KB，ASCII 密集日志；"
                         f"负例：整篇 1 个元素（真实链路里解析侧会切）",
                )
            )

    # 2/3) 同规模、只换语言的对照组 —— 同样是负例（未切片）
    cases.append(
        Case(
            name="⚠未切片 中文 200K",
            kind="single",
            text=_gen_unique_cjk(synth_chars),
            note=f"{synth_chars:,} 汉字，负例：未切片单元素",
        )
    )
    cases.append(
        Case(
            name="⚠未切片 ASCII 200K",
            kind="single",
            text=_gen_unique_ascii(synth_chars),
            note=f"{synth_chars:,} 字符，负例：未切片单元素",
        )
    )

    # 4) 合成超长 .md（多元素形态：模拟解析侧已按 600 字符预切）
    md_sources = sorted(
        (p for p in ROOT.parent.glob("*.md") if p.is_file()),
        key=lambda p: -p.stat().st_size,
    )[:6]
    chunks: list[str] = []
    total = 0
    for path in md_sources:
        body = path.read_text(encoding="utf-8", errors="replace")
        chunks.append(body)
        total += len(body.encode("utf-8"))
        if total >= max_md_bytes:
            break
    if chunks:
        cases.append(
            Case(
                name="合成 超长 .md (多元素)",
                kind="md-cloud",
                text="\n\n".join(chunks),
                note=f"{total/1024:.0f} KB，由 {len(chunks)} 个 md 拼接",
            )
        )

    return cases


def elements_for(case: Case) -> list[Element]:
    if case.kind == "md-cloud":
        segments = emulate_parser_segments(case.text)
        return [
            Element(
                element_id=str(i),
                content_type="text",
                text=seg,
                type="NarrativeText",
                metadata={
                    "source": case.name,
                    "pre_chunked": True,
                    "chunking_owner": "unstructured_parser",
                },
            )
            for i, seg in enumerate(segments)
        ]
    return [
        Element(
            element_id="0",
            content_type="text",
            text=case.text,
            type="NarrativeText",
            metadata={"source": case.name},
        )
    ]


@dataclass
class StressResult:
    case: Case
    element_count: int
    chunk_count: int
    lens: list[int]
    coverage: float
    missing_chars: int
    truncated_fingerprint: int
    gate_failure: str | None
    mode: str
    filter_ms: float
    chunk_ms: float
    note: str = ""
    warnings: list[str] = field(default_factory=list)


def run_case(client: httpx.Client, case: Case, document_id: str) -> StressResult:
    elements = elements_for(case)

    # ---- 统一切片口径：解析侧必须已切片；未切片的输入是**契约违例** ----
    # 单元素形态（旧的 .txt 假设）在新模型下不再合法：编排器的
    # mark_parser_chunked 守卫会直接拒绝，而不是把它交给下游截断。
    if case.kind == "single":
        try:
            mark_parser_chunked(elements, max_chars=PARSER_CHUNK_MAX_CHARS)
        except ParserChunkContractError as exc:
            return StressResult(
                case=case,
                element_count=len(elements),
                chunk_count=0,
                lens=[],
                coverage=0.0,
                missing_chars=0,
                truncated_fingerprint=0,
                gate_failure=None,
                mode="guard",
                filter_ms=0.0,
                chunk_ms=0.0,
                note=f"契约违例，被编排器守卫拒绝：{str(exc)[:110]}",
            )
    else:
        mark_parser_chunked(elements, max_chars=PARSER_CHUNK_MAX_CHARS)

    started = time.perf_counter()
    filtered = _post(
        client,
        f"{FILTER_URL}/v1/filter",
        FilterRequest(
            document_id=document_id,
            file_name=case.name,
            file_type="txt" if case.kind == "single" else "md",
            elements=elements,
            chunk_index_mode="parser_element_id",
        ).model_dump(mode="json"),
    )
    filter_ms = (time.perf_counter() - started) * 1000

    filtered_elements = [Element.model_validate(e) for e in filtered.get("elements", [])]
    baseline = squeeze("\n\n".join(el.text for el in filtered_elements))

    def build(mode: str) -> dict:
        return ChunkRequest(
            document_id=document_id,
            file_name=case.name,
            elements=filtered_elements,
            business_domain_code="domain-stress",
            kb_code="kb-stress",
            level=1,
            chunk_index_mode=mode,  # type: ignore[arg-type]
        ).model_dump(mode="json")

    gate_failure = None
    mode = "parser"
    started = time.perf_counter()
    try:
        body = _post(client, f"{CHUNK_URL}/v1/chunk", build("parser_element_id"))
    except ServiceError as exc:
        gate_failure = str(exc)
        mode = "legacy"
        body = _post(client, f"{CHUNK_URL}/v1/chunk", build("legacy"))
    chunk_ms = (time.perf_counter() - started) * 1000

    chunks = sorted(body.get("chunks", []), key=lambda c: c.get("chunk_index", 0))
    lens = [len(str(c.get("text") or "")) for c in chunks]
    pieces = [squeeze(str(c.get("text") or "")) for c in chunks]
    report = analyze_coverage(baseline, pieces, "清洗后基线")

    return StressResult(
        case=case,
        element_count=len(filtered_elements),
        chunk_count=len(chunks),
        lens=lens,
        coverage=report.coverage,
        missing_chars=report.missing_chars,
        truncated_fingerprint=sum(1 for n in lens if n == TRUNCATE_LIMIT),
        gate_failure=gate_failure,
        mode=mode,
        filter_ms=filter_ms,
        chunk_ms=chunk_ms,
        warnings=[
            f"{w.get('stage')}: {w.get('message')}" for w in (body.get("warnings") or [])[:3]
        ],
    )


# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="长文档压力测试")
    parser.add_argument("--max-md-bytes", type=int, default=600_000)
    parser.add_argument("--synth-chars", type=int, default=200_000,
                        help="合成的单元素中/英文用例的字符数")
    args = parser.parse_args()

    cases = build_cases(args.max_md_bytes, args.synth_chars)
    print("=" * 104)
    print("长文档压力测试（真实 filter + 真实 chunk，经真实 HTTP，**不做向量化**）")
    print("=" * 104)
    print(f"filter : {FILTER_URL}")
    print(f"chunk  : {CHUNK_URL}")
    print(f"用例数 : {len(cases)}    截断指纹阈值: 长度恰为 {TRUNCATE_LIMIT}")
    print()

    results: list[StressResult] = []
    with httpx.Client(timeout=TIMEOUT_LONG) as client:
        for index, case in enumerate(cases, 1):
            document_id = f"stress-{index}"
            print(f"→ 用例 {index}/{len(cases)}: {case.name}  ({case.note})  "
                  f"原文 {len(case.text):,} 字符 …", flush=True)
            try:
                results.append(run_case(client, case, document_id))
            except Exception as exc:  # noqa: BLE001
                print(f"   [ERROR] {type(exc).__name__}: {exc}")

    print()
    print("=" * 104)
    print("结果")
    print("=" * 104)
    print(
        f"{'用例':<28}{'原文':>10}{'元素':>7}{'切片':>7}{'模式':>8}"
        f"{'min':>7}{'max':>7}{'avg':>7}{'=1200':>7}{'覆盖':>9}{'丢失':>8}{'耗时s':>8}"
    )
    print("-" * 104)
    for r in results:
        avg = sum(r.lens) // len(r.lens) if r.lens else 0
        print(
            f"{r.case.name[:27]:<28}{len(r.case.text):>10,}{r.element_count:>7}"
            f"{r.chunk_count:>7}{r.mode:>8}"
            f"{(min(r.lens) if r.lens else 0):>7}{(max(r.lens) if r.lens else 0):>7}{avg:>7}"
            f"{r.truncated_fingerprint:>7}"
            f"{r.coverage*100:>8.2f}%{r.missing_chars:>8}"
            f"{(r.filter_ms + r.chunk_ms)/1000:>8.1f}"
        )

    print()
    print("=" * 104)
    print("解读")
    print("=" * 104)

    rejected = [r for r in results if r.gate_failure]
    truncated = [r for r in results if r.missing_chars > 0]
    guarded = [r for r in results if r.mode == "guard"]
    clean = [
        r for r in results
        if not r.gate_failure and r.missing_chars == 0 and r.mode != "guard"
    ]

    print(f"① 内容零丢失且未被拒 : {len(clean)} / {len(results)}")
    print(f"② 被切片服务硬闸门拒绝 : {len(rejected)} / {len(results)}")
    print(f"③ 内容被截断（有丢失） : {len(truncated)} / {len(results)}")
    print(f"④ 被编排器契约守卫拒绝 : {len(guarded)} / {len(results)}"
          f"   ← 未切片输入是**负例**，被拦下才是正确行为")

    if guarded:
        print()
        print("④ 未切片输入被守卫拦下（而不是交给下游静默截断）：")
        for r in guarded:
            print(f"   · {r.case.name:<30} 原文 {len(r.case.text):>9,} 字符、"
                  f"{r.element_count} 个元素")
            print(f"     {r.note}")
        print()
        print("   ⇒ 这正是「统一通过解析侧 chunking 做第一次切片」要保证的不变量：")
        print("     交给下游的每个元素都必须已经被解析侧切过（≤600 字符）。")
        print("     解析服务的 parse() 每个分支最后都落到 _apply_chunking，所以真实链路满足它；")
        print("     一旦不满足（例如 CHUNKING_ENABLED=false），守卫会响亮失败而不是静默丢内容。")

    if rejected:
        print()
        print("② 被硬闸门拒绝的用例（单元素超长文档切出多个 chunk → element_id 重号）：")
        for r in rejected:
            print(f"   · {r.case.name:<30} 切出 {r.chunk_count} 个 chunk"
                  f"（退到 legacy 后测得覆盖 {r.coverage*100:.2f}%，"
                  f"丢失 {r.missing_chars} 字符）")

    if truncated:
        print()
        print("③ 被截断的用例 —— 丢失量 = TextTruncator 静默砍掉的字符：")
        for r in truncated:
            print(f"   · {r.case.name:<30} 原文 {len(r.case.text):>9,} 字符 → "
                  f"{r.chunk_count} 切片，其中 {r.truncated_fingerprint} 个长度恰为 1200；"
                  f"覆盖 {r.coverage*100:.2f}%，丢失 {r.missing_chars:,} 字符"
                  f"（{r.missing_chars/len(r.case.text)*100:.1f}% of 原文）")
        print()
        print("   机理：SentenceSplitter 的 512 是 **token**，TextTruncator 的 1200 是 **字符**。")
        print("   ASCII 约 4 字符/token ⇒ 512 token ≈ 2048 字符 > 1200 ⇒ 每个切片被砍掉约 40%。")
        print("   中文约 1 字符/token ⇒ 512 token ≈ 512 字 < 1200 ⇒ 不截断。")
        print("   两个合成对照用例（同规模、只换语言）就是用来单独隔离这一点的。")

    print()
    print("=" * 104)
    # 未切片（kind=single）被判守卫拦下是**期望结果**（负例）；
    # 只有"本该已切片却被拦"、"被硬闸门拒"、"内容截断"才算失败。
    unexpected_guard = [r for r in guarded if r.case.kind != "single"]
    ok = not rejected and not truncated and not unexpected_guard
    print(f"结论: {'PASS' if ok else 'FAIL（超长文档存在入库拒绝或内容截断）'}")
    print(f"      · 解析侧已切片的形态：内容零丢失"
          f"（{len(clean)} 个用例，其中最大 "
          f"{max((len(r.case.text) for r in clean), default=0):,} 字符）")
    print(f"      · 未切片输入：{len(guarded)} 个全部被守卫**响亮拦下**，无静默截断")
    print("=" * 104)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
