"""心跳事件的 NDJSON 编解码与协议校验。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .errors import HeartbeatProtocolError

PROTOCOL_VERSION = 1
NDJSON_MEDIA_TYPE = "application/x-ndjson"
_EVENT_TYPES = {"watchdog", "heartbeat", "result", "error"}
_HEARTBEAT_STATES = {
    "started",
    "grace",
    "active",
    "waiting_external",
    "stalled",
    "completed",
    "failed",
}


def encode_event(event: Mapping[str, Any]) -> bytes:
    """把一条心跳事件序列化为 UTF-8 NDJSON 行。"""

    if not isinstance(event, Mapping):
        raise HeartbeatProtocolError("heartbeat event must be a mapping")
    payload = dict(event)
    payload.setdefault("protocol_version", PROTOCOL_VERSION)
    try:
        line = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError) as ex:
        raise HeartbeatProtocolError(f"cannot encode event: {ex}") from ex
    return (line + "\n").encode("utf-8")


def decode_event(line: bytes | str) -> dict[str, Any]:
    """解码并校验一条 NDJSON 心跳事件。"""

    if isinstance(line, bytes):
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError as ex:
            raise HeartbeatProtocolError("event is not UTF-8") from ex
    else:
        text = line

    text = text.strip()
    if not text:
        raise HeartbeatProtocolError("empty heartbeat event")
    try:
        event = json.loads(text)
    except json.JSONDecodeError as ex:
        raise HeartbeatProtocolError(f"invalid heartbeat JSON: {ex}") from ex
    validate_event(event)
    return event


def validate_event(event: Mapping[str, Any]) -> None:
    """校验解析器与主服务共享的协议字段。"""

    if not isinstance(event, Mapping):
        raise HeartbeatProtocolError("event must be a JSON object")
    event_type = str(event.get("type") or "")
    if event_type not in _EVENT_TYPES:
        raise HeartbeatProtocolError(f"unknown event type: {event_type!r}")
    version = event.get("protocol_version", PROTOCOL_VERSION)
    try:
        version_value = int(version)
    except (TypeError, ValueError) as ex:
        raise HeartbeatProtocolError("invalid protocol version") from ex
    if version_value != PROTOCOL_VERSION:
        raise HeartbeatProtocolError(
            f"unsupported protocol version: {version_value}"
        )

    if event_type in {"heartbeat", "result", "error"}:
        seq = event.get("progress_seq")
        if not isinstance(seq, int) or seq < 0:
            raise HeartbeatProtocolError("invalid progress_seq")
    if event_type == "heartbeat":
        state = str(event.get("state") or "")
        if state not in _HEARTBEAT_STATES:
            raise HeartbeatProtocolError(f"unknown heartbeat state: {state!r}")
    if event_type == "error" and not str(event.get("message") or "").strip():
        raise HeartbeatProtocolError("error event is missing message")
