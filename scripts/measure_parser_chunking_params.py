"""用**真实** unstructured 分块器实测解析侧切片参数。

## 为什么需要它

unstructured 官方文档对切片参数有明确语义（`docs.unstructured.io` Chunking 页）：

* ``max_characters``（硬上限，默认 500）：任何 chunk 都不会超过它；
* ``new_after_n_chars``（**软**上限，默认 = ``max_characters``）：
  "a chunk that already exceeds this number of characters will not be extended,
  even if the next element would fit without exceeding the specified hard maximum.
  This can be used in conjunction with ``max_characters`` to set a 'preferred' size,
  like 'I prefer chunks of around 1000 characters, but I'd rather have a chunk of
  1500 (max_characters) than resort to text-splitting'.
  This would be specified with ``(..., max_characters=1500, new_after_n_chars=1000)``."
* ``overlap``（默认 0）：**只在**"单个元素超长被文本切开"时，把上一块尾部 N 字符
  复制到下一块开头；
* ``overlap_all``（默认 False）：是否对"正常整元素组合"的块也做 overlap。
  文档特意警告：正常块的边界本来是干净的，开这个可能"污染"它们。

而我们把 ``CHUNKING_NEW_AFTER_N_CHARS`` 配成了 **900 > max_characters 600**，语义是反的，
且会被 ``ChunkOptions.from_config`` 静默夹成 **600**（等于硬上限）—— 于是"软上限"完全失效，
chunk 会一路装到 600 再硬切。`CHUNKING_COMBINE_TEXT_UNDER_N_CHARS` 同样被夹。

本脚本用**真实的分块器**（`app.core.chunking.chunk_service.chunk_items`）在真实文档上
对比几组参数，量出"硬切"发生了多少次，而不是靠推理。

## 运行

解析服务的 venv 里有 `unstructured`，但它的 ``app/__init__.py`` 会连带导入
FastAPI 全家桶，其中 numba 的 ``@njit(cache=True)`` 在"把包放在 PYTHONPATH 上"时会报
``no locator available``。用 ``NUMBA_DISABLE_JIT=1`` 绕过（分块本身不需要 JIT）::

    $env:PYTHONPATH='D:\\Code\\reemoon-ai-develop\\unstructured_parser'
    $env:NUMBA_DISABLE_JIT='1'
    & 'D:\\Code\\reemoon-ai-develop\\unstructured_parser\\.venv\\Scripts\\python.exe' `
        scripts\\measure_parser_chunking_params.py
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import mean, median

# 必须在 import unstructured（进而 numba）之前设置
os.environ.setdefault("NUMBA_DISABLE_JIT", "1")

WORKSPACE = Path(__file__).resolve().parent.parent.parent  # D:\Work\dshwork
DOCS = [
    WORKSPACE / "RAG知识库问答模块技术方案-F03-F08.md",
    WORKSPACE / "RAG知识库链路优化技术方案.md",
    WORKSPACE / "reemoon-rag-architecture.md",
    WORKSPACE / "Milvus数据存取与双路召回实现指引.md",
    WORKSPACE / "切片测试样例.txt",
]

MD_TITLE_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")


def _item(index: int, text: str, *, type_: str = "NarrativeText", **meta: object) -> dict:
    """构造解析侧 item（形状对齐 ``unstructured_parser`` 的元素 dict）。"""
    return {
        "doc_id": None,
        "element_id": str(index),
        "parent_id": None,
        "type": type_,
        "content_type": "text",
        "text": text,
        "metadata": dict(meta),
    }


def elements_from_document(path: Path) -> list[dict]:
    """把真实文档切成"解析元素"（标题 → Title，其余按空行成块）。"""
    raw = path.read_text(encoding="utf-8", errors="replace")
    items: list[dict] = []
    index = 0
    for block in re.split(r"\n\s*\n", raw):
        block = block.strip("\n")
        if not block.strip():
            continue
        is_title = bool(MD_TITLE_RE.match(block))
        items.append(
            _item(
                index,
                block,
                type_="Title" if is_title else "NarrativeText",
                source=path.name,
            )
        )
        index += 1
    return items


@dataclass
class ParamSet:
    name: str
    max_characters: int
    new_after_n_chars: int
    combine_text_under_n_chars: int
    overlap: int
    note: str = ""


@dataclass
class Stats:
    doc: str
    params: str
    chunks: int
    total_chars: int
    lens: list[int]
    max_characters: int
    split_elements: int
    chars_in_split_chunks: int

    @property
    def hard_cuts(self) -> int:
        """长度**正好等于**硬上限的块数 —— 文本被切开（硬切）的指纹。"""
        return sum(1 for n in self.lens if n == self.max_characters)

    @property
    def hard_cut_ratio(self) -> float:
        return self.hard_cuts / self.chunks if self.chunks else 0.0


def measure(items: list[dict], base: "object", ps: ParamSet) -> tuple[list[dict], list[int]]:
    from app.core.chunking.chunk_service import chunk_items

    opts = replace(
        base,  # type: ignore[arg-type]
        max_characters=ps.max_characters,
        new_after_n_chars=ps.new_after_n_chars,
        combine_text_under_n_chars=ps.combine_text_under_n_chars,
        overlap=ps.overlap,
    )
    out = chunk_items(items, opts)
    lens = [len(str(item.get("text") or "")) for item in out]
    return out, lens


def count_split_elements(chunks: list[dict]) -> tuple[int, int]:
    """统计"被切开的源元素"数量，以及落在这些元素上的字符数。"""
    owners: dict[str, int] = {}
    for chunk in chunks:
        meta = chunk.get("metadata") or {}
        ids = meta.get("source_element_ids") or []
        if not ids:
            ids = [str(meta.get("element_id") or "")]
        for sid in ids:
            owners[str(sid)] = owners.get(str(sid), 0) + 1
    split = {sid for sid, n in owners.items() if n > 1}
    chars = 0
    for chunk in chunks:
        meta = chunk.get("metadata") or {}
        ids = {str(x) for x in (meta.get("source_element_ids") or [])}
        if ids & split:
            chars += len(str(chunk.get("text") or ""))
    return len(split), chars


PARAM_SETS = [
    ParamSet(
        name="现状（软=硬，被夹取）",
        max_characters=600,
        new_after_n_chars=600,      # 配置写 900，被 from_config 夹到 600
        combine_text_under_n_chars=600,
        overlap=100,
        note="new_after 与 max 相等 → 软上限失效，一路装到 600 再硬切",
    ),
    ParamSet(
        name="官方建议（软<硬）",
        max_characters=600,
        new_after_n_chars=400,
        combine_text_under_n_chars=200,
        overlap=100,
        note="官方示例的比例：max 1500 / new_after 1000 ⇒ 这里 600 / 400",
    ),
    ParamSet(
        name="折中（软=硬×0.8）",
        max_characters=600,
        new_after_n_chars=480,
        combine_text_under_n_chars=240,
        overlap=100,
        note="少切一点，块更大",
    ),
    ParamSet(
        name="放大硬上限（对照）",
        max_characters=900,
        new_after_n_chars=600,
        combine_text_under_n_chars=300,
        overlap=100,
        note="仅对照：会突破下游 600 契约，需同步调大守卫",
    ),
]


def main() -> int:
    try:
        from app.core.chunking.models import ChunkOptions
    except Exception as exc:  # noqa: BLE001
        print(f"无法导入解析侧分块器：{type(exc).__name__}: {exc}")
        print("请按文件顶部说明设置 PYTHONPATH 与 NUMBA_DISABLE_JIT，并用解析服务 venv 的 python。")
        return 2

    base = ChunkOptions.from_config()
    print("=" * 108)
    print("解析侧切片参数实测（真实 unstructured 分块器）")
    print("=" * 108)
    print(
        f"from_config(): max={base.max_characters} new_after={base.new_after_n_chars} "
        f"combine_under={base.combine_text_under_n_chars} overlap={base.overlap} "
        f"overlap_all={base.overlap_all} strategy={base.strategy}"
    )
    print()

    docs = [p for p in DOCS if p.is_file()]
    if not docs:
        print("没有可用的测试文档")
        return 1

    cache = {p: elements_from_document(p) for p in docs}
    for p, items in cache.items():
        print(f"  文档 {p.name}: {len(items)} 个解析元素、{sum(len(i['text']) for i in items)} 字符")
    print()

    all_stats: list[Stats] = []
    for ps in PARAM_SETS:
        print("-" * 108)
        print(f"参数组: {ps.name}    max={ps.max_characters} new_after={ps.new_after_n_chars} "
              f"combine_under={ps.combine_text_under_n_chars} overlap={ps.overlap}")
        print(f"        {ps.note}")
        print(
            f"  {'文档':<40}{'块数':>7}{'总字符':>9}{'均值':>7}{'中位':>7}{'最大':>7}"
            f"{'=硬上限':>9}{'占比':>7}{'被切开元素':>11}"
        )
        for p, items in cache.items():
            chunks, lens = measure(items, base, ps)
            split_n, _ = count_split_elements(chunks)
            st = Stats(
                doc=p.name, params=ps.name, chunks=len(chunks),
                total_chars=sum(lens), lens=lens, max_characters=ps.max_characters,
                split_elements=split_n, chars_in_split_chunks=0,
            )
            all_stats.append(st)
            print(
                f"  {p.name[:39]:<40}{st.chunks:>7}{st.total_chars:>9}"
                f"{(int(mean(lens)) if lens else 0):>7}{(int(median(lens)) if lens else 0):>7}"
                f"{(max(lens) if lens else 0):>7}{st.hard_cuts:>9}"
                f"{st.hard_cut_ratio*100:>6.1f}%{split_n:>11}"
            )
        print()

    # ---- 汇总 ----
    print("=" * 108)
    print("汇总（各参数组在所有文档上的合计）")
    print("=" * 108)
    print(f"  {'参数组':<24}{'块数':>7}{'总字符':>10}{'硬切块':>8}{'硬切占比':>9}{'比现状块数':>11}")
    baseline_chunks = None
    for ps in PARAM_SETS:
        rows = [s for s in all_stats if s.params == ps.name]
        chunks = sum(s.chunks for s in rows)
        chars = sum(s.total_chars for s in rows)
        cuts = sum(s.hard_cuts for s in rows)
        if baseline_chunks is None:
            baseline_chunks = chunks
        ratio = f"{chunks/baseline_chunks:.2f}x" if baseline_chunks else "-"
        print(
            f"  {ps.name:<24}{chunks:>7}{chars:>10}{cuts:>8}"
            f"{(cuts/chunks*100 if chunks else 0):>8.1f}%{ratio:>11}"
        )

    # ---- Part B：表格能超过 max_characters 吗？（验证守卫必须按类型限额） ----
    print()
    print("=" * 108)
    print("Part B：表格的自适应兜底窗口是否会突破 max_characters？")
    print("=" * 108)
    header = "".join(f"<th>很长的列名{i:02d}</th>" for i in range(12))
    rows = "".join(
        "<tr>" + "".join(f"<td>值{r}-{c}</td>" for c in range(12)) + "</tr>"
        for r in range(40)
    )
    table_html = f"<table><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table>"
    table_item = {
        "doc_id": None,
        "element_id": "0",
        "parent_id": None,
        "type": "Table",
        "content_type": "table",
        "text": table_html,
        "metadata": {
            # 模拟"宽表列分组失败" → 触发 _table_chunk_options 的自适应兜底窗口
            "table_column_group_failed": True,
            "table_text": " ".join(f"列名{i}" for i in range(12)) + " " + " ".join(str(v) for v in range(12)),
        },
    }
    print(f"  输入表格 HTML: {len(table_html)} 字符（12 列 × 40 行），"
          f"标记 table_column_group_failed=True")
    for ps in PARAM_SETS[:2]:
        chunks, lens = measure([table_item], base, ps)
        print(
            f"  [{ps.name}] max_characters={ps.max_characters} → "
            f"{len(chunks)} 个表格块，长度 {lens if len(lens) <= 6 else (min(lens), max(lens))}；"
            f"**超过 {ps.max_characters} 的块数 = {sum(1 for n in lens if n > ps.max_characters)}**"
        )
    print()
    print("  ⇒ 若「超过」的块数 > 0，就证明解析侧**合法**会产出超过 max_characters 的表格元素，")
    print("    因此编排器的契约守卫必须**按元素类型**设上限（table → CHUNKING_TABLE_MAX_CHARACTERS）。")

    print()
    print("=" * 108)
    print("结论")
    print("=" * 108)
    base_rows = [s for s in all_stats if s.params == PARAM_SETS[0].name]
    better_rows = [s for s in all_stats if s.params == PARAM_SETS[1].name]
    base_cuts = sum(s.hard_cuts for s in base_rows)
    better_cuts = sum(s.hard_cuts for s in better_rows)
    base_chunks = sum(s.chunks for s in base_rows)
    better_chunks = sum(s.chunks for s in better_rows)
    print(f"  现状（软=硬）：{base_chunks} 块，其中 {base_cuts} 块长度正好等于硬上限（{base_cuts/base_chunks*100:.1f}%）")
    print(f"  官方建议（软<硬）：{better_chunks} 块，其中 {better_cuts} 块硬切（{better_cuts/better_chunks*100:.1f}%）")
    print(f"  ⇒ 硬切减少 {base_cuts - better_cuts} 次；代价是块数 {better_chunks/base_chunks:.2f}x")
    print("=" * 108)
    return 0


if __name__ == "__main__":
    sys.exit(main())
