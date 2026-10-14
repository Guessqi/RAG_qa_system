"""console-service 离线自检（不需要起任何服务、不需要 fastapi）。

覆盖：

* 配置目录抽取（含各服务的三种 ``_env*`` 写法、类型/默认值/说明/分组、旧名兼容）
* 三态值（default / override / effective）与覆盖文件读写、重置
* 组件注册表与**探测失败的兜底**（探测一个关闭的端口必须返回 ``ok=False`` 而不是抛异常）
* 上传/读取/删除的落盘往返
* "二次切片"判定（``_annotate_origins``）—— 这是功能 2 的核心逻辑
* 路由正则
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import components as components_mod  # noqa: E402
from app import config_store  # noqa: E402
from app.config_catalog import SOURCES, build_catalog, extract_service  # noqa: E402
from app.pipeline import _annotate_origins, _fallback_segments  # noqa: E402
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
        "重复项仅为已知的跨服务变量（编排器与向量化服务都读）",
        duplicates,
        ["INGEST_EMBED_BATCH_SIZE", "INGEST_EMBED_MODEL"],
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
        "8 个组件",
        keys,
        ["redis", "mysql", "mq", "registry", "model", "vlm", "ocr", "image_storage"],
    )
    listing = components_mod.list_components()
    eq("list_components 数量", len(listing), 8)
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


def test_routes() -> None:
    print("\n-- 7. 路由正则 --")
    from app import server

    cases = [
        ("/documents/doc-1", server._DOC_RE, True),
        ("/documents/doc-1/run", server._DOC_RUN_RE, True),
        ("/components/redis/test", server._COMPONENT_TEST_RE, True),
        ("/services/filter/restart", server._SERVICE_ACTION_RE, True),
        ("/services/chunk/log", server._SERVICE_LOG_RE, True),
        ("/documents", server._DOC_RE, False),
    ]
    for path, regex, should_match in cases:
        matched = regex.match(path) is not None
        eq(f"{path} 匹配={should_match}", matched, should_match)

    options = server.ConsoleSettings() if hasattr(server, "ConsoleSettings") else ConsoleSettings()
    check("默认端口 10010", options.port == 10010, str(options.port))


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
    test_routes()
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
