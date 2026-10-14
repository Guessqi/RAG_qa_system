"""混合传输：解析阶段走 HTTP，其余阶段走 MQ。

## 为什么需要它

用户决议是「HTTP 为主 + MQ 可选」。但有两个硬约束让"全部走 MQ"暂时做不到：

1. **解析服务是逐字复制来的既有服务**，它只接受 multipart 上传，
   没有任何 `source_uri` 取件能力（其 `POST /api/v1/extractor` 只认 `file` 字段）；
2. MQ 消息里没有字节流，无法投递文件本体。

因此务实且诚实的做法是：**解析阶段留在 HTTP，其余三个阶段走 MQ**。
等解析服务将来支持 `source_uri` 取件（见架构文档演进点 1），
把 `http_stages` 置空即可全量切到 MQ，不动一行编排逻辑。
"""

from __future__ import annotations

import logging
from typing import Any

from ingest_contracts import FileParts, StageName, Transport, TransportError

logger = logging.getLogger(__name__)


class HybridTransport:
    """按阶段把请求分派给不同传输实现。

    Args:
        http_transport: 处理 `http_stages` 的传输（必须是能传字节的实现）。
        mq_transport: 处理其余阶段的传输。
        http_stages: 走 HTTP 的阶段集合，默认 `{StageName.PARSE}`。

    Raises:
        TransportError: 当某个需要传字节的阶段被路由到了不支持文件的传输。
    """

    def __init__(
        self,
        http_transport: Transport,
        mq_transport: Transport,
        *,
        http_stages: frozenset[StageName] | None = None,
    ) -> None:
        self._http = http_transport
        self._mq = mq_transport
        self._http_stages = (
            frozenset({StageName.PARSE}) if http_stages is None else frozenset(http_stages)
        )

    @property
    def http_stages(self) -> frozenset[StageName]:
        return self._http_stages

    def _pick(self, stage: StageName) -> Transport:
        return self._http if stage in self._http_stages else self._mq

    async def call(
        self,
        stage: StageName,
        payload: dict[str, Any],
        *,
        files: FileParts | None = None,
    ) -> dict[str, Any]:
        target = self._pick(stage)
        if files and target is self._mq:
            # 不该发生：说明 http_stages 配置漏了某个需要传字节的阶段。
            # 显式报错而不是静默降级，避免"看似成功但没传文件"。
            raise TransportError(
                stage,
                f"阶段 {stage.value} 需要上传文件，但被路由到 MQ 传输；"
                f"请把它加入 http_stages（当前 {sorted(s.value for s in self._http_stages)}）",
                retryable=False,
            )
        logger.debug(
            "[hybrid] stage=%s -> %s", stage.value, "http" if target is self._http else "mq"
        )
        return await target.call(stage, payload, files=files)

    async def aclose(self) -> None:
        # 两个子传输都要关；某个失败不应阻止另一个关闭。
        errors: list[Exception] = []
        for transport in (self._http, self._mq):
            try:
                await transport.aclose()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            logger.warning("[hybrid] 关闭传输时出错: %s", errors)
