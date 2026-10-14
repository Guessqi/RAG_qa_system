"""校验 `.env.example` 里的变量名**确实存在于代码中**。

为什么需要这个：本轮我在 `.env.example` 里手写了两个不存在的变量名，其中一个是
`INGEST_FILTER_TEXT_MAX_LENGTH=1200` —— 它不只是"无效配置"，而是会**重新打开**
filter-service 的静默截断，把 chunk-service 的 `fail_on_truncate=True` 硬失败盖住，
让本该暴露的脏数据静默通过。所以这件事值得一个自动校验。

做法：从所有 `.py` 里抽出大写字符串字面量作为"可能的环境变量名"，再按各服务的
前缀规则（`INGEST_FILTER_*` / `INGEST_CHUNK_*` / `INGEST_EMBED_*` / `INGEST_*` / `CHUNK_*`）
组合出候选集合，最后检查 `.env.example` 里的每个变量是否落在候选集合里。

运行::

    & 'D:\\CompilePackage\\conda\\python.exe' scripts\\check_env_example.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = ROOT / ".env.example"

# 各服务用「前缀 + 名字」拼环境变量的写法（见 chunk-service/app/settings.py:45-50
# 与 filter-service/app/settings.py 的 ENV_PREFIX）
PREFIXES = ("", "INGEST_FILTER_", "INGEST_CHUNK_", "INGEST_EMBED_", "INGEST_", "CHUNK_")

_LITERAL_RE = re.compile(r"[\"']([A-Z][A-Z0-9_]{3,})[\"']")
_ENV_LINE_RE = re.compile(r"^\s*([A-Z][A-Z0-9_]{2,})\s*=")

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


def collect_code_literals() -> set[str]:
    literals: set[str] = set()
    for path in list((ROOT / "services").rglob("*.py")) + list((ROOT / "packages").rglob("*.py")):
        if "__pycache__" in path.parts or ".venv" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        literals.update(_LITERAL_RE.findall(text))
    return literals


def candidates(literals: set[str]) -> set[str]:
    out: set[str] = set()
    for literal in literals:
        for prefix in PREFIXES:
            out.add(prefix + literal)
    return out


def main() -> int:
    print("=" * 72)
    print(".env.example 变量名校验")
    print("=" * 72)

    if not ENV_EXAMPLE.exists():
        print(f"未找到 {ENV_EXAMPLE}")
        return 1

    declared: list[tuple[int, str, str]] = []
    for lineno, raw in enumerate(ENV_EXAMPLE.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0]
        match = _ENV_LINE_RE.match(line)
        if match:
            value = line.split("=", 1)[1].strip() if "=" in line else ""
            declared.append((lineno, match.group(1), value))

    literals = collect_code_literals()
    known = candidates(literals)
    print(f"代码里的大写字面量 {len(literals)} 个 → 展开候选变量名 {len(known)} 个")
    print(f".env.example 声明变量 {len(declared)} 个\n")

    unknown = [(ln, name) for ln, name, _ in declared if name not in known]
    check(
        "所有声明变量都能在代码里找到",
        not unknown,
        "" if not unknown else f"未找到: {[f'L{ln} {n}' for ln, n in unknown]}",
    )

    # 关键回归：filter 的截断必须保持关闭
    truncation = {name: (ln, val) for ln, name, val in declared
                  if name in {"INGEST_FILTER_TEXT_MAX_LENGTH", "INGEST_FILTER_MAX_TEXT_LENGTH"}}
    check(
        "filter-service 的截断在样例里保持关闭（空/0）",
        bool(truncation) and all(val.strip() in {"", "0"} for _ln, val in truncation.values()),
        str({k: v[1] for k, v in truncation.items()}),
    )

    # 重复声明
    names = [name for _ln, name, _v in declared]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    check("没有重复声明", not duplicates, str(duplicates))

    # 抽查几个关键变量确实存在
    for required in (
        "INGEST_TRANSPORT",
        "INGEST_PARSE_PATH",
        "INGEST_CHUNK_SPLITTER_BACKEND",
        "INGEST_EMBED_BACKEND",
        "INGEST_EMBED_PAYLOAD_BATCH_SIZE",
    ):
        check(f"关键变量存在于代码中: {required}", required in known)

    print()
    print("=" * 72)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for name in FAILED:
        print(f"  FAILED: {name}")
    print("=" * 72)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
