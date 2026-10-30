"""console-service 侧的 storage-service 客户端（**只用标准库 urllib**）。

它把控制台的上传/读回/删除都接到统一的那个对象存储上：

===============================  ==================================================
动作                              调用
===============================  ==================================================
上传（``purpose=document``）      ``POST {storage_url}{CONSOLE_STORAGE_UPLOAD_PATH}``
读回                              ``GET  {storage_url}{CONSOLE_STORAGE_DOWNLOAD_PATH}``
删除                              ``POST {storage_url}{CONSOLE_STORAGE_DELETE_PATH}``
===============================  ==================================================

**为什么不用 requests / httpx**：本项目的容器镜像里 requests 可能根本没装（沙箱也
装不了），而这三个动词用 ``urllib`` 就够了。所有请求都显式禁用环境代理
（``ProxyHandler({})``）—— 内网存储服务走代理会静默失败，这类问题最难查。

**降级是一等公民**：storage-service 没起、令牌不匹配、后端配置缺失……都不该让控制台
上传失败。第一层（``app.storage``）把失败变成 ``warnings`` + 本地副本；这里只负责
"把失败说清楚" —— 所有异常都收敛成 ``StorageClientError``（带可读原因），绝不漏
``URLError``/``KeyError`` 出去。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

from .multipart import build_multipart
from .settings import ConsoleSettings

__all__ = [
    "StorageClientError",
    "delete_object",
    "download_object",
    "storage_configured",
    "upload_document",
]

_UPLOAD_CODE_OK = "0000"


class StorageClientError(RuntimeError):
    """调 storage-service 失败（连接不上 / 非 2xx / 业务 code 非 0000 / 结构不符）。"""


# --------------------------------------------------------------------------- #
# HTTP 基座
# --------------------------------------------------------------------------- #
_OPENER: urllib.request.OpenerDirector | None = None


def _opener() -> urllib.request.OpenerDirector:
    global _OPENER
    if _OPENER is None:
        # 显式绕过环境代理：内网存储服务走代理必然连不上，而报错会很误导。
        _OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _OPENER


def storage_configured(settings: ConsoleSettings) -> bool:
    """是否应该尝试走 storage-service（关掉了就不试，避免白等一次超时）。"""
    return bool(settings.storage_enabled and (settings.storage_url or "").strip())


def _headers(settings: ConsoleSettings, content_type: str = "") -> dict[str, str]:
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = content_type
    token = (settings.storage_token or "").strip()
    if token:
        # 与解析器同一条约定：令牌只在配置了的时候才发。
        headers["X-Internal-Token"] = token
    return headers


def _request(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float,
) -> tuple[int, Mapping[str, str], bytes]:
    """发一次请求；**HTTP 错误状态也正常返回**（由调用方按状态码决策）。"""
    request = urllib.request.Request(
        url, data=body, headers=dict(headers or {}), method=method.upper()
    )
    try:
        with _opener().open(request, timeout=float(timeout)) as response:
            return int(response.status), dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as ex:
        try:
            payload = ex.read()
        except Exception:  # noqa: BLE001
            payload = b""
        return int(ex.code), dict(ex.headers.items()) if ex.headers else {}, payload
    except urllib.error.URLError as ex:
        raise StorageClientError(
            f"{method.upper()} {url} 连接失败：{getattr(ex, 'reason', ex)}"
        ) from ex
    except TimeoutError as ex:
        raise StorageClientError(f"{method.upper()} {url} 超时：{ex}") from ex
    except OSError as ex:  # 连接被重置等更底层的 IO 错
        raise StorageClientError(f"{method.upper()} {url} IO 错误：{ex}") from ex


def _decode_json(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as ex:
        raise StorageClientError(f"响应不是合法 JSON：{ex}（前 200 字节：{raw[:200]!r}）") from ex
    if not isinstance(payload, dict):
        raise StorageClientError("响应 JSON 不是对象")
    return payload


def _fail_detail(status: int, payload: Mapping[str, Any]) -> str:
    code = str(payload.get("code") or "")
    message = str(payload.get("msg") or payload.get("message") or "")
    detail = f"HTTP {status}"
    if code:
        detail += f" code={code}"
    if message:
        detail += f" msg={message}"
    return detail


# --------------------------------------------------------------------------- #
# 三个动词
# --------------------------------------------------------------------------- #
def upload_document(
    settings: ConsoleSettings,
    *,
    data: bytes,
    filename: str,
    content_type: str,
    document_id: str,
    source_type: str = "",
    source_ref: str = "",
    sha256: str = "",
) -> dict[str, Any]:
    """以 ``purpose=document`` 把文件存进 storage-service，返回它的 ``data`` 对象。

    ``purpose=document`` 决定了对象键走 ``STORAGE_DOCUMENT_KEY_TEMPLATE``
    （``documents/{document_id}/{sha256}{suffix}``），与解析器的图片键
    （``images/...``）分开 —— 这就是"两套上传样式统一到同一个服务"的落点。
    """
    if not storage_configured(settings):
        raise StorageClientError("CONSOLE_STORAGE_ENABLED=false 或 CONSOLE_STORAGE_URL 为空")

    fields = {
        "purpose": "document",
        "document_id": document_id,
        "source_type": source_type or "console_upload",
        "sha256": sha256,
    }
    if source_ref:
        fields["source_ref"] = source_ref
    content_type_header, body = build_multipart(
        filename=filename,
        data=data,
        content_type=content_type,
        fields=fields,
    )
    url = settings.storage_endpoint(settings.storage_upload_path)
    status, _headers_out, raw = _request(
        "POST",
        url,
        body=body,
        headers=_headers(settings, content_type_header),
        timeout=settings.storage_timeout_s,
    )
    payload = _decode_json(raw) if raw else {}
    if status != 200 or str(payload.get("code")) != _UPLOAD_CODE_OK:
        raise StorageClientError(f"上传到 storage-service 失败：{_fail_detail(status, payload)}")

    result = payload.get("data")
    if not isinstance(result, dict):
        raise StorageClientError(
            f"上传响应缺少 data 对象（code={payload.get('code')!r}）"
        )
    bucket = str(result.get("bucket") or "").strip()
    key = str(result.get("path") or result.get("object_name") or "").strip()
    if not bucket or not key:
        raise StorageClientError(
            f"上传响应的 data 里缺 bucket/path：bucket={bucket!r} path={key!r}"
        )
    return result


def download_object(
    settings: ConsoleSettings,
    *,
    bucket: str,
    key: str,
) -> tuple[str, bytes] | None:
    """按 ``bucket`` / ``key`` 读回对象；**对象不存在返回 ``None``**（不是异常）。

    返回 ``(content_type, bytes)``。这里刻意读成整块字节：控制台拿到之后马上要
    按 UTF-8 解码（emulate）或以 multipart 转发给解析服务，都必须有完整内容。
    storage-service 那一侧是**流式**的（它不知道调用方要不要整块），所以大文件
    在控制台进程里会占一份内存 —— 这是控制台要跑流水线的固有代价。
    """
    if not storage_configured(settings):
        raise StorageClientError("CONSOLE_STORAGE_ENABLED=false 或 CONSOLE_STORAGE_URL 为空")

    query = urllib.parse.urlencode({"bucket": bucket, "key": key})
    url = f"{settings.storage_endpoint(settings.storage_download_path)}?{query}"
    status, headers_out, raw = _request(
        "GET", url, headers=_headers(settings), timeout=settings.storage_timeout_s
    )
    if status == 404:
        return None
    if status != 200:
        payload: dict[str, Any] = {}
        try:
            payload = _decode_json(raw)
        except StorageClientError:
            payload = {}
        raise StorageClientError(f"从 storage-service 下载失败：{_fail_detail(status, payload)}")
    content_type = ""
    for name, value in headers_out.items():
        if name.lower() == "content-type":
            content_type = str(value)
            break
    return content_type or "application/octet-stream", raw


def delete_object(
    settings: ConsoleSettings,
    *,
    bucket: str,
    key: str,
    document_id: str = "",
    source_type: str = "",
    source_ref: str = "",
) -> dict[str, Any]:
    """删除 storage 里的对象。**幂等**：对象本来就不存在也算成功（返回 ``existed=False``）。

    storage-service 对"键不存在"就返回 200/``0000``，所以这里只需判 2xx + ``code=0000``。
    """
    if not storage_configured(settings):
        raise StorageClientError("CONSOLE_STORAGE_ENABLED=false 或 CONSOLE_STORAGE_URL 为空")

    body = json.dumps(
        {
            "document_id": document_id or "console",
            "bucket": bucket,
            "object_name": key,
            "source_type": source_type or "console_upload",
            "source_ref": source_ref,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    url = settings.storage_endpoint(settings.storage_delete_path)
    status, _headers_out, raw = _request(
        "POST",
        url,
        body=body,
        headers=_headers(settings, "application/json"),
        timeout=settings.storage_timeout_s,
    )
    payload = _decode_json(raw) if raw else {}
    if status != 200 or str(payload.get("code")) != _UPLOAD_CODE_OK:
        raise StorageClientError(f"删除 storage 对象失败：{_fail_detail(status, payload)}")
    data = payload.get("data")
    return data if isinstance(data, dict) else {}
