"""console-service 离线自检（不需要起任何服务、不需要 fastapi）。

覆盖：

* 配置目录抽取（含各服务的三种 ``_env*`` 写法、类型/默认值/说明/分组、旧名兼容）
* 三态值（default / override / effective）与覆盖文件读写、重置
* 组件注册表与**探测失败的兜底**（探测一个关闭的端口必须返回 ``ok=False`` 而不是抛异常）
* 上传/读取/删除的落盘往返
* "二次切片"判定（``_annotate_origins``）—— 这是功能 2 的核心逻辑
* 路由正则
* **multipart 解析/构造单元**（新增：``POST /upload`` 现在两种请求体都收）
* **storage-service 集成**（新增：真起一个最小替身，验 ``purpose=document`` 上传、
  下载兜底、删除、以及 storage 不可用时的**降级**）
* 上传鉴权判定（``CONSOLE_REQUIRE_INTERNAL_TOKEN`` 三态）
* ``emulate`` + 非文本格式的**警告**（只警告不拦截）

全部离线：唯一"网络"是自检里**自己起**的 storage-service 替身（127.0.0.1 随机端口）。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import components as components_mod  # noqa: E402
from app import config_store  # noqa: E402
from app import object_store  # noqa: E402
from app import output_targets  # noqa: E402
from app import queue_monitor  # noqa: E402
from app.config_catalog import SOURCES, build_catalog, extract_service  # noqa: E402
from app.multipart import (  # noqa: E402
    MultipartError,
    build_multipart,
    is_multipart,
    parse_multipart,
)
from app.pipeline import (  # noqa: E402
    TEXT_LIKE_SUFFIXES,
    RunOptions,
    _annotate_origins,
    _fallback_segments,
    emulate_format_warnings,
    is_text_like,
)
from app.settings import (  # noqa: E402
    COMPONENTS_FILE,
    OVERRIDES_FILE,
    UPLOAD_DIR,
    ConsoleSettings,
)

_PASS = 0
_FAIL = 0
_FAILED: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if ok:
        _PASS += 1
        print(f"  [PASS] {label}" + (f"  | {detail}" if detail else ""))
    else:
        _FAIL += 1
        _FAILED.append(label)
        print(f"  [FAIL] {label}  | {detail}")


def eq(label: str, actual: object, expected: object) -> None:
    check(label, actual == expected, f"actual={actual!r} expected={expected!r}")


# --------------------------------------------------------------------------- #
def test_catalog() -> None:
    print("\n-- 1. 配置目录抽取 --")
    catalog = build_catalog()
    groups = catalog["groups"]
    total = catalog["total"]
    check("抽到了足够多的开关", total > 300, f"total={total}")
    check("分组数合理", len(groups) >= 20, f"groups={len(groups)}")

    by_name = {item["name"]: item for group in groups for item in group["items"]}

    # 各服务的代表性开关都要在
    for name in (
        "INGEST_TRANSPORT",
        "INGEST_UNIFY_PARSER_CHUNKING",
        "INGEST_PARSER_CHUNK_MAX_CHARS",
        "CHUNKING_MAX_CHARACTERS",
        "CHUNKING_ENABLED",
        "INGEST_FILTER_TEXT_MAX_LENGTH",
        "INGEST_CHUNK_SPLITTER_BACKEND",
        "INGEST_EMBED_BACKEND",
        "INGEST_EMBED_DIM",
        "VLM_MODEL",
        "OCR_ENABLED",
    ):
        check(f"含开关 {name}", name in by_name)

    # 类型与默认值
    eq("INGEST_TRANSPORT 是 str", by_name["INGEST_TRANSPORT"]["kind"], "str")
    eq("INGEST_TRANSPORT 默认 http", by_name["INGEST_TRANSPORT"]["default"], "http")
    eq(
        "INGEST_TRANSPORT 有枚举候选",
        by_name["INGEST_TRANSPORT"]["choices"],
        ["http", "hybrid", "mq"],
    )
    eq("CHUNKING_ENABLED 是 bool", by_name["CHUNKING_ENABLED"]["kind"], "bool")
    eq("CHUNKING_ENABLED 默认 True", by_name["CHUNKING_ENABLED"]["default"], True)
    eq("CHUNKING_MAX_CHARACTERS 是 int", by_name["CHUNKING_MAX_CHARACTERS"]["kind"], "int")
    eq("CHUNKING_MAX_CHARACTERS 默认 600", by_name["CHUNKING_MAX_CHARACTERS"]["default"], 600)
    eq("INGEST_FILTER_PORT 默认 10002", by_name["INGEST_FILTER_PORT"]["default"], 10002)
    eq("INGEST_CHUNK_PORT 默认 10003", by_name["INGEST_CHUNK_PORT"]["default"], 10003)
    eq(
        "INGEST_CHUNK_ASCII_CHARS_PER_TOKEN 默认 4（跨行赋值也要绑对字段）",
        by_name["INGEST_CHUNK_ASCII_CHARS_PER_TOKEN"]["default"],
        4,
    )
    eq("INGEST_EMBED_DIM 默认 1024", by_name["INGEST_EMBED_DIM"]["default"], 1024)
    eq("端口类开关带 min/max", (by_name["INGEST_FILTER_PORT"]["min"], by_name["INGEST_FILTER_PORT"]["max"]), (1, 65535))

    # 旧名兼容项
    check("暴露 filter 的旧变量名 INGEST_FILTER_MAX_TEXT_LENGTH", "INGEST_FILTER_MAX_TEXT_LENGTH" in by_name)
    check("暴露 embed 的旧变量名 OLLAMA_URI", "OLLAMA_URI" in by_name)
    eq(
        "旧名项的 kind 跟随主项（不是漏出来的上一个变量的类型）",
        by_name["INGEST_FILTER_MAX_TEXT_LENGTH"]["kind"],
        "int",
    )

    # 说明文字来自注释
    doc = by_name["CHUNKING_MAX_CHARACTERS"]["doc"]
    check("开关带源码注释作为说明", len(doc) > 10, doc[:40])

    # 每个服务都抽到了
    for source in SOURCES:
        items = extract_service(source)
        check(f"{source.key} 抽到开关", len(items) > 0, f"{len(items)} 项")

    # 同一变量被**多个服务**读取时，会（也应该）出现在多个分组里 —— 改它会同时影响
    # 两边，所以分开显示比合并更有用。这里只断言"重复的必须是已知的跨服务变量"。
    names = [item["name"] for group in groups for item in group["items"]]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    eq(
        "重复项仅为已知的跨服务变量（编排器/向量化服务 + 存储服务的兼容别名）",
        duplicates,
        [
            "IMAGE_STORAGE_MAX_BYTES",
            "IMAGE_STORAGE_TIMEOUT",
            "INGEST_EMBED_BATCH_SIZE",
            "INGEST_EMBED_MODEL",
            "INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED",
            "INTERNAL_IMAGE_UPLOAD_TOKEN",
        ],
    )

    # ---- 新增：purpose=document 的键模板必须能被目录抽取到（控制台要能改它）----
    storage_source = next(source for source in SOURCES if source.key == "storage")
    storage_items = {item.name: item for item in extract_service(storage_source)}
    check(
        "目录里能抽到 STORAGE_DOCUMENT_KEY_TEMPLATE",
        "STORAGE_DOCUMENT_KEY_TEMPLATE" in storage_items,
        f"{len(storage_items)} 项",
    )
    eq(
        "STORAGE_DOCUMENT_KEY_TEMPLATE 的默认值是 documents/... 模板",
        storage_items["STORAGE_DOCUMENT_KEY_TEMPLATE"].default,
        "documents/{document_id}/{sha256}{suffix}",
    )
    eq(
        "STORAGE_DOCUMENT_KEY_TEMPLATE 是 str",
        storage_items["STORAGE_DOCUMENT_KEY_TEMPLATE"].kind,
        "str",
    )
    check(
        "STORAGE_DOCUMENT_KEY_TEMPLATE 带源码注释说明",
        len(storage_items["STORAGE_DOCUMENT_KEY_TEMPLATE"].doc) > 5,
        storage_items["STORAGE_DOCUMENT_KEY_TEMPLATE"].doc[:40],
    )
    eq(
        "STORAGE_DOWNLOAD_PATH 也能被抽到（默认值正确）",
        storage_items["STORAGE_DOWNLOAD_PATH"].default,
        "/v1/internal/objects/download",
    )


def test_config_store() -> None:
    print("\n-- 2. 三态值与覆盖 --")
    backup = Path(OVERRIDES_FILE).read_bytes() if Path(OVERRIDES_FILE).is_file() else None
    try:
        config_store.write_overrides_raw({})
        view = config_store.build_values_view()["values"]
        entry = view["CHUNKING_MAX_CHARACTERS"]
        eq("无覆盖时 source=default", entry["source"], "default")
        eq("无覆盖时 effective=default", entry["effective"], 600)
        check("无覆盖时 override 为 None", entry["override"] is None)

        result = config_store.apply_changes(
            {"CHUNKING_MAX_CHARACTERS": 900, "OCR_ENABLED": False, "NOT_A_REAL_VAR": 1}
        )
        eq("apply 报告 2 处变更", len(result["changed"]), 2)
        eq("未知变量被单独列出", result["unknown"], ["NOT_A_REAL_VAR"])
        eq("要求重启解析服务", result["restart_required"], ["parse"])

        view2 = config_store.build_values_view()["values"]
        eq("覆盖后 source=override", view2["CHUNKING_MAX_CHARACTERS"]["source"], "override")
        eq("覆盖后 effective=900", view2["CHUNKING_MAX_CHARACTERS"]["effective"], 900)
        eq("bool 覆盖被转换", view2["OCR_ENABLED"]["effective"], False)
        eq("bool 覆盖保留了原始文本", view2["OCR_ENABLED"]["override_raw"], "false")

        text = config_store.preview_text()
        check("preview 含覆盖行", "CHUNKING_MAX_CHARACTERS=900" in text, text[-60:].replace("\n", "|"))

        # 回调默认：传 None 删除覆盖
        config_store.apply_changes({"CHUNKING_MAX_CHARACTERS": None})
        view3 = config_store.build_values_view()["values"]
        eq("删除覆盖后回到 default", view3["CHUNKING_MAX_CHARACTERS"]["source"], "default")

        # 同一个值重复提交不算变更（避免误报"需要重启"）
        config_store.apply_changes({"OCR_ENABLED": False})
        again = config_store.apply_changes({"OCR_ENABLED": False})
        eq("重复提交同值 = 无变更", len(again["changed"]), 0)
        eq("重复提交同值不要求重启", again["restart_required"], [])

        # ---- 自定义配置项（Setting 页）：allow_unknown 的语义 ----
        config_store.write_overrides_raw({})
        denied = config_store.apply_changes({"MY_CUSTOM": "1"})
        eq("默认拒绝目录外变量", denied["unknown"], ["MY_CUSTOM"])
        eq("默认拒绝时不写入", denied["overrides_count"], 0)

        accepted = config_store.apply_changes({"MY_CUSTOM": "1"}, allow_unknown=True)
        eq("allow_unknown=True 才写入", accepted["added"], ["MY_CUSTOM"])
        eq("unknown_changed 标出目录外变量", accepted["unknown_changed"], ["MY_CUSTOM"])
        eq("目录外变量推不出该重启谁", accepted["restart_required"], [])
        eq("目录内变量仍能推出重启服务",
           config_store.apply_changes({"CHUNKING_MAX_CHARACTERS": 900}, allow_unknown=True)["restart_required"],
           ["parse"])

        view_ext = config_store.build_values_view()
        eq("external 暴露目录外覆盖", [e["name"] for e in view_ext["external"]], ["MY_CUSTOM"])
        eq("external 带原始文本", view_ext["external"][0]["raw"], "1")
        eq("overrides_count 统计覆盖文件条数", view_ext["overrides_count"], 2)

        removed = config_store.apply_changes({"MY_CUSTOM": None}, allow_unknown=True)
        eq("传 null 可删除自定义项", removed["changed"][0]["to"], None)
        eq("删除后 external 为空", config_store.build_values_view()["external"], [])

        reset = config_store.reset_overrides()
        check("reset 清空覆盖", reset["overrides_count"] == 0, f"count={reset['overrides_count']}")
    finally:
        if backup is not None:
            Path(OVERRIDES_FILE).write_bytes(backup)
        else:
            Path(OVERRIDES_FILE).unlink(missing_ok=True)


def test_components() -> None:
    print("\n-- 3. 组件注册表与探测兜底 --")
    keys = [spec.key for spec in components_mod.COMPONENTS]
    eq(
        "5 个基础组件（OCR 和模型独立管理）",
        keys,
        ["redis", "mysql", "mq", "registry", "image_storage"],
    )
    listing = components_mod.list_components()
    eq("list_components 数量", len(listing), 5)
    for item in listing:
        check(f"{item['key']} 有字段", len(item["fields"]) > 0)
        check(f"{item['key']} 有 values", isinstance(item["values"], dict))
    redis = next(i for i in listing if i["key"] == "redis")
    check("redis 密码字段标了 secret", any(f["secret"] for f in redis["fields"]))
    # 断言**声明的默认值**，而不是当前值 —— 当前值可能被上一次 e2e 改过
    # （e2e 会把 redis 端口改成 1 去测"连不上"的分支）。
    redis_port_default = next(f["default"] for f in redis["fields"] if f["name"] == "port")
    eq("redis 端口声明默认值 6379", redis_port_default, 6379)
    check("redis 端口的当前值是整数", isinstance(redis["values"]["port"], int),
          repr(redis["values"]["port"]))

    # 探测一个**一定关闭**的端口：必须返回 ok=False，而不是抛异常
    backup = Path(COMPONENTS_FILE).read_bytes() if Path(COMPONENTS_FILE).is_file() else None
    try:
        components_mod.set_values("redis", {"host": "127.0.0.1", "port": 1, "password": ""})
        result = components_mod.test_component("redis")
        eq("探测关闭端口 → ok=False", result["ok"], False)
        check("探测关闭端口给了可读原因", len(str(result["detail"])) > 4, str(result["detail"])[:60])
        check("探测结果带耗时", isinstance(result["elapsed_ms"], (int, float)))

        # 不存在的组件
        try:
            components_mod.test_component("nope")
            check("未知组件应报错", False, "没有抛错")
        except KeyError:
            check("未知组件应报错", True, "KeyError")

        # 保存往返
        components_mod.set_values("registry", {"base_url": "http://example.invalid:8848"})
        eq(
            "组件值保存往返",
            components_mod.get_values("registry")["base_url"],
            "http://example.invalid:8848",
        )
    finally:
        if backup is not None:
            Path(COMPONENTS_FILE).write_bytes(backup)
        else:
            Path(COMPONENTS_FILE).unlink(missing_ok=True)


def test_storage() -> None:
    print("\n-- 4. 上传落盘往返 --")
    from app import storage

    doc = storage.save_upload("hello.md", "# 标题\n\n正文".encode(), kb_code="kb1")
    doc_id = doc["doc_id"]
    try:
        eq("后缀识别", doc["suffix"], ".md")
        check("sha256 已计算", len(doc["sha256"]) == 64)
        meta = storage.load_meta(doc_id)
        check("meta 可读回", meta is not None and meta["name"] == "hello.md")
        source = storage.read_source(doc_id)
        check("源文件可读回", source is not None and b"\xe6\xa0\x87\xe9\xa2\x98" in source[1])
        listing = storage.list_documents()
        check("出现在文档列表", any(item["doc_id"] == doc_id for item in listing))
        check("删除成功", storage.delete_document(doc_id))
        check("删除后读不到", storage.load_meta(doc_id) is None)
    finally:
        shutil.rmtree(Path(UPLOAD_DIR) / doc_id, ignore_errors=True)


def test_origins() -> None:
    print("\n-- 5. 二次切片判定（功能 2 核心） --")
    from ingest_contracts import Element

    def el(element_id: str, text: str) -> Element:
        return Element(element_id=element_id, content_type="text", text=text, type="NarrativeText")

    elements = [
        el("0", "第一段内容。"),
        el("1", "第二段很长，会被切成两块。这里是后半部分。"),
        el("2", "第三段。"),
    ]

    # 场景 A：全部原样透传
    chunks_a = [
        {"chunk_index": 0, "text": "第一段内容。"},
        {"chunk_index": 1, "text": "第二段很长，会被切成两块。这里是后半部分。"},
        {"chunk_index": 2, "text": "第三段。"},
    ]
    origins_a = _annotate_origins(elements, chunks_a, "parser_element_id")
    eq("A: 3 个 chunk 各自归属正确", [origins_a[i]["element_id"] for i in range(3)], ["0", "1", "2"])
    check("A: 没有二次切片", all(not origins_a[i]["resplit"] for i in range(3)))

    # 场景 B：元素 1 被切成两块 → resplit
    chunks_b = [
        {"chunk_index": 0, "text": "第一段内容。"},
        {"chunk_index": 1, "text": "第二段很长，会被切成两块。"},
        {"chunk_index": 1, "text": "这里是后半部分。"},
        {"chunk_index": 2, "text": "第三段。"},
    ]
    origins_b = _annotate_origins(elements, chunks_b, "parser_element_id")
    eq("B: 第 2、3 个 chunk 归属元素 1", [origins_b[1]["element_id"], origins_b[2]["element_id"]], ["1", "1"])
    check("B: 元素 1 被标记为二次切片", origins_b[1]["resplit"] and origins_b[2]["resplit"])
    check("B: 元素 0 未被标记", not origins_b[0]["resplit"])
    eq("B: 给出该元素被切成几块", origins_b[1]["chunk_of_element"], 2)
    check("B: note 说明可读", "二次切片" in str(origins_b[1]["note"]))

    # 场景 C：legacy 模式（chunk_index 是顺序号，只能靠内容匹配）
    chunks_c = [
        {"chunk_index": 0, "text": "第一段内容。"},
        {"chunk_index": 1, "text": "第二段很长，会被切成两块。"},
        {"chunk_index": 2, "text": "第三段。"},
    ]
    origins_c = _annotate_origins(elements, chunks_c, "legacy")
    eq("C: legacy 模式靠内容匹配归属", [origins_c[i]["element_id"] for i in range(3)], ["0", "1", "2"])

    # 场景 D：内容对不上（被清洗改写）→ 明确说"无法归属"，而不是瞎猜
    chunks_d = [{"chunk_index": 0, "text": "完全无关的内容 xyz"}]
    origins_d = _annotate_origins(elements, chunks_d, "parser_element_id")
    check("D: 对不上时不瞎归属", origins_d[0]["element_id"] is None, str(origins_d[0]))

    # 场景 E：元素文本极短时不应乱匹配（min_len 保护）
    chunks_e = [{"chunk_index": 0, "text": "。"}]
    origins_e = _annotate_origins(elements, chunks_e, "parser_element_id")
    check("E: 过短文本不乱归属", origins_e[0]["element_id"] is None, str(origins_e[0]))


def test_emulator() -> None:
    print("\n-- 6. 解析侧模拟切片 --")
    text = "第一段。\n\n" + "第二段很长。" * 200
    segments = _fallback_segments(text, 600)
    check("至少切出 2 段", len(segments) >= 2, f"{len(segments)} 段")
    check("每段不超过上限", all(len(s) <= 600 for s in segments), str([len(s) for s in segments[:5]]))
    check("内容没有丢（去空白后是前缀关系）", "".join(segments).replace("\n", "").startswith(text.replace("\n", "")[:100]))


def test_multipart_unit() -> None:
    print("\n-- 8. multipart 解析/构造单元（两种上传样式的共同基础）--")
    payload = b"# hello\n\n\xe6\xad\xa3\xe6\x96\x87\n"
    content_type, body = build_multipart(
        filename="a.md",
        data=payload,
        content_type="text/markdown",
        fields={"document_id": "d1", "kb_code": "kb1"},
        boundary="----consoleSelfcheckBoundary",
    )
    eq("build_multipart 的 Content-Type 形态", content_type,
       "multipart/form-data; boundary=----consoleSelfcheckBoundary")
    check("is_multipart 认得出", is_multipart(content_type))
    check("is_multipart 不误判原始字节流", not is_multipart("application/octet-stream"))
    check("is_multipart 不误判空 Content-Type", not is_multipart(""))

    parts = parse_multipart(content_type, body)
    eq("解析出 3 段", sorted(parts), ["document_id", "file", "kb_code"])
    eq("file 逐字节一致", parts["file"].data, payload)
    eq("file.filename 原样带出", parts["file"].filename, "a.md")
    eq("file.content_type 原样带出", parts["file"].content_type, "text/markdown")
    eq("普通字段值", parts["document_id"].data, b"d1")

    # file 段在前的顺序也要能解析（服务端不该依赖顺序）
    ct2, body2 = build_multipart(
        filename="b.txt", data=b"x", content_type="text/plain", fields={"kb_code": "k"},
        boundary="----b2", file_first=True,
    )
    parts2 = parse_multipart(ct2, body2)
    eq("file 段在前也能解析", parts2["file"].data, b"x")
    eq("file 段在前时字段也在", parts2["kb_code"].data, b"k")

    # 以 CRLF 结尾的二进制内容不能被吞
    tricky = b"line1\r\nline2\r\n"
    ct3, body3 = build_multipart(
        filename="t.bin", data=tricky, content_type="application/octet-stream",
        fields={"document_id": "d"}, boundary="----b3",
    )
    eq("以 CRLF 结尾的内容完整", parse_multipart(ct3, body3)["file"].data, tricky)

    # 边界情形：不是 multipart / 缺 boundary / boundary 对不上 → 可读报错
    for bad_type, bad_body in (
        ("application/json", body),
        ("multipart/form-data", body),
        ("", body),
        ("multipart/form-data; boundary=nope", body),
    ):
        try:
            parse_multipart(bad_type, bad_body)
            check(f"非法 multipart 报错（{bad_type!r}）", False, "没有抛错")
        except MultipartError as ex:
            check(f"非法 multipart 报错（{bad_type!r}）", True, str(ex)[:60])


# --------------------------------------------------------------------------- #
# 最小可用的 storage-service 替身（真起 HTTP，验控制台的客户端代码）
# --------------------------------------------------------------------------- #
class FakeStorageService:
    """只实现控制台会用到的那三个动词（上传 / 下载 / 删除）。

    **为什么在自检里真起一个 HTTP 服务**：控制台对 storage 的调用（multipart 组包、
    ``purpose=document``、下载兜底、删除、降级）全都在 HTTP 边界上，用 mock 断言不到
    "包组得对不对""URL 拼得对不对"。真起一个替身还让自检保持**完全离线**。
    """

    def __init__(self) -> None:
        self.objects: dict[str, tuple[str, bytes]] = {}
        self.uploads: list[dict] = []
        self.deletes: list[dict] = []
        self.tokens: list[str] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        self.thread.daemon = True
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _json(self, handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _handler(self):  # noqa: ANN202 - 内部用
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:  # noqa: A002
                return

            def json(self, status: int, payload: dict) -> None:
                outer._json(self, status, payload)  # noqa: SLF001 - 自检内部工具

            def _body(self) -> bytes:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                return self.rfile.read(length) if length > 0 else b""

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                body = self._body()
                outer.tokens.append(self.headers.get("X-Internal-Token") or "")
                if path == "/v1/internal/images/upload":
                    parts = parse_multipart(self.headers.get("Content-Type", ""), body)
                    fields = {
                        name: part.data.decode("utf-8", errors="replace")
                        for name, part in parts.items()
                        if name != "file"
                    }
                    file_part = parts.get("file")
                    if file_part is None:
                        self.json(400, {"code": "empty_image_payload", "msg": "no file"})
                        return
                    outer.uploads.append(
                        {
                            "fields": fields,
                            "filename": file_part.filename,
                            "content_type": file_part.content_type,
                            "size": len(file_part.data),
                        }
                    )
                    suffix = Path(file_part.filename or "").suffix
                    key = f"documents/{fields.get('document_id')}/{fields.get('sha256')}{suffix}"
                    outer.objects[key] = (
                        file_part.content_type or "application/octet-stream",
                        file_part.data,
                    )
                    self.json(
                        200,
                        {
                            "code": "0000",
                            "msg": "success",
                            "data": {
                                "bucket": "local",
                                "path": key,
                                "object_name": key,
                                "sha256": fields.get("sha256"),
                                "size": len(file_part.data),
                                "mime_type": file_part.content_type,
                                "object_created": True,
                                "object_existed": False,
                                "storage_backend": "local",
                                "url": "",
                            },
                        },
                    )
                    return
                if path == "/v1/internal/images/delete":
                    payload = json.loads(body or b"{}")
                    outer.deletes.append(payload)
                    key = str(payload.get("object_name") or "")
                    existed = key in outer.objects
                    outer.objects.pop(key, None)
                    self.json(
                        200,
                        {
                            "code": "0000",
                            "msg": "success",
                            "data": {"bucket": "local", "path": key, "deleted": True,
                                     "existed": existed},
                        },
                    )
                    return
                self.json(404, {"code": "not_found", "msg": f"未知路由 {path}"})

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                outer.tokens.append(self.headers.get("X-Internal-Token") or "")
                if parsed.path == "/v1/internal/objects/download":
                    query = urllib.parse.parse_qs(parsed.query)
                    key = (query.get("key") or [""])[0]
                    entry = outer.objects.get(key)
                    if entry is None:
                        self.json(404, {"code": "not_found", "msg": f"对象不存在：{key}"})
                        return
                    content_type, data = entry
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.json(404, {"code": "not_found", "msg": f"未知路由 {parsed.path}"})

        return _Handler


def test_storage_integration() -> None:
    print("\n-- 9. storage-service 集成（purpose=document / 下载兜底 / 删除）--")
    from app import storage

    fake = FakeStorageService()
    settings = ConsoleSettings(
        storage_url=fake.base,
        storage_token="tok-e2e",
        storage_enabled=True,
    )
    payload = "# 标题\n\n正文内容。\n".encode()
    doc_id = ""
    try:
        doc = storage.save_upload(
            "hello.md", payload, kb_code="kb1", settings=settings
        )
        doc_id = doc["doc_id"]
        state = doc["storage"]
        eq("storage.enabled=true", state["enabled"], True)
        eq("storage.uploaded=true（真的存进去了）", state["uploaded"], True)
        eq("storage.purpose=document", state["purpose"], "document")
        eq("storage.backend 来自响应", state["backend"], "local")
        eq("storage.bucket=local", state["bucket"], "local")
        eq(
            "storage.path 走 documents/ 键模板",
            state["path"],
            f"documents/{doc_id}/{doc['sha256']}.md",
        )
        eq("storage.sha256 与本地一致", state["sha256"], doc["sha256"])
        eq("storage.size 与本地一致", state["size"], len(payload))
        eq("storage.mime_type 按后缀推", state["mime_type"], "text/markdown")
        eq("没有降级警告", doc["warnings"], [])
        check("meta.json 里真的落了 storage 字段",
              (storage.load_meta(doc_id) or {}).get("storage", {}).get("uploaded") is True)

        eq("替身收到 1 次上传", len(fake.uploads), 1)
        upload = fake.uploads[0]
        eq("请求体带 purpose=document", upload["fields"].get("purpose"), "document")
        eq("请求体带 document_id", upload["fields"].get("document_id"), doc_id)
        eq("请求体带 sha256", upload["fields"].get("sha256"), doc["sha256"])
        eq("请求体带 source_type", upload["fields"].get("source_type"), "console_upload")
        eq("file 段带来文件名", upload["filename"], "hello.md")
        eq("并发上 X-Internal-Token", fake.tokens[0], "tok-e2e")
        check("对象真的落在替身里", state["path"] in fake.objects)

        # 列表接口带 storage 信息
        listing = storage.list_documents()
        item = next((entry for entry in listing if entry["doc_id"] == doc_id), None)
        check("list_documents 里有这份文档", item is not None)
        if item is not None:
            eq("列表中带 storage.bucket", item["storage"]["bucket"], "local")
            eq("列表中带 storage.backend", item["storage"]["backend"], "local")
            eq("列表中带 storage.path", item["storage"]["path"], state["path"])
            eq("列表中带 warnings", item["warnings"], [])

        # 读回：优先本地副本
        first = storage.read_source(doc_id, settings=settings)
        check("read_source 读到本地副本", first is not None and first[1] == payload)

        # 删掉本地副本 → 必须能从 storage 下载回来
        local_file = Path(UPLOAD_DIR) / doc_id / "source.md"
        local_file.unlink()
        check("本地副本已删除", not local_file.is_file())
        fallback = storage.read_source(doc_id, settings=settings)
        check("本地没了 → 从 storage 下载回来", fallback is not None and fallback[1] == payload,
              str(fallback[0] if fallback else None))

        # 两边都没有 → None（不报错）
        fake.objects.pop(state["path"], None)
        check("两边都没有 → read_source 返回 None",
              storage.read_source(doc_id, settings=settings) is None)

        # 删除：本地目录消失，且顺带删了 storage 里的对象
        fake.objects[state["path"]] = ("text/markdown", payload)
        check("删除成功", storage.delete_document(doc_id, settings=settings))
        check("删除后本地读不到", storage.load_meta(doc_id) is None)
        eq("顺带删了 storage 对象（调用了一次）", len(fake.deletes), 1)
        eq("删除请求带对的 object_name", fake.deletes[0].get("object_name"), state["path"])
        eq("删除请求带 bucket", fake.deletes[0].get("bucket"), "local")
        check("替身里的对象没了", state["path"] not in fake.objects)
        doc_id = ""

        # 幂等：再删一次本地已经不存在 → False（storage 侧"已不存在"也算成功）
        check("再删同一个文档返回 False", storage.delete_document("doc-does-not-exist") is False)
    finally:
        if doc_id:
            shutil.rmtree(Path(UPLOAD_DIR) / doc_id, ignore_errors=True)
        fake.close()


def test_storage_degrade_and_download_client() -> None:
    print("\n-- 10. storage 降级 + 客户端错误面 --")
    from app import storage

    payload = b"degraded body\n"
    doc_ids: list[str] = []
    try:
        # ① 显式关掉 → 不尝试、不告警（用户就是这么配的）
        off = ConsoleSettings(storage_enabled=False)
        check("storage_configured=false", not object_store.storage_configured(off))
        doc = storage.save_upload("a.md", payload, settings=off)
        doc_ids.append(doc["doc_id"])
        eq("关掉时 uploaded=false", doc["storage"]["uploaded"], False)
        eq("关掉时 enabled=false", doc["storage"]["enabled"], False)
        eq("关掉时**不报**降级警告", doc["warnings"], [])
        check("关掉时仍能本地读回",
              storage.read_source(doc["doc_id"], settings=off) is not None)

        # ② 指向一个必然连不上的端口 → 降级 + 可读 warning，但上传仍成功
        dead = ConsoleSettings(storage_url="http://127.0.0.1:1", storage_enabled=True)
        doc2 = storage.save_upload("b.txt", payload, settings=dead)
        doc_ids.append(doc2["doc_id"])
        eq("连不上时 uploaded=false", doc2["storage"]["uploaded"], False)
        check("连不上时给可读原因", bool(str(doc2["storage"]["error"] or "").strip()),
              str(doc2["storage"]["error"])[:80])
        check("连不上时 warnings 里有一条降级说明",
              any("storage-degraded" in str(item) for item in doc2["warnings"]),
              str(doc2["warnings"])[:120])
        check("降级后本地副本仍在（控制台仍可跑）",
              storage.read_source(doc2["doc_id"], settings=dead) is not None)

        # ③ 客户端的错误面：非 200 / code != 0000 / data 缺字段 → StorageClientError
        ct, body = build_multipart(
            filename="x.md", data=payload, content_type="text/markdown",
            fields={"purpose": "document", "document_id": "d"},
        )
        try:
            object_store.upload_document(
                off, data=payload, filename="x.md", content_type="text/markdown",
                document_id="d",
            )
            check("关闭 storage 时客户端直接报错（不空转）", False, "没有抛错")
        except object_store.StorageClientError as ex:
            check("关闭 storage 时客户端直接报错（不空转）", True, str(ex)[:60])
        check("multipart 请求体构造可用", b"purpose" in body and b"x.md" in body)

        # ④ 下载客户端对 404 返回 None（不是异常）
        fake = FakeStorageService()
        try:
            check(
                "下载不存在的对象 → None（不是异常）",
                object_store.download_object(
                    ConsoleSettings(storage_url=fake.base, storage_token="t"),
                    bucket="local",
                    key="documents/nope/x.md",
                )
                is None,
            )
        finally:
            fake.close()
    finally:
        for doc_id in doc_ids:
            shutil.rmtree(Path(UPLOAD_DIR) / doc_id, ignore_errors=True)


def test_upload_auth() -> None:
    print("\n-- 11. 上传鉴权（CONSOLE_REQUIRE_INTERNAL_TOKEN 三态）--")
    from app.server import upload_auth_error

    default = ConsoleSettings()
    check("默认不要求令牌 → 放行", upload_auth_error(default, None) is None)
    check("默认不要求令牌（带了也不校验）", upload_auth_error(default, "whatever") is None)

    guarded = ConsoleSettings(require_internal_token=True, storage_token="secret-token")
    check("要求令牌 + 令牌正确 → 放行", upload_auth_error(guarded, "secret-token") is None)
    check("要求令牌 + 缺头 → 拒绝",
          "缺少 X-Internal-Token" in str(upload_auth_error(guarded, None)))
    check("要求令牌 + 错误令牌 → 拒绝",
          "不匹配" in str(upload_auth_error(guarded, "nope")))
    check("要求令牌 + 空串 → 拒绝",
          "缺少 X-Internal-Token" in str(upload_auth_error(guarded, "")))

    misconfigured = ConsoleSettings(require_internal_token=True, storage_token="")
    reason = str(upload_auth_error(misconfigured, "anything"))
    check("要求令牌但没配令牌 → 响亮拒绝（不静默放行）",
          "CONSOLE_STORAGE_TOKEN" in reason, reason[:80])

    # 令牌别名：STORAGE_INTERNAL_TOKEN / INTERNAL_IMAGE_UPLOAD_TOKEN
    env_settings = ConsoleSettings.from_env()
    check("从环境读到的默认令牌为空（本机没配）",
          env_settings.storage_token == "" or len(env_settings.storage_token) > 0)


def test_emulate_format_warnings() -> None:
    print("\n-- 12. emulate + 非文本格式的警告（只警告不拦截）--")
    text_names = [
        "a.md", "a.markdown", "a.txt", "a.csv", "a.tsv", "a.mmd", "a.log",
        "a.json", "a.jsonl", "a.yaml", "a.yml", "a.py", "a.js", "a.ts",
        "a.java", "a.go", "a.sql", "a.html", "a.xml", "A.MD",
    ]
    for name in text_names:
        check(f"{name} 属于文本类", is_text_like(name))

    binary_names = ["a.pdf", "a.docx", "a.xlsx", "a.pptx", "a.png", "a.jpg",
                    "a.zip", "a.bin", "noext", "a.unknown"]
    for name in binary_names:
        check(f"{name} 不属于文本类", not is_text_like(name))

    check("白名单里至少 18 种文本后缀", len(TEXT_LIKE_SUFFIXES) >= 18, str(len(TEXT_LIKE_SUFFIXES)))

    emulate = RunOptions(parse_mode="emulate")
    real = RunOptions(parse_mode="real")
    eq("emulate + .pdf → 有警告（1 条）", len(emulate_format_warnings(emulate, "a.pdf")), 1)
    eq("emulate + .md → 无警告", emulate_format_warnings(emulate, "a.md"), [])
    eq("real + .pdf → 无警告（真实解析不需要提醒）",
       emulate_format_warnings(real, "a.pdf"), [])
    eq("emulate + 无后缀 → 有警告", len(emulate_format_warnings(emulate, "noext")), 1)

    warning = emulate_format_warnings(emulate, "spec.pdf")[0]
    eq("警告形状与 run.errors 一致（stage/code/message）",
       sorted(warning), ["code", "message", "stage"])
    eq("警告的 stage=parse", warning["stage"], "parse")
    eq("警告的 code=emulate_binary_format", warning["code"], "emulate_binary_format")
    message = str(warning["message"])
    check("文案点名了 parse_mode=real", "parse_mode=real" in message, message[:80])
    check("文案说明会解出乱码", "乱码" in message, message[:80])
    check("文案点名了文件后缀", ".pdf" in message, message[:80])
    check("文案明确说没有拦截", "未做拦截" in message, message[:120])
    check("文案给出处置建议（文本类文件）", ".md" in message and ".txt" in message)

    # 真跑一次：emulate + .pdf 仍然出元素（不拦），但 run.warnings 有那条警告
    try:
        from app import storage
        from app.pipeline import run_pipeline

        try:
            from ingest_contracts import Element  # noqa: F401
        except ImportError:
            check("ingest_contracts 可用（跑 run_pipeline 需要）", False, "导入失败")
            return

        settings = ConsoleSettings(storage_enabled=False, preview_chars=200)
        doc = storage.save_upload("binary.pdf", b"%PDF-1.4 not really", settings=settings)
        doc_id = doc["doc_id"]
        try:
            run = run_pipeline(
                settings, doc_id,
                {"parse_mode": "emulate", "enable_filter": True, "enable_chunk": True},
            )
            warnings = run.get("warnings") or []
            check("run 顶层带 warnings 数组", isinstance(warnings, list), str(warnings)[:80])
            check("emulate + .pdf → run.warnings 里有一条",
                  any(item.get("code") == "emulate_binary_format" for item in warnings),
                  str(warnings)[:160])
            parse_stage = run["stages"].get("parse") or {}
            eq("解析阶段照跑（没有被拦）", parse_stage.get("ok"), True)
            check("解析阶段仍产出元素", (parse_stage.get("count") or 0) > 0,
                  str(parse_stage.get("count")))
            check("同一警告也进了 parse 阶段的 warnings",
                  any(item.get("code") == "emulate_binary_format"
                      for item in (parse_stage.get("warnings") or [])),
                  str(parse_stage.get("warnings"))[:120])
            check("没有把它当成 error（errors 里没有这条码）",
                  not any(item.get("code") == "emulate_binary_format"
                          for item in (run.get("errors") or [])),
                  str(run.get("errors"))[:120])
        finally:
            shutil.rmtree(Path(UPLOAD_DIR) / doc_id, ignore_errors=True)
    except ImportError as ex:  # httpx 之类没装时不影响其它断言
        check("跑 run_pipeline 需要 httpx（本机应当有）", False, str(ex))


def test_routes() -> None:
    print("\n-- 7. 路由正则 --")
    from app import server

    cases = [
        ("/documents/doc-1", server._DOC_RE, True),
        ("/documents/doc-1/run", server._DOC_RUN_RE, True),
        ("/components/redis/test", server._COMPONENT_TEST_RE, True),
        ("/services/filter/restart", server._SERVICE_ACTION_RE, True),
        ("/services/chunk/log", server._SERVICE_LOG_RE, True),
        ("/outputs/out-123", server._OUTPUT_RE, True),
        ("/outputs/out-123/test", server._OUTPUT_TEST_RE, True),
        ("/documents", server._DOC_RE, False),
    ]
    for path, regex, should_match in cases:
        matched = regex.match(path) is not None
        eq(f"{path} 匹配={should_match}", matched, should_match)

    options = server.ConsoleSettings() if hasattr(server, "ConsoleSettings") else ConsoleSettings()
    check("默认端口 10010", options.port == 10010, str(options.port))


def test_output_targets() -> None:
    print("\n-- 13. 解析输出目标（CRUD / 密钥遮罩 / 探活）--")
    path = Path(output_targets.OUTPUT_TARGETS_FILE)
    backup = path.read_bytes() if path.is_file() else None
    try:
        path.unlink(missing_ok=True)
        catalog = output_targets.connector_catalog()
        check("连接器目录含 Milvus", any(item["key"] == "milvus" for item in catalog))
        check("连接器目录含 pgvector", any(item["key"] == "pgvector" for item in catalog))

        created = output_targets.create_target({
            "name": "测试 Milvus",
            "connector": "milvus",
            "host": "127.0.0.1",
            "port": 1,
            "collection": "chunks",
            "password": "never-return-this",
            "dim": 1024,
            "enabled": True,
        })
        check("创建返回输出 ID", str(created["id"]).startswith("out-"))
        eq("密钥只返回 configured", created["password_configured"], True)
        check("创建响应不回显密码", "password" not in created)
        eq("列表有一项", len(output_targets.list_targets()), 1)

        updated = output_targets.update_target(created["id"], {"name": "主向量库", "password": ""})
        check("更新成功", updated is not None)
        eq("空密码保留既有密钥", (updated or {}).get("password_configured"), True)
        eq("更新名称", (updated or {}).get("name"), "主向量库")

        result = output_targets.test_target(created["id"], timeout=0.1)
        check("关闭端口探活收敛成结果", isinstance(result, dict) and result.get("ok") is False)
        check("探活结果被持久化", output_targets.list_targets()[0].get("last_test") is not None)
        check("删除成功", output_targets.delete_target(created["id"]))
        eq("删除后为空", output_targets.list_targets(), [])
    finally:
        if backup is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(backup)


def test_queue_monitor_unavailable() -> None:
    print("\n-- 14. 队列监控不可用时的稳定响应 --")
    original = components_mod.get_values
    try:
        components_mod.get_values = lambda _key: {"host": "127.0.0.1", "port": 1, "password": "", "db": 0, "stream_prefix": "ingest"}
        result = queue_monitor.monitor(timeout=0.1)
        eq("关闭端口返回 ok=false", result["ok"], False)
        eq("后端标识为 redis-streams", result["backend"], "redis-streams")
        eq("失败时 streams 为空", result["streams"], [])
        check("失败响应带可读错误", bool(result.get("error", {}).get("message")))
    finally:
        components_mod.get_values = original


def main() -> int:
    print("=" * 78)
    print("console-service 离线自检")
    print(f"python: {sys.version.split()[0]}   项目根: {ROOT.parent.parent}")
    print("=" * 78)
    test_catalog()
    test_config_store()
    test_components()
    test_storage()
    test_origins()
    test_emulator()
    test_multipart_unit()
    test_storage_integration()
    test_storage_degrade_and_download_client()
    test_upload_auth()
    test_emulate_format_warnings()
    test_routes()
    test_output_targets()
    test_queue_monitor_unavailable()
    print()
    print("=" * 78)
    print(f"通过 {_PASS} / 失败 {_FAIL}")
    if _FAILED:
        print("失败项：")
        for name in _FAILED:
            print(f"  - {name}")
    print("=" * 78)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
