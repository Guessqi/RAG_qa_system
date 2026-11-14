"""解析结果输出目标的配置存储与连通性探测。

这个模块只负责控制面：保存连接资料、隐藏密钥、验证配置以及做轻量探活。
真正的建表/建集合和向量写入属于后续 ``VectorSink`` 实现，不能在控制台请求线程里完成。
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .settings import CONSOLE_DIR

OUTPUT_TARGETS_FILE = CONSOLE_DIR / "output-targets.json"
SECRET_FIELDS = frozenset({"password", "api_key", "token"})

CONNECTORS: dict[str, dict[str, Any]] = {
    "milvus": {
        "title": "Milvus",
        "description": "存储稠密/稀疏向量和切片元数据。",
        "protocol": "tcp",
        "defaults": {"host": "127.0.0.1", "port": 19530, "database": "default", "collection": "document_chunks", "username": "", "password": "", "dim": 1024},
    },
    "pgvector": {
        "title": "PostgreSQL / pgvector",
        "description": "将切片、元数据和向量写入 PostgreSQL。",
        "protocol": "tcp",
        "defaults": {"host": "127.0.0.1", "port": 5432, "database": "documents", "schema": "public", "table": "document_chunks", "username": "postgres", "password": "", "dim": 1024},
    },
    "elasticsearch": {
        "title": "Elasticsearch / OpenSearch",
        "description": "用于全文、向量或混合检索。",
        "protocol": "http",
        "defaults": {"base_url": "http://127.0.0.1:9200", "index": "document_chunks", "username": "", "password": "", "api_key": "", "dim": 1024},
    },
    "qdrant": {
        "title": "Qdrant",
        "description": "向量检索服务。",
        "protocol": "http",
        "defaults": {"base_url": "http://127.0.0.1:6333", "collection": "document_chunks", "api_key": "", "dim": 1024},
    },
    "weaviate": {
        "title": "Weaviate",
        "description": "对象与向量检索服务。",
        "protocol": "http",
        "defaults": {"base_url": "http://127.0.0.1:8080", "collection": "DocumentChunk", "api_key": "", "dim": 1024},
    },
    "http_api": {
        "title": "自定义 HTTP API",
        "description": "把解析结果推送到自有业务接口。",
        "protocol": "http",
        "defaults": {"base_url": "http://127.0.0.1:8080", "path": "/v1/vectors", "api_key": "", "dim": 1024},
    },
}


def connector_catalog() -> list[dict[str, Any]]:
    return [
        {"key": key, "title": spec["title"], "description": spec["description"],
         "protocol": spec["protocol"], "defaults": dict(spec["defaults"])}
        for key, spec in CONNECTORS.items()
    ]


def _load() -> list[dict[str, Any]]:
    if not OUTPUT_TARGETS_FILE.is_file():
        return []
    try:
        payload = json.loads(OUTPUT_TARGETS_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


def _save(items: list[dict[str, Any]]) -> None:
    OUTPUT_TARGETS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = OUTPUT_TARGETS_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(OUTPUT_TARGETS_FILE)


def _public(item: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in item.items() if key not in SECRET_FIELDS}
    for key in SECRET_FIELDS:
        result[f"{key}_configured"] = bool(item.get(key))
    return result


def list_targets() -> list[dict[str, Any]]:
    return [_public(item) for item in _load()]


def _text(value: Any) -> str:
    return str(value or "").strip()


def _normalized(values: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    connector = _text(values.get("connector") or (existing or {}).get("connector"))
    if connector not in CONNECTORS:
        raise ValueError("不支持的输出类型")
    merged = dict(CONNECTORS[connector]["defaults"])
    if existing:
        merged.update(existing)
    merged.update(values)
    merged["connector"] = connector
    merged["name"] = _text(merged.get("name"))
    if not merged["name"]:
        raise ValueError("输出名称不能为空")
    merged["enabled"] = bool(merged.get("enabled", True))
    try:
        merged["dim"] = int(merged.get("dim") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("向量维度必须是整数") from exc
    if merged["dim"] <= 0:
        raise ValueError("向量维度必须大于 0")

    if CONNECTORS[connector]["protocol"] == "http":
        base_url = _text(merged.get("base_url")).rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("HTTP 输出地址必须以 http:// 或 https:// 开头")
        merged["base_url"] = base_url
    else:
        merged["host"] = _text(merged.get("host"))
        if not merged["host"]:
            raise ValueError("主机地址不能为空")
        try:
            merged["port"] = int(merged.get("port") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("端口必须是整数") from exc
        if not 1 <= merged["port"] <= 65535:
            raise ValueError("端口必须在 1 到 65535 之间")

    # 密钥输入留空表示保留原值；显式 clear_* 才删除。
    for field in SECRET_FIELDS:
        if values.get(f"clear_{field}"):
            merged[field] = ""
        elif field in values and not _text(values.get(field)) and existing:
            merged[field] = existing.get(field, "")
        else:
            merged[field] = _text(merged.get(field))
        merged.pop(f"clear_{field}", None)
        merged.pop(f"{field}_configured", None)
    return merged


def create_target(values: dict[str, Any]) -> dict[str, Any]:
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    item = _normalized(values)
    item.update({"id": f"out-{uuid.uuid4().hex[:12]}", "created_at": now, "updated_at": now, "last_test": None})
    items = _load()
    items.append(item)
    _save(items)
    return _public(item)


def update_target(target_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
    items = _load()
    for index, item in enumerate(items):
        if item.get("id") != target_id:
            continue
        updated = _normalized(values, item)
        updated["id"] = target_id
        updated["created_at"] = item.get("created_at")
        updated["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        updated["last_test"] = item.get("last_test")
        items[index] = updated
        _save(items)
        return _public(updated)
    return None


def delete_target(target_id: str) -> bool:
    items = _load()
    kept = [item for item in items if item.get("id") != target_id]
    if len(kept) == len(items):
        return False
    _save(kept)
    return True


def _probe(item: dict[str, Any], timeout: float) -> dict[str, Any]:
    started = time.perf_counter()
    connector = item["connector"]
    spec = CONNECTORS[connector]
    try:
        if spec["protocol"] == "tcp":
            with socket.create_connection((item["host"], int(item["port"])), timeout=timeout):
                detail = f"TCP 端口可达：{item['host']}:{item['port']}（尚未执行数据库鉴权）"
                info = {"host": item["host"], "port": item["port"], "probe": "tcp"}
        else:
            headers = {"Accept": "application/json"}
            if item.get("api_key"):
                headers["Authorization"] = f"Bearer {item['api_key']}"
                if connector == "qdrant":
                    headers["api-key"] = item["api_key"]
            request = urllib.request.Request(item["base_url"], headers=headers, method="GET")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(request, timeout=timeout) as response:
                    status = int(response.status)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
            if status >= 500:
                raise RuntimeError(f"服务返回 HTTP {status}")
            detail = f"服务端点可达：HTTP {status}"
            info = {"url": item["base_url"], "status": status, "probe": "http"}
        return {"ok": True, "detail": detail, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1), "info": info}
    except Exception as exc:  # noqa: BLE001 - 探活必须收敛为结果
        return {"ok": False, "detail": f"连接失败：{type(exc).__name__}: {exc}", "elapsed_ms": round((time.perf_counter() - started) * 1000, 1), "info": {"probe": spec["protocol"]}}


def test_target(target_id: str, values: dict[str, Any] | None = None, timeout: float = 4.0) -> dict[str, Any] | None:
    items = _load()
    for index, item in enumerate(items):
        if item.get("id") != target_id:
            continue
        candidate = _normalized(values or {}, item) if values is not None else item
        result = _probe(candidate, timeout)
        result["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        if values is None:
            item["last_test"] = result
            items[index] = item
            _save(items)
        return result
    return None


__all__ = ["CONNECTORS", "OUTPUT_TARGETS_FILE", "connector_catalog", "create_target", "delete_target", "list_targets", "test_target", "update_target"]
