"""console-service 真机端到端验证（需要控制台已在 10010 运行）。

验证五块功能**真的通了**，而不只是接口存在：

1. 上传文件 —— **两种请求体都验**：新的 multipart/form-data（解析器样式）与
   旧的原始字节流 + ``X-File-Name``（``console-ui/`` 现在用的那条，必须向后兼容）
2. 跑流水线 → 检查解析元素 / 切片 / **二次切片判定**
3. 配置开关：目录、三态值、写入覆盖、重启提示、重置
4. 组件探测（探一个必然关闭的端口，必须是 ``ok=false`` 而不是接口报错）
5. 契约守卫：把 ``parser_chunk_max_chars`` 压到极小，必须**响亮失败**

上传的两种样式都必须落到同一套存储 + 元数据（``document.storage`` / ``warnings``），
storage-service 没起时降级为本地副本并给 warning —— 这里两种情形都接受，只断言
"字段齐全且自洽"。

用法（由 ``scripts/run_console_e2e.ps1`` 调用）::

    $env:PYTHONPATH='...\\packages\\ingest_contracts\\src'
    & '<conda python>' scripts\\e2e_console.py

只用标准库（``urllib``）：本机装不了 requests，且**不能** ``import cgi``（3.13 已移除），
所以 multipart 请求体在这里自己按 RFC 7578 拼。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE = "http://127.0.0.1:10010"
ROOT = Path(__file__).resolve().parent.parent

_PASS = 0
_FAIL = 0
_FAILED: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if ok:
        _PASS += 1
        print(f"  [PASS] {label}" + (f"  | {detail}" if detail else ""), flush=True)
    else:
        _FAIL += 1
        _FAILED.append(label)
        print(f"  [FAIL] {label}  | {detail}", flush=True)


def request(method: str, path: str, *, body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(f"{BASE}{path}", data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=300) as response:  # noqa: S310
            raw = response.read()
            return response.status, raw
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def get_json(path: str) -> tuple[int, dict]:
    status, raw = request("GET", path)
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return status, {}


def post_json(path: str, payload: dict) -> tuple[int, dict]:
    status, raw = request(
        "POST", path, body=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return status, {}


def build_multipart(
    *,
    filename: str,
    data: bytes,
    content_type: str,
    fields: dict[str, str],
) -> tuple[str, bytes]:
    """自己拼 multipart/form-data 请求体（不 import cgi，也不用 requests）。"""
    boundary = f"----e2eConsoleBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            ).encode("utf-8")
            + str(value).encode("utf-8")
            + b"\r\n"
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
        ).encode("utf-8")
        + data
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def upload_multipart(
    *,
    filename: str,
    data: bytes,
    content_type: str,
    fields: dict[str, str],
    token: str = "",
) -> tuple[int, dict]:
    header, body = build_multipart(
        filename=filename, data=data, content_type=content_type, fields=fields
    )
    headers = {"Content-Type": header}
    if token:
        headers["X-Internal-Token"] = token
    status, raw = request("POST", "/upload", body=body, headers=headers)
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return status, {}


def assert_upload_envelope(label: str, document: dict, body: dict) -> dict:
    """断言 ``{ok, document}`` 信封 + ``document.storage`` / ``warnings`` 自洽。

    返回 ``document["storage"]``，供调用方继续断言。**storage 成功与降级都算通过** ——
    降级时（storage-service 没起）必须给出可读 warning，这才是要验的东西。
    """
    storage = document.get("storage")
    check(f"{label}: document 带 storage 字段", isinstance(storage, dict), str(storage)[:120])
    storage = storage if isinstance(storage, dict) else {}
    check(
        f"{label}: storage.purpose=document（统一上传样式的落点）",
        storage.get("purpose") == "document",
        str(storage.get("purpose")),
    )
    check(
        f"{label}: storage 有 enabled/uploaded 两个布尔位",
        isinstance(storage.get("enabled"), bool) and isinstance(storage.get("uploaded"), bool),
        f"enabled={storage.get('enabled')!r} uploaded={storage.get('uploaded')!r}",
    )
    warnings = body.get("warnings")
    check(
        f"{label}: 响应顶层带 warnings 数组",
        isinstance(warnings, list),
        str(warnings)[:120],
    )
    warnings = warnings if isinstance(warnings, list) else []
    if storage.get("uploaded"):
        check(
            f"{label}: storage 上传成功 → 键落在 documents/ 前缀",
            bool(storage.get("bucket")) and str(storage.get("path")).startswith("documents/"),
            f"bucket={storage.get('bucket')!r} path={storage.get('path')!r}",
        )
        check(f"{label}: storage 成功时不报降级 warning", not warnings, str(warnings)[:120])
    else:
        check(
            f"{label}: storage 降级 → 给出可读 warning",
            any("storage-degraded" in str(item) for item in warnings),
            str(warnings)[:160],
        )
        check(
            f"{label}: 降级时 storage.error 说明原因",
            bool(str(storage.get("error") or "").strip()),
            str(storage.get("error"))[:120],
        )
    return storage


def main() -> int:
    print("=" * 78)
    print("console-service 端到端验证")
    print(f"base: {BASE}")
    print("=" * 78)

    # ---------------------------------------------------------------- #
    print("\n-- 1. 健康与服务 --")
    status, health = get_json("/health")
    check("GET /health 返回 200", status == 200, str(status))
    check("健康体带 ok=true", health.get("ok") is True, str(health)[:80])
    pipeline = {item["name"]: item for item in health.get("pipeline", [])}
    check("报告四个服务", set(pipeline) == {"parse", "filter", "chunk", "embed"}, str(sorted(pipeline)))
    check("parse 标为外部依赖", pipeline.get("parse", {}).get("kind") == "external")

    print("\n-- 2. 通过控制台启动受管服务 --")
    for name in ("filter", "chunk"):
        status, body = post_json(f"/services/{name}/start", {})
        alive = any(
            item["name"] == name and item["alive"] for item in (body.get("services") or [])
        )
        check(f"启动 {name} 并探活成功", status == 200 and body.get("ok") and alive,
              f"status={status} ok={body.get('ok')} alive={alive} err={body.get('error')}")

    print("\n-- 3. 上传文件（新样式：multipart/form-data，解析器样式） --")
    # Keep the fixture inside this repository so the check works in a clean clone
    # and does not depend on a sibling workspace document.
    sample = ROOT / "README.md"
    if not sample.is_file():
        candidates = sorted(ROOT.glob("*.md"))
        sample = candidates[0] if candidates else None
    if sample is None:
        check("找到用于上传的样例文档", False, "工作区没有 .md")
        return 1
    data = sample.read_bytes()
    status, uploaded = upload_multipart(
        filename=sample.name,
        data=data,
        content_type="text/markdown",
        fields={
            "kb_code": "kb-e2e",
            "business_domain_code": "domain-e2e",
            "source_type": "console_e2e",
        },
    )
    check("multipart 上传返回 200", status == 200, f"status={status} body={str(uploaded)[:160]}")
    check("multipart 上传 ok=true", uploaded.get("ok") is True, str(uploaded)[:160])
    document = uploaded.get("document") or {}
    doc_id = document.get("doc_id")
    check("拿到 doc_id", bool(doc_id), str(doc_id))
    check("文件名取自 multipart 的 file 段", document.get("name") == sample.name,
          f"{document.get('name')!r} vs {sample.name!r}")
    check("大小与源文件一致", document.get("size") == len(data), f"{document.get('size')} vs {len(data)}")
    check("算出了 sha256", len(str(document.get("sha256") or "")) == 64)
    check("带上 multipart 的 kb_code", document.get("kb_code") == "kb-e2e", str(document.get("kb_code")))
    check("带上 multipart 的 business_domain_code",
          document.get("business_domain_code") == "domain-e2e",
          str(document.get("business_domain_code")))
    assert_upload_envelope("multipart", document, uploaded)
    if not doc_id:
        return 1

    print("\n-- 3b. 上传文件（旧样式：原始字节流 + X-File-Name，必须向后兼容） --")
    legacy_status, legacy_raw = request(
        "POST",
        "/upload",
        body=data,
        headers={
            "Content-Type": "application/octet-stream",
            "X-File-Name": urllib.parse.quote(sample.name),
            "X-Kb-Code": "kb-legacy",
            "X-Business-Domain-Code": "domain-legacy",
        },
    )
    try:
        legacy_body = json.loads(legacy_raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        legacy_body = {}
    check("旧样式上传仍返回 200", legacy_status == 200, f"status={legacy_status}")
    legacy_document = legacy_body.get("document") or {}
    legacy_doc_id = legacy_document.get("doc_id")
    check("旧样式也能拿到 doc_id", bool(legacy_doc_id), str(legacy_doc_id))
    check("旧样式大小一致", legacy_document.get("size") == len(data),
          f"{legacy_document.get('size')} vs {len(data)}")
    check("旧样式 sha256 与新样式一致（同一份内容）",
          legacy_document.get("sha256") == document.get("sha256"),
          f"{legacy_document.get('sha256')} vs {document.get('sha256')}")
    check("旧样式的 meta 也带 kb_code", legacy_document.get("kb_code") == "kb-legacy",
          str(legacy_document.get("kb_code")))
    assert_upload_envelope("旧样式", legacy_document, legacy_body)
    check("两种样式的 doc_id 不同（各自独立成文档）",
          bool(legacy_doc_id) and legacy_doc_id != doc_id,
          f"{legacy_doc_id} vs {doc_id}")

    try:
        # ------------------------------------------------------------ #
        print("\n-- 4. 跑流水线（统一口径） --")
        status, body = post_json(
            f"/documents/{doc_id}/run",
            {"parse_mode": "emulate", "enable_filter": True, "enable_chunk": True,
             "unify_parser_chunking": True},
        )
        run = body.get("run") or {}
        check("run 接口返回 200", status == 200, str(status))
        check("run.ok=true", run.get("ok") is True, str(run.get("errors"))[:200])
        stages = run.get("stages") or {}
        check("三个阶段都有产物", set(stages) == {"parse", "filter", "chunk"}, str(sorted(stages)))
        parse_stage = stages.get("parse") or {}
        filter_stage = stages.get("filter") or {}
        chunk_stage = stages.get("chunk") or {}
        element_count = filter_stage.get("count") or parse_stage.get("count") or 0
        chunk_count = chunk_stage.get("count") or 0
        check("解析出多个元素（emulate 已按解析侧切片）", element_count > 1, f"{element_count} 个")
        check("切出了 chunk", chunk_count > 0, f"{chunk_count} 个")
        check("每个解析元素都带 pre_chunked（统一切片口径生效）",
              all((el.get("metadata") or {}).get("pre_chunked") for el in (filter_stage.get("elements") or [])),
              "")
        check("记录了新标注数量", isinstance(parse_stage.get("unified_pre_chunked"), int),
              str(parse_stage.get("unified_pre_chunked")))

        chunks = chunk_stage.get("chunks") or []
        missing_origin = [c for c in chunks if (c.get("origin") or {}).get("element_id") is None]
        check("每个 chunk 都能归属到解析元素", not missing_origin,
              f"{len(missing_origin)}/{len(chunks)} 个归不上")
        resplit = [c for c in chunks if (c.get("origin") or {}).get("resplit")]
        check("给出了 resplit 判定（字段存在）",
              all("resplit" in (c.get("origin") or {}) for c in chunks), "")
        check("统一口径下没有二次切片", not resplit, f"{len(resplit)} 个被二次切片")
        check("chunk 带 chunk_id / milvus_id",
              all(c.get("chunk_id") and c.get("milvus_id") is not None for c in chunks), "")
        check("chunk 带 dense_text（向量化输入）", all(c.get("dense_text") for c in chunks), "")
        check("耗时已记录", isinstance(run.get("elapsed_ms"), (int, float)), str(run.get("elapsed_ms")))

        # 旧口径：模拟历史形态 —— 元素按 4000 字符粗切且**不打 pre_chunked**
        # （`.txt` 整篇一个元素、多数格式还没打标记的那个年代）。
        # 这种元素超出下游 512 token 预算，会被**二次切片**。
        print("\n-- 5. 跑流水线（旧口径：粗切且未打标记 → 应被二次切片） --")
        status, body2 = post_json(
            f"/documents/{doc_id}/run",
            {"parse_mode": "emulate", "emulate_cap": 4000,
             "emulate_mark_pre_chunked": False,
             "unify_parser_chunking": False,
             "chunk_index_mode": "legacy", "enable_filter": True, "enable_chunk": True},
        )
        run2 = body2.get("run") or {}
        stages2 = run2.get("stages") or {}
        chunks2 = (stages2.get("chunk") or {}).get("chunks") or []
        resplit2 = [c for c in chunks2 if (c.get("origin") or {}).get("resplit")]
        check("旧口径下 chunk 多于解析元素（元素被再次切开）",
              len(chunks2) > (stages2.get("parse") or {}).get("count", 0),
              f"{len(chunks2)} 块 > {((stages2.get('parse') or {}).get('count'))} 元素")
        check("旧口径下能识别出二次切片", len(resplit2) > 0,
              f"{len(resplit2)}/{len(chunks2)} 个被二次切片")
        if resplit2:
            note = (resplit2[0].get("origin") or {}).get("note")
            check("二次切片的说明可读", "二次切片" in str(note), str(note)[:60])
            check("二次切片的 chunk 能归到源元素",
                  (resplit2[0].get("origin") or {}).get("element_id") is not None,
                  str((resplit2[0].get("origin") or {}).get("element_id")))

        # ------------------------------------------------------------ #
        print("\n-- 6. 契约守卫（把上限压到极小，必须响亮失败） --")
        status, body3 = post_json(
            f"/documents/{doc_id}/run",
            {"parse_mode": "emulate", "unify_parser_chunking": True,
             "parser_chunk_max_chars": 20, "enable_filter": True, "enable_chunk": True},
        )
        run3 = body3.get("run") or {}
        errors = run3.get("errors") or []
        check("守卫触发 → run.ok=false", run3.get("ok") is False, str(run3.get("ok")))
        check("错误阶段标为 guard", any(e.get("stage") == "guard" for e in errors), str(errors)[:120])
        check("错误码为 parser_chunk_contract",
              any(e.get("code") == "parser_chunk_contract" for e in errors), str(errors)[:160])
        guard_message = next((e.get("message") for e in errors if e.get("stage") == "guard"), "")
        check("错误信息含处置建议（给人看的）", "CHUNKING_ENABLED" in str(guard_message), str(guard_message)[:80])
        check("守卫触发时没有切出 chunk",
              not ((run3.get("stages") or {}).get("chunk") or {}).get("chunks"), "")

        # ------------------------------------------------------------ #
        print("\n-- 7. 配置开关 --")
        status, catalog = get_json("/config/catalog")
        groups = catalog.get("groups") or []
        check("拿到开关目录", status == 200 and catalog.get("total", 0) > 300,
              f"total={catalog.get('total')} groups={len(groups)}")
        check("分组带来源文件", all(g.get("source") for g in groups), "")

        status, values = get_json("/config/values")
        vals = values.get("values") or {}
        check("拿到三态值", status == 200 and "CHUNKING_MAX_CHARACTERS" in vals, str(len(vals)))
        entry = vals.get("INGEST_UNIFY_PARSER_CHUNKING") or {}
        check("三态字段齐全（default/override/effective/source）",
              {"default", "override", "effective", "source"} <= set(entry), str(entry))

        status, applied = post_json("/config/values", {"values": {"INGEST_UNIFY_PARSER_CHUNKING": False}})
        check("写入覆盖成功", status == 200 and applied.get("ok") is True, str(applied)[:100])
        check("提示需要重启编排器", "orchestrator" in (applied.get("restart_required") or []),
              str(applied.get("restart_required")))
        status, values2 = get_json("/config/values")
        changed = (values2.get("values") or {}).get("INGEST_UNIFY_PARSER_CHUNKING") or {}
        check("覆盖后 source=override", changed.get("source") == "override", str(changed))
        check("覆盖后 effective=false", changed.get("effective") is False, str(changed.get("effective")))

        status, preview = get_json("/config/preview")
        check("preview 含刚写的覆盖", "INGEST_UNIFY_PARSER_CHUNKING=false" in str(preview.get("text")),
              str(preview.get("text"))[-60:].replace("\n", "|"))

        status, reset = post_json("/config/reset", {})
        check("重置覆盖成功", status == 200 and reset.get("ok") is True, str(reset)[:80])
        status, values3 = get_json("/config/values")
        back = (values3.get("values") or {}).get("INGEST_UNIFY_PARSER_CHUNKING") or {}
        check("重置后回到 default", back.get("source") == "default", str(back.get("source")))

        # ------------------------------------------------------------ #
        print("\n-- 8. 组件接入 --")
        status, comps = get_json("/components")
        listing = comps.get("components") or []
        check("拿到 8 个组件", status == 200 and len(listing) == 8, str(len(listing)))
        check("每个组件带 fields 与 values",
              all(c.get("fields") and isinstance(c.get("values"), dict) for c in listing), "")

        # 探一个必然关闭的端口：HTTP 200 + result.ok=false
        post_json("/components/redis", {"values": {"host": "127.0.0.1", "port": 1, "password": ""}})
        status, tested = post_json("/components/redis/test", {})
        result = tested.get("result") or {}
        check("探测接口返回 200（探活失败不是接口错误）", status == 200, str(status))
        check("关闭端口 → result.ok=false", result.get("ok") is False, str(result.get("ok")))
        check("给出可读原因", len(str(result.get("detail") or "")) > 4, str(result.get("detail"))[:70])
        check("带耗时", isinstance(result.get("elapsed_ms"), (int, float)), str(result.get("elapsed_ms")))

        # 探真实的 Ollama（大概率没装，同样必须是 ok=false 而不是崩）
        status, tested2 = post_json("/components/model/test", {})
        result2 = tested2.get("result") or {}
        check("模型探测优雅返回", status == 200 and isinstance(result2.get("ok"), bool),
              str(result2.get("detail"))[:70])

        # ------------------------------------------------------------ #
        print("\n-- 9. 文档列表与删除 --")
        status, docs = get_json("/documents")
        listing = docs.get("documents") or []
        entry = next((d for d in listing if d.get("doc_id") == doc_id), None)
        check("文档出现在列表里", entry is not None, "")
        if entry is not None:
            check("列表项带 storage 信息（bucket/backend/path）",
                  isinstance(entry.get("storage"), dict)
                  and "bucket" in entry["storage"] and "backend" in entry["storage"]
                  and "path" in entry["storage"],
                  str(entry.get("storage"))[:140])
            check("列表项带 warnings 数组", isinstance(entry.get("warnings"), list),
                  str(entry.get("warnings"))[:100])
        check("旧样式上传的文档也在列表里",
              any(d.get("doc_id") == legacy_doc_id for d in listing), str(legacy_doc_id))
        status, detail = get_json(f"/documents/{doc_id}")
        check("详情带最近一次 run", status == 200 and isinstance(detail.get("run"), dict), "")
        check("详情也带 storage", isinstance((detail.get("document") or {}).get("storage"), dict),
              str((detail.get("document") or {}).get("storage"))[:120])

        # 跑一次流水线后的 run 必须带 warnings 数组（文本类文件不该有格式警告）
        status, after = get_json(f"/documents/{doc_id}")
        run_after = after.get("run") or {}
        check("run 顶层带 warnings 数组", isinstance(run_after.get("warnings"), list),
              str(run_after.get("warnings"))[:120])
        check(".md 是文本类 → 没有 emulate 格式警告",
              not any(str(w.get("code")) == "emulate_binary_format"
                      for w in (run_after.get("warnings") or [])),
              str(run_after.get("warnings"))[:140])

        status, _ = request("DELETE", f"/documents/{doc_id}")
        check("删除文档成功", status == 200, str(status))
        status, _ = get_json(f"/documents/{doc_id}")
        check("删除后再取返回 404", status == 404, str(status))

        status, _ = request("DELETE", f"/documents/{legacy_doc_id}")
        check("删除旧样式上传的文档成功（收尾清理）", status == 200, str(status))

        # ------------------------------------------------------------ #
        print("\n-- 10. 静态兜底页 --")
        status, raw = request("GET", "/")
        check("GET / 返回 HTML", status == 200 and b"<html" in raw.lower(), str(status))

    finally:
        # 收尾：停掉本控制台启动的服务（不删用户的文档目录）
        for name in ("filter", "chunk"):
            post_json(f"/services/{name}/stop", {})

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
    sys.exit(main())
