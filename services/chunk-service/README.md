# chunk-service（二次切片微服务）

把原单体 `D:\Code\reemoon-ai-develop\reemoon-ai-sys\app\ai\ingest\` 里**主服务侧的二次切片逻辑**
忠实搬到独立服务。参考源码**只读**，未做任何修改。

* 端口：**10003**（`ingest_contracts.DEFAULT_PORTS[StageName.CHUNK]`）
* 接口：`POST /v1/chunk`（`ChunkRequest` → `ChunkResult`）、`GET /health`
* 领域入口（纯 python，不依赖 fastapi）：

```python
from app.domain.service import run_chunk
result: ChunkResult = run_chunk(request: ChunkRequest, *, settings: ChunkSettings | None = None)
```

---

## 1. 目录结构

```
services/chunk-service/
├─ README.md
├─ pyproject.toml
├─ app/
│  ├─ __init__.py
│  ├─ main.py                 # FastAPI（保护性导入）
│  ├─ settings.py             # 进程级配置（请求级参数一律以 ChunkRequest 为准）
│  └─ domain/
│     ├─ __init__.py
│     ├─ identity.py          # chunk_identity.py 逐字符移植
│     ├─ splitters.py         # TextCleaner/TextTruncator 移植 + SentenceSplitter 适配/降级
│     ├─ table_splitter.py    # TableRowSplitter 移植（纯 python）
│     ├─ metadata.py          # _document_to_dict / _resolve_source_chunk_index / _as_int
│     └─ service.py           # run_chunk() + 分支决策树 + 两道硬闸门
└─ tests/
   ├─ __init__.py
   └─ selfcheck.py            # 离线自检 + 可选的原实现对照
```

---

## 2. 逐段映射（原文件:行 → 本服务）

| 原位置（只读参考） | 内容 | 新位置 |
|---|---|---|
| `app/ai/ingest/chunk_identity.py`（全文 51 行） | `content_hash` / `make_chunk_id` / `milvus_pk` / `assign_chunk_ids` / `INT64_MAX` | `app/domain/identity.py` |
| `app/ai/ingest/table_splitter.py`（全文 131 行） | `TableRowSplitter` + 三个正则 + `_split_rows` / `_wrap` / `_to_header_row` / `_plain_cells` | `app/domain/table_splitter.py` |
| `app/ai/ingest/text_cleaner.py`（全文 135 行） | `TextCleaner`（9 条规则 + 代码块跳过）、`TextTruncator` | `app/domain/splitters.py` |
| `ingest_file.py:690-719` | `_normalize_elements`（strip + 丢弃空内容） | `service._normalize_elements` |
| `ingest_file.py:806-821` | `_is_pre_chunked_doc` | `service._is_pre_chunked_doc` |
| `ingest_file.py:824-840` | `_split_docs_by_pre_chunked` | `service._split_docs_by_pre_chunked` |
| `ingest_file.py:843-894` | `_build_text_code_nodes`（**去掉末端 embedding**） | `service._build_text_code_nodes` |
| `ingest_file.py:897-969` | `_build_table_nodes`（**去掉 embedding**，三条硬校验全留） | `service._build_table_nodes` |
| `ingest_file.py:1081-1282` | `_process_single_collection` 分支决策树 | `service._process_single_collection` |
| `ingest_file.py:1386-1417` | 元素 → Document 的 metadata 构造 | `service._build_documents` |
| `ingest_file.py:1419-1481` | 按元素类型分流到 4 个 collection | `service.run_chunk` |
| `ingest_file.py:1622-1660` | 两道 `element_id` 硬闸门 + 排序 | `service.run_chunk` 尾部 |
| `ingest_file.py:537-546` | `_as_int` | `metadata._as_int` |
| `ingest_file.py:561-582` | `_resolve_source_chunk_index` | `metadata._resolve_source_chunk_index` |
| `ingest_file.py:585-674` | `_document_to_dict` | `metadata._document_to_dict`（行 → `Chunk` 顶层字段的透传在 `service._to_chunk`） |
| `ingest_file.py:722-744` | `_build_embedding_metadata` | `metadata.build_embedding_metadata` |
| `base/embeddings/base.py:630-632` + `schema.py:668-683` | dense 输入 = `get_content(MetadataMode.EMBED)` | `service._embed_metadata_str` / `service._dense_text_for` |
| `ingest_file.py:436-450` | `_MILVUS_INGEST_ONLY_FIELDS` / `_RESERVED_MILVUS_FIELDS` | `metadata`（逐字照抄） |
| `app/constants/ingest_metadata.py:158-177` | `EMBED_METADATA_WHITELIST` / `LLM_METADATA_WHITELIST` / `EMBEDDING_METADATA_KEY` | `metadata` |
| `llama_index/.../node_parser/interface.py:270-297`、`schema.py:337-358` | metadata 渲染（EMBED/LLM 取较长者）→ 切分预算 | `metadata.metadata_str_for_mode` / `splitter_metadata_str` |
| `llama_index/.../node_parser/text/sentence.py`（331 行） | `SentenceSplitter` | **首选直接用原实现**；缺失时 `splitters.FallbackSentenceSplitter` 降级 |

---

## 3. 分支决策树（`run_chunk`）

| 条件 | 变换链（末端 embedding 已移出本服务） | 是否二次切片 |
|---|---|---|
| `text`/`code` 且 `pre_chunked=True` 且 text | `TextCleaner → TextTruncator` | ❌ |
| `text`/`code` 且 `pre_chunked=True` 且 code | `TextTruncator`（**不清洗**，护代码缩进） | ❌ |
| `text`/`code` 且非 `pre_chunked` | `TextCleaner → SentenceSplitter(512/100；code 1500/0) → TextTruncator` | ✅ |
| `table` 且新链路（`table_ingest_new_pipeline` 且 `chunk_index_mode=parser_element_id`） | `_build_table_nodes`：三条硬校验 + `text` 存 HTML + `dense_text=table_text` | ❌ |
| `table` 且新链路关闭 且 `parser_element_id` | **直接抛错**（禁止二次切表导致 element_id 重号） | — |
| `table` 老链路 | `TextCleaner → TableRowSplitter(max=table_ingest_max_chars, repeat_header=True, first_row_as_header=True, require_header=True) → TextTruncator(max=同值, fail_on_truncate=True)` | ✅（按 `<tr>`） |
| `image` | `TextCleaner → TextTruncator(fail_on_truncate=(mode=="parser_element_id"))` | ❌（一图一向量） |
| 其他 + `parser_element_id` | `TextCleaner → TextTruncator(fail_on_truncate=True)` | ❌ |
| 其他 + `legacy` | `TextCleaner → SentenceSplitter(512/100；code 1500/0) → TextTruncator` | ✅ |

`pre_chunked` 段按**连续段**切分（`_split_docs_by_pre_chunked`），段内各自跑一套变换链，顺序与解析侧一致。
`parser_element_id` 模式下收口前有两道硬闸门：`chunk_index` **不得重复**、必须**恰好覆盖 `0..n-1`**，
通过后按 `chunk_index` 升序排序（`legacy` 模式不排序，用 collection 内的遍历序号）。

### `Chunk` 字段口径

`Chunk` 就是原 `_document_to_dict`（`ingest_file.py:585-674`）产出的 **Milvus 行**的忠实投影
（去掉 `vector`：由 embed-service 计算）。

| 字段 | 取值 |
|---|---|
| `chunk_id` | `SHA-256("doc|element_type|sha1(text)|occurrence")[:32]`，occurrence 在**同一 collection 内**按 `(element_type, content_hash)` 计数 |
| `milvus_id` | `SHA-256(chunk_id)[:8]` → 大端有符号 int64 → `% 2**63`（落 `[0, 2**63)`） |
| `collection` | `ELEMENT_TYPE_TO_COLLECTION[element_type]`（`reemoon_ai_{text,code,table,image}`） |
| `text` | 落库正文；**table 是 HTML**（与 `adapter.py:165-174` 一致） |
| `dense_text` | **table** → `metadata["table_text"].strip()`（新链路逐字节等价）；**其他** → `MetadataMode.EMBED` 渲染 `f"{embedding_metadata: …}\n\n{正文}".strip()`（逐字节对齐单体，见 §5 #6） |
| `metadata` | 单体落 Milvus 的 `metadata` JSON：`raw_metadata` 去掉 `_RESERVED_MILVUS_FIELDS` 与 `_MILVUS_INGEST_ONLY_FIELDS`、去掉 `None` 值 |
| `doc_id` / `source` / `kb_code` / `parent_id` / `tags` / `level` / `is_deleted` / `disabled` / `created_at` | 行里的 Milvus **顶层**字段，逐字段透传（取值口径完全同 `_document_to_dict`，不重算）。它们全在 `_RESERVED_MILVUS_FIELDS` 里，**不会**进 `metadata` JSON，所以必须有顶层出口 —— 否则会在服务边界上静默丢字段（历史症状：载荷里 `level` 恒为 1、`kb_code` 恒为空） |

---

## 4. `SentenceSplitter`：必须诚实说明的部分

llama_index 的 `chunk_size` / `chunk_overlap` 单位是 **token**，不是字符
（`sentence.py:43-47`: "The token chunk size for each chunk"）。本服务三段式处理：

1. **`PassthroughSplitter`（最常见路径）**：文本在其预算内 → 原样返回 1 块。
   等价于 `sentence.py:179-186` 的 `token_size(text) <= chunk_size` 分支
   （含 `_postprocess_chunks` 的 strip / 丢空白分片；空串仍返回 `[""]`）。
   解析侧单块上限 600 字符 < 512 token 预算，**绝大多数元素走这里**。
2. **llama-index-core 可用 → 用原实现**（`try: from llama_index.core.node_parser import SentenceSplitter`）。
   此时超预算文本的切分与单体**逐字节等价**（唯一差别是链末端少了 embedding 组件）。
3. **不可用 → `FallbackSentenceSplitter` 降级**。它**照抄**了 `sentence.py` 的算法
   （段落 → 句子 → 次级正则(`[^,.;。？！]+[,.;。？！]?|[,.;。？！]`) → 空格 → 单字符的递归下降、
   `_merge` 的 close_chunk/overlap 逻辑、`_postprocess_chunks`），但两处"数数"是近似的：
   * token 计数：ASCII 词按 `ceil(len/4)`、非 ASCII 按 1 字符 ≈ 1 token；
   * 句子边界：正则近似（拿不到 nltk punkt）。
   > ⚠️ **这不是逐字节等价实现**，只用于**离线自检 / 无 llama_index 环境**。
   > **生产必须安装 `llama-index-core`**（`pip install 'llama-index-core>=0.11'` 或 `.[llama]`）。

**实测（本机真 tiktoken / 真 `SentenceSplitter` 对照，见 §6 第二条命令）**

| 场景 | llama_index | 降级实现 | 结论 |
|---|---|---|---|
| 预算内文本（直通路径） | 1 块 | 1 块，**内容逐字节相同** | 等价 ✅ |
| `word `×900（4499 字符） | 2 块 `[2524, 2474]` | 2 块 `[2504, 2494]` | **不等价**（块数巧合一致） |
| 中文 ×60（1440 字符） | 4 块 `[432,432,432,360]` | 4 块 `[480,480,480,288]` | **不等价** |
| `chunk_size=1500`（code） | 1 块 | 1 块，内容相同 | 等价 ✅ |
| 真 token 预算校验 | — | ASCII 正文 501/499 ≤ 505 ✅；**中文 560 > 505**、空白串 1001 > 505 | 近似口径会**低估** CJK/空白串，属已知限制 |

`settings.splitter_backend` 可强制 `llama_index` / `fallback`；`fallback` 仅供自检使用。

### 如何跑**逐字节等价**的 splitter（生产必须做）

1. **装 `llama-index-core`**（>=0.11）。本机实测可用的获取途径：
   **源仓库自带** `D:\Code\reemoon-ai-develop\reemoon-ai-sys\.venv\Lib\site-packages`
   里就有 `llama_index`（配 uv 的 `cpython-3.14`），把它加进 `PYTHONPATH` 即可跑真实现
   （本 README §6 命令 2 就是这么跑的，37/37 全绿）。生产部署直接
   `pip install 'llama-index-core>=0.11'` 或用本包的 extra：`pip install '.[llama]'`。
2. **配置 backend**：

   ```powershell
   $env:INGEST_CHUNK_SPLITTER_BACKEND = 'llama_index'   # auto（默认）| llama_index | fallback
   ```
   `auto` = 有 llama-index-core 就用原实现；`llama_index` = 强制用原实现，**缺失即启动/请求报错**
   （比 `auto` 更安全：不会静默降级）；`fallback` = 强制降级，**仅限离线自检**。
   检查是否生效：`GET /health` 的 `llama_index_available` 字段。
3. **降级实现的两条已知偏差**（实测数据，生产环境请视为不可接受）：
   * 真正触发切分时块边界不同：`long_en`（`word `×900）llama `[2524, 2474]`
     vs 降级 `[2504, 2494]`；中文 ×60 llama `[432, 432, 432, 360]` vs 降级 `[480, 480, 480, 288]`；
   * **近似口径会低估真 token 数**：同一块文本，降级口径 480 token，真 tiktoken 是 **560**；
     空白密集文本更夸张（近似 501 vs 真实 **1001**）。
   * 后果是双向的：本该被切开的块可能**侥幸通过**（下游拿到超预算的块，甚至因
     `parser_element_id` 模式下"一个元素切出多块"而漏掉该触发的序号闸门），
     本该通过的也可能被判超限。**因此生产必须走 `llama_index` backend。**

---

## 5. 行为差异清单（去掉 llama_index / unstructured 之后）

| # | 差异 | 是否等价 | 说明 |
|---|---|---|---|
| 1 | 链路末端 `emb_model`（`OllamaEmbedding`）移出 | **等价**（对切片而言） | 只去掉最后一步；向量化改由 embed-service 做。切片边界、metadata、chunk_id 不受影响 |
| 2 | `IngestionPipeline` 换成 20 行顺序循环 `_run_transformations` | **等价** | `pipeline.py:482-599`：`docstore=None, vector_store=None` 时 `run()` 就是 `for transform: nodes = transform(nodes)`，无去重、无落库；本服务链上不存在两个"同参数"变换，故缓存也不会介入 |
| 3 | `TableRowSplitter` 从 `TransformComponent` 改为纯类 | **等价** | 正则/切分顺序/表头优先级/三处 `ValueError` 文案逐字保留；`_clone_with` 由 `from_dict(to_dict())` 改为 `cls(text=..., metadata=...)`（本服务轻量节点只有这两字段） |
| 4 | `TextCleaner` / `TextTruncator` 去掉 `TransformComponent`/pydantic `Field` | **等价** | 9 条清洗规则、代码块跳过、截断上限 1200、`fail_on_truncate`、`skip_content_types` 全部保留（自检与原文件逐样本比对） |
| 5 | `table` 的 `dense_text` 用 `metadata["table_text"]` | **新链路等价 / 旧链路不等价** | 新链路单体就是 `get_text_embedding(raw_dense_text.strip())`（`ingest_file.py:936-954`）→ 逐字节等价 ✅；旧链路单体的向量输入是"分片 HTML 的 EMBED 渲染"，本服务按契约仍返回 `table_text`（整表纯文本）→ **不等价**（已知，见 #6 的说明） |
| 6 | 非 table 的 `dense_text` = `MetadataMode.EMBED` 渲染 | **等价 ✅（已修）** | 单体送 Ollama 的是 `node.get_content(metadata_mode=MetadataMode.EMBED)`（`llama_index/core/base/embeddings/base.py:630-632`）。EMBED 模式只渲染 `embedding_metadata` 这一个键（`excluded_embed_metadata_keys` 把其余键全排除，`ingest_file.py:1408-1411`），模板 `{key}: {value}`（`schema.py:66-67`）→ 逐字节等于 `f"embedding_metadata: {build_embedding_metadata(...)}\n\n{正文}".strip()`（前缀为空才退化成纯正文）。本服务按此实现，并用真 `TextNode.get_content(MetadataMode.EMBED)` **逐字节断言**（3 种 element_type × 6 组 metadata，含 `chapter_path`/`caption`/`section_path`/`table_header_text`/`context`） |
| 7 | `_process_single_collection` 去掉 `missing_embedding_indexes` 校验（原 `1239-1249`） | **不等价（有意）** | 没有向量化动作了，"每个节点必须有向量"的保证移交给 embed-service |
| 8 | 不再写 Milvus：建表/建分区/`insert_to_partition`/快照回滚（原 `1436-1458`、`1662-1721`）全部不移植 | **不等价（有意）** | 属于写库侧，不在切片服务职责内 |
| 9 | per-collection 失败**不吞**：原实现先 `except Exception` 记日志再包一层 `RuntimeError("Collection X 处理失败: ...")`，本服务直接在同名位置包成 `ChunkError`（`RuntimeError` 子类），消息形状一致 | **等价** | 原实现的日志 + traceback 换成 `raise ... from exc` |
| 10 | 多 collection 不再用 `ThreadPoolExecutor`（原 `1484-1554`） | **等价** | 两个分支（并行/串行）都按 `collections_to_use` 顺序收集结果，产出顺序一致 |
| 11 | 一次请求内不再调用 `_split_docs_by_pre_chunked` 之外的任何 IO/网络 | **等价** | 纯 CPU |
| 12 | `_document_to_dict` 里的 `log.info` 降级为 `logger.debug`；`FallbackSentenceSplitter` 里原是 `print(..., flush=True)` 的提示改用 `logger.warning` | **等价（仅日志）** | 落库字段与切分结果不受影响；llama_index 路径下那条 `print` 仍由 llama_index 自己打印 |
| 13 | `TABLE_INGEST_MAX_CHARS` / `TABLE_INGEST_NEW_PIPELINE_ENABLED` 从进程级 `APP_SETTINGS` 改为**请求级** `ChunkRequest` 字段 | **等价（可配置性更强）** | 与 `docs/02-接口契约.md` §3.3 一致；默认值同单体（4000 / True），编排器可按文档灰度。单体在配置里还有 `ge=1200`（`settings/config.py:279-283`），契约没有，因此本服务在 `run_chunk` 里**补回同一道下界校验**（抛 `ValueError`） |
| 14 | `run_chunk` 的失败面统一是 `ChunkError(RuntimeError)`；元素级 `element_id` 预校验仍抛 `ValueError`（同单体） | **等价** | HTTP 层把这些失败映射成 **HTTP 422** + `status="failed"` 的失败体（契约 §3.3 要求 4xx） |
| 15 | Milvus 行的顶层字段（`doc_id`/`source`/`kb_code`/`parent_id`/`tags`/`level`/`is_deleted`/`disabled`/`created_at`）改由 `Chunk` **顶层字段**承载 | **等价 ✅（已修）** | 它们在 `_RESERVED_MILVUS_FIELDS`（`ingest_file.py:442-450`）里，本来就不进 metadata JSON；之前只靠 `metadata` 传递会在服务边界上静默丢弃（表现为载荷里 `level` 恒为 1、`kb_code` 恒为空）。现在逐字段透传，`Chunk.metadata` 的语义**不变** |
| 16 | `Element.parent_id`（契约顶层字段）在 metadata 缺失时回填进 metadata | **等价** | 与 `element_id` 同一套集成适配：单体里它由 `build_chunk_metadata`（`ingest_file.py:768-772`）写进 metadata，来源就是元素上的同一个"父元素 ID"；metadata 里已有的值优先。当前解析侧恒为 `None`，故实际不改变任何输出 |

### 与 filter-service / parse-service 的分工（刻意如此，不是"重复实现"）

* **清洗与截断**：`TextCleaner` / `TextTruncator` 在 filter-service 与 chunk-service 各有一份，
  但**权威语义在 chunk-service** —— 只有它知道 per-collection 的差异：
  `pre_chunked` 的 code **不清洗**（护缩进）、`image` 与 `parser_element_id` 链路的
  `fail_on_truncate=True`、table 旧链路的 `max=table_ingest_max_chars`。
  filter-service 只做**与 collection 无关的基础清洗**，且默认**不做截断**（opt-in），
  以免"静默截到 1200"掩盖本服务的 `fail_on_truncate` 硬失败。
* **表格三条硬校验**：filter-service 里那份**默认只告警**，**chunk-service 是权威执行者**
  —— 三条校验（`text` 非空且含 `<table`、`table_text` 非空 str 且不含表格标签、节点数守恒）
  在这里该抛就抛（`_build_table_nodes`，`ingest_file.py:921-968`）。

### 与 `unstructured` 的关系

本服务**不使用** `unstructured`（解析与解析侧切片都在 parse-service）。
因此没有任何 `unstructured` 相关的降级/等价问题。

---

## 6. 验证

自检脚本 `tests/selfcheck.py` 由两部分组成：

**(a) 行为自检**（不依赖原仓库，任何环境都必须全绿）：
chunk_id 逐字节硬编码比对、occurrence 递增、milvus_pk 取值域/确定性、
`pre_chunked` 的 text 不切 / code 不清洗、两道硬闸门（重复 / 缺号 / 多号）、
`legacy` 遍历序号、table 三条硬校验 + 旧链路禁用新链路抛错 + `table_ingest_max_chars>=1200` 下界、
`TableRowSplitter`（表头重复 / 缺表头 / 拆不出行 / 单行超长）、image 一图一向量、
4 个 collection 分流、`_document_to_dict` 保留字段过滤、
**Milvus 行顶层字段透传到 `Chunk`**、**`dense_text` = EMBED 渲染（硬编码期望值）**、
降级 splitter 的预算与 overlap、HTTP 层保护性导入。

**(b) 原实现对照**（`D:\Code\reemoon-ai-develop` 可读时才跑）：
用 `ast` 抽取原文件里的**原始函数体**、用 stub 顶掉 llama_index 后**真的执行原实现**，逐值比对
`chunk_identity` 全文、`TableRowSplitter`（含异常文案）、`TextCleaner`/`TextTruncator`、
`ingest_file.py` 的 `_as_int` / `_document_to_dict` / `_is_pre_chunked_doc` /
`_split_docs_by_pre_chunked` / `_build_embedding_metadata` / `_build_table_nodes` /
`_build_text_code_nodes`，以及**整个 `_process_single_collection`**（13 组 coll_type × mode × 开关组合的行数据）。

**(c) 真 llama_index 对照**（装得上 `llama-index-core` 时才跑，否则 SKIP）：
预算内直通**逐字节一致**、`splitter_metadata_str` 与 `get_metadata_str()` 一致、
**`dense_text` 与 `TextNode.get_content(MetadataMode.EMBED)` 逐字节一致**、
降级 token 近似偏差量化。

### 命令 1（本机 conda python 3.13，无 llama_index —— 主验证）

```powershell
$env:PYTHONPATH='D:\Work\dshwork\reemoon-ingest-microservices\packages\ingest_contracts\src;D:\Work\dshwork\reemoon-ingest-microservices\services\chunk-service'
& 'D:\CompilePackage\conda\python.exe' -m tests.selfcheck
```

```
==============================================================================
chunk-service 离线自检
python      : 3.13.9
llama_index : 不可用（走降级实现）
参考源码    : D:\Code\reemoon-ai-develop\reemoon-ai-sys (可读)
==============================================================================
... （逐项 PASS，略；新增项见 §6 (a) 加粗部分）
-- 4. table --
PASS  table 新链路
PASS  table 硬校验（4 条可达 + 守恒）
PASS  table 旧链路 + parser 模式抛错
PASS  table_ingest_max_chars >= 1200 下界
PASS  TableRowSplitter
-- 5. image / 分流 / metadata --
PASS  Milvus 行顶层字段透传到 Chunk
PASS  dense_text = EMBED 渲染（硬编码期望）
...
-- 6. splitter / cleaner --
PASS  PassthroughSplitter
PASS  FallbackSentenceSplitter 预算与 overlap
PASS  splitter backend 选择
PASS  TextCleaner / TextTruncator
SKIP  llama_index 直通路径逐字节一致: llama_index 不可用（本机 conda python）
SKIP  llama_index 真 token 预算度量: llama_index 不可用
SKIP  llama_index metadata 预算串一致: llama_index 不可用
SKIP  llama_index EMBED 渲染逐字节一致: llama_index 不可用
...
通过 33 / 失败 0 / 跳过 4
exit=0
```

### 命令 2（可选，用原 `.venv` 的 python3.14 + llama-index-core 跑真实现对照）

```powershell
$env:PYTHONPATH='D:\Code\reemoon-ai-develop\reemoon-ai-sys\.venv\Lib\site-packages;D:\Work\dshwork\reemoon-ingest-microservices\packages\ingest_contracts\src;D:\Work\dshwork\reemoon-ingest-microservices\services\chunk-service'
& 'C:\Users\Administrator\AppData\Roaming\uv\python\cpython-3.14-windows-x86_64-none\python.exe' -m tests.selfcheck
```

```
llama_index : 可用
PASS  llama_index 直通路径逐字节一致
      · 已量化差异（真正切分时才出现，生产必须装 llama-index-core）：
        - long_en: llama=2 块(长度[2524, 2474]) vs 降级=2 块(长度[2504, 2494])
        - long_cn: llama=4 块(长度[432, 432, 432, 360]) vs 降级=4 块(长度[480, 480, 480, 288])
PASS  llama_index 真 token 预算度量
      · ascii_prose 真token=[501, 499] 近似=[501, 499] 预算=505
      · cjk         真token=[560, 560, 560, 336] 近似=[480, 480, 480, 288] 预算=505
        ⚠ cjk 越过真 token 预算（近似口径低估），属已知限制
      · whitespace  真token=[1001, 797] 近似=[501, 399] 预算=505
        ⚠ whitespace 越过真 token 预算（近似口径低估），属已知限制
PASS  llama_index metadata 预算串一致
PASS  llama_index EMBED 渲染逐字节一致
通过 37 / 失败 0 / 跳过 0
exit=0
```

> 该命令同时证明了：
> * **切分预算用的 metadata 串**（`EMBED`/`LLM` 渲染取较长者）与 llama_index 自己的
>   `get_metadata_str()` **逐字节一致**；
> * **非 table 的 `dense_text`** 与真 `TextNode.get_content(MetadataMode.EMBED)` **逐字节一致**
>   （3 种 element_type × 6 组 metadata 样本）；
>   因此"装了 llama-index-core 就逐字节等价"的结论成立。

> 说明：本机 conda python 没装 fastapi，所以 HTTP 端点只能用 `health_payload()` /
> `build_app()` 做保护性导入断言，**没有真的起服务打过 HTTP**。

**对照 harness 不是空跑**（变异测试，一次性执行过）：
把 `_as_int` 改成常量、把 `content_hash` 改成全 0、把 `_wrap` 的表头去掉，
参照组分别报出 `_document_to_dict` / `make_chunk_id` / `_wrap` 不一致 —— 说明比对真的有约束力。

---

## 7. Milvus 行字段的归属（已由 `Chunk` 顶层承载）

`_document_to_dict` 产出的是**完整 Milvus 行**。这些字段**全部**有出口：

| 行字段 | 来源（口径不变） | 在 `Chunk` 里的归属 |
|---|---|---|
| `id` | `milvus_pk(chunk_id)` | `Chunk.milvus_id` ✅ |
| `text` / `chunk_id` / `element_type` / `chunk_index` / `metadata` | 见 §3 | 同名 `Chunk` 字段 ✅ |
| `collection` | 分流结果 | `Chunk.collection` ✅ |
| `vector` | 本服务恒为 `[]` | 由 embed-service 填 |
| `doc_id` | `metadata["document_id"] or metadata["doc_id"] or ""` | `Chunk.doc_id` ✅ |
| `kb_code` | `metadata["kb_code"] or metadata["knowledge_base_id"] or ""` | `Chunk.kb_code` ✅ |
| `source` | `metadata["source"] or metadata["file_name"] or ""` | `Chunk.source` ✅ |
| `parent_id` | `metadata["parent_id"] or None`（空值会被 pop） | `Chunk.parent_id`（无则 `None`） ✅ |
| `tags` | 恒为 `[]`（空值会被 pop） | `Chunk.tags`（几乎总是 `None`） ✅ |
| `level` | `_as_int(metadata["level"] or metadata["effective_level"], 1)` | `Chunk.level` ✅ |
| `is_deleted` / `disabled` | `_as_int(..., 0)` / `_as_int(..., 1)` | 同名 `Chunk` 字段 ✅ |
| `created_at` | 生成时刻 `"%Y-%m-%d %H:%M:%S"` | `Chunk.created_at` ✅ |

**这些字段必须在 `Chunk` 顶层，不能塞进 `Chunk.metadata`**：它们都在
`_RESERVED_MILVUS_FIELDS`（`ingest_file.py:442-450`）里，原实现的 metadata JSON
本来就不含它们；只靠 `metadata` 传递会在服务边界上静默丢字段
（典型症状：载荷里 `level` 恒为 1、`kb_code` 恒为空）。
`Chunk.metadata` 的语义**没有改变**：仍然是"剔除保留字段后的解析器元数据"。

> 由 `Chunk` 顶层承载的原因与本表口径，是 2026-10 与编排器/embed-service 对拍后
> 由契约侧新增的 9 个字段（`doc_id`/`source`/`kb_code`/`parent_id`/`tags`/`level`/
> `is_deleted`/`disabled`/`created_at`）确定的；`_to_chunk` 逐字段透传、不重算。

---

## 8. 集成注意事项（移植过程中确认的问题）

1. **硬校验 1 的"空 text"分支在完整链路上不可达**：`_normalize_elements`（`ingest_file.py:710-712`）
   会先丢弃空内容元素，所以 `_build_table_nodes` 的"table 切片内容为空"只在直接调用时触发；
   走 `run_chunk` 时空 table 会以"序号缺号"的形式被闸门拦下。自检里两条路径都覆盖了。
2. **`parser_element_id` 模式下，非 `pre_chunked` 的元素一旦被切成 ≥2 块必然撞闸门**：
   `chunk_index` 来自 `element_id`，一个元素切出 N 块就会有 N 个相同序号。
   这是单体既有行为（移植照抄），但意味着**该模式下 `SentenceSplitter` 实际上只能在
   "切成 1 块"时安全通过**；`legacy` 模式才用得上真正的二次切片。
3. **`element_id` / `parent_id` 的位置**：单体链路里它们由 `build_chunk_metadata` 写进
   `metadata`（`ingest_file.py:763-772`），契约 `Element` 把两者都做成**顶层字段**。
   本服务在 metadata 缺失时用顶层值回填（值同源），metadata 里已有的优先。
4. **清洗/截断、表格硬校验的分工**（**已与 filter-service 定案**，见 §5 末尾：
   权威语义在 chunk-service，filter-service 只做与 collection 无关的基础清洗、
   默认不截断；表格硬校验以 chunk-service 为准）。本服务**保持**单体链路里的
   `TextCleaner`/`TextTruncator`，不做删减。
5. **`TextCleaner` 的形状怪癖（照抄未修）**：Markdown 表格（`|`）清洗时用 `" | "` 重新拼接，
   再对整段做 strip，会留下 `"| a | b | \n | c | d |"` 这种行内首尾空格
   （自检与原实现逐字符一致）。
6. **`milvus_pk` 无碰撞检测**（`chunk_identity.py:28-32`）：128bit → 63bit 取模，
   碰撞会静默覆盖他人向量。属继承问题，本次不修（`docs/03` §3 已登记）。
7. **`table_text` 是保留字段**：它只用于算 `dense_text`，**不落** `Chunk.metadata`；
   旧链路里它是**整张表**的纯文本（不是分片的），见 §5 #5。
8. **`table_ingest_max_chars` 的下界**：契约只声明 `int = 4000`，本服务在 `run_chunk` 里
   补回单体的 `ge=1200`（`settings/config.py:279-283`），低于 1200 直接 `ValueError`。

---

## 9. 已知风险与未能确认的点

### 已知风险

1. **⚠️ 中文 600 字元素会被 512-token 预算切开 → 两个节点共享 `element_id` → 整篇失败**。
   解析侧按**字符**封顶 600（`CHUNKING_MAX_CHARACTERS`），而主服务 `SentenceSplitter`
   的 `chunk_size` 是 512 **token**（中文约 1 字符 ≈ 1 token，真 tiktoken 约 1.17 token/字符）。
   于是 513~600 字的中文元素在**非 `pre_chunked`**（或 `legacy` 之外的 parser 模式）下会被切成 2 块，
   两块继承同一个 `metadata["element_id"]` → 触发"全局序号重复"闸门 → **整篇文档失败**。
   这是**继承自原实现**的行为（不是移植引入的），本次按要求**不改行为**，仅登记；
   编排器侧可据此把"元素字符上限"压到 token 预算以内，或保证解析侧全量写 `pre_chunked=True`。
2. **降级 splitter 会低估真 token 数**（中文/空白密集文本，实测 480 vs 560、501 vs 1001），
   可能让本该被切开的块侥幸通过，也可能让本该通过的判超限。生产必须走
   `INGEST_CHUNK_SPLITTER_BACKEND=llama_index`（见 §4）。

### 未能确认的点

1. **HTTP 端点没有真的跑起来验证**：本机 conda python 没有 fastapi/uvicorn，
   只验证了 `app.main` 的保护性导入、`health_payload()` 与 `build_app()` 的报错路径。
   `POST /v1/chunk` 的请求/响应形状是按契约（`docs/02` §3.3）与 `model_dump()` 写的，
   **本服务自身未经真实 HTTP 联调**（编排器的全链路对拍由上游负责）。
2. **`chunk_id` 与 MySQL `document_chunks.id` 的对账未做**：本服务只保证
   `chunk_id`/`milvus_id` 的推导与单体逐字节一致（已用原实现逐值比对），
   但**没有**连 MySQL 校验历史数据。
3. **`_build_text_code_nodes` 的"真正切分"未与原实现逐字节对照**（对照用的是透传 stub，
   只验证链路结构与正文/metadata）：本机无法在 conda python 上跑 llama_index。
   已用原 `.venv` 的 python3.14 对照 `SentenceSplitter` 本体（§4 表）与
   `MetadataMode.EMBED` 渲染，但**整条链路 + 真实切分**的组合只做了结构与预算层面的验证。
4. **`unstructured` 侧解析契约**（`table_text`/`text_as_html` 的成色）未验证：
   本服务假定 `Element.text` 对 table 是 HTML、`metadata["table_text"]` 是纯文本。
   该假定来自 `unstructured_parser/app/core/chunking/adapter.py:165-174`，但没有跑端到端样本。
5. **`source` 的口径依赖上游**：行内的 `source` = `metadata["source"] or metadata["file_name"]`，
   若解析/过滤侧不写 `metadata["source"]`，它就等于 `ChunkRequest.file_name`；
   这与单体一致，但"上游到底写不写 `source`"未逐一核对。
6. **table 旧链路（`table_ingest_new_pipeline=False`）的 `dense_text` 仍不等价**（见 §5 #5），
   只在该开关关闭时才会走到；是否需要在旧链路上也复刻"分片 HTML 的 EMBED 渲染"待定。
