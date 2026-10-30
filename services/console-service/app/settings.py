"""console-service 配置：控制台自身的运行参数（不参与摄入链路）。

设计原则：**控制台不改任何服务的代码**，它只是
  * 读各服务源码里的配置项 → 渲染成前端开关；
  * 把覆盖值写进自己的 ``.console/overrides.env``；
  * 需要时**重启**受管服务，让进程重新读环境变量。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

# services/console-service/app/settings.py -> 项目根
PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONSOLE_DIR = PROJECT_ROOT / ".console"
OVERRIDES_FILE = CONSOLE_DIR / "overrides.env"
UPLOAD_DIR = CONSOLE_DIR / "uploads"
RUNS_DIR = CONSOLE_DIR / "runs"
COMPONENTS_FILE = CONSOLE_DIR / "components.json"
LOGS_DIR = CONSOLE_DIR / "logs"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_first(names: tuple[str, ...], default: str = "") -> str:
    """第一个**非空白**的名字胜出（兼容别名的通用形态）。

    空字符串按"未设置"处理：``STORAGE_INTERNAL_TOKEN=`` 这种留空的写法不会把
    ``CONSOLE_STORAGE_TOKEN`` 变成空串，而是继续回落到下一个别名。
    """
    for name in names:
        raw = os.getenv(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return default


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


_TRUTHY = frozenset({"1", "true", "yes", "y", "t", "on"})
_FALSY = frozenset({"0", "false", "no", "n", "f", "off"})


def _env_bool(names: tuple[str, ...], default: bool) -> bool:
    raw = _env_first(names, "").lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def _env_float(names: tuple[str, ...], default: float) -> float:
    raw = _env_first(names, "")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _default_python() -> str:
    """受管服务用哪个解释器跑。

    优先 ``D:\\CompilePackage\\conda\\python.exe``（本机已验证可用且自带 pydantic/httpx），
    否则回退当前解释器。
    """
    candidate = Path(r"D:\CompilePackage\conda\python.exe")
    if candidate.is_file():
        return str(candidate)
    return sys.executable


@dataclass(frozen=True)
class ConsoleSettings:
    host: str = "127.0.0.1"
    port: int = 10010
    # 上传上限（字节）。默认 64 MB。
    max_upload_bytes: int = 64 * 1024 * 1024
    # 单次响应里回传的正文字符数上限（避免超大文档把浏览器拖死）；
    # 超过则截断并置 ``truncated: true``，前端应提示"正文已截断显示"。
    preview_chars: int = 4000
    python: str = field(default_factory=_default_python)
    # 是否把上传的文件也存进 storage-service（关掉就只落本地副本）。
    storage_enabled: bool = True
    # storage-service 基址（默认与它的 STORAGE_PORT=10020 对齐）。
    storage_url: str = "http://127.0.0.1:10020"
    # 调 storage-service 用的内部令牌（别名 STORAGE_INTERNAL_TOKEN / INTERNAL_IMAGE_UPLOAD_TOKEN；
    # 必须与 storage-service 的 STORAGE_INTERNAL_TOKEN 一致，否则 401）。
    storage_token: str = ""
    # 是否**要求**上传请求带匹配的 X-Internal-Token（默认 false：不破坏现有前端）。
    require_internal_token: bool = False
    # storage-service 的三条路由（默认与它的默认路由一致）。
    storage_upload_path: str = "/v1/internal/images/upload"
    storage_download_path: str = "/v1/internal/objects/download"
    storage_delete_path: str = "/v1/internal/images/delete"
    # 调 storage-service 的超时（秒）。
    storage_timeout_s: float = 30.0
    # 受管服务（本控制台可启停）—— 用 scripts/serve_stage.py 起真实 domain 实现
    managed_services: dict[str, dict[str, object]] = field(
        default_factory=lambda: {
            "filter": {"stage": "filter", "port": 10002},
            "chunk": {"stage": "chunk", "port": 10003},
            "embed": {"stage": "embed", "port": 10004},
        }
    )
    # 外部服务（只能探活）
    external_services: dict[str, dict[str, object]] = field(
        default_factory=lambda: {
            "parse": {"port": 9998, "note": "既有解析服务（需 OCR/VLM/Milvus），本机通常不可用"},
        }
    )
    request_timeout: float = 600.0

    @classmethod
    def from_env(cls) -> "ConsoleSettings":
        return cls(
            host=_env("CONSOLE_HOST", "127.0.0.1"),
            port=_env_int("CONSOLE_PORT", 10010),
            max_upload_bytes=_env_int("CONSOLE_MAX_UPLOAD_BYTES", 64 * 1024 * 1024),
            preview_chars=_env_int("CONSOLE_PREVIEW_CHARS", 4000),
            python=_env("CONSOLE_PYTHON") or _default_python(),
            storage_enabled=_env_bool(("CONSOLE_STORAGE_ENABLED",), True),
            storage_url=_env("CONSOLE_STORAGE_URL", "http://127.0.0.1:10020"),
            storage_token=_env_first(
                (
                    "CONSOLE_STORAGE_TOKEN",
                    "STORAGE_INTERNAL_TOKEN",
                    "INTERNAL_IMAGE_UPLOAD_TOKEN",
                )
            ),
            require_internal_token=_env_bool(
                ("CONSOLE_REQUIRE_INTERNAL_TOKEN",), False
            ),
            storage_upload_path=_env(
                "CONSOLE_STORAGE_UPLOAD_PATH", "/v1/internal/images/upload"
            ),
            storage_download_path=_env(
                "CONSOLE_STORAGE_DOWNLOAD_PATH", "/v1/internal/objects/download"
            ),
            storage_delete_path=_env(
                "CONSOLE_STORAGE_DELETE_PATH", "/v1/internal/images/delete"
            ),
            storage_timeout_s=_env_float(("CONSOLE_STORAGE_TIMEOUT_S",), 30.0),
        )

    # ---- 派生路径 ----
    def url_for(self, name: str) -> str:
        if name in self.managed_services:
            return f"http://127.0.0.1:{self.managed_services[name]['port']}"
        if name in self.external_services:
            return f"http://127.0.0.1:{self.external_services[name]['port']}"
        raise KeyError(name)

    def storage_endpoint(self, path: str) -> str:
        """把 storage-service 的路由拼成绝对 URL（path 可以不带前导斜杠）。"""
        base = (self.storage_url or "").strip().rstrip("/")
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{base}{suffix}"

    def ensure_dirs(self) -> None:
        for path in (CONSOLE_DIR, UPLOAD_DIR, RUNS_DIR, LOGS_DIR):
            path.mkdir(parents=True, exist_ok=True)


__all__ = [
    "COMPONENTS_FILE",
    "CONSOLE_DIR",
    "ConsoleSettings",
    "LOGS_DIR",
    "OVERRIDES_FILE",
    "PROJECT_ROOT",
    "RUNS_DIR",
    "STATIC_DIR",
    "UPLOAD_DIR",
]
