"""从各服务的**源码**自动抽取配置开关目录。

## 为什么不手写一份开关清单

解析服务一个文件就有 **250+** 个配置项（`app/core/utils/config.py`），
手写清单必然与代码漂移。这里改成"读源码"：

* 变量名 / 类型 / 默认值 ← 从 helper 调用里解析
  （`_get_bool('NAME', True)`、`_env_int("PORT", 10002)`、`os.getenv('X', '')` …）；
* 说明 ← 取赋值语句**正上方连续注释**（代码里本来就写得很详细）；
* 分组 ← 取最近一条 banner 注释（``# ---- 图片存储 ----`` 或
  ``# ===…===`` + 标题 + ``# ===…===`` 三段式）。

因此前端看到的目录**天然与代码同步**，加一个新开关不用改控制台。

两种代码形态都支持：

1. **模块级常量**（解析服务）：``NAME: bool = _get_bool('NAME', True)``
2. **dataclass / pydantic 字段 + from_env**（其余四个服务）：
   字段声明行带注释，环境变量名在 ``from_env`` 的 ``_env_x("SUFFIX", defaults.field)`` 里，
   通过 ``defaults.<field>`` 把两处接起来。
"""

from __future__ import annotations

import ast
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .settings import PROJECT_ROOT

# --------------------------------------------------------------------------- #
# 服务 → 源码位置与解析规则
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ServiceSource:
    key: str
    title: str
    rel_path: str
    restart_name: str | None  # 改了要重启哪个服务（None = 不需要重启）
    # 额外要扫的文件（例如 ``app/main.py`` 里也可能读 HOST/PORT）
    extra_paths: tuple[str, ...] = ()

    @property
    def path(self) -> Path:
        return PROJECT_ROOT / self.rel_path

    def paths(self) -> list[Path]:
        """要扫的文件列表。

        ``rel_path`` **可以是文件也可以是目录**。源仓库在 10-21 把解析服务那个
        1100 行的 ``app/core/utils/config.py`` 拆成了 ``config/`` 包（14 个模块），
        所以必须支持目录 —— 否则解析服务的开关会一个都抽不到。
        """
        result: list[Path] = []
        for rel in (self.rel_path, *self.extra_paths):
            target = PROJECT_ROOT / rel
            if target.is_dir():
                result.extend(sorted(target.rglob("*.py")))
            elif target.is_file():
                result.append(target)
        return result


SOURCES: tuple[ServiceSource, ...] = (
    ServiceSource(
        "orchestrator",
        "编排器",
        "services/orchestrator/app/settings.py",
        "orchestrator",
        ("services/orchestrator/app/main.py",),
    ),
    ServiceSource(
        "parse",
        "解析服务",
        # ⚠️ 10-21 起这里是**目录**：源仓库把 1100 行的 `app/core/utils/config.py`
        # 拆成了 `config/` 包（14 个模块）。旧的单文件路径留作回退。
        "services/parse-service/app/core/utils/config",
        "parse",
        ("services/parse-service/app/core/utils/config.py",),
    ),
    ServiceSource(
        "filter",
        "过滤服务",
        "services/filter-service/app/settings.py",
        "filter",
        ("services/filter-service/app/main.py",),
    ),
    ServiceSource(
        "chunk",
        "二次切片服务",
        "services/chunk-service/app/settings.py",
        "chunk",
        ("services/chunk-service/app/main.py",),
    ),
    ServiceSource(
        "embed",
        "向量化服务",
        "services/embed-service/app/settings.py",
        "embed",
        ("services/embed-service/app/main.py",),
    ),
    ServiceSource(
        "storage",
        "存储服务",
        # 图片/附件的落盘位置：STORAGE_BACKEND = local | minio | oss。
        # 它替代主服务那个 /v1/internal/images/upload —— 解析器零改动，
        # 只把 IMAGE_STORAGE_API_URL 指到 :10020。
        "services/storage-service/app/settings.py",
        "storage",
    ),
)

# helper 名 → kind
HELPER_KINDS: dict[str, str] = {
    # 解析服务
    "_get_bool": "bool",
    "_get_int": "int",
    "_get_float": "float",
    "_get_list": "list",
    # 编排器
    "_env": "str",
    "_env_bool": "bool",
    "_env_int": "int",
    "_env_float": "float",
    # chunk-service（第一个参数是 env 映射，第二个才是名字）
    "_env_value": "str",
    # filter / chunk / embed
    "_env_str": "str",
    "_env_raw": "str",
    "_env_list": "list",
    "_env_optional_int": "int",
    "os.getenv": "str",
    "os.environ.get": "str",
}

# 注解 → kind（dataclass/pydantic 字段用）
ANNOTATION_KINDS: tuple[tuple[str, str], ...] = (
    ("bool", "bool"),
    ("float", "float"),
    ("int", "int"),
    ("tuple", "list"),
    ("list", "list"),
    ("Sequence", "list"),
)

# 人工补充：枚举候选、数值范围。键是**完整环境变量名**。
CURATED: dict[str, dict[str, Any]] = {
    "INGEST_TRANSPORT": {"choices": ["http", "hybrid", "mq"]},
    "INGEST_CHUNK_INDEX_MODE": {"choices": ["parser_element_id", "legacy"]},
    "INGEST_EMBED_CHUNK_INDEX_MODE": {"choices": ["parser_element_id", "legacy"]},
    "INGEST_CHUNK_SPLITTER_BACKEND": {"choices": ["auto", "llama_index", "fallback"]},
    "INGEST_EMBED_BACKEND": {"choices": ["ollama", "stub"]},
    "INGEST_EMBED_DIM": {"min": 1024, "max": 1024},
    "CHUNKING_STRATEGY": {"choices": ["by_title", "basic"]},
    "OCR_TABLE_LAYOUT_FRAME_MODE": {"choices": ["merge", "split"]},
    "OCR_LINE_MERGE_MODE": {"choices": ["paragraph", "line", "none"]},
    "STRUCTURED_OUTPUT_DEFAULT_VIEW": {"choices": ["text", "html"]},
    "VLM_CONTENT_TYPE": {"choices": ["image", "text"]},
    "PDF_FIGURE_ENGINE": {"choices": ["ocr+vlm", "ocr", "vlm"]},
    "PDF_FIGURE_VLM_MODE": {"choices": ["always", "auto", "never"]},
    "PDF_PAGE_VLM_MODE": {"choices": ["element", "page", "off"]},
    "PDF_MERGE_TITLE_MODE": {"choices": ["strict", "loose", "off"]},
    "PDF_CHAPTER_TREE_MODE": {"choices": ["auto", "outline", "font", "off"]},
    "PDF_CHAPTER_RENDER_FORMAT": {"choices": ["markdown", "text"]},
    "STRUCTURED_TABLE_ENABLED": {"choices": None},
}

_PORT_RE = re.compile(r"(PORT|_PORT)$")

# 源码里默认值写成 ``DEFAULT_PORTS[StageName.CHUNK]`` 这类**下标引用**，静态解析不出来。
# 这些值在共享契约里是权威常量，这里直接取，避免前端显示 "—"。
def _known_defaults() -> dict[str, Any]:
    try:
        from ingest_contracts import DEFAULT_PORTS, StageName

        return {
            f"INGEST_{stage.value.upper()}_PORT": port
            for stage, port in DEFAULT_PORTS.items()
        }
    except Exception:  # noqa: BLE001
        return {}


KNOWN_DEFAULTS: dict[str, Any] = _known_defaults()
# 明确"不是进程级环境变量"的变量（请求级参数 / 兼容旧名），前端要标注出来
_REQUEST_LEVEL = {
    "INGEST_FILTER_MAX_TEXT_LENGTH": "旧变量名，仍兼容；新名优先",
}
_LEGACY_HINT = {
    "INGEST_FILTER_MAX_TEXT_LENGTH": "INGEST_FILTER_TEXT_MAX_LENGTH",
}

_BANNER_FULL = re.compile(r"^#{0,1}\s*[-=]{5,}\s*$")
_BANNER_INLINE = re.compile(r"^#\s*[-=]{2,}\s*(.+?)\s*[-=]{2,}\s*$")
_FIELD_RE = re.compile(r"^(?P<indent>\s{4})(?P<name>[a-zA-Z_]\w*)\s*:\s*(?P<ann>.+?)\s*=\s*(?P<default>.+?)\s*$")
_CONST_RE = re.compile(r"^([A-Z][A-Z0-9_]*)\s*(?::\s*[^=]+)?=\s*(.+?)\s*$")
_FIELD_DEFAULT_RE = re.compile(r"\bdefault\s*=\s*([^,\n]+)")
_FIELD_DESC_RE = re.compile(r"""description\s*=\s*["'](.+?)["']""")
_HELPER_RE = re.compile(
    r"(?P<helper>" + "|".join(re.escape(k) for k in sorted(HELPER_KINDS, key=len, reverse=True)) + r")\s*\("
)
_ENV_PREFIX_RE = re.compile(r"""ENV_PREFIX\s*=\s*['"]([A-Z0-9_]+)['"]""")
_PLAIN_ASSIGN_RE = re.compile(r"([a-zA-Z_]\w*)\s*=(?!=)")
_PAYLOAD_ASSIGN_RE = re.compile(r"""payload\[['"]([a-zA-Z_]\w*)['"]\]\s*=(?!=)""")
# 关键字参数里的环境变量名：``legacy_name="MAX_TEXT_LENGTH"`` / ``default=`` 不算
_KWARG_NAME_RE = re.compile(r"""\w+\s*=\s*['"]([A-Z][A-Z0-9_]*)['"]""")


def _match_target(head: str) -> str | None:
    payload_matches = list(_PAYLOAD_ASSIGN_RE.finditer(head))
    if payload_matches:
        return payload_matches[-1].group(1)
    matches = list(_PLAIN_ASSIGN_RE.finditer(head))
    if matches:
        return matches[-1].group(1)
    return None


def _assignment_target(text: str, offset: int) -> str | None:
    """取 ``offset`` 处调用**左侧的赋值目标字段名**。

    覆盖三种写法::

        backend=_env_str(source, ...)                 -> backend
        payload["port"] = int(_env_value(source, …))  -> port
        payload["x"] = int(\\n    _env_value(…))        -> x   （折行）

    ⚠️ 回看**必须**严格：只有当"调用是本行第一个 token"（行首只有缩进）
    **且**上一行以未闭合的 ``(``/`,`/``[``/``{`` 结尾时，才认为它是续行。
    否则 ``if _env_value(source, "PORT"):`` 这种判断语句会一路回看到上一行的赋值，
    把变量绑到**前一个字段**上（这个 bug 实际发生过：PORT 拿到了 host 的默认值）。
    """
    line_start = text.rfind("\n", 0, offset) + 1
    head = text[line_start:offset]
    found = _match_target(head)
    if found or head.strip():
        # 本行调用前有实际代码 → 只认本行，绝不回看
        return found

    cursor = line_start
    for _ in range(3):
        if cursor == 0:
            break
        previous_end = cursor - 1
        previous_start = text.rfind("\n", 0, previous_end) + 1
        previous_line = text[previous_start:previous_end]
        if not previous_line.rstrip().endswith(("(", ",", "[", "{")):
            break
        head = text[previous_start:previous_end] + "\n" + head
        cursor = previous_start
        found = _match_target(head)
        if found:
            return found
    return None


@dataclass
class ConfigItem:
    name: str
    kind: str
    default: Any
    doc: str
    service: str
    service_title: str
    group: str
    restart_required: str | None
    choices: list[str] | None = None
    min: int | float | None = None
    max: int | float | None = None
    note: str | None = None
    line: int = 0
    # 是否成功绑定到类字段（内部用于"择优"，不进 API）
    bound: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "default": self.default,
            "doc": self.doc,
            "choices": self.choices,
            "min": self.min,
            "max": self.max,
            "note": self.note,
            "line": self.line,
        }


# --------------------------------------------------------------------------- #
# 安全求值：只允许字面量与算术，绝不执行任意代码
# --------------------------------------------------------------------------- #
_ALLOWED_NODES = (
    ast.Expression,
    ast.Constant,
    ast.BinOp,
    ast.UnaryOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.USub,
    ast.UAdd,
)


def _safe_eval(expr: str) -> tuple[bool, Any]:
    """把默认值表达式求值。返回 (是否成功, 值)。失败时值为原始字符串。"""
    text = (expr or "").strip().rstrip(",")
    if not text:
        return False, None
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError:
        return False, text
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            return False, text
    try:
        return True, eval(compile(tree, "<default>", "eval"), {"__builtins__": {}}, {})  # noqa: S307
    except Exception:  # noqa: BLE001
        return False, text


def _kind_from_annotation(annotation: str) -> str:
    ann = annotation.replace(" ", "")
    for needle, kind in ANNOTATION_KINDS:
        if needle in ann:
            return kind
    return "str"


def _iter_calls(text: str, start: int = 0) -> Iterator[tuple[str, int, list[str]]]:
    """在文本里找 helper 调用，产出 (helper, 位置, 顶层参数列表)。"""
    for match in _HELPER_RE.finditer(text, start):
        helper = match.group("helper")
        open_index = match.end() - 1
        depth = 0
        args: list[str] = []
        current: list[str] = []
        quote: str | None = None
        index = open_index
        while index < len(text):
            char = text[index]
            if quote:
                if char == "\\":
                    current.append(char)
                    index += 1
                    if index < len(text):
                        current.append(text[index])
                    index += 1
                    continue
                if char == quote:
                    quote = None
                current.append(char)
            elif char in "\"'":
                quote = char
                current.append(char)
            elif char in "([{":
                depth += 1
                if depth == 1:
                    index += 1
                    continue
                current.append(char)
            elif char in ")]}":
                depth -= 1
                if depth == 0:
                    args.append("".join(current))
                    break
                current.append(char)
            elif char == "," and depth == 1:
                args.append("".join(current))
                current = []
            else:
                current.append(char)
            index += 1
        yield helper, match.start(), [a.strip() for a in args]


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


# --------------------------------------------------------------------------- #
# 抽取
# --------------------------------------------------------------------------- #
@dataclass
class _FieldInfo:
    name: str
    kind: str
    default: Any
    doc: str
    group: str
    line: int


def _module_constants(lines: list[str]) -> dict[str, Any]:
    """收集模块级常量（``DENSE_DIM = 1024``），用于把 ``default=SOME_CONST`` 解成数值。"""
    consts: dict[str, Any] = {}
    for line in lines:
        if line[:1].isspace() or line.lstrip().startswith("#"):
            continue
        match = _CONST_RE.match(line)
        if not match:
            continue
        ok, value = _safe_eval(match.group(2))
        if ok:
            consts[match.group(1)] = value
    return consts


def _resolve_default(expr: str, consts: dict[str, Any]) -> Any:
    """默认值表达式 → 值。支持字面量、算术、以及引用模块级常量。"""
    ok, value = _safe_eval(expr)
    if ok:
        return value
    text = (expr or "").strip()
    if text in consts:
        return consts[text]
    if text in {"None", "null"}:
        return None
    return None


def _scan_lines(lines: list[str], consts: dict[str, Any] | None = None) -> tuple[dict[str, _FieldInfo], str]:
    """扫一遍源码，收集 dataclass/pydantic 字段信息 + 最后一个 banner 分组名。"""
    consts = consts or {}
    fields: dict[str, _FieldInfo] = {}
    banner = ""
    pending: list[str] = []
    pending_banner = ""
    last_sep = False

    for index, raw in enumerate(lines):
        line = raw.rstrip("\n")
        stripped = line.strip()

        if stripped.startswith("#"):
            body = stripped.lstrip("#").strip()
            if _BANNER_FULL.match(stripped):
                last_sep = True
                pending = []
                continue
            inline = _BANNER_INLINE.match(stripped)
            if inline:
                banner = inline.group(1)
                pending_banner = banner
                last_sep = False
                pending = []
                continue
            if last_sep:
                banner = body
                pending_banner = banner
                pending = []
                last_sep = False
                continue
            pending.append(body)
            continue

        if not stripped:
            # 空行打断"紧邻注释"链，但保留当前 banner 分组
            pending = []
            last_sep = False
            continue

        match = _FIELD_RE.match(line)
        if match and not match.group("name").startswith("_"):
            name = match.group("name")
            raw_default = match.group("default")
            description = ""
            # ``= Field(`` 的默认值/说明常在**后续几行**
            if raw_default.startswith("Field("):
                block: list[str] = [line]
                for extra in range(index + 1, min(index + 20, len(lines))):
                    block.append(lines[extra])
                    if ")" in lines[extra]:
                        break
                joined = "\n".join(block)
                found = _FIELD_DEFAULT_RE.search(joined)
                if found:
                    raw_default = found.group(1)
                desc = _FIELD_DESC_RE.search(joined)
                if desc:
                    description = desc.group(1).strip()
            fields[name] = _FieldInfo(
                name=name,
                kind=_kind_from_annotation(match.group("ann")),
                default=_resolve_default(raw_default, consts),
                doc=" ".join(pending).strip() or description,
                group=pending_banner or banner,
                line=index + 1,
            )
        pending = []
        last_sep = False

    return fields, banner


def _quality(item: ConfigItem) -> tuple[int, int, int, int]:
    """同一个变量出现多次时的"信息量"评分，越大越好。

    * **绑到类字段**最关键 —— 只有它带来正确的类型与注释；
    * 其次是有默认值、有说明；
    * 同分时取**更靠前**的行（更可能是字段声明处）。
    """
    return (
        1 if item.bound else 0,
        1 if item.default is not None else 0,
        1 if item.doc else 0,
        -item.line,
    )


def _extract_from_path(source: ServiceSource, path: Path) -> dict[str, ConfigItem]:
    """抽一个文件里的开关。返回 ``{环境变量名: ConfigItem}``。"""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    _rel = path.relative_to(PROJECT_ROOT).as_posix()  # 便于排查：当前扫的是哪个文件

    prefix_match = _ENV_PREFIX_RE.search(text)
    prefix = prefix_match.group(1) if prefix_match else ""
    consts = _module_constants(lines)
    fields, _ = _scan_lines(lines, consts)
    line_starts = _line_start_offsets(text)

    # 每个 offset 对应的"紧邻注释"（用于模块级常量形态）
    docs = _doc_by_offset(lines, line_starts)
    banners = _banner_by_offset(lines, line_starts)

    seen: dict[str, ConfigItem] = {}
    for helper, offset, args in _iter_calls(text):
        if not args:
            continue

        # ---- 变量名：本工程有三种调用形态 ---------------------------------- #
        #   1) 解析服务   _get_bool('NAME', True)                → 名字在 args[0]
        #   2) 编排器     _env("INGEST_X", d) / _env("INGEST_X")  → 名字在 args[0]
        #   3) filter     _env_int("PORT", defaults.port)         → 后缀，需加 ENV_PREFIX
        #   4) chunk      _env_value(source, "PORT")              → 后缀，需加 ENV_PREFIX
        #   5) embed      _env_str(source, "INGEST_X", default=…)  → 全名，**首参是 env 映射**
        #   6) embed 兜底  _env_str(source, "INGEST_OLLAMA_URI", "OLLAMA_URI", default=…)
        # 统一做法：把所有"长得像环境变量名"的参数都收集起来，第一个当主名，
        # 其余当兼容名（写进 note）。
        candidates = [
            _unquote(arg) for arg in args if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _unquote(arg))
        ]
        names = [c for c in candidates if re.fullmatch(r"[A-Z][A-Z0-9_]*", c)]
        # 关键字参数里的名字（``legacy_name="MAX_TEXT_LENGTH"``）也要收
        for arg in args:
            for extra in _KWARG_NAME_RE.findall(arg):
                if extra not in names:
                    names.append(extra)
        if not names:
            continue
        raw_name = names[0]
        env_name = (
            raw_name
            if (not prefix or raw_name.startswith(prefix))
            else f"{prefix}{raw_name}"
        )
        # 注意：**不能**在这里 `continue` 掉已见过的变量。同一个变量常先出现在
        # ``if _env_value(source, "PORT"):`` 这种**判断**里（拿不到字段绑定），
        # 后面才出现在 ``payload["port"] = int(_env_value(...))`` 这种**赋值**里。
        # 所以两种出现都要解析，最后按"绑定质量"择优（见函数末尾）。

        # ---- 默认值表达式 -------------------------------------------------- #
        # 优先取 default= 关键字；否则取"名字之后第一个不像名字的参数"。
        default_expr: str | None = None
        for arg in args:
            if arg.startswith("default="):
                default_expr = arg[len("default=") :]
                break
        if default_expr is None:
            for arg in args[1:]:
                stripped = _unquote(arg)
                if re.fullmatch(r"[A-Z][A-Z0-9_]*", stripped):
                    continue
                if re.fullmatch(r"[a-z_][a-z0-9_]*", stripped) and "defaults." not in arg:
                    continue  # 形如 source / env 的映射参数
                default_expr = arg
                break

        kind = HELPER_KINDS.get(helper, "str")

        # ---- 绑定到类字段（取它的注释作为说明、注解作为类型） -------------- #
        field_name = _assignment_target(text, offset)
        if field_name is None and default_expr:
            ref = re.search(r"defaults\.([a-zA-Z_]\w*)", default_expr)
            if ref:
                field_name = ref.group(1)
        if field_name is None:
            for arg in args:
                ref = re.search(r"defaults\.([a-zA-Z_]\w*)", arg)
                if ref:
                    field_name = ref.group(1)
                    break

        doc = ""
        group = ""
        line_no = _offset_to_line(line_starts, offset)
        default_value: Any = None
        bound = False

        if field_name and field_name in fields:
            info = fields[field_name]
            doc = info.doc
            group = info.group
            kind = info.kind
            default_value = info.default
            line_no = info.line
            bound = True
        elif default_expr is None:
            default_value = None
        else:
            default_value = _resolve_default(default_expr, consts)
            if isinstance(default_value, bool):
                kind = "bool"
            elif isinstance(default_value, int):
                kind = "int"
            elif isinstance(default_value, float):
                kind = "float"
            elif isinstance(default_value, (list, tuple)):
                kind = "list"
                default_value = list(default_value)
            doc = docs.get(_line_start(line_starts, line_no), "")
            group = banners.get(_line_start(line_starts, line_no), "")

        if isinstance(default_value, (list, tuple)):
            default_value = list(default_value)
        if default_value is None and env_name in KNOWN_DEFAULTS:
            default_value = KNOWN_DEFAULTS[env_name]
            if isinstance(default_value, int) and kind == "str":
                kind = "int"

        item = ConfigItem(
            name=env_name,
            kind=kind,
            default=default_value,
            doc=doc,
            service=source.key,
            service_title=source.title,
            group=group or source.title,
            restart_required=source.restart_name,
            line=line_no,
            bound=bound,
        )

        curated = CURATED.get(env_name, {})
        if "choices" in curated:
            item.choices = curated["choices"]
        if _PORT_RE.search(env_name):
            item.min, item.max = 1, 65535
        if "min" in curated:
            item.min = curated["min"]
        if "max" in curated:
            item.max = curated["max"]
        if env_name in _REQUEST_LEVEL:
            item.note = _REQUEST_LEVEL[env_name]
        if env_name in _LEGACY_HINT:
            item.note = f"旧变量名；新名 {_LEGACY_HINT[env_name]} 优先"

        # ---- 择优：同一个变量出现多次时，保留信息量最大的那次 ----
        existing = seen.get(env_name)
        if existing is None or _quality(item) > _quality(existing):
            seen[env_name] = item

        # ---- 兼容旧名（第二个及之后的候选名）单独列一项 ----
        for legacy in names[1:]:
            legacy_env = (
                legacy
                if (not prefix or legacy.startswith(prefix))
                else f"{prefix}{legacy}"
            )
            if legacy_env in seen:
                continue
            seen[legacy_env] = ConfigItem(
                name=legacy_env,
                kind=item.kind,
                default=None,
                doc=f"**兼容旧名**：{env_name} 优先；未设置时回落到这个。",
                service=source.key,
                service_title=source.title,
                group=item.group,
                restart_required=source.restart_name,
                note=f"旧变量名；新名 {env_name} 优先",
                line=item.line,
            )

    return seen


def extract_service(source: ServiceSource) -> list[ConfigItem]:
    """抽取一个服务的全部环境变量开关（合并主文件与额外文件，同名以先扫到的为准）。"""
    merged: dict[str, ConfigItem] = {}
    for path in source.paths():
        for name, item in _extract_from_path(source, path).items():
            merged.setdefault(name, item)
    return sorted(merged.values(), key=lambda i: (i.service, i.line))


def _line_start_offsets(text: str) -> list[int]:
    offsets = [0]
    for index, char in enumerate(text):
        if char == "\n":
            offsets.append(index + 1)
    return offsets


def _offset_to_line(offsets: list[int], offset: int) -> int:
    lo, hi = 0, len(offsets) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if offsets[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _line_start(offsets: list[int], line_no: int) -> int:
    index = max(0, min(line_no - 1, len(offsets) - 1))
    return offsets[index]


def _doc_by_offset(lines: list[str], offsets: list[int]) -> dict[int, str]:
    """每个行首 offset → 该行正上方连续注释（去掉 #）。"""
    result: dict[int, str] = {}
    pending: list[str] = []
    last_sep = False
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("#"):
            body = stripped.lstrip("#").strip()
            if _BANNER_FULL.match(stripped):
                last_sep = True
                pending = []
                continue
            inline = _BANNER_INLINE.match(stripped)
            if inline or last_sep:
                last_sep = False
                pending = []
                continue
            pending.append(body)
            continue
        if stripped:
            result[offsets[index]] = " ".join(pending).strip()
        pending = []
        last_sep = False
    return result


def _banner_by_offset(lines: list[str], offsets: list[int]) -> dict[int, str]:
    """每个行首 offset → 当前生效的 banner 分组名。"""
    result: dict[int, str] = {}
    banner = ""
    last_sep = False
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("#"):
            body = stripped.lstrip("#").strip()
            if _BANNER_FULL.match(stripped):
                last_sep = True
                continue
            inline = _BANNER_INLINE.match(stripped)
            if inline:
                banner = inline.group(1)
                last_sep = False
                continue
            if last_sep:
                banner = body
                last_sep = False
            continue
        last_sep = False
        result[offsets[index]] = banner
    return result


def build_catalog() -> dict[str, Any]:
    """构造完整目录（按服务+分组聚合成前端要的形状）。"""
    groups: list[dict[str, Any]] = []
    all_names: set[str] = set()

    for source in SOURCES:
        items = extract_service(source)
        all_names.update(item.name for item in items)
        buckets: dict[str, list[ConfigItem]] = {}
        for item in items:
            buckets.setdefault(item.group, []).append(item)
        for group_title, group_items in buckets.items():
            groups.append(
                {
                    "key": f"{source.key}:{group_title}",
                    "title": group_title if group_title != source.title else source.title,
                    "service": source.key,
                    "service_title": source.title,
                    "source": source.rel_path,
                    "restart_required": source.restart_name,
                    "items": [item.to_dict() for item in group_items],
                }
            )

    # `.env.example` 里声明但源码扫不到的（提示用；例如纯文档变量）
    documented = _env_example_names()
    uncurated = sorted(documented - all_names)
    return {
        "groups": groups,
        "total": sum(len(g["items"]) for g in groups),
        "documented_not_in_code": uncurated,
    }


def _env_example_names() -> set[str]:
    path = PROJECT_ROOT / ".env.example"
    if not path.is_file():
        return set()
    names: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"^\s*([A-Z][A-Z0-9_]*)\s*=", line)
        if match:
            names.add(match.group(1))
    return names


# --------------------------------------------------------------------------- #
# 元数据字段白名单（"过滤字段"页的数据源）
#
# `LIGHT_METADATA_FIELDS` 等是**主服务源码里的常量**，不是环境变量，所以它不在
# 配置目录里。但运维很需要看到"到底哪些字段会被入库、哪些会被丢掉"，
# 因此这里直接把那个模块 ast 解析出来（只读）。
# --------------------------------------------------------------------------- #
# 主服务源码位置（可用 CONSOLE_MAIN_SERVER_ROOT 覆盖）
MAIN_SERVER_ROOT = Path(
    os.getenv("CONSOLE_MAIN_SERVER_ROOT")
    or PROJECT_ROOT / ".references" / "reemoon-ai-develop" / "reemoon-ai-sys"
)
METADATA_MODULE = "app/constants/ingest_metadata.py"

# 关心的列表名 → 中文说明
_METADATA_LISTS: tuple[tuple[str, str], ...] = (
    ("LIGHT_METADATA_FIELDS", "写入 Milvus 时保留的轻量元数据字段（**总白名单**）"),
    ("LIGHT_CONTEXT_FIELDS", "轻量上下文里额外保留的字段"),
    ("EMBED_METADATA_WHITELIST", "参与 embedding 前拼接的字段（**必留**）"),
    ("LLM_METADATA_WHITELIST", "喂给 LLM 时拼接的字段"),
)
_METADATA_SCALARS: tuple[tuple[str, str], ...] = (
    ("DEFAULT_METADATA_TEXT_LIMIT", "单个元数据字段的默认字数上限"),
    ("MAX_LIGHT_SEQUENCE_ITEMS", "轻量序列字段最多保留几项"),
    ("MAX_SOURCE_ELEMENT_IDS", "source_element_ids 最多保留几个"),
    ("SOURCE_ELEMENT_ID_HEAD_TAIL", "该序列首尾各保留几个"),
)


def metadata_fields() -> dict[str, Any]:
    """解析主服务的 ``app/constants/ingest_metadata.py``，产出**元数据字典**。

    这是"数据字典"页的主体：**元数据字段**才是核心，所以除了字段清单，还要给出

    * ``groups`` —— 按源码里的**注释分组**切分（注释本身就是最好的说明）；
    * ``policy`` —— 模块 docstring + 列表上方的策略注释（解释"为什么只留这些"）；
    * 逐字段属性 —— 长度上限 / 是否必留 / 是否参与 embedding / 是否给 LLM / 是否在轻量上下文。

    只读 —— 这些是**源码常量**，改它们要改代码。
    """
    path = MAIN_SERVER_ROOT / METADATA_MODULE
    if not path.is_file():
        return {
            "ok": False,
            "error": {
                "code": "not_found",
                "message": (
                    f"读不到主服务的字段定义文件：{path}。"
                    "可用环境变量 CONSOLE_MAIN_SERVER_ROOT 指定主服务源码根目录。"
                ),
            },
            "source": str(path),
            "total": 0,
            "fields": [],
            "required": [],
            "groups": [],
            "limits": {},
            "scalars": [],
            "lists": [],
        }
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(raw)
    except SyntaxError as exc:
        return {
            "ok": False,
            "error": {"code": "parse_failed", "message": f"解析失败：{exc}"},
            "source": str(path),
            "total": 0,
            "fields": [],
            "required": [],
            "groups": [],
            "limits": {},
            "scalars": [],
            "lists": [],
        }

    values: dict[str, Any] = {}
    for node in tree.body:
        target: str | None = None
        if isinstance(node, ast.Assign) and node.targets:
            first = node.targets[0]
            if isinstance(first, ast.Name):
                target = first.id
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target = node.target.id
        if not target or node.value is None:
            continue
        try:
            values[target] = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            continue

    light = list(values.get("LIGHT_METADATA_FIELDS") or [])
    required = list(values.get("EMBED_METADATA_WHITELIST") or [])
    for_llm = list(values.get("LLM_METADATA_WHITELIST") or [])
    light_context = list(values.get("LIGHT_CONTEXT_FIELDS") or [])
    limits = dict(values.get("METADATA_TEXT_LIMITS") or {})
    default_limit = values.get("DEFAULT_METADATA_TEXT_LIMIT")
    groups, policy = _parse_metadata_groups(raw)

    fields: list[dict[str, Any]] = []
    for name in light:
        fields.append(
            {
                "name": name,
                "limit": limits.get(name, default_limit),
                "limit_explicit": name in limits,
                "required_for_embed": name in required,
                "for_llm": name in for_llm,
                "in_light_context": name in light_context,
            }
        )

    return {
        "ok": True,
        "source": str(path.relative_to(MAIN_SERVER_ROOT)).replace("\\", "/"),
        "source_abs": str(path),
        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime)),
        "fields": light,
        "total": len(light),
        "required": required,
        "policy": policy,
        "groups": groups,
        "field_details": fields,
        # 向后兼容的完整视图
        "lists": [
            {"name": name, "doc": doc, "items": list(values.get(name) or [])}
            for name, doc in _METADATA_LISTS
        ],
        "limits": limits,
        "scalars": [
            {"name": name, "doc": doc, "value": values.get(name)}
            for name, doc in _METADATA_SCALARS
        ],
    }


def _parse_metadata_groups(raw: str) -> tuple[list[dict[str, Any]], str]:
    """按 `LIGHT_METADATA_FIELDS` 里的**注释块**把字段分组。

    源码是这么写的::

        LIGHT_METADATA_FIELDS = (
            "filename",
            ...
            # 解析侧最终切片契约（Markdown 链路已全量下沉到 unstructured_parser）：
            # 主服务据 pre_chunked / chunking_owner 判断是否跳过二次切片。
            "pre_chunked",
            "chunking_owner",
            ...

    注释天然就是分组说明，直接拿来用，比另写一份映射可靠。
    """
    lines = raw.splitlines()
    start = None
    for index, line in enumerate(lines):
        if re.match(r"^LIGHT_METADATA_FIELDS\s*[:=]", line):
            start = index
            break
    if start is None:
        return [], ""

    # 列表上方的策略注释：从 start 往上收集连续注释（跳过空行之前的那段）
    policy_lines: list[str] = []
    cursor = start - 1
    while cursor >= 0:
        stripped = lines[cursor].strip()
        if stripped.startswith("#"):
            policy_lines.insert(0, stripped.lstrip("#").strip())
        elif not stripped:
            if policy_lines:
                break
        else:
            break
        cursor -= 1
    docstring = ""
    match = re.match(r'\s*"""(.*?)"""', raw, re.DOTALL)
    if match:
        docstring = match.group(1).strip()
    policy = "\n".join([part for part in (docstring, *policy_lines) if part])

    groups: list[dict[str, Any]] = []
    pending: list[str] = []
    current_fields: list[str] = []
    open_list = False
    for line in lines[start:]:
        stripped = line.strip()
        if not open_list:
            if "(" in line:
                open_list = True
            continue
        if stripped == ")":
            break
        if stripped.startswith("#"):
            text = stripped.lstrip("#").strip()
            if current_fields:  # 注释出现在字段之后 → 上一组结束
                groups.append({"comment": " ".join(pending).strip(), "fields": current_fields})
                current_fields, pending = [], []
            pending.append(text)
            continue
        entry = re.match(r'^["\']([^"\']+)["\'],?$', stripped)
        if entry:
            current_fields.append(entry.group(1))
            continue
        if stripped and not stripped.startswith((")", ",")):
            continue
    if current_fields:
        groups.append({"comment": " ".join(pending).strip(), "fields": current_fields})
    return groups, policy


__all__ = [
    "CURATED",
    "MAIN_SERVER_ROOT",
    "SOURCES",
    "ConfigItem",
    "ServiceSource",
    "build_catalog",
    "data_dictionary",
    "extract_service",
    "metadata_fields",
]


# --------------------------------------------------------------------------- #
# 数据字典
#
# 两块数据都**从源码/模型自动抽取**，不手写：
#   ① 契约模型 —— 直接内省 `ingest_contracts` 里的 pydantic 模型（字段名/类型/必填/
#      默认值/说明/源码位置），所以契约一改字典就跟着变；
#   ② Milvus 集合 —— 解析主服务的 `app/ai/retrievals/milvus_schema.py`
#      （字段、类型、max_length、nullable、主键、索引、BM25 函数）。
# --------------------------------------------------------------------------- #
MILVUS_SCHEMA_MODULE = "app/ai/retrievals/milvus_schema.py"

_ADD_FIELD_RE = re.compile(r"add_field\((.*?)\)", re.DOTALL)
# field_name 有两种写法：字面量 `"id"`，或**常量引用** `TEXT_FIELD` / `DENSE_FIELD`。
# 后者必须按常量表解析回来，否则 text/vector/sparse_vector 三个字段会整段丢掉。
_FIELD_NAME_RE = re.compile(
    r"""field_name\s*=\s*(?:['"]([^'"]+)['"]|([A-Za-z_][A-Za-z0-9_]*))"""
)
# 注意 [A-Z0-9_]：INT64 / VARCHAR / FLOAT_VECTOR 里带数字，只写 [A-Z_]+ 会把 INT64 截成 INT
_DTYPE_RE = re.compile(r"DataType\.([A-Z0-9_]+)")
_MAXLEN_RE = re.compile(r"max_length\s*=\s*([A-Za-z_][A-Za-z0-9_]*)")
_NULLABLE_RE = re.compile(r"nullable\s*=\s*(True|False)")
_PRIMARY_RE = re.compile(r"is_primary\s*=\s*(True|False)")
_AUTOID_RE = re.compile(r"auto_id\s*=\s*(True|False)")
_INDEX_RE = re.compile(r"""index_name\s*=\s*['"]([^'"]+)['"]""")
_FUNCTION_RE = re.compile(r"""name\s*=\s*['"]([^'"]+)['"]""")
_CONST_RE2 = re.compile(r"^([A-Z][A-Z0-9_]*)\s*=\s*(.+?)\s*$", re.MULTILINE)


def _resolve_name(match: re.Match[str] | None, consts: dict[str, Any]) -> str:
    """把 ``field_name=`` 的匹配结果解析成字段名（支持常量引用）。"""
    if match is None:
        return ""
    literal, identifier = match.group(1), match.group(2)
    if literal:
        return literal
    return str(consts.get(identifier, identifier))


def _type_name(annotation: Any) -> str:
    """把 pydantic 注解渲染成可读类型名（Optional / list[...] / Literal 都要好看）。"""
    import types
    from typing import Literal, Union

    origin = getattr(annotation, "__origin__", None)
    args = getattr(annotation, "__args__", ())
    if origin is Union or origin is types.UnionType:
        inner = [a for a in args if a is not type(None)]
        suffix = " | None" if len(inner) != len(args) else ""
        return " | ".join(_type_name(a) for a in inner) + suffix
    if origin in (list, tuple, set, frozenset, dict):
        name = {list: "list", tuple: "tuple", set: "set", frozenset: "set", dict: "dict"}[origin]
        return f"{name}[{', '.join(_type_name(a) for a in args)}]" if args else name
    if origin is Literal:
        return " | ".join(repr(a) for a in args)
    return getattr(annotation, "__name__", None) or str(annotation).replace("typing.", "")


def _render_default(field: Any) -> Any:
    try:
        if field.is_required():
            return None
    except Exception:  # noqa: BLE001
        pass
    value = getattr(field, "default", None)
    name = type(value).__name__
    if name in {"PydanticUndefinedType", "UndefinedType"}:
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    return repr(value)


def contract_models() -> list[dict[str, Any]]:
    """内省 `ingest_contracts` 里的全部 pydantic 模型。"""
    import importlib
    import inspect

    try:
        from pydantic import BaseModel
    except ImportError:  # pragma: no cover
        return []

    models: dict[str, Any] = {}
    for module_name in (
        "ingest_contracts.elements",
        "ingest_contracts.stages",
        "ingest_contracts.pipeline",
        "ingest_contracts.transport",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            continue
        for attr in dir(module):
            obj = getattr(module, attr)
            if not isinstance(obj, type) or not issubclass(obj, BaseModel):
                continue
            if obj.__name__ in {"BaseModel"} or obj.__name__ in models:
                continue
            models[obj.__name__] = obj

    result: list[dict[str, Any]] = []
    for name in sorted(models):
        model = models[name]
        fields: list[dict[str, Any]] = []
        for field_name, field in (model.model_fields or {}).items():
            fields.append(
                {
                    "name": field_name,
                    "type": _type_name(field.annotation),
                    "required": bool(field.is_required()),
                    "default": _render_default(field),
                    "alias": getattr(field, "alias", None),
                    "description": (field.description or "").strip(),
                }
            )
        source = ""
        line = 0
        try:
            source = str(inspect.getsourcefile(model) or "")
            line = inspect.getsourcelines(model)[1]
            try:
                source = str(Path(source).relative_to(PROJECT_ROOT)).replace("\\", "/")
            except ValueError:
                pass
        except (OSError, TypeError):
            pass
        result.append(
            {
                "name": name,
                "module": model.__module__,
                "doc": (model.__doc__ or "").strip().split("\n")[0],
                "source": f"{source}:{line}" if source else "",
                "field_count": len(fields),
                "fields": fields,
            }
        )
    return result


def collection_schema() -> dict[str, Any]:
    """解析主服务的 Milvus schema 文件，产出集合字段字典。"""
    path = MAIN_SERVER_ROOT / MILVUS_SCHEMA_MODULE
    base: dict[str, Any] = {
        "source": MILVUS_SCHEMA_MODULE,
        "source_abs": str(path),
        "available": False,
        "error": None,
        "constants": {},
        "element_type_to_collection": {},
        "all_collections": [],
        "fields": [],
        "indexes": [],
        "functions": [],
    }
    if not path.is_file():
        base["error"] = {
            "code": "not_found",
            "message": (
                f"读不到 Milvus schema：{path}。"
                "可用环境变量 CONSOLE_MAIN_SERVER_ROOT 指定主服务源码根目录。"
            ),
        }
        return base
    text = path.read_text(encoding="utf-8", errors="replace")
    base["available"] = True
    base["mtime"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))

    # 常量
    consts: dict[str, Any] = {}
    for match in _CONST_RE2.finditer(text):
        ok, value = _safe_eval(match.group(2))
        if ok and isinstance(value, (str, int, float, bool)):
            consts[match.group(1)] = value
    base["constants"] = {
        key: consts[key]
        for key in (
            "DENSE_DIM",
            "TEXT_MAX_LENGTH",
            "KB_CODE_MAX_LENGTH",
            "TEXT_FIELD",
            "DENSE_FIELD",
            "SPARSE_FIELD",
        )
        if key in consts
    }

    # 集合映射
    match = re.search(r"ELEMENT_TYPE_TO_COLLECTION\s*=\s*\{(.*?)\}", text, re.DOTALL)
    if match:
        pairs = re.findall(r"""['"]([^'"]+)['"]\s*:\s*['"]([^'"]+)['"]""", match.group(1))
        base["element_type_to_collection"] = {k: v for k, v in pairs}
        base["all_collections"] = [v for _k, v in pairs]

    # 字段
    fields: list[dict[str, Any]] = []
    for call in _ADD_FIELD_RE.finditer(text):
        body = call.group(1)
        name = _resolve_name(_FIELD_NAME_RE.search(body), consts)
        if not name:
            continue
        dtype = _DTYPE_RE.search(body)
        maxlen = _MAXLEN_RE.search(body)
        max_value: Any = None
        if maxlen:
            token = maxlen.group(1)
            max_value = consts.get(token, token if not token.isdigit() else int(token))
        if max_value is None:
            literal = re.search(r"max_length\s*=\s*(\d+)", body)
            if literal:
                max_value = int(literal.group(1))
        nullable = _NULLABLE_RE.search(body)
        primary = _PRIMARY_RE.search(body)
        auto = _AUTOID_RE.search(body)
        dim = re.search(r"dim\s*=\s*([A-Za-z_][A-Za-z0-9_]*|\d+)", body)
        note = ""
        if primary and primary.group(1) == "True":
            note = "主键" + ("（自动生成）" if auto and auto.group(1) == "True" else "")
        elif dtype and dtype.group(1) == "FLOAT_VECTOR":
            note = f"dense 向量（维度 {consts.get(dim.group(1), dim.group(1)) if dim else '?'}）"
        elif dtype and dtype.group(1) == "SPARSE_FLOAT_VECTOR":
            note = "sparse 向量（由 BM25 函数从 text 生成）"
        elif dtype and dtype.group(1) == "JSON":
            note = "任意 JSON（内容受元数据字段白名单约束）"
        fields.append(
            {
                "name": name,
                "type": dtype.group(1) if dtype else "UNKNOWN",
                "max_length": max_value,
                "nullable": bool(nullable and nullable.group(1) == "True"),
                "primary": bool(primary and primary.group(1) == "True"),
                "auto_id": bool(auto and auto.group(1) == "True"),
                "note": note,
            }
        )
    base["fields"] = fields

    # 索引与函数
    indexes: list[dict[str, Any]] = []
    for block in re.finditer(r"add_index\((.*?)\)\s*$", text, re.DOTALL | re.MULTILINE):
        body = block.group(1)
        name_match = _INDEX_RE.search(body)
        field = _resolve_name(_FIELD_NAME_RE.search(body), consts)
        if name_match or field:
            indexes.append(
                {
                    "name": name_match.group(1) if name_match else "",
                    "field": field,
                    "note": "",
                }
            )
    base["indexes"] = indexes
    functions = [
        {"name": m.group(1), "note": "text → sparse_vector（BM25）"}
        for m in re.finditer(r"add_function\((.*?)\)", text, re.DOTALL)
        for m in [_FUNCTION_RE.search(m.group(1))]
        if m
    ]
    base["functions"] = functions
    return base


def data_dictionary() -> dict[str, Any]:
    """``GET /dictionary`` 的响应体。"""
    try:
        contracts = contract_models()
        contracts_error = None
    except Exception as exc:  # noqa: BLE001
        contracts, contracts_error = [], f"{type(exc).__name__}: {exc}"
    return {
        "contracts": contracts,
        "contracts_error": contracts_error,
        "collections": collection_schema(),
        "metadata": metadata_fields(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
