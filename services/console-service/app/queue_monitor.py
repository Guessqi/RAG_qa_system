"""Redis Streams 队列监控，只读且零第三方依赖。"""

from __future__ import annotations

import socket
import time
from typing import Any

from . import components


def _pairs(values: Any) -> dict[str, Any]:
    if not isinstance(values, list):
        return {}
    return {str(values[index]): values[index + 1] for index in range(0, len(values) - 1, 2)}


def _connect(values: dict[str, Any], timeout: float) -> socket.socket:
    sock = components._tcp_connect(str(values.get("host") or "127.0.0.1"), int(values.get("port") or 6379), timeout)
    sock.settimeout(timeout)
    password = str(values.get("password") or "")
    if password:
        kind, body = components._resp_command(sock, "AUTH", password)
        if kind == "-":
            raise RuntimeError(f"Redis 认证失败：{body}")
    db = int(values.get("db") or 0)
    if db:
        kind, body = components._resp_command(sock, "SELECT", str(db))
        if kind == "-":
            raise RuntimeError(f"Redis SELECT 失败：{body}")
    return sock


def _stream_names(sock: socket.socket, prefix: str) -> list[str]:
    cursor = "0"
    found: list[str] = []
    for _ in range(20):
        kind, body = components._resp_command(sock, "SCAN", cursor, "MATCH", f"{prefix}*", "COUNT", "100")
        if kind != "*" or not isinstance(body, list) or len(body) < 2:
            break
        cursor = str(body[0])
        for key in body[1] if isinstance(body[1], list) else []:
            if len(found) >= 200:
                return found
            kind, stream_type = components._resp_command(sock, "TYPE", str(key))
            if kind == "+" and stream_type == "stream":
                found.append(str(key))
        if cursor == "0":
            break
    return sorted(set(found))


def _groups(sock: socket.socket, stream: str) -> list[dict[str, Any]]:
    kind, body = components._resp_command(sock, "XINFO", "GROUPS", stream)
    if kind == "-":
        return []
    result: list[dict[str, Any]] = []
    for raw in body if isinstance(body, list) else []:
        item = _pairs(raw)
        name = str(item.get("name") or "")
        consumers: list[dict[str, Any]] = []
        if name:
            ckind, cbody = components._resp_command(sock, "XINFO", "CONSUMERS", stream, name)
            if ckind == "*":
                for consumer in cbody if isinstance(cbody, list) else []:
                    parsed = _pairs(consumer)
                    consumers.append({
                        "name": str(parsed.get("name") or ""),
                        "pending": int(parsed.get("pending") or 0),
                        "idle_ms": int(parsed.get("idle") or 0),
                        "inactive_ms": int(parsed.get("inactive") or 0),
                    })
        result.append({
            "name": name,
            "consumers": consumers,
            "consumer_count": int(item.get("consumers") or len(consumers)),
            "pending": int(item.get("pending") or 0),
            "lag": int(item.get("lag") or 0),
            "last_delivered_id": str(item.get("last-delivered-id") or ""),
        })
    return result


def monitor(timeout: float = 4.0) -> dict[str, Any]:
    values = components.get_values("mq")
    prefix = str(values.get("stream_prefix") or "ingest").strip() or "ingest"
    started = time.perf_counter()
    sock: socket.socket | None = None
    try:
        sock = _connect(values, timeout)
        kind, pong = components._resp_command(sock, "PING")
        if kind != "+" or str(pong).upper() != "PONG":
            raise RuntimeError(f"Redis PING 返回异常：{kind}{pong}")
        streams: list[dict[str, Any]] = []
        for name in _stream_names(sock, prefix):
            kind, body = components._resp_command(sock, "XINFO", "STREAM", name)
            info = _pairs(body) if kind == "*" else {}
            groups = _groups(sock, name)
            streams.append({
                "name": name,
                "length": int(info.get("length") or 0),
                "last_generated_id": str(info.get("last-generated-id") or ""),
                "groups": groups,
                "group_count": len(groups),
                "pending": sum(group["pending"] for group in groups),
                "lag": sum(group["lag"] for group in groups),
                "consumer_count": sum(group["consumer_count"] for group in groups),
            })
        return {
            "ok": True,
            "configured": True,
            "backend": "redis-streams",
            "prefix": prefix,
            "address": f"{values.get('host')}:{values.get('port')}/{values.get('db')}",
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "streams": streams,
            "summary": {
                "stream_count": len(streams),
                "messages": sum(item["length"] for item in streams),
                "pending": sum(item["pending"] for item in streams),
                "lag": sum(item["lag"] for item in streams),
                "consumers": sum(item["consumer_count"] for item in streams),
            },
        }
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "configured": bool(values.get("host")),
            "backend": "redis-streams",
            "prefix": prefix,
            "address": f"{values.get('host')}:{values.get('port')}/{values.get('db')}",
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "streams": [],
            "summary": {"stream_count": 0, "messages": 0, "pending": 0, "lag": 0, "consumers": 0},
            "error": {"code": "queue_unavailable", "message": str(exc)},
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


__all__ = ["monitor"]
