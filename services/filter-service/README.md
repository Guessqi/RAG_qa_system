# filter-service（摄入链路第 2 阶段：过滤）

把 `reemoon-ai-sys` 单体里的**清洗 / 元数据构造 / 表格硬校验**逻辑忠实搬到
独立微服务，并**保留**（但默认关闭）截断能力。上游是 `parse-service`，下游是 `chunk-service`。

**硬边界**：本服务只做"清洗 + 校验 + 补 metadata"（截断默认关闭，见 §1.1），
**不切片、不算向量、不落库**（`SentenceSplitter` / `TableRowSplitter` / pymilvus /
OllamaEmbedding 一律不引入，`tests/selfcheck.py` 的 H 组会扫描代码来保证这点）。

---

## 1. 接口

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| POST | `/v1/filter` | `FilterRequest.model_dump()`（`ingest_contracts/stages.py:81-91`） | `FilterResult.model_dump()`（`stages.py:103-110`） |
| GET | `/health` | — | 服务名/版本/生效配置/fastapi 可用性 |

错误映射（`app/main.py`）：

* `fail_on_truncate` 命中 → `422` + `FilterResult(status="failed", warnings=[...])`
  （默认配置下不会触发：既不截断也不拒绝，见 §1.1）
* 硬校验 3（一进一出）被破坏 → `500` + 同上（`reason=one_to_one_violation`）

domain 层入口（**纯 python，不依赖 fastapi**）：

```python
from app.domain.service import run_filter
from app.settings import FilterSettings

result = run_filter(request, settings=FilterSettings())   # settings 省略则读环境变量
```

行为要点：

* **保持元素顺序与 `element_id` 不变**，只允许删除（空内容 / 被拒绝的表格）；`element_id`
  是下游 `chunk_index` 的唯一来源（`ingest_contracts/elements.py:43-49`）。
* 清洗按 content_type 保留源码差异（代码块跳过清洗、HTML 表格不做 `|` 规整）；截断默认不执行（见 §1.1、§4.5）。
* 统计写入 `FilterStats`：`input_elements / output_elements / dropped_empty / cleaned /
  truncated / rejected`。**默认配置下 `truncated` 恒为 0。**
* `embed_metadata=True` 时把 `_build_embedding_metadata` 的结果写进
  `element.metadata["embedding_metadata"]`（key 常量 `EMBEDDING_METADATA_KEY`）。

### 1.1 职责分工：谁负责截断 / 清洗 / 表格校验

| 环节 | filter-service | 权威实现（chunk-service） | 理由 |
|---|---|---|---|
| **截断** | **默认关闭**（`TEXT_MAX_LENGTH` 空/0 = 不截断），能力保留为 opt-in | ✅ 权威 | 只有 chunk-service 知道 per-collection 的 `fail_on_truncate` 差异；filter 跑在它**之前**，提前静默截断会让 chunk 的 `fail_on_truncate=True` 永远不触发，把"本该整篇失败"的脏数据变成"截断后照常入库" |
| **清洗** | ✅ 开启（明确定位是"过滤"） | 也会再跑一遍 | `TextCleaner` 是**幂等**的（同一输入两次结果相同），两遍无害 |
| **表格三条硬校验** | ✅ 只告警 + 保留元素（提前发现 + 可观测） | ✅ 权威（按单体语义抛错） | filter 阶段只做"预警"，是否拒绝由 chunk-service 按单体语义决定 |

链接语义（重要）：一个 3000 字符的 image 元素现在会**原样**穿过 filter-service，
在 chunk-service 里按单体语义（`parser_element_id` 模式 → `fail_on_truncate=True`）
**硬失败**；如果 filter 提前静默截到 1200，这个失败就永远看不见了。
`tests/selfcheck.py` 的 **I 组**是这条语义的防退化断言（3000 字符 image/text/table 原样通过、
`stats.truncated == 0`、无 truncated 告警）。


---

## 2. 目录结构

```
services/filter-service/
├─ README.md
├─ pyproject.toml
├─ app/
│  ├─ __init__.py
│  ├─ main.py              # FastAPI 应用；fastapi 缺失时 app=None，仍可 import
│  ├─ settings.py          # INGEST_FILTER_* 环境变量 → FilterSettings
│  └─ domain/              # 纯 python（stdlib + pydantic + ingest_contracts）
│     ├─ __init__.py
│     ├─ constants.py      # ← ingest_metadata.py + ingest_file.py 常量
│     ├─ cleaner.py        # ← text_cleaner.py
│     ├─ metadata.py       # ← ingest_file.py 的元数据函数
│     ├─ validation.py     # ← ingest_file.py:921-968 表格硬校验
│     └─ service.py        # run_filter()
└─ tests/
   ├─ __init__.py
   └─ selfcheck.py         # 156 条断言，不依赖 pytest
```

---

## 3. 运行与自检

解释器：`D:\CompilePackage\conda\python.exe`（3.13.9，已有 pydantic 2.12.4；
**没有** fastapi / uvicorn / llama_index / unstructured / pymilvus）。

```powershell
# 自检（不需要 fastapi）
$env:PYTHONPATH='D:\Work\dshwork\reemoon-ingest-microservices\packages\ingest_contracts\src;D:\Work\dshwork\reemoon-ingest-microservices\services\filter-service'
& 'D:\CompilePackage\conda\python.exe' -m tests.selfcheck

# HTTP 模式（需要先 pip install fastapi uvicorn）
& 'D:\CompilePackage\conda\python.exe' -m app.main
```

`tests/selfcheck.py` 的 A–I 组覆盖：契约行为/计数、清洗 7 条规则、截断（opt-in）、
元数据白名单与长度上限、表格硬校验、HTTP 保护性导入、**源码差分对照**、
切片侧残留扫描、**截断默认关闭的防退化断言**。G 组用 `ast` 从只读源文件里抽出原函数与常量，
逐输入比对输出（`_clean_text` 23 组、`_is_code_block` 9 组、`build_chunk_metadata`
覆盖全部白名单字段、`_normalize_light_metadata_value` 18 组等）；I 组锁定
"默认配置下 3000 字符 image/text/table 原样通过、`stats.truncated == 0`"。

---

## 4. 与原实现的对应关系（源文件:行号）

源仓库：`D:\Code\reemoon-ai-develop\reemoon-ai-sys\`（**只读，未修改任何文件**）

### 4.1 常量 `app/domain/constants.py`

| 本服务 | 源 |
|---|---|
| `LIGHT_METADATA_FIELDS`（123 项，含 2 个重复项） | `app/constants/ingest_metadata.py:8-137` |
| `LIGHT_CONTEXT_FIELDS`（14 项） | `ingest_metadata.py:139-154` |
| `EMBED_METADATA_WHITELIST`（6 项） | `ingest_metadata.py:156-165` |
| `LLM_METADATA_WHITELIST`（3 项） | `ingest_metadata.py:167-173` |
| `EMBEDDING_METADATA_KEY = "embedding_metadata"` | `ingest_metadata.py:175-177` |
| `METADATA_TEXT_LIMITS` / `DEFAULT_METADATA_TEXT_LIMIT` | `ingest_metadata.py:179-194` |
| `MAX_LIGHT_SEQUENCE_ITEMS=64` / `MAX_SOURCE_ELEMENT_IDS=64` / `SOURCE_ELEMENT_ID_HEAD_TAIL=16` | `ingest_metadata.py:195-197` |
| `HTML_TAG_RE` | `app/ai/ingest/ingest_file.py:50-52` |
| `TABLE_HTML_TAG_RE` | `ingest_file.py:56-60` |
| `MILVUS_INGEST_ONLY_FIELDS` | `ingest_file.py:437-439` |
| `RESERVED_MILVUS_FIELDS` | `ingest_file.py:442-450` |

> `LIGHT_METADATA_FIELDS` 实际是 **123 项**（去重后 121：`pre_chunked`、`chunking_owner`
> 各出现两次，见 `ingest_metadata.py:22-23` 与 `123-124`），源码注释/任务描述里的
> "约 160 项"与实际不符。本服务逐项照抄 123 项（**保留重复**），并由 selfcheck 的
> G1 组与源文件做逐项 `==` 比对。

### 4.2 清洗与截断 `app/domain/cleaner.py` ← `app/ai/ingest/text_cleaner.py`

| 本服务 | 源 |
|---|---|
| `TextTruncator.MAX_TEXT_LENGTH = 1200`、`max_text_length` / `fail_on_truncate` / `skip_content_types` | `text_cleaner.py:10-18` |
| `TextTruncator.__call__`（limit 计算、skip_types、超限抛错文案、`text[:limit]`） | `text_cleaner.py:20-58` |
| `TextCleaner.__call__`（代码块跳过） | `text_cleaner.py:64-77` |
| `TextCleaner._clean_text` 规则 1 连续空行 `\n{3,}` | `text_cleaner.py:82` |
| 规则 2 逐行 `rstrip`（纯空白行 → `""`） | `text_cleaner.py:85-93` |
| 规则 3 行内空格/全角空格 `[ \u3000]+` | `text_cleaner.py:96` |
| 规则 4 markdown 链接 `\]\(\s+` | `text_cleaner.py:99-100`（源写了两遍，本服务**保留一次**并加注释） |
| 规则 5 `(\*{2,})([^*\n]+)(\*{2,})` 与 `_{2,}([^_\n]+)_{2,} → **\1**` | `text_cleaner.py:103-104` |
| 规则 6 表格 `|` 规整（`'<table' not in text.lower()` 时） | `text_cleaner.py:108-120` |
| 规则 7 最终 `strip()` | `text_cleaner.py:123` |
| `_is_code_block`（含 `len<500` 阈值） | `text_cleaner.py:127-135` |
| `CODE_BLOCK_PATTERN` | `text_cleaner.py:62` |

> 源码是 **7 条编号规则**，但按"正则/操作"计数共 9 处（规则 4 重复一次、规则 5 是两条
> 正则、另有规则 2/规则 6 两个循环）——任务描述里的"9 条规则"应指后者。

### 4.3 元数据 `app/domain/metadata.py` ← `ingest_file.py`

| 本服务 | 源 |
|---|---|
| `sanitize_light_value` | `ingest_file.py:453-479` |
| `normalize_light_metadata_value`（超限 → `[:limit] + "..."`） | `482-494` |
| `compact_source_element_ids`（>64 → head/tail 各 16） | `497-517` |
| `compact_context` | `520-534` |
| `is_truthy_metadata_flag` | `547-553` |
| `strip_html_tags` | `556-558` |
| `excluded_metadata_keys` | `747-753` |
| `build_embedding_metadata` | `722-744` |
| `build_chunk_metadata` | `756-787` |

### 4.4 元素归一化与表格硬校验

| 本服务 | 源 |
|---|---|
| `run_filter` 里 `str(text).strip()`；空内容元素丢弃并计 `dropped_empty` | `_normalize_elements`，`ingest_file.py:690-719`（丢弃规则 710-712） |
| 硬校验 1：text 非空且含 `<table`（大小写不敏感） | `ingest_file.py:921-932` |
| 硬校验 2：`table_text` 必须是**非空 str** 且不含表格 HTML 标签 | `ingest_file.py:934-952` |
| 硬校验 3：一进一出（本服务口径：输出 + dropped + rejected == 输入） | `ingest_file.py:963-968` |
| 清洗/截断的按类型分支 | `_build_text_code_nodes` `843-894`；transformations 分支 `1146-1208`；table 新链路 `1126-1127` |

### 4.5 清洗/截断的实际调用参数（源码侧事实）

下表是**单体**的行为。微服务里 filter-service 只保留"清洗"，
**截断全部交给 chunk-service**（见 §1.1）；filter 的截断能力默认关闭，仅供独立使用。

| 元素类型 | 源码里的 transformations | 位置 |
|---|---|---|
| text/code，解析侧已切片（`pre_chunked`）且 `code` | **只 `TextTruncator()`，不挂 `TextCleaner`**（保留代码缩进） | `ingest_file.py:860-868` |
| text/code，已切片、非 code | `TextCleaner()` + `TextTruncator()` | `ingest_file.py:869-874` |
| 未切片（旧文档） | `TextCleaner` + `SentenceSplitter` + `TextTruncator` | `ingest_file.py:875-884` |
| image | `TextCleaner()` + `TextTruncator(fail_on_truncate=(mode=="parser_element_id"))` | `ingest_file.py:1149-1158` |
| table 新链路 | `_build_table_nodes`，**既不清洗也不截断** | `ingest_file.py:1126-1127`, `897-969` |
| table 旧链路 | `TextCleaner` + `TableRowSplitter` + `TextTruncator(max=TABLE_INGEST_MAX_CHARS, fail=True)` | `ingest_file.py:1163-1177` |
| text/code，`chunk_index_mode="parser_element_id"` | `TextCleaner()` + `TextTruncator(fail_on_truncate=True)` | `ingest_file.py:1183-1188` |

---

## 5. 配置（环境变量，前缀 `INGEST_FILTER_`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `HOST` / `PORT` | `0.0.0.0` / `10002` | 端口默认对齐 `ingest_contracts/transport.py:27-32` |
| `SERVICE_NAME` / `VERSION` | `filter-service` / `0.1.0` | `/health` 回显 |
| `SKIP_CLEAN_CONTENT_TYPES` | `code` | 这些类型不做 `TextCleaner`（对齐 `ingest_file.py:860-868`）。设 `-` 清空 |
| `TEXT_MAX_LENGTH` | **空/`0` = 不截断** | 截断的 opt-in 开关。设 `1200` 才恢复 filter 侧静默截断（旧变量名 `MAX_TEXT_LENGTH` 仍兼容） |
| `FAIL_ON_TRUNCATE` | `false` | 全局"超限抛错"。**未设 `TEXT_MAX_LENGTH` 时 = 只拒绝不截断**（阈值回落 `TextTruncator.MAX_TEXT_LENGTH = 1200`） |
| `FAIL_ON_TRUNCATE_CONTENT_TYPES` | 空 | 按类型抛错，如设 `image` 可对齐 `ingest_file.py:1152-1156` |
| `SKIP_TRUNCATE_CONTENT_TYPES` | `table` | 仅在**显式开启截断**时生效：对齐 table 新链路"不截断"；设 `-` 变回统一按上限截断 |
| `REJECT_ON_TABLE_VALIDATION_ERROR` | `false` | `false`=只告警保留；`true`=丢弃并计 `rejected`（权威拒绝在 chunk-service） |
| `STRICT_TABLE_BATCH` | `true` | 硬校验 3 不成立时抛 `RuntimeError`（对齐源实现 raise 语义） |

对应的 pydantic 字段：`max_text_length`（`None`/`0` = 关闭）、`truncation_enabled`、
`truncation_rejection_enabled`、`effective_truncate_limit`。

---

## 6. 行为差异清单（去 llama_index / 换契约导致）

1. **类形态**：源 `TextCleaner`/`TextTruncator` 继承 llama_index 的 `TransformComponent`
   （pydantic 模型 + `__call__(nodes)` 批处理）。本服务改为纯 python 类 +
   `__call__(text, *, content_type="") -> str` 的逐元素接口。
   属性名、默认值、判定顺序、异常文案、日志级别全部保留 → **行为等价**，只是把
   "遍历 nodes 后 `set_content`" 拆成"调用方遍历元素后写回 `text`"。
2. **日志**：`app.log.log` → stdlib `logging`（logger 名 `filter-service.*`）。文案不变。
3. **`content_type` 来源**：源从 `node.metadata["content_type"] or
   metadata["parser_content_type"]` 取；本服务优先用强类型字段 `Element.content_type`，
   缺失时按同样顺序回落 metadata → 对合法输入**等价**（契约里该字段必填且为枚举）。
4. **code 元素默认不清洗**：源 `TextCleaner` 自身只按 `_is_code_block` 跳过；但入库侧对
   `pre-chunked code` 是**根本不挂** `TextCleaner`。本服务默认
   `SKIP_CLEAN_CONTENT_TYPES=code` 来对齐后者（围栏代码块两者结果相同；**非围栏**的
   code 元素是唯一差异点）。设 `SKIP_CLEAN_CONTENT_TYPES=-` 即退回"只靠 `_is_code_block`"。
   **清洗在 chunk-service 里会再跑一遍，`TextCleaner` 幂等，两遍无害。**
5. **filter-service 默认完全不截断**（`text_max_length = None`）：
   单体里 text/code 静默截断到 1200、image / table 旧链路 / `parser_element_id` 模式
   **超限直接拒绝**，这四种语义**全部由 chunk-service 的变换链负责**（它知道
   per-collection 的 `fail_on_truncate` 差异）。因为 filter 跑在 chunk **之前**，
   在这里静默截断会让 chunk 的 `fail_on_truncate=True` 永远不触发、掩盖本该暴露的
   脏数据——所以本服务改为 **opt-in**：只有显式设 `TEXT_MAX_LENGTH>0` 才截断。
   **默认配置下 `FilterStats.truncated` 恒为 0，链路整体与单体一致。**
6. **table 会被 `TextCleaner` 清洗**：源 table 新链路**完全没有** cleaner；
   本服务默认对 table 应用 cleaner（HTML 表格由规则 6 的 `'<table' not in text.lower()`
   保护，不会做 `|` 规整）。要 100% 复刻新链路请设 `SKIP_CLEAN_CONTENT_TYPES=code,table`。
   → 这是**已知的非等价点**，但只影响空白/强调标记这类无意义差异，且可配置关闭
   （不做 `|` 规整这一点与源一致，见 §7 第 9 条）。
7. **表格三条硬校验的处置方式**：源是入库侧 `raise RuntimeError`（整单重试）。
   本服务默认**只告警 + 保留元素**（提前发现 + 可观测），
   **权威执行者是 chunk-service**（它按单体语义抛错）。
   `REJECT_ON_TABLE_VALIDATION_ERROR=true` 时本服务会丢弃该元素并计入 `rejected`，
   但这是主动加严，不是链路必需。**校验内容与顺序与源码完全一致**（首个失败即返回）。
8. **`is_truthy_metadata_flag` / `strip_html_tags` 被一并移植但无人调用**：
   源文件里它们本来就是**死代码**（见第 7 节），本服务保持原样以便对照，
   未擅自删除，也**没有**引入新的调用点。
9. **`build_chunk_metadata` 的 `element_id` / `parent_id` 回落**：源只读
   `metadata["element_id"]`；契约把这两个 ID 放在 `Element` 顶层（`elements.py:53,61`）。
   本服务先读 metadata，**metadata 缺失时才回落到顶层字段**。当 metadata 里带
   `element_id`（解析链路的历史行为）时**与源完全一致**（selfcheck G9 逐字段比对通过）；
   仅在 metadata 缺失时，源给 `None`、本服务给出真实 ID（这是**有意的差异**，
   否则过滤产物会丢掉下游必需的 ID）。
10. **`_RESERVED_MILVUS_FIELDS` / `_MILVUS_INGEST_ONLY_FIELDS`**：原用于
    `_document_to_dict` 过滤落库字段，本服务不落库，仅作为常量移植备用。
11. **硬校验 2 的处置方式**：源是 `raise RuntimeError`（整单重试）；本服务默认
    返回 `Warning_` 并保留元素，`REJECT_ON_TABLE_VALIDATION_ERROR=true` 时丢弃该元素
    并计入 `rejected`。**校验内容与顺序完全一致**（首个失败即返回，等价源的首个 raise）。
12. **硬校验 3 的口径**：源比较 `len(nodes) != len(coll_docs)`；本服务比较
    `len(output) + dropped_empty + rejected != len(input)`，因为"丢空元素"是
    `_normalize_elements` 的既有行为，必须先计入才能让不变量有意义。
13. **警告/统计**：源只有日志；本服务把表格校验失败与截断事件同时写进
    `FilterResult.warnings`（`stage="filter"`）。这是**新增可观测性**，不改变正文。

---

## 7. 从源码里发现的坑（带源文件:行号）

1. **重复正则**：`text_cleaner.py:99-100` 把 `re.sub(r'\]\(\s+', '](', text)` **写了两遍**
   （第二遍幂等）。本服务保留一次并加注释，selfcheck G19 会打印这两行作为取证。
2. **死代码**：`ingest_file.py:547-553` `_is_truthy_metadata_flag` 与
   `556-558` `_strip_html_tags` **全仓库无调用点**（G20 取证）。`_is_pre_chunked_doc`
   (`806-821`) 自己内联了同一套 truthy 判断，没有复用该函数。
   `_strip_html_tags` 的注释说"table 缺 table_text 时的 fallback dense 输入"，
   但 `_build_table_nodes` 实际是**缺 table_text 直接拒绝入库**（`937-948`），
   注释与实现不符。
3. **`_chunk_min` 垃圾变量**：`ingest_file.py:1195,1197`
   `chunk_size, chunk_overlap, _chunk_min = 1500, 0, 50` —— 下划线前缀却从未使用
   （G18 取证）。本服务不含任何切片逻辑。
4. **注释与实现不符（`_normalize_elements`）**：`ingest_file.py:790-803` 的
   `parsed_elements_to_dicts` 里把 `"metadata"` 那行**注释掉了**（`:799`），
   而函数注释说"供 MQ Worker 与 HTTP 同步入库两条链路共用"——两条链路拿到的元素
   其实一个带 metadata 一个不带。本服务按 `_normalize_elements`（真正被 `ingest` 调用的
   那个，`:1336`）为准。
5. **`LIGHT_METADATA_FIELDS` 有重复项**（`ingest_metadata.py:22-23` vs `123-124`）
   且实际 123 项而非注释印象中的"约 160 项"。
6. **`METADATA_TEXT_LIMITS` 的截断不是"截到 N"而是"截到 N + '...'"**
   （`ingest_file.py:492-493`）：`ocr_text` 上限 600，实得长度 **603**；
   `vlm_description` / `caption` 上限 200，实得 **203**。下游若按等长断言会踩坑。
7. **`_sanitize_light_value` 的删除判定用 `child not in (None, "", [], {})`**
   （`ingest_file.py:467,474`）：`0`、`False` 能保留（`0 == False` 但不等于 `None`/`""`），
   而 `0.0` / `""` 之外的"假值"行为依赖 `==` 语义，容易误读。本服务逐字保留。
8. **`table_text` 既在 `LIGHT_METADATA_FIELDS` 又在 `_RESERVED_MILVUS_FIELDS`**
   （`ingest_metadata.py:57` + `ingest_file.py:449`）：它会被写进 chunk metadata，
   但在 Milvus 记录里被当作保留字段过滤掉，只用于 dense 向量。
9. **规则 6 与规则 7 的组合副作用**：`|` 规整给每个单元格补了 `' | '`，而规则 7 的
   `strip()` **不逐行执行**，所以多行表格的第 2 行起会留下**行首空格**
   （selfcheck B11 记录了这个真实输出 `'| a | b | c | \n | 1 | 2 | 3 |'`）。
10. **`TextTruncator` 用 `ClassVar` 声明 `MAX_TEXT_LENGTH`**，实例无法覆盖该属性，
    只能通过 `max_text_length` 字段覆盖（`text_cleaner.py:11-14`）——本服务保持了这个
    双轨语义（`limit` 属性）。

---

## 8. 已确认 / 仍存疑

### 8.1 已确认（全链路对拍后关闭）

* **`embedding_metadata` 由谁清理 → 已确认：chunk-service。**
  它会一路带到 chunk-service，由 chunk-service 在构造 Milvus `metadata` JSON 时按
  `_RESERVED_MILVUS_FIELDS` / `_MILVUS_INGEST_ONLY_FIELDS` 剔除
  （`embedding_metadata` 就在 `_MILVUS_INGEST_ONLY_FIELDS` 里，见
  `ingest_file.py:437-439` 与 `637-643`）。
  **结论：filter-service 把它保留在元素 metadata 里是正确做法，不要改。**
* **截断/拒绝语义的归属 → 已确认：chunk-service 是权威**（见 §1.1）。
  filter-service 默认不截断，3000 字符的 image 会原样穿过并在 chunk 阶段按单体语义硬失败；
  真实 HTTP 全链路对拍（四服务串联 + `scripts/check_chunk_behavior.py` 第 10 组）已验证。

### 8.2 仍存疑 / 未验证

* **HTTP 路由未用真实 fastapi 验证**：本机解释器没有 fastapi。selfcheck 的 F 组做了两件事：
  （1）确认无 fastapi 时 `import app.main` 不炸、`app is None`、`create_app()` 给出明确报错；
  （2）注入一个**最小假 fastapi 桩**后 reload，验证 `/v1/filter`、`/health` 的注册与处理函数逻辑
  （含 200 正常路径与 422 `fail_on_truncate` 分支）。
  **仍未验证**的是 FastAPI 自身的请求体校验/序列化行为，以及 500 分支
  （`one_to_one` 不变量在实现里恒成立，构造不出该失败，除非框架层出错）。
* **`skip_content_types` 的实际生产配置值未知**：源码里从未传过该参数（默认空列表）。
  该参数现在只在**显式开启截断**时才可能有影响（默认不截断，故无影响）。
* **未验证 parse-service 的 `Element.metadata` 是否会自带 `element_id`**：
  `_build_embedding_prefix` 只补 `element_type`，若解析侧把 `element_id` 等也放进
  metadata，`build_chunk_metadata` 的回落逻辑不会被触发（两种情形都能工作）。
