"""``multipart/form-data`` 的解析与构造（**只用标准库**）。

为什么自己写
------------
1. **不能 ``import cgi``**：``cgi`` 在 Python 3.13 已被移除（本机 3.13.9 实测没有），
   任何 ``import cgi`` 的写法都会直接崩。
2. **要和 storage-service 用同一套解析**：控制台的 ``POST /upload`` 现在同时接受
   解析器样式的 multipart 与老的原始字节流。两边对同一个请求体的解读必须一致，
   所以 ``parse_multipart`` 是从 ``services/storage-service/app/server.py`` **原样搬过来**
   的实现（CRLF 分行、``--boundary`` 分隔、每段一个 ``Content-Disposition``，
   只支持 RFC 7578 的常规形态 —— 正是 ``requests`` / 浏览器会发的形态）。
3. ``build_multipart`` 是给"控制台 → storage-service"用的：按 ``purpose=document``
   把文件打成 multipart 发过去。**它只用 ``urllib``，不引入 requests/httpx 依赖**。

同名多值取**最后一个**（浏览器与 requests 都只会发一个 file）。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from urllib.parse import unquote

__all__ = [
    "MAX_HEADER_BYTES",
    "MultipartError",
    "MultipartPart",
    "build_multipart",
    "is_multipart",
    "parse_content_type",
    "parse_multipart",
]

MAX_HEADER_BYTES = 64 * 1024


class MultipartError(ValueError):
    """请求体不是合法的 multipart/form-data。"""


@dataclass(frozen=True)
class MultipartPart:
    name: str
    filename: str
    content_type: str
    data: bytes


def parse_content_type(value: str) -> tuple[str, dict[str, str]]:
    """解析 ``Content-Type``：返回 ``(media_type, {参数: 值})``（参数名小写、去引号）。"""
    parts = re.split(r";", str(value or ""))
    media = parts[0].strip().lower()
    params: dict[str, str] = {}
    for chunk in parts[1:]:
        if "=" not in chunk:
            continue
        key, _, raw = chunk.partition("=")
        key = key.strip().lower()
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        params[key] = raw
    return media, params


def is_multipart(content_type: str) -> bool:
    """请求体是不是 multipart/form-data（只看 media type，不看 boundary）。"""
    media, _ = parse_content_type(content_type)
    return media == "multipart/form-data"


def _parse_disposition(value: str) -> tuple[str, str]:
    """从 ``Content-Disposition`` 里取 ``(name, filename)``（支持 ``filename*``）。"""
    name = ""
    filename = ""
    for chunk in re.split(r";", str(value or "")):
        chunk = chunk.strip()
        if not chunk:
            continue
        key, _, raw = chunk.partition("=")
        key = key.strip().lower()
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        if key == "name":
            name = raw
        elif key == "filename":
            filename = raw
        elif key == "filename*":
            # RFC 5987/2231：filename*=UTF-8''%E5%9B%BE.png
            _, _, encoded = raw.partition("''")
            if encoded:
                filename = unquote(encoded, encoding="utf-8", errors="replace")
    return name, filename


def parse_multipart(content_type: str, body: bytes) -> dict[str, MultipartPart]:
    """解析 multipart/form-data 请求体 → ``{字段名: MultipartPart}``。"""
    media, params = parse_content_type(content_type)
    if media != "multipart/form-data":
        raise MultipartError(
            f"Content-Type 必须是 multipart/form-data，实际是 {media or '(空)'!r}"
        )
    boundary = params.get("boundary", "")
    if not boundary:
        raise MultipartError("Content-Type 缺少 boundary 参数")
    delimiter = b"--" + boundary.encode("utf-8")
    if delimiter not in body:
        raise MultipartError("请求体里找不到 boundary 分隔符（body 被截断或 boundary 不对？）")

    parts: dict[str, MultipartPart] = {}
    for chunk in body.split(delimiter):
        if not chunk or chunk.startswith(b"--"):
            # 前导空块 / 结束块（`--boundary--`）
            continue
        # 每个块形如 b"\r\n<headers>\r\n\r\n<data>\r\n"：去掉承前启后的那个 CRLF
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        elif chunk.endswith(b"\n"):
            chunk = chunk[:-1]

        split_at = chunk.find(b"\r\n\r\n")
        header_bytes = chunk
        data = b""
        if split_at >= 0:
            header_bytes = chunk[:split_at]
            data = chunk[split_at + 4 :]
        else:
            split_at = chunk.find(b"\n\n")
            if split_at >= 0:
                header_bytes = chunk[:split_at]
                data = chunk[split_at + 2 :]
        if len(header_bytes) > MAX_HEADER_BYTES:
            raise MultipartError("分段的头部过大")

        name = ""
        filename = ""
        part_type = ""
        for line in header_bytes.replace(b"\r\n", b"\n").split(b"\n"):
            text = line.decode("utf-8", errors="replace")
            key, _, value = text.partition(":")
            key = key.strip().lower()
            if key == "content-disposition":
                name, filename = _parse_disposition(value)
            elif key == "content-type":
                part_type = value.strip()
        if not name:
            continue
        parts[name] = MultipartPart(
            name=name, filename=filename, content_type=part_type, data=data
        )
    if not parts:
        raise MultipartError("请求体里没有解析出任何表单字段")
    return parts


def build_multipart(
    *,
    filename: str,
    data: bytes,
    content_type: str = "application/octet-stream",
    fields: dict[str, str] | None = None,
    boundary: str | None = None,
    file_first: bool = False,
) -> tuple[str, bytes]:
    """构造 multipart 请求体 → ``(Content-Type 头的值, body)``。

    字段顺序：默认**普通字段在前、file 在后**（与 ``requests`` 一致）；``file_first=True``
    时反过来（用于证明服务端两种顺序都能解析）。``boundary`` 不传就随机生成一个 ——
    随机值必须**足够不可能出现在文件内容里**，所以用 uuid4 而不是计数器。
    """
    marker = boundary or f"----consoleServiceBoundary{uuid.uuid4().hex}"
    file_chunk = (
        f'--{marker}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
    ).encode("utf-8") + data + b"\r\n"
    field_chunks = [
        (
            f'--{marker}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        ).encode("utf-8")
        + str(value).encode("utf-8")
        + b"\r\n"
        for name, value in (fields or {}).items()
    ]
    chunks: list[bytes] = []
    if file_first:
        chunks.append(file_chunk)
        chunks.extend(field_chunks)
    else:
        chunks.extend(field_chunks)
        chunks.append(file_chunk)
    chunks.append(f"--{marker}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={marker}", b"".join(chunks)
