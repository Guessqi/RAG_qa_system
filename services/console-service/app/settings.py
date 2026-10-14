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


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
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
        )

    # ---- 派生路径 ----
    def url_for(self, name: str) -> str:
        if name in self.managed_services:
            return f"http://127.0.0.1:{self.managed_services[name]['port']}"
        if name in self.external_services:
            return f"http://127.0.0.1:{self.external_services[name]['port']}"
        raise KeyError(name)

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
