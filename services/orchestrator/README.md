# orchestrator（摄入链路编排器）

把四个微服务串成一条摄入链路：**解析 → 过滤 → 二次切片 → 向量化**。

对应原单体的 `document_service.ingest_from_local_file`
（`reemoon-ai-sys/app/services/document_service.py:1714-1948`），
但把四段实现换成四次服务调用，并**不落库**（载荷交给调用方）。

* 端口：`10000`（`INGEST_ORCHESTRATOR_PORT`）
* 入口：`POST /v1/ingest`（multipart）、`POST /v1/ingest/elements`（JSON，跳过解析）、`GET /health`
* domain 入口：`IngestPipeline.run_file(...)` / `run_elements(...)`

---

## 1. 三种传输（`IngestPipeline` 只依赖 `Transport` 协议）

| 模式 | 解析 | 过滤 / 切片 / 向量化 | 说明 |
|---|---|---|---|
| `http` | HTTP | HTTP | 默认 |
| **`hybrid`** | **HTTP** | **MQ** | 当前唯一可用的 MQ 形态 |
| `mq` | ❌ 显式报错 | MQ | 解析阶段需传字节，等解析服务支持 `source_uri` |

```
IngestPipeline ──► Transport (Protocol)
                     ├─ HTTPTransport      httpx；解析阶段走 multipart
                     ├─ MqTransport        请求-应答；Broker 可插拔
                     │    ├─ RedisStreamBroker   生产
                     │    └─ InMemoryBroker      离线自检
                     └─ HybridTransport    解析→HTTP，其余→MQ
```

`INGEST_TRANSPORT=http|hybrid|mq` 切换。`hybrid` 是最实用的折中：既拿到了
MQ 对下游三段的解耦与削峰，又不用改那个逐字复制来的解析服务。

`HybridTransport` 会把"需要传字节的阶段却被路由到 MQ"这种情况**显式报错**（不可重试），
避免出现"看似成功但文件没传"的静默错误。

---

## 2. 两个必须知道的端点细节

### 2.1 解析阶段的路径不是 `/v1/parse`

解析服务是逐字复制来的既有服务，端点是 `POST /api/v1/extractor`。
所以给它单独配了 `Endpoint.path`（`DEFAULT_PARSE_PATH`，环境变量 `INGEST_PARSE_PATH`）。
其余三个阶段用本项目约定的 `/v1/<stage>`。

### 2.2 解析响应里没有 `document_id`，必须回填

既有解析服务只返回 `status/filename/file_type/elements_count/elements/warnings`。
而 `chunk_id = SHA256("doc|type|sha1(content)|occurrence")` **强依赖 `document_id`**，
所以 `run_file` 在拿到响应后会回填自己已知的值：

```python
parsed = ParseResult.model_validate(body)
parsed.document_id = options.document_id or parsed.document_id
```

`ParseResult` / `Element` 用 `extra="allow"` 容忍解析服务的额外键（如 `elements_count`），
因此**无需改动解析服务**即可互通。

---

## 3. 失败语义（对齐原实现）

| 情况 | 行为 |
|---|---|
| 解析器 `warnings[].stage ∈ {ocr,vlm,upload,figure}` | **整单失败**（可重试）——对齐 `file_parser.py:392-403` |
| 下游 5xx / 超时 / 连接失败 | `TransportError(retryable=True)` |
| 下游 4xx | `TransportError(retryable=False)`，不重试 |
| 下游响应 `status == "failed"` | `TransportError(retryable=True)` |
| 解析结果为空 | `IngestResult.status = "failed"` |
| 过滤后为空 | `IngestResult.status = "partial"`，跳过切片与向量化 |
| `stop_on_stage_error=False` | 记录 warning 继续（灰度排查用） |

**重试默认 1 次（即不重试）**，与原实现"无重试、靠 MQ 重投"的口径一致；
要开重试显式配 `INGEST_MAX_ATTEMPTS`。

---

## 4. 编排产物

`IngestResult` 含四个阶段各自的原始结果 + 汇总：

```jsonc
{
  "status": "success",              // success | partial | failed
  "document_id": "doc-1",
  "parse":  { /* ParseResult */ },
  "filter": { /* FilterResult */ },
  "chunk":  { /* ChunkResult */ },
  "embed":  { /* EmbedResult, 含 payloads */ },
  "chunks_total": 11,
  "collection_stats": { "reemoon_ai_text": 8, "reemoon_ai_table": 3 },
  "element_type_counts": { "text": 9, "table": 3 },
  "warnings": [],
  "stage_timings_ms": { "parse": 12034.5, "filter": 12.1, "chunk": 45.7, "embed": 890.2 },
  "trace_id": "…"
}
```

`stage_timings_ms` 是原实现没有的能力（原来只能靠日志估）。用它定位瓶颈时注意：
实测 `parse` 与 `embed` 是两个量级的大头，`filter`/`chunk` 都在毫秒级。

---

## 5. 关键实现细节（踩过的坑）

1. **必须同时下发 `inputs` 和 `chunks` 给向量化服务**。只给 `inputs`
   （`chunk_id` + `dense_text`）时，载荷里的 `text` 会退化成 `dense_text`——
   而 table 的 `dense_text` 是**去 HTML 的纯文本**，拿它当 `text` 写库会让
   Milvus 的 BM25 对纯文本建索引，**表格结构彻底丢失**。
2. **`Endpoint.path` 覆盖**是解析服务能复用的前提（见 §2.1）。
3. **`document_id` 回填**（见 §2.2）。
4. **传输实现必须注入 client 以便离线验证**：`HTTPTransport(client=...)` 可塞
   `httpx.MockTransport`，`MqTransport(broker=...)` 可塞 `InMemoryBroker`，
   于是全部编排逻辑都能在无网络、无 fastapi、无 redis 的情况下被测。

---

## 6. 验证

```powershell
# 离线自检（59 项：编排、失败语义、HTTP/MQ/Hybrid 三种传输）
$env:PYTHONPATH="$contracts;$PSScriptRoot"   # contracts = packages\ingest_contracts\src
& 'D:\CompilePackage\conda\python.exe' -m tests.selfcheck

# 全链路对拍（四个真实服务，一键起停）
powershell -ExecutionPolicy Bypass -File ..\..\scripts\run_e2e.ps1
```

> ⚠️ 不要把 python 输出用管道接给 `Select-Object` —— 本机执行沙箱会拒绝这种管道捕获。

---

## 7. 与原实现的差异

| # | 差异 | 等价性 |
|---|---|---|
| 1 | 原实现"边算边写"（Milvus + MySQL 交织、失败补偿回滚） | **不等价（有意）**：向量化只产出载荷，写库与事务交给调用方 |
| 2 | 原实现写本地临时文件后调 HTTP | **等价**：直接 multipart 上传字节，少一次磁盘往返 |
| 3 | 阶段耗时独立统计 | 纯新增 |
| 4 | 重试默认 1 次 | 与原实现"无重试"一致 |

**未迁移**（属写库侧，见 `docs/03-迁移与差异说明.md` 第 5 节）：
Milvus upsert/flush、快照与补偿回滚、孤儿清理、MySQL `document_chunks` 写入、
文件级 MD5 去重、文档状态回写、文档数重算、密级口径计算。

---

## 8. 未能确认的点

1. **HTTP 层未经 uvicorn 真实启动**：本机装不上 fastapi，`create_app` / 路由注册
   只在 `scripts/serve_stage.py`（stdlib 壳）里被间接验证过。
2. **未与真实解析服务联调**：需要 Python ≥3.14 + `unstructured` 全家桶 + 远程
   OCR/VLM，本机不可得；对拍用的是结构与真实响应逐字段一致的桩。
3. **MQ 的 `RedisStreamBroker` 未经真实 Redis 验证**：只测了 `InMemoryBroker`；
   `redis` 包本机也没有。
