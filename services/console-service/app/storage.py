"""上传文件与运行产物的落盘。

目录布局（都在 ``<项目根>/.console/`` 下，已 gitignore）::

    .console/
      uploads/<doc_id>/source<后缀>     原始文件
      uploads/<doc_id>/meta.json        文件名/大小/sha256/上传时间
      runs/<run_id>.json                一次流水线的全部产物
      logs/<service>.log                受管服务日志

## 为什么运行产物要**裁剪正文**

一次 10 MB 文档的运行会产出 1.6 万个切片、每个带着 ``text`` + ``dense_text``，
不裁剪的话单个 JSON 能到几十 MB，前端拉一次就卡死。所以入库时按
``CONSOLE_PREVIEW_CHARS``（默认 4000）裁剪，并置 ``truncated: true``；
真实长度始终保留在 ``char_count`` 里，前端要显示"正文已截断显示"。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

from .settings import RUNS_DIR, UPLOAD_DIR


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
) -> dict[str, Any]:
    """落盘一个上传文件，返回文档元信息。"""
    doc_id = new_id("doc")
    directory = _doc_dir(doc_id)
    directory.mkdir(parents=True, exist_ok=True)
    suffix = safe_suffix(name)
    source = directory / f"source{suffix}"
    source.write_bytes(data)
    meta = {
        "doc_id": doc_id,
        "name": name or f"upload{suffix}",
        "size": len(data),
        "sha256": sha256_bytes(data),
        "suffix": suffix,
        "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "kb_code": kb_code,
        "business_domain_code": business_domain_code,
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


def read_source(doc_id: str) -> tuple[str, bytes] | None:
    """读原始文件，返回 (文件名, 字节)。"""
    meta = load_meta(doc_id)
    if meta is None:
        return None
    path = _doc_dir(doc_id) / f"source{meta.get('suffix') or ''}"
    if not path.is_file():
        return None
    return str(meta.get("name") or path.name), path.read_bytes()


def list_documents() -> list[dict[str, Any]]:
    """按上传时间倒序列出文档（带最近一次运行的摘要）。"""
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
        result.append({**meta, "runs": summaries})
    result.sort(key=lambda item: str(item.get("uploaded_at") or ""), reverse=True)
    return result


def delete_document(doc_id: str) -> bool:
    directory = _doc_dir(doc_id)
    if not directory.is_dir():
        return False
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
]
