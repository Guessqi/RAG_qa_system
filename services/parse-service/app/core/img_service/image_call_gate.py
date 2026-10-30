"""图片外部请求的进程内单飞闸门。"""

from __future__ import annotations

import logging
import threading
from functools import wraps
from typing import Any, Callable

logger = logging.getLogger(__name__)

# OCR、VLM 与图片上传共用同一把锁，保证心跳任一时刻只有一个活动外部租约。
_IMAGE_CALL_LOCK = threading.Lock()


def serialize_image_call(
    stage: str,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """串行执行被装饰的单图外部 HTTP 调用。"""

    name = str(stage or "").strip()
    if not name:
        raise ValueError("stage must not be empty")

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            logger.debug("等待图片外部调用闸门: stage=%s", name)
            with _IMAGE_CALL_LOCK:
                logger.debug("进入图片外部调用闸门: stage=%s", name)
                return func(*args, **kwargs)

        return wrapper

    return decorator


__all__ = ["serialize_image_call"]
