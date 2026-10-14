"""MQ 传输实现：把每个阶段变成一次"请求-应答"。

用户决议是"HTTP 为主 + MQ 可选"，所以这里把 broker 抽象出来：

    Broker (Protocol)
      ├─ RedisStreamBroker   ← 生产实现（redis.asyncio，保护性导入）
      └─ InMemoryBroker      ← 离线自检/单测用

`MqTransport` 只依赖 Broker 协议，因此编排逻辑与传输方式解耦。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Protocol, runtime_checkable

from ingest_contracts import (
    FileParts,
    MqEnvelope,
    MqTopics,
    StageName,
    TransportError,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class Broker(Protocol):
    """最小的发布/请求-应答抽象。"""

    async def request(
        self,
        request_topic: str,
        reply_topic: str,
        message: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        ...

    async def aclose(self) -> None:
        ...


class MqTransport:
    """把阶段请求打包成 `MqEnvelope` 发到对应 topic，等 reply topic 的响应。"""

    def __init__(
        self,
        broker: Broker,
        *,
        topics: MqTopics | None = None,
        timeouts: dict[StageName, float] | None = None,
        default_timeout: float = 600.0,
        max_attempts: int = 1,
    ) -> None:
        self._broker = broker
        self._topics = topics or MqTopics()
        self._timeouts = dict(timeouts or {})
        self._default_timeout = float(default_timeout)
        self._max_attempts = max(1, int(max_attempts))
        self._call_counts: dict[str, int] = {}

    @property
    def call_counts(self) -> dict[str, int]:
        return dict(self._call_counts)

    async def call(
        self,
        stage: StageName,
        payload: dict[str, Any],
        *,
        files: FileParts | None = None,
    ) -> dict[str, Any]:
        if files:
            # MQ 形态没有 multipart；解析阶段应改用 source_uri 取件。
            raise TransportError(
                stage,
                "MQ 传输不支持文件上传，请改用 source_uri 取件（ParseRequest.source_uri）",
                retryable=False,
            )

        envelope = MqEnvelope(stage=stage, payload=payload)
        timeout = self._timeouts.get(stage, self._default_timeout)

        last_error: TransportError | None = None
        for attempt in range(1, self._max_attempts + 1):
            self._call_counts[stage.value] = self._call_counts.get(stage.value, 0) + 1
            envelope.attempt = attempt
            try:
                body = await self._broker.request(
                    self._topics.request_topic(stage),
                    self._topics.reply_topic(stage),
                    envelope.model_dump(mode="json"),
                    timeout=timeout,
                )
            except asyncio.TimeoutError as exc:
                last_error = TransportError(stage, f"等待响应超时({timeout}s)", retryable=True)
                continue
            except Exception as exc:  # noqa: BLE001 - 统一包成 TransportError
                last_error = TransportError(stage, f"MQ 调用失败: {exc}", retryable=True)
                continue

            if not isinstance(body, dict):
                raise TransportError(stage, f"响应不是 JSON 对象: {type(body).__name__}")
            if body.get("error"):
                last_error = TransportError(
                    stage, f"业务失败: {body['error']}", retryable=True
                )
                continue
            return body.get("payload") or {}

        assert last_error is not None
        raise last_error

    async def aclose(self) -> None:
        await self._broker.aclose()


class RedisStreamBroker:
    """`redis.asyncio` 的 Redis Stream 实现（生产用）。

    `redis` 是可选依赖：没装时构造函数会抛 ImportError，由 factory 决定如何降级。
    约定：请求消息带 `reply_to`，消费者把结果 XADD 到该 topic，并保留 `message_id` 供关联。
    """

    def __init__(
        self,
        url: str,
        *,
        maxlen: int = 10_000,
        poll_interval: float = 0.05,
    ) -> None:
        try:
            from redis.asyncio import Redis  # 保护性导入
        except ImportError as exc:  # pragma: no cover - 取决于环境
            raise ImportError(
                "MQ 传输需要 redis 包：pip install 'redis>=5.0'"
            ) from exc

        self._redis = Redis.from_url(url, decode_responses=True)
        self._maxlen = maxlen
        self._poll_interval = poll_interval

    async def request(
        self,
        request_topic: str,
        reply_topic: str,
        message: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        import json

        message_id = message.get("message_id") or uuid.uuid4().hex
        message["message_id"] = message_id
        message["reply_to"] = reply_topic
        await self._redis.xadd(
            request_topic,
            {"data": json.dumps(message, ensure_ascii=False)},
            maxlen=self._maxlen,
            approximate=True,
        )

        deadline = asyncio.get_running_loop().time() + timeout
        last_id = "$"
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            blocks = max(1, int(min(remaining, 5) * 1000))
            entries = await self._redis.xread(
                {reply_topic: last_id}, count=50, block=blocks
            )
            for _stream, items in entries or []:
                for entry_id, fields in items:
                    last_id = entry_id
                    try:
                        body = json.loads(fields.get("data") or "{}")
                    except ValueError:
                        continue
                    if body.get("message_id") == message_id:
                        return body

    async def aclose(self) -> None:
        await self._redis.aclose()


class InMemoryBroker:
    """离线自检用的进程内 broker：注册的 handler 直接产出响应。

    也用来模拟"同一 stage 被调用 N 次"，从而验证批/重试语义。
    """

    def __init__(self, handlers: dict[str, Any] | None = None) -> None:
        self._handlers: dict[str, Any] = dict(handlers or {})
        self.published: list[tuple[str, dict[str, Any]]] = []

    def register(self, request_topic: str, handler: Any) -> None:
        self._handlers[request_topic] = handler

    async def request(
        self,
        request_topic: str,
        reply_topic: str,
        message: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        del timeout, reply_topic
        self.published.append((request_topic, message))
        handler = self._handlers.get(request_topic)
        if handler is None:
            return {"error": f"没有为 topic {request_topic} 注册 handler"}
        result = handler(message)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def aclose(self) -> None:
        return None
