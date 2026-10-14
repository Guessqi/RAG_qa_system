
from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from typing import Any, Callable, Dict, List, Optional, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

_FAILURES: ContextVar[Optional[List[Dict[str, Any]]]] = ContextVar(
    "img_service_failures",
    default=None,
)

"""图片识别 / 上传的统一重试与失败登记。

三处调用点共用：
    - ocr_client     : 图片文本识别
    - vlm_client     : 图片语义识别
    - image_uploader : 图片回传主服务 MinIO

重试耗尽后由各调用点决定降级方式，统一登记一条失败记录，
解析结束时由 parser.py 汇总返回给主服务。
"""

def _failure_list() -> List[Dict[str, Any]]:
    items = _FAILURES.get()
    if items is None:
        items = []
        _FAILURES.set(items)
    return items


def reset_failures() -> None:
    """每次解析请求开始时调用，清空上一次的失败清单。"""
    _FAILURES.set([])


def collect_failures() -> List[Dict[str, Any]]:
    """解析结束时调用，取出本次的失败清单。"""
    return list(_FAILURES.get() or [])


def merge_failures(records: List[Dict[str, Any]]) -> None:
    """把 worker 线程或队列任务的失败记录合并到当前请求上下文。"""
    if not records:
        return
    _failure_list().extend(records)


def record_failure(
    stage: str,
    error: BaseException,
    *,
    source_type: str = "",
    source_ref: str = "",
    attempts: int = 0,
) -> None:
    _failure_list().append({
        "stage": stage,                 # ocr / vlm / upload / figure
        "source_type": source_type,     # pdf_figure / docx_image / ...
        "source_ref": source_ref,
        "attempts": attempts,
        "error": str(error),
    })


def is_retryable_http(ex: BaseException) -> bool:
    """连接错误 / 超时 / 5xx / 429 可重试；4xx 不重试。"""
    import requests

    if isinstance(ex, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True
    response = getattr(ex, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status >= 500 or status == 429
    # 没有 response 的请求异常（如 ChunkedEncodingError）按可重试处理
    return isinstance(ex, requests.exceptions.RequestException)


def call_with_retry(
    func: Callable[[], T],
    *,
    stage: str,
    max_attempts: int,
    delay_seconds: float,
    backoff: float = 2.0,
    should_retry: Optional[Callable[[BaseException], bool]] = None,
    source_type: str = "",
    source_ref: str = "",
) -> T:
    """执行 func，失败按指数退避重试，耗尽后登记并抛出最后一次异常。"""
    attempts = max(1, int(max_attempts))
    delay = max(0.0, float(delay_seconds))
    factor = max(1.0, float(backoff))
    last_error: Optional[BaseException] = None

    for attempt in range(1, attempts + 1):
        try:
            return func()
        except Exception as ex:  # noqa: BLE001 - 重试需要收窄所有异常
            last_error = ex
            retryable = should_retry(ex) if should_retry else True
            if not retryable or attempt >= attempts:
                logger.warning(
                    "重试耗尽: stage=%s, attempts=%s, source_type=%s, source_ref=%s, error=%s",
                    stage, attempt, source_type, source_ref, ex,
                )
                record_failure(
                    stage, ex,
                    source_type=source_type, source_ref=source_ref, attempts=attempt,
                )
                raise
            sleep_seconds = delay * (factor ** (attempt - 1))
            logger.warning(
                "重试 %s/%s: stage=%s, %.1fs 后再试, source_type=%s, source_ref=%s, error=%s",
                attempt, attempts, stage, sleep_seconds, source_type, source_ref, ex,
            )
            time.sleep(sleep_seconds)

    raise last_error  # pragma: no cover


__all__ = [
    "call_with_retry",
    "record_failure",
    "collect_failures",
    "reset_failures",
    "merge_failures",
    "is_retryable_http",
]
