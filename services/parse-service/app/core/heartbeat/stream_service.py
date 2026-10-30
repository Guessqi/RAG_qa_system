"""与传输方式无关的心跳流编排。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from .models import HeartbeatState, isoformat, utc_now
from .tracker import ParseProgressTracker

logger = logging.getLogger(__name__)
ResultEventFactory = Callable[[Any], dict[str, Any]]


class HeartbeatStreamService:
    """输出宽限期保活、激活事件、心跳和唯一终止事件。"""

    def __init__(
        self,
        *,
        grace_seconds: float,
        heartbeat_interval_seconds: float,
        progress_idle_seconds: float,
    ) -> None:
        if grace_seconds < 0:
            raise ValueError("grace_seconds must be >= 0")
        if heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat_interval_seconds must be > 0")
        if progress_idle_seconds <= 0:
            raise ValueError("progress_idle_seconds must be > 0")
        self._grace_seconds = float(grace_seconds)
        self._heartbeat_interval = float(heartbeat_interval_seconds)
        self._progress_idle_seconds = float(progress_idle_seconds)

    async def iter_events(
        self,
        *,
        tracker: ParseProgressTracker,
        parse_future: Awaitable[Any],
        result_event_factory: ResultEventFactory,
    ) -> AsyncIterator[dict[str, Any]]:
        """逐条产出可编码为 NDJSON 的事件字典。"""

        task = asyncio.ensure_future(parse_future)
        started_at = time.monotonic()
        activated = False
        activation_progress_at: float | None = None
        last_seen_seq = -1

        try:
            snapshot = tracker.mark_started()
            yield {
                "type": "watchdog",
                "event": "started",
                "request_id": snapshot.request_id,
                "document_id": snapshot.document_id,
                "monitoring": False,
                "grace_seconds": self._grace_seconds,
                "heartbeat_interval_seconds": self._heartbeat_interval,
                "progress_seq": snapshot.progress_seq,
                "phase": snapshot.phase,
                "timestamp": isoformat(utc_now()),
            }

            while not task.done():
                now = time.monotonic()
                elapsed = now - started_at

                if not activated and elapsed >= self._grace_seconds:
                    activated = True
                    activation_progress_at = now
                    snapshot = tracker.snapshot()
                    last_seen_seq = snapshot.progress_seq
                    yield {
                        "type": "watchdog",
                        "event": "activated",
                        "monitoring": True,
                        "request_id": snapshot.request_id,
                        "document_id": snapshot.document_id,
                        "progress_seq": snapshot.progress_seq,
                        "phase": snapshot.phase,
                        "current": snapshot.current,
                        "total": snapshot.total,
                        "unit": snapshot.unit,
                        "last_progress_at": isoformat(snapshot.last_progress_at),
                        "timestamp": isoformat(utc_now()),
                    }
                    continue

                timeout = self._heartbeat_interval
                if not activated:
                    timeout = min(timeout, self._grace_seconds - elapsed)
                done, _ = await asyncio.wait(
                    {task},
                    timeout=max(0.0, timeout),
                )
                if done:
                    break

                snapshot = tracker.snapshot()
                if not activated:
                    yield {
                        "type": "heartbeat",
                        "state": HeartbeatState.GRACE.value,
                        "monitoring": False,
                        "request_id": snapshot.request_id,
                        "document_id": snapshot.document_id,
                        "progress_seq": snapshot.progress_seq,
                        "phase": snapshot.phase,
                        "timestamp": isoformat(utc_now()),
                    }
                    continue

                now = time.monotonic()
                if snapshot.progress_seq > last_seen_seq:
                    last_seen_seq = snapshot.progress_seq
                    activation_progress_at = now

                heartbeat = snapshot.to_heartbeat()
                if snapshot.state == HeartbeatState.STALLED:
                    tracker.mark_stalled(
                        snapshot.last_error or "external wait lease expired"
                    )
                    yield heartbeat
                    return

                has_active_lease = (
                    snapshot.lease is not None and not snapshot.lease.expired
                )
                if (
                    not has_active_lease
                    and activation_progress_at is not None
                    and now - activation_progress_at > self._progress_idle_seconds
                ):
                    tracker.mark_stalled("progress idle exceeded")
                    heartbeat["state"] = HeartbeatState.STALLED.value
                    heartbeat["stalled_seconds"] = int(
                        now - activation_progress_at
                    )
                    heartbeat["last_error"] = "progress idle exceeded"
                    yield heartbeat
                    return

                yield heartbeat

            try:
                payload = await task
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                tracker.finish(success=False)
                yield self._error_event(tracker, ex)
                return

            tracker.finish(success=True)
            result_event = dict(result_event_factory(payload))
            result_event.setdefault("progress_seq", tracker.progress_seq)
            yield result_event
        finally:
            # 客户端断连时不能取消解析线程。临时文件由解析任务在线程真正结束后清理。
            if not task.done():
                logger.info(
                    "heartbeat stream stopped while parser still running: request=%s",
                    tracker.request_id,
                )

    @staticmethod
    def _error_event(
        tracker: ParseProgressTracker,
        error: BaseException,
    ) -> dict[str, Any]:
        snapshot = tracker.snapshot()
        return {
            "type": "error",
            "status": "error",
            "request_id": snapshot.request_id,
            "document_id": snapshot.document_id,
            "progress_seq": snapshot.progress_seq,
            "phase": snapshot.phase,
            "error_type": type(error).__name__,
            "message": str(error) or type(error).__name__,
            "retryable": True,
            "timestamp": isoformat(utc_now()),
        }
