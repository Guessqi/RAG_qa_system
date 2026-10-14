"""传输层抽象：同一套编排逻辑可跑在 HTTP 或消息队列上。

用户决议：**HTTP 为主 + MQ 可选**。因此这里把"把某个阶段的请求发给对应服务"
抽象成一个 `Transport` 协议，`http.py` / `mq.py` 各自实现，编排器只依赖协议。
"""

from __future__ import annotations

import uuid
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


class StageName(str, Enum):
    PARSE = "parse"
    FILTER = "filter"
    CHUNK = "chunk"
    EMBED = "embed"

    @property
    def path(self) -> str:
        return f"/v1/{self.value}"


DEFAULT_PORTS: dict[StageName, int] = {
    # 解析服务沿用其原生端口 9998（其 run.py / Dockerfile 即为 9998，
    # 保持复制来的代码零改动）。其余三个服务为本项目新增。
    StageName.PARSE: 9998,
    StageName.FILTER: 10002,
    StageName.CHUNK: 10003,
    StageName.EMBED: 10004,
}


class Endpoint(BaseModel):
    """一个阶段服务的地址。

    `path` 用于覆盖默认的 `StageName.path`。**解析服务必须覆盖**：
    它是逐字复制来的既有服务，其真实端点是 `POST /api/v1/extractor`，
    而不是本项目约定的 `/v1/parse`。其余三个服务用默认路径。
    """

    model_config = ConfigDict(extra="forbid")

    stage: StageName
    url: str = Field(description="HTTP 基地址，如 http://127.0.0.1:10002")
    path: str | None = Field(
        default=None, description="覆盖默认路径；None 表示用 StageName.path"
    )
    timeout_seconds: float = 600.0
    connect_timeout_seconds: float = 10.0

    def request_path(self) -> str:
        return self.path or self.stage.path


class TransportError(RuntimeError):
    """传输层失败（连接/超时/非 2xx/业务 status=failed）。"""

    def __init__(self, stage: StageName, message: str, *, retryable: bool = False) -> None:
        super().__init__(f"[{stage.value}] {message}")
        self.stage = stage
        self.retryable = retryable


# multipart 文件：字段名 -> (文件名, 内容, MIME)
FileParts = dict[str, tuple[str, bytes, str]]


@runtime_checkable
class Transport(Protocol):
    """把一个阶段的请求交给对应服务，返回该阶段的原始响应 dict。

    实现必须：
      * 在业务层 `status == "failed"` 时抛 `TransportError(..., retryable=True)`；
      * 不吞掉传输异常，统一包成 `TransportError`。

    `files` 只在解析阶段使用（HTTP 形态走 multipart 上传）；
    MQ 形态下解析阶段改为携带 `source_uri` 取件，`files` 恒为 None。
    """

    async def call(
        self,
        stage: StageName,
        payload: dict[str, Any],
        *,
        files: FileParts | None = None,
    ) -> dict[str, Any]:
        ...

    async def aclose(self) -> None:
        ...


# --------------------------------------------------------------------------- #
# MQ 形态
# --------------------------------------------------------------------------- #
class MqEnvelope(BaseModel):
    """消息信封。

    `payload` 是各阶段请求模型的 `model_dump()`；`reply_to` 用于请求-应答模式
    （MQ 模式下 orchestrator 订阅 reply topic 关联结果）。
    """

    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    trace_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    stage: StageName
    attempt: int = 1
    max_attempts: int = 3
    reply_to: str | None = None
    error: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class MqTopics(BaseModel):
    """每个阶段一条请求流 + 一条响应流。"""

    model_config = ConfigDict(extra="forbid")

    parse_request: str = "ingest.parse.request"
    parse_reply: str = "ingest.parse.reply"
    filter_request: str = "ingest.filter.request"
    filter_reply: str = "ingest.filter.reply"
    chunk_request: str = "ingest.chunk.request"
    chunk_reply: str = "ingest.chunk.reply"
    embed_request: str = "ingest.embed.request"
    embed_reply: str = "ingest.embed.reply"

    def request_topic(self, stage: StageName) -> str:
        return getattr(self, f"{stage.value}_request")

    def reply_topic(self, stage: StageName) -> str:
        return getattr(self, f"{stage.value}_reply")
