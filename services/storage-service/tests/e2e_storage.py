"""真机端到端：起**真实服务**，用 ``urllib`` 发一次真实 multipart 上传 + 回滚删除。

三种模式::

    # 1) 进程内起服务（默认，端口 10020）—— 只验证 HTTP 全链路，最省事
    python -m tests.e2e_storage

    # 2) 起**真子进程** ``python -m app.server``（等价于文档里的启动命令）
    python -m tests.e2e_storage --subprocess

    # 3) 打一个**已经在跑**的实例（自己手工起好的）
    python -m tests.e2e_storage --url http://127.0.0.1:10020

⚠️ 子进程模式把子进程的 stdout/stderr **重定向到日志文件**，不用管道 ——
本机沙箱禁止创建命名管道，``subprocess.run(capture_output=True)`` 会 EPERM。
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.server import build_server  # noqa: E402
from app.settings import DEFAULT_INTERNAL_TOKEN, VERSION, load_settings  # noqa: E402

PASS = 0
FAIL = 0
FAILED: list[str] = []

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)
PNG_SHA = hashlib.sha256(PNG_BYTES).hexdigest()
BOUNDARY = "----e2eStorageBoundary9c1f"


def check(label: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  [PASS] {label}" + (f"  | {detail}" if detail else ""))
    else:
        FAIL += 1
        FAILED.append(label)
        print(f"  [FAIL] {label}  | {detail}")


def eq(label: str, actual: object, expected: object) -> None:
    check(label, actual == expected, f"actual={actual!r} expected={expected!r}")


# --------------------------------------------------------------------------- #
# urllib 客户端（不依赖 requests）
# --------------------------------------------------------------------------- #
def post_multipart(
    url: str,
    *,
    filename: str,
    data: bytes,
    content_type: str,
    fields: dict[str, str],
    token: str | None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n').encode("utf-8")
            + str(value).encode("utf-8")
            + b"\r\n"
        )
    chunks.append(
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
        ).encode("utf-8")
        + data
        + b"\r\n"
    )
    chunks.append(f"--{BOUNDARY}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    headers = {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}
    if token is not None:
        headers["X-Internal-Token"] = token
    return _request("POST", url, body, headers, timeout)


def post_json(url: str, payload: dict[str, Any], token: str | None, timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-Internal-Token"] = token
    return _request("POST", url, json.dumps(payload).encode("utf-8"), headers, timeout)


def get_json(url: str, timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    return _request("GET", url, None, {}, timeout)


def _request(
    method: str,
    url: str,
    body: bytes | None,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = int(response.status)
    except urllib.error.HTTPError as ex:
        raw = ex.read()
        status = int(ex.code)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        payload = {"_raw": raw[:400].decode("utf-8", errors="replace")}
    return status, payload


# --------------------------------------------------------------------------- #
# 服务生命周期
# --------------------------------------------------------------------------- #
class InProcessServer:
    def __init__(self, local_root: str, port: int, host: str = "127.0.0.1") -> None:
        settings = dataclasses.replace(
            load_settings(), host=host, port=port, local_root=local_root
        )
        self.settings = settings
        self.server = build_server(settings)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        self.thread.daemon = True

    def __enter__(self) -> "InProcessServer":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class SubprocessServer:
    """起**真的** ``python -m app.server``；输出重定向到文件（不用管道）。"""

    def __init__(self, port: int, local_root: str) -> None:
        self.port = port
        self.log_path = ROOT / ".selfcheck-tmp" / f"server-{os.getpid()}-{uuid.uuid4().hex[:6]}.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["PYTHONIOENCODING"] = "utf-8"
        env["STORAGE_HOST"] = "127.0.0.1"
        env["STORAGE_PORT"] = str(port)
        env["STORAGE_LOCAL_ROOT"] = local_root
        env["STORAGE_BACKEND"] = "local"
        self._log = open(self.log_path, "wb")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "app.server"],
            cwd=str(ROOT),
            env=env,
            stdout=self._log,  # ← 重定向到文件，**不是**管道
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )

    def __enter__(self) -> "SubprocessServer":
        return self

    def wait_ready(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.process.poll() is not None:
                return False
            try:
                status, _ = get_json(f"http://127.0.0.1:{self.port}/health", timeout=2)
                if status == 200:
                    return True
            except Exception:  # noqa: BLE001 - 还没起来
                pass
            time.sleep(0.25)
        return False

    def log_text(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def __exit__(self, *exc: object) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        self._log.close()


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_roundtrip(base_url: str, local_root: Path, upload_path: str, delete_path: str) -> None:
    print(f"\n-- 针对 {base_url} 走一遍真实契约 --")

    status, health = get_json(f"{base_url}/health")
    eq("GET /health → 200", status, 200)
    eq("health.settings.backend=local", health.get("settings", {}).get("backend"), "local")
    eq("health.backend.available=True", health.get("backend", {}).get("available"), True)
    check("health 不回显令牌", DEFAULT_INTERNAL_TOKEN not in json.dumps(health), "ok")

    fields = {
        "document_id": "e2e-doc-1",
        "source_type": "pdf_figure",
        "source_ref": "page-1-fig-1",
        "sha256": PNG_SHA,
    }
    upload_url = f"{base_url}{upload_path}"
    delete_url = f"{base_url}{delete_path}"
    expected_key = f"images/e2e-doc-1/{PNG_SHA}.png"

    status, payload = post_multipart(
        upload_url, filename="figure.png", data=PNG_BYTES, content_type="image/png",
        fields=fields, token=DEFAULT_INTERNAL_TOKEN,
    )
    eq("上传 HTTP 200", status, 200)
    eq("code=0000", payload.get("code"), "0000")
    data = payload.get("data") or {}
    eq("data.bucket=local（逻辑桶名）", data.get("bucket"), "local")
    eq("data.path 是相对键", data.get("path"), expected_key)
    eq("data.sha256", data.get("sha256"), PNG_SHA)
    eq("data.size", data.get("size"), len(PNG_BYTES))
    eq("data.mime_type", data.get("mime_type"), "image/png")
    eq("data.object_created=True（首次）", data.get("object_created"), True)
    eq("data.object_existed=False（首次）", data.get("object_existed"), False)
    for key in ("image_upload_status", "image_minio_bucket", "image_minio_path", "image_upload_error"):
        check(f"响应含白名单键 {key}", key in payload)
    path_text = str(data.get("path"))
    check("path 不含盘符/绝对路径", not path_text.startswith("/") and ":" not in path_text, path_text)

    target = local_root / expected_key
    check("文件真的落盘", target.is_file(), str(target))
    eq("落盘内容与上传字节一致", target.read_bytes() if target.is_file() else b"", PNG_BYTES)
    eq(
        "落盘文件的 sha256 一致",
        hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else "",
        PNG_SHA,
    )

    status, again = post_multipart(
        upload_url, filename="figure.png", data=PNG_BYTES, content_type="image/png",
        fields=fields, token=DEFAULT_INTERNAL_TOKEN,
    )
    eq("二次上传仍 200", status, 200)
    eq("二次上传 object_existed=true", (again.get("data") or {}).get("object_existed"), True)
    eq("二次上传 object_created=false", (again.get("data") or {}).get("object_created"), False)

    status, denied = post_multipart(
        upload_url, filename="figure.png", data=PNG_BYTES, content_type="image/png",
        fields=fields, token="wrong-token",
    )
    eq("错误令牌 → 401", status, 401)
    eq("错误令牌 → code=401", denied.get("code"), "401")

    status, deleted = post_json(
        delete_url,
        {
            "document_id": "e2e-doc-1",
            "bucket": "local",
            "object_name": expected_key,
            "source_type": "pdf_figure",
            "source_ref": "page-1-fig-1",
        },
        DEFAULT_INTERNAL_TOKEN,
    )
    eq("删除 HTTP 200", status, 200)
    eq("删除 code=0000", deleted.get("code"), "0000")
    eq("删除 data.deleted=True", (deleted.get("data") or {}).get("deleted"), True)
    check("删除后文件消失", not target.exists())

    eq("无残留临时文件", len(list(local_root.rglob("*.tmp-*"))) if local_root.exists() else 0, 0)
    print(f"  服务版本: {VERSION}   落盘根: {local_root}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="storage-service 真机端到端")
    parser.add_argument("--url", default="", help="打一个已经跑着的实例，例如 http://127.0.0.1:10020")
    parser.add_argument("--subprocess", action="store_true", help="起真子进程 python -m app.server")
    parser.add_argument("--port", type=int, default=10020, help="端口（默认 10020）")
    args = parser.parse_args(argv)

    print("=" * 78)
    print(f"storage-service 真机端到端（python {sys.version.split()[0]}）")
    print("=" * 78)

    if args.url:
        base = args.url.rstrip("/")
        settings = load_settings()
        run_roundtrip(base, settings.local_root_path, settings.upload_path, settings.delete_path)
    else:
        root = ROOT / ".selfcheck-tmp" / f"e2e-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        root.mkdir(parents=True, exist_ok=True)
        try:
            if args.subprocess:
                print(f"\n-- 以真子进程启动 python -m app.server（端口 {args.port}）--")
                with SubprocessServer(args.port, str(root)) as server:
                    if not server.wait_ready():
                        check("子进程服务就绪", False, f"日志：\n{server.log_text()[-800:]}")
                    else:
                        check("子进程服务就绪", True, f"日志: {server.log_path.name}")
                        run_roundtrip(
                            f"http://127.0.0.1:{args.port}", root,
                            load_settings().upload_path, load_settings().delete_path,
                        )
            else:
                print(f"\n-- 进程内启动服务（端口 {args.port}）--")
                with InProcessServer(str(root), args.port) as server:
                    run_roundtrip(
                        f"http://127.0.0.1:{args.port}", root,
                        server.settings.upload_path, server.settings.delete_path,
                    )
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)

    print()
    print("=" * 78)
    print(f"通过 {PASS} / 失败 {FAIL}")
    if FAILED:
        for name in FAILED:
            print(f"  - {name}")
    print("=" * 78)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
