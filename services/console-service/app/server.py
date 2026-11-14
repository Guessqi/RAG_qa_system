"""console-service 的 HTTP 层（只用标准库，不需要 fastapi）。

路由清单见 ``../API.md``。几个刻意的选择：

* ``ThreadingHTTPServer``：跑一次流水线可能要好几秒，``/components/test-all``
  会对 8 个组件逐个做网络探测 —— 单线程会把整个控制台卡住。
* **放开 CORS**：前端可能不经 Vite 代理直连（例如把 dist 丢到别的静态服务器上），
  本控制台只监听回环地址，放开 CORS 的风险可接受。
* 静态目录只放一个**API 索引页**兜底；真正的界面是 ``console-ui/``（SoybeanAdmin）。
* ``POST /upload`` **同时接受两种请求体**（multipart/form-data 与原始字节流 +
  ``X-File-Name``），并统一落到"本地副本 + storage-service（``purpose=document``）"。
  对外信封 ``{ok, document}`` 保持不变，只在 ``document`` 里新增 ``storage``，
  并在降级时给出 ``warnings``。
"""

from __future__ import annotations

import json
import re
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import components as components_mod
from . import models as models_mod
from . import output_targets as output_targets_mod
from . import queue_monitor as queue_monitor_mod
from . import services as services_mod
from .config_catalog import build_catalog
from .config_store import (
    apply_changes,
    build_values_view,
    preview_text,
    reset_overrides,
)
from .multipart import MultipartError, MultipartPart, is_multipart, parse_multipart
from .pipeline import run_pipeline
from .settings import STATIC_DIR, ConsoleSettings
from .storage import (
    delete_document,
    latest_run,
    list_documents,
    load_meta,
    save_upload,
    storage_state,
)

VERSION = "0.1.0"

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}

_DOC_RE = re.compile(r"^/documents/(?P<doc_id>[^/]+)$")
_DOC_RUN_RE = re.compile(r"^/documents/(?P<doc_id>[^/]+)/run$")
_COMPONENT_RE = re.compile(r"^/components/(?P<key>[^/]+)$")
_MODEL_RE = re.compile(r"^/models/(?P<key>embedding|vlm|ocr)(?P<test>/test)?$")
_COMPONENT_TEST_RE = re.compile(r"^/components/(?P<key>[^/]+)/test$")
_SERVICE_ACTION_RE = re.compile(r"^/services/(?P<name>[^/]+)/(?P<action>start|stop|restart)$")
_SERVICE_LOG_RE = re.compile(r"^/services/(?P<name>[^/]+)/log$")
_OUTPUT_RE = re.compile(r"^/outputs/(?P<target_id>[^/]+)$")
_OUTPUT_TEST_RE = re.compile(r"^/outputs/(?P<target_id>[^/]+)/test$")

MULTIPART_OVERHEAD_BYTES = 1024 * 1024
"""multipart 请求体的额外余量（boundary + 每段头部 + 普通字段）。

``CONSOLE_MAX_UPLOAD_BYTES`` 管的是**文件本身**的大小，而 multipart 的
``Content-Length`` 总是比文件大一点。不给余量就会把"刚好卡在上限"的合法上传误判成 413。
"""


def upload_auth_error(settings: ConsoleSettings, token: str | None) -> str | None:
    """``POST /upload`` 的鉴权判定；返回可读错误（``None`` = 放行）。

    三态，刻意做成"默认零影响、开了就必须严格"：

    * ``CONSOLE_REQUIRE_INTERNAL_TOKEN=false``（**默认**）→ 一律放行。现有前端
      （``console-ui/``）用的是不带令牌的原始字节流，不能被一脚踢死；
    * ``true`` → 必须带 ``X-Internal-Token``，且与 ``CONSOLE_STORAGE_TOKEN``
      （别名 ``STORAGE_INTERNAL_TOKEN`` / ``INTERNAL_IMAGE_UPLOAD_TOKEN``）一致；
    * ``true`` 但**没配令牌** → 也拒绝。否则"开关打开了、却没有任何保护"是最难发现的
      配置错误 —— 响亮失败比静默放行好。
    """
    if not settings.require_internal_token:
        return None
    expected = (settings.storage_token or "").strip()
    if not expected:
        return (
            "CONSOLE_REQUIRE_INTERNAL_TOKEN=true 但没有配置 CONSOLE_STORAGE_TOKEN"
            "（别名 STORAGE_INTERNAL_TOKEN / INTERNAL_IMAGE_UPLOAD_TOKEN），无法校验上传请求"
        )
    provided = (token or "").strip()
    if provided and provided == expected:
        return None
    if not provided:
        return "缺少 X-Internal-Token 请求头"
    return "X-Internal-Token 与 CONSOLE_STORAGE_TOKEN 不匹配"


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class Handler(BaseHTTPRequestHandler):
    server_version = f"console-service/{VERSION}"
    settings: ConsoleSettings = ConsoleSettings.from_env()

    # ----------------------------------------------------------------- #
    # 基础输出
    # ----------------------------------------------------------------- #
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        # 默认会往 stderr 打每一行请求；这里降噪，只保留我们自己 print 的
        return

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-File-Name, X-Kb-Code, X-Business-Domain-Code, X-Internal-Token",
        )

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, **payload: Any) -> None:
        self._send_json({"ok": True, **payload})

    def _fail(self, code: str, message: str, status: int = 400) -> None:
        self._send_json({"ok": False, "error": {"code": code, "message": message}}, status)

    # ----------------------------------------------------------------- #
    # 请求体
    # ----------------------------------------------------------------- #
    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        remaining = length
        chunks: list[bytes] = []
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_json(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError("bad_json", f"请求体不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise ApiError("bad_json", "请求体必须是 JSON 对象")
        return payload

    # ----------------------------------------------------------------- #
    # 路由
    # ----------------------------------------------------------------- #
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        try:
            handler = self._resolve(method, path)
            if handler is None:
                if method == "GET" and not path.startswith(
                    ("/health", "/config", "/components", "/models", "/documents", "/services", "/outputs", "/queue", "/upload")
                ):
                    self._serve_static(parsed.path)
                    return
                raise ApiError("not_found", f"没有这个接口：{method} {path}", 404)
            handler(path, query)
        except ApiError as exc:
            self._fail(exc.code, exc.message, exc.status)
        except BrokenPipeError:
            return
        except Exception as exc:  # noqa: BLE001
            detail = traceback.format_exc(limit=6)
            self._fail(
                "internal_error",
                f"{type(exc).__name__}: {exc}\n{detail}"[:2000],
                500,
            )

    def _resolve(self, method: str, path: str) -> Callable[[str, dict[str, Any]], None] | None:
        table: dict[tuple[str, str], Callable[[str, dict[str, Any]], None]] = {
            ("GET", "/health"): self._h_health,
            ("GET", "/config/catalog"): self._h_catalog,
            ("GET", "/config/values"): self._h_values,
            ("POST", "/config/values"): self._h_values,
            ("POST", "/config/reset"): self._h_reset,
            ("GET", "/config/preview"): self._h_preview,
            ("GET", "/config/metadata-fields"): self._h_metadata_fields,
            ("GET", "/dictionary"): self._h_dictionary,
            ("GET", "/components"): self._h_components,
            ("GET", "/models"): self._h_models,
            ("POST", "/components/test-all"): self._h_test_all,
            ("POST", "/upload"): self._h_upload,
            ("GET", "/documents"): self._h_documents,
            ("GET", "/services"): self._h_services,
            ("GET", "/outputs"): self._h_outputs,
            ("POST", "/outputs"): self._h_outputs,
            ("GET", "/queue/monitor"): self._h_queue_monitor,
        }
        if (method, path) in table:
            return table[(method, path)]
        if method == "POST" and _MODEL_RE.match(path):
            return self._h_model
        if method == "GET" and _DOC_RE.match(path):
            return self._h_document
        if method == "POST" and _DOC_RUN_RE.match(path):
            return self._h_run
        if method == "DELETE" and _DOC_RE.match(path):
            return self._h_delete_document
        if method == "POST" and _COMPONENT_TEST_RE.match(path):
            return self._h_component_test
        if method == "POST" and _COMPONENT_RE.match(path):
            return self._h_component_set
        if method == "POST" and _SERVICE_ACTION_RE.match(path):
            return self._h_service_action
        if method == "GET" and _SERVICE_LOG_RE.match(path):
            return self._h_service_log
        if method == "POST" and _OUTPUT_TEST_RE.match(path):
            return self._h_output_test
        if method == "POST" and _OUTPUT_RE.match(path):
            return self._h_output_update
        if method == "DELETE" and _OUTPUT_RE.match(path):
            return self._h_output_delete
        return None

    # ----------------------------------------------------------------- #
    # 健康
    # ----------------------------------------------------------------- #
    def _h_health(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(
            service="console-service",
            version=VERSION,
            pipeline=services_mod.list_services(self.settings),
        )

    def _h_services(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(services=services_mod.list_services(self.settings))

    def _h_service_action(self, path: str, _query: dict[str, Any]) -> None:
        match = _SERVICE_ACTION_RE.match(path)
        assert match is not None
        name, action = match.group("name"), match.group("action")
        fn = {
            "start": services_mod.start_service,
            "stop": services_mod.stop_service,
            "restart": services_mod.restart_service,
        }[action]
        result = fn(self.settings, name)
        # 启停后必须拿**最新**状态（缓存已由 services 层失效）
        current = services_mod.list_services(self.settings, fresh=True)
        if not result.get("ok"):
            error = result.get("error") or {"code": "failed", "message": "操作失败"}
            # 服务已停/端口占用之类不是接口错误，用 200 回，让前端按 result 展示
            code = str(error.get("code") or "failed")
            if code == "not_manageable":
                self._fail(code, str(error.get("message") or ""), 404)
                return
            self._send_json({"ok": False, "error": error, "services": current})
            return
        self._ok(action=action, name=name, result=result, services=current)

    def _h_service_log(self, path: str, query: dict[str, Any]) -> None:
        match = _SERVICE_LOG_RE.match(path)
        assert match is not None
        tail = int((query.get("tail") or ["200"])[0])
        result = services_mod.read_log(self.settings, match.group("name"), tail)
        if not result.get("ok"):
            error = result.get("error") or {}
            self._fail(str(error.get("code") or "no_log"), str(error.get("message") or ""), 404)
            return
        self._ok(**{k: v for k, v in result.items() if k != "ok"})

    # ----------------------------------------------------------------- #
    # 配置
    # ----------------------------------------------------------------- #
    def _h_catalog(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(**build_catalog())

    def _h_values(self, _path: str, _query: dict[str, Any]) -> None:
        if self.command == "GET":
            self._ok(**build_values_view())
            return
        payload = self._read_json()
        changes = payload.get("values")
        if not isinstance(changes, dict) or not changes:
            raise ApiError("bad_request", "需要 {\"values\": {变量名: 值或 null}}")
        # allow_unknown=true 时允许写入目录里没有的自定义配置项（Setting 页用）
        result = apply_changes(changes, allow_unknown=bool(payload.get("allow_unknown")))
        self._ok(**result)

    def _h_reset(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(**reset_overrides())

    def _h_preview(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(text=preview_text())

    def _h_metadata_fields(self, _path: str, _query: dict[str, Any]) -> None:
        """元数据字段白名单（只读，来自主服务源码常量）。"""
        from .config_catalog import metadata_fields

        result = metadata_fields()
        if not result.get("ok"):
            error = result.get("error") or {}
            # 读不到源码不是接口错误：用 200 + ok=false，让前端展示原因
            self._send_json(
                {
                    "ok": False,
                    "error": error,
                    "source": result.get("source"),
                    "fields": [],
                    "total": 0,
                    "required": [],
                }
            )
            return
        self._ok(**{k: v for k, v in result.items() if k != "ok"})

    def _h_dictionary(self, _path: str, _query: dict[str, Any]) -> None:
        """数据字典：契约模型（内省 pydantic）+ Milvus 集合（解析源码）+ 元数据字段。"""
        from .config_catalog import data_dictionary

        self._ok(**data_dictionary())

    # ----------------------------------------------------------------- #
    # 组件
    # ----------------------------------------------------------------- #
    def _h_components(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(components=components_mod.list_components())

    def _h_models(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(models=models_mod.list_models())

    def _h_model(self, path: str, _query: dict[str, Any]) -> None:
        match = _MODEL_RE.match(path)
        payload = self._read_json()
        values = payload.get('values', {})
        if not isinstance(values, dict):
            raise ApiError('bad_request', 'values 必须是对象')
        try:
            role = match.group('key')
            if match.group('test'):
                self._ok(result=models_mod.test_model(role, values))
            else:
                self._ok(model=models_mod.save_model(role, values),
                         restart_required=['embed', 'orchestrator'] if role == 'embedding' else ['parse'])
        except (ValueError, TypeError):
            # 校验错误不回显密钥，也不向统一异常处理器传递请求体。
            raise ApiError('invalid_model', '模型配置无效：请检查模式、协议、HTTP(S)地址、模型名、密钥和超时；向量维度须为 1024') from None

    def _h_component_set(self, path: str, _query: dict[str, Any]) -> None:
        match = _COMPONENT_RE.match(path)
        assert match is not None
        key = match.group("key")
        if key not in components_mod.BY_KEY:
            raise ApiError("not_found", f"没有这个组件：{key}", 404)
        payload = self._read_json()
        values = payload.get("values")
        if not isinstance(values, dict):
            raise ApiError("bad_request", "需要 {\"values\": {...}}")
        saved = components_mod.set_values(key, values)
        self._ok(key=key, values=saved)

    def _h_component_test(self, path: str, _query: dict[str, Any]) -> None:
        match = _COMPONENT_TEST_RE.match(path)
        assert match is not None
        key = match.group("key")
        if key not in components_mod.BY_KEY:
            raise ApiError("not_found", f"没有这个组件：{key}", 404)
        payload = self._read_json()
        values = payload.get("values") if isinstance(payload.get("values"), dict) else None
        result = components_mod.test_component(key, values)
        self._ok(key=key, result=result)

    def _h_test_all(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(results=components_mod.test_all())

    # ----------------------------------------------------------------- #
    # 解析输出目标
    # ----------------------------------------------------------------- #
    def _h_outputs(self, _path: str, _query: dict[str, Any]) -> None:
        if self.command == "GET":
            self._ok(connectors=output_targets_mod.connector_catalog(), targets=output_targets_mod.list_targets())
            return
        payload = self._read_json()
        values = payload.get("values")
        if not isinstance(values, dict):
            raise ApiError("bad_request", "需要 {\"values\": {...}}")
        try:
            target = output_targets_mod.create_target(values)
        except ValueError as exc:
            raise ApiError("invalid_output", str(exc)) from None
        self._ok(target=target)

    def _h_output_update(self, path: str, _query: dict[str, Any]) -> None:
        match = _OUTPUT_RE.match(path)
        assert match is not None
        payload = self._read_json()
        values = payload.get("values")
        if not isinstance(values, dict):
            raise ApiError("bad_request", "需要 {\"values\": {...}}")
        try:
            target = output_targets_mod.update_target(match.group("target_id"), values)
        except ValueError as exc:
            raise ApiError("invalid_output", str(exc)) from None
        if target is None:
            raise ApiError("not_found", "输出目标不存在", 404)
        self._ok(target=target)

    def _h_output_delete(self, path: str, _query: dict[str, Any]) -> None:
        match = _OUTPUT_RE.match(path)
        assert match is not None
        if not output_targets_mod.delete_target(match.group("target_id")):
            raise ApiError("not_found", "输出目标不存在", 404)
        self._ok(deleted=True)

    def _h_output_test(self, path: str, _query: dict[str, Any]) -> None:
        match = _OUTPUT_TEST_RE.match(path)
        assert match is not None
        payload = self._read_json()
        values = payload.get("values") if isinstance(payload.get("values"), dict) else None
        try:
            result = output_targets_mod.test_target(match.group("target_id"), values)
        except ValueError as exc:
            raise ApiError("invalid_output", str(exc)) from None
        if result is None:
            raise ApiError("not_found", "输出目标不存在", 404)
        self._ok(result=result)

    def _h_queue_monitor(self, _path: str, _query: dict[str, Any]) -> None:
        result = queue_monitor_mod.monitor()
        self._send_json(result)

    # ----------------------------------------------------------------- #
    # 上传与文档
    # ----------------------------------------------------------------- #
    def _h_upload(self, _path: str, _query: dict[str, Any]) -> None:
        """``POST /upload``：**两种请求体都接受**，落到同一套存储 + 元数据。

        1. **multipart/form-data**（新，与解析器同一样式）：字段 ``file``（必填），
           可选 ``document_id`` / ``kb_code`` / ``business_domain_code`` /
           ``source_type``。**先试这一种**；
        2. **原始字节流 + ``X-File-Name``**（旧，``console-ui/`` 现在用的就是它）：
           必须继续支持，前端一个字都不用改。

        两种最终都调 ``save_upload()`` —— 所以本地副本、storage-service 落点、
        ``meta.json`` 字段、响应形状完全一致（同一套存储 + 元数据）。
        """
        settings = self.settings
        denied = upload_auth_error(settings, self.headers.get("X-Internal-Token"))
        if denied:
            self._fail("unauthorized", denied, 401)
            return

        content_type = self.headers.get("Content-Type") or ""
        multipart = is_multipart(content_type)
        # 先看声明的长度：超限直接 413，不必先把几十 MB 读进内存再拒绝。
        declared = self._declared_length()
        limit = int(settings.max_upload_bytes)
        if declared is not None and declared > limit + (
            MULTIPART_OVERHEAD_BYTES if multipart else 0
        ):
            self._fail(
                "too_large",
                f"请求体 {declared} 字节超过上限 {limit} 字节（CONSOLE_MAX_UPLOAD_BYTES）",
                413,
            )
            return

        body = self._read_body()
        if not body:
            raise ApiError("empty_file", "上传内容为空")

        if multipart:
            name, data, extra = self._parse_multipart_upload(content_type, body)
        else:
            raw_name = self.headers.get("X-File-Name") or ""
            name = urllib.parse.unquote(raw_name).strip() or "unnamed"
            data = body
            extra = {
                "kb_code": (self.headers.get("X-Kb-Code") or "").strip(),
                "business_domain_code": (
                    self.headers.get("X-Business-Domain-Code") or ""
                ).strip(),
                "document_id": "",
                "source_type": "",
            }

        if not data:
            raise ApiError("empty_file", "上传内容为空")
        if len(data) > limit:
            self._fail(
                "too_large",
                f"文件 {len(data)} 字节超过上限 {limit} 字节（CONSOLE_MAX_UPLOAD_BYTES）",
                413,
            )
            return

        document = save_upload(
            name,
            data,
            kb_code=extra["kb_code"],
            business_domain_code=extra["business_domain_code"],
            document_id=extra["document_id"],
            source_type=extra["source_type"],
            settings=settings,
        )
        warnings = list(document.get("warnings") or [])
        self._ok(
            # 对外形状仍是 {ok, document}：document 里**新增** storage 与 warnings，
            # 老字段一个没少（前端依赖）。
            document={k: v for k, v in document.items() if k != "runs"},
            warnings=warnings,
        )

    def _declared_length(self) -> int | None:
        try:
            return int(self.headers.get("Content-Length") or 0) or None
        except ValueError:
            return None

    def _parse_multipart_upload(
        self, content_type: str, body: bytes
    ) -> tuple[str, bytes, dict[str, str]]:
        """解析 multipart 上传体 → ``(文件名, 文件字节, 其余字段)``。"""
        try:
            fields = parse_multipart(content_type, body)
        except MultipartError as exc:
            raise ApiError("invalid_multipart", str(exc)) from exc

        file_part: MultipartPart | None = fields.get("file")
        if file_part is None or not file_part.data:
            raise ApiError(
                "empty_file", "multipart 请求体里缺少 file 字段（或 file 内容为空）"
            )

        def field(name: str) -> str:
            part = fields.get(name)
            if part is None:
                return ""
            return part.data.decode("utf-8", errors="replace").strip()

        return (
            (file_part.filename or "").strip() or "unnamed",
            file_part.data,
            {
                "kb_code": field("kb_code") or field("kb_code_code"),
                "business_domain_code": field("business_domain_code"),
                "document_id": field("document_id"),
                "source_type": field("source_type"),
            },
        )

    def _h_documents(self, _path: str, _query: dict[str, Any]) -> None:
        self._ok(documents=list_documents())

    def _h_document(self, path: str, _query: dict[str, Any]) -> None:
        match = _DOC_RE.match(path)
        assert match is not None
        doc_id = match.group("doc_id")
        meta = load_meta(doc_id)
        if meta is None:
            raise ApiError("not_found", f"文档不存在：{doc_id}", 404)
        run = latest_run(doc_id)
        self._ok(
            document={
                **{k: v for k, v in meta.items() if k != "runs"},
                "storage": storage_state(meta),
                "warnings": list(meta.get("warnings") or []),
            },
            run=run,
        )

    def _h_run(self, path: str, _query: dict[str, Any]) -> None:
        match = _DOC_RUN_RE.match(path)
        assert match is not None
        doc_id = match.group("doc_id")
        meta = load_meta(doc_id)
        if meta is None:
            raise ApiError("not_found", f"文档不存在：{doc_id}", 404)
        payload = self._read_json()
        run = run_pipeline(self.settings, doc_id, payload)
        self._ok(
            document={
                **{k: v for k, v in meta.items() if k != "runs"},
                "storage": storage_state(meta),
                "warnings": list(meta.get("warnings") or []),
            },
            run=run,
        )

    def _h_delete_document(self, path: str, _query: dict[str, Any]) -> None:
        match = _DOC_RE.match(path)
        assert match is not None
        # 顺带删掉 storage-service 里的对象（幂等，"已不存在"算成功）。
        if not delete_document(match.group("doc_id"), settings=self.settings):
            raise ApiError("not_found", f"文档不存在：{match.group('doc_id')}", 404)
        self._ok(deleted=match.group("doc_id"))

    # ----------------------------------------------------------------- #
    # 静态兜底
    # ----------------------------------------------------------------- #
    def _serve_static(self, raw_path: str) -> None:
        relative = raw_path.lstrip("/") or "index.html"
        # 防目录穿越
        target = (Path(STATIC_DIR) / relative).resolve()
        try:
            target.relative_to(Path(STATIC_DIR).resolve())
        except ValueError:
            raise ApiError("forbidden", "非法路径", 403) from None
        if not target.is_file():
            raise ApiError("not_found", f"没有这个资源：{raw_path}", 404)
        body = target.read_bytes()
        self._send_bytes(body, _MIME.get(target.suffix.lower(), "application/octet-stream"))


def serve(settings: ConsoleSettings | None = None) -> None:
    cfg = settings or ConsoleSettings.from_env()
    cfg.ensure_dirs()
    Handler.settings = cfg
    from .settings import OVERRIDES_FILE, PROJECT_ROOT

    server = ThreadingHTTPServer((cfg.host, cfg.port), Handler)
    print(f"[console] listening on http://{cfg.host}:{cfg.port}", flush=True)
    print(f"[console] 项目根  : {PROJECT_ROOT}", flush=True)
    print(f"[console] 覆盖文件: {OVERRIDES_FILE}", flush=True)
    print(f"[console] 受管服务: {sorted(cfg.managed_services)}", flush=True)
    print(
        f"[console] 对象存储: "
        + (
            f"{cfg.storage_url}{cfg.storage_upload_path}（purpose=document）"
            if cfg.storage_enabled
            else "已关闭（CONSOLE_STORAGE_ENABLED=false，只落本地副本）"
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        services_mod.stop_all()


def main() -> int:
    import argparse
    import dataclasses

    parser = argparse.ArgumentParser(description="摄入链路控制台后端")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()

    base = ConsoleSettings.from_env()
    # 用 dataclasses.replace 而不是**重新构造**：手写构造会静默丢掉新增的字段
    # （storage_* 那几个就是这么差点被丢掉的），replace 只覆盖显式指定的项。
    settings = dataclasses.replace(
        base,
        host=args.host or base.host,
        port=args.port or base.port,
    )
    serve(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
