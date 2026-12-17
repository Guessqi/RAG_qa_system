"""源仓库漂移检测：我们复制/移植的代码 vs 源仓库**当前**状态。

## 为什么需要它

`services/parse-service/` 是 **12:16 那一刻**对
`<reference-repo>\\unstructured_parser` 的逐字复制；`PROVENANCE.md` 里
记录并验证过"92 个文件 SHA-256 逐字节一致"。

但**源仓库是活的**：本次会话期间它就被人改了 10 个文件（14:12–14:45），其中
`unstructured_parser/app/core/chunking/table_header.py` 是**新增文件**。
于是"零改动"这个断言只对复制那一刻成立，之后会随时间失效。

同理，filter-service / chunk-service 的 G 组差分对照是拿**当前**源文件比的，
源一动它们就红 —— 这是**按设计工作**（检测移植漂移），但要能一眼看出
"红是因为我们错了，还是因为源动了"。

本脚本回答后者：逐文件比对并打印双方的 mtime。

运行::

    & 'python' scripts\\check_source_snapshot.py
    & '...' scripts\\check_source_snapshot.py --fail-on-drift   # 有漂移就退出码 1
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFERENCE_REPO = Path(
    os.getenv("INGEST_REFERENCE_REPO") or ROOT / ".references" / "reemoon-ai-develop"
)

# 我们持有的快照 → 它对应的源目录
SNAPSHOTS: list[tuple[str, Path, Path]] = [
    (
        "parse-service（12:16 逐字复制）",
        ROOT / "services" / "parse-service",
        REFERENCE_REPO / "unstructured_parser",
    ),
]

# 与 PROVENANCE.md 一致的排除项
EXCLUDE_DIRS = {"__pycache__", ".venv", ".git", "wheels"}
INCLUDE_TOP = (
    ".gitignore",
    ".python-version",
    "Dockerfile",
    "pyproject.toml",
    "readme.md",
    "run.py",
    "uv.lock",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def collect(root: Path) -> dict[str, Path]:
    """收集相对路径 → 文件，规则与 PROVENANCE.md 对齐。"""
    found: dict[str, Path] = {}
    for sub in ("app", "config"):
        base = root / sub
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if any(part in EXCLUDE_DIRS for part in path.parts):
                continue
            found[path.relative_to(root).as_posix()] = path
    for name in INCLUDE_TOP:
        path = root / name
        if path.is_file():
            found[name] = path
    return found


def fmt_time(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M:%S")


def main() -> int:
    parser = argparse.ArgumentParser(description="源仓库漂移检测")
    parser.add_argument("--fail-on-drift", action="store_true",
                        help="有漂移时退出码 1（可接进 CI / verify_all）")
    args = parser.parse_args()

    total_drift = 0
    for label, snapshot_root, source_root in SNAPSHOTS:
        print("=" * 100)
        print(f"快照: {label}")
        print(f"  快照目录: {snapshot_root}")
        print(f"  源目录  : {source_root}")
        print("=" * 100)

        if not source_root.is_dir():
            print("  源目录不存在，跳过")
            continue
        if not snapshot_root.is_dir():
            print("  快照目录不存在，跳过")
            continue

        snapshot = collect(snapshot_root)
        source = collect(source_root)

        only_in_snapshot = sorted(set(snapshot) - set(source))
        only_in_source = sorted(set(source) - set(snapshot))
        common = sorted(set(snapshot) & set(source))

        modified: list[tuple[str, str, str]] = []
        identical = 0
        for rel in common:
            if sha256(snapshot[rel]) == sha256(source[rel]):
                identical += 1
            else:
                modified.append((rel, fmt_time(snapshot[rel]), fmt_time(source[rel])))

        drift = len(modified) + len(only_in_source) + len(only_in_snapshot)
        total_drift += drift

        print(f"  双方共有并逐字节一致 : {identical}")
        print(f"  双方共有但内容不同   : {len(modified)}")
        print(f"  源里**新增**（我们没有）: {len(only_in_source)}")
        print(f"  快照有但源里已删     : {len(only_in_snapshot)}")
        print()

        if modified:
            print("  ── 内容漂移（我们的副本 vs 源） ──")
            for rel, snap_t, src_t in modified:
                print(f"    {rel}")
                print(f"        快照 {snap_t}   ←→   源 {src_t}")
            print()

        if only_in_source:
            print("  ── 源里新增、我们的快照里没有 ──")
            for rel in only_in_source:
                print(f"    {rel}   (源 {fmt_time(source[rel])})")
            print()

        if only_in_snapshot:
            print("  ── 快照里有、源里已删除 ──")
            for rel in only_in_snapshot:
                print(f"    {rel}")
            print()

        if drift == 0:
            print("  ✅ 无漂移：快照与源仓库当前状态逐字节一致")
        else:
            print(f"  ⚠️ 有 {drift} 处漂移 —— 说明源仓库在本项目复制之后被修改过。")
            print("     这不代表我们的代码有错，但**差分对照类测试会因此变红**：")
            print("     它们拿\"当前源\"当基准，源一动就红（这是按设计工作）。")
            print("     处置：① 重新同步快照并复查移植差异；② 或把对照基准钉在某个快照上。")
        print()

    print("=" * 100)
    print(f"漂移合计: {total_drift}")
    print("=" * 100)
    if args.fail_on_drift and total_drift:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
