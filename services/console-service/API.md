# 摄入链路控制台 —— 前后端接口契约（冻结版 v1）

> 前端（`console-ui/`，SoybeanAdmin）与后端（`services/console-service/`，Python 标准库）
> 之间**唯一**的约定。任何一侧改动都必须先改本文件。

- 后端基址：`http://127.0.0.1:10010`
- 前端通过 Vite 代理把 `/console-api/**` 转发到后端，因此前端代码里统一用
  `/console-api/...` 前缀（见 §0）。
- 所有响应都是 JSON（`Content-Type: application/json; charset=utf-8`），
  只有 `GET` 静态资源不算 —— **上传接口的响应也是 JSON**（请求体才可能是二进制，
  见 §4：`/upload` 同时接受 multipart 与原始字节流）。
- 统一错误体：

```json
{ "ok": false, "error": { "code": "not_found", "message": "文档不存在: abc" } }
```

成功体统一带 `"ok": true`。

---

## 0. 前端接入方式（Vite 代理）

`console-ui/vite.config.ts` 的 `server.proxy` 增加：

```ts
'/console-api': {
  target: 'http://127.0.0.1:10010',
  changeOrigin: true,
  rewrite: p => p.replace(/^\/console-api/, '')
}
```

前端请求路径一律写成 `/console-api/<下面的路径>`。

---

## 1. 健康与总览

### `GET /health`

```json
{
  "ok": true,
  "service": "console-service",
  "version": "0.1.0",
  "pipeline": [
    { "name": "parse", "url": "http://127.0.0.1:9998", "alive": false,
      "kind": "external", "note": "既有解析服务（需 OCR/VLM/Milvus）" },
    { "name": "filter", "url": "http://127.0.0.1:10002", "alive": true,
      "kind": "managed", "pid": 12345 },
    { "name": "chunk", "url": "http://127.0.0.1:10003", "alive": true,
      "kind": "managed", "pid": 12346 },
    { "name": "embed", "url": "http://127.0.0.1:10004", "alive": false,
      "kind": "managed", "pid": null }
  ]
}
```

`alive` 由 `GET <url>/health` 探活（2s 超时）。`kind`：`managed`（本控制台可启停）
或 `external`（外部依赖，只能探活）。

---

## 2. 配置开关（功能 3）

### `GET /config/catalog`

**开关目录**。目录由后端**从各服务的源码里自动抽取**（`_get_bool/_get_int/...`
或 dataclass `_env*` 调用），因此天然与代码同步；注释即说明。

```json
{
  "ok": true,
  "groups": [
    {
      "key": "parse:chunking",
      "title": "解析服务 · 切片（chunking）",
      "source": "services/parse-service/app/core/utils/config.py",
      "restart_required": "parse",
      "items": [
        {
          "name": "CHUNKING_MAX_CHARACTERS",
          "kind": "int",
          "default": 600,
          "doc": "切片硬上限（字符）。unstructured 官方文档：No chunk will exceed this number…",
          "choices": null,
          "min": null,
          "max": null
        },
        {
          "name": "CHUNKING_ENABLED",
          "kind": "bool",
          "default": true,
          "doc": "…",
          "choices": null, "min": null, "max": null
        }
      ]
    }
  ],
  "uncurated": ["SOME_VAR_NOT_IN_ENV_EXAMPLE"]
}
```

- `kind` ∈ `bool | int | float | str | list`
- `choices`：非空时前端必须渲染成下拉（枚举）
- `min` / `max`：非空时前端应做数字范围校验
- `doc`：取源码里赋值语句**正上方连续注释**（已去掉 `#`）
- `restart_required`：改了要重启哪个服务；`null` 表示请求级/不需要重启

### `GET /config/values`

**三态值**：`default`（源码默认）/ `override`（控制台写入）/ `effective`（实际生效）。

```json
{
  "ok": true,
  "overrides_file": "D:\\...\\.console\\overrides.env",
  "values": {
    "CHUNKING_MAX_CHARACTERS": {
      "default": 600, "override": 900, "effective": 900, "source": "override"
    },
    "INGEST_UNIFY_PARSER_CHUNKING": {
      "default": true, "override": null, "effective": true, "source": "default"
    }
  }
}
```

`source` ∈ `override | env | default`。

### `POST /config/values`

写入覆盖值。**传 `null` 表示删除该覆盖**（回到默认）。

请求：

```json
{ "values": { "CHUNKING_MAX_CHARACTERS": 900, "OCR_ENABLED": false, "OLD_VAR": null } }
```

响应：

```json
{
  "ok": true,
  "changed": [{ "name": "CHUNKING_MAX_CHARACTERS", "from": 600, "to": 900 }],
  "unchanged": [],
  "unknown": [],
  "added": [],
  "unknown_changed": [],
  "restart_required": ["parse"],
  "overrides_file": "D:\\...\\.console\\overrides.env",
  "overrides_count": 1,
  "previous_count": 0
}
```

**新增自定义配置项**（Setting 页用）：请求体加 `"allow_unknown": true`，
目录里**没有**的变量名也照写。

```json
{ "values": { "MY_CUSTOM_FLAG": "1" }, "allow_unknown": true }
```

* `allow_unknown` 缺省/`false` 时是**旧行为**：未知变量只收进 `unknown`、**不写**
* `added` = 本次**新写入**的、目录外的变量名
* `unknown_changed` = 本次动过的、目录外的变量名。**这类变量推不出该重启哪个服务**
  （`restart_required` 为空），前端应提示"不确定哪个服务会读它，建议重启全部受管服务"
* 删除自定义项：照旧传 `null`（仍需 `allow_unknown: true`）

### `POST /config/reset`

清空全部覆盖。请求体 `{}`，响应同 `POST /config/values` 的形状。

### `GET /config/preview`

返回**将要写入的 `.env` 文本**（只含覆盖项），供前端"查看/复制"。
响应：`{ "ok": true, "text": "CHUNKING_MAX_CHARACTERS=900\n" }`

### `GET /config/metadata-fields`

**元数据字段白名单**（"过滤字段"页的数据源）。这些是**主服务源码里的常量**
（`reemoon-ai-sys/app/constants/ingest_metadata.py`），不是环境变量，所以只读。

```json
{
  "ok": true,
  "source": "app/constants/ingest_metadata.py",
  "source_abs": "D:\\Code\\...\\app\\constants\\ingest_metadata.py",
  "mtime": "2026-10-14 14:13:00",
  "total": 125,
  "fields": ["filename", "page", "..."],
  "required": ["element_type", "chapter_title", "chapter_path", "section_path", "caption", "table_header_text"],
  "lists": [
    { "name": "LIGHT_METADATA_FIELDS", "doc": "写入 Milvus 时保留的轻量元数据字段（**总白名单**）", "items": ["..."] }
  ],
  "limits": { "caption": 200, "chapter_title": 300, "table_header_text": 500, "table_text": 20000 },
  "scalars": [ { "name": "DEFAULT_METADATA_TEXT_LIMIT", "doc": "单个元数据字段的默认字数上限", "value": 500 } ]
}
```

* `fields` / `total` / `required` 是甲方最常用的三个键；
* **`policy`**：源码 docstring + 列表上方注释拼成的**策略说明**（多行），
  解释了"为什么只留这些字段、正文/表格 HTML/章节树为什么不进 metadata"—— 页面上应原文展示；
* **`groups`**：按源码里的**注释块**把字段分组（当前 5 组）。注释天然就是分组说明，
  直接拿来用比另写映射可靠。第一组 `comment` 为空（对应列表开头那段无注释的字段）；
* **`field_details`**：逐字段属性 —— `limit`（长度上限）、`limit_explicit`
  （**false 表示它落在默认值上**，也就是会被默认 500 字二次截断，值得提醒）、
  `required_for_embed`（必留）、`for_llm`、`in_light_context`；
* `limits` 是 per-field 的字数上限表（只含 6 条**显式**上限），`scalars` 是几个相关标量。
* `lists` 含 4 个白名单（`LIGHT_METADATA_FIELDS` / `LIGHT_CONTEXT_FIELDS` /
  `EMBED_METADATA_WHITELIST` / `LLM_METADATA_WHITELIST`）；
* `limits` 是 per-field 的字数上限表，`scalars` 是几个相关标量。

---

## 2b. 数据字典

### `GET /dictionary`

**一次拿全三块字典**，都从源码/模型**自动抽取**（不手写，所以不会与代码漂移）：

```json
{
  "ok": true,
  "generated_at": "2026-10-14T17:20:00+08:00",
  "contracts_error": null,
  "contracts": [
    {
      "name": "Element",
      "module": "ingest_contracts.elements",
      "doc": "解析服务返回的单个元素。",
      "source": "packages/ingest_contracts/src/ingest_contracts/elements.py:43",
      "field_count": 7,
      "fields": [
        { "name": "element_id", "type": "str", "required": true, "default": null,
          "alias": null, "description": "文档内全局序号，字符串形式" }
      ]
    }
  ],
  "collections": {
    "available": true,
    "source": "app/ai/retrievals/milvus_schema.py",
    "source_abs": "D:\\Code\\...\\milvus_schema.py",
    "mtime": "2026-10-12 10:21:27",
    "error": null,
    "constants": { "DENSE_DIM": 1024, "TEXT_MAX_LENGTH": 65535, "KB_CODE_MAX_LENGTH": 2048,
                   "TEXT_FIELD": "text", "DENSE_FIELD": "vector", "SPARSE_FIELD": "sparse_vector" },
    "element_type_to_collection": { "text": "reemoon_ai_text", "code": "reemoon_ai_code",
                                    "table": "reemoon_ai_table", "image": "reemoon_ai_image" },
    "all_collections": ["reemoon_ai_text", "reemoon_ai_code", "reemoon_ai_table", "reemoon_ai_image"],
    "fields": [
      { "name": "id", "type": "INT64", "max_length": null, "nullable": false,
        "primary": true, "auto_id": true, "note": "主键（自动生成）" },
      { "name": "vector", "type": "FLOAT_VECTOR", "max_length": null, "nullable": false,
        "primary": false, "auto_id": false, "note": "dense 向量（维度 1024）" }
    ],
    "indexes": [ { "name": "vector_autindex", "field": "vector", "note": "" },
                 { "name": "sparse_bm25_index", "field": "sparse_vector", "note": "" } ],
    "functions": [ { "name": "text_to_bm25_sparse", "note": "text → sparse_vector（BM25）" } ]
  },
  "metadata": { "…与 GET /config/metadata-fields 完全同形…" }
}
```

**数据来源**（这是本端点设计的要点）：

| 块 | 抽取方式 |
|---|---|
| `contracts` | 内省 `ingest_contracts` 里全部 pydantic 模型（`model_fields` 拿字段名/类型/必填/默认值/说明，`inspect` 拿源码位置）。当前 **19 个模型**。 |
| `collections` | 正则解析主服务的 `milvus_schema.py`：`add_field(...)`（含**常量引用**写法 `field_name=TEXT_FIELD`）、`add_index(...)`、`add_function(...)`。当前 **15 个字段**。 |
| `metadata` | 同 §2 `GET /config/metadata-fields`（解析 `ingest_metadata.py` 的 4 个白名单）。 |

**降级行为**：任一块读不到源码时，该块 `available:false` / `ok:false` 且带
`error{code,message}`，**其余块照常返回**（HTTP 仍 200），前端应按块展示错误原文。
`contracts_error` 非空同理。

**读不到源码时**：HTTP 仍为 200，但 `ok:false` 且带 `error{code,message}`，
`fields` 为空数组 —— 前端应展示 `error.message`（里面会提示用
`CONSOLE_MAIN_SERVER_ROOT` 指定主服务源码根目录）。

---

## 3. 组件接入（功能 4）

组件有固定的 `key`，每个组件有若干 `fields`（含 `secret` 标记）。

支持的 `key`：

| key | title | 说明 |
|---|---|---|
| `redis` | Redis（缓存 / MQ 后端） | |
| `mysql` | MySQL（元数据 / RAG trace） | |
| `mq` | 消息队列（Redis Streams） | |
| `registry` | 注册中心（Nacos / Consul / Eureka） | |
| `model` | 嵌入模型（Ollama） | |
| `vlm` | 视觉模型（Ollama，解析侧 VLM） | |
| `ocr` | OCR 服务 | |
| `image_storage` | 图片存储服务（解析侧） | |

### `GET /components`

```json
{
  "ok": true,
  "components": [
    {
      "key": "redis",
      "title": "Redis（缓存 / MQ 后端）",
      "doc": "…",
      "fields": [
        { "name": "host", "label": "主机", "kind": "str", "default": "127.0.0.1", "secret": false, "placeholder": "127.0.0.1" },
        { "name": "port", "label": "端口", "kind": "int", "default": 6379, "secret": false },
        { "name": "password", "label": "密码", "kind": "str", "default": "", "secret": true }
      ],
      "values": { "host": "127.0.0.1", "port": 6379, "password": "" },
      "last_test": {
        "ok": true, "at": "2026-10-14T15:30:00+08:00",
        "elapsed_ms": 12, "detail": "PONG（Redis 7.2.4）", "info": {}
      }
    }
  ]
}
```

`last_test` 可能为 `null`（从未测过）。

### `POST /components/{key}`

保存该组件的字段值。请求体即 `{ "values": { ... } }`（只传要改的字段即可）。
响应：`{ "ok": true, "values": {...} }`

### `POST /components/{key}/test`

用**当前已保存的值**做真实连通性探测。请求体可为 `{}`，也可带
`{"values": {...}}` 先用这份临时值测（不落盘）。

响应：

```json
{ "ok": true, "result": { "ok": false, "elapsed_ms": 2001,
  "detail": "TCP 连接 127.0.0.1:6379 超时", "info": {} } }
```

注意：**HTTP 200 也可能带 `result.ok=false`** —— 探活失败不是接口错误。
`info` 是探测到的附加信息（如版本号、库列表），各组件自行定义。

### `POST /components/test-all`

逐个探测，响应 `{ "ok": true, "results": { "redis": {...}, "mysql": {...} } }`

---

## 4. 文件上传与文档（功能 1、2）

### `POST /upload`

**两种请求体都接受**，顺序是"先试 multipart"：

| # | 请求体 | 请求头 | 谁在用 |
|---|---|---|---|
| ① | `multipart/form-data`（与解析器**同一样式**） | `Content-Type: multipart/form-data; boundary=…` | 新前端 / 脚本 / curl |
| ② | **原始字节流** | `Content-Type: application/octet-stream` + `X-File-Name: <URL 编码的文件名>` | **现有 `console-ui/`**（向后兼容，不许踢死） |

两种最终都走**同一个内部函数**、落到**同一套存储与元数据**（本地副本 + storage-service，
`meta.json` 字段完全一致）。判定只看 `Content-Type` 的 media type。

#### ① multipart/form-data

| 部分 | 必填 | 说明 |
|---|---|---|
| `file` | ✅ | 文件内容；`filename` 就是文档名，`Content-Type` 会转给 storage-service |
| `document_id` | 可选 | 指定 doc_id（不传就自动生成 `doc-<时间戳>-<随机>`） |
| `kb_code` | 可选 | 知识库 code（切片阶段用） |
| `business_domain_code` | 可选 | 业务领域 code（切片阶段用） |
| `source_type` | 可选 | 来源类型；转给 storage-service 时缺省为 `console_upload` |

字段顺序不作要求（`file` 在前在后都能解析）；`file` 缺失或为空 → `400 empty_file`。
请求体不是合法 multipart → `400 invalid_multipart`。

#### ② 原始字节流 + `X-File-Name`

```
Content-Type: application/octet-stream
X-File-Name: <URL 编码的文件名>          # 必填，缺失时名字退化为 unnamed
X-Kb-Code: <知识库 code>                 # 可选
X-Business-Domain-Code: <业务领域 code>   # 可选
```

请求体：文件字节。（这一条是**老行为**，一个字节都没变。）

#### 鉴权（可选）

* 默认（`CONSOLE_REQUIRE_INTERNAL_TOKEN=false`）**不鉴权** —— 现有前端不带令牌，
  不能被一脚踢死；
* 置 `true` 时**要求** `X-Internal-Token` 且必须等于 `CONSOLE_STORAGE_TOKEN`
  （别名 `STORAGE_INTERNAL_TOKEN` / `INTERNAL_IMAGE_UPLOAD_TOKEN`）；
  不匹配 → `401 unauthorized`；
* 置 `true` 但**没配令牌** → 也返回 401 并说明原因（"开了开关却没有任何保护"是最难
  发现的配置错误，宁可响亮失败）。

#### 落到哪儿（统一上传样式）

上传时**两件事都做**：

1. **本地副本**：`<项目根>/.console/uploads/<doc_id>/source<后缀>`（老行为）；
2. **storage-service**：以 `purpose=document` 调 `POST {CONSOLE_STORAGE_URL}/v1/internal/images/upload`，
   对象键走 `documents/{document_id}/{sha256}{suffix}`，返回的 `bucket`/`path` 记进
   `meta.json` 的 `storage`。

storage-service 没起 / 令牌不匹配 / 后端配置错时**自动降级**：上传照常成功（HTTP 200），
`document.storage.uploaded=false` + `document.storage.error` 给出原因，
响应里多一条 `warnings`；`read_source` 仍能从本地副本跑流水线。

`read_source` 的读取顺序是**先本地、后 storage**（`GET {CONSOLE_STORAGE_DOWNLOAD_PATH}?bucket=..&key=..`）；
删文档时会**顺带删 storage 里的对象**（幂等，"已不存在"算成功）。

#### 响应

```json
{ "ok": true,
  "warnings": [],
  "document": {
    "doc_id": "doc-20261014-153000-ab12cd", "name": "a.md",
    "size": 12345, "sha256": "…", "suffix": ".md", "uploaded_at": "…",
    "kb_code": "", "business_domain_code": "", "source_type": "",
    "storage": {
      "enabled": true, "uploaded": true, "purpose": "document",
      "backend": "local", "bucket": "local",
      "path": "documents/doc-20261014-153000-ab12cd/<sha256>.md",
      "url": "", "sha256": "…", "size": 12345, "mime_type": "text/markdown",
      "object_created": true, "object_existed": false, "error": null
    },
    "warnings": []
  } }
```

* **`warnings`**：数组，可空。降级时是
  `["storage-degraded: 未能写入 storage-service（…）；已降级为本地副本，控制台仍可运行"]`。
  与 `run.warnings`（见 §4 `POST /documents/{doc_id}/run`）同一种"只提示不阻塞"的语义。
  它**同时**出现在响应顶层与 `document` 里，方便前端就近取。
* **`document.storage`**：`enabled` / `uploaded` / `backend` / `bucket` / `path` 是前端该依赖的键；
  其余是给人看的诊断信息。老 `meta.json`（没有 storage 字段）会被补齐成
  `{enabled:false, uploaded:false, …}`，前端不需要写兼容分支。
* 单文件上限由后端 `CONSOLE_MAX_UPLOAD_BYTES` 控制（默认 64 MB）；超限返回 413
  （multipart 会额外留 1 MB 余量给 boundary 与分段头，避免把卡在上限的合法上传误判）。

> **为什么保留 `{ok, document}` 这个信封**：它是 `console-ui/` **已经在用**的契约
> （上传页读 `document.doc_id` / `name` / `size`）。本次改动的目标是"统一上传样式"，
> 不是"改接口形状"—— 所以只**新增** `document.storage` 与 `warnings`，
> 既不换信封、也不删字段、不改字段含义。多一层信封的代价（前端多写一次 `.document`）
> 远小于破坏一个正在工作的前端的代价；将来若要扁平化，应该作为一次**有版本的**
> 接口变更来做，而不是夹在存储改造里。

### `GET /documents`

```json
{ "ok": true, "documents": [
  { "doc_id": "…", "name": "a.md", "size": 12345, "suffix": ".md", "uploaded_at": "…",
    "runs": [ { "run_id": "…", "at": "…", "stages": ["parse","filter","chunk"],
                "ok": true, "element_count": 12, "chunk_count": 12 } ] } ] }
```

### `GET /documents/{doc_id}`

文档详情 + 最近一次运行的全部产物（**功能 2 的主数据源**）。

```json
{
  "ok": true,
  "document": { "doc_id": "…", "name": "a.md", "size": 12345, "suffix": ".md" },
  "run": {
    "run_id": "…", "at": "…",
    "options": { "parse_mode": "emulate", "enable_filter": true, "enable_chunk": true,
                 "chunk_index_mode": "parser_element_id", "unify_parser_chunking": true },
    "ok": true, "elapsed_ms": 412,
    "stages": {
      "parse": {
        "ok": true, "elapsed_ms": 1.2, "mode": "emulate", "url": null,
        "count": 12,
        "elements": [
          { "element_id": "0", "content_type": "text", "type": "Title",
            "text": "…", "char_count": 42,
            "metadata": { "pre_chunked": true, "chunking_owner": "unstructured_parser" } }
        ],
        "warnings": []
      },
      "filter": {
        "ok": true, "elapsed_ms": 8.1, "url": "http://127.0.0.1:10002/v1/filter",
        "count": 12, "dropped_empty": 0,
        "elements": [ { "element_id": "0", "content_type": "text", "text": "…",
                        "char_count": 42, "dense_prefix": "…",
                        "metadata": {…}, "changed": false } ],
        "warnings": []
      },
      "chunk": {
        "ok": true, "elapsed_ms": 12.4, "url": "http://127.0.0.1:10003/v1/chunk",
        "count": 12,
        "collection_stats": { "reemoon_ai_text": 12 },
        "chunks": [
          { "chunk_index": 0, "chunk_id": "…", "milvus_id": "123",
            "collection": "reemoon_ai_text", "content_type": "text",
            "char_count": 42, "text": "…", "dense_text": "…",
            "element_id": "0",
            "origin": { "element_id": "0", "char_count": 42,
                        "resplit": false, "note": "原样透传（pre_chunked）" },
            "metadata": {…} }
        ],
        "warnings": []
      }
    },
    "errors": []
  }
}
```

**`origin` 是"查看二次切片"的核心字段**：

- `origin.element_id`：这个 chunk 来自哪个解析元素
- `origin.char_count`：该解析元素的字符数
- `origin.resplit`：`true` = 解析元素被**二次切片**切开了（一次切片出的元素变成了多个 chunk）；
  `false` = 原样透传
- `origin.note`：人类可读的判定说明

前端应据此高亮"被二次切片"的元素。

`run` 为 `null` 表示还没跑过。

### `POST /documents/{doc_id}/run`

跑一次流水线并落盘产物。

请求：

```json
{
  "parse_mode": "emulate",
  "enable_filter": true,
  "enable_chunk": true,
  "chunk_index_mode": "parser_element_id",
  "unify_parser_chunking": true,
  "parser_chunk_max_chars": 1000
}
```

- `parse_mode`：`real`（调真实解析服务）| `emulate`（本地按解析侧规则预切片，
  不需要 OCR/VLM，用于离线自测）。默认 `emulate`。
- 其余字段可选，缺省取配置开关的 `effective` 值。

响应：与 `GET /documents/{doc_id}` 相同的 `{ok, document, run}`。

**错误语义**：某一阶段失败（如契约守卫拒绝）时返回 HTTP 200，
`run.ok=false` 且 `run.errors` 里逐条给出 `{stage, code, message}`；
前端应把 `errors[].message` 原样展示（它们是给人看的处置建议）。

### `DELETE /documents/{doc_id}`

删除文档及其运行记录。响应 `{ "ok": true }`。

---

## 5. 服务进程管理（让功能 3 的开关真正生效）

环境变量是**进程启动时**读取的，所以改完开关需要重启对应服务。

### `GET /services`

```json
{ "ok": true, "services": [
  { "name": "filter", "managed": true, "running": true, "pid": 123,
    "port": 10002, "started_at": "…", "log": ".console/logs/filter.log",
    "restart_required": false } ] }
```

### `POST /services/{name}/start` · `/stop` · `/restart`

`name` ∈ `filter | chunk | embed | parse`。
`parse` 在本机通常无法启动（需 OCR/VLM/Milvus）→ 返回
`{ "ok": false, "error": { "code": "not_manageable", "message": "解析服务为外部依赖…" } }`。

响应：`{ "ok": true, "services": [ ... 同 GET /services ... ] }`

### `GET /services/{name}/log?tail=200`

响应 `{ "ok": true, "text": "…", "lines": 200 }`

### `GET /queue/monitor`

只读扫描 MQ 配置中 `stream_prefix` 对应的 Redis Streams，返回 Stream 长度、
Consumer Groups、Consumers、PEL（pending）与 lag。该接口不会读取消息正文、ACK、
claim 或删除消息。

```json
{
  "ok": true,
  "backend": "redis-streams",
  "prefix": "ingest",
  "address": "127.0.0.1:6379/0",
  "summary": { "stream_count": 2, "messages": 24, "pending": 1, "lag": 3, "consumers": 2 },
  "streams": [{ "name": "ingest:parse", "length": 12, "groups": [] }]
}
```

Redis 不可用时返回 `ok:false`、空 `streams` 以及 `queue_unavailable` 错误；控制台据此
显示降级状态，不生成模拟监控数据。当前 request/reply 传输没有独立重试或死信队列。

---

## 6. 解析输出目标

输出目标是控制面配置。当前接口负责连接资料的 CRUD、密钥遮罩和轻量探活；
不在控制台请求线程中执行建表、建集合或向量写入。

### `GET /outputs`

返回连接器目录和已保存目标：

```json
{
  "ok": true,
  "connectors": [{ "key": "milvus", "title": "Milvus", "protocol": "tcp", "defaults": {} }],
  "targets": [{
    "id": "out-123", "name": "生产向量库", "connector": "milvus",
    "enabled": true, "dim": 1024, "password_configured": true,
    "last_test": { "ok": true, "detail": "TCP 端口可达", "elapsed_ms": 2.1 }
  }]
}
```

密钥字段不会返回原文，只返回 `password_configured`、`api_key_configured`、
`token_configured`。

### `POST /outputs`

请求 `{ "values": { ... } }`，创建输出目标。

### `POST /outputs/{id}`

请求 `{ "values": { ... } }`，更新输出目标。密钥留空表示保留已有值；传
`clear_password=true`、`clear_api_key=true` 或 `clear_token=true` 才会删除密钥。

### `DELETE /outputs/{id}`

删除一个输出目标。

### `POST /outputs/{id}/test`

请求体为空时测试已保存配置并记录 `last_test`；传 `{ "values": { ... } }`
时测试当前表单草稿但不落盘。TCP 类型验证端口可达，HTTP 类型验证服务端点可达。

---

## 7. 前端页面清单（对应四个功能）

| 路由 | 页面 | 用到的接口 |
|---|---|---|
| `/ingest-console/upload` | 上传文件（拖拽 + 分片信息 + 上传记录） | §4 `POST /upload`、`GET /documents` |
| `/ingest-console/documents` | 文档列表 → 点进详情 | §4 `GET /documents`、`DELETE` |
| `/ingest-console/documents/:docId` | **解析结果 vs 二次切片对比** | §4 `GET /documents/{id}`、`POST .../run` |
| `/ingest-console/config` | **全部控制开关**（搜索/分组/三态值/保存/重置） | §2 |
| `/ingest-console/components` | **组件接入**（8 个组件、逐字段、测试连通） | §3 |
| `/ingest-console/services` | 服务状态与启停、看日志 | §1、§5 |
| `/ingest/outputs` | **解析结果与向量输出目标** | §6 |

`GET /health` 用于顶部状态条（四个服务的存活指示灯）。
