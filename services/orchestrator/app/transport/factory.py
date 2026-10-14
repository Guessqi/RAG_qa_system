"""按配置装配传输实现。"""

from __future__ import annotations

import logging

from ingest_contracts import DEFAULT_PORTS, Endpoint, StageName, Transport

from .http import HTTPTransport
from .hybrid import HybridTransport
from .mq import Broker, InMemoryBroker, MqTransport, RedisStreamBroker

logger = logging.getLogger(__name__)


# 解析服务是逐字复制来的既有服务，端点不是本项目约定的 /v1/parse，
# 必须显式覆盖（见 packages/ingest_contracts/transport.py:Endpoint.path）。
DEFAULT_PARSE_PATH = "/api/v1/extractor"


def build_endpoints(
    *,
    parse: str | None = None,
    filter_: str | None = None,
    chunk: str | None = None,
    embed: str | None = None,
    host: str = "127.0.0.1",
    timeouts: dict[StageName, float] | None = None,
    parse_path: str | None = None,
) -> dict[StageName, Endpoint]:
    """显式地址优先，未给的按 host + 默认端口推导。

    `parse_path` 覆盖解析服务的端点路径，默认 `/api/v1/extractor`。
    """

    overrides = {
        StageName.PARSE: parse,
        StageName.FILTER: filter_,
        StageName.CHUNK: chunk,
        StageName.EMBED: embed,
    }
    timeouts = timeouts or {}
    endpoints: dict[StageName, Endpoint] = {}
    for stage, url in overrides.items():
        endpoints[stage] = Endpoint(
            stage=stage,
            url=url or f"http://{host}:{DEFAULT_PORTS[stage]}",
            path=(parse_path or DEFAULT_PARSE_PATH) if stage is StageName.PARSE else None,
            timeout_seconds=timeouts.get(stage, 600.0),
        )
    return endpoints


def build_transport(
    mode: str,
    endpoints: dict[StageName, Endpoint],
    *,
    broker: Broker | None = None,
    redis_url: str | None = None,
    max_attempts: int = 1,
    retry_backoff_seconds: float = 1.0,
    http_stages: frozenset[StageName] | None = None,
) -> Transport:
    """mode = "http" | "mq" | "hybrid"。

    * `http`  —— 全部阶段走 HTTP
    * `mq`    —— 全部阶段走 MQ（注意：解析阶段需要传字节，会显式报错，
                 除非解析服务将来支持 source_uri 取件）
    * `hybrid`—— 解析走 HTTP，其余走 MQ（**当前唯一可用的 MQ 形态**）

    `mq`/`hybrid` 需要 redis_url；未提供时退化为进程内 broker（仅供联调）。
    """

    normalized = (mode or "http").strip().lower()
    if normalized == "http":
        return HTTPTransport(
            endpoints,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )
    if normalized not in {"mq", "hybrid"}:
        raise ValueError(f"未知传输模式: {mode!r}（应为 http / mq / hybrid）")

    if broker is not None:
        mq_transport: Transport = MqTransport(broker, max_attempts=max_attempts)
    elif redis_url:
        mq_transport = MqTransport(
            RedisStreamBroker(redis_url), max_attempts=max_attempts
        )
    else:
        logger.warning("MQ 模式未提供 redis_url，退化为进程内 broker（仅供联调）")
        mq_transport = MqTransport(InMemoryBroker(), max_attempts=max_attempts)

    if normalized == "mq":
        return mq_transport

    return HybridTransport(
        HTTPTransport(
            endpoints,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        ),
        mq_transport,
        http_stages=http_stages,
    )
