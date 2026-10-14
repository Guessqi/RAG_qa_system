"""极端规模扫描：10 MB 级文档的**时间与内存拐点**在哪？

对两种形态分别做规模扫描，逐点记录：

* 各阶段耗时（filter / chunk）、总耗时
* 切片数、切片长度分布
* 覆盖率与丢失（沿用去空白的严格口径）
* **两个服务进程的当前工作集与累计峰值工作集**（PID 由 run_stress.ps1 经环境变量传入）

形态：

* ``single``  —— 整篇 1 个元素（= `.txt` 的真实形态）
* ``md``      —— 按解析侧 600 字符预切成 N 个元素（= pdf/docx/md/xlsx 的真实形态）

``single`` 形态在生产口径下会先被序号闸门拒绝（见 docs/04 第 6.9/6.10 节），
脚本随即退到 ``legacy`` 模式；因此它的耗时/内存数字反映的是"切片本身"的开销，
而"能不能入库"这一列会单独标注。

运行（由 run_stress.ps1 -ScaleMb 起服务后调用）::

    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src'
    & 'D:\\CompilePackage\\conda\\python.exe' scripts\\check_extreme_scale.py --max-mb 10
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field

import httpx

from check_chunk_fidelity import (  # noqa: E402
    CHUNK_URL,
    FILTER_URL,
    PARSER_CHUNK_MAX_CHARS,
    TRUNCATE_LIMIT,
    ChunkRequest,
    Element,
    FilterRequest,
    ParserChunkContractError,
    ServiceError,
    _post,
    analyze_coverage,
    emulate_parser_segments,
    mark_parser_chunked,
    squeeze,
)

TIMEOUT_SCALE = httpx.Timeout(7200.0, connect=10.0)
SEGMENT_CHARS = 600  # 解析侧 CHUNKING_MAX_CHARACTERS


# --------------------------------------------------------------------------- #
# 读取对端进程的内存（Windows：GetProcessMemoryInfo）
# --------------------------------------------------------------------------- #
def _read_memory_mb(pid: int) -> tuple[float, float] | None:
    """返回 (当前工作集 MB, 累计峰值工作集 MB)；失败返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return None
            mb = 1024.0 * 1024.0
            return (counters.WorkingSetSize / mb, counters.PeakWorkingSetSize / mb)
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def memory_line() -> str:
    parts: list[str] = []
    for label, env in (("filter", "STRESS_FILTER_PID"), ("chunk", "STRESS_CHUNK_PID")):
        raw = (os.getenv(env) or "").strip()
        if not raw.isdigit():
            parts.append(f"{label}=n/a")
            continue
        got = _read_memory_mb(int(raw))
        parts.append(
            f"{label}=n/a" if got is None else f"{label}={got[0]:.0f}MB(峰{got[1]:.0f}MB)"
        )
    return "  ".join(parts)


# --------------------------------------------------------------------------- #
# 语料（必须位置唯一，否则覆盖率比对不可信 —— 见 docs/04 第 6.10 节）
# --------------------------------------------------------------------------- #
def gen_unique_ascii(target_chars: int) -> str:
    parts: list[str] = []
    total = 0
    index = 0
    while total < target_chars:
        unit = (
            f"Line {index}: payload marker-{index} the quick brown fox jumps over "
            f"the lazy dog while marker-{index} keeps this position unique. "
        )
        parts.append(unit)
        total += len(unit)
        index += 1
    return "".join(parts)[:target_chars]


# --------------------------------------------------------------------------- #
@dataclass
class ScalePoint:
    shape: str
    size_mb: float
    chars: int
    elements: int
    chunks: int
    mode: str
    lens: list[int]
    coverage: float
    missing: int
    truncated_fingerprint: int
    filter_ms: float
    chunk_ms: float
    request_kb: float
    response_kb: float
    memory_before: str
    memory_after: str
    error: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def total_s(self) -> float:
        return (self.filter_ms + self.chunk_ms) / 1000.0


def build_elements(shape: str, text: str, name: str) -> list[Element]:
    if shape == "md":
        segments = emulate_parser_segments(text, SEGMENT_CHARS)
        return [
            Element(
                element_id=str(i),
                content_type="text",
                text=seg,
                type="NarrativeText",
                metadata={
                    "source": name,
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
            text=text,
            type="NarrativeText",
            metadata={"source": name},
        )
    ]


def run_point(client: httpx.Client, shape: str, size_mb: float, document_id: str) -> ScalePoint:
    chars = int(size_mb * 1_000_000)
    text = gen_unique_ascii(chars)
    elements = build_elements(shape, text, f"scale-{shape}-{size_mb}MB")
    element_count = len(elements)

    # ---- 统一切片口径：`single` 是**负例**（未切片元素），应为守卫拦下 ----
    try:
        mark_parser_chunked(elements, max_chars=PARSER_CHUNK_MAX_CHARS)
    except ParserChunkContractError as exc:
        if shape == "single":
            return ScalePoint(
                shape=shape, size_mb=size_mb, chars=chars, elements=element_count,
                chunks=0, mode="guard", lens=[], coverage=0.0, missing=0,
                truncated_fingerprint=0, filter_ms=0.0, chunk_ms=0.0,
                request_kb=0.0, response_kb=0.0, memory_before="", memory_after="",
                error=None, warnings=[f"负例被守卫拦下：{str(exc)[:100]}"],
            )
        raise

    mem_before = memory_line()

    filter_payload = FilterRequest(
        document_id=document_id,
        file_name=f"scale-{shape}.txt",
        file_type="txt" if shape == "single" else "md",
        elements=elements,
        chunk_index_mode="parser_element_id",
    ).model_dump(mode="json")
    request_kb = len(json.dumps(filter_payload, ensure_ascii=False).encode("utf-8")) / 1024

    started = time.perf_counter()
    filtered = _post(client, f"{FILTER_URL}/v1/filter", filter_payload)
    filter_ms = (time.perf_counter() - started) * 1000

    filtered_elements = [Element.model_validate(e) for e in filtered.get("elements", [])]
    baseline = squeeze("\n\n".join(el.text for el in filtered_elements))

    def build(mode: str) -> dict:
        return ChunkRequest(
            document_id=document_id,
            file_name=f"scale-{shape}.txt",
            elements=filtered_elements,
            business_domain_code="domain-scale",
            kb_code="kb-scale",
            level=1,
            chunk_index_mode=mode,  # type: ignore[arg-type]
        ).model_dump(mode="json")

    mode = "parser"
    started = time.perf_counter()
    try:
        body = _post(client, f"{CHUNK_URL}/v1/chunk", build("parser_element_id"))
    except ServiceError:
        mode = "legacy"
        body = _post(client, f"{CHUNK_URL}/v1/chunk", build("legacy"))
    chunk_ms = (time.perf_counter() - started) * 1000

    chunks = sorted(body.get("chunks", []), key=lambda c: c.get("chunk_index", 0))
    lens = [len(str(c.get("text") or "")) for c in chunks]
    pieces = [squeeze(str(c.get("text") or "")) for c in chunks]
    report = analyze_coverage(baseline, pieces, "清洗后基线")
    response_kb = len(json.dumps(body, ensure_ascii=False).encode("utf-8")) / 1024

    point = ScalePoint(
        shape=shape,
        size_mb=size_mb,
        chars=chars,
        elements=element_count,
        chunks=len(chunks),
        mode=mode,
        lens=lens,
        coverage=report.coverage,
        missing=report.missing_chars,
        truncated_fingerprint=sum(1 for n in lens if n == TRUNCATE_LIMIT),
        filter_ms=filter_ms,
        chunk_ms=chunk_ms,
        request_kb=request_kb,
        response_kb=response_kb,
        memory_before=mem_before,
        memory_after=memory_line(),
        warnings=[
            f"{w.get('stage')}: {w.get('message')}" for w in (body.get("warnings") or [])[:2]
        ],
    )
    del text, elements, filter_payload, filtered_elements, baseline, pieces
    gc.collect()
    return point


# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="极端规模扫描（10 MB 级）")
    parser.add_argument("--max-mb", type=float, default=10.0)
    parser.add_argument("--sizes", default="", help="逗号分隔，覆盖默认规模点")
    parser.add_argument("--shape", default="all", choices=["all", "single", "md"])
    args = parser.parse_args()

    if args.sizes:
        sizes = [float(x) for x in args.sizes.split(",") if x.strip()]
    else:
        sizes = [s for s in (0.5, 1.0, 2.0, 4.0, 8.0, 10.0) if s <= args.max_mb]

    shapes = ["single", "md"] if args.shape == "all" else [args.shape]

    print("=" * 112)
    print("极端规模扫描（真实 filter + 真实 chunk，经真实 HTTP，**不做向量化**）")
    print("=" * 112)
    print(f"filter : {FILTER_URL}")
    print(f"chunk  : {CHUNK_URL}")
    print(f"规模点 : {sizes} MB（1 MB = 1,000,000 字符，ASCII 语料）")
    print(f"形态   : {shapes}")
    print(f"起始内存: {memory_line()}")
    print()

    points: list[ScalePoint] = []
    with httpx.Client(timeout=TIMEOUT_SCALE) as client:
        for shape in shapes:
            for size_mb in sizes:
                label = f"{shape} {size_mb}MB"
                print(f"→ {label} …", flush=True)
                try:
                    point = run_point(client, shape, size_mb, f"scale-{shape}-{size_mb}")
                except Exception as exc:  # noqa: BLE001
                    print(f"   [ERROR] {type(exc).__name__}: {str(exc)[:160]}")
                    points.append(
                        ScalePoint(
                            shape=shape, size_mb=size_mb, chars=int(size_mb * 1e6),
                            elements=0, chunks=0, mode="-", lens=[], coverage=0.0,
                            missing=0, truncated_fingerprint=0, filter_ms=0.0, chunk_ms=0.0,
                            request_kb=0.0, response_kb=0.0, memory_before="", memory_after="",
                            error=f"{type(exc).__name__}: {str(exc)[:200]}",
                        )
                    )
                    continue
                points.append(point)
                print(
                    f"   元素={point.elements:,} 切片={point.chunks:,} 模式={point.mode} "
                    f"filter={point.filter_ms/1000:.1f}s chunk={point.chunk_ms/1000:.1f}s "
                    f"覆盖={point.coverage*100:.2f}% 丢失={point.missing:,} "
                    f"[{point.memory_after}]",
                    flush=True,
                )

    print()
    print("=" * 112)
    print("结果")
    print("=" * 112)
    print(
        f"{'规模MB':>7}{'形态':>8}{'元素':>9}{'切片':>9}{'模式':>8}"
        f"{'filter s':>10}{'chunk s':>9}{'总 s':>8}"
        f"{'min':>6}{'max':>6}{'=1200':>7}{'覆盖':>9}{'丢失':>9}"
        f"{'请求MB':>8}{'响应MB':>8}"
    )
    print("-" * 112)
    for p in points:
        if p.error:
            print(f"{p.size_mb:>7}{p.shape:>8}  ERROR: {p.error[:70]}")
            continue
        print(
            f"{p.size_mb:>7}{p.shape:>8}{p.elements:>9,}{p.chunks:>9,}{p.mode:>8}"
            f"{p.filter_ms/1000:>10.2f}{p.chunk_ms/1000:>9.2f}{p.total_s:>8.2f}"
            f"{(min(p.lens) if p.lens else 0):>6}{(max(p.lens) if p.lens else 0):>6}"
            f"{p.truncated_fingerprint:>7}"
            f"{p.coverage*100:>8.2f}%{p.missing:>9,}"
            f"{p.request_kb/1024:>8.1f}{p.response_kb/1024:>8.1f}"
        )

    # ---- 拐点分析：相邻规模点的耗时/内存增长指数 ----
    print()
    print("=" * 112)
    print("拐点分析（相邻规模点的增长指数；≈1 线性，>1.3 超线性，>2 危险）")
    print("=" * 112)
    for shape in shapes:
        ok = [p for p in points if p.shape == shape and not p.error and p.total_s > 0]
        if len(ok) < 2:
            continue
        print(f"\n[{shape}]")
        prev = None
        for p in ok:
            if prev is not None and p.size_mb > prev.size_mb:
                size_ratio = p.size_mb / prev.size_mb
                time_ratio = p.total_s / prev.total_s
                chunk_ratio = p.chunks / max(1, prev.chunks)
                exponent = (
                    math.log(time_ratio) / math.log(size_ratio)
                    if size_ratio > 1 and time_ratio > 0
                    else float("nan")
                )
                print(
                    f"  {prev.size_mb:>5}→{p.size_mb:<5} MB   "
                    f"规模×{size_ratio:>5.2f}  耗时×{time_ratio:>6.2f}  切片×{chunk_ratio:>5.2f}"
                    f"   ⇒ 耗时增长指数 {exponent:>5.2f}"
                )
            prev = p

    # ---- 内存高点 ----
    print()
    print("=" * 112)
    print("内存")
    print("=" * 112)
    print(f"结束时: {memory_line()}")
    peaks: list[tuple[str, float]] = []
    for label, env in (("filter", "STRESS_FILTER_PID"), ("chunk", "STRESS_CHUNK_PID")):
        raw = (os.getenv(env) or "").strip()
        if raw.isdigit():
            got = _read_memory_mb(int(raw))
            if got:
                peaks.append((label, got[1]))
    for label, peak in peaks:
        print(f"  {label}-service 累计峰值工作集: {peak:.0f} MB")
    if peaks and points:
        real = [p for p in points if not p.error and p.mode != "guard"]
        biggest = max(real, key=lambda p: p.size_mb, default=None)
        if biggest is not None:
            print(f"  最大规模点: {biggest.shape} {biggest.size_mb} MB "
                  f"→ 原文 {biggest.chars:,} 字符、{biggest.chunks:,} 切片、{biggest.total_s:.1f}s")

    print()
    print("=" * 112)
    errors = [p for p in points if p.error]
    truncated = [p for p in points if not p.error and p.missing > 0]
    guarded = [p for p in points if p.mode == "guard"]
    print(f"结论: 失败点 {len(errors)} 个，内容截断点 {len(truncated)} 个，"
          f"未切片负例被守卫拦下 {len(guarded)} 个")
    for p in errors:
        print(f"  · 失败 {p.shape} {p.size_mb}MB: {p.error[:120]}")
    for p in truncated:
        print(f"  · 截断 {p.shape} {p.size_mb}MB: 丢失 {p.missing:,} 字符"
              f"（{p.missing/p.chars*100:.1f}%）、{p.truncated_fingerprint} 块命中 1200")
    if guarded:
        print("  · `single` 形态是**负例**（整篇未切片的元素）：被编排器的契约守卫")
        print("    mark_parser_chunked 当场拒绝（>600 字符），不再交给下游静默截断。")
        print("    真实链路不会出现它 —— 解析服务的 parse() 每个分支最后都落到 _apply_chunking。")
    print("=" * 112)
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
