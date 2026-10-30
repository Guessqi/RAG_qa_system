"""storage-service 的 HTTP 层：**只用标准库**（``http.server`` + 自写 multipart 解析）。

路由
----
=======================================  ===========================================
路由                                      说明
=======================================  ===========================================
``POST <STORAGE_UPLOAD_PATH>``            上传（multipart/form-data）
``POST <STORAGE_DELETE_PATH>``            回滚删除（application/json）
``GET  <STORAGE_DOWNLOAD_PATH>``          按对象键**流式**读回原始字节
``GET  /health``                          配置 + 后端可用性（控制台探活用）
``GET  /`` 与 ``/static/*``               极简说明页
``OPTIONS *``                             CORS 预检（控制台的组件探活会打 GET/POST）
=======================================  ===========================================

上传请求体里的 ``purpose`` 是**可选**的：``image``（默认，``images/...`` 键，
解析器那条路）/ ``document``（``documents/...`` 键，控制台上传的普通文档）。
不传 purpose 时键模板、响应形状、去重与状态码都与加该字段之前完全一致。

两个刻意的实现选择
------------------
1. **不 import ``cgi``**：``cgi`` 在 Python 3.13 已被移除（本机 3.13.9 实测没有），
   任何 ``import cgi`` 的写法都会直接崩。multipart 由 ``parse_multipart()`` 按
   ``boundary`` 自己切（只支持 RFC 7578 的常规形态，正是 ``requests`` 发的形态）。
   注意：响应用 ``python -m app.server`` 启动，**不要**用 ``-m app.server:main``。
2. **HTTP 状态表达"能否重试"**：解析器的重试判定是
   ``retry.is_retryable_http``（4xx 不重试、5xx/429 重试），所以本服务把
   客户端错误放 400/401/409/413、后端临时失败放 500、配置不可用放 503。
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import re
import sys
import traceback
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from .backends import BackendProvider
from .errors import StorageConfigError
from .service import ApiResult, StorageService
from .settings import (
    ALLOWED_BACKENDS,
    PROJECT_ROOT,
    SERVICE_NAME,
    VERSION,
    Settings,
    check_config,
    load_settings,
)

__all__ = [
    "MultipartError",
    "MultipartPart",
    "StorageHTTPServer",
    "build_server",
    "main",
    "parse_multipart",
    "parse_request_target",
]

logger = logging.getLogger("storage-service")

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_HEADER_BYTES = 64 * 1024
_JSON_LIMIT = 1024 * 1024  # 删除请求体上限（只是一组 JSON 字段）


# --------------------------------------------------------------------------- #
# multipart/form-data 解析（自己实现，不依赖已移除的 cgi）
# --------------------------------------------------------------------------- #
class MultipartError(ValueError):
    """请求体不是合法的 multipart/form-data。"""


@dataclass(frozen=True)
class MultipartPart:
    name: str
    filename: str
    content_type: str
    data: bytes


def _parse_content_type(value: str) -> tuple[str, dict[str, str]]:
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
    """解析 multipart/form-data 请求体 → ``{字段名: MultipartPart}``。

    只支持 ``requests`` / 浏览器实际会发的形态：CRLF 分行、``--boundary`` 分隔、
    每段一个 ``Content-Disposition``。同名多值取**最后一个**（解析器只会发一个 file）。
    """
    media, params = _parse_content_type(content_type)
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


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
class StorageHTTPServer(ThreadingHTTPServer):
    """带服务对象的 ``ThreadingHTTPServer``（一次上传一连接，不需要单线程）。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: StorageService) -> None:
        self.service = service
        super().__init__(address, StorageRequestHandler)


class StorageRequestHandler(BaseHTTPRequestHandler):
    server_version = f"storage-service/{VERSION}"
    protocol_version = "HTTP/1.1"

    # -- 日志 ---------------------------------------------------------- #
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        logger.debug("%s - %s", self.address_string(), fmt % args)

    # -- 工具 ---------------------------------------------------------- #
    @property
    def service(self) -> StorageService:
        return self.server.service  # type: ignore[attr-defined]

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Internal-Token")

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=None).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (extra_headers or {}).items():
            self.send_header(str(name), str(value))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _send_result(self, result: ApiResult) -> None:
        self._send_json(result.status, result.payload)

    def _read_body(self, limit: int) -> bytes | ApiResult:
        """按 ``Content-Length`` 读请求体；超限时返回错误结果（并已把连接标记为待关闭）。"""
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            self.close_connection = True
            return ApiResult(
                411,
                {"code": "length_required", "msg": "不支持 chunked 传输编码，请带 Content-Length"},
            )
        raw_length = self.headers.get("Content-Length", "")
        if not raw_length:
            self.close_connection = True
            return ApiResult(411, {"code": "length_required", "msg": "缺少 Content-Length"})
        try:
            length = int(raw_length)
        except ValueError:
            self.close_connection = True
            return ApiResult(400, {"code": "invalid_content_length", "msg": "Content-Length 不是数字"})
        if length < 0:
            self.close_connection = True
            return ApiResult(400, {"code": "invalid_content_length", "msg": "Content-Length 为负"})
        if length > limit:
            self.close_connection = True
            return ApiResult(
                413,
                {
                    "code": "image_too_large",
                    "msg": f"请求体 {length} 字节超过上限 {limit} 字节",
                    "image_upload_status": "failed",
                    "image_upload_error": f"request_body_too_large:{length}>{limit}",
                },
            )
        return self.rfile.read(length)

    def _drain_body(self, limit: int = 1024 * 1024) -> None:
        """丢弃请求体（未知路由也要把 body 读干净，否则 keep-alive 连接会错位）。"""
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            if length > limit:
                self.close_connection = True
            return
        try:
            self.rfile.read(length)
        except Exception:  # noqa: BLE001 - 丢体失败就断开连接
            self.close_connection = True

    # -- 路由 ---------------------------------------------------------- #
    def do_OPTIONS(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path in ("/health", "/healthz"):
            self._send_json(200, self.service.health())
            return
        if path == self.service.settings.download_path:
            self._handle_download()
            return
        if path in ("/", "/index.html"):
            self._serve_static("index.html")
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return
        if path in (
            self.service.settings.upload_path,
            self.service.settings.delete_path,
        ):
            # 控制台组件探活会打 GET：给 405 + 明确说明，比 404 更有用
            self._send_json(
                405,
                {"code": "method_not_allowed", "msg": f"{path} 只接受 POST"},
                extra_headers={"Allow": "POST, OPTIONS"},
            )
            return
        self._send_json(404, {"code": "not_found", "msg": f"未知路由：{path}"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        settings = self.service.settings
        try:
            if path == settings.upload_path:
                self._handle_upload()
            elif path == settings.delete_path:
                self._handle_delete()
            elif path == settings.download_path:
                self._drain_body()
                self._send_json(
                    405,
                    {"code": "method_not_allowed", "msg": f"{path} 只接受 GET"},
                    extra_headers={"Allow": "GET, OPTIONS"},
                )
            else:
                self._drain_body()
                self._send_json(404, {"code": "not_found", "msg": f"未知路由：{path}"})
        except BrokenPipeError:  # 客户端提前断开（解析器超时后放弃）—— 不是服务端错误
            logger.warning("客户端在响应前断开：%s", path)
            self.close_connection = True
        except Exception as ex:  # noqa: BLE001 - 兜底：不能把栈打给客户端
            logger.error("处理 %s 时未捕获异常：%s\n%s", path, ex, traceback.format_exc())
            try:
                self._send_json(
                    500,
                    {
                        "code": "storage_internal_error",
                        "msg": f"服务内部异常：{type(ex).__name__}: {ex}",
                        "image_upload_status": "failed",
                        "image_upload_error": f"{type(ex).__name__}: {ex}",
                        "object_created": False,
                        "object_existed": False,
                    },
                )
            except Exception:  # noqa: BLE001 - 连错误都发不出去就只能放弃
                self.close_connection = True

    # -- 上传 ---------------------------------------------------------- #
    def _handle_upload(self) -> None:
        settings = self.service.settings
        body = self._read_body(int(settings.max_upload_bytes) + 1024 * 64)
        if isinstance(body, ApiResult):
            self._send_result(body)
            return

        try:
            fields = parse_multipart(self.headers.get("Content-Type", ""), body)
        except MultipartError as ex:
            self._send_result(
                ApiResult(
                    400,
                    {
                        "code": "invalid_multipart",
                        "msg": str(ex),
                        "image_upload_status": "failed",
                        "image_upload_error": str(ex),
                        "object_created": False,
                        "object_existed": False,
                    },
                )
            )
            return

        file_part = fields.get("file")
        if file_part is None or not file_part.data:
            message = "缺少 file 字段（multipart/form-data 的 file 部分）"
            self._send_result(
                ApiResult(
                    400,
                    {
                        "code": "empty_image_payload",
                        "msg": message,
                        "image_upload_status": "failed",
                        "image_upload_error": message,
                        "object_created": False,
                        "object_existed": False,
                    },
                )
            )
            return

        def field(name: str, default: str = "") -> str:
            part = fields.get(name)
            if part is None:
                return default
            return part.data.decode("utf-8", errors="replace").strip()

        page_text = field("page")
        bbox_text = field("bbox")
        # purpose 是**可选**字段：fields 里没有它就是 None（= 老行为 → images/... 键）。
        purpose = None if "purpose" not in fields else field("purpose")
        result = self.service.upload(
            data=file_part.data,
            filename=file_part.filename,
            content_type=file_part.content_type,
            document_id=field("document_id"),
            source_type=field("source_type"),
            source_ref=field("source_ref"),
            sha256=field("sha256"),
            token=self.headers.get("X-Internal-Token", ""),
            page=_to_int(page_text),
            bbox=_to_bbox(bbox_text),
            purpose=purpose,
        )
        self._send_result(result)

    # -- 删除 ---------------------------------------------------------- #
    def _handle_delete(self) -> None:
        body = self._read_body(_JSON_LIMIT)
        if isinstance(body, ApiResult):
            self._send_result(body)
            return
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as ex:
            self._send_result(
                ApiResult(
                    400,
                    {"code": "invalid_json", "msg": f"请求体不是合法 JSON：{ex}"},
                )
            )
            return
        if not isinstance(payload, dict):
            self._send_result(
                ApiResult(400, {"code": "invalid_json", "msg": "请求体 JSON 必须是对象"})
            )
            return

        def text(name: str) -> str:
            value = payload.get(name)
            return "" if value is None else str(value).strip()

        result = self.service.delete(
            document_id=text("document_id"),
            bucket=text("bucket"),
            object_name=text("object_name") or text("path"),
            source_type=text("source_type"),
            source_ref=text("source_ref"),
            token=self.headers.get("X-Internal-Token", ""),
        )
        self._send_result(result)

    # -- 下载 ---------------------------------------------------------- #
    def _handle_download(self) -> None:
        """``GET {download_path}?bucket=..&key=..`` → 原始字节（**流式**）。

        * ``Content-Type`` 用存对象时的 mime；``Content-Length`` 明确给出；
        * 后端没给 Content-Length 时改用 ``Transfer-Encoding: chunked``（自己组帧），
          绝不为了"算个长度"把对象读进内存；
        * 找不到 → 404 + ``{code,msg}`` 风格 JSON（不是空响应体）。
        """
        query = parse_qs(urlsplit(self.path).query)

        def one(name: str, default: str = "") -> str:
            values = query.get(name) or []
            return str(values[0]).strip() if values else default

        key = one("key") or one("object_name") or one("path")
        result = self.service.download(
            key=key,
            bucket=one("bucket"),
            token=self.headers.get("X-Internal-Token", ""),
        )
        if isinstance(result, ApiResult):
            self._send_result(result)
            return
        try:
            self._stream_object(result)
        finally:
            result.stream.close()

    def _stream_object(self, result: Any) -> None:
        """把 ``DownloadResult`` 边读边写出去（分片 64 KB；失败即断开连接）。"""
        declared = int(result.size)
        self.send_response(int(result.status))
        self.send_header("Content-Type", result.content_type or "application/octet-stream")
        # 这两个自定义头让调用方不必解析 URL 就能核对"读回来的到底是哪个对象"。
        self.send_header("X-Object-Bucket", str(result.bucket))
        self.send_header("X-Object-Key", str(result.key))
        self.send_header("X-Storage-Backend", str(result.backend))
        if result.etag:
            self.send_header("ETag", f'"{result.etag}"')
        if declared >= 0:
            self.send_header("Content-Length", str(declared))
        else:
            # 长度未知 → 自己组 chunked 帧（HTTP/1.1 允许；urllib 也能正确读回）
            self.send_header("Transfer-Encoding", "chunked")
        self._cors()
        self.end_headers()

        written = 0
        try:
            for block in result.stream.iter_chunks():
                if declared < 0:
                    self.wfile.write(f"{len(block):x}\r\n".encode("ascii"))
                    self.wfile.write(block)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(block)
                written += len(block)
            if declared < 0:
                self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except BrokenPipeError:
            # 客户端提前断开（浏览器取消、控制台超时）—— 不是服务端错误
            logger.warning("下载过程中客户端断开：%s", result.key)
            self.close_connection = True
            return
        if declared >= 0 and written != declared:
            # 声明的长度与实际读出的不一致：连接已经不可信，别让 keep-alive 复用脏连接
            logger.error(
                "下载长度不一致：key=%s 声明 %d 实际 %d", result.key, declared, written
            )
            self.close_connection = True

    # -- 静态页 -------------------------------------------------------- #
    def _serve_static(self, relative: str) -> None:
        target = (STATIC_DIR / relative).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            self._send_json(403, {"code": "forbidden", "msg": "静态资源越界"})
            return
        if not target.is_file():
            self._send_json(404, {"code": "not_found", "msg": f"静态资源不存在：{relative}"})
            return
        guessed, _ = mimetypes.guess_type(target.name)
        self._send_bytes(
            200,
            target.read_bytes(),
            guessed or "application/octet-stream",
        )


# --------------------------------------------------------------------------- #
# 组装 / 启动
# --------------------------------------------------------------------------- #
def parse_request_target(path: str, settings: Settings) -> str:
    """给自检用：把一个请求目标归类成
    ``upload`` / ``delete`` / ``download`` / ``health`` / ``other``。"""
    target = urlsplit(path).path
    if target == settings.upload_path:
        return "upload"
    if target == settings.delete_path:
        return "delete"
    if target == settings.download_path:
        return "download"
    if target in ("/health", "/healthz"):
        return "health"
    return "other"


def build_server(
    settings: Settings | None = None,
    *,
    provider: BackendProvider | None = None,
) -> StorageHTTPServer:
    """按配置组装服务器（不启动；便于自检里用临时端口真起一次）。"""
    resolved = settings if settings is not None else load_settings()
    service = StorageService(resolved, provider=provider)
    return StorageHTTPServer((resolved.host, int(resolved.port)), service)


def _to_int(text: str) -> int | None:
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _to_bbox(text: str) -> list[float] | None:
    if not text:
        return None
    try:
        values = [float(chunk) for chunk in re.split(r"[,\s]+", text.strip()) if chunk]
    except ValueError:
        return None
    return values or None


def main(argv: list[str] | None = None) -> int:
    """``python -m app.server`` 入口（端口默认 10020）。"""
    parser = argparse.ArgumentParser(
        prog="python -m app.server",
        description="storage-service：可插拔对象存储后端（local / minio / oss）",
    )
    parser.add_argument("--host", default=None, help="覆盖 STORAGE_HOST")
    parser.add_argument("--port", type=int, default=None, help="覆盖 STORAGE_PORT（默认 10020）")
    parser.add_argument(
        "--backend",
        default=None,
        choices=list(ALLOWED_BACKENDS),
        help="覆盖 STORAGE_BACKEND（local | minio | oss）",
    )
    parser.add_argument("--log-level", default="INFO", help="DEBUG / INFO / WARNING / ERROR")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只做配置自检并退出（0=通过，2=配置有问题）",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    settings = load_settings()
    if args.backend:
        settings = _replace_settings(settings, backend=args.backend)
    if args.host:
        settings = _replace_settings(settings, host=args.host)
    if args.port:
        settings = _replace_settings(settings, port=int(args.port))

    provider = BackendProvider(settings)
    problems = check_config(settings)
    backend_problem = ""
    try:
        provider.get()
    except StorageConfigError as ex:
        backend_problem = str(ex)

    if problems or backend_problem:
        print(f"{SERVICE_NAME} 配置不合法，拒绝启动：", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        if backend_problem:
            print(f"  - 后端不可用：{backend_problem}", file=sys.stderr)
        print(
            "提示：默认配置（STORAGE_BACKEND=local）开箱可用；"
            "切 minio/oss 时必须补齐对应后端的环境变量。",
            file=sys.stderr,
        )
        return 2

    if args.check:
        print(f"{SERVICE_NAME} 配置自检通过：backend={settings.backend}")
        print(f"  upload  route  : POST {settings.upload_path}")
        print(f"  delete  route  : POST {settings.delete_path}")
        print(f"  download route : GET  {settings.download_path}?bucket=..&key=..")
        print(f"  key template   : {settings.key_template}")
        print(f"  doc   template : {settings.document_key_template}  (purpose=document)")
        print(f"  auth           : {'on' if settings.auth_enabled else 'off'}")
        print(json.dumps(provider.describe(), ensure_ascii=False, indent=2))
        return 0

    server = build_server(settings, provider=provider)
    host, port = server.server_address[0], server.server_address[1]
    print(f"{SERVICE_NAME} v{VERSION} 已启动：http://{host}:{port}")
    print(f"  backend        : {settings.backend}")
    print(f"  upload  route  : POST {settings.upload_path}")
    print(f"  delete  route  : POST {settings.delete_path}")
    print(f"  download route : GET  {settings.download_path}?bucket=..&key=..")
    print(f"  health         : GET  /health")
    print(f"  auth           : {'on' if settings.auth_enabled else 'off'}")
    print(f"  dedup          : {settings.dedup}")
    print(f"  key template   : {settings.key_template}")
    print(f"  doc   template : {settings.document_key_template}  (purpose=document)")
    print(f"  解析器侧配置   : IMAGE_STORAGE_API_URL=http://127.0.0.1:{port}{settings.upload_path}")
    print(
        f"                   IMAGE_STORAGE_DELETE_API_URL=http://127.0.0.1:{port}"
        f"{settings.delete_path}"
    )
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n收到中断，正在停止…")
    finally:
        server.shutdown()
        server.server_close()
    return 0


def _replace_settings(settings: Settings, **changes: Any) -> Settings:
    import dataclasses

    return dataclasses.replace(settings, **changes)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
