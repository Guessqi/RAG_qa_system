"""启动全部后端：python run.py；查看命令：python run.py --dry-run。

仅使用标准库，不安装依赖，不启动前端或 OCR/Ollama 等外部组件。
根目录和 parse-service 需要提前分别执行 uv sync。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Service:
    name: str
    directory: str
    port: int
    port_env: str
    module: str


SERVICES = (
    Service("storage", "storage-service", 10020, "STORAGE_PORT", "app.server"),
    Service("parse", "parse-service", 9998, "", "app:app"),
    Service("filter", "filter-service", 10002, "INGEST_FILTER_PORT", "app.main:app"),
    Service("chunk", "chunk-service", 10003, "INGEST_CHUNK_PORT", "app.main:app"),
    Service("embed", "embed-service", 10004, "INGEST_EMBED_PORT", "app.main:app"),
    Service("orchestrator", "orchestrator", 10000, "INGEST_ORCHESTRATOR_PORT", "app.main:app"),
    Service("console", "console-service", 10010, "CONSOLE_PORT", "app.server"),
)


def load_env(path: Path, env: dict[str, str]) -> None:
    """读取简单 KEY=value 文件；已有进程环境优先，不执行 shell 表达式。"""
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{path}:{number}: expected KEY=value")
        if value.startswith(("'", '"')):
            quote = value[0]
            end = value.find(quote, 1)
            if end < 0 or (value[end + 1:].strip() and not value[end + 1:].strip().startswith("#")):
                raise ValueError(f"{path}:{number}: invalid quoted value")
            value = value[1:end]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        env.setdefault(key, value)


def venv_python(directory: Path) -> Path:
    return directory / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def stop_all(children: list[tuple[Service, subprocess.Popen, Path]]) -> None:
    # 只关闭本脚本创建的进程。所有服务均无 reload/worker 子进程。
    for service, proc, _ in reversed(children):
        if proc.poll() is not None:
            continue
        print(f"[stop] {service.name} (pid={proc.pid})", flush=True)
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 8
    for _, proc, _ in reversed(children):
        try:
            proc.wait(timeout=max(0.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start ingest backend services; Ctrl+C stops them all.")
    parser.add_argument("--services", nargs="+", choices=[s.name for s in SERVICES],
                        help="Start only selected services (default: all seven).")
    parser.add_argument("--python", type=Path, help="Shared backend Python (default: root .venv).")
    parser.add_argument("--parse-python", type=Path, help="Parser Python (default: parse-service .venv).")
    parser.add_argument("--env-file", type=Path, help="Simple KEY=value file (default: root .env if present).")
    parser.add_argument("--startup-timeout", type=float, default=120,
                        help="Seconds to wait for each listening port (default: 120).")
    parser.add_argument("--dry-run", action="store_true", help="Print commands without starting anything.")
    args = parser.parse_args(argv)
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be positive")

    children: list[tuple[Service, subprocess.Popen, Path]] = []
    try:
        env = dict(os.environ)
        env_file = args.env_file or ROOT / ".env"
        if args.env_file or env_file.is_file():
            load_env(env_file, env)
        # 共享实现仅用标准库；避免启动器依赖 pydantic/业务包。
        model_module = ROOT / 'packages/ingest_contracts/src/ingest_contracts/model_config.py'
        if model_module.is_file():
            spec = importlib.util.spec_from_file_location('launcher_models', model_module)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            env.update(module.runtime_env())
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        shared_python = (args.python or venv_python(ROOT)).resolve()
        parse_python = (args.parse_python or venv_python(ROOT / "services/parse-service")).resolve()
        # 控制台后续启停受管服务时也使用同一共享环境。
        env.setdefault("CONSOLE_PYTHON", str(shared_python))
        selected = [s for s in SERVICES if not args.services or s.name in args.services]
        plans = []
        for service in selected:
            directory = ROOT / "services" / service.directory
            python = parse_python if service.name == "parse" else shared_python
            port = int(env.get(service.port_env) or service.port)
            if not 1 <= port <= 65535:
                raise ValueError(f"{service.name}: invalid port {port}")
            command = [str(python), "-m", service.module]
            if ":" in service.module:
                command = [str(python), "-m", "uvicorn", service.module,
                           "--host", "127.0.0.1", "--port", str(port)]
            child_env = dict(env)
            # 每个进程只暴露自身 app 包；不继承可能包含其他服务的 PYTHONPATH。
            child_env["PYTHONPATH"] = os.pathsep.join([
                str(directory), str(ROOT / "packages/ingest_contracts/src"),
            ])
            plans.append((service, directory, python, port, command, child_env))
            if args.dry_run:
                print(f"[{service.name}] cwd={directory}\n  {subprocess.list2cmdline(command)}")
        if args.dry_run:
            return 0

        ports: set[int] = set()
        # 完整预检之后才创建进程，失败时不会留下部分服务。
        for service, _, python, port, _, _ in plans:
            if not python.is_file():
                raise RuntimeError(f"Python not found: {python}. Run uv sync in the corresponding project first.")
            if port in ports or port_open(port):
                raise RuntimeError(f"{service.name}: port {port} is in use or configured twice; no existing process will be stopped.")
            ports.add(port)

        logs = ROOT / ".console" / "logs" / "backend"
        logs.mkdir(parents=True, exist_ok=True)
        for service, directory, _, port, command, child_env in plans:
            log_path = logs / f"{service.name}.log"
            with log_path.open("ab", buffering=0) as log:
                log.write(f"\n=== start {service.name} {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
                proc = subprocess.Popen(
                    command, cwd=directory, env=child_env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
            children.append((service, proc, log_path))
            print(f"[start] {service.name} pid={proc.pid}, log={log_path}", flush=True)
            deadline = time.monotonic() + args.startup_timeout
            while True:
                for previous, child, path in children:
                    if child.poll() is not None:
                        raise RuntimeError(f"{previous.name} exited ({child.returncode}); see {path}")
                if port_open(port):
                    print(f"[ready] {service.name}: http://127.0.0.1:{port} (TCP listening)", flush=True)
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"{service.name} startup timed out; see {log_path}")
                time.sleep(0.25)
        print("All selected backends are listening. Ctrl+C to stop. External OCR/VLM/Ollama are not started.", flush=True)
        while True:
            for service, proc, path in children:
                if proc.poll() is not None:
                    raise RuntimeError(f"{service.name} exited ({proc.returncode}); see {path}")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping backends...", flush=True)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[error] {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if children:
            # 第二次 Ctrl+C 不应打断清理流程。
            previous_handler = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                stop_all(children)
            finally:
                signal.signal(signal.SIGINT, previous_handler)


if __name__ == "__main__":
    raise SystemExit(main())
