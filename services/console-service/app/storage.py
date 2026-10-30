"""上传文件与运行产物的落盘。

目录布局（都在 ``<项目根>/.console/`` 下，已 gitignore）::

    .console/
      uploads/<doc_id>/source<后缀>     原始文件（**本地副本 / 兜底**）
      uploads/<doc_id>/meta.json        文件名/大小/sha256/上传时间 + storage 信息
      runs/<run_id>.json                一次流水线的全部产物
      logs/<service>.log                受管服务日志

## 统一上传样式：本地副本 + storage-service 各存一份

上传时**两件事都做**：

1. 先在本地留一份（``.console/uploads/<doc_id>/source<后缀>``，老行为不变）；
2. 再以 ``purpose=document`` 存进 storage-service（键模板
   ``documents/{document_id}/{sha256}{suffix}``），把返回的 ``bucket`` / ``path``
   记进 ``meta.json`` 的 ``storage`` 字段。

**为什么要留本地那份**：storage-service 没起、令牌不匹配、后端配置缺失时，控制台
必须还能跑流水线。这时 ``meta.warnings`` 里给一条可读的降级说明，``document.storage``
里 ``uploaded=false`` + ``error``。

读回（``read_source``）的顺序是**先本地、后 storage**：本地副本是最快的路径，
storage 是"本地被清掉了/换机器了"时的兜底。两条都失败才算找不到文档。

## 为什么运行产物要**裁剪正文**

一次 10 MB 文档的运行会产出 1.6 万个切片、每个带着 ``text`` + ``dense_text``，
不裁剪的话单个 JSON 能到几十 MB，前端拉一次就卡死。所以入库时按
``CONSOLE_PREVIEW_CHARS``（默认 4000）裁剪，并置 ``truncated: true``；
真实长度始终保留在 ``char_count`` 里，前端要显示"正文已截断显示"。
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import secrets
import time
from pathlib import Path
from typing import Any

from . import object_store
from .settings import RUNS_DIR, UPLOAD_DIR, ConsoleSettings


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def clip(text: Any, limit: int) -> tuple[str, bool]:
    """裁剪正文，返回 (文本, 是否被截断)。"""
    value = "" if text is None else str(text)
    if limit <= 0 or len(value) <= limit:
        return value, False
    return value[:limit], True


def new_id(prefix: str) -> str:
    return f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_suffix(name: str) -> str:
    match = re.search(r"(\.[A-Za-z0-9]{1,8})$", name or "")
    return match.group(1).lower() if match else ""


def guess_mime(name: str) -> str:
    """按文件名猜 mime；猜不出给 ``application/octet-stream``。

    优先级：``mimetypes`` 的标准库表 → 少量它不认识但很常见的类型（``.md`` /
    ``.mmd`` / ``.jsonl`` 等）。这个值会作为 multipart 的 ``Content-Type``
    发给 storage-service，并被它用 ``safe_suffix`` 推后缀。
    """
    guessed, _ = mimetypes.guess_type(str(name or ""))
    if guessed:
        return guessed
    extra = {
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".mmd": "text/plain",
        ".jsonl": "application/x-ndjson",
        ".ndjson": "application/x-ndjson",
        ".tsv": "text/tab-separated-values",
        ".log": "text/plain",
    }
    return extra.get(safe_suffix(name), "application/octet-stream")


# --------------------------------------------------------------------------- #
# storage-service 侧的状态（meta["storage"] / document.storage）
# --------------------------------------------------------------------------- #
def empty_storage_state(*, enabled: bool = False, error: str | None = None) -> dict[str, Any]:
    """没有 storage 信息时的**规范形状**（老 ``meta.json`` 也按这个补齐）。

    前端只依赖这几个键存在：``enabled`` / ``uploaded`` / ``backend`` / ``bucket`` /
    ``path`` / ``error``。多出来的键是给人看的诊断信息。
    """
    return {
        "enabled": bool(enabled),
        "uploaded": False,
        "purpose": "document",
        "backend": None,
        "bucket": "",
        "path": "",
        "url": "",
        "sha256": "",
        "size": 0,
        "mime_type": "",
        "object_created": None,
        "object_existed": None,
        "error": error,
    }


def storage_state(meta: dict[str, Any] | None) -> dict[str, Any]:
    """从 meta 里取规范化的 storage 状态（缺了就补一个"未启用"的空壳）。"""
    current = (meta or {}).get("storage")
    if not isinstance(current, dict):
        return empty_storage_state()
    state = empty_storage_state(enabled=bool(current.get("enabled")))
    state.update({key: current[key] for key in state if key in current})
    return state


def _store_to_storage(
    settings: ConsoleSettings,
    *,
    doc_id: str,
    name: str,
    data: bytes,
    digest: str,
    source_type: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """把上传的文件存进 storage-service；返回 ``(storage 状态, warnings)``。

    **绝不抛异常**：任何失败都降级成 ``uploaded=false`` + 一条 warning。控制台的
    上传接口必须"storage 没起也能用"，否则一个可选依赖会把整条链路拖死。
    """
    state = empty_storage_state(enabled=bool(settings.storage_enabled))
    state["purpose"] = "document"
    state["sha256"] = digest
    state["size"] = len(data)
    state["mime_type"] = guess_mime(name)

    if not settings.storage_enabled:
        # 显式关掉不算降级 —— 用户就是这么配的，不该报 warning。
        return state, []

    try:
        result = object_store.upload_document(
            settings,
            data=data,
            filename=name,
            content_type=state["mime_type"],
            document_id=doc_id,
            source_type=source_type or "console_upload",
            sha256=digest,
        )
    except object_store.StorageClientError as exc:
        reason = str(exc)
        state["error"] = reason
        return state, [
            "storage-degraded: 未能写入 storage-service（"
            + reason
            + "）；已降级为本地副本，控制台仍可运行"
        ]

    state["uploaded"] = True
    state["backend"] = result.get("storage_backend")
    state["bucket"] = str(result.get("bucket") or "")
    state["path"] = str(result.get("path") or result.get("object_name") or "")
    state["url"] = str(result.get("url") or "")
    state["object_created"] = result.get("object_created")
    state["object_existed"] = result.get("object_existed")
    if result.get("sha256"):
        state["sha256"] = str(result["sha256"])
    if result.get("size") is not None:
        state["size"] = int(result["size"])
    if result.get("mime_type"):
        state["mime_type"] = str(result["mime_type"])
    return state, []


# --------------------------------------------------------------------------- #
# 文档
# --------------------------------------------------------------------------- #
def _doc_dir(doc_id: str) -> Path:
    return Path(UPLOAD_DIR) / doc_id


def _meta_path(doc_id: str) -> Path:
    return _doc_dir(doc_id) / "meta.json"


def save_upload(
    name: str,
    data: bytes,
    *,
    kb_code: str = "",
    business_domain_code: str = "",
    document_id: str = "",
    source_type: str = "",
    settings: ConsoleSettings | None = None,
) -> dict[str, Any]:
    """落盘一个上传文件，返回文档元信息。

    三条路都汇聚到这里（multipart 上传 / 原始字节流上传 / 直接调用）：

    1. **本地副本**：``.console/uploads/<doc_id>/source<后缀>``（老行为，必须保留）；
    2. **storage-service**：以 ``purpose=document`` 存一份，``bucket``/``path``
       记进 ``meta["storage"]``；
    3. **降级**：第 2 步失败只写 ``meta["warnings"]``，**不抛异常** ——
       上传接口对外的 ``{ok:true}`` 信封不受影响。

    ``document_id`` 可以是调用方指定的（multipart 上传允许前端带一个），
    不传就自己生成 ``doc-<时间戳>-<随机>``。
    """
    settings = settings or ConsoleSettings.from_env()
    doc_id = (document_id or "").strip() or new_id("doc")
    directory = _doc_dir(doc_id)
    directory.mkdir(parents=True, exist_ok=True)
    suffix = safe_suffix(name)
    source = directory / f"source{suffix}"
    source.write_bytes(data)
    digest = sha256_bytes(data)
    state, warnings = _store_to_storage(
        settings,
        doc_id=doc_id,
        name=name or f"upload{suffix}",
        data=data,
        digest=digest,
        source_type=source_type,
    )
    meta = {
        "doc_id": doc_id,
        "name": name or f"upload{suffix}",
        "size": len(data),
        "sha256": digest,
        "suffix": suffix,
        "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "kb_code": kb_code,
        "business_domain_code": business_domain_code,
        "source_type": source_type,
        # 统一上传样式的落点：这份文档在 storage-service 里的坐标（以及是否降级）。
        "storage": state,
        "warnings": list(warnings),
        "runs": [],
    }
    _meta_path(doc_id).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def load_meta(doc_id: str) -> dict[str, Any] | None:
    path = _meta_path(doc_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def save_meta(meta: dict[str, Any]) -> None:
    _meta_path(meta["doc_id"]).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def read_source(
    doc_id: str, *, settings: ConsoleSettings | None = None
) -> tuple[str, bytes] | None:
    """读原始文件，返回 ``(文件名, 字节)``；两条路都失败返回 ``None``。

    1. **优先本地副本**（``.console/uploads/<doc_id>/source<后缀>``）—— 最快，且
       storage-service 不在时也能跑；
    2. 本地没有（被清理 / 换了机器 / storage 直接写入的文档）才去 storage-service
       下载（``GET {CONSOLE_STORAGE_DOWNLOAD_PATH}?bucket=..&key=..``）。

    刻意**不把下载结果回填成本地副本**：回填会让"本地副本"的含义从"上传时那一份"
    变成"最近读到的那一份"，出问题时反而更难判断内容来源。缓存该由部署层去做。
    """
    meta = load_meta(doc_id)
    if meta is None:
        return None
    path = _doc_dir(doc_id) / f"source{meta.get('suffix') or ''}"
    if path.is_file():
        return str(meta.get("name") or path.name), path.read_bytes()

    state = storage_state(meta)
    settings = settings or ConsoleSettings.from_env()
    if not (settings.storage_enabled and state.get("bucket") and state.get("path")):
        return None
    try:
        payload = object_store.download_object(
            settings, bucket=str(state["bucket"]), key=str(state["path"])
        )
    except object_store.StorageClientError:
        return None
    if payload is None:
        return None
    return str(meta.get("name") or path.name), payload[1]


def list_documents() -> list[dict[str, Any]]:
    """按上传时间倒序列出文档（带最近一次运行的摘要）。

    每一份都**保证**带 ``storage``（bucket/backend/path）与 ``warnings`` —— 老
    ``meta.json`` 里没有这两个字段时按"未启用"补齐，前端不用做兼容分支。
    """
    root = Path(UPLOAD_DIR)
    if not root.is_dir():
        return []
    result: list[dict[str, Any]] = []
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        meta = load_meta(directory.name)
        if meta is None:
            continue
        summaries: list[dict[str, Any]] = []
        for run_id in meta.get("runs", [])[-5:]:
            run = load_run(run_id, with_payload=False)
            if run is None:
                continue
            stages = run.get("stages", {})
            summaries.append(
                {
                    "run_id": run_id,
                    "at": run.get("at"),
                    "stages": run.get("options", {}).get("stages") or list(stages.keys()),
                    "ok": run.get("ok"),
                    "elapsed_ms": run.get("elapsed_ms"),
                    "element_count": (stages.get("parse") or {}).get("count")
                    or (stages.get("filter") or {}).get("count")
                    or 0,
                    "chunk_count": (stages.get("chunk") or {}).get("count") or 0,
                }
            )
        result.append(
            {
                **meta,
                "storage": storage_state(meta),
                "warnings": list(meta.get("warnings") or []),
                "runs": summaries,
            }
        )
    result.sort(key=lambda item: str(item.get("uploaded_at") or ""), reverse=True)
    return result


def delete_document(doc_id: str, *, settings: ConsoleSettings | None = None) -> bool:
    """删掉文档：**先删 storage 里的对象，再删本地目录**。

    顺序很重要 —— 本地 ``meta.json`` 里存着 storage 的 ``bucket``/``path``，本地目录
    先删掉就再也找不到那个对象了（会留下永远清不掉的垃圾对象）。

    storage 那边的删除是**尽力而为**：删失败（服务没起 / 令牌不对）不影响本地删除，
    也不报错 —— 本接口的契约是"本地文档没了就算删掉了"。返回值仍是 ``bool``，
    与老版本一致（前端与自检都依赖它）。
    """
    directory = _doc_dir(doc_id)
    if not directory.is_dir():
        return False

    meta = load_meta(doc_id) or {}
    state = storage_state(meta)
    settings = settings or ConsoleSettings.from_env()
    if settings.storage_enabled and state.get("bucket") and state.get("path"):
        try:
            object_store.delete_object(
                settings,
                bucket=str(state["bucket"]),
                key=str(state["path"]),
                document_id=doc_id,
                source_type=str(meta.get("source_type") or "console_upload"),
            )
        except object_store.StorageClientError:
            # 幂等语义： "已不存在" 在 storage-service 那边就是成功；真失败也只记不抛。
            pass

    import shutil

    shutil.rmtree(directory, ignore_errors=True)
    return True


# --------------------------------------------------------------------------- #
# 运行产物
# --------------------------------------------------------------------------- #
def _run_path(run_id: str) -> Path:
    return Path(RUNS_DIR) / f"{run_id}.json"


def save_run(doc_id: str, run: dict[str, Any]) -> str:
    """保存一次运行，并把 run_id 记到文档 meta 上。"""
    run_id = run.get("run_id") or new_id("run")
    run["run_id"] = run_id
    run["doc_id"] = doc_id
    path = _run_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    meta = load_meta(doc_id)
    if meta is not None:
        runs = list(meta.get("runs") or [])
        runs.append(run_id)
        meta["runs"] = runs[-20:]
        save_meta(meta)
    return run_id


def load_run(run_id: str, *, with_payload: bool = True) -> dict[str, Any] | None:
    path = _run_path(run_id)
    if not path.is_file():
        return None
    try:
        run = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not with_payload:
        for stage in (run.get("stages") or {}).values():
            if isinstance(stage, dict):
                stage.pop("elements", None)
                stage.pop("chunks", None)
    return run


def latest_run(doc_id: str) -> dict[str, Any] | None:
    meta = load_meta(doc_id)
    if meta is None:
        return None
    runs = list(meta.get("runs") or [])
    while runs:
        run = load_run(runs[-1])
        if run is not None:
            return run
        runs.pop()
    return None


__all__ = [
    "clip",
    "delete_document",
    "empty_storage_state",
    "guess_mime",
    "latest_run",
    "list_documents",
    "load_meta",
    "load_run",
    "new_id",
    "read_source",
    "safe_suffix",
    "save_meta",
    "save_run",
    "save_upload",
    "sha256_bytes",
    "storage_state",
]
