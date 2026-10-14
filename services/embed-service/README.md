# embed-service（摄入链路第 4 阶段：向量化）

**本服务只算向量、只产出「待写入载荷」。**

* ❌ 不连 Milvus、不连 MySQL、不读不写任何数据库；
* ❌ 不生成 `sparse_vector`（由 Milvus 服务端 BM25 Function 生成）；
* ❌ 不做 `insert` / `upsert` / `delete` / `flush`；
* ✅ 计算 dense 向量（1024 维，`bge-m3:latest`）；
* ✅ 产出与 `_document_to_dict` 字段一致、按 `MILVUS_BATCH_SIZE=100` 分好组的 Milvus 行载荷，
  由调用方决定是否写库。

来源逻辑（只读参考，**未修改**）：`D:\Code\reemoon-ai-develop\reemoon-ai-sys\`。

---

## 1. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/embed` | body = `EmbedRequest.model_dump()`（含 `inputs` **与 `chunks`**）→ `EmbedResult.model_dump()` |
| GET | `/health` | 状态 + 当前后端；**零网络调用**；stub 会被显式标注 |
| GET | `/v1/model` | `{"model": ..., "dim": 1024, "endpoint": ...}`；**零网络调用** |

> **载荷来源**：`EmbedRequest.chunks`（chunk-service 的 `Chunk` 列表，**编排器已下发**）
> 是构造权威载荷的来源；缺失时退化为「只够算向量、不落库」的模式（见 §9.1）。

domain 入口（纯 Python，无 FastAPI / 无 DB）：

```python
from ingest_contracts import EmbedRequest
from app.domain.service import run_embed
from app.domain.backends import build_backend, DeterministicStubBackend

result = run_embed(request, backend=backend, settings=settings)   # -> EmbedResult
```

签名（`app/domain/service.py`）：

```python
def run_embed(
    request: EmbedRequest,
    *,
    backend: EmbeddingBackend,
    settings: EmbedSettings | None = None,
    chunks_info: Sequence[Any] | None = None,   # 可选：进程内行来源覆盖（优先级最高）
) -> EmbedResult
```

载荷来源优先级：**`chunks_info`（进程内显式入参）> `request.chunks`（契约权威来源）
> 退化路径**。`request.chunks` 即为此补齐的契约字段（见 §9.1），HTTP 调用方无需额外参数。

`EmbedResult` 的字段完全来自共享契约，未新增/改名：`status / document_id / model / dim /
vectors / payloads / warnings`。载荷分批信息放在 `warnings` 里的**信息型**条目
（`detail.informational=true`、`detail.source`、`detail.payload_batches`、
`detail.payload_batch_sizes`），因为契约 `extra="forbid"` 没有别的通道可放额外信息。

---

## 2. 目录结构

```
services/embed-service/
├─ README.md
├─ pyproject.toml
├─ app/
│  ├─ __init__.py
│  ├─ main.py                # FastAPI（保护性导入：无 fastapi 也能 import）
│  ├─ settings.py            # 环境变量配置 + 维度硬校验
│  └─ domain/
│     ├─ __init__.py         # 异常基类 + 懒加载转发
│     ├─ backends.py         # EmbeddingBackend 协议 + ollama / stub / null
│     ├─ payload.py          # build_payloads()（_document_to_dict 移植）+ milvus_pk + 分批
│     └─ service.py          # run_embed()：来源解析（chunks/退化）、分批、串行、组装 EmbedResult
└─ tests/
   ├─ __init__.py
   └─ selfcheck.py           # 36 项离线自检（不联网、不需要 fastapi/pytest）
```

---

## 3. 环境变量与默认值

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `INGEST_EMBED_BACKEND` | `ollama` | `ollama` / `stub` / `null`。**默认必须是 ollama** |
| `INGEST_EMBED_MODEL` | `bge-m3:latest` | 对齐 `ingest_file.py:88` |
| `INGEST_OLLAMA_URI`（兼容 `OLLAMA_URI`） | `http://127.0.0.1:11434` | 最终端点 `{uri}/api/embed` |
| `INGEST_EMBED_DIM` | `1024` | **只允许 1024**，其它值直接 `ValidationError` |
| `INGEST_EMBED_BATCH_SIZE` | `10` | 对齐 `llama_index/core/constants.py:8` |
| `INGEST_EMBED_PAYLOAD_BATCH_SIZE` | `100` | 对齐 `document_service.py:267 MILVUS_BATCH_SIZE` |
| `INGEST_EMBED_TIMEOUT_S` | `60` | httpx 超时 |
| `INGEST_EMBED_MAX_RETRIES` | `0` | **默认 0：原实现没有重试**（见 §5） |
| `INGEST_EMBED_RETRY_BACKOFF_S` | `0.5` | 指数退避基数（仅重试时生效） |
| `INGEST_EMBED_WARMUP` | `0`（关） | 原实现无条件预热，这里改为 opt-in（见 §9） |
| `INGEST_EMBED_CHUNK_INDEX_MODE` | `parser_element_id` | 或 `legacy` |

`max_parallel_batches` 是 `Literal[1]`：**批间并发度在类型层面被钉死为 1**，
想改成并发必须改代码，不会靠环境变量悄悄放开。

---

## 4. Backend：可插拔（本服务的设计重点）

协议 `EmbeddingBackend`（`app/domain/backends.py`）：`name` / `model` / `dim` +
`embed(texts, *, model=None) -> list[list[float]]` + `describe()`。
**一次 `embed()` = 一次后端请求 = 一批文本**；切批由 service 统一负责
（便于限流与观测，也便于复刻原实现的批语义）。

| 实现 | 用途 | 端点 | 生产可用 |
|---|---|---|---|
| `OllamaHttpBackend` | 生产实现，httpx 直连 | `POST {base_url}/api/embed` | ✅ |
| `DeterministicStubBackend` | 无网络自检 / 本地联调 | `stub://deterministic-sha256` | ❌ **绝不可用于生产** |
| `NullBackend` | 强制显式配置，fail-loud | `None` | ❌ |

### 4.1 `OllamaHttpBackend`（生产实现）

请求形态与 LlamaIndex `OllamaEmbedding` **一致**（`embeddings/ollama/base.py:102-110`）：

```
POST {base_url}/api/embed
{"model": "bge-m3:latest", "input": ["text1", "text2", ...]}   # 一次 HTTP 打一批
-> 取响应 JSON 的 "embeddings" 字段
```

* base_url 归一化：容忍误配成 `.../api` 或 `.../api/embed`；
* httpx.Client 懒建（构造期**不联网**），可复用连接池；
* 超时 `timeout_s`；
* 响应条数与输入不一致、缺 `embeddings`、非 JSON、非 2xx → 统一抛
  `EmbeddingBackendError`（绝不让错位向量静默流下去）；
* 离线自检用 `httpx.MockTransport` 验证了请求 URL、请求体与响应解析（见 §8）。

**重试：默认 0 次。** 原实现没有任何重试——LlamaIndex `get_text_embedding_batch` 是裸调用
（`core/base/embeddings/base.py:508`），ollama-python 客户端也不重试。默认保持「不重试」
是为了不伪装成比原实现更可靠。建议：

* 生产上建议开启 `INGEST_EMBED_MAX_RETRIES=1~2` 并配 `retry_backoff_s≈0.5`，
  覆盖 Ollama 瞬断 / 模型重载（503）；
* 注意代价：重试时整批文本仍在内存，失败会**放大尾延迟**（一批 10 条 × 60s 超时
  × 重试 2 次 = 最坏 180s），因此重试次数不要超过 2；
* 5xx / 429 会重试，其它 4xx（如 404 模型不存在）**不重试**，重试没有意义。

### 4.2 `DeterministicStubBackend`（离线，⚠️ 禁止生产）

* 由文本 `SHA-256` 扩展出 `dim*4` 字节 → 每 4 字节按**大端无符号整数**映射到 `[-1, 1]`
  → L2 归一化，得到 1024 维**确定性伪向量**；
* 纯整数运算 + `math`，不依赖 numpy，跨平台/跨版本逐位一致；
* 同一文本恒等、不同文本几乎必然不同、`L2 ≈ 1`（自检有断言）；
* ⚠️ **与 bge-m3 语义无关，检索结果无意义**。这一点在三处显式标注：README、模块
  docstring、以及 `GET /health` 的 `is_stub=true` + `production_safe=false` + `warning` 字段
  （`/v1/model` 的 `endpoint` 也显示 `stub://...`，可被监控识别）。

### 4.3 `NullBackend`（可选）

`INGEST_EMBED_BACKEND=null` 时任何 `embed()` 都抛 `BackendNotConfiguredError`，
用于「宁可失败也不要算错」的部署形态（强制运维显式配置）。

---

## 5. 源实现的关键事实（性能与语义）

1. **批间串行、一批一次 HTTP。**
   `llama_index/core/base/embeddings/base.py:492-524`：攒够 `embed_batch_size` 就 flush，
   整个过程是一个 `for` 循环，**没有并发**；`embeddings/ollama/base.py:102-110` 证明 flush
   时调 `client.embed(model=..., input=[texts...])`，即一次 HTTP 打一批。
   默认批大小 `DEFAULT_EMBED_BATCH_SIZE = 10`（`core/constants.py:8`）。
   → 本服务完全复刻：批大小默认 10、批间串行（`max_parallel_batches: Literal[1]`）。
   **1000 条切片 = 100 次串行 HTTP 往返**，这是当前链路的真实吞吐上限。

2. **没有重试。** 见 §4.1。

3. **table 新链路是逐条 embedding。**
   `ingest_file.py:954` 在 `for` 循环里对每个 table 切片单独调
   `emb_model.get_text_embedding(dense_text)`——**一条一次 HTTP**，完全绕过了
   `get_text_embedding_batch` 的批量语义。而 `text/code` 走 `IngestionPipeline`
   （`ingest_file.py:843-894`），由 LlamaIndex 的 `embed_batch_size=10` 批量处理。
   → 同一个文档里 table 与 text 的 embedding 往返次数差一个数量级（N 次 vs N/10 次）。
   本服务统一走批量接口，移植后 table 的往返次数可降到 1/10；这是一个**行为差异**
   （见 §9），如果上游依赖「一条一张表」的时序，需要确认。

4. **`text/code` 的 embedding 输入 ≠ 落库正文。**
   `ingest_file.py:1400-1402` 把 `_build_embedding_metadata()` 的结果塞进
   `metadata[EMBEDDING_METADATA_KEY]`，LlamaIndex 的 metadata 模板会把它拼在正文前
   送进 embedding，而 `text` 字段落的是纯正文。这正是契约里 `Chunk.text`（落库）
   与 `Chunk.dense_text`（送 embedding）分开的原因。

5. **`MILVUS_BATCH_SIZE = 100`（`document_service.py:267`）** 只用于 Milvus 侧的批量
   query/upsert 分批，与 embedding 批大小（10）**不是同一个量**。

6. **同步客户端不能跑在 async 端点里。** `document_service.py:290-294` 明确写到：
   Milvus 客户端是同步的，在 async 方法里直接调用会独占事件循环，
   导致心跳（uvicorn `callback_notify`）停滞并触发 gunicorn WORKER TIMEOUT。
   → 本服务的端点全部写成**同步 `def`**，由 FastAPI 丢到线程池执行。

---

## 6. Milvus schema 记录（`app/ai/retrievals/milvus_schema.py`，共 151 行）

本服务**不建表、不连库**，此处仅记录载荷必须匹配的服务端 schema。

* 常量：`DENSE_DIM = 1024`、`DENSE_FIELD = "vector"`、`SPARSE_FIELD = "sparse_vector"`、
  `TEXT_FIELD = "text"`（:4-7）；`TEXT_MAX_LENGTH = 65535`、`KB_CODE_MAX_LENGTH = 2048`（:19-20）。
* 字段（:23-70）：`id` INT64 主键（`auto_id=False`）→ `vector` FLOAT_VECTOR(1024) →
  `sparse_vector` SPARSE_FLOAT_VECTOR → `text` VARCHAR(65535) `enable_analyzer=True`
  `analyzer_params={"type": "chinese"}` → `doc_id` VARCHAR(32) → `chunk_id` VARCHAR(32) →
  `kb_code` VARCHAR(2048) → `source` VARCHAR(512) → `element_type` VARCHAR(16) →
  `chunk_index` INT64 → `level` INT64 → `disabled` INT64 → `is_deleted` INT64 →
  `metadata` JSON(nullable) → `created_at` VARCHAR(32)；`enable_dynamic_field=True`（:24）。
* 索引（:73-92）：
  * dense：`AUTOINDEX` + `COSINE`（index_name `vector_autindex`）；
  * sparse：`SPARSE_INVERTED_INDEX` + `BM25`，`inverted_index_algo=DAAT_MAXSCORE`、
    `bm25_k1=1.2`、`bm25_b=0.75`（index_name `sparse_bm25_index`）。
* BM25 Function（:62-69）：`text_to_bm25_sparse`，in=`text` → out=`sparse_vector`，
  `FunctionType.BM25`；文本分析器为中文。
* **`sparse_vector` 完全由 Milvus 服务端生成，且不可作为 `output_fields` 取出。**
  → 载荷里**绝不能包含 `sparse_vector`**。本服务在 `build_payloads()` 里对每条载荷做
  `assert_no_sparse_vector()`（顶层与 `metadata` 内嵌两处都查），一旦出现即抛
  `SparseVectorInPayloadError`；自检里专门有「恶意注入必须报错」的用例。
* 兼容性守卫（:95-145）：已存在的 collection 必须同时具备 `text_to_bm25_sparse` Function 与
  两个索引名，否则拒绝写入——这也是「新架构下老 collection 必须显式 drop/recreate」的来源。

---

## 7. 载荷构造（`build_payloads`，移植自 `_document_to_dict`）

### 7.0 两条来源路径（权威 vs 退化）

| | **权威路径**（`EmbedRequest.chunks`，编排器已下发） | 退化路径（`chunks=None`，仅够算向量） |
|---|---|---|
| `text` | `Chunk.text`（table 即 HTML）**严格要求非空，不得回落 `dense_text`** | 回落 `dense_text`（⚠️ 不可落库） |
| `vector` | 由 `Chunk.dense_text` 计算 | 由 `inputs[i].dense_text` 计算 |
| `id` | `Chunk.milvus_id`（缺失即报错） | `milvus_pk(chunk_id)` 推导 |
| `chunk_index` | `Chunk.chunk_index`（**已是最终值**，直接采用，不做 element_id 探测/降级） | 按 inputs 下标编号 |
| `element_type` | `Chunk.element_type` | `text` |
| `kb_code` / `level` / `disabled` / `is_deleted` / `source` / `doc_id` / `parent_id` / `tags` / `created_at` | **`Chunk` 的顶层字段**（`authoritative=True`）；`level=0`/`disabled=0` 如实保留，`created_at` 优先取 `Chunk.created_at`，`doc_id` 为空才回落 `request.document_id` | 默认值 `""`/`1`/`1`/`0`（+ 当前时间），`parent_id`/`tags` 缺失 |
| `metadata` | `Chunk.metadata` 里的解析器元数据（保留字段一律剔除） | 空 |
| 对齐方式 | **按 `chunk_id` 集合严格对齐**（集合不一致直接报错，不按位置静默对齐） | 按位置（inputs 顺序） |
| 告警 | 无 `degraded`、`lost_fields` 为空 | 1 条 `degraded` 告警 + `lost_fields` 列表 |

* 权威路径的 `chunk_index` 语义由 `PayloadOptions.chunk_index_mode="provided"` 表达
  （等价于 `legacy`，但明示「这是 chunk-service 算好的最终值」）；`parser_element_id`
  模式只在调用方直接塞原始解析元素（带 `element_id`）时使用。
* **为什么"看起来像元数据"的字段必须是 `Chunk` 的顶层字段**：它们全都在原实现的
  `_RESERVED_MILVUS_FIELDS`（`ingest_file.py:442-450`）里，也就是**永远不会**进入
  Milvus 的 `metadata` JSON —— chunk-service 的 `Chunk.metadata` 会刻意把它们过滤掉。
  只靠 `metadata` 传递会让信息在服务边界丢失（全链路对拍实测：载荷
  `{(level, kb_code)} == {(1, '')}`）。详见 §9.3。
* 逐字段优先级：**`Chunk` 顶层非空值 > `Chunk.metadata` 同名字段**（后者是兼容旧形态的
  回落，仅在顶层为 `None`/`""` 时生效；`0` / `[]` **不算空**）。
* `Chunk.dense_text` 为空而 `inputs[i].dense_text` 非空时，会回落前者并记 warning；
  两者皆空 → 报错。
* `request.inputs.dense_text` 与 `Chunk.dense_text` 不一致时，**以 `Chunk` 为准**，
  并产出 `inputs_dense_text_ignored_count` 告警（避免上游两个字段不同源而静默算错）。

### 7.1 字段映射

字段顺序与源 `ingest_file.py:645-662` **逐字一致**（已用脚本对源文件做过交叉核对）：

| 字段 | 取值 | 备注 |
|---|---|---|
| `id` | 来源 `milvus_id`；缺失时 `milvus_pk(chunk_id)` | 与源 `chunk_identity.milvus_pk` **逐位一致**（已交叉核对 7 组输入）|
| `vector` | 本服务算出的 dense 向量（1024） | 维度不符即 `EmbedDimensionError` |
| `text` | 来源 `text`；权威路径缺少即报错，退化路径回落 `dense_text` | ⚠️ 见 §7.0 / §9.1 |
| `doc_id` | 来源 `doc_id`/`document_id`/options/`""`（权威路径：`Chunk.doc_id`，空则回落 `request.document_id`） | |
| `chunk_id` | 来源 `chunk_id` | |
| `kb_code` | 权威路径 `Chunk.kb_code`（空串**仍下发**）；否则 `kb_code`/`knowledge_base_id`/options/`""` | |
| `parent_id` | 权威路径 `Chunk.parent_id`；空则**不下发** | |
| `source` | 权威路径 `Chunk.source`；否则 `source`/`file_name`/options/`""` | |
| `element_type` | 小写，缺省 `text` | |
| `chunk_index` | `parser_element_id` 模式读 `element_id`（非法即拒绝，:561-582）；`legacy`/`provided` 模式用来源 `chunk_index` | |
| `tags` | 权威路径 `Chunk.tags`；缺省 `[]` → 空则**不下发** | 源实现恒为 `[]`，即恒不下发 |
| `metadata` | 非保留键、非 `None` 的其余元数据 → 空则**不下发** | 保留键集合照抄 `_RESERVED_MILVUS_FIELDS`（:442-450）；见 §9.3 |
| `level` | 权威路径：`Chunk.level` 直取（**`0` 如实保留**）；兼容路径：`_as_int(level or effective_level, 1)` | 兼容路径保留源 `or` 链语义，**`level=0` 会变成 1**（已知源坑，刻意只在旧路径复刻） |
| `is_deleted` | `_as_int(is_deleted, 0)`（无 `or`，`0` 保留） | 权威路径取 `Chunk.is_deleted` |
| `disabled` | `_as_int(disabled, 1)`（无 `or`，`0` 保留） | 权威路径取 `Chunk.disabled` |
| `created_at` | 权威路径优先 `Chunk.created_at`，为空才补当前时间；兼容路径恒取当前时间（`opts.created_at` 可覆盖） | 格式 `"%Y-%m-%d %H:%M:%S"`，来源 `ingest_file.py:661` |

* 空值可选字段不下发的原因照抄 `ingest_file.py:664-668`：**Milvus 动态字段在首次写入时按值
  推断类型，空数组 / `None` 会推断失败**，故直接省略（后续写入非空值时再自动建字段）。
* `metadata` 会剔除 `EMBEDDING_METADATA_KEY("embedding_metadata")`（:436-439）与
  `table_text`（:448-449，只用于算 dense 向量）。
* 载荷里**没有** `collection` / `partition` / 任何写入动作：分区靠 Milvus 分区名隔离
  （业务领域 code 不落记录字段，见 :600-601）。

### 为什么原实现用 `upsert` 而不是 `insert`（记录，勿改语义）

`ingest_file.py:404-412` 原文注释：**chunk_id 由内容确定性推导**
（`chunk_identity.make_chunk_id`：`sha256(document_id|element_type|sha1(content)|occurrence)` 前 32 位），
同一文档重复解析/重试会算出**相同主键**；`insert` 不去重，会**累积重复向量**
（表现为 `row_count` 持续增长、检索重复命中）。所以写入方必须用 `upsert`。
同理 `_document_to_dict` 的主键是 `milvus_pk(chunk_id)`——MySQL `document_chunks.id` 与
Milvus 主键同源，这是幂等性的基础。

**本服务不写库**，但载荷里的 `id` 必须遵守这条规则，调用方才能安全 `upsert`。

### 状态更新不能整行覆盖（记录，勿改语义）

`document_service.py:367-384`：更新 `disabled` 时用
`client.upsert(data=[{"id": ..., "disabled": ...}], partial_update=True)`，注释写明原因：

> partial upsert 只回写 disabled。不能整行覆盖：BM25 sparse_vector 由 Function 生成且**不可
> output**，完整 upsert 会丢掉该字段或写入非法空值；dense vector 也无需重复写。

也就是说：**调用方拿 `payloads` 做全量 upsert 只适用于「新切片首次写入」**；
状态变更（enable/disable/软删）必须走 `partial_update=True` 的单字段 upsert，
否则会把 `sparse_vector` 覆盖坏。

---

## 8. 分批与「不落库」的落地方式

* embedding 侧：按 `batch_size`（默认 10）切批，**串行**调用后端；
  11 条 + `batch_size=10` → **恰好 2 次调用**（自检用 stub 计数验证）。
* 载荷侧：`iter_payload_batches(payloads, MILVUS_BATCH_SIZE=100)` 只做分组，
  250 条 → `[100, 100, 50]`（自检验证），**不执行任何写入**。
* `/health` 显式返回 `writes_performed: 0`、`milvus_connected: false`、`mysql_connected: false`。
* domain 层三个模块的 `import` 行经自检扫描，确认没有 `pymilvus` / `milvus` / `mysql` /
  `sqlalchemy` 依赖。

---

## 9. 契约缺口与行为差异（迁移时最容易踩的点）

### 9.1 ✅ 契约缺口已闭合：`EmbedRequest.chunks`（编排器已下发）

**历史问题**：`EmbedInput` 只有 `chunk_id` + `dense_text`，而权威载荷需要
`text`（表格场景必须是 HTML）、`element_type`、`chunk_index`/`element_id`、`milvus_id`、
`kb_code`、`source`、`parent_id`、`metadata`、`level`/`disabled`/`is_deleted`。
其中最容易出错的是 `text`：table 的 `dense_text` 是**去 HTML 的纯文本**
（对齐 `ingest_file.py:936-952`），若把它当 `text` 写库，Milvus 的 BM25 会对纯文本建索引，
表格结构彻底丢失。

**现状（本服务已按新的共享契约实现）**：`packages/ingest_contracts` 的 `EmbedRequest`
新增了可选字段

```python
chunks: list[Chunk] | None = None   # chunk-service 产出的完整切片列表；载荷构造的权威来源
```

* 编排器（`services/orchestrator/app/pipeline.py`）在调 `/v1/embed` 时**同时下发
  `inputs` 与 `chunks`**；
* 本服务在该字段存在时走**权威路径**：`payload.text` 严格取自 `Chunk.text`
  （table 即 HTML，**不得**用 `dense_text` 顶替）、`vector` 由 `Chunk.dense_text` 计算、
  `id` 取自 `Chunk.milvus_id`、`chunk_index` 直接采用 `Chunk.chunk_index`（已是最终值）、
  `element_type`/`metadata` 取自 `Chunk`；
* 两侧 `chunk_id` 集合必须一致，不一致直接报错（**不按位置静默对齐**）；
* 契约校验仍然保留：`text` 为空、`milvus_id` 缺失、`sparse_vector` 注入 → 报错。

**退化路径（`chunks=None`）仍然保留**，但**仅适用于「只要向量、不落库」的场景**
（例如只做相似度预览、只回填向量数组、离线评估）。此时会产出一条**非信息型告警**
（`detail.degraded=true`、`detail.lost_fields` 共 9 类字段），载荷字段取值如下 ——
**调用方不得把该路径的 `payloads` 直接 upsert**：

| 载荷字段 | 退化路径的取值 | 后果 |
|---|---|---|
| `text` | 回落成 `dense_text` | ⚠️ **最严重**：text/code 的 `dense_text` 含 metadata 前缀、table 的 `dense_text` 是去 HTML 的纯文本，落库会出现「正文被去 HTML/带前缀」的脏数据 |
| `chunk_index` | 按输入顺序编号（`legacy`） | 顺序来自请求数组，不等于文档内 `element_id` |
| `element_type` | `text` | 进错 collection 分区 |
| `milvus_id` / `kb_code` / `source` / `parent_id` / `metadata` | 缺失 / 空 | 主键改由 `chunk_id` 推导（是一致推导，可接受），其余字段为空 |
| `level` / `disabled` / `is_deleted` | `1` / `1` / `0` | 密级与状态取默认 |

若某个调用方**暂时无法**下发 `chunks`，仍有两条替代路径：

1. 进程内直接调 `run_embed(..., chunks_info=chunk_result.chunks)`
   （本服务支持；因 `Chunk` 只有 `chunk_index`，会自动降级为 `legacy` 并告警）；
2. 给 `chunks_info` 传带 `element_id` 的原始解析元素，走 `parser_element_id` 模式。

### 9.2 行来源必须提供 `element_id` 或 `chunk_index`

* **`EmbedRequest.chunks` 路径**：`chunk_index` **直接采用 `Chunk.chunk_index`**
  （`chunk_index_mode="provided"`），它是 chunk-service 算好的最终值，因此
  **不做** element_id 探测、也**不**产生降级告警；
* `chunks_info` 路径：有 `element_id`（原始解析元素）→ `parser_element_id` 模式，
  与主服务编号一致；只有 `chunk_index`（`ChunkResult.chunks` 即如此，其值本身来自
  `element_id`）→ 自动降级 `legacy` 并告警；两者都没有 → **拒绝构造载荷**
  （不拿输入下标伪造 `chunk_index`，对齐 `ingest_file.py:561-582` 的「不静默兜底」原则）。

### 9.3 为什么 `level` / `kb_code` / `disabled` / `is_deleted` / `source` / `doc_id` 必须是 `Chunk` 顶层字段

全链路对拍（真实 HTTP，四个服务串起来）曾经抓到：编排器下发
`ChunkRequest(kb_code="kb-e2e", level=3)`，最终载荷却是 `{(level, kb_code)} == {(1, '')}`。

根因：这些字段全都在原实现的 `_RESERVED_MILVUS_FIELDS`（`ingest_file.py:442-450`）里：

```python
_RESERVED_MILVUS_FIELDS = frozenset({
    "id", "vector", "text", "doc_id", "chunk_id", "kb_code", "parent_id",
    "source", "file_name", "element_type", "chunk_index", "tags", "metadata",
    "level", "effective_level", "is_deleted", "disabled", "created_at",
    "business_domain_code", "business_domain_id", "knowledge_base_id",
    "document_id", "table_text",
})
```

`_document_to_dict` 会把它们从 `metadata` 里过滤掉（只留解析器元数据）。
因此如果服务边界上只传 `metadata`，这些值**必然丢失**——`Chunk.metadata` 是刻意过滤后的
解析器元数据，不是 Milvus 整行。

**结论 / 现在的实现**：契约 `Chunk` 已补齐这些**顶层字段**
（`doc_id` / `source` / `kb_code` / `parent_id` / `tags` / `level` / `is_deleted` /
`disabled` / `created_at`），chunk-service 从 `_document_to_dict` 的行里透传；
embed-service 的权威路径（`PayloadOptions.authoritative=True`）**优先读 `Chunk` 顶层**，
`metadata` 只在顶层为空时兜底（兼容旧形态）：

| 载荷字段 | 权威来源（优先） | 兜底 |
|---|---|---|
| `kb_code` | `Chunk.kb_code` | `Chunk.metadata.kb_code` / `metadata.knowledge_base_id` |
| `source` | `Chunk.source` | `Chunk.metadata.source` / `file_name` |
| `doc_id` | `Chunk.doc_id` | `Chunk.metadata.doc_id` / `request.document_id` |
| `parent_id` | `Chunk.parent_id` | `Chunk.metadata.parent_id` |
| `tags` | `Chunk.tags` | `Chunk.metadata.tags` |
| `level` | `Chunk.level`（**`0` 保留**） | `Chunk.metadata.level` / `effective_level` |
| `is_deleted` / `disabled` | `Chunk.is_deleted` / `Chunk.disabled`（**`0` 保留**） | 默认 `0` / `1` |
| `created_at` | `Chunk.created_at` | 当前时间（`opts.created_at` 可覆盖） |

同时，载荷的 `metadata` 里的这些保留字段（以及 `table_text`、`embedding_metadata`、
`vector`、`parent_id`、`tags`）会被**剔除**，保证 `metadata` 只承载解析器元数据——
否则会与 Milvus 顶层字段语义冲突、并可能污染动态字段类型推断。
自检里有专门用例注入 15 个保留字段，断言它们一个都没进 `metadata`。

> ⚠️ `level` 的 `or` 链陷阱：源实现 `ingest_file.py:658` 是
> `level = _as_int(level or effective_level, 1)`，`level=0` 会被 `or` 吞掉变成 `1`。
> 这是已知源坑，**新路径不复刻**（`level=0` 如实保留）；只有在
> `chunks_info` 兼容路径上才刻意保留源行为以维持与主服务一致。自检同时断言了两种行为。

### 9.4 其它行为差异清单

| # | 项 | 原实现 | 本服务 | 原因 |
|---|---|---|---|---|
| 1 | 预热 | `get_embedding_model()` 构造时无条件 `get_text_embedding("warmup")` 并吞异常（:91-95） | 默认**不预热**，`INGEST_EMBED_WARMUP=1` 才预热（仍然吞异常） | 预热是网络调用；关闭后 Ollama 不可达时进程仍能启动、`/health` 仍可探活（硬约束要求自检无网络也能通过） |
| 2 | 重试 | 无 | 默认无，可显式开启（5xx/429 重试，4xx 不重试） | 保持默认行为一致，同时给生产留旋钮 |
| 3 | table 逐条 embedding | `ingest_file.py:954` 一条一次 HTTP | 与 text/code 一样走 10 条一批 | 往返次数降到 1/10；**会改变与 Ollama 的调用时序** |
| 4 | 单例 | 模块级全局 `_embedding_model` | 进程级单例（`app/main.py` 的 `get_backend()`），domain 层由调用方注入 | 便于测试与多进程部署；HTTP 层语义与原来一致 |
| 5 | 维度校验位置 | `ensure_collection_exists` 在建表时校验 `dimension != 1024` | 配置构造期（`EmbedSettings.dim`）、后端返回值、载荷向量长度三层校验 | 把校验提前到「算向量之前」，不依赖 Milvus 连接 |
| 6 | 行输入 | `Document`/`TextNode` 对象（LlamaIndex） | `dict` / pydantic 模型 / 普通对象 都能吃（`_as_mapping`），对齐 `_normalize_elements`（:690-719）的双形态兼容 | 微服务间传 JSON，不再有 LlamaIndex 对象 |
| 7 | `sparse_vector` | 由 Milvus 服务端生成 | 同样不生成，且**载荷里出现即报错** | 硬约束 |
| 8 | 业务领域 | 分区名 = `business_domain_code`，不落字段 | 载荷同样不含该字段，分区由调用方在 upsert 时指定 | 保持 schema 一致 |
| 9 | 端点执行模型 | 无 HTTP 层 | 同步 `def` 端点（线程池），避免阻塞事件循环 | 对齐 `document_service.py:290-294` 的教训 |

---

## 10. 自检（真的能跑，且不联网）

```powershell
$env:PYTHONPATH='D:\Work\dshwork\reemoon-ingest-microservices\packages\ingest_contracts\src;D:\Work\dshwork\reemoon-ingest-microservices\services\embed-service'
& 'D:\CompilePackage\conda\python.exe' -m tests.selfcheck
```

* 不需要 pytest / fastapi / 网络；用 `DeterministicStubBackend` 与 `httpx.MockTransport`；
* **42 项**覆盖：stub 确定性/归一化、批量语义（11 条 → 恰好 2 次调用）、默认模型、
  载荷字段与 `sparse_vector` 断言、空值可选字段不下发、int 化默认值、
  250 条 → 3 批（100/100/50）、维度守卫、Ollama 请求形态与重试策略、
  `/health` 与 `/v1/model` 零调用、`NullBackend` fail-loud、保护性导入；
  `EmbedRequest.chunks` 权威路径（`text` 取自 `Chunk.text`、按 `chunk_id` 严格对齐、
  无 `degraded` 告警、层级字段逐字段透传、`level=0`/`disabled=0` 保留、
  `created_at` 取 `Chunk` 值、`metadata` 剔除保留字段）与退化路径回归
  （`chunks=None` 仍报 `degraded` + `lost_fields`）；
* 失败时进程返回码 1，末尾列出失败项。

Windows 控制台默认 GBK，自检已在导入期把 stdout/stderr 重配为 UTF-8，
避免中文输出乱码（`tests/selfcheck.py` 顶部）。

### 本机环境事实（已验证）

| 组件 | 状态 |
|---|---|
| Python | `D:\CompilePackage\conda\python.exe` 3.13.9 |
| pydantic | 2.12.4 ✅ |
| httpx | 0.28.1 ✅ |
| fastapi / uvicorn | ❌ 未安装（HTTP 层保护性跳过；`create_app()` 会给出安装提示） |
| llama_index / pymilvus | ❌ 未安装（**本服务不需要**，也刻意不依赖） |

---

## 11. 运行 HTTP 服务

```powershell
$env:PYTHONPATH='<repo>\packages\ingest_contracts\src;<repo>\services\embed-service'
# 需先安装：pip install 'fastapi>=0.110' 'uvicorn>=0.27'
& 'D:\CompilePackage\conda\python.exe' -m uvicorn app.main:app --host 0.0.0.0 --port 8300
```

`app.main` 在无 fastapi 时仍可 import（`app = None`，并打印安装提示），
这样 CI 里也能先跑 domain 自检再决定是否装 HTTP 依赖。

---

## 12. 未能确认的点（诚实清单）

1. **Ollama 真实响应字段**：仅在文档/源码层面确认 `embeddings`（`base.py:110`），
   内网 Ollama 不可达，**没有做过真实 HTTP 往返**；`/api/embed` 返回的其它字段
   （如 `total_duration`）未使用。
2. **`bge-m3:latest` 在目标 Ollama 上的真实维度**：按 schema 硬约束假定 1024，
   未做真机验证（若模型返回 1024 以外的维度，会抛 `EmbedDimensionError` 而非静默写入）。
3. **`text` 与 `dense_text` 的精确关系**：从 `ingest_file.py:1400-1402` 推断
   text/code 的 embedding 输入带 metadata 前缀，未逐字节比对（`_build_embedding_metadata`
   的 `EMBED_METADATA_WHITELIST` 实际取值未展开核对）。
4. **分区（partition）名**：本服务不产出分区字段，分区名由调用方给出；
   载荷与分区的一致性未在此服务内校验。
5. **`table_ingest_new_pipeline` / `chunk_index_mode` 的编排开关**：属上游 chunk 服务的职责，
   本服务只接受 `chunk_index_mode` 与行来源字段。
6. **并发/吞吐**：没有做压测；批间串行是刻意复刻原实现，若需要并发需要另行设计
   （此时「批间串行」的断言与 `max_parallel_batches: Literal[1]` 需同步修改）。
7. **HTTP 层未经真实启动验证**（本机无 fastapi/uvicorn）：仅验证了保护性导入、
   纯函数端点逻辑与错误映射路径，未跑过 uvicorn。
8. **编排器下发的 `chunks` 与其 `inputs` 的一致性未做端到端验证**：本服务只保证
   「集合不一致就报错、不一致就告警」，未在真实编排器请求上跑过（orchestrator
   不在本次改动范围内）。
9. **层级字段（`level`/`kb_code`/…）的端到端对拍未由本服务复跑**：本服务侧只做了离线
   单测（`Chunk` 顶层透传逐字段断言）；真实四服务串起来的对拍由编排侧负责，未在此复现。

---

## 13. 变更记录

* **v0.3.0** —— 修复全链路对拍发现的字段丢失（载荷 `level`/`kb_code`/`disabled`/
  `is_deleted`/`source`/`doc_id` 恒为默认值）：
  * 权威路径改为**逐字段优先读 `Chunk` 顶层**（`authoritative=True`），`metadata` 仅在顶层
    为 `None`/`""` 时兜底；`0` / `[]` **不算空**；
  * `level` 在权威路径**不再走** `ingest_file.py:658` 的 `or` 链 → `level=0` 如实保留
    （兼容路径刻意保留源行为，自检同时断言两者）；
  * `created_at` 优先取 `Chunk.created_at`，为空才补当前时间；
  * 载荷 `metadata` 剔除 `kb_code`/`level`/`disabled`/`is_deleted`/`source`/`doc_id` 等
    全部保留字段（自检注入 15 个字段验证）；
  * 自检 36 → 42 项（原 36 项无回归）。
* **v0.2.0** —— 适配共享契约新增的 `EmbedRequest.chunks`：
  * 新增权威载荷路径（`Chunk.text` / `Chunk.milvus_id` / `Chunk.chunk_index` 直取，
    `vector` 由 `Chunk.dense_text` 计算），`chunk_id` 集合严格对齐；
  * `PayloadOptions` 新增 `require_text` / `require_milvus_id`，新增 `provided` 模式
    表达「`chunk_index` 已是最终值」；
  * 退化路径保留并在告警中标注「仅适用于只要向量、不落库的场景」；
  * 自检 31 → 36 项（新增 chunks 权威路径 5 项，原 31 项无回归）。
* **v0.1.0** —— 从 `reemoon-ai-sys` 移植向量化逻辑（只算向量 + 载荷，不落库）。
