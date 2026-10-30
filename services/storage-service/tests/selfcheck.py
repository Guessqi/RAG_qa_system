"""storage-service 离线自检（不需要网络、不需要 pydantic、不需要任何第三方包）。

覆盖 11 组：

1. **local 后端真实往返** —— put → 真的落盘 → 内容与 sha256 一致 → stat → delete → 文件消失
2. **键模板** —— 渲染正确；``document_id`` 为空 / 含 ``../`` / 绝对路径必须被拒或被清洗
3. **去重** —— 同 sha256 二次上传 → ``object_existed=true, object_created=false``
4. **鉴权** —— 令牌不匹配 → 401（与解析器的重试判定一致）
5. **SigV4 签名正确性** —— 用 **AWS 官方 SigV4 测试套件 get-vanilla 向量**做已知答案比对
6. **OSS 签名** —— 格式 + **独立实现**复算（照官方公式重写一遍）
7. **storage_backend 切换** —— 缺必填参数时给**可读**报错，而不是 KeyError
8. **契约兼容** —— 照 ``image_uploader.py::_post_image_upload`` 的字段发**真实 multipart**
   （真 socket），断言响应里解析器会读的键都在；并做一次**源码级契约守卫**
9. **``purpose=document``** —— 第二条键模板；不传 purpose 时键/响应/去重与老版本**逐字节等价**
10. **下载端点** —— 流式读回、404/401/409/400、Content-Length、长度未知时自己组 chunked
11. **``--check`` 与配置校验** —— 覆盖新增的键模板与下载路由（报错必须点名对的变量）

跑法::

    cd services\\storage-service
    $env:PYTHONPATH="$PWD\\..\\..\\packages\\ingest_contracts\\src;$PWD"
    python -m tests.selfcheck
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import hmac
import io
import json
import os
import shutil
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.backends import BackendProvider, get_backend  # noqa: E402
from app.backends.base import StorageBackendError, ObjectStream  # noqa: E402
from app.backends.local import LocalBackend  # noqa: E402
from app.backends.minio import (  # noqa: E402
    EMPTY_SHA256,
    S3Backend,
    canonical_query_string,
    parse_endpoint,
    sign_v4,
    signing_key,
    uri_encode,
)
from app.backends.oss import (  # noqa: E402
    OssBackend,
    build_oss_backend,
    oss_authorization,
    oss_canonicalized_headers,
    oss_canonicalized_resource,
    oss_sign,
    oss_string_to_sign,
)
from app.errors import (  # noqa: E402
    StorageBackendError as StorageBackendErrorAlias,
    StorageConfigError,
    StorageKeyError,
    StorageObjectNotFound,
)
from app.keys import key_to_path, normalize_key, render_key, safe_segment, safe_suffix  # noqa: E402
from app.server import (  # noqa: E402
    build_server,
    main as server_main,
    parse_multipart,
    parse_request_target,
)
from app.service import StorageService  # noqa: E402
from app.settings import (  # noqa: E402
    DEFAULT_INTERNAL_TOKEN,
    Settings,
    check_config,
    load_settings,
    pydantic_available,
    validate_payload,
)

PASS = 0
FAIL = 0
FAILED: list[str] = []

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)
PNG_SHA = hashlib.sha256(PNG_BYTES).hexdigest()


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


def make_settings(env: Mapping[str, str] | None = None, **overrides: Any) -> Settings:
    base = load_settings(dict(env or {}))
    return dataclasses.replace(base, **overrides) if overrides else base


# --------------------------------------------------------------------------- #
# 真机 HTTP 小工具（只用 urllib）
# --------------------------------------------------------------------------- #
@dataclass
class HttpResult:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def header(self, name: str, default: str = "") -> str:
        target = name.lower()
        for key, value in self.headers.items():
            if str(key).lower() == target:
                return str(value)
        return default


class LiveServer:
    """把 build_server 真起在 127.0.0.1 的临时端口上，并用 urllib 打真实 HTTP。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.server = None
        self.thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> "LiveServer":
        self.server = build_server(
            dataclasses.replace(self.settings, host="127.0.0.1", port=0)
        )
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.daemon = True
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResult:
        request = urllib.request.Request(
            f"{self.base}{path}", data=body, headers=dict(headers or {}), method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return HttpResult(
                    int(response.status),
                    response.read(),
                    dict(response.headers.items()),
                )
        except urllib.error.HTTPError as ex:
            return HttpResult(
                int(ex.code),
                ex.read(),
                dict(ex.headers.items()) if ex.headers else {},
            )

    def get(self, path: str, headers: Mapping[str, str] | None = None) -> HttpResult:
        return self.request("GET", path, None, headers)

    def download(
        self, key: str, *, bucket: str = "local", token: str | None = None, path: str = ""
    ) -> HttpResult:
        target = path or self.settings.download_path
        query = urllib.parse.urlencode({"bucket": bucket, "key": key})
        headers = {}
        if token is not None:
            headers["X-Internal-Token"] = token
        return self.request("GET", f"{target}?{query}", None, headers)

    def post_json(self, path: str, payload: Mapping[str, Any], token: str | None = None) -> HttpResult:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Internal-Token"] = token
        return self.request("POST", path, json.dumps(payload).encode("utf-8"), headers)

    def post_multipart(
        self,
        path: str,
        *,
        filename: str,
        data: bytes,
        content_type: str = "image/png",
        fields: Mapping[str, str] | None = None,
        token: str | None = None,
        file_first: bool = False,
        boundary: str = "----storageSelfcheckBoundary7f3a",
    ) -> HttpResult:
        """照 ``requests`` 的形态组 multipart（字段在前，file 在后）。"""
        body = build_multipart(
            filename=filename,
            data=data,
            content_type=content_type,
            fields=dict(fields or {}),
            boundary=boundary,
            file_first=file_first,
        )
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if token is not None:
            headers["X-Internal-Token"] = token
        return self.request("POST", path, body, headers)


def build_multipart(
    *,
    filename: str,
    data: bytes,
    content_type: str,
    fields: Mapping[str, str],
    boundary: str,
    file_first: bool = False,
) -> bytes:
    chunks: list[bytes] = []
    file_chunk = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
    ).encode("utf-8") + data + b"\r\n"
    field_chunks = [
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        ).encode("utf-8")
        + str(value).encode("utf-8")
        + b"\r\n"
        for name, value in fields.items()
    ]
    if file_first:
        chunks.append(file_chunk)
        chunks.extend(field_chunks)
    else:
        chunks.extend(field_chunks)
        chunks.append(file_chunk)
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks)


def count_tmp_files(root: Path) -> int:
    return len(list(root.rglob("*.tmp-*"))) if root.exists() else 0


# --------------------------------------------------------------------------- #
# 1. local 后端真实往返
# --------------------------------------------------------------------------- #
def test_local_roundtrip(tmp: Path) -> None:
    print("\n-- 1. local 后端真实往返（落盘 / 内容 / sha256 / stat / delete）--")
    root = tmp / "local-roundtrip"
    settings = make_settings(local_root=str(root), dedup=True)
    backend = LocalBackend(settings)
    data = PNG_BYTES
    key = f"images/doc-1/{PNG_SHA}.png"

    result = backend.put(key, data, "image/png", sha256=PNG_SHA, dedup=True)
    eq("put.created=True", result.created, True)
    eq("put.existed=False", result.existed, False)
    eq("put.bucket=local（逻辑桶名）", result.bucket, "local")
    eq("put.size", result.size, len(data))
    eq("put.sha256=内容 sha256", result.sha256, PNG_SHA)

    path = root / "images" / "doc-1" / f"{PNG_SHA}.png"
    check("文件真的落盘", path.is_file(), str(path))
    check("落盘内容逐字节一致", path.read_bytes() == data)
    eq("落盘文件的 sha256 与声明一致", hashlib.sha256(path.read_bytes()).hexdigest(), PNG_SHA)
    eq("没有残留临时文件", count_tmp_files(root), 0)

    stat = backend.stat(key)
    check("stat 返回元信息", stat is not None)
    if stat is not None:
        eq("stat.size", stat.size, len(data))
        eq("stat.sha256（本地可精确计算）", stat.sha256, PNG_SHA)
        eq("stat.content_type", stat.content_type, "image/png")
    check("exists()=True", backend.exists(key))

    removed = backend.delete(key)
    eq("delete.deleted=True", removed.deleted, True)
    eq("delete.existed=True", removed.existed, True)
    check("删除后文件消失", not path.exists())
    check("删除后空目录被清理", not (root / "images" / "doc-1").exists())
    check("删除后 stat 返回 None", backend.stat(key) is None)

    again = backend.delete(key)
    eq("重复删除幂等（deleted=False）", again.deleted, False)
    eq("重复删除 existed=False", again.existed, False)

    # 目录不能被当成对象删掉
    (root / "images" / "adir").mkdir(parents=True, exist_ok=True)
    try:
        backend.delete("images/adir")
        check("删目录必须报错而不是静默删除", False, "没有抛错")
    except StorageBackendError as ex:
        check("删目录必须报错而不是静默删除", "是一个目录" in str(ex), str(ex))

    # 后端层面的穿越防护（纵深防御）
    for bad in ("../evil.png", "images/../../evil.png", "/etc/passwd", "C:/windows/x.png"):
        try:
            backend.put(bad, b"x", "image/png")
            check(f"后端拒绝穿越键 {bad!r}", False, "没有抛错")
        except StorageKeyError:
            check(f"后端拒绝穿越键 {bad!r}", True)
    check("root 外没有生成任何文件", not (tmp / "evil.png").exists())

    # 原子替换：同键写入新内容后读到的是新内容
    backend.put(key, data + b"X", "image/png", sha256="", dedup=False)
    eq("覆盖写后可读到新内容", path.read_bytes(), data + b"X")


# --------------------------------------------------------------------------- #
# 2. 键模板
# --------------------------------------------------------------------------- #
def test_key_template(tmp: Path) -> None:
    print("\n-- 2. 键模板渲染 + 路径穿越防护 --")
    stamp = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)

    eq(
        "默认模板渲染",
        render_key(
            "images/{document_id}/{sha256}{suffix}",
            document_id="doc-1",
            sha256=PNG_SHA,
            suffix=".png",
        ),
        f"images/doc-1/{PNG_SHA}.png",
    )
    eq(
        "自定义模板（含日期占位符）",
        render_key(
            "raw/{yyyy}/{mm}/{dd}/{sha256_8}{suffix}",
            document_id="doc-1",
            sha256=PNG_SHA,
            suffix=".png",
            now=stamp,
        ),
        f"raw/2026/02/03/{PNG_SHA[:8]}.png",
    )
    eq("sha256_2 占位符", render_key("{sha256_2}/x{suffix}", document_id="d", sha256=PNG_SHA, suffix=".png"), f"{PNG_SHA[:2]}/x.png")

    for bad_doc in ("", "   ", ".", "..", "../etc", "..\\windows", "a/../../b", "/abs", "C:/win"):
        try:
            render_key("images/{document_id}/{sha256}{suffix}", document_id=bad_doc, sha256=PNG_SHA, suffix=".png")
            check(f"拒绝非法 document_id={bad_doc!r}", False, "没有抛错")
        except StorageKeyError as ex:
            check(f"拒绝非法 document_id={bad_doc!r}", True, str(ex)[:60])

    cleaned = render_key(
        "images/{document_id}/{sha256}{suffix}",
        document_id="doc 1: with*weird?chars",
        sha256=PNG_SHA,
        suffix=".png",
    )
    check("特殊字符被清洗成安全片段", cleaned.startswith("images/doc_1_with_weird_chars/"), cleaned)
    check("清洗后的键没有多余斜杠", "//" not in cleaned and not cleaned.startswith("/"), cleaned)

    long_doc = "d" * 400
    long_key = render_key("images/{document_id}/{sha256}{suffix}", document_id=long_doc, sha256=PNG_SHA, suffix=".png")
    segment = long_key.split("/")[1]
    check("超长片段被截断", len(segment) <= 128, f"len={len(segment)}")

    try:
        render_key("images/{nope}/{sha256}{suffix}", document_id="d", sha256=PNG_SHA, suffix=".png")
        check("未知占位符给出可读报错", False, "没有抛错")
    except StorageKeyError as ex:
        check("未知占位符给出可读报错", "未知占位符" in str(ex), str(ex))

    try:
        render_key("images/{document_id}/x", document_id="d", sha256="not-a-digest")
        check("非法 sha256 被拒", False, "没有抛错")
    except StorageKeyError as ex:
        check("非法 sha256 被拒", "64 位十六进制" in str(ex), str(ex))

    # 后缀规则与解析服务 _safe_suffix 一致
    eq("后缀取自文件名", safe_suffix("a.PNG", "image/png"), ".png")
    eq("无后缀时按 MIME 推", safe_suffix("noext", "image/jpeg"), ".jpg")
    eq("都不认识时 .bin", safe_suffix("noext", "application/weird"), ".bin")
    eq("怪异后缀回落 .bin", safe_suffix("x.tar.gz.exe?<>", None), ".bin")

    # key_to_path 的最终包含性校验
    root = tmp / "keyroot"
    eq("正常键映射到 root 下", key_to_path(root, "images/a.png"), (root / "images" / "a.png").resolve())
    for bad in ("../x", "a/../../x", "/abs/x", "a/./../../x"):
        try:
            key_to_path(root, bad)
            check(f"key_to_path 拒绝 {bad!r}", False, "没有抛错")
        except StorageKeyError:
            check(f"key_to_path 拒绝 {bad!r}", True)
    eq("normalize_key 去掉重复斜杠", normalize_key("images//a.png"), "images/a.png")
    eq("safe_segment 空输入允许时返回空串", safe_segment("", field="filename", allow_empty=True), "")


# --------------------------------------------------------------------------- #
# 3. 去重
# --------------------------------------------------------------------------- #
def test_dedup(tmp: Path) -> None:
    print("\n-- 3. 幂等去重（object_existed / object_created）--")
    root = tmp / "dedup"
    settings = make_settings(local_root=str(root), dedup=True)
    service = StorageService(settings)
    fields = {
        "document_id": "doc-1",
        "source_type": "pdf_figure",
        "source_ref": "page-1-fig-1",
        "sha256": PNG_SHA,
    }

    first = service.upload(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        token=DEFAULT_INTERNAL_TOKEN,
        **fields,
    )
    eq("首次上传 HTTP 200", first.status, 200)
    eq("首次上传 code=0000", first.code, "0000")
    eq("首次上传 object_created=True", first.payload["data"]["object_created"], True)
    eq("首次上传 object_existed=False", first.payload["data"]["object_existed"], False)
    eq("首次上传 image_upload_status=success", first.payload["image_upload_status"], "success")

    second = service.upload(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        token=DEFAULT_INTERNAL_TOKEN,
        **fields,
    )
    eq("二次上传 HTTP 200", second.status, 200)
    eq("二次上传 object_existed=True", second.payload["data"]["object_existed"], True)
    eq("二次上传 object_created=False（回滚不会误删）", second.payload["data"]["object_created"], False)
    eq("二次上传 path 与首次一致", second.payload["data"]["path"], first.payload["data"]["path"])
    eq("二次上传 sha256 与首次一致", second.payload["data"]["sha256"], PNG_SHA)
    eq(
        "二次上传 image_upload_status 仍是 success（与源码取值域一致）",
        second.payload["image_upload_status"],
        "success",
    )

    # dedup=false：仍然覆盖写，并如实报告 existed
    settings2 = make_settings(local_root=str(root), dedup=False)
    service2 = StorageService(settings2)
    third = service2.upload(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        token=DEFAULT_INTERNAL_TOKEN,
        **fields,
    )
    eq("dedup=false 时 object_created=True", third.payload["data"]["object_created"], True)
    eq("dedup=false 时 object_existed=True", third.payload["data"]["object_existed"], True)

    # 同键不同内容：绝不能谎报"已存在"而跳过写入
    settings3 = make_settings(
        local_root=str(root / "samekey"), dedup=True, key_template="images/{document_id}/same{suffix}"
    )
    service3 = StorageService(settings3)
    other = PNG_BYTES + b"DIFFERENT"
    other_sha = hashlib.sha256(other).hexdigest()
    a = service3.upload(
        data=PNG_BYTES, filename="a.png", content_type="image/png",
        token=DEFAULT_INTERNAL_TOKEN, **fields,
    )
    eq("同键首传 created=True", a.payload["data"]["object_created"], True)
    b = service3.upload(
        data=other, filename="a.png", content_type="image/png",
        token=DEFAULT_INTERNAL_TOKEN,
        document_id="doc-1", source_type="pdf_figure", source_ref="page-1-fig-1",
        sha256=other_sha,
    )
    eq("同键不同内容不会被当成去重命中", b.payload["data"]["object_created"], True)
    eq("同键不同内容如实报告 existed=True（写入前确实存在）", b.payload["data"]["object_existed"], True)
    eq("同键不同内容 sha256 是本次的", b.payload["data"]["sha256"], other_sha)
    stored = root / "samekey" / a.payload["data"]["path"]
    eq("落盘内容是新的那份", stored.read_bytes(), other)

    # sha256 不一致必须拒（传输损坏不能被当成"新对象"写进去）
    mismatch = service.upload(
        data=PNG_BYTES, filename="figure.png", content_type="image/png",
        token=DEFAULT_INTERNAL_TOKEN,
        document_id="doc-1", source_type="pdf_figure", source_ref="x",
        sha256="0" * 64,
    )
    eq("sha256 不一致 → 400", mismatch.status, 400)
    eq("sha256 不一致 → code=sha256_mismatch", mismatch.code, "sha256_mismatch")
    eq("sha256 不一致也不写盘", mismatch.payload["data"], None)


# --------------------------------------------------------------------------- #
# 4. 鉴权
# --------------------------------------------------------------------------- #
def test_auth(tmp: Path) -> None:
    print("\n-- 4. 鉴权（X-Internal-Token）失败形态 --")
    root = tmp / "auth"
    settings = make_settings(
        local_root=str(root), auth_enabled=True, internal_token="s3cret-token"
    )
    service = StorageService(settings)
    common = dict(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        document_id="doc-1",
        source_type="pdf_figure",
        source_ref="r1",
        sha256=PNG_SHA,
    )

    ok = service.upload(token="s3cret-token", **common)
    eq("正确令牌 → 200", ok.status, 200)

    wrong = service.upload(token="wrong-token", **common)
    eq("错误令牌 → 401（HTTP 状态，不是 200 业务错误体）", wrong.status, 401)
    eq("错误令牌 → code=401", wrong.code, "401")
    eq("错误令牌 → image_upload_status=failed", wrong.payload["image_upload_status"], "failed")
    check("错误令牌 → 有可读原因", "X-Internal-Token" in str(wrong.payload["image_upload_error"]))
    check(
        "401 在解析器的重试判定里不可重试（4xx 且非 429）",
        400 <= wrong.status < 500 and wrong.status != 429,
        f"status={wrong.status}",
    )

    missing = service.upload(token="", **common)
    eq("缺少令牌 → 401", missing.status, 401)
    eq("缺少令牌 → 说明缺头", "缺少 X-Internal-Token" in str(missing.payload["msg"]), True)

    # 删除接口同一套鉴权
    denied = service.delete(document_id="doc-1", bucket="local", object_name="images/x.png", token="nope")
    eq("删除接口错误令牌 → 401", denied.status, 401)

    # 关掉鉴权就放行（用于内网可信环境）
    open_settings = make_settings(local_root=str(root / "open"), auth_enabled=False)
    open_service = StorageService(open_settings)
    eq("auth_enabled=false 时不校验令牌", open_service.upload(token="whatever", **common).status, 200)

    # 别名：解析服务侧的名字也要能配上
    alias = load_settings({"INTERNAL_IMAGE_UPLOAD_TOKEN": "alias-token"})
    eq("INTERNAL_IMAGE_UPLOAD_TOKEN 作为兼容别名生效", alias.internal_token, "alias-token")
    eq("主名优先于别名", load_settings({"STORAGE_INTERNAL_TOKEN": "main", "INTERNAL_IMAGE_UPLOAD_TOKEN": "alias"}).internal_token, "main")
    eq("空的主名回落别名", load_settings({"STORAGE_INTERNAL_TOKEN": "", "INTERNAL_IMAGE_UPLOAD_TOKEN": "alias"}).internal_token, "alias")
    eq("两者都空 → 用与解析服务一致的默认令牌", load_settings({"STORAGE_INTERNAL_TOKEN": ""}).internal_token, DEFAULT_INTERNAL_TOKEN)
    eq("INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED=false 作为别名生效", load_settings({"INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED": "false"}).auth_enabled, False)
    eq("IMAGE_STORAGE_MAX_BYTES 作为别名生效", load_settings({"IMAGE_STORAGE_MAX_BYTES": "123"}).max_upload_bytes, 123)
    eq("IMAGE_STORAGE_TIMEOUT 作为别名生效", load_settings({"IMAGE_STORAGE_TIMEOUT": "7"}).backend_timeout_s, 7.0)


# --------------------------------------------------------------------------- #
# 5. SigV4（AWS 官方向量）
# --------------------------------------------------------------------------- #
AWS_TEST_ACCESS_KEY = "AKIDEXAMPLE"
AWS_TEST_SECRET_KEY = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
AWS_TEST_AMZ_DATE = "20150830T123600Z"
AWS_TEST_HOST = "example.amazonaws.com"
AWS_GET_VANILLA_SIGNATURE = "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"


def test_sigv4() -> None:
    print("\n-- 5. SigV4 签名（AWS 官方测试套件 get-vanilla 向量）--")
    headers = {"Host": AWS_TEST_HOST, "X-Amz-Date": AWS_TEST_AMZ_DATE}
    signed = sign_v4(
        method="GET",
        canonical_uri="/",
        query="",
        headers=headers,
        access_key=AWS_TEST_ACCESS_KEY,
        secret_key=AWS_TEST_SECRET_KEY,
        region="us-east-1",
        amz_date=AWS_TEST_AMZ_DATE,
        payload_hash=EMPTY_SHA256,
        service="service",
    )
    eq(
        "get-vanilla 签名 = AWS 官方期望值",
        signed.signature,
        AWS_GET_VANILLA_SIGNATURE,
    )
    eq("签名算法前缀", signed.authorization.split(" ")[0], "AWS4-HMAC-SHA256")
    eq("Credential 作用域", signed.scope, "20150830/us-east-1/service/aws4_request")
    eq("SignedHeaders 升序", signed.signed_headers, ("host", "x-amz-date"))
    check(
        "Authorization 三段齐全",
        "Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request" in signed.authorization
        and "SignedHeaders=host;x-amz-date" in signed.authorization
        and f"Signature={AWS_GET_VANILLA_SIGNATURE}" in signed.authorization,
        signed.authorization,
    )
    eq(
        "canonical request 逐行可复算（空查询串留空行）",
        signed.canonical_request,
        "GET\n/\n\n"
        f"host:{AWS_TEST_HOST}\n"
        f"x-amz-date:{AWS_TEST_AMZ_DATE}\n\n"
        "host;x-amz-date\n"
        f"{EMPTY_SHA256}",
    )

    # 独立复算：照规范用一段**不调用 sign_v4** 的直白实现再算一遍
    creq_hash = hashlib.sha256(signed.canonical_request.encode("utf-8")).hexdigest()
    sts = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            AWS_TEST_AMZ_DATE,
            "20150830/us-east-1/service/aws4_request",
            creq_hash,
        ]
    )
    key = f"AWS4{AWS_TEST_SECRET_KEY}".encode()
    for part in ("20150830", "us-east-1", "service", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    independent = hmac.new(key, sts.encode(), hashlib.sha256).hexdigest()
    eq("独立实现复算出同一个签名", independent, signed.signature)
    eq("string_to_sign 与实现的中间量一致", signed.string_to_sign, sts)
    eq("signing_key 与独立实现一致", signing_key(AWS_TEST_SECRET_KEY, "20150830", "us-east-1", "service"), key)

    # 参数敏感性：改任一输入签名都必须变
    variants = {
        "换 region": dict(region="eu-west-1"),
        "换 service": dict(service="s3"),
        "换密钥": dict(secret_key="other"),
        "换时间": dict(amz_date="20150830T123601Z"),
    }
    for label, patch in variants.items():
        args = dict(
            method="GET",
            canonical_uri="/",
            query="",
            headers=headers,
            access_key=AWS_TEST_ACCESS_KEY,
            secret_key=AWS_TEST_SECRET_KEY,
            region="us-east-1",
            amz_date=AWS_TEST_AMZ_DATE,
            payload_hash=EMPTY_SHA256,
            service="service",
        )
        args.update(patch)
        check(f"签名随{label}变化", sign_v4(**args).signature != AWS_GET_VANILLA_SIGNATURE)

    # 端点解析
    eq("无 scheme + secure=False", parse_endpoint("127.0.0.1:9000", secure=False), ("http", "127.0.0.1", 9000, ""))
    eq("带 scheme 覆盖 secure", parse_endpoint("https://minio.internal", secure=False), ("https", "minio.internal", 443, ""))
    eq("默认端口", parse_endpoint("s3.example.com", secure=True), ("https", "s3.example.com", 443, ""))
    eq("带基础路径", parse_endpoint("https://gw.example.com/s3", secure=True), ("https", "gw.example.com", 443, "/s3"))
    eq("IPv6", parse_endpoint("[::1]:9000", secure=False), ("http", "[::1]", 9000, ""))
    eq("查询串编码排序", canonical_query_string({"b": "2", "a": "1 2"}), "a=1%202&b=2")
    eq("路径编码保留斜杠", uri_encode("/a b/c.png", encode_slash=False), "/a%20b/c.png")
    for bad_endpoint in ("", "http://", "host:notaport", "host:99999"):
        try:
            parse_endpoint(bad_endpoint, secure=False)
            check(f"端点非法时报可读错 {bad_endpoint!r}", False, "没有抛错")
        except StorageConfigError as ex:
            check(f"端点非法时报可读错 {bad_endpoint!r}", True, str(ex)[:60])

    # 后端组装：URL / Host / 签名头
    settings = make_settings(
        backend="minio",
        minio_endpoint="127.0.0.1:9000",
        minio_access_key="minioadmin",
        minio_secret_key="minioadmin",
        minio_bucket="images",
        minio_secure=False,
        minio_region="us-east-1",
        minio_path_style=True,
        minio_prefix="",
    )
    backend = get_backend(settings)
    check("minio 后端类型", isinstance(backend, S3Backend))
    eq("path-style 桶名进逻辑桶", backend.bucket, "images")
    eq("path-style URL", backend.object_url("images/a.png"), "http://127.0.0.1:9000/images/images/a.png")
    url, req_headers = backend._signed_headers("PUT", "images/a.png", body=b"hello")
    eq("签名用的 Host 与请求一致", req_headers["Host"], "127.0.0.1:9000")
    check(
        "Authorization 结构可解析",
        req_headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=minioadmin/")
        and "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date" in req_headers["Authorization"]
        and len(req_headers["Authorization"].split("Signature=")[-1]) == 64,
        req_headers["Authorization"],
    )
    check(
        "payload 哈希进了签名（body 变了签名就变）",
        backend._signed_headers("PUT", "images/a.png", body=b"hello")[1]["Authorization"]
        != backend._signed_headers("PUT", "images/a.png", body=b"hello2")[1]["Authorization"],
    )
    check("prefix 参与对象键", get_backend(make_settings(**{**dataclasses.asdict(settings), "minio_prefix": "p1"})).object_key("a.png") == "p1/a.png")

    vhost = get_backend(dataclasses.replace(settings, minio_path_style=False))
    eq("virtual-host URL", vhost.object_url("a.png"), "http://127.0.0.1:9000/a.png")
    eq("virtual-host Host", vhost._signed_headers("GET", "a.png")[1]["Host"], "images.127.0.0.1:9000")


# --------------------------------------------------------------------------- #
# 6. OSS 签名
# --------------------------------------------------------------------------- #
def test_oss_signature() -> None:
    print("\n-- 6. OSS 原生签名（格式 + 独立复算）--")
    args = dict(
        method="PUT",
        access_key_id="AKID_OSS_TEST",
        access_key_secret="SECRET_OSS_TEST",
        bucket="examplebucket",
        key="images/a.png",
        content_type="image/png",
        content_md5="",
        headers={"x-oss-forbid-overwrite": "true"},
        date="Thu, 17 Nov 2005 18:49:58 GMT",
    )
    signed = oss_sign(**args)

    check("Authorization 形如 OSS <ak>:<base64>", signed.authorization.startswith("OSS AKID_OSS_TEST:"), signed.authorization)
    body_part = signed.authorization.split(":", 1)[1]
    try:
        decoded = base64.b64decode(body_part, validate=True)
        check("签名是合法 base64（20 字节 HMAC-SHA1）", len(decoded) == 20, f"len={len(decoded)}")
    except Exception as ex:  # noqa: BLE001
        check("签名是合法 base64（20 字节 HMAC-SHA1）", False, str(ex))

    eq(
        "StringToSign 逐行符合官方公式",
        signed.string_to_sign,
        "PUT\n"
        "\n"
        "image/png\n"
        "Thu, 17 Nov 2005 18:49:58 GMT\n"
        "x-oss-forbid-overwrite:true\n"
        "/examplebucket/images/a.png",
    )
    eq("CanonicalizedOSSHeaders 只收 x-oss-*", signed.canonicalized_oss_headers, "x-oss-forbid-overwrite:true\n")
    eq("CanonicalizedResource", signed.canonicalized_resource, "/examplebucket/images/a.png")

    # 独立复算：不调用 oss_sign/oss_authorization，照官方公式重写一遍
    independent_sts = oss_string_to_sign(
        method="PUT",
        content_md5="",
        content_type="image/png",
        date="Thu, 17 Nov 2005 18:49:58 GMT",
        canonicalized_oss_headers=oss_canonicalized_headers({"x-oss-forbid-overwrite": "true"}),
        canonicalized_resource=oss_canonicalized_resource("examplebucket", "images/a.png"),
    )
    independent_sig = base64.b64encode(
        hmac.new(b"SECRET_OSS_TEST", independent_sts.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    eq("独立实现复算出同一个签名", body_part, independent_sig)
    eq("独立实现的 StringToSign 与实现一致", independent_sts, signed.string_to_sign)
    eq(
        "oss_authorization 单点函数可用",
        oss_authorization("AKID_OSS_TEST", "SECRET_OSS_TEST", independent_sts),
        signed.authorization,
    )

    # 确定性 + 敏感性
    eq("同输入签名稳定", oss_sign(**args).authorization, signed.authorization)
    for label, patch in {
        "换密钥": dict(access_key_secret="OTHER"),
        "换对象": dict(key="images/b.png"),
        "换时间": dict(date="Fri, 18 Nov 2005 18:49:58 GMT"),
        "换方法": dict(method="DELETE"),
        "换 content-type": dict(content_type="application/octet-stream"),
        "换 x-oss 头": dict(headers={"x-oss-forbid-overwrite": "false"}),
    }.items():
        merged = dict(args)
        merged.update(patch)
        check(f"OSS 签名随{label}变化", oss_sign(**merged).signature != signed.signature)

    eq(
        "x-oss 头按名排序",
        oss_canonicalized_headers({"x-oss-b": "2", "x-oss-a": "1", "Content-Type": "x"}),
        "x-oss-a:1\nx-oss-b:2\n",
    )
    eq("非 x-oss 头不进 CanonicalizedOSSHeaders", oss_canonicalized_headers({"Date": "x", "Host": "y"}), "")
    eq(
        "子资源排序拼接",
        oss_canonicalized_resource("b", "k", subresources={"acl": "", "x": "1"}),
        "/b/k?acl=&x=1",
    )

    # 后端组装：bucket 进子域、不重复
    settings = make_settings(
        backend="oss",
        oss_endpoint="oss-cn-hangzhou.aliyuncs.com",
        oss_access_key_id="ak",
        oss_access_key_secret="sk",
        oss_bucket="mybucket",
        oss_secure=True,
        oss_prefix="imgs",
    )
    backend = get_backend(settings)
    check("oss 原生后端类型", isinstance(backend, OssBackend))
    eq("OSS Host = bucket 子域", backend.host_header, "mybucket.oss-cn-hangzhou.aliyuncs.com")
    eq("OSS URL", backend.object_url("a.png"), "https://mybucket.oss-cn-hangzhou.aliyuncs.com/imgs/a.png")
    eq("OSS 逻辑桶名", backend.bucket, "mybucket")
    eq("describe 里给的是不带桶名的原始端点", backend.describe()["endpoint"], "https://oss-cn-hangzhou.aliyuncs.com")
    check(
        "OSS 请求基准 URL 打在 bucket 子域上",
        backend.endpoint_url.startswith("https://mybucket.oss-cn-hangzhou.aliyuncs.com"),
        backend.endpoint_url,
    )

    already = get_backend(dataclasses.replace(settings, oss_endpoint="mybucket.oss-cn-hangzhou.aliyuncs.com"))
    eq("端点已含桶名时不重复拼", already.host_header, "mybucket.oss-cn-hangzhou.aliyuncs.com")

    s3_compat = get_backend(
        dataclasses.replace(
            settings,
            oss_s3_compatible=True,
            oss_endpoint="s3.oss-cn-hangzhou.aliyuncs.com",
        )
    )
    check("S3 兼容模式复用 SigV4 实现", isinstance(s3_compat, S3Backend))
    eq("S3 兼容模式下名字仍是 oss", s3_compat.name, "oss")
    eq("S3 兼容模式下逻辑桶名", s3_compat.bucket, "mybucket")
    check(
        "S3 兼容模式用 AWS4-HMAC-SHA256 且作用域含 oss 区域",
        "AWS4-HMAC-SHA256" in s3_compat._signed_headers("PUT", "a.png", body=b"x")[1]["Authorization"],
    )


# --------------------------------------------------------------------------- #
# 7. 后端切换：缺参数必须给可读报错
# --------------------------------------------------------------------------- #
def test_backend_switch(tmp: Path) -> None:
    print("\n-- 7. 后端切换与配置报错（可读，不是 KeyError）--")

    cases = [
        ("minio 缺全部参数", {"STORAGE_BACKEND": "minio"}, ["STORAGE_MINIO_ENDPOINT", "STORAGE_MINIO_ACCESS_KEY", "STORAGE_MINIO_SECRET_KEY"]),
        ("minio 只缺密钥", {"STORAGE_BACKEND": "minio", "STORAGE_MINIO_ENDPOINT": "127.0.0.1:9000", "STORAGE_MINIO_ACCESS_KEY": "ak", "STORAGE_MINIO_BUCKET": "b"}, ["STORAGE_MINIO_SECRET_KEY"]),
        ("oss 缺全部参数", {"STORAGE_BACKEND": "oss"}, ["STORAGE_OSS_ENDPOINT", "STORAGE_OSS_ACCESS_KEY_ID", "STORAGE_OSS_ACCESS_KEY_SECRET"]),
    ]
    for label, env, expected_names in cases:
        settings = load_settings(env)
        try:
            get_backend(settings)
            check(f"{label} → 必须抛 StorageConfigError", False, "没有抛错")
            continue
        except StorageConfigError as ex:
            message = str(ex)
            check(f"{label} → StorageConfigError（不是 KeyError/TypeError）", True, message[:80])
            missing = [name for name in expected_names if name not in message]
            check(f"{label} → 报错点名了缺失的环境变量", not missing, f"未点名: {missing}")
        except Exception as ex:  # noqa: BLE001
            check(f"{label} → StorageConfigError（不是 KeyError/TypeError）", False, f"{type(ex).__name__}: {ex}")

    # 未知后端名
    try:
        get_backend(load_settings({"STORAGE_BACKEND": "hdfs"}))
        check("未知后端 → 可读报错并列出可选值", False, "没有抛错")
    except StorageConfigError as ex:
        check("未知后端 → 可读报错并列出可选值", "local" in str(ex) and "minio" in str(ex) and "oss" in str(ex), str(ex))

    # oss + S3 兼容模式也要求同样的必填项
    try:
        get_backend(load_settings({"STORAGE_BACKEND": "oss", "STORAGE_OSS_S3_COMPATIBLE": "true"}))
        check("oss(S3 兼容) 缺参数 → 报错说明是兼容模式", False, "没有抛错")
    except StorageConfigError as ex:
        check("oss(S3 兼容) 缺参数 → 报错说明是兼容模式", "S3_COMPATIBLE" in str(ex), str(ex))

    # 运行期：provider 惰性构造 + 服务返回 503 而不是崩
    provider = BackendProvider(load_settings({"STORAGE_BACKEND": "minio"}))
    try:
        provider.get()
        check("BackendProvider.get() 抛 StorageConfigError", False, "没有抛错")
    except StorageConfigError:
        check("BackendProvider.get() 抛 StorageConfigError", True)
    detail = provider.describe()
    eq("describe() 标出可用性", detail["available"], False)
    check("describe() 带可读原因", "STORAGE_MINIO_ENDPOINT" in str(detail.get("error")), str(detail.get("error"))[:80])
    check("last_error 可读", provider.last_error is not None and "缺少必填配置" in str(provider.last_error))

    service = StorageService(load_settings({"STORAGE_BACKEND": "minio"}))
    result = service.upload(
        data=PNG_BYTES, filename="a.png", content_type="image/png",
        document_id="doc-1", source_type="t", source_ref="r", sha256=PNG_SHA,
        token=DEFAULT_INTERNAL_TOKEN,  # 鉴权先过，才轮到"后端不可用"
    )
    eq("配置不可用时上传 → 503（客户端可重试）", result.status, 503)
    eq("配置不可用时 code=storage_config_error", result.code, "storage_config_error")
    check("503 响应含可读原因", "STORAGE_MINIO" in str(result.payload["image_upload_error"]))

    # 配置校验能挑出"看着像但解析不了"的值
    problems = check_config(load_settings({"STORAGE_MINIO_SECURE": "maybe", "STORAGE_PORT": "abc"}))
    text = " | ".join(problems)
    check("非布尔值被点名", "STORAGE_MINIO_SECURE" in text, text[:120])
    check("非整数端口被点名", "STORAGE_PORT" in text, text[:120])
    problems = check_config(load_settings({"STORAGE_KEY_TEMPLATE": "images/{unknown}{suffix}"}))
    check("模板未知占位符被点名", any("未知占位符" in p for p in problems), str(problems))
    problems = check_config(load_settings({"STORAGE_KEY_TEMPLATE": "/abs/{sha256}"}))
    check("模板绝对路径被点名", any("绝对路径" in p for p in problems), str(problems))
    problems = check_config(load_settings({"STORAGE_PORT": "70000"}))
    check("端口越界被点名", any("65535" in p for p in problems), str(problems))
    problems = check_config(load_settings({"STORAGE_AUTH_ENABLED": "true", "STORAGE_INTERNAL_TOKEN": ""}))
    eq("默认令牌非空 → 不报 token 缺失", any("INTERNAL_TOKEN 为空" in p for p in problems), False)

    # 启动入口 --check：配置错 → 退出码 2 + stderr 有可读原因；配置对 → 0
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        code = server_main(["--check", "--backend", "minio"])
    eq("--check 遇到缺配置 → 退出码 2", code, 2)
    check("--check 把缺失变量打到 stderr", "STORAGE_MINIO_ENDPOINT" in buffer.getvalue(), buffer.getvalue()[:160])

    local_root = tmp / "switch-local"
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = server_main(["--check", "--backend", "local", "--port", "10020"])
    eq("--check 本地后端 → 退出码 0", code, 0)
    check("--check 打印后端自描述", "backend" in buffer.getvalue(), buffer.getvalue()[:160])

    # 可选 pydantic：装了要能过、没装也要能跑
    settings = load_settings({})
    problems = validate_payload(settings.as_payload())
    eq("validate_payload 对默认配置无问题", problems, [])
    if pydantic_available():
        check("本机装了 pydantic（可选依赖被真正使用）", True, "pydantic 可用")
        broken = dict(settings.as_payload())
        broken.pop("bucket_typo", None)
        broken["port"] = "not-int"
        check("pydantic 形状校验能抓到类型错误", bool(validate_payload(broken)))
    else:
        check("没装 pydantic 也能跑（保护性导入）", True, "本机无 pydantic，已回退手写校验")
    check("本地后端构造正常（默认配置开箱可用）", isinstance(get_backend(load_settings({"STORAGE_LOCAL_ROOT": str(tmp)})), LocalBackend))


# --------------------------------------------------------------------------- #
# 8. 契约兼容
# --------------------------------------------------------------------------- #
_CONTRACT_TOKENS = [
    'files={',
    '"file": (filename, data, mime_type)',
    '"document_id": document_id',
    '"source_type": source_type',
    '"source_ref": source_ref',
    '"sha256": digest',
    'headers["X-Internal-Token"] = token',
    'data_payload.get("bucket")',
    'data_payload.get("path") or data_payload.get("object_name")',
    'data_payload.get("sha256")',
    'data_payload.get("size")',
    'data_payload.get("mime_type")',
    'if "object_created" in data_payload',
    'if "object_existed" in data_payload',
    'str(payload.get("code")) != "0000"',
    '"bucket": bucket',
    '"object_name": object_name',
    'response.raise_for_status()',
    "image_upload_status",
    "image_minio_bucket",
    "image_minio_path",
    "image_upload_error",
]


def test_contract_guard() -> None:
    print("\n-- 8a. 源码级契约守卫（字段不是我们发明的）--")
    source = (
        ROOT.parent / "parse-service" / "app" / "core" / "img_service" / "image_uploader.py"
    )
    if not source.is_file():
        check("找得到解析器源码（契约基准）", False, str(source))
        return
    text = source.read_text(encoding="utf-8", errors="replace")
    check("读到了解析器源码", len(text) > 5000, f"{len(text)} 字符 / {source.name}")
    missing = [token for token in _CONTRACT_TOKENS if token not in text]
    check("解析器源码里逐条命中契约片段", not missing, f"缺失: {missing}")

    storage_config = (
        ROOT.parent / "parse-service" / "app" / "core" / "utils" / "config" / "storage_config.py"
    )
    if storage_config.is_file():
        config_text = storage_config.read_text(encoding="utf-8", errors="replace")
        for name in (
            "IMAGE_STORAGE_API_URL",
            "IMAGE_STORAGE_DELETE_API_URL",
            "INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED",
            "INTERNAL_IMAGE_UPLOAD_TOKEN",
            "IMAGE_STORAGE_TIMEOUT",
            "IMAGE_STORAGE_MAX_BYTES",
        ):
            check(f"配置基准含 {name}", name in config_text)


def test_contract_live(tmp: Path) -> None:
    print("\n-- 8b. 契约兼容：照源码字段发真实 multipart（真 socket）--")
    root = tmp / "contract"
    settings = make_settings(
        local_root=str(root),
        host="127.0.0.1",
        auth_enabled=True,
        internal_token=DEFAULT_INTERNAL_TOKEN,
        dedup=True,
        key_template="images/{document_id}/{sha256}{suffix}",
        max_upload_bytes=20 * 1024 * 1024,
    )
    # 源码 _post_image_upload 的 data 字段，逐字照抄
    fields = {
        "document_id": "doc-42",
        "source_type": "pdf_figure",
        "source_ref": "page-3-fig-2",
        "sha256": PNG_SHA,
    }
    expected_key = f"images/doc-42/{PNG_SHA}.png"

    with LiveServer(settings) as live:
        response = live.post_multipart(
            settings.upload_path,
            filename="figure.png",
            data=PNG_BYTES,
            content_type="image/png",
            fields=fields,
            token=DEFAULT_INTERNAL_TOKEN,
        )
        eq("上传 HTTP 200", response.status, 200)
        payload = response.json()
        eq("code=0000", payload.get("code"), "0000")

        data = payload.get("data")
        check("data 是对象", isinstance(data, dict))
        data = data if isinstance(data, dict) else {}
        eq("data.bucket（解析器 L315 读它）", data.get("bucket"), "local")
        eq("data.path（L316 读它）", data.get("path"), expected_key)
        eq("data.object_name（L316 的兜底键）", data.get("object_name"), expected_key)
        eq("data.sha256（L328）", data.get("sha256"), PNG_SHA)
        eq("data.size（L329）", data.get("size"), len(PNG_BYTES))
        eq("data.mime_type（L330）", data.get("mime_type"), "image/png")
        eq("data.object_created（L335-336，回滚判定）", data.get("object_created"), True)
        eq("data.object_existed（L337-338）", data.get("object_existed"), False)

        allowed = {
            "image_upload_status",
            "image_minio_bucket",
            "image_minio_path",
            "image_upload_error",
        }
        check(
            "白名单字段在响应里都有（image_upload_status/bucket/path/error）",
            allowed.issubset(payload.keys()),
            f"缺 {sorted(allowed - set(payload.keys()))}",
        )
        eq("image_upload_status=success", payload.get("image_upload_status"), "success")
        eq("image_minio_bucket=逻辑桶名 local", payload.get("image_minio_bucket"), "local")
        eq("image_minio_path=相对键", payload.get("image_minio_path"), expected_key)
        eq("image_upload_error=None", payload.get("image_upload_error"), None)
        eq("额外字段 storage_backend", payload.get("storage_backend"), "local")
        check("额外字段 url 存在（未配前缀时为空串）", payload.get("url") == "", repr(payload.get("url")))

        path_text = str(data.get("path"))
        check("path 是相对键（不泄漏绝对路径）", not path_text.startswith("/") and ":" not in path_text and str(root) not in path_text, path_text)

        stored = root / expected_key
        check("文件真的落盘", stored.is_file(), str(stored))
        eq("落盘内容一致", stored.read_bytes(), PNG_BYTES)
        eq("没有残留临时文件", count_tmp_files(root), 0)

        # 二次上传（同 sha256）→ 去重
        again = live.post_multipart(
            settings.upload_path, filename="figure.png", data=PNG_BYTES,
            content_type="image/png", fields=fields, token=DEFAULT_INTERNAL_TOKEN,
        ).json()
        eq("二次上传 object_existed=true", again["data"]["object_existed"], True)
        eq("二次上传 object_created=false", again["data"]["object_created"], False)
        eq("二次上传 path 不变", again["data"]["path"], expected_key)

        # 文件段在前也要能解析（顺序无关）
        reordered = live.post_multipart(
            settings.upload_path, filename="figure.png", data=PNG_BYTES,
            content_type="image/png", fields={"document_id": "doc-43", "sha256": PNG_SHA,
                                             "source_type": "docx_image", "source_ref": "r"},
            token=DEFAULT_INTERNAL_TOKEN, file_first=True, boundary="----anotherBoundary4242",
        )
        eq("file 段在前的 multipart 也能解析", reordered.status, 200)
        eq("file 段在前时键正确", reordered.json()["data"]["path"], f"images/doc-43/{PNG_SHA}.png")

        # page / bbox 只能回显（客户端本地补进 metadata）
        with_box = live.post_multipart(
            settings.upload_path, filename="f.png", data=PNG_BYTES, content_type="image/png",
            fields={**fields, "page": "3", "bbox": "1,2,3,4"}, token=DEFAULT_INTERNAL_TOKEN,
        ).json()
        eq("随表单传 page 时回显", with_box.get("page"), 3)
        eq("随表单传 bbox 时回显", with_box.get("bbox"), [1.0, 2.0, 3.0, 4.0])
        no_box = live.post_multipart(
            settings.upload_path, filename="f.png", data=PNG_BYTES, content_type="image/png",
            fields={"document_id": "doc-44", "sha256": PNG_SHA}, token=DEFAULT_INTERNAL_TOKEN,
        ).json()
        check("不传 page/bbox 时不伪造（客户端本地补）", "page" not in no_box and "bbox" not in no_box)

        # 失败面：鉴权 / 缺字段 / 损坏的 multipart / 穿越 / sha 不符
        eq("错误令牌 → HTTP 401", live.post_multipart(
            settings.upload_path, filename="f.png", data=PNG_BYTES, content_type="image/png",
            fields=fields, token="nope").status, 401)
        eq("缺 document_id → 400", live.post_multipart(
            settings.upload_path, filename="f.png", data=PNG_BYTES, content_type="image/png",
            fields={"sha256": PNG_SHA}, token=DEFAULT_INTERNAL_TOKEN).json()["code"], "missing_document_id")
        bad_ct = live.request(
            "POST", settings.upload_path, b"not multipart at all",
            {"Content-Type": "application/octet-stream", "X-Internal-Token": DEFAULT_INTERNAL_TOKEN},
        )
        eq("非 multipart → 400", bad_ct.status, 400)
        eq("非 multipart → code=invalid_multipart", bad_ct.json()["code"], "invalid_multipart")
        traversal = live.post_multipart(
            settings.upload_path, filename="f.png", data=PNG_BYTES, content_type="image/png",
            fields={**fields, "document_id": "../../etc/evil"}, token=DEFAULT_INTERNAL_TOKEN,
        )
        eq("document_id 穿越 → 400", traversal.status, 400)
        eq("document_id 穿越 → code=invalid_object_key", traversal.json()["code"], "invalid_object_key")
        check("穿越请求没有在 root 外写文件", not (tmp / "etc").exists() and not (ROOT.parent / "etc").exists())
        mismatch = live.post_multipart(
            settings.upload_path, filename="f.png", data=PNG_BYTES, content_type="image/png",
            fields={**fields, "sha256": "1" * 64}, token=DEFAULT_INTERNAL_TOKEN,
        )
        eq("sha256 不符 → 400", mismatch.status, 400)
        eq("sha256 不符 → code=sha256_mismatch", mismatch.json()["code"], "sha256_mismatch")

        # 删除契约（JSON 体，字段与 _post_image_delete 一致）
        delete_payload = {
            "document_id": "doc-42",
            "bucket": "local",
            "object_name": expected_key,
            "source_type": "pdf_figure",
            "source_ref": "page-3-fig-2",
        }
        deleted = live.post_json(settings.delete_path, delete_payload, token=DEFAULT_INTERNAL_TOKEN)
        eq("删除 HTTP 200", deleted.status, 200)
        eq("删除 code=0000（_decode_delete_response 只看这个）", deleted.json().get("code"), "0000")
        eq("删除 data.deleted=True", deleted.json()["data"]["deleted"], True)
        check("删除后文件消失", not stored.exists())

        idempotent = live.post_json(settings.delete_path, delete_payload, token=DEFAULT_INTERNAL_TOKEN)
        eq("重复删除仍返回 200/0000（幂等）", (idempotent.status, idempotent.json().get("code")), (200, "0000"))
        eq("重复删除 deleted=False", idempotent.json()["data"]["deleted"], False)

        mismatch_bucket = live.post_json(
            settings.delete_path, {**delete_payload, "bucket": "images"}, token=DEFAULT_INTERNAL_TOKEN
        )
        eq("bucket 与当前后端不符 → 409", mismatch_bucket.status, 409)
        eq("bucket 不符 → code=bucket_mismatch", mismatch_bucket.json()["code"], "bucket_mismatch")
        eq("删除接口错误令牌 → 401", live.post_json(settings.delete_path, delete_payload, token="x").status, 401)
        eq("删除缺少 document_id → 400", live.post_json(
            settings.delete_path, {"object_name": expected_key, "bucket": "local"},
            token=DEFAULT_INTERNAL_TOKEN).json()["code"], "missing_document_id")
        eq("删除请求体非 JSON → 400", live.request(
            "POST", settings.delete_path, b"{not json",
            {"Content-Type": "application/json", "X-Internal-Token": DEFAULT_INTERNAL_TOKEN}).json()["code"], "invalid_json")
        eq("path 作为 object_name 的别名可用", live.post_json(
            settings.delete_path,
            {"document_id": "doc-43", "bucket": "local", "path": f"images/doc-43/{PNG_SHA}.png"},
            token=DEFAULT_INTERNAL_TOKEN).status, 200)

        # 探活 / 静态页 / 方法 / 路由
        health = live.get("/health")
        eq("GET /health → 200", health.status, 200)
        health_json = health.json()
        eq("health.backend.available=True", health_json["backend"]["available"], True)
        eq("health.settings.backend=local", health_json["settings"]["backend"], "local")
        check(
            "/health 不回显令牌",
            DEFAULT_INTERNAL_TOKEN not in json.dumps(health_json),
            "令牌没有出现在 /health",
        )
        check(
            "/health 不回显密钥字段（只给 *_configured 布尔位）",
            "secret" not in json.dumps(health_json, ensure_ascii=False).lower()
            or "secret_key_configured" in json.dumps(health_json),
            "密钥值不外泄",
        )
        eq("GET / 返回说明页", live.get("/").status, 200)
        eq("GET 上传路由 → 405", live.get(settings.upload_path).status, 405)
        eq("未知路由 POST → 404", live.post_json("/nope", {}).json()["code"], "not_found")

        # 超限：另起一个小限额的实例
        small = make_settings(
            local_root=str(tmp / "small"), host="127.0.0.1",
            auth_enabled=False, max_upload_bytes=64,
        )
        with LiveServer(small) as small_live:
            too_big = small_live.post_multipart(
                small.upload_path, filename="big.png", data=PNG_BYTES, content_type="image/png",
                fields={"document_id": "doc-1", "sha256": PNG_SHA},
            )
            eq("超过 STORAGE_MAX_UPLOAD_BYTES → 413", too_big.status, 413)
            eq("超限 → code=image_too_large", too_big.json().get("code"), "image_too_large")

        # 路由归类工具
        eq("parse_request_target(upload)", parse_request_target(settings.upload_path, settings), "upload")
        eq("parse_request_target(delete)", parse_request_target(settings.delete_path, settings), "delete")
        eq("parse_request_target(health)", parse_request_target("/health", settings), "health")
        eq("parse_request_target(other)", parse_request_target("/x", settings), "other")


def test_multipart_parser() -> None:
    print("\n-- 8c. multipart 解析器单元（含边界情形）--")
    boundary = "----b123"
    body = build_multipart(
        filename="a.png", data=PNG_BYTES, content_type="image/png",
        fields={"document_id": "d1", "sha256": PNG_SHA}, boundary=boundary,
    )
    parts = parse_multipart(f"multipart/form-data; boundary={boundary}", body)
    eq("解析出 3 个字段", sorted(parts.keys()), ["document_id", "file", "sha256"])
    eq("file 内容逐字节一致", parts["file"].data, PNG_BYTES)
    eq("file.filename", parts["file"].filename, "a.png")
    eq("file.content_type", parts["file"].content_type, "image/png")
    eq("普通字段值", parts["document_id"].data, b"d1")
    check("二进制内容没有被 CRLF 吃掉", len(parts["file"].data) == len(PNG_BYTES))

    # 以 CRLF 结尾的二进制内容不能被吞
    tricky = b"line1\r\nline2\r\n"
    parts2 = parse_multipart(
        f"multipart/form-data; boundary={boundary}",
        build_multipart(filename="t.bin", data=tricky, content_type="application/octet-stream",
                        fields={"document_id": "d"}, boundary=boundary),
    )
    eq("以 CRLF 结尾的二进制内容完整", parts2["file"].data, tricky)

    # 带引号的 filename 与 filename*
    quoted = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="图 1.png"\r\n'
        f"Content-Type: image/png\r\n\r\n".encode("utf-8")
        + PNG_BYTES
        + f"\r\n--{boundary}--\r\n".encode()
    )
    parts3 = parse_multipart(f"multipart/form-data; boundary={boundary}", quoted)
    eq("带空格/中文的 filename 原样带出", parts3["file"].filename, "图 1.png")

    for bad_content_type in ("application/json", "multipart/form-data", ""):
        try:
            parse_multipart(bad_content_type, body)
            check(f"缺 boundary/类型错 → 报错（{bad_content_type!r}）", False, "没有抛错")
        except Exception as ex:  # noqa: BLE001
            check(f"缺 boundary/类型错 → 报错（{bad_content_type!r}）", True, type(ex).__name__)
    try:
        parse_multipart(f"multipart/form-data; boundary={boundary}", b"--wrong--\r\n")
        check("找不到 boundary → 报错", False, "没有抛错")
    except Exception as ex:  # noqa: BLE001
        check("找不到 boundary → 报错", True, type(ex).__name__)


# --------------------------------------------------------------------------- #
# 9. purpose=document：第二条键模板（控制台的文档走这条）
# --------------------------------------------------------------------------- #
_LEGACY_IMAGE_KEYS = [
    "bucket",
    "etag",
    "mime_type",
    "object_created",
    "object_existed",
    "object_name",
    "path",
    "sha256",
    "size",
    "storage_backend",
    "url",
]


def test_document_purpose(tmp: Path) -> None:
    print("\n-- 9. purpose=document（新增键模板；不传 purpose 时逐字节等价）--")
    root = tmp / "purpose"
    settings = make_settings(local_root=str(root), dedup=True)
    service = StorageService(settings)

    # ---- 默认模板与选择逻辑 ----
    defaults = load_settings({})
    eq(
        "默认文档键模板",
        defaults.document_key_template,
        "documents/{document_id}/{sha256}{suffix}",
    )
    eq(
        "默认图片键模板不变",
        defaults.key_template,
        "images/{document_id}/{sha256}{suffix}",
    )
    eq(
        "template_for_purpose('') 走图片模板",
        defaults.template_for_purpose(""),
        "images/{document_id}/{sha256}{suffix}",
    )
    eq(
        "template_for_purpose('image') 走图片模板",
        defaults.template_for_purpose("image"),
        "images/{document_id}/{sha256}{suffix}",
    )
    eq(
        "template_for_purpose('document') 走文档模板",
        defaults.template_for_purpose("document"),
        "documents/{document_id}/{sha256}{suffix}",
    )
    eq(
        "环境变量可覆盖文档模板",
        load_settings({"STORAGE_DOCUMENT_KEY_TEMPLATE": "obj/{document_id}{suffix}"}).document_key_template,
        "obj/{document_id}{suffix}",
    )
    eq(
        "自定义文档模板影响 describe_key(purpose=document)",
        StorageService(
            make_settings(document_key_template="docs/{sha256_8}{suffix}")
        ).describe_key("d1", PNG_SHA, filename="a.png", purpose="document"),
        f"docs/{PNG_SHA[:8]}.png",
    )
    eq(
        "describe_key 不传 purpose 仍走图片模板",
        StorageService(defaults).describe_key("d1", PNG_SHA, filename="a.png"),
        f"images/d1/{PNG_SHA}.png",
    )

    # ---- 不传 purpose → 与老版本逐字节等价（键 / 响应 / 去重）----
    legacy_fields = dict(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        document_id="doc-1",
        source_type="pdf_figure",
        source_ref="r1",
        sha256=PNG_SHA,
    )
    legacy = service.upload(token=DEFAULT_INTERNAL_TOKEN, **legacy_fields)
    eq("不传 purpose → HTTP 200", legacy.status, 200)
    eq("不传 purpose → code=0000", legacy.code, "0000")
    eq(
        "不传 purpose → 仍走 images/... 键",
        legacy.payload["data"]["path"],
        f"images/doc-1/{PNG_SHA}.png",
    )
    check(
        "不传 purpose 时顶层没有 purpose 键（响应逐字节等价）",
        "purpose" not in legacy.payload,
    )
    check(
        "不传 purpose 时 data 里没有 purpose 键",
        "purpose" not in legacy.payload["data"],
    )
    eq(
        "不传 purpose 时 data 字段集合与老版本完全一致",
        sorted(legacy.payload["data"].keys()),
        _LEGACY_IMAGE_KEYS,
    )
    legacy_again = service.upload(token=DEFAULT_INTERNAL_TOKEN, **legacy_fields)
    eq("不传 purpose 时去重行为不变（object_existed）", legacy_again.payload["data"]["object_existed"], True)
    eq("不传 purpose 时去重行为不变（object_created）", legacy_again.payload["data"]["object_created"], False)

    # ---- 显式 purpose=image ----
    image = service.upload(token=DEFAULT_INTERNAL_TOKEN, purpose="image", **legacy_fields)
    eq("purpose=image → 同一个 images/... 键", image.payload["data"]["path"], f"images/doc-1/{PNG_SHA}.png")
    eq("purpose=image 顶层回显 purpose", image.payload.get("purpose"), "image")
    eq("purpose=image 的 data.purpose", image.payload["data"]["purpose"], "image")

    # ---- purpose=document ----
    doc = service.upload(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        document_id="doc-1",
        sha256=PNG_SHA,
        token=DEFAULT_INTERNAL_TOKEN,
        purpose="document",
    )
    eq("purpose=document → HTTP 200", doc.status, 200)
    eq("purpose=document → code=0000", doc.code, "0000")
    eq(
        "purpose=document → 走 documents/... 键",
        doc.payload["data"]["path"],
        f"documents/doc-1/{PNG_SHA}.png",
    )
    eq("purpose=document 顶层回显 purpose", doc.payload.get("purpose"), "document")
    eq("purpose=document 的 data.purpose", doc.payload["data"]["purpose"], "document")
    check(
        "文档对象真的落盘（与图片键不在同一前缀）",
        (root / "documents" / "doc-1" / f"{PNG_SHA}.png").is_file(),
    )

    upper = service.upload(
        data=PNG_BYTES,
        filename="figure.png",
        content_type="image/png",
        document_id="doc-1",
        sha256=PNG_SHA,
        token=DEFAULT_INTERNAL_TOKEN,
        purpose="DOCUMENT",
    )
    eq("purpose 大小写不敏感", upper.payload["data"]["path"], f"documents/doc-1/{PNG_SHA}.png")

    blank = service.upload(token=DEFAULT_INTERNAL_TOKEN, purpose="", **legacy_fields)
    eq("purpose='' 等价于不传（走 images/）", blank.payload["data"]["path"], f"images/doc-1/{PNG_SHA}.png")
    check("purpose='' 不回显 purpose（空字段也算没传）", "purpose" not in blank.payload)
    check("purpose='   ' 也不回显 purpose", "purpose" not in service.upload(
        token=DEFAULT_INTERNAL_TOKEN, purpose="   ", **legacy_fields
    ).payload)

    bad = service.upload(token=DEFAULT_INTERNAL_TOKEN, purpose="thumbnail", **legacy_fields)
    eq("未知 purpose → 400", bad.status, 400)
    eq("未知 purpose → code=invalid_purpose", bad.code, "invalid_purpose")
    check(
        "未知 purpose 的可读报错里列出可选值",
        "image" in str(bad.payload["msg"]) and "document" in str(bad.payload["msg"]),
        str(bad.payload["msg"])[:120],
    )

    # ---- 自定义文档模板 ----
    custom = StorageService(
        make_settings(
            local_root=str(root / "custom"),
            document_key_template="docs/{document_id}/{sha256_8}{suffix}",
        )
    )
    custom_result = custom.upload(
        data=PNG_BYTES,
        filename="a.md",
        content_type="text/markdown",
        document_id="d2",
        sha256=PNG_SHA,
        token=DEFAULT_INTERNAL_TOKEN,
        purpose="document",
    )
    eq(
        "自定义文档模板生效",
        custom_result.payload["data"]["path"],
        f"docs/d2/{PNG_SHA[:8]}.md",
    )
    eq(
        "自定义文档模板不影响图片路径",
        custom.upload(
            data=PNG_BYTES, filename="a.png", content_type="image/png",
            document_id="d2", sha256=PNG_SHA, token=DEFAULT_INTERNAL_TOKEN,
        ).payload["data"]["path"],
        f"images/d2/{PNG_SHA}.png",
    )
    # 文档模板里的穿越输入同样被拒（两条模板共用同一套 keys.py 校验）
    traversal = custom.upload(
        data=PNG_BYTES, filename="a.md", content_type="text/markdown",
        document_id="../../etc/evil", sha256=PNG_SHA,
        token=DEFAULT_INTERNAL_TOKEN, purpose="document",
    )
    eq("document purpose 下 document_id 穿越 → 400", traversal.status, 400)
    eq("document purpose 下穿越 → code=invalid_object_key", traversal.code, "invalid_object_key")


# --------------------------------------------------------------------------- #
# 10. 下载端点
# --------------------------------------------------------------------------- #
def test_download(tmp: Path) -> None:
    print("\n-- 10. 下载端点（流式 / 404 / 鉴权 / 桶不一致 / chunked）--")
    root = tmp / "download"
    settings = make_settings(
        local_root=str(root),
        host="127.0.0.1",
        auth_enabled=True,
        internal_token=DEFAULT_INTERNAL_TOKEN,
        dedup=True,
    )
    # ~1.3 MB：远大于 64 KB 分片，用来证明"分多次读"而不是"一次性读进内存"
    big = PNG_BYTES * 20000
    big_sha = hashlib.sha256(big).hexdigest()
    check("测试素材足够大（跨多个分片）", len(big) > 5 * 64 * 1024, f"{len(big)} 字节")

    with LiveServer(settings) as live:
        uploaded = live.post_multipart(
            settings.upload_path,
            filename="big.md",
            data=big,
            content_type="text/markdown",
            fields={"document_id": "doc-dl", "sha256": big_sha, "purpose": "document"},
            token=DEFAULT_INTERNAL_TOKEN,
        )
        eq("上传（purpose=document）成功", uploaded.status, 200)
        key = f"documents/doc-dl/{big_sha}.md"
        eq("落到文档键", uploaded.json()["data"]["path"], key)

        got = live.download(key, token=DEFAULT_INTERNAL_TOKEN)
        eq("下载 HTTP 200", got.status, 200)
        # 内容比对只报长度与摘要：失败时不能把 1.3 MB 二进制打到终端里
        check(
            "下载内容逐字节一致",
            got.body == big,
            f"len={len(got.body)} sha256={hashlib.sha256(got.body).hexdigest()}",
        )
        eq("下载内容的 sha256 与上传一致", hashlib.sha256(got.body).hexdigest(), big_sha)
        eq("Content-Length 明确", got.header("Content-Length"), str(len(big)))
        eq("Content-Type 用存的 mime", got.header("Content-Type"), "text/markdown")
        eq("响应头带回对象键（便于核对）", got.header("X-Object-Key"), key)
        eq("响应头带回逻辑桶名", got.header("X-Object-Bucket"), "local")
        eq("响应头带回后端名", got.header("X-Storage-Backend"), "local")

        # object_name / path 作别名
        alias = live.get(
            f"{settings.download_path}?bucket=local&object_name={urllib.parse.quote(key)}",
            {"X-Internal-Token": DEFAULT_INTERNAL_TOKEN},
        )
        eq("object_name 别名可用", alias.status, 200)
        check(
            "object_name 别名内容一致",
            alias.body == big,
            f"len={len(alias.body)}",
        )
        path_alias = live.get(
            f"{settings.download_path}?bucket=local&path={urllib.parse.quote(key)}",
            {"X-Internal-Token": DEFAULT_INTERNAL_TOKEN},
        )
        eq("path 别名可用", path_alias.status, 200)

        # 失败面
        # ⚠️ 鉴权先于参数校验：所以"缺 key"也要带上令牌，才能验到 400 而不是 401。
        missing_key = live.get(
            settings.download_path, {"X-Internal-Token": DEFAULT_INTERNAL_TOKEN}
        )
        eq("缺 key → 400", missing_key.status, 400)
        eq("缺 key → code=missing_object_name", missing_key.json()["code"], "missing_object_name")
        not_found = live.download("documents/doc-dl/nope.md", token=DEFAULT_INTERNAL_TOKEN)
        eq("对象不存在 → 404", not_found.status, 404)
        eq("404 是 JSON 业务错误体（不是空响应）", not_found.json()["code"], "not_found")
        check("404 的 msg 可读", "不存在" in str(not_found.json()["msg"]), str(not_found.json())[:120])
        eq("下载缺令牌 → 401", live.download(key).status, 401)
        eq("下载错误令牌 → 401", live.download(key, token="nope").status, 401)
        eq(
            "下载 bucket 与当前后端不符 → 409",
            live.download(key, bucket="images", token=DEFAULT_INTERNAL_TOKEN).status,
            409,
        )
        eq(
            "下载桶不符 → code=bucket_mismatch",
            live.download(key, bucket="images", token=DEFAULT_INTERNAL_TOKEN).json()["code"],
            "bucket_mismatch",
        )
        eq(
            "下载键穿越 → 400",
            live.download("../../etc/passwd", token=DEFAULT_INTERNAL_TOKEN).status,
            400,
        )
        eq(
            "POST 下载路由 → 405（只接受 GET）",
            live.request("POST", settings.download_path, b"", {}).status,
            405,
        )
        eq(
            "GET 上传路由仍是 405",
            live.get(settings.upload_path).status,
            405,
        )

        health = live.get("/health").json()
        eq("health 报告下载路由", health["endpoints"]["download"], settings.download_path)

        # ---- 后端长度未知 → 自己组 chunked 帧 ----
        original_open = LocalBackend.open_object

        def _unknown_length(self: LocalBackend, object_key: str) -> Any:
            opened = original_open(self, object_key)
            return ObjectStream(
                key=opened.key,
                bucket=opened.bucket,
                content_type=opened.content_type,
                size=-1,  # 模拟"后端没给 Content-Length"
                backend=opened.backend,
                source=opened._source,
            )

        LocalBackend.open_object = _unknown_length  # type: ignore[method-assign]
        try:
            chunked = live.download(key, token=DEFAULT_INTERNAL_TOKEN)
            eq("后端不给长度 → 仍 HTTP 200", chunked.status, 200)
            check("chunked 响应完整读回", chunked.body == big, f"len={len(chunked.body)}")
            eq("chunked 时不发 Content-Length", chunked.header("Content-Length"), "")
            eq(
                "chunked 时声明 Transfer-Encoding",
                chunked.header("Transfer-Encoding").lower(),
                "chunked",
            )
        finally:
            LocalBackend.open_object = original_open  # type: ignore[method-assign]

    # ---- 流式原语（不经 HTTP，直接看 ObjectStream）----
    backend = LocalBackend(make_settings(local_root=str(root)))
    with backend.open_object(key) as stream:
        eq("ObjectStream.size = 对象大小", stream.size, len(big))
        eq("ObjectStream.backend", stream.backend, "local")
        eq("ObjectStream.content_type 按后缀推", stream.content_type, "text/markdown")
        check("size_known=True", stream.size_known)
        head = stream.read(1024)
        eq("read(n) 按需返回 n 字节", len(head), 1024)
        rest = list(stream.iter_chunks(64 * 1024))
        check("iter_chunks 产出多片（不是一次性读）", len(rest) > 1, f"{len(rest)} 片")
        check(
            "拼回去与原文一致",
            head + b"".join(rest) == big,
            f"len={len(head) + sum(len(part) for part in rest)}",
        )
        check("每片不超过分片大小", all(len(part) <= 64 * 1024 for part in rest))
    try:
        backend.open_object("documents/doc-dl/does-not-exist.md")
        check("open_object 对不存在的对象抛 StorageObjectNotFound", False, "没有抛错")
    except StorageObjectNotFound as ex:
        check("open_object 对不存在的对象抛 StorageObjectNotFound", True, str(ex)[:80])
    try:
        backend.open_object("../../etc/passwd")
        check("open_object 拒绝穿越键", False, "没有抛错")
    except StorageKeyError:
        check("open_object 拒绝穿越键", True)


# --------------------------------------------------------------------------- #
# 11. --check 与配置校验覆盖新键模板 / 下载路由
# --------------------------------------------------------------------------- #
def test_check_new_routes(tmp: Path) -> None:
    print("\n-- 11. --check 与配置校验覆盖新增键模板 / 下载路由 --")
    eq(
        "默认下载路由",
        load_settings({}).download_path,
        "/v1/internal/objects/download",
    )
    eq(
        "环境变量可覆盖下载路由",
        load_settings({"STORAGE_DOWNLOAD_PATH": "/v1/internal/objects/get"}).download_path,
        "/v1/internal/objects/get",
    )
    check("默认配置无问题（含新键模板与下载路由）", not check_config(load_settings({})), str(check_config(load_settings({}))))

    problems = check_config(
        load_settings({"STORAGE_DOCUMENT_KEY_TEMPLATE": "documents/{unknown}{suffix}"})
    )
    check(
        "文档模板未知占位符被点名",
        any("STORAGE_DOCUMENT_KEY_TEMPLATE" in p and "未知占位符" in p for p in problems),
        str(problems)[:160],
    )
    problems = check_config(load_settings({"STORAGE_DOCUMENT_KEY_TEMPLATE": "/abs/{sha256}"}))
    check(
        "文档模板绝对路径被点名",
        any("STORAGE_DOCUMENT_KEY_TEMPLATE" in p and "绝对路径" in p for p in problems),
        str(problems)[:160],
    )
    # 注意：``STORAGE_DOCUMENT_KEY_TEMPLATE="   "`` 走的是 ``_env_str`` 的"空白按未设置"语义
    # → 回落到默认模板（这是**有意**的，和 STORAGE_KEY_TEMPLATE 一致）。要验"空模板被拒"，
    # 得直接把空值塞进 Settings。
    problems = dataclasses.replace(load_settings({}), document_key_template="   ").problems()
    check(
        "文档模板为空被点名",
        any("STORAGE_DOCUMENT_KEY_TEMPLATE 为空" in p for p in problems),
        str(problems)[:160],
    )
    eq(
        "空白的环境变量按未设置处理（回落默认文档模板）",
        load_settings({"STORAGE_DOCUMENT_KEY_TEMPLATE": "   "}).document_key_template,
        "documents/{document_id}/{sha256}{suffix}",
    )
    problems = check_config(load_settings({"STORAGE_DOCUMENT_KEY_TEMPLATE": "a/../{sha256}"}))
    check(
        "文档模板含 '..' 被点名",
        any("STORAGE_DOCUMENT_KEY_TEMPLATE" in p and ".." in p for p in problems),
        str(problems)[:160],
    )
    problems = check_config(load_settings({"STORAGE_DOWNLOAD_PATH": "objects/download"}))
    check(
        "下载路由必须以 / 开头",
        any("STORAGE_DOWNLOAD_PATH" in p for p in problems),
        str(problems)[:160],
    )
    # 报错文案必须点名**正确的**那个变量（两个模板不能混）
    problems = check_config(load_settings({"STORAGE_KEY_TEMPLATE": "images/{nope}{suffix}"}))
    check(
        "图片模板报错不会误报成文档模板",
        any("STORAGE_KEY_TEMPLATE" in p for p in problems)
        and not any("STORAGE_DOCUMENT_KEY_TEMPLATE" in p for p in problems),
        str(problems)[:160],
    )

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = server_main(["--check", "--backend", "local"])
    eq("--check 本地后端 → 退出码 0（新增校验不影响开箱可用）", code, 0)
    text = buffer.getvalue()
    check(
        "--check 打印下载路由",
        "download route" in text and "/v1/internal/objects/download" in text,
        text[:200],
    )
    check(
        "--check 打印文档键模板",
        "documents/{document_id}/{sha256}{suffix}" in text,
        text[:400],
    )

    # 路由归类工具
    defaults = load_settings({})
    eq(
        "parse_request_target(download)",
        parse_request_target(defaults.download_path, defaults),
        "download",
    )
    eq(
        "parse_request_target(download?query)",
        parse_request_target(
            "/v1/internal/objects/download?bucket=local&key=documents/d/x.md", defaults
        ),
        "download",
    )


# --------------------------------------------------------------------------- #
def make_tmp_root() -> Path:
    """建一个可用的临时根目录（**不用** ``tempfile.mkdtemp``）。

    本机沙箱下 ``tempfile.mkdtemp`` 建出来的目录会被钉上私有权限（0o700），
    于是**在它内部再建子目录一律 WinError 5**（实测：``mkdtemp`` 本身成功，
    ``mkdtemp_dir/sub`` 失败）。而普通 ``mkdir()`` 建在工作区里的目录没有这个问题
    （嵌套创建也 OK）。所以这里自己建：``<服务根>/.selfcheck-tmp/run-<pid>-<rand>``。
    """
    base = ROOT / ".selfcheck-tmp"
    base.mkdir(parents=True, exist_ok=True)
    for _ in range(100):
        candidate = base / f"run-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate
    raise RuntimeError(f"无法在 {base} 下创建临时目录")


def main() -> int:
    print("=" * 78)
    print("storage-service 离线自检")
    print(f"python: {sys.version.split()[0]}   服务根: {ROOT}")
    print(f"pydantic: {'可用' if pydantic_available() else '不可用（回退手写校验，不影响结论）'}")
    print("=" * 78)

    tmp = make_tmp_root()
    print(f"临时目录: {tmp}")
    try:
        test_local_roundtrip(tmp)
        test_key_template(tmp)
        test_dedup(tmp)
        test_auth(tmp)
        test_sigv4()
        test_oss_signature()
        test_backend_switch(tmp)
        test_contract_guard()
        test_contract_live(tmp)
        test_multipart_parser()
        test_document_purpose(tmp)
        test_download(tmp)
        test_check_new_routes(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        leftover = ROOT / ".selfcheck-tmp"
        if leftover.is_dir():
            try:
                leftover.rmdir()  # 只在空了之后才删得掉
            except OSError:
                pass

    print()
    print("=" * 78)
    print(f"通过 {PASS} / 失败 {FAIL}")
    if FAILED:
        print("失败项：")
        for name in FAILED:
            print(f"  - {name}")
    print("=" * 78)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
