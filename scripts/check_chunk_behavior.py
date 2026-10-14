"""chunk-service 行为校验：独立于服务自带 selfcheck 的交叉验证。

覆盖切片决策树里最容易做错的分支。运行::

    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src;...\\services\\chunk-service'
    & 'D:\\CompilePackage\\conda\\python.exe' scripts\\check_chunk_behavior.py
"""

from __future__ import annotations

import hashlib
import sys

from ingest_contracts import ChunkRequest, Element
from app.domain.service import run_chunk

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


def elem(element_id: str, content_type: str, text: str, **meta: object) -> Element:
    return Element(
        element_id=element_id,
        content_type=content_type,  # type: ignore[arg-type]
        text=text,
        type="NarrativeText",
        metadata=dict(meta),
    )


def req(elements, **kw) -> ChunkRequest:
    base = dict(
        document_id="doc-1",
        file_name="a.pdf",
        elements=elements,
        business_domain_code="domain-a",
        kb_code="kb-1",
        level=2,
        chunk_index_mode="parser_element_id",
    )
    base.update(kw)
    return ChunkRequest(**base)  # type: ignore[arg-type]


def main() -> int:
    print("=" * 72)
    print("chunk-service 行为交叉校验（独立于服务自带 selfcheck）")
    print("=" * 72)

    # ---- 1. 四类型分流到四个 collection --------------------------------- #
    print("\n1. collection 分流")
    result = run_chunk(
        req(
            [
                elem("0", "text", "普通正文"),
                elem("1", "code", "def f():\n    return 1"),
                elem("2", "table", "<table><tr><td>x</td></tr></table>", table_text="x"),
                elem("3", "image", "OCR 文本"),
            ]
        )
    )
    collections = set(result.collection_stats)
    check(
        "四个元素分别落到四个 collection",
        collections
        == {
            "reemoon_ai_text",
            "reemoon_ai_code",
            "reemoon_ai_table",
            "reemoon_ai_image",
        },
        str(sorted(collections)),
    )
    check("parsod_element_id 模式下 4 元素 → 4 切片", len(result.chunks) == 4, str(len(result.chunks)))
    check("chunk_index 覆盖 0..3", sorted(c.chunk_index for c in result.chunks) == [0, 1, 2, 3],
          str(sorted(c.chunk_index for c in result.chunks)))
    check("partition_name 透传", result.partition_name == "domain-a", str(result.partition_name))

    # ---- 2. table：text 是 HTML、dense_text 来自 table_text ------------- #
    print("\n2. table 新链路（text=HTML，dense 用 table_text）")
    table_html = "<table><thead><tr><th>名称</th></tr></thead><tbody><tr><td>甲</td></tr></tbody></table>"
    result = run_chunk(req([elem("0", "table", table_html, table_text="名称: 甲")]))
    table_chunk = result.chunks[0]
    check("table 的 text 保留 HTML", "<table" in table_chunk.text.lower(), table_chunk.text[:60])
    check("table 的 dense_text 用 table_text（不含 HTML）",
          table_chunk.dense_text == "名称: 甲", repr(table_chunk.dense_text))
    check("table 的 dense_text 不含 HTML 标签",
          "<table" not in table_chunk.dense_text.lower())

    # ---- 3. 表格硬校验 -------------------------------------------------- #
    print("\n3. 表格三条硬校验")
    raised = None
    try:
        run_chunk(req([elem("0", "table", "不是 HTML 表格", table_text="x")]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("text 不含 <table → 报错", raised is not None, type(raised).__name__ if raised else "")

    raised = None
    try:
        run_chunk(req([elem("0", "table", "<table><tr><td>x</td></tr></table>")]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("缺 table_text → 报错", raised is not None, type(raised).__name__ if raised else "")

    raised = None
    try:
        run_chunk(
            req([elem("0", "table", "<table><tr><td>x</td></tr></table>",
                      table_text="<td>x</td>")])
        )
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("table_text 仍含表格标签 → 报错", raised is not None, type(raised).__name__ if raised else "")

    # ---- 4. 两道硬闸门：重复 / 缺号 ------------------------------------- #
    print("\n4. parser_element_id 模式的两道硬闸门")
    raised = None
    try:
        run_chunk(req([elem("0", "text", "a"), elem("0", "text", "b")]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("element_id 重复 → 报错", raised is not None, str(raised)[:80] if raised else "")

    raised = None
    try:
        run_chunk(req([elem("0", "text", "a"), elem("2", "text", "b")]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("element_id 缺号（0,2）→ 报错", raised is not None, str(raised)[:80] if raised else "")

    raised = None
    try:
        run_chunk(req([elem("5", "text", "a")]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("element_id 多号（从 5 开始）→ 报错", raised is not None, str(raised)[:80] if raised else "")

    # ---- 5. legacy 模式用遍历序号 --------------------------------------- #
    print("\n5. legacy 模式")
    result = run_chunk(
        req([elem("7", "text", "a"), elem("9", "text", "b")], chunk_index_mode="legacy")
    )
    check("legacy 模式忽略 element_id，用遍历序号",
          sorted(c.chunk_index for c in result.chunks) == [0, 1],
          str(sorted(c.chunk_index for c in result.chunks)))

    # ---- 6. 老表格链路在 parser_element_id 下必须拒绝 ------------------- #
    print("\n6. 禁止在老链路二次切表")
    raised = None
    try:
        run_chunk(
            req(
                [elem("0", "table", table_html, table_text="x")],
                table_ingest_new_pipeline=False,
            )
        )
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("parser_element_id + 老表格链路 → 报错", raised is not None, str(raised)[:90] if raised else "")

    # ---- 7. chunk_id 确定性 + 与源公式一致 ------------------------------ #
    print("\n7. chunk_id / milvus_id")
    r1 = run_chunk(req([elem("0", "text", "同样的内容")]))
    r2 = run_chunk(req([elem("0", "text", "同样的内容")]))
    check("同输入两次 chunk_id 相同", r1.chunks[0].chunk_id == r2.chunks[0].chunk_id,
          r1.chunks[0].chunk_id)
    cid = r1.chunks[0].chunk_id
    check("chunk_id 是 32 位十六进制",
          len(cid) == 32 and all(ch in "0123456789abcdef" for ch in cid), cid)
    expected = hashlib.sha256(
        f"doc-1|text|{hashlib.sha1('同样的内容'.encode()).hexdigest()}|0".encode()
    ).hexdigest()[:32]
    check("chunk_id 公式与源一致", cid == expected, f"{cid} vs {expected}")
    pk = r1.chunks[0].milvus_id
    manual_pk = int.from_bytes(hashlib.sha256(cid.encode()).digest()[:8], "big", signed=True) % (2**63)
    check("milvus_id 公式与源一致", pk == manual_pk, f"{pk} vs {manual_pk}")
    check("milvus_id 落在 [0, 2**63)", 0 <= pk < 2**63, str(pk))

    # ---- 8. 空元素丢弃 -------------------------------------------------- #
    print("\n8. 空元素丢弃")
    result = run_chunk(req([elem("0", "text", "有内容"), elem("1", "text", "   ")]))
    check("空白元素被丢弃（只剩 1 个切片）", len(result.chunks) == 1, str(len(result.chunks)))

    # ---- 9. 元素类型统计（切片前、且已丢空之后） ------------------------ #
    print("\n9. element_type_counts 统计口径")
    # 对齐源实现：ingest_file.py:1336 先 _normalize_elements 丢空，
    # :1380-1383 再从归一化后的列表统计 → 空元素不计入
    check(
        "element_type_counts 只统计归一化后的元素（空元素不计）",
        result.element_type_counts == {"text": 1},
        str(result.element_type_counts),
    )
    result_b = run_chunk(
        req([elem("0", "text", "a"), elem("1", "table", "<table><tr><td>x</td></tr></table>", table_text="x")])
    )
    check(
        "element_type_counts 按切片前元素粒度（text 1 + table 1）",
        result_b.element_type_counts == {"text": 1, "table": 1},
        str(result_b.element_type_counts),
    )

    # ---- 10. 图片：一图一向量；超 1200 字符在 parser_element_id 下硬失败 - #
    print("\n10. 图片：不二次切片 + 超长文本的硬失败语义")
    result = run_chunk(req([elem("0", "image", "图" * 300)]))
    check("图片文本未超限 → 只产 1 个切片（一图一向量）", len(result.chunks) == 1,
          str(len(result.chunks)))

    # 对齐源实现：image 分支传 fail_on_truncate=(chunk_index_mode == "parser_element_id")
    # （ingest_file.py:1149-1158）→ 超 1200 字符直接拒绝，而不是静默截断
    raised = None
    try:
        run_chunk(req([elem("0", "image", "图" * 3000)]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check(
        "parser_element_id 模式下图片文本超 1200 → 硬失败（对齐源 fail_on_truncate=True）",
        raised is not None and "1200" in str(raised),
        f"{type(raised).__name__}: {str(raised)[:70]}" if raised else "未报错",
    )

    # legacy 模式不传 fail_on_truncate → 静默截断到 1200
    result = run_chunk(
        req([elem("0", "image", "图" * 3000)], chunk_index_mode="legacy")
    )
    check(
        "legacy 模式下图片文本超 1200 → 静默截断到 1200（对齐源默认 fail_on_truncate=False）",
        len(result.chunks) == 1 and len(result.chunks[0].text) == 1200,
        f"len={len(result.chunks[0].text)}",
    )

    # ---- 11. pre_chunked code 不清洗（护缩进） -------------------------- #
    print("\n11. 代码缩进保护")
    code = "def f():\n    return    1"
    result = run_chunk(req([elem("0", "code", code, pre_chunked=True)]))
    check(
        "pre_chunked code 的缩进与多余空格未被 TextCleaner 折叠",
        "    return    1" in result.chunks[0].text,
        repr(result.chunks[0].text[:40]),
    )

    # ---- 12. ⚠️ 继承自原实现的高危边缘：正文超 token 预算 → 整篇失败 ----- #
    print("\n12. ⚠️ 一个元素被切开 → element_id 重号 → 整篇失败（继承自原实现）")
    # 解析侧按**字符**封顶 600；主服务 SentenceSplitter 的 chunk_size 是 512 **token**
    # （中文约 1 字符 = 1 token）。所以 513~600 字的中文块会被切开，
    # 两个节点继承同一个 metadata["element_id"] → 触发重复闸门。
    raised = None
    long_cjk = "中" * 600
    try:
        run_chunk(req([elem("0", "text", long_cjk)]))
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check(
        "600 字中文 text 元素被切开 → 报「全局序号重复」",
        raised is not None and "重复" in str(raised),
        f"{type(raised).__name__}: {str(raised)[:70]}" if raised else "未报错",
    )
    # 对照组：控制在预算内则正常成块
    result = run_chunk(req([elem("0", "text", "中" * 500)]))
    check(
        "500 字中文 text 元素在预算内 → 正常产出 1 块",
        len(result.chunks) == 1,
        str(len(result.chunks)),
    )

    print()
    print("=" * 72)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for name in FAILED:
        print(f"  FAILED: {name}")
    print("=" * 72)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
