"""受管服务的进程管理与探活。

## 为什么需要它

环境变量是**进程启动时**读的。前端把开关改了、写进
``.console/overrides.env`` 之后，必须**重启对应服务**才会生效 ——
这个模块就是干这件事的。

## 受管 vs 外部

* **受管**（``filter`` / ``chunk`` / ``embed``）：用 ``scripts/serve_stage.py`` 起
  **真实 domain 实现**的轻量 HTTP 壳（不需要 fastapi）。这样控制台开箱可用，
  跑的是真代码而不是桩。
* **外部**（``parse``）：既有解析服务需要 OCR / VLM / Milvus，本机起不来，
  只能探活，不能启停。

## 日志

子进程的 stdout/stderr **重定向到文件**（不是管道 —— 沙箱禁止带管道的 spawn），
所以看日志走 ``GET /services/{name}/log``，不占用父进程。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config_store import env_for_managed_service
from .settings import LOGS_DIR, PROJECT_ROOT, ConsoleSettings

# 受管服务的 PYTHONPATH 片段（相对项目根）
_SERVICE_PATHS = {
    "filter": "services/filter-service",
    "chunk": "services/chunk-service",
    "embed": "services/embed-service",
}

# 进程内记录本控制台拉起的子进程
_PROCS: dict[str, subprocess.Popen[bytes]] = {}


# --------------------------------------------------------------------------- #
# 探活
# --------------------------------------------------------------------------- #
def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def invalidate_health_cache() -> None:
    """启停服务后必须让状态缓存失效，否则状态灯会滞后一个 TTL。"""
    _HEALTH_CACHE["at"] = 0.0
    _HEALTH_CACHE["services"] = []


def probe_health(url: str, timeout: float = 1.0) -> tuple[bool, dict[str, Any] | None]:
    """探 ``GET /health``。返回 (是否存活, 响应体)。

    超时给得**很短**（1s）：这是给前端状态灯用的高频接口，宁可偶尔误报"不可用"，
    也不能让一次 ``/health`` 卡好几秒。
    """
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=timeout) as response:  # noqa: S310
            import json

            body = response.read(65536)
            try:
                return response.status == 200, json.loads(body.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                return response.status == 200, None
    except (urllib.error.URLError, OSError):
        return False, None


def _managed_pids() -> dict[str, int]:
    """本进程拉起的、还活着的子进程。"""
    alive: dict[str, int] = {}
    for name, proc in list(_PROCS.items()):
        if proc.poll() is None:
            alive[name] = proc.pid
        else:
            _PROCS.pop(name, None)
    return alive


# --------------------------------------------------------------------------- #
# 状态
# --------------------------------------------------------------------------- #
# ``/health`` 会被前端**高频轮询**（状态灯）。每次都同步探 4 个服务，
# 最坏情况要好几秒 —— 实测直接把客户端（``Invoke-WebRequest -TimeoutSec 2``）逼到超时，
# 反过来让服务端写响应时拿到 ConnectionAborted。所以加一个**短 TTL 缓存**：
# 状态灯晚 3 秒更新完全可接受，但接口必须快。
_HEALTH_TTL_SECONDS = 3.0
_HEALTH_CACHE: dict[str, Any] = {"at": 0.0, "services": []}


def list_services(settings: ConsoleSettings, *, fresh: bool = False) -> list[dict[str, Any]]:
    """``GET /services`` 与 ``GET /health`` 共用的服务状态（带短 TTL 缓存）。"""
    now = time.monotonic()
    if (
        not fresh
        and _HEALTH_CACHE["services"]
        and now - float(_HEALTH_CACHE["at"]) < _HEALTH_TTL_SECONDS
    ):
        return _HEALTH_CACHE["services"]  # type: ignore[return-value]

    result = _probe_all(settings)
    _HEALTH_CACHE["at"] = now
    _HEALTH_CACHE["services"] = result
    return result


def _probe_all(settings: ConsoleSettings) -> list[dict[str, Any]]:
    pids = _managed_pids()
    result: list[dict[str, Any]] = []

    for name, spec in settings.managed_services.items():
        url = settings.url_for(name)
        port = int(spec["port"])  # type: ignore[arg-type]
        alive, body = probe_health(url)
        log_path = Path(LOGS_DIR) / f"{name}.log"
        result.append(
            {
                "name": name,
                "title": f"{name}-service",
                "kind": "managed",
                "url": url,
                "port": port,
                "alive": alive,
                "reachable_port": port_open(port),
                "pid": pids.get(name),
                "health": body,
                "log": str(log_path) if log_path.exists() else None,
                "started_at": _STARTED_AT.get(name),
                "note": "由本控制台用 scripts/serve_stage.py 启动（真实 domain 实现）",
            }
        )

    for name, spec in settings.external_services.items():
        url = settings.url_for(name)
        port = int(spec["port"])  # type: ignore[arg-type]
        alive, body = probe_health(url)
        result.append(
            {
                "name": name,
                "title": f"{name}-service",
                "kind": "external" if name == "parse" else "external",
                "url": url,
                "port": port,
                "alive": alive,
                "reachable_port": port_open(port),
                "pid": None,
                "health": body,
                "log": None,
                "started_at": None,
                "note": str(spec.get("note") or "外部依赖，只能探活"),
            }
        )
    return result


_STARTED_AT: dict[str, str] = {}


# --------------------------------------------------------------------------- #
# 启停
# --------------------------------------------------------------------------- #
def _python(settings: ConsoleSettings) -> str:
    return settings.python or sys.executable


def start_service(settings: ConsoleSettings, name: str) -> dict[str, Any]:
    invalidate_health_cache()
    if name not in settings.managed_services:
        return {
            "ok": False,
            "error": {
                "code": "not_manageable",
                "message": (
                    f"{name} 不是受管服务。"
                    + (
                        "解析服务需要 OCR/VLM/Milvus，本机无法启动，请单独部署后由控制台探活。"
                        if name == "parse"
                        else ""
                    )
                ),
            },
        }

    pids = _managed_pids()
    if name in pids:
        return {"ok": True, "already_running": True, "pid": pids[name]}

    spec = settings.managed_services[name]
    port = int(spec["port"])  # type: ignore[arg-type]
    if port_open(port):
        return {
            "ok": False,
            "error": {
                "code": "port_in_use",
                "message": f"端口 {port} 已被占用（可能已在别处启动 {name}）",
            },
        }

    contracts = PROJECT_ROOT / "packages" / "ingest_contracts" / "src"
    service_dir = PROJECT_ROOT / _SERVICE_PATHS[name]
    pythonpath = os.pathsep.join([str(contracts), str(service_dir)])

    env = env_for_managed_service(dict(os.environ))
    env["PYTHONPATH"] = pythonpath
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    Path(LOGS_DIR).mkdir(parents=True, exist_ok=True)
    log_path = Path(LOGS_DIR) / f"{name}.log"
    handle = open(log_path, "ab", buffering=0)  # noqa: SIM115 - 交给子进程持有
    handle.write(
        f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start {name} on :{port} "
        f"(python={_python(settings)}) ===\n".encode()
    )

    # ⚠️ **不要**加 creationflags=CREATE_NO_WINDOW。
    #
    # 本机装了深信服 EDR，它会向新进程注入 hook DLL。实测（同一个 Python 父进程）：
    #
    #     subprocess.Popen([...])                                  -> rc=0
    #     Popen(..., stdout=file, stderr=STDOUT)                   -> rc=0
    #     Popen(..., stdout=file, creationflags=CREATE_NO_WINDOW)  -> rc=3221225794
    #
    # 3221225794 == 0xC0000142 == STATUS_DLL_INIT_FAILED。即
    # **CREATE_NO_WINDOW 与重定向 stdio 组合时子进程必然启动失败**。
    # 父进程本身有控制台，子进程会继承，不需要这个 flag。
    try:
        proc = subprocess.Popen(  # noqa: S603
            [
                _python(settings),
                str(PROJECT_ROOT / "scripts" / "serve_stage.py"),
                "--stage",
                str(spec["stage"]),
                "--port",
                str(port),
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    except OSError as exc:
        handle.close()
        return {
            "ok": False,
            "error": {"code": "spawn_failed", "message": f"启动失败：{exc}"},
        }

    _PROCS[name] = proc
    _STARTED_AT[name] = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    # 等它就绪（最多 15s）
    url = settings.url_for(name)
    for _ in range(30):
        if proc.poll() is not None:
            return {
                "ok": False,
                "error": {
                    "code": "exited_early",
                    "message": f"{name} 启动后立即退出（退出码 {proc.returncode}），"
                    f"日志见 {log_path}",
                },
                "log": str(log_path),
            }
        alive, _body = probe_health(url, timeout=1.0)
        if alive:
            return {"ok": True, "pid": proc.pid, "url": url, "log": str(log_path)}
        time.sleep(0.5)

    return {
        "ok": False,
        "error": {
            "code": "not_ready",
            "message": f"{name} 已启动（pid={proc.pid}）但 15s 内未就绪，日志见 {log_path}",
        },
        "log": str(log_path),
        "pid": proc.pid,
    }


def stop_service(settings: ConsoleSettings, name: str) -> dict[str, Any]:
    invalidate_health_cache()
    proc = _PROCS.pop(name, None)
    _STARTED_AT.pop(name, None)
    if proc is None or proc.poll() is not None:
        spec = settings.managed_services.get(name)
        if spec and port_open(int(spec["port"])):  # type: ignore[arg-type]
            return {
                "ok": False,
                "error": {
                    "code": "not_owned",
                    "message": (
                        f"{name} 在运行，但**不是本控制台启动的**，为避免误杀不代为停止。"
                        "请用启动它的方式停止。"
                    ),
                },
            }
        return {"ok": True, "already_stopped": True}

    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": {"code": "kill_failed", "message": f"{name} 无法终止"},
            }
    return {"ok": True, "exit_code": proc.returncode}


def restart_service(settings: ConsoleSettings, name: str) -> dict[str, Any]:
    stop_result = stop_service(settings, name)
    if not stop_result.get("ok"):
        return stop_result
    # 等端口释放
    spec = settings.managed_services.get(name)
    if spec:
        port = int(spec["port"])  # type: ignore[arg-type]
        for _ in range(20):
            if not port_open(port):
                break
            time.sleep(0.25)
    return start_service(settings, name)


def read_log(settings: ConsoleSettings, name: str, tail: int = 200) -> dict[str, Any]:
    path = Path(LOGS_DIR) / f"{name}.log"
    if not path.is_file():
        return {"ok": False, "error": {"code": "no_log", "message": f"{name} 还没有日志文件"}}
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    wanted = max(1, min(int(tail or 200), 5000))
    return {
        "ok": True,
        "text": "\n".join(lines[-wanted:]),
        "lines": len(lines),
        "path": str(path),
        "size": path.stat().st_size,
    }


def stop_all() -> None:
    """进程退出时清理本控制台拉起的服务。"""
    for name in list(_PROCS):
        proc = _PROCS.pop(name, None)
        if proc is None or proc.poll() is not None:
            continue
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


__all__ = [
    "invalidate_health_cache",
    "list_services",
    "port_open",
    "probe_health",
    "read_log",
    "restart_service",
    "start_service",
    "stop_all",
    "stop_service",
]
