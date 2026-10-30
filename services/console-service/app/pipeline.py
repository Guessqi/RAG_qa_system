"""跑一次"解析 → 过滤 → 切片"，把产物整理成前端要的形状。

## 两个刻意的设计

**1. 解析阶段有 ``emulate`` 模式**

真实解析服务需要 OCR / VLM / Milvus，本机通常起不来。``emulate`` 用与保真度测试
**同一份** `emulate_parser_segments`（从 ``scripts/check_chunk_fidelity.py`` 复用，
取不到时退回本文件内的等价实现）按解析侧规则预切片，于是控制台开箱可用，
且看到的元素粒度与解析服务一致。真实解析服务可达时用 ``real``。

**2. 复刻编排器的契约守卫**

``unify_parser_chunking`` 打开时，控制台会调 ``mark_parser_chunked`` 做同样的事，
**包括超限就抛 `ParserChunkContractError`**。这样控制台里能直接看到
"守卫会拦下这篇文档"的真实行为，而不是把未切片的元素悄悄交给下游截断。
"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ingest_contracts import (
    ChunkRequest,
    Element,
    FilterRequest,
    ParseResult,
    ParserChunkContractError,
    mark_parser_chunked,
)

from .config_store import build_values_view
from .settings import PROJECT_ROOT, ConsoleSettings
from .storage import clip, new_id, read_source, safe_suffix, save_run

PARSE_FILE_FIELD = "file"
PARSE_PATH = "/api/v1/extractor"
EMULATED_PARSER_CAP = 600
_ASCII_MIN_CHARS = 400

TEXT_LIKE_SUFFIXES = frozenset(
    {
        # 文档 / 标记
        ".md", ".markdown", ".mmd", ".txt", ".text", ".rst", ".adoc", ".tex",
        # 结构化文本
        ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".toml",
        ".ini", ".cfg", ".conf", ".properties", ".env", ".xml", ".html", ".htm",
        ".sql", ".log",
        # 代码
        ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".java", ".go",
        ".rs", ".rb", ".php", ".cs", ".c", ".h", ".cpp", ".hpp", ".kt", ".scala",
        ".swift", ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1", ".pl", ".r",
    }
)
"""``emulate`` 模式下**能安全按 UTF-8 解码**的后缀白名单。

为什么需要它：``emulate`` 只是把字节 ``decode("utf-8", errors="replace")`` 再按解析侧
规则预切片。对 PDF/DOCX/XLSX/图片这类**二进制容器**来说，解出来的必然是乱码 ——
跑出来的元素、切片、二次切片判定全都不能代表真实解析效果。控制台必须**明确说清楚**，
让人别拿这份结果下结论。**注意：只警告，不拦截**（照跑），因为"看一眼乱码长什么样"
本身也是有用的排障手段。
"""


def is_text_like(name: str) -> bool:
    """文件名后缀是否属于文本类（白名单见 ``TEXT_LIKE_SUFFIXES``）。

    没有后缀视为**非**文本类：``emulate`` 之后解码结果不可信，宁枉勿纵。
    """
    return safe_suffix(name) in TEXT_LIKE_SUFFIXES


def emulate_format_warnings(options: "RunOptions", name: str) -> list[dict[str, Any]]:
    """``parse_mode=emulate`` 遇到非文本格式时产出的警告（形状与 ``run.errors`` 一致）。

    形状刻意与 ``run.errors`` 条目的 ``{stage, code, message}`` 对齐：前端可以把
    ``warnings[].message`` 原样展示，处置建议的写法和错误信息同级。返回空列表表示
    "没有可警告的"（文本类，或根本没走 emulate）。

    **只警告，不拦截**：不做成 error、不改 ``run.ok``，因为"看一眼乱码长什么样"
    本身也是有用的排障手段，硬拦反而会挡住链路验证。
    """
    if str(options.parse_mode).lower() != "emulate" or is_text_like(name):
        return []
    suffix = safe_suffix(name) or "(无后缀)"
    return [
        {
            "stage": "parse",
            "code": "emulate_binary_format",
            "message": (
                f"文件后缀 {suffix} 不是文本类格式，emulate 只是把字节按 UTF-8 解码，"
                "PDF / DOCX / XLSX / 图片等二进制内容会解出乱码，"
                "因此本次的元素、切片与二次切片判定都不代表真实解析效果。"
                "要拿到真实结果，请改用真实解析服务（parse_mode=real）"
                "并先把解析服务起起来（真实解析需要 OCR / VLM / Milvus）；"
                "只想验证链路与切片口径的话，请改用文本类文件"
                "（.md / .txt / .csv / .json 等）。本次仍照常执行，未做拦截。"
            ),
        }
    ]


# --------------------------------------------------------------------------- #
# 解析侧模拟切片（优先复用保真度测试里那份已验证的实现）
# --------------------------------------------------------------------------- #
def _load_emulator():
    """从 ``scripts/check_chunk_fidelity.py`` 取 ``emulate_parser_segments``。

    复用而不是重写：那份实现在保真度测试里被反复验证过，两边行为必须一致。
    取不到（例如单独部署 console-service）时退回本文件内的等价实现。
    """
    scripts = PROJECT_ROOT / "scripts"
    if scripts.is_dir() and str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    try:
        from check_chunk_fidelity import emulate_parser_segments  # type: ignore

        return emulate_parser_segments, EMULATED_PARSER_CAP, "scripts/check_chunk_fidelity.py"
    except Exception:  # noqa: BLE001
        return _fallback_segments, EMULATED_PARSER_CAP, "console-service 内置实现"


def _fallback_segments(text: str, cap: int = EMULATED_PARSER_CAP) -> list[str]:
    """本文件内的等价实现：按空行成块，超长块再按句子切到 cap 以内。"""
    segments: list[str] = []
    for block in re.split(r"\n\s*\n", text or ""):
        block = block.strip("\n")
        if not block.strip():
            continue
        segments.extend(_split_long(block, cap))
    return segments or ([text] if text else [])


def _split_long(block: str, cap: int) -> list[str]:
    if len(block) <= cap:
        return [block]
    pieces: list[str] = []
    buffer = ""
    for sentence in re.split(r"(?<=[。！？；.!?;])\s*", block):
        if not sentence:
            continue
        if len(buffer) + len(sentence) <= cap:
            buffer += sentence
            continue
        if buffer:
            pieces.append(buffer)
        while len(sentence) > cap:
            pieces.append(sentence[:cap])
            sentence = sentence[cap:]
        buffer = sentence
    if buffer:
        pieces.append(buffer)
    return [p for p in pieces if p.strip()]


# --------------------------------------------------------------------------- #
# 运行参数
# --------------------------------------------------------------------------- #
@dataclass
class RunOptions:
    parse_mode: str = "emulate"
    # emulate 模式下，是否像真实解析服务那样给元素打 ``pre_chunked``。
    #
    # 真实解析服务对 md/ppt 会打标记、对 pdf/docx/xlsx **不打** —— 后者在旧世界里
    # 会被下游二次切片。想看"二次切片"长什么样，就把这个关掉，
    # 同时关掉 ``unify_parser_chunking``（否则编排器会补上标记）。
    emulate_mark_pre_chunked: bool = True
    # emulate 模式下按多大字符数预切片（默认 600 = 解析侧 CHUNKING_MAX_CHARACTERS）。
    #
    # 调**大**它是为了复现历史上"整篇一个元素"的形态（`.txt` 就是）：那种元素会超出
    # 下游 512 **token** 的预算，于是被二次切片、多块继承同一个 element_id，
    # 最终撞上"解析侧全局序号重复"的硬闸门整篇拒收。
    # 想看"二次切片"长什么样，就把它调大（例如 4000）+ 关掉下面两个标记开关。
    emulate_cap: int = 600
    enable_filter: bool = True
    enable_chunk: bool = True
    unify_parser_chunking: bool = True
    parser_chunk_max_chars: int = 1000
    chunk_index_mode: str = "parser_element_id"
    table_ingest_new_pipeline: bool = True
    table_ingest_max_chars: int = 4000

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None) -> "RunOptions":
        """缺省项取**配置开关的当前生效值**，让控制台与配置页保持一致。"""
        payload = payload or {}
        values = build_values_view()["values"]

        def effective(name: str, fallback: Any) -> Any:
            entry = values.get(name)
            return entry["effective"] if entry and entry["effective"] is not None else fallback

        def pick(key: str, config_name: str, fallback: Any) -> Any:
            if key in payload and payload[key] is not None:
                return payload[key]
            return effective(config_name, fallback)

        return cls(
            parse_mode=str(pick("parse_mode", "CONSOLE_PARSE_MODE", "emulate")),
            emulate_mark_pre_chunked=bool(pick("emulate_mark_pre_chunked", "", True)),
            emulate_cap=int(pick("emulate_cap", "", 600)),
            enable_filter=bool(pick("enable_filter", "CONSOLE_ENABLE_FILTER", True)),
            enable_chunk=bool(pick("enable_chunk", "CONSOLE_ENABLE_CHUNK", True)),
            unify_parser_chunking=bool(
                pick("unify_parser_chunking", "INGEST_UNIFY_PARSER_CHUNKING", True)
            ),
            parser_chunk_max_chars=int(
                pick("parser_chunk_max_chars", "INGEST_PARSER_CHUNK_MAX_CHARS", 1000)
            ),
            chunk_index_mode=str(
                pick("chunk_index_mode", "INGEST_CHUNK_INDEX_MODE", "parser_element_id")
            ),
            table_ingest_new_pipeline=bool(
                pick("table_ingest_new_pipeline", "INGEST_TABLE_NEW_PIPELINE", True)
            ),
            table_ingest_max_chars=int(pick("table_ingest_max_chars", "INGEST_TABLE_MAX_CHARS", 4000)),
        )

    def stages(self) -> list[str]:
        stages = ["parse"]
        if self.enable_filter:
            stages.append("filter")
        if self.enable_chunk:
            stages.append("chunk")
        return stages

    def to_dict(self) -> dict[str, Any]:
        return {
            "parse_mode": self.parse_mode,
            "emulate_mark_pre_chunked": self.emulate_mark_pre_chunked,
            "emulate_cap": self.emulate_cap,
            "enable_filter": self.enable_filter,
            "enable_chunk": self.enable_chunk,
            "unify_parser_chunking": self.unify_parser_chunking,
            "parser_chunk_max_chars": self.parser_chunk_max_chars,
            "chunk_index_mode": self.chunk_index_mode,
            "table_ingest_new_pipeline": self.table_ingest_new_pipeline,
            "table_ingest_max_chars": self.table_ingest_max_chars,
            "stages": self.stages(),
        }


# --------------------------------------------------------------------------- #
# 各阶段
# --------------------------------------------------------------------------- #
def _squeeze(text: Any) -> str:
    return re.sub(r"\s+", "", "" if text is None else str(text))


def _element_payload(element: Element, limit: int, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    text, truncated = clip(element.text, limit)
    payload = {
        "element_id": element.element_id,
        "content_type": element.content_type,
        "type": element.type,
        "text": text,
        "truncated": truncated,
        "char_count": len(element.text or ""),
        "metadata": element.metadata or {},
    }
    if extra:
        payload.update(extra)
    return payload


def _http_post_json(
    client: httpx.Client, url: str, payload: dict[str, Any]
) -> dict[str, Any]:
    response = client.post(url, json=payload)
    response.raise_for_status()
    return response.json()


def _stage_parse(
    client: httpx.Client,
    settings: ConsoleSettings,
    name: str,
    data: bytes,
    options: RunOptions,
) -> dict[str, Any]:
    """解析阶段。"""
    started = time.perf_counter()
    stage: dict[str, Any] = {"elements": [], "warnings": [], "count": 0}

    if options.parse_mode == "real":
        url = f"{settings.url_for('parse')}{PARSE_PATH}"
        stage["url"] = url
        stage["mode"] = "real"
        try:
            response = client.post(
                url,
                files={PARSE_FILE_FIELD: (name, data, "application/octet-stream")},
                timeout=settings.request_timeout,
            )
            response.raise_for_status()
            parsed = ParseResult.model_validate(response.json())
        except Exception as exc:  # noqa: BLE001
            stage["ok"] = False
            stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            stage["error"] = (
                f"调用真实解析服务失败（{url}）：{type(exc).__name__}: {exc}。"
                "本机通常起不了解析服务（需 OCR/VLM/Milvus），可改用 parse_mode=emulate。"
            )
            return stage
        elements = parsed.elements
        stage["warnings"] = [w.model_dump() for w in (parsed.warnings or [])]
        stage["parser_meta"] = parsed.parser_meta or {}
    else:
        emulator, cap, emulator_origin = _load_emulator()
        stage["mode"] = "emulate"
        stage["emulator"] = emulator_origin
        stage["url"] = None
        text = data.decode("utf-8", errors="replace")
        effective_cap = max(50, int(options.emulate_cap or cap))
        stage["emulate_cap"] = effective_cap
        segments = (
            emulator(text, effective_cap) if _accepts_cap(emulator) else emulator(text)
        )
        metadata_base: dict[str, Any] = {"source": name, "emulated": True}
        if options.emulate_mark_pre_chunked:
            # 真实解析服务对 md/ppt 就是这样的；pdf/docx/xlsx 则不打（旧世界会二次切片）
            metadata_base["pre_chunked"] = True
            metadata_base["chunking_owner"] = "unstructured_parser"
        elements = [
            Element(
                element_id=str(index),
                content_type="text",
                text=segment,
                type="NarrativeText",
                metadata=dict(metadata_base),
            )
            for index, segment in enumerate(segments)
        ]

    stage["elements"] = [_element_payload(el, settings.preview_chars) for el in elements]
    stage["count"] = len(elements)
    stage["ok"] = True
    stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    stage["_elements"] = elements
    return stage


def _accepts_cap(func: Any) -> bool:
    try:
        import inspect

        params = inspect.signature(func).parameters
        return len(params) >= 2
    except (TypeError, ValueError):
        return False


def _stage_filter(
    client: httpx.Client,
    settings: ConsoleSettings,
    meta: dict[str, Any],
    elements: list[Element],
    options: RunOptions,
) -> dict[str, Any]:
    started = time.perf_counter()
    url = f"{settings.url_for('filter')}/v1/filter"
    stage: dict[str, Any] = {"url": url, "elements": [], "warnings": [], "count": 0}
    payload = FilterRequest(
        document_id=meta["doc_id"],
        file_name=str(meta.get("name") or ""),
        file_type=str(meta.get("suffix") or "").lstrip(".") or "txt",
        elements=elements,
        chunk_index_mode=options.chunk_index_mode,
    ).model_dump(mode="json")
    try:
        body = _http_post_json(client, url, payload)
    except Exception as exc:  # noqa: BLE001
        stage["ok"] = False
        stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        stage["error"] = f"调用过滤服务失败（{url}）：{type(exc).__name__}: {exc}"
        return stage

    filtered = [Element.model_validate(item) for item in body.get("elements", [])]
    stats = body.get("stats") or {}
    stage["elements"] = [
        _element_payload(
            el,
            settings.preview_chars,
            extra={"truncated_by_filter": bool(stats.get("truncated"))},
        )
        for el in filtered
    ]
    stage["count"] = len(filtered)
    stage["dropped_empty"] = stats.get("dropped_empty")
    stage["stats"] = stats
    stage["warnings"] = body.get("warnings") or []
    stage["status"] = body.get("status")
    stage["ok"] = True
    stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    stage["_elements"] = filtered
    return stage


def _stage_chunk(
    client: httpx.Client,
    settings: ConsoleSettings,
    meta: dict[str, Any],
    elements: list[Element],
    options: RunOptions,
) -> dict[str, Any]:
    started = time.perf_counter()
    url = f"{settings.url_for('chunk')}/v1/chunk"
    stage: dict[str, Any] = {"url": url, "chunks": [], "warnings": [], "count": 0}

    def build(mode: str) -> dict[str, Any]:
        return ChunkRequest(
            document_id=meta["doc_id"],
            file_name=str(meta.get("name") or ""),
            elements=elements,
            business_domain_code=str(meta.get("business_domain_code") or "console"),
            kb_code=str(meta.get("kb_code") or "console"),
            level=1,
            chunk_index_mode=mode,  # type: ignore[arg-type]
            table_ingest_new_pipeline=options.table_ingest_new_pipeline,
            table_ingest_max_chars=options.table_ingest_max_chars,
        ).model_dump(mode="json")

    mode = options.chunk_index_mode
    body: dict[str, Any] | None = None
    fallback_note = ""
    try:
        body = _http_post_json(client, url, build(mode))
    except httpx.HTTPStatusError as exc:
        if mode == "parser_element_id":
            # 生产口径被拒 → 退到 legacy，仅为把内容展示出来（与保真度测试同口径）
            mode = "legacy"
            fallback_note = (
                "生产口径（parser_element_id）被切片服务拒绝，已退回 legacy 仅用于展示内容："
                f"HTTP {exc.response.status_code} {exc.response.text[:300]}"
            )
            try:
                body = _http_post_json(client, url, build(mode))
            except Exception as inner:  # noqa: BLE001
                stage["ok"] = False
                stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
                stage["error"] = f"{fallback_note}；legacy 也失败：{type(inner).__name__}: {inner}"
                return stage
        else:
            stage["ok"] = False
            stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            stage["error"] = (
                f"调用切片服务失败（{url}）：HTTP {exc.response.status_code} "
                f"{exc.response.text[:500]}"
            )
            return stage
    except Exception as exc:  # noqa: BLE001
        stage["ok"] = False
        stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        stage["error"] = f"调用切片服务失败（{url}）：{type(exc).__name__}: {exc}"
        return stage

    assert body is not None
    chunks = sorted(body.get("chunks", []), key=lambda c: c.get("chunk_index", 0))
    origins = _annotate_origins(elements, chunks, mode)

    rendered: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks):
        text, truncated = clip(chunk.get("text"), settings.preview_chars)
        dense, dense_truncated = clip(chunk.get("dense_text"), settings.preview_chars)
        rendered.append(
            {
                "chunk_index": chunk.get("chunk_index"),
                "chunk_id": chunk.get("chunk_id"),
                "milvus_id": chunk.get("milvus_id"),
                "collection": chunk.get("collection"),
                "content_type": chunk.get("content_type"),
                "char_count": len(str(chunk.get("text") or "")),
                "text": text,
                "truncated": truncated,
                "dense_text": dense,
                "dense_truncated": dense_truncated,
                "origin": origins[index],
                "metadata": chunk.get("metadata") or {},
            }
        )

    stage["chunks"] = rendered
    stage["count"] = len(rendered)
    stage["mode"] = mode
    stage["collection_stats"] = body.get("collection_stats") or {}
    stage["warnings"] = body.get("warnings") or []
    stage["status"] = body.get("status")
    if fallback_note:
        stage["fallback_note"] = fallback_note
    stage["ok"] = True
    stage["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    stage["_resplit"] = sum(
        1 for item in origins.values() if item.get("resplit")
    )
    return stage


def _related(left: str, right: str, *, min_len: int = 4) -> bool:
    """两段文本是否有**包含关系**（任一方是另一方的子串）。

    这是判定归属的核心：一个解析元素被切开后，

    * **第一块**是元素文本的前缀 → ``left in right``；
    * **后续块**是元素文本的**子串**（不是前缀！）→ 同样 ``left in right``。

    只认前缀是本模块最初版本的 bug：第二块永远归不上，于是"二次切片"永远测不出来。
    """
    if not left or not right:
        return False
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) < min_len:
        return shorter == longer
    return shorter in longer


def _find_owner(
    text: str,
    squeezed: dict[str, str],
    mode: str,
    chunk_index: Any,
) -> str | None:
    """给一个 chunk 找它的源解析元素。"""
    # 1) parser 模式的强线索：chunk_index 就是 element_id（但内容必须对得上）
    if mode == "parser_element_id":
        candidate = str(chunk_index)
        element_text = squeezed.get(candidate)
        if element_text is not None and _related(text, element_text):
            return candidate

    # 2) 退到内容匹配：取**最具体**的那个（元素文本最长）
    best: str | None = None
    for element_id, element_text in squeezed.items():
        if not _related(text, element_text):
            continue
        if best is None or len(element_text) > len(squeezed[best]):
            best = element_id
    return best


def _annotate_origins(
    elements: list[Element], chunks: list[dict[str, Any]], mode: str
) -> dict[int, dict[str, Any]]:
    """判定每个 chunk 来自哪个解析元素、以及该元素是否被**二次切片**。

    判定以**内容**为权威（比只看 ``chunk_index`` 可靠）：

    1. parser 模式下 ``chunk_index`` 就是源 ``element_id``，先按它配对，
       但要求"清洗后文本确实对得上"（元素文本是 chunk 文本的前缀，或反之）；
    2. 对不上（或 legacy 模式）就退到内容前缀匹配；
    3. 同一个源元素对应多个 chunk ⇒ ``resplit = True``（就是被二次切片）。

    比较用**去空白**文本，因为清洗会规范化空白。
    """
    squeezed: dict[str, str] = {
        str(el.element_id): _squeeze(el.text) for el in elements
    }

    assignment: dict[int, str | None] = {}
    for index, chunk in enumerate(chunks):
        assignment[index] = _find_owner(
            _squeeze(chunk.get("text")), squeezed, mode, chunk.get("chunk_index")
        )

    counts: dict[str, int] = {}
    for owner in assignment.values():
        if owner is not None:
            counts[owner] = counts.get(owner, 0) + 1

    result: dict[int, dict[str, Any]] = {}
    for index, chunk in enumerate(chunks):
        owner = assignment[index]
        if owner is None:
            result[index] = {
                "element_id": None,
                "char_count": None,
                "resplit": False,
                "note": "无法归属到解析元素（内容对不上，可能被清洗改写）",
            }
            continue
        element_len = len(squeezed.get(owner, ""))
        total = counts.get(owner, 1)
        resplit = total > 1
        result[index] = {
            "element_id": owner,
            "char_count": element_len,
            "resplit": resplit,
            "chunk_of_element": total,
            "note": (
                f"该解析元素被切成 {total} 个 chunk（**二次切片**）"
                if resplit
                else "原样透传（未二次切片）"
            ),
        }
    return result


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def run_pipeline(
    settings: ConsoleSettings,
    doc_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """跑一次流水线并落盘，返回完整 run 结构（形状对齐 API.md §4）。"""
    options = RunOptions.from_payload(payload)
    meta = None
    source = read_source(doc_id, settings=settings)
    run: dict[str, Any] = {
        "run_id": new_id("run"),
        "doc_id": doc_id,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "options": options.to_dict(),
        "ok": False,
        "elapsed_ms": 0.0,
        "stages": {},
        "errors": [],
        # warnings 与 errors 分开：警告不改变 run.ok，只解释"这份结果能信到什么程度"。
        "warnings": [],
    }
    if source is None:
        run["errors"].append(
            {"stage": "load", "code": "not_found", "message": f"找不到文档源文件：{doc_id}"}
        )
        return run
    name, data = source

    from .storage import load_meta

    meta = load_meta(doc_id) or {"doc_id": doc_id, "name": name}
    # emulate + 二进制格式：**只警告不拦截**，因为"看一眼乱码"也是有用的排障手段。
    format_warnings = emulate_format_warnings(options, name)
    run["warnings"].extend(format_warnings)
    started = time.perf_counter()

    with httpx.Client(timeout=settings.request_timeout) as client:
        parse_stage = _stage_parse(client, settings, name, data, options)
        elements: list[Element] = parse_stage.pop("_elements", [])
        if format_warnings:
            # 也放进解析阶段的 warnings：前端在"解析结果"面板里就能直接看到，
            # 不必翻 run 顶层。
            parse_stage.setdefault("warnings", [])
            parse_stage["warnings"] = list(parse_stage["warnings"]) + format_warnings
        run["stages"]["parse"] = parse_stage
        if not parse_stage.get("ok"):
            run["errors"].append(
                {
                    "stage": "parse",
                    "code": "stage_failed",
                    "message": str(parse_stage.get("error") or "解析阶段失败"),
                }
            )
            run["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            save_run(doc_id, run)
            return run

        current = elements

        if options.enable_filter:
            filter_stage = _stage_filter(client, settings, meta, current, options)
            current = filter_stage.pop("_elements", [])
            run["stages"]["filter"] = filter_stage
            if not filter_stage.get("ok"):
                run["errors"].append(
                    {
                        "stage": "filter",
                        "code": "stage_failed",
                        "message": str(filter_stage.get("error") or "过滤阶段失败"),
                    }
                )
                run["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
                save_run(doc_id, run)
                return run

        # ---- 统一切片口径 + 契约守卫（复刻编排器行为） ----
        if options.unify_parser_chunking:
            try:
                changed = mark_parser_chunked(
                    current, max_chars=options.parser_chunk_max_chars or None
                )
                run["stages"].setdefault("parse", {})["unified_pre_chunked"] = changed
                run["stages"]["parse"]["unified_pre_chunked_total"] = len(current)
                # 标注会改 metadata，重渲染一遍让前端看到 pre_chunked/chunking_owner
                run["stages"]["parse"]["elements"] = [
                    _element_payload(el, settings.preview_chars) for el in current
                ]
                if options.enable_filter and "filter" in run["stages"]:
                    run["stages"]["filter"]["elements"] = [
                        _element_payload(el, settings.preview_chars) for el in current
                    ]
            except ParserChunkContractError as exc:
                run["errors"].append(
                    {"stage": "guard", "code": "parser_chunk_contract", "message": str(exc)}
                )
                run["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
                save_run(doc_id, run)
                return run

        if options.enable_chunk:
            chunk_stage = _stage_chunk(client, settings, meta, current, options)
            chunk_stage.pop("_resplit", None)
            run["stages"]["chunk"] = chunk_stage
            if not chunk_stage.get("ok"):
                run["errors"].append(
                    {
                        "stage": "chunk",
                        "code": "stage_failed",
                        "message": str(chunk_stage.get("error") or "切片阶段失败"),
                    }
                )
        else:
            run["ok"] = True

    if options.enable_chunk:
        run["ok"] = bool(run["stages"].get("chunk", {}).get("ok"))
    run["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    save_run(doc_id, run)
    return run


__all__ = [
    "TEXT_LIKE_SUFFIXES",
    "RunOptions",
    "emulate_format_warnings",
    "is_text_like",
    "run_pipeline",
]
