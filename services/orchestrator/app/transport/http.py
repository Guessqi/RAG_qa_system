"""HTTP 传输实现：HTTP 为主的那条路径。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from ingest_contracts import (
    Endpoint,
    FileParts,
    StageName,
    TransportError,
)

logger = logging.getLogger(__name__)


class HTTPTransport:
    """按阶段把请求 POST 到对应服务。

    * 解析阶段用 multipart（`files` 非空）；其余阶段用 JSON。
    * 非 2xx → `TransportError`（5xx/连接/超时可重试）。
    * 响应体 `status == "failed"` → `TransportError(retryable=True)`。
    * 重试默认 1 次（即不重试），与原实现"无重试、靠 MQ 重投"的口径一致；
      需要重试时显式调大 `max_attempts`。
    """

    def __init__(
        self,
        endpoints: dict[StageName, Endpoint],
        *,
        client: httpx.AsyncClient | None = None,
        max_attempts: int = 1,
        retry_backoff_seconds: float = 1.0,
    ) -> None:
        self._endpoints = dict(endpoints)
        self._client = client
        self._owns_client = client is None
        self._max_attempts = max(1, int(max_attempts))
        self._retry_backoff = max(0.0, float(retry_backoff_seconds))
        self._call_counts: dict[str, int] = {}

    # -- 观测（自检用） ---------------------------------------------------- #
    @property
    def call_counts(self) -> dict[str, int]:
        return dict(self._call_counts)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient()
        return self._client

    def _endpoint(self, stage: StageName) -> Endpoint:
        try:
            return self._endpoints[stage]
        except KeyError as exc:  # pragma: no cover - 配置错误
            raise TransportError(stage, "未配置该阶段的服务地址") from exc

    async def call(
        self,
        stage: StageName,
        payload: dict[str, Any],
        *,
        files: FileParts | None = None,
    ) -> dict[str, Any]:
        endpoint = self._endpoint(stage)
        url = endpoint.url.rstrip("/") + endpoint.request_path()
        timeout = httpx.Timeout(
            endpoint.timeout_seconds,
            connect=endpoint.connect_timeout_seconds,
        )

        last_error: TransportError | None = None
        for attempt in range(1, self._max_attempts + 1):
            self._call_counts[stage.value] = self._call_counts.get(stage.value, 0) + 1
            try:
                response = await self._post(url, payload, files, timeout)
            except httpx.TimeoutException as exc:
                last_error = TransportError(stage, f"请求超时: {exc}", retryable=True)
            except httpx.HTTPError as exc:
                last_error = TransportError(stage, f"传输失败: {exc}", retryable=True)
            else:
                if response.status_code >= 500:
                    last_error = TransportError(
                        stage,
                        f"服务端错误 {response.status_code}: {response.text[:500]}",
                        retryable=True,
                    )
                elif response.status_code >= 400:
                    raise TransportError(
                        stage,
                        f"请求被拒 {response.status_code}: {response.text[:500]}",
                        retryable=False,
                    )
                else:
                    return self._parse_body(stage, response)

            if attempt < self._max_attempts and last_error is not None:
                logger.warning(
                    "[%s] 第 %s/%s 次调用失败，将重试: %s",
                    stage.value,
                    attempt,
                    self._max_attempts,
                    last_error,
                )
                if self._retry_backoff > 0:
                    await asyncio.sleep(self._retry_backoff * attempt)

        assert last_error is not None
        raise last_error

    async def _post(
        self,
        url: str,
        payload: dict[str, Any],
        files: FileParts | None,
        timeout: httpx.Timeout,
    ) -> httpx.Response:
        client = self._get_client()
        if files:
            return await client.post(
                url,
                data={k: v for k, v in payload.items() if v is not None},
                files=files,
                timeout=timeout,
            )
        return await client.post(url, json=payload, timeout=timeout)

    @staticmethod
    def _parse_body(stage: StageName, response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise TransportError(
                stage, f"响应不是合法 JSON: {response.text[:200]}"
            ) from exc
        if not isinstance(body, dict):
            raise TransportError(stage, f"响应不是 JSON 对象: {type(body).__name__}")
        if body.get("status") == "failed":
            raise TransportError(
                stage,
                f"业务失败: {body.get('message') or body.get('detail') or body}",
                retryable=True,
            )
        return body

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
