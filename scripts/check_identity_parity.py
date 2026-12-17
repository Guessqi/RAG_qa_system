"""chunk_identity 差分校验：把新服务的实现与源仓库原实现逐个输入比对。

chunk_id 是 MySQL 主键与 Milvus 主键的共同来源，**必须逐字节一致**，
否则灰度切换时会对不上账。这个脚本只读源仓库（绝不修改），
加载两边的实现后跑同一批输入比对输出。

运行::

    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src;...\\services\\chunk-service'
    & 'python' scripts\\check_identity_parity.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFERENCE_REPO = Path(
    os.getenv("INGEST_REFERENCE_REPO") or ROOT / ".references" / "reemoon-ai-develop"
)
SOURCE = REFERENCE_REPO / "reemoon-ai-sys" / "app" / "ai" / "ingest" / "chunk_identity.py"

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


def load_original():
    if not SOURCE.exists():
        return None
    spec = importlib.util.spec_from_file_location("_orig_chunk_identity", SOURCE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_new():
    from app.domain import identity  # noqa: PLC0415

    return identity


def main() -> int:
    print("=" * 72)
    print("chunk_identity 差分校验（新实现 vs 源仓库原实现）")
    print("=" * 72)

    original = load_original()
    if original is None:
        print(f"源文件不存在，跳过：{SOURCE}")
        return 0
    print(f"源实现: {SOURCE}")
    new = load_new()
    print(f"新实现: {new.__file__}\n")

    # ---- 1. 常量 -------------------------------------------------------- #
    check(
        "INT64_MAX 与源一致",
        getattr(new, "INT64_MAX", None) == original.INT64_MAX,
        f"new={getattr(new, 'INT64_MAX', None)} src={original.INT64_MAX}",
    )

    # ---- 2. content_hash ------------------------------------------------- #
    samples = ["", "a", "中文内容", "line1\nline2", " 空格 ", "🎯emoji", "x" * 5000]
    mismatched = [
        s for s in samples
        if new.content_hash(s) != original.content_hash(s)
    ]
    check(f"content_hash 与源一致（{len(samples)} 组样本）", not mismatched, str(mismatched[:3]))
    check(
        "content_hash 是 SHA-1 hexdigest（40 位）",
        len(new.content_hash("a")) == 40
        and new.content_hash("a") == hashlib.sha1(b"a").hexdigest(),
    )

    # ---- 3. make_chunk_id ------------------------------------------------ #
    cases = [
        ("doc-1", "text", "内容", 0),
        ("doc-1", "text", "内容", 1),
        ("doc-1", "table", "内容", 0),
        ("", "text", "", 0),
        ("doc-2", "image", "OCR 文本" * 100, 7),
    ]
    mismatched = [
        c for c in cases
        if new.make_chunk_id(*c) != original.make_chunk_id(*c)
    ]
    check(f"make_chunk_id 与源一致（{len(cases)} 组）", not mismatched, str(mismatched[:2]))
    sample_id = new.make_chunk_id("doc-1", "text", "内容", 0)
    check("chunk_id 为 32 位十六进制", len(sample_id) == 32 and all(c in "0123456789abcdef" for c in sample_id), sample_id)
    # 手工复算一份期望值，确认公式本身没被改动
    expected = hashlib.sha256(
        f"doc-1|text|{hashlib.sha1('内容'.encode()).hexdigest()}|0".encode()
    ).hexdigest()[:32]
    check("chunk_id 公式 = SHA256(doc|type|sha1(content)|occurrence)[:32]", sample_id == expected, f"{sample_id} vs {expected}")

    # ---- 4. milvus_pk ---------------------------------------------------- #
    ids = [new.make_chunk_id(*c) for c in cases] + ["0" * 32, "f" * 32, "abc"]
    mismatched = [i for i in ids if new.milvus_pk(i) != original.milvus_pk(i)]
    check(f"milvus_pk 与源一致（{len(ids)} 组）", not mismatched, str(mismatched[:2]))
    pk = new.milvus_pk(sample_id)
    check("milvus_pk 落在 [0, 2**63)", 0 <= pk < 2**63, str(pk))
    check("milvus_pk 确定性（两次相同）", new.milvus_pk(sample_id) == pk)
    # 手工复算
    digest = hashlib.sha256(sample_id.encode()).digest()
    manual = int.from_bytes(digest[:8], "big", signed=True) % (2**63)
    check("milvus_pk 公式 = SHA256(chunk_id)[:8] 有符号大端 % 2**63", pk == manual, f"{pk} vs {manual}")

    # ---- 5. assign_chunk_ids（含 occurrence 递增） ------------------------ #
    slices = [
        {"element_type": "text", "content": "重复段"},
        {"element_type": "text", "content": "唯一段"},
        {"element_type": "text", "content": "重复段"},   # occurrence 应变 1
        {"element_type": "table", "content": "重复段"},  # 不同 element_type → occurrence 0
        {"element_type": "text", "content": "重复段"},   # occurrence 应变 2
    ]
    new_ids = new.assign_chunk_ids("doc-x", slices)
    src_ids = original.assign_chunk_ids("doc-x", slices)
    check("assign_chunk_ids 与源逐个一致", new_ids == src_ids, f"new={new_ids[:2]} src={src_ids[:2]}")
    check("assign_chunk_ids 返回等长列表", len(new_ids) == len(slices))
    check("同内容不同 occurrence 产生不同 id", new_ids[0] != new_ids[2] != new_ids[4])
    check("不同 element_type 的相同内容 id 不同", new_ids[0] != new_ids[3])
    check(
        "occurrence 按 (element_type, content_hash) 分组计数",
        new_ids[0] == new.make_chunk_id("doc-x", "text", "重复段", 0)
        and new_ids[2] == new.make_chunk_id("doc-x", "text", "重复段", 1)
        and new_ids[4] == new.make_chunk_id("doc-x", "text", "重复段", 2)
        and new_ids[3] == new.make_chunk_id("doc-x", "table", "重复段", 0),
    )
    check("空输入返回空列表", new.assign_chunk_ids("doc-x", []) == [])

    # ---- 6. 与源的所有公开符号对齐 --------------------------------------- #
    public = {"content_hash", "make_chunk_id", "milvus_pk", "assign_chunk_ids", "INT64_MAX"}
    src_public = {n for n in dir(original) if not n.startswith("_") and n != "hashlib"}
    missing = src_public - {n for n in dir(new)} - {"List", "annotations"}
    check("源实现的公开符号都已移植", not (public - set(dir(new))), str(public - set(dir(new))))
    print(f"       源公开符号: {sorted(src_public)}")
    print(f"       缺失（可忽略 typing 导入）: {sorted(missing)}")

    print()
    print("=" * 72)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for name in FAILED:
        print(f"  FAILED: {name}")
    print("=" * 72)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
