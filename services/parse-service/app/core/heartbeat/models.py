"""心跳状态数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def utc_now() -> datetime:
    """返回带时区的 UTC 时间戳。"""

    return datetime.now(timezone.utc)


def isoformat(value: datetime | None) -> str | None:
    """把时间戳统一序列化，供 NDJSON 事件使用。"""

    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class HeartbeatState(str, Enum):
    """解析任务的对外可观测状态。"""

    STARTED = "started"
    GRACE = "grace"
    ACTIVE = "active"
    WAITING_EXTERNAL = "waiting_external"
    STALLED = "stalled"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class ExternalLease:
    """一次有明确截止时间、且不能被心跳续期的远程操作。"""

    id: str
    kind: str
    started_at: datetime
    deadline_at: datetime
    max_wait_seconds: float
    reason: str = ""

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise ValueError("lease.id must not be empty")
        if not self.kind.strip():
            raise ValueError("lease.kind must not be empty")
        if self.max_wait_seconds <= 0:
            raise ValueError("lease.max_wait_seconds must be > 0")
        if self.deadline_at <= self.started_at:
            raise ValueError("lease.deadline_at must be after started_at")

    @property
    def expired(self) -> bool:
        return utc_now() >= self.deadline_at

    def to_dict(self) -> dict[str, Any]:
        """转换为心跳事件中的租约字段。"""

        return {
            "id": self.id,
            "kind": self.kind,
            "started_at": isoformat(self.started_at),
            "deadline_at": isoformat(self.deadline_at),
            "max_wait_seconds": self.max_wait_seconds,
            "reason": self.reason or None,
        }


@dataclass(frozen=True)
class ProgressSnapshot:
    """心跳流读取的不可变进度快照。"""

    request_id: str
    document_id: str | None
    state: HeartbeatState
    progress_seq: int
    phase: str
    current: int | None
    total: int | None
    unit: str | None
    started_at: datetime
    last_progress_at: datetime | None
    last_event_at: datetime
    lease: ExternalLease | None = None
    last_error: str | None = None

    def to_heartbeat(self) -> dict[str, Any]:
        """构造一条与传输方式无关的心跳事件。"""

        state = self.state
        if (
            state == HeartbeatState.WAITING_EXTERNAL
            and self.lease is not None
            and self.lease.expired
        ):
            state = HeartbeatState.STALLED

        payload: dict[str, Any] = {
            "type": "heartbeat",
            "state": state.value,
            "request_id": self.request_id,
            "document_id": self.document_id,
            "progress_seq": self.progress_seq,
            "phase": self.phase,
            "current": self.current,
            "total": self.total,
            "unit": self.unit,
            "started_at": isoformat(self.started_at),
            "last_progress_at": isoformat(self.last_progress_at),
            "timestamp": isoformat(self.last_event_at),
        }
        if self.lease is not None:
            payload["lease"] = self.lease.to_dict()
        if self.last_error:
            payload["last_error"] = self.last_error
        return payload


@dataclass
class MutableProgressState:
    """由单个 ParseProgressTracker 实例持有的可变状态。"""

    request_id: str
    document_id: str | None
    state: HeartbeatState = HeartbeatState.STARTED
    progress_seq: int = 0
    phase: str = "starting"
    current: int | None = None
    total: int | None = None
    unit: str | None = None
    started_at: datetime = field(default_factory=utc_now)
    last_progress_at: datetime | None = None
    last_event_at: datetime = field(default_factory=utc_now)
    lease: ExternalLease | None = None
    last_error: str | None = None
