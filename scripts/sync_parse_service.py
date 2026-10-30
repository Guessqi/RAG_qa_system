"""把源仓库的解析器**转化**（同步）到我们的工作区副本。

## 为什么要有这个脚本，而不是手敲一次 cp

`services/parse-service/` 是 `unstructured_parser/` 的**逐字复制**，而这个源是**活的**
（10-21 → 10-27 六天里又改了 28 处，还多出一整个 `heartbeat/` 子系统）。
所以"转化"不是一次性动作，而是一条要反复走的流程：

    源仓库  ──[采集同一套文件集合]──▶ 与本地区分 ──▶ 逐字节复制 ──▶ 复验零漂移 ──▶ 编译检查

脚本默认**只看不动**（dry-run），要真写必须显式 `--apply`。
文件集合与排除规则**直接复用** `check_source_snapshot.py`，保证"检测到的漂移"与
"同步掉的东西"永远是同一套口径 —— 否则会出现"检测说 0 漂移但同步漏了文件"。

## 用法

    # 1) 只看会发生什么（推荐每次都先跑这个）
    python scripts/sync_parse_service.py

    # 2) 真的写下去
    python scripts/sync_parse_service.py --apply

    # 3) 只看某一类
    python scripts/sync_parse_service.py --only added
    python scripts/sync_parse_service.py --apply --only modified

    # 4) 换源目录（磁盘上有 8 份 unstructured_parser，默认只认 D:\\Code\\reemoon-ai-develop）
    python scripts/sync_parse_service.py --source D:\\Work\\cdxcode\\reemoon-ai\\unstructured_parser

## 转化的是哪一部分

只同步 **`app/`、`config/`、以及 7 个顶层文件**（与 `PROVENANCE.md` 的口径一致），
并保留我们自己的 `PROVENANCE.md` 与源里没有的 `wheels/`。
`__pycache__/`、`.venv/`、`.pytest_cache/`、`.git/` 一律不碰。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

# 与漂移检测器共用同一套采集规则（同目录，Python 会自动把脚本目录加进 sys.path）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_source_snapshot import collect, sha256  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = Path(r"D:\Code\reemoon-ai-develop\unstructured_parser")
DEFAULT_DEST = ROOT / "services" / "parse-service"

# 我们自己的文件 / 源里没有的资产：永不覆盖、永不删
KEEP_LOCAL = {"PROVENANCE.md"}
KEEP_DIRS = {"wheels"}
PYTHON = r"D:\CompilePackage\conda\python.exe"
PYTHON_TARGET = (
    r"C:\Users\Administrator\AppData\Roaming\uv\python"
    r"\cpython-3.14-windows-x86_64-none\python.exe"
)


def plan(source: Path, dest: Path) -> dict[str, list[str]]:
    """算出要新增/覆盖/删除哪些文件。"""
    src = collect(source)
    dst = collect(dest)
    added, modified, same = [], [], []
    for rel, sp in sorted(src.items()):
        if rel in KEEP_LOCAL:
            continue
        dp = dest / rel
        if not dp.is_file():
            added.append(rel)
        elif sha256(sp) != sha256(dp):
            modified.append(rel)
        else:
            same.append(rel)
    removed = [rel for rel in sorted(dst) if rel not in src and rel not in KEEP_LOCAL]
    return {"added": added, "modified": modified, "same": same, "removed": removed}


def report(result: dict[str, list[str]], source: Path, dest: Path, limit: int) -> None:
    print("=" * 100)
    print("解析器转化计划（源 → 工作区副本）")
    print("=" * 100)
    print(f"  源    : {source}")
    print(f"  目标  : {dest}")
    print()
    print(f"  逐字节一致 : {len(result['same'])}")
    print(f"  待新增     : {len(result['added'])}")
    print(f"  待覆盖     : {len(result['modified'])}")
    print(f"  待删除     : {len(result['removed'])}")
    print()

    for key, title in (
        ("added", "待新增（源里有、我们没有）"),
        ("modified", "待覆盖（两边都有但内容不同）"),
        ("removed", "待删除（我们有过、源里已删）"),
    ):
        items = result[key]
        if not items:
            continue
        print(f"  ── {title} ──")
        for rel in items[:limit]:
            print(f"     {rel}")
        if len(items) > limit:
            print(f"     …（还有 {len(items) - limit} 个）")
        print()


def apply(result: dict[str, list[str]], source: Path, dest: Path) -> None:
    written = 0
    for key in ("added", "modified"):
        for rel in result[key]:
            sp, dp = source / rel, dest / rel
            dp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sp, dp)  # copy2 保留 mtime，便于与源对照
            written += 1
    removed = 0
    for rel in result["removed"]:
        dp = dest / rel
        if dp.is_file():
            dp.unlink()
            removed += 1
    # 清理因文件被删而空掉的目录
    pruned = 0
    for directory in sorted(
        (p for p in (dest / "app").rglob("*") if p.is_dir()),
        key=lambda p: -len(p.parts),
    ):
        if not any(directory.iterdir()):
            directory.rmdir()
            pruned += 1
    print(f"  已写入 {written} 个文件，删除 {removed} 个，清理空目录 {pruned} 个")


def verify(dest: Path) -> bool:
    """复验：再跑一次计划，应当只剩 same。"""
    src = DEFAULT_SOURCE if dest == DEFAULT_DEST else None
    if src is None:
        print("  （自定义目标目录，跳过漂移复验）")
        return True
    result = plan(src, dest)
    drift = len(result["added"]) + len(result["modified"]) + len(result["removed"])
    if drift == 0:
        print(f"  ✅ 复验通过：{len(result['same'])} 个文件与源逐字节一致，零漂移")
        return True
    print(f"  ⚠️ 复验仍有 {drift} 处差异：{result}")
    return False


def compile_check(dest: Path) -> bool:
    """用目标运行的 Python 版本（3.14）做编译检查 —— 语法错在这里就拦住。

    ⚠️ **不能用 ``capture_output=True``**：那会让 subprocess 走 ``CreatePipe``，
    而本机沙箱禁止创建命名管道 → ``PermissionError: [WinError 5] 拒绝访问``，
    于是"编译其实通过了"也会让整个转化报失败。改成把输出重定向到**文件**
    （文件重定向不是管道，允许）。
    """
    python = PYTHON_TARGET if Path(PYTHON_TARGET).is_file() else PYTHON
    if not Path(python).is_file():
        print("  （找不到 3.14 解释器，跳过编译检查）")
        return True

    log = ROOT / ".console" / "logs" / "sync-compile.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("wb") as handle:
        proc = subprocess.run(  # noqa: S603
            [
                python,
                "-m",
                "compileall",
                "-q",
                str(dest / "app"),
                str(dest / "config"),
                str(dest / "run.py"),
            ],
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )

    ok = proc.returncode == 0
    print(f"  {'✅' if ok else '❌'} 编译检查（{Path(python).name}）：returncode={proc.returncode}")
    if not ok:
        text = log.read_text(encoding="utf-8", errors="replace")
        print(text[-2000:])
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="解析器转化（源 → 工作区副本）")
    parser.add_argument("--source", default=str(DEFAULT_SOURCE))
    parser.add_argument("--dest", default=str(DEFAULT_DEST))
    parser.add_argument("--apply", action="store_true", help="真的写入（默认只 dry-run）")
    parser.add_argument(
        "--only",
        choices=["added", "modified", "removed"],
        default="",
        help="只处理某一类（与 --apply 合用）",
    )
    parser.add_argument("--limit", type=int, default=40, help="每类最多列几个文件")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出计划（便于接流水线）")
    args = parser.parse_args()

    source, dest = Path(args.source), Path(args.dest)
    if not source.is_dir():
        print(f"源目录不存在：{source}")
        return 2
    if not dest.is_dir():
        print(f"目标目录不存在：{dest}")
        return 2

    result = plan(source, dest)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    report(result, source, dest, args.limit)

    drift = len(result["added"]) + len(result["modified"]) + len(result["removed"])
    if drift == 0:
        print("  ✅ 已经是最新：源与副本逐字节一致，无需转化")
        return 0

    if not args.apply:
        print("  （dry-run：什么都没写。要真同步请加 --apply）")
        return 0

    if args.only:
        result = {k: (v if k == args.only else []) for k, v in result.items()}
        print(f"  （只处理 {args.only}）")

    print("  ── 执行 ──")
    apply(result, source, dest)
    print()
    print("  ── 复验 ──")
    ok = verify(dest)
    ok = compile_check(dest) and ok
    if not ok:
        print()
        print("  ⚠️ 转化后复验未通过，请检查上面输出")
        return 1
    print()
    print("  ✅ 转化完成。提醒：")
    print("     · 解析侧 `chunking/` 的改动**不会**自动进 chunk-service（那是语义移植，不是复制）")
    print("     · 差分对照测试会因基准变动而红，属于预期")
    print("     · 需要时更新 services/parse-service/PROVENANCE.md 的保真记录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
