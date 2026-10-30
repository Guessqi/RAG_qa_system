"""线程安全的解析进度跟踪与 ContextVar 辅助函数。"""

from __future__ import annotations

import threading
from contextvars import ContextVar, Token
from datetime import timedelta
from uuid import uuid4

from .errors import HeartbeatConflictError, HeartbeatLeaseExpiredError
from .models import (
    ExternalLease,
    HeartbeatState,
    MutableProgressState,
    ProgressSnapshot,
    utc_now,
)

_CURRENT_TRACKER: ContextVar["ParseProgressTracker | None"] = ContextVar(
    "parse_progress_tracker",
    default=None,
)


class ParseProgressTracker:
    """跟踪单个请求的真实工作进度与有界外部等待。

    读取快照不会推进 ``progress_seq``，只有完成真实工作或完成一次远程调用
    才允许推进。
    """

    def __init__(self, request_id: str, document_id: str | None = None) -> None:
        if not request_id.strip():
            raise ValueError("request_id must not be empty")
        self._lock = threading.RLock()
        self._state = MutableProgressState(
            request_id=request_id,
            document_id=document_id,
        )

    @property
    def request_id(self) -> str:
        return self._state.request_id

    @property
    def document_id(self) -> str | None:
        return self._state.document_id

    @property
    def progress_seq(self) -> int:
        with self._lock:
            return self._state.progress_seq

    def mark_started(self) -> ProgressSnapshot:
        """标记任务已启动，但不计为已完成工作。"""

        with self._lock:
            self._ensure_running()
            self._state.state = HeartbeatState.STARTED
            self._state.last_event_at = utc_now()
            return self._snapshot_locked()

    def begin_phase(
        self,
        phase: str,
        *,
        current: int | None = None,
        total: int | None = None,
        unit: str | None = None,
    ) -> ProgressSnapshot:
        """进入新阶段，并将阶段切换计为可观测进度。"""

        name = phase.strip()
        if not name:
            raise ValueError("phase must not be empty")
        with self._lock:
            self._ensure_running()
            self._state.phase = name
            self._state.current = current
            self._state.total = total
            self._state.unit = unit
            self._state.state = HeartbeatState.ACTIVE
            self._state.lease = None
            return self._advance_locked()

    def advance(
        self,
        phase: str | None = None,
        *,
        current: int | None = None,
        total: int | None = None,
        unit: str | None = None,
    ) -> ProgressSnapshot:
        """记录一个已完成的真实解析工作单元。"""

        with self._lock:
            self._ensure_running()
            if phase is not None:
                name = phase.strip()
                if not name:
                    raise ValueError("phase must not be empty")
                self._state.phase = name
            if current is not None:
                self._state.current = current
            if total is not None:
                self._state.total = total
            if unit is not None:
                self._state.unit = unit
            self._state.state = HeartbeatState.ACTIVE
            self._state.lease = None
            return self._advance_locked()

    def begin_external_wait(
        self,
        *,
        stage: str,
        max_wait_seconds: float,
        reason: str = "",
    ) -> ExternalLease:
        """开始一次有界等待；每次等待都会生成新的租约 ID。"""

        if max_wait_seconds <= 0:
            raise ValueError("max_wait_seconds must be > 0")
        with self._lock:
            self._ensure_running()
            current = self._state.lease
            if current is not None and not current.expired:
                raise HeartbeatConflictError(
                    "cannot begin a new external wait while one is active"
                )
            started_at = utc_now()
            lease = ExternalLease(
                id=uuid4().hex,
                kind=stage,
                started_at=started_at,
                deadline_at=started_at + timedelta(seconds=max_wait_seconds),
                max_wait_seconds=float(max_wait_seconds),
                reason=reason,
            )
            self._state.lease = lease
            self._state.state = HeartbeatState.WAITING_EXTERNAL
            self._state.last_event_at = started_at
            return lease

    def end_external_wait(
        self,
        *,
        stage: str | None = None,
        success: bool = True,
        error: str | None = None,
    ) -> ProgressSnapshot:
        """结束当前租约，并将本次完成尝试计为进度。"""

        with self._lock:
            lease = self._state.lease
            if lease is None:
                raise HeartbeatConflictError("there is no active external wait")
            if stage is not None and lease.kind != stage.strip():
                raise HeartbeatConflictError(
                    f"active lease kind is {lease.kind!r}, not {stage!r}"
                )
            if lease.expired:
                self._state.state = HeartbeatState.STALLED
                self._state.last_error = error or "external wait lease expired"
                raise HeartbeatLeaseExpiredError(self._state.last_error)
            self._state.lease = None
            self._state.state = HeartbeatState.ACTIVE
            if success:
                self._state.last_error = None
            else:
                self._state.last_error = error or "external wait failed"
            return self._advance_locked()

    def snapshot(self) -> ProgressSnapshot:
        """返回供流生产者读取的只读快照。"""

        with self._lock:
            self._state.last_event_at = utc_now()
            return self._snapshot_locked()

    def finish(self, *, success: bool = True) -> ProgressSnapshot:
        """将任务标记为完成或失败。"""

        with self._lock:
            self._ensure_running()
            self._state.lease = None
            self._state.state = (
                HeartbeatState.COMPLETED if success else HeartbeatState.FAILED
            )
            if not success:
                self._state.last_error = self._state.last_error or "parsing failed"
            self._state.last_event_at = utc_now()
            return self._snapshot_locked()

    def mark_stalled(self, reason: str) -> ProgressSnapshot:
        """将任务标记为进度停滞，供流服务输出终止事件。"""

        with self._lock:
            self._ensure_running()
            self._state.lease = None
            self._state.state = HeartbeatState.STALLED
            self._state.last_error = reason
            self._state.last_event_at = utc_now()
            return self._snapshot_locked()

    def _ensure_running(self) -> None:
        if self._state.state in {
            HeartbeatState.COMPLETED,
            HeartbeatState.FAILED,
        }:
            raise HeartbeatConflictError("tracker is already finished")

    def _advance_locked(self) -> ProgressSnapshot:
        now = utc_now()
        self._state.progress_seq += 1
        self._state.last_progress_at = now
        self._state.last_event_at = now
        return self._snapshot_locked()

    def _snapshot_locked(self) -> ProgressSnapshot:
        state = self._state
        if state.lease is not None and state.lease.expired:
            state.state = HeartbeatState.STALLED
            state.last_error = "external wait lease expired"
        return ProgressSnapshot(
            request_id=state.request_id,
            document_id=state.document_id,
            state=state.state,
            progress_seq=state.progress_seq,
            phase=state.phase,
            current=state.current,
            total=state.total,
            unit=state.unit,
            started_at=state.started_at,
            last_progress_at=state.last_progress_at,
            last_event_at=state.last_event_at,
            lease=state.lease,
            last_error=state.last_error,
        )


def bind_current_tracker(
    tracker: ParseProgressTracker,
) -> Token[ParseProgressTracker | None]:
    return _CURRENT_TRACKER.set(tracker)


def reset_current_tracker(token: Token[ParseProgressTracker | None]) -> None:
    _CURRENT_TRACKER.reset(token)


def current_tracker() -> ParseProgressTracker | None:
    return _CURRENT_TRACKER.get()


def advance_progress(
    phase: str | None = None,
    *,
    current: int | None = None,
    total: int | None = None,
    unit: str | None = None,
) -> ProgressSnapshot | None:
    tracker = current_tracker()
    if tracker is None:
        return None
    return tracker.advance(
        phase,
        current=current,
        total=total,
        unit=unit,
    )


def begin_phase(
    phase: str,
    *,
    current: int | None = None,
    total: int | None = None,
    unit: str | None = None,
) -> ProgressSnapshot | None:
    tracker = current_tracker()
    if tracker is None:
        return None
    return tracker.begin_phase(
        phase,
        current=current,
        total=total,
        unit=unit,
    )


def begin_external_wait(
    stage: str,
    max_wait_seconds: float,
    reason: str = "",
) -> ExternalLease | None:
    tracker = current_tracker()
    if tracker is None:
        return None
    return tracker.begin_external_wait(
        stage=stage,
        max_wait_seconds=max_wait_seconds,
        reason=reason,
    )


def end_external_wait(
    stage: str | None = None,
    *,
    success: bool = True,
    error: str | None = None,
) -> ProgressSnapshot | None:
    tracker = current_tracker()
    if tracker is None:
        return None
    return tracker.end_external_wait(
        stage=stage,
        success=success,
        error=error,
    )
