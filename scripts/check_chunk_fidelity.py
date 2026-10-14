"""切片保真度校验：**不做向量化**，只验"切完的 chunk 与原文是否一致"。

## 它在验什么

对每个文档，把内容送进**真实的** filter-service 与**真实的** chunk-service
（经真实 HTTP，各自独立进程），再把产出的 chunk 按 `chunk_index` 拼回去与原文对比，
量化四件事：

1. **覆盖率** —— 原文有多少字符被 chunk 覆盖到（丢内容 = 覆盖率 < 100%）
2. **丢失片段** —— 具体哪几段原文没有任何 chunk 覆盖，附片段预览
3. **重复量** —— 重叠（overlap）造成的重复字符数（**预期内**，单独统计）
4. **贴不回的 chunk** —— chunk 里有、原文里找不到的文本（改写/臆造）

## 两条基线，用来分离"清洗"与"切片"的影响

* **原始基线**：直接与文件原文比。差距里混着 `TextCleaner` 的规范化（空格折叠等）
* **清洗后基线**：与「过滤服务输出的元素正文拼接」比 —— 那正是切片阶段的输入。
  这条基线下的任何丢失/贴不回**只可能来自切片与截断**，是真正要盯的那一项

## 为什么走 HTTP 而不是同进程导入

filter-service 与 chunk-service **都叫 `app` 包**，且 filter 的
`app/domain/service.py:121` 有一句**运行时解析的相对导入**
`from ..settings import get_settings`，因此两者无法在同一进程里共存
（换出 `sys.modules` 会被解析到另一家的 `app.settings`）。
走 HTTP 既回避了这个问题，也更贴近生产形态。

## 不做向量化

`embed-service` 完全不参与；载荷与向量不在本脚本范围内。

## 运行

先起两个服务（`scripts/run_fidelity.ps1` 会自动做）：

    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src'
    & 'D:\\CompilePackage\\conda\\python.exe' scripts\\check_chunk_fidelity.py

环境变量 `FIDELITY_FILTER_URL` / `FIDELITY_CHUNK_URL` 可覆盖地址。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS_SRC = ROOT / "packages" / "ingest_contracts" / "src"
if str(CONTRACTS_SRC) not in sys.path:
    sys.path.insert(0, str(CONTRACTS_SRC))

from ingest_contracts import (  # noqa: E402
    ChunkRequest,
    Element,
    FilterRequest,
    ParserChunkContractError,
    mark_parser_chunked,
)

# 统一切片口径（默认开）：模拟编排器在解析边界做的归一化 ——
# 解析服务对所有格式都已 `_apply_chunking`，这里补齐 `pre_chunked` 标记，
# 使切片只发生一次、下游不再二次切片。
# `--no-unify` 可回到旧口径用于对比（会重现 .txt 被拒 / ASCII 被截断）。
UNIFY_PARSER_CHUNKING = True

FILTER_URL = (os.getenv("FIDELITY_FILTER_URL") or "http://127.0.0.1:18002").rstrip("/")
CHUNK_URL = (os.getenv("FIDELITY_CHUNK_URL") or "http://127.0.0.1:18003").rstrip("/")

# 重叠容差：overlap=100 **token**（中文约 1 token/字、英文约 4 字符/token）
OVERLAP_SLACK = 400
# TextTruncator 上限：chunk 长度正好等于它，就高度可疑"被截断吃掉了内容"
TRUNCATE_LIMIT = 1200
# 模拟解析侧切片硬上限（CHUNKING_MAX_CHARACTERS=600，**字符**）
EMULATED_PARSER_CAP = 600
# 契约守卫阈值：解析侧返回的元素不应超过它（见 mark_parser_chunked 的校验）
PARSER_CHUNK_MAX_CHARS = EMULATED_PARSER_CAP

TIMEOUT = httpx.Timeout(600.0, connect=10.0)


# --------------------------------------------------------------------------- #
# 元素构造（尽量贴近真实解析侧的输出）
# --------------------------------------------------------------------------- #
def _split_long_block(block: str, cap: int) -> list[str]:
    out: list[str] = []
    buf = ""
    for line in block.split("\n"):
        if len(line) > cap:
            if buf:
                out.append(buf)
                buf = ""
            out.extend(line[i : i + cap] for i in range(0, len(line), cap))
            continue
        candidate = f"{buf}\n{line}" if buf else line
        if len(candidate) > cap and buf:
            out.append(buf)
            buf = line
        else:
            buf = candidate
    if buf:
        out.append(buf)
    return out


def emulate_parser_segments(text: str, cap: int = EMULATED_PARSER_CAP) -> list[str]:
    """模拟解析侧语义切片：按空行分块再贪心打包到 <= cap。

    只用于 `.md`：真实解析服务对 md 做标题感知切片并打 `pre_chunked`，
    本机跑不起那个服务（需 Python 3.14 + unstructured 全家桶），
    所以按它的硬上限做等价近似。
    """
    segments: list[str] = []
    buf = ""
    for raw_block in re.split(r"\n\s*\n", text):
        block = raw_block.strip("\n")
        if not block:
            continue
        pieces = _split_long_block(block, cap) if len(block) > cap else [block]
        for piece in pieces:
            candidate = f"{buf}\n\n{piece}" if buf else piece
            if buf and len(candidate) > cap:
                segments.append(buf)
                buf = piece
            else:
                buf = candidate
    if buf:
        segments.append(buf)
    return segments


def build_elements(path: Path, text: str) -> tuple[list[Element], str]:
    """构造"解析侧会交给下游的元素"，返回 (elements, 说明)。

    **统一切片口径下所有格式都走解析侧切片**：真实解析服务的 ``parse()`` 每个分支
    （pdf / 图片 / doc / docx / ppt / md / txt / xlsx / else）最后都落到
    ``_apply_chunking``，所以对任何扩展名，交给下游的都应该是 ≤600 字符的**最终切片**。

    早先本函数把非 md 文件建成"整篇一个元素"，那是**旧口径**下的假设
    （主服务对 .txt 走本地 ``parse_txt`` 不切片）；统一之后不再成立，
    而且会造成"未切片的元素被误标 pre_chunked → 静默截断到 1200"的假象。
    """
    segments = emulate_parser_segments(text)
    return (
        [
            Element(
                element_id=str(i),
                content_type="text",
                text=seg,
                type="NarrativeText",
                metadata={
                    "source": path.name,
                    # 真实解析服务对 md/ppt 打这两个标记；这里统一模拟"已切片"，
                    # 与编排器的 mark_parser_chunked 归一化结果一致
                    "pre_chunked": True,
                    "chunking_owner": "unstructured_parser",
                },
            )
            for i, seg in enumerate(segments)
        ],
        f"模拟解析侧切片(cap={EMULATED_PARSER_CAP}, pre_chunked=True)",
    )


# --------------------------------------------------------------------------- #
# 归一化与覆盖分析
# --------------------------------------------------------------------------- #
_WS_RE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """折叠空白为单空格并 strip（用于展示与片段定位）。"""
    return _WS_RE.sub(" ", text or "").strip()


def squeeze(text: str) -> str:
    """**去掉所有空白**。

    这是严格的比对口径：链路本身就会规范化空白（`TextCleaner` 折叠空格、
    元素之间用 `\\n\\n` 拼接），所以按空白敏感的字符串比会把"元素边界上的一个空格"
    误报成内容丢失 —— 本轮实测就是这么产生 569 个假阳性丢失的。
    去掉空白后，任何差异都只能是真正的**字符级**内容差异。
    """
    return _WS_RE.sub("", text or "")


@dataclass
class CoverageReport:
    baseline_name: str
    baseline_len: int = 0
    covered: int = 0
    missing_spans: list[tuple[int, int]] = field(default_factory=list)
    unmatched_chunks: list[tuple[int, str]] = field(default_factory=list)
    duplicated: int = 0

    @property
    def missing_chars(self) -> int:
        return sum(end - start for start, end in self.missing_spans)

    @property
    def coverage(self) -> float:
        return 1.0 if not self.baseline_len else self.covered / self.baseline_len


def analyze_coverage(
    baseline: str,
    pieces: list[str],
    name: str,
    *,
    window: int = 8192,
) -> CoverageReport:
    """贪心左到右覆盖：把 pieces 依次贴回 baseline。

    * 允许向后回退 `OVERLAP_SLACK` 个字符再找 —— 才能容纳 splitter 的 overlap 续块
    * 整块贴不回时按"最长公共前缀"记账，剩下的算多出内容（改写/臆造）

    **性能注意**：朴素的 `baseline.find(piece, cursor-slack)` 对 10 MB 文档、
    上万个切片会退化成"每块全量扫描 baseline"（O(N·M)），那时测到的是本脚本而不是链路。
    因此先用**有界窗口**搜索（真正的匹配只可能落在游标附近），窗口内找不到才退回全量搜索。
    有界窗口的宽度要能容纳"截断造成的空洞"（实测单块最多丢 ~850 字符）。
    """
    report = CoverageReport(baseline_name=name, baseline_len=len(baseline))
    cursor = 0
    for index, piece in enumerate(pieces):
        if not piece:
            continue
        low = max(0, cursor - OVERLAP_SLACK)
        high = min(len(baseline), cursor + len(piece) + window)
        found = baseline.find(piece, low, high)
        if found == -1:
            found = baseline.find(piece, low)  # 罕见：空洞超出窗口
        if found != -1:
            if found > cursor:
                report.missing_spans.append((cursor, found))
            elif found < cursor:
                report.duplicated += cursor - found
            cursor = found + len(piece)
            continue

        rest = baseline[cursor:]
        lcp = 0
        for a, b in zip(piece, rest):
            if a != b:
                break
            lcp += 1
        report.unmatched_chunks.append((index, piece[:80]))
        cursor += lcp

    if cursor < len(baseline):
        report.missing_spans.append((cursor, len(baseline)))
    report.covered = report.baseline_len - report.missing_chars
    return report


# --------------------------------------------------------------------------- #
# 单文档处理（两个阶段都走真实 HTTP）
# --------------------------------------------------------------------------- #
@dataclass
class DocResult:
    path: Path
    note: str
    raw_len: int
    element_count: int
    chunk_count: int
    chunk_lens: list[int]
    raw_report: CoverageReport
    cleaned_report: CoverageReport
    truncated_suspects: int
    gate_failure: str | None = None      # parser_element_id 模式被拒的原因
    fallback_mode: str | None = None     # 为测内容保真而退到的模式
    warnings: list[str] = field(default_factory=list)


class ServiceError(RuntimeError):
    pass


def _post(client: httpx.Client, url: str, payload: dict) -> dict:
    response = client.post(url, json=payload)
    if response.status_code >= 400:
        raise ServiceError(f"{url} HTTP {response.status_code}: {response.text[:300]}")
    body = response.json()
    if not isinstance(body, dict):
        raise ServiceError(f"{url} 响应不是 JSON 对象")
    if body.get("status") == "failed":
        raise ServiceError(f"{url} 业务失败: {body.get('message') or body}")
    return body


def process_document(client: httpx.Client, path: Path) -> DocResult:
    text = path.read_text(encoding="utf-8", errors="replace")
    elements, note = build_elements(path, text)
    if UNIFY_PARSER_CHUNKING:
        changed = mark_parser_chunked(elements)
        note += f"；统一切片口径：新标注 pre_chunked {changed}/{len(elements)}"
    else:
        note += "；⚠️ 旧口径（未统一标注，下游会二次切片）"
    document_id = f"fidelity-{abs(hash(path.name)) % 10**8}"

    # ---- 真实过滤服务 ----
    filtered_body = _post(
        client,
        f"{FILTER_URL}/v1/filter",
        FilterRequest(
            document_id=document_id,
            file_name=path.name,
            file_type=path.suffix.lstrip("."),
            elements=elements,
            chunk_index_mode="parser_element_id",
        ).model_dump(mode="json"),
    )
    filtered_elements = [Element.model_validate(e) for e in filtered_body.get("elements", [])]

    # ---- 清洗后基线 = 过滤服务输出元素的正文拼接（正是切片阶段的输入）----
    cleaned_baseline = squeeze("\n\n".join(el.text for el in filtered_elements))

    # ---- 真实切片服务 ----
    # 先按生产口径（parser_element_id）试；若被硬闸门拒绝，再退到 legacy 模式
    # **仅用于把内容保真度测出来** —— 这样"能不能入库"与"切得对不对"能分开回答。
    def _build(mode: str) -> dict:
        return ChunkRequest(
            document_id=document_id,
            file_name=path.name,
            elements=filtered_elements,
            business_domain_code="domain-fidelity",
            kb_code="kb-fidelity",
            level=1,
            chunk_index_mode=mode,  # type: ignore[arg-type]
        ).model_dump(mode="json")

    gate_failure: str | None = None
    fallback_mode: str | None = None
    try:
        chunked = _post(client, f"{CHUNK_URL}/v1/chunk", _build("parser_element_id"))
    except ServiceError as exc:
        gate_failure = str(exc)
        fallback_mode = "legacy"
        chunked = _post(client, f"{CHUNK_URL}/v1/chunk", _build("legacy"))

    chunks = sorted(chunked.get("chunks", []), key=lambda c: c.get("chunk_index", 0))
    pieces = [squeeze(str(c.get("text") or "")) for c in chunks]
    chunk_lens = [len(str(c.get("text") or "")) for c in chunks]

    return DocResult(
        path=path,
        note=note,
        raw_len=len(squeeze(text)),
        element_count=len(filtered_elements),
        chunk_count=len(chunks),
        chunk_lens=chunk_lens,
        raw_report=analyze_coverage(squeeze(text), pieces, "原始基线"),
        cleaned_report=analyze_coverage(cleaned_baseline, pieces, "清洗后基线"),
        truncated_suspects=sum(1 for n in chunk_lens if n >= TRUNCATE_LIMIT),
        gate_failure=gate_failure,
        fallback_mode=fallback_mode,
        warnings=[
            f"{w.get('stage')}: {w.get('message')}"
            for w in (chunked.get("warnings") or [])[:5]
        ],
    )


# --------------------------------------------------------------------------- #
DEFAULT_FILES = [
    ROOT.parent / "切片测试样例.txt",
    ROOT.parent / "_chunk_mode2.txt",
    ROOT.parent / "Milvus数据存取与双路召回实现指引.md",
    ROOT.parent / "检索知识库密级设计.md",
    ROOT / "README.md",
    ROOT / "docs" / "04-验证记录.md",
]


def discover(files: list[str], max_bytes: int) -> list[Path]:
    candidates = [Path(f) for f in files] if files else list(DEFAULT_FILES)
    if not files:
        extra = [
            p
            for pattern in ("*.md", "*.txt", "*.mmd")
            for p in ROOT.parent.glob(pattern)
            if p.is_file()
        ]
        candidates.extend(sorted(extra, key=lambda p: p.stat().st_size))

    seen: set[Path] = set()
    result: list[Path] = []
    for path in candidates:
        try:
            path = path.resolve()
        except OSError:
            continue
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        if path.stat().st_size > max_bytes:
            continue
        result.append(path)
    return result


def probe(client: httpx.Client, base: str, label: str) -> str:
    try:
        body = client.get(f"{base}/health").json()
        return f"{label}: {json.dumps(body, ensure_ascii=False)[:160]}"
    except Exception as exc:  # noqa: BLE001
        return f"{label}: 不可用（{type(exc).__name__}: {exc}）"


def main() -> int:
    parser = argparse.ArgumentParser(description="切片保真度校验（不做向量化）")
    parser.add_argument("--file", action="append", default=[], help="指定文档，可重复")
    parser.add_argument("--max-bytes", type=int, default=300_000, help="单文件大小上限")
    parser.add_argument("--no-unify", action="store_true",
                        help="关闭统一切片口径（回到解析侧+主服务两次切片，用于对比）")
    args = parser.parse_args()

    global UNIFY_PARSER_CHUNKING
    UNIFY_PARSER_CHUNKING = not args.no_unify

    docs = discover(args.file, args.max_bytes)
    print("=" * 100)
    print("切片保真度校验（真实 filter + 真实 chunk，经真实 HTTP，**不做向量化**）")
    print("=" * 100)
    print(f"切片口径: "
          f"{'统一（解析侧一次切片，下游不二次切片）' if UNIFY_PARSER_CHUNKING else '旧口径（两次切片）'}")
    print(f"filter : {FILTER_URL}    {probe(httpx.Client(timeout=TIMEOUT), FILTER_URL, 'health')}")
    print(f"chunk  : {CHUNK_URL}    {probe(httpx.Client(timeout=TIMEOUT), CHUNK_URL, 'health')}")
    print(f"文档数: {len(docs)}   单文件上限: {args.max_bytes/1000:.0f} KB")
    print()

    results: list[DocResult] = []
    failures: list[tuple[Path, str]] = []
    with httpx.Client(timeout=TIMEOUT) as client:
        for path in docs:
            try:
                results.append(process_document(client, path))
            except Exception as exc:  # noqa: BLE001
                failures.append((path, f"{type(exc).__name__}: {exc}"))

    if not results and not failures:
        print("没有可处理的文档")
        return 1

    print("比对口径：**去除所有空白后**逐字符比对（空白由链路规范化，不算内容）")
    print("模式说明：parser = 生产口径（parser_element_id）；legacy! = 生产口径被拒，"
          "退到 legacy 仅为测内容保真")
    print()
    print(
        f"{'文档':<34}{'字符':>8}{'元素':>6}{'切片':>6}{'模式':>9}"
        f"{'原始覆盖':>10}{'清洗后覆盖':>12}{'差异':>7}{'重复':>7}{'截断?':>7}"
    )
    print("-" * 100)
    for r in results:
        mode = "legacy!" if r.gate_failure else "parser"
        print(
            f"{r.path.name[:33]:<34}{r.raw_len:>8}{r.element_count:>6}{r.chunk_count:>6}"
            f"{mode:>9}"
            f"{r.raw_report.coverage*100:>9.2f}%{r.cleaned_report.coverage*100:>11.2f}%"
            f"{r.cleaned_report.missing_chars:>7}{r.cleaned_report.duplicated:>7}"
            f"{r.truncated_suspects:>7}"
        )

    total_raw = sum(r.raw_len for r in results)
    total_missing_raw = sum(r.raw_report.missing_chars for r in results)
    total_missing_clean = sum(r.cleaned_report.missing_chars for r in results)
    total_dup = sum(r.cleaned_report.duplicated for r in results)
    total_unmatched = sum(len(r.cleaned_report.unmatched_chunks) for r in results)
    total_trunc = sum(r.truncated_suspects for r in results)

    rejected = [r for r in results if r.gate_failure]

    print()
    print("=" * 100)
    print("汇总")
    print("=" * 100)
    if results:
        total_raw = sum(r.raw_len for r in results)
        total_missing_raw = sum(r.raw_report.missing_chars for r in results)
        total_missing_clean = sum(r.cleaned_report.missing_chars for r in results)
        total_dup = sum(r.cleaned_report.duplicated for r in results)
        total_unmatched = sum(len(r.cleaned_report.unmatched_chunks) for r in results)
        total_trunc = sum(r.truncated_suspects for r in results)
        print(f"可切片文档            : {len(results)}")
        print(f"原文总字符(去空白)    : {total_raw}")
        print(f"原始基线覆盖率        : {(total_raw-total_missing_raw)/total_raw*100:.2f}%"
              f"   （差异 {total_missing_raw} 字符 —— 含清洗的规范化改写）")
        print(f"清洗后基线覆盖率      : {(total_raw-total_missing_clean)/total_raw*100:.2f}%"
              f"   （差异 {total_missing_clean} 字符 —— **只可能来自切片/截断**）")
        print(f"重叠重复字符（预期内） : {total_dup}")
        print(f"贴不回原文的 chunk 数  : {total_unmatched}")
        print(f"疑似被截断的 chunk 数  : {total_trunc}（长度 >= {TRUNCATE_LIMIT}）")
    print(f"❌ 生产口径被硬闸门拒绝 : {len(rejected)}")

    if rejected:
        print()
        print("=" * 100)
        print("❌ 生产口径（parser_element_id）被**硬闸门拒绝**的文档 —— 整篇无法入库")
        print("=" * 100)
        print("机理：这些文档只产出 1 个元素；元素被切成 >1 个 chunk 时，所有 chunk 会继承")
        print("同一个 element_id → 触发「解析侧全局序号重复」硬闸门 → 整篇失败，且重试无解。")
        print("（同一条边界此前已由 scripts/check_chunk_behavior.py 第 12 组用 600 字中文锁定；")
        print("  这是**继承自原实现**的行为，不是本次拆分引入的。）")
        print("下表里的覆盖率是**退到 legacy 模式**测出来的，只回答「切得对不对」，不代表能入库。")
        print()
        for r in rejected:
            reason = (r.gate_failure or "").split("业务失败: ", 1)[-1]
            print(f"  ■ {r.path.name}  ({r.raw_len} 字符, 切成 {r.chunk_count} 个 chunk)")
            print(f"      {reason[:140]}")
            print(f"      内容保真（legacy 模式）: 清洗后覆盖 "
                  f"{r.cleaned_report.coverage*100:.2f}% / 差异 "
                  f"{r.cleaned_report.missing_chars} 字符")

    lossy = [
        r
        for r in results
        if r.cleaned_report.missing_chars or r.cleaned_report.unmatched_chunks
    ]

    # ---- 原始基线的差异：只想证明它来自"清洗的规范化改写"而不是"切片丢内容" ----
    raw_diff = sorted(
        (r for r in results if r.raw_report.missing_chars or r.raw_report.unmatched_chunks),
        key=lambda r: -(r.raw_report.missing_chars + len(r.raw_report.unmatched_chunks)),
    )[:3]
    if raw_diff:
        print()
        print("=" * 100)
        print("原始基线的差异样本（用于证明它们来自 TextCleaner 的规范化改写，而非切片丢失）")
        print("=" * 100)
        for r in raw_diff:
            print(f"\n■ {r.path.name}  原始基线覆盖率 {r.raw_report.coverage*100:.2f}%"
                  f"  差异 {r.raw_report.missing_chars} 字符"
                  f"  + {len(r.raw_report.unmatched_chunks)} 个 chunk 贴不回")
            raw_text = r.path.read_text(encoding="utf-8", errors="replace")
            raw_sq = squeeze(raw_text)
            for start, end in r.raw_report.missing_spans[:2]:
                print(f"  原文独有 [{start}:{end}] {raw_sq[start:end][:80]!r}")
            for index, head in r.raw_report.unmatched_chunks[:2]:
                print(f"  chunk#{index} 原文里没有的前 80 字: {head!r}")

    if lossy:
        print()
        print("=" * 100)
        print("⚠️ 切片环节造成字符级不一致的文档（清洗后基线）")
        print("=" * 100)
        for r in lossy:
            print(f"\n■ {r.path.name}   ({r.raw_len} 字符, {r.chunk_count} 切片)")
            print(f"  构建方式: {r.note}")
            if r.chunk_lens:
                print(f"  切片长度: min={min(r.chunk_lens)} max={max(r.chunk_lens)} "
                      f"avg={sum(r.chunk_lens)//len(r.chunk_lens)}")
            raw_sq = squeeze(r.path.read_text(encoding="utf-8", errors="replace"))
            for start, end in r.cleaned_report.missing_spans[:3]:
                print(f"  丢失 [{start}:{end}] ({end-start} 字符): "
                      f"{raw_sq[start:end][:120]!r}")
            for index, head in r.cleaned_report.unmatched_chunks[:3]:
                print(f"  chunk#{index} 贴不回原文: {head!r}")

    print()
    print("=" * 100)
    lossless = not lossy
    verdict = "PASS" if (not rejected and not failures and lossless) else "FAIL"
    print(f"结论: {verdict}")
    if rejected:
        print(f"      · {len(rejected)} 个文档在生产口径下被硬闸门拒绝（整篇无法入库）")
    if failures:
        print(f"      · {len(failures)} 个文档处理时发生非预期错误")
        for path, reason in failures[:5]:
            print(f"          {path.name}: {reason[:120]}")
    if lossy:
        print(f"      · {len(lossy)} 个文档在清洗后基线下仍有字符级差异")
    if verdict == "PASS":
        print(f"      · {len(results)} 个文档的 chunk 拼接后与原文（去空白）逐字符一致："
              f"无丢失、无臆造、无截断")
    print("=" * 100)
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
