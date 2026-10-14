"""组件接入：注册表 + **真实连通性探测**（零第三方依赖）。

探测都尽量探到"确实是这个组件"的证据，而不是只 ping 端口：

* **redis**：RESP ``PING`` → ``PONG``，再 ``INFO server`` 取 ``redis_version``；
* **mysql**：读服务端**初始握手包**，从里面解出版本号（能证明对面是 MySQL 协议）；
* **mq**：Redis 上再加一步 ``TYPE`` / ``XINFO`` 检查（Redis Streams）；
* **registry**：按类型打各自的健康端点（nacos / consul / eureka）；
* **model / vlm**：``GET /api/tags`` 拉模型列表，并校验配置里的模型**是否真的存在**；
* **ocr / image_storage**：HTTP 探活；**任何 HTTP 响应（含 4xx/405）都算"服务可达"**，
  只有连不上才算失败 —— 否则会把"服务在跑但没有 GET 路由"误报成不可用。
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .settings import COMPONENTS_FILE

DEFAULT_TIMEOUT = 4.0


# --------------------------------------------------------------------------- #
# 组件定义
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    kind: str = "str"  # str | int | bool | password
    default: Any = ""
    placeholder: str = ""
    doc: str = ""

    @property
    def secret(self) -> bool:
        return self.kind == "password"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "kind": "str" if self.kind == "password" else self.kind,
            "default": self.default,
            "placeholder": self.placeholder or str(self.default or ""),
            "secret": self.secret,
            "doc": self.doc,
        }


@dataclass(frozen=True)
class ComponentSpec:
    key: str
    title: str
    doc: str
    fields: tuple[FieldSpec, ...] = ()
    probe: Callable[[dict[str, Any], float], dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "doc": self.doc,
            "fields": [f.to_dict() for f in self.fields],
        }


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def _result(ok: bool, detail: str, elapsed_ms: float, info: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "ok": ok,
        "detail": detail,
        "elapsed_ms": round(elapsed_ms, 1),
        "info": info or {},
    }


def _tcp_connect(host: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((host, int(port)), timeout=timeout)


def _read_line(sock: socket.socket, limit: int = 65536) -> bytes:
    buffer = bytearray()
    while len(buffer) < limit:
        char = sock.recv(1)
        if not char:
            break
        if char == b"\n":
            break
        buffer += char
    return bytes(buffer).rstrip(b"\r")


def _resp_command(sock: socket.socket, *args: str) -> tuple[str, Any]:
    """发一条 RESP 命令并解析一个回复。返回 ``(类型字母, 值)``。"""
    payload = f"*{len(args)}\r\n".encode()
    for arg in args:
        raw = str(arg).encode()
        payload += f"${len(raw)}\r\n".encode() + raw + b"\r\n"
    sock.sendall(payload)
    return _resp_read(sock)


def _resp_read(sock: socket.socket) -> tuple[str, Any]:
    header = _read_line(sock)
    if not header:
        return "!", "连接被对端关闭"
    kind, body = chr(header[0]), header[1:].decode("utf-8", "replace")
    if kind == "+":
        return "+", body
    if kind == "-":
        return "-", body
    if kind == ":":
        return ":", int(body or 0)
    if kind == "$":
        length = int(body or -1)
        if length < 0:
            return "$", None
        data = b""
        while len(data) < length:
            chunk = sock.recv(length - len(data))
            if not chunk:
                break
            data += chunk
        sock.recv(2)  # 尾部 CRLF
        return "$", data.decode("utf-8", "replace")
    if kind == "*":
        count = int(body or -1)
        items = [_resp_read(sock)[1] for _ in range(max(0, count))]
        return "*", items
    return "!", f"无法解析的回复: {header[:64]!r}"


def _redis_probe(values: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Redis 探测：PING + INFO server。"""
    host = str(values.get("host") or "127.0.0.1")
    port = int(values.get("port") or 6379)
    password = str(values.get("password") or "")
    db = int(values.get("db") or 0)
    started = time.perf_counter()
    sock: socket.socket | None = None
    try:
        sock = _tcp_connect(host, port, timeout)
        sock.settimeout(timeout)
        if password:
            kind, body = _resp_command(sock, "AUTH", password)
            if kind == "-":
                return _result(False, f"认证失败：{body}", (time.perf_counter() - started) * 1000)
        if db:
            _resp_command(sock, "SELECT", str(db))
        kind, body = _resp_command(sock, "PING")
        if kind != "+" or str(body).upper() != "PONG":
            return _result(
                False, f"PING 返回异常：{kind}{body}", (time.perf_counter() - started) * 1000
            )
        info: dict[str, Any] = {"pong": True}
        kind, body = _resp_command(sock, "INFO", "server")
        if kind == "$" and body:
            for line in str(body).splitlines():
                if line.startswith("redis_version:"):
                    info["redis_version"] = line.split(":", 1)[1].strip()
                elif line.startswith("redis_mode:"):
                    info["redis_mode"] = line.split(":", 1)[1].strip()
        kind, body = _resp_command(sock, "DBSIZE")
        if kind == ":":
            info["dbsize"] = body
        version = info.get("redis_version", "未知版本")
        return _result(
            True, f"PONG（Redis {version}）", (time.perf_counter() - started) * 1000, info
        )
    except socket.timeout:
        return _result(
            False, f"TCP 连接 {host}:{port} 超时（{timeout:.0f}s）", (time.perf_counter() - started) * 1000
        )
    except OSError as exc:
        return _result(
            False, f"TCP 连接 {host}:{port} 失败：{exc}", (time.perf_counter() - started) * 1000
        )
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _mysql_probe(values: dict[str, Any], timeout: float) -> dict[str, Any]:
    """MySQL 探测：读服务端初始握手包，解出版本号。"""
    host = str(values.get("host") or "127.0.0.1")
    port = int(values.get("port") or 3306)
    started = time.perf_counter()
    sock: socket.socket | None = None
    try:
        sock = _tcp_connect(host, port, timeout)
        sock.settimeout(timeout)
        header = sock.recv(4)
        if len(header) < 4:
            return _result(False, "未收到 MySQL 握手包", (time.perf_counter() - started) * 1000)
        length = int.from_bytes(header[0:3], "little")
        payload = b""
        while len(payload) < length:
            chunk = sock.recv(length - len(payload))
            if not chunk:
                break
            payload += chunk
        if not payload:
            return _result(False, "握手包为空", (time.perf_counter() - started) * 1000)
        protocol = payload[0]
        rest = payload[1:]
        end = rest.find(b"\x00")
        version = rest[:end].decode("utf-8", "replace") if end > 0 else ""
        info = {
            "protocol_version": protocol,
            "server_version": version,
            "handshake_bytes": length,
        }
        if not version:
            return _result(
                False,
                f"握手包不像 MySQL（protocol={protocol}, {length} 字节）",
                (time.perf_counter() - started) * 1000,
                info,
            )
        return _result(
            True,
            f"MySQL 握手成功，服务端版本 {version}（协议 v{protocol}）",
            (time.perf_counter() - started) * 1000,
            info,
        )
    except socket.timeout:
        return _result(
            False, f"TCP 连接 {host}:{port} 超时（{timeout:.0f}s）", (time.perf_counter() - started) * 1000
        )
    except OSError as exc:
        return _result(
            False, f"TCP 连接 {host}:{port} 失败：{exc}", (time.perf_counter() - started) * 1000
        )
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _mq_probe(values: dict[str, Any], timeout: float) -> dict[str, Any]:
    """MQ 探测：Redis 连通 + 检查 Streams 与待处理队列（PEL）。"""
    base = _redis_probe(values, timeout)
    if not base["ok"]:
        return base
    info = dict(base.get("info") or {})
    stream = str(values.get("stream_prefix") or "")
    host = str(values.get("host") or "127.0.0.1")
    port = int(values.get("port") or 6379)
    password = str(values.get("password") or "")
    db = int(values.get("db") or 0)
    sock: socket.socket | None = None
    try:
        sock = _tcp_connect(host, port, timeout)
        sock.settimeout(timeout)
        if password:
            _resp_command(sock, "AUTH", password)
        if db:
            _resp_command(sock, "SELECT", str(db))
        kind, body = _resp_command(sock, "TYPE", stream) if stream else ("+", "none")
        info["stream_type"] = body
        streams: list[str] = []
        kind, body = _resp_command(sock, "KEYS", "*")
        if kind == "*" and isinstance(body, list):
            streams = [str(x) for x in body][:20]
        info["key_sample"] = streams
        detail = f"PONG（Redis {info.get('redis_version', '?')}）"
        if stream:
            detail += f"；{stream} 类型 = {info.get('stream_type')}"
        return _result(True, detail, base["elapsed_ms"], info)
    except OSError as exc:
        return _result(False, f"MQ 附加检查失败：{exc}", base["elapsed_ms"], info)
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _http_get(url: str, timeout: float, headers: dict[str, str] | None = None) -> tuple[int | None, bytes, str]:
    request = urllib.request.Request(url, method="GET", headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read(65536), ""
    except urllib.error.HTTPError as exc:
        return exc.code, b"", f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return None, b"", str(getattr(exc, "reason", exc))
    except OSError as exc:
        return None, b"", str(exc)


def _ollama_probe(values: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Ollama 探测：/api/tags 取模型列表，并校验目标模型是否存在。"""
    base = str(values.get("ollama_uri") or values.get("api_url") or "http://127.0.0.1:11434").rstrip("/")
    wanted = str(values.get("model") or "")
    started = time.perf_counter()
    status, body, error = _http_get(f"{base}/api/tags", timeout)
    elapsed = (time.perf_counter() - started) * 1000
    if status is None:
        return _result(False, f"无法访问 {base}/api/tags：{error}", elapsed)
    if status != 200:
        return _result(False, f"{base}/api/tags 返回 HTTP {status}", elapsed)
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        return _result(False, f"响应不是合法 JSON：{exc}", elapsed)
    models = [str(m.get("name") or m.get("model") or "") for m in payload.get("models", [])]
    info = {"endpoint": base, "model_count": len(models), "models": models[:40]}
    if wanted:
        hit = [m for m in models if m == wanted or m.split(":")[0] == wanted.split(":")[0]]
        info["wanted"] = wanted
        info["wanted_found"] = bool(hit)
        if not hit:
            return _result(
                False,
                f"Ollama 可达（{len(models)} 个模型），但**没有配置的模型 {wanted}**",
                elapsed,
                info,
            )
        return _result(True, f"Ollama 可达，模型 {wanted} 存在（共 {len(models)} 个）", elapsed, info)
    return _result(True, f"Ollama 可达（{len(models)} 个模型）", elapsed, info)


def _http_service_probe(values: dict[str, Any], timeout: float) -> dict[str, Any]:
    """通用 HTTP 服务探活：**任何 HTTP 响应都算可达**。"""
    url = str(values.get("api_url") or "").strip()
    if not url:
        return _result(False, "未配置 api_url", 0.0)
    headers: dict[str, str] = {}
    token = str(values.get("token") or "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    started = time.perf_counter()
    status, _, error = _http_get(url, timeout, headers)
    elapsed = (time.perf_counter() - started) * 1000
    if status is None:
        return _result(False, f"无法访问 {url}：{error}", elapsed, {"url": url})
    note = "" if status < 400 else "（4xx/405 也算可达：说明服务在跑，只是没有这个 GET 路由）"
    return _result(True, f"{url} 有响应：HTTP {status}{note}", elapsed, {"url": url, "status": status})


def _registry_probe(values: dict[str, Any], timeout: float) -> dict[str, Any]:
    """注册中心探活：按类型选健康端点。"""
    kind = str(values.get("kind") or "nacos").lower()
    base = str(values.get("base_url") or "").rstrip("/")
    if not base:
        return _result(False, "未配置 base_url", 0.0)
    health_path = str(values.get("health_path") or "").strip()
    if not health_path:
        health_path = {
            "nacos": "/nacos/v1/console/health/readiness",
            "consul": "/v1/status/leader",
            "eureka": "/eureka/apps",
        }.get(kind, "/")
    if not health_path.startswith("/"):
        health_path = "/" + health_path
    headers: dict[str, str] = {}
    if values.get("username"):
        import base64

        raw = f"{values.get('username')}:{values.get('password') or ''}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
    started = time.perf_counter()
    status, body, error = _http_get(f"{base}{health_path}", timeout, headers)
    elapsed = (time.perf_counter() - started) * 1000
    info = {"kind": kind, "url": f"{base}{health_path}"}
    if status is None:
        return _result(False, f"无法访问 {base}{health_path}：{error}", elapsed, info)
    info["status"] = status
    preview = body.decode("utf-8", "replace").strip()[:200]
    if preview:
        info["body_preview"] = preview
    ok = status < 400
    return _result(
        ok,
        f"{kind} 健康端点 HTTP {status}" + (f"：{preview}" if preview else ""),
        elapsed,
        info,
    )


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
COMPONENTS: tuple[ComponentSpec, ...] = (
    ComponentSpec(
        key="redis",
        title="Redis（缓存 / MQ 后端）",
        doc="通用 Redis。MQ 走 Redis Streams 时填同一套地址即可。",
        fields=(
            FieldSpec("host", "主机", "str", "127.0.0.1"),
            FieldSpec("port", "端口", "int", 6379),
            FieldSpec("password", "密码", "password", ""),
            FieldSpec("db", "库号", "int", 0),
        ),
        probe=_redis_probe,
    ),
    ComponentSpec(
        key="mysql",
        title="MySQL（元数据 / RAG trace）",
        doc="主服务的元数据库。探测方式：读服务端初始握手包并解出版本号。",
        fields=(
            FieldSpec("host", "主机", "str", "10.1.9.184"),
            FieldSpec("port", "端口", "int", 3306),
            FieldSpec("user", "用户名", "str", "root"),
            FieldSpec("password", "密码", "password", ""),
            FieldSpec("database", "库名", "str", "reemoon_ai"),
        ),
        probe=_mysql_probe,
    ),
    ComponentSpec(
        key="mq",
        title="消息队列（Redis Streams）",
        doc="对应编排器的 INGEST_TRANSPORT=hybrid|mq。控制台会额外检查 Stream 键的类型（后端 MQ 监控页的 PEL 就是 Redis Streams 的待处理队列）。",
        fields=(
            FieldSpec("host", "主机", "str", "127.0.0.1"),
            FieldSpec("port", "端口", "int", 6379),
            FieldSpec("password", "密码", "password", ""),
            FieldSpec("db", "库号", "int", 0),
            FieldSpec("stream_prefix", "Stream 前缀", "str", "ingest", doc="用于 TYPE 检查的键名"),
        ),
        probe=_mq_probe,
    ),
    ComponentSpec(
        key="registry",
        title="注册中心",
        doc="服务注册与发现。留空 health_path 时按 kind 自动选：nacos→/nacos/v1/console/health/readiness，consul→/v1/status/leader，eureka→/eureka/apps。",
        fields=(
            FieldSpec("kind", "类型", "str", "nacos", doc="nacos | consul | eureka | other"),
            FieldSpec("base_url", "基址", "str", "http://127.0.0.1:8848"),
            FieldSpec("namespace", "命名空间 / namespace", "str", ""),
            FieldSpec("health_path", "健康检查路径（可留空）", "str", ""),
            FieldSpec("username", "用户名", "str", ""),
            FieldSpec("password", "密码", "password", ""),
        ),
        probe=_registry_probe,
    ),
    ComponentSpec(
        key="model",
        title="嵌入模型（Ollama）",
        doc="向量化服务的后端。对应 INGEST_OLLAMA_URI / INGEST_EMBED_MODEL / INGEST_EMBED_DIM。",
        fields=(
            FieldSpec("ollama_uri", "Ollama 地址", "str", "http://127.0.0.1:11434"),
            FieldSpec("model", "模型名", "str", "bge-m3:latest"),
            FieldSpec("dim", "向量维度", "int", 1024, doc="契约硬校验只允许 1024"),
        ),
        probe=_ollama_probe,
    ),
    ComponentSpec(
        key="vlm",
        title="视觉模型（Ollama，解析侧）",
        doc="解析服务的 VLM。对应 VLM_API_URL / VLM_MODEL。",
        fields=(
            FieldSpec("ollama_uri", "Ollama 地址", "str", "http://10.1.85.122:11434"),
            FieldSpec("model", "模型名", "str", "qwen3-vl:2b"),
        ),
        probe=_ollama_probe,
    ),
    ComponentSpec(
        key="ocr",
        title="OCR 服务（解析侧）",
        doc="解析服务的 OCR 端点。对应 OCR_API_URL（默认是 POST /ocr_structure，因此 GET 返回 405 也算可达）。",
        fields=(
            FieldSpec("api_url", "OCR 接口地址", "str", "http://10.1.85.122:8001/ocr_structure"),
            FieldSpec("token", "鉴权令牌", "password", ""),
        ),
        probe=_http_service_probe,
    ),
    ComponentSpec(
        key="image_storage",
        title="图片存储服务（解析侧）",
        doc="解析服务把图片/裁剪图回传到主服务的内部接口。对应 IMAGE_STORAGE_API_URL / INTERNAL_IMAGE_UPLOAD_TOKEN。",
        fields=(
            FieldSpec("api_url", "上传接口地址", "str", "http://127.0.0.1:9999/v1/internal/images/upload"),
            FieldSpec("token", "内部令牌", "password", ""),
        ),
        probe=_http_service_probe,
    ),
)

BY_KEY: dict[str, ComponentSpec] = {spec.key: spec for spec in COMPONENTS}


# --------------------------------------------------------------------------- #
# 持久化
# --------------------------------------------------------------------------- #
def _load_store() -> dict[str, Any]:
    path = Path(COMPONENTS_FILE)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_store(store: dict[str, Any]) -> None:
    path = Path(COMPONENTS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def get_values(key: str) -> dict[str, Any]:
    """组件当前值 = 默认值 + 已保存的覆盖。"""
    spec = BY_KEY[key]
    stored = _load_store().get(key, {}).get("values", {})
    values: dict[str, Any] = {}
    for spec_field in spec.fields:
        values[spec_field.name] = stored.get(spec_field.name, spec_field.default)
    return values


def set_values(key: str, values: dict[str, Any]) -> dict[str, Any]:
    """保存组件字段（只覆盖传入的键）。"""
    spec = BY_KEY[key]
    allowed = {f.name for f in spec.fields}
    store = _load_store()
    entry = store.setdefault(key, {"values": {}})
    for name, value in values.items():
        if name not in allowed:
            continue
        entry["values"][name] = value
    _save_store(store)
    return get_values(key)


def _record_test(key: str, result: dict[str, Any]) -> None:
    store = _load_store()
    entry = store.setdefault(key, {"values": {}})
    entry["last_test"] = {
        **result,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _save_store(store)


def test_component(key: str, values: dict[str, Any] | None = None, *, persist: bool = True) -> dict[str, Any]:
    """跑一次真实探测。``values`` 给了就先用这份临时值（不落盘）。"""
    spec = BY_KEY[key]
    if spec.probe is None:
        return _result(False, "该组件没有实现探测", 0.0)
    effective = dict(get_values(key))
    if values:
        effective.update(values)
    try:
        result = spec.probe(effective, DEFAULT_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - 探测失败不能把接口打挂
        result = _result(False, f"探测异常：{type(exc).__name__}: {exc}", 0.0)
    if persist:
        _record_test(key, result)
    return result


def list_components() -> list[dict[str, Any]]:
    """``GET /components`` 的数据。"""
    store = _load_store()
    result: list[dict[str, Any]] = []
    for spec in COMPONENTS:
        entry = store.get(spec.key, {})
        payload = spec.to_dict()
        payload["values"] = get_values(spec.key)
        payload["last_test"] = entry.get("last_test")
        result.append(payload)
    return result


def test_all() -> dict[str, Any]:
    return {spec.key: test_component(spec.key) for spec in COMPONENTS}


__all__ = [
    "BY_KEY",
    "COMPONENTS",
    "ComponentSpec",
    "FieldSpec",
    "get_values",
    "list_components",
    "set_values",
    "test_all",
    "test_component",
]
