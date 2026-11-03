# reemoon 摄入链路微服务化

模型接入：前端“模型设置”独立管理 OCR、嵌入模型和视觉模型，支持本地服务地址或
API Key（OpenAI 兼容）两种方式；详见 [模型接入说明](docs/05-模型接入.md)。

前端控制台采用免登录模式：访问根地址进入 `/ingest/upload`，旧 `/login` 链接也会
重定向到上传页。菜单从本地路由生成，不请求模板的登录、用户信息或权限路由接口。

## 统一启动后端（Windows PowerShell）

在 `E:\cdxcode\unstructured_parse` 执行：

```powershell
# 首次准备共享环境（Python >=3.11）
uv sync --all-packages --extra http
# 解析服务独立环境（其 pyproject 要求 Python >=3.14.4）
Push-Location services\parse-service
uv sync
Pop-Location

# 查看计划：不创建进程、不安装依赖、不创建日志
python run.py --dry-run
# 启动全部七个后端服务
python run.py
```

脚本默认使用根目录 `.venv` 和解析服务自己的 `.venv`，不使用执行脚本的
Python 来运行业务服务；也可通过 `--python` / `--parse-python` 指定解释器。
支持 `--services storage console` 仅启动指定服务。

启动器读取根目录 `.env`（存在时），也可用 `--env-file` 指定文件；已有进程
环境变量优先。支持简单 `KEY=value`、引号和行尾注释，不支持变量插值或多行值。
请根据 `.env.example` 配好 OCR、VLM、Ollama 和存储令牌；这些外部组件及前端
不会由本脚本启动。修改端口时还需同步修改调用方 URL 和控制台对应配置。

启动器先检查解释器和端口，再依次启动服务并等待 TCP 监听（不代表外部模型
或完整业务链路已就绪）。日志保存在 `.console/logs/backend/<服务名>.log`。
按 `Ctrl+C` 统一关闭本次启动的后端；启动失败或任一进程退出也会清理其余进程。
为避免重载子进程残留，解析服务通过 Uvicorn 启动，不启用 `reload`。

把现有单体 `reemoon-ai-develop` 里的**解析 → 过滤 → 二次切片 → 向量化**四段能力
拆成四个可独立部署的服务，再用一个编排器串起来。

> **本目录是新增产物。** 参考源码 `D:\Code\reemoon-ai-develop` 全程**只读**，未做任何修改。

---

## 1. 四个服务

| 服务 | 职责 | 端口 | 来源 |
|---|---|---|---|
| **parse-service** | 文件 → 元素。格式分发、OCR/VLM、页眉页脚过滤、**以及它自己的切片** | `9998` | **逐字复制**自 `unstructured_parser`（零改动） |
| **filter-service** | 元素 → 清洗后的元素。文本清洗、截断、表格硬校验、元数据白名单 | `10002` | 移植自 `reemoon-ai-sys` 的 `text_cleaner.py` + `ingest_metadata.py` + `ingest_file.py` 相关函数 |
| **chunk-service** | 元素 → 最终切片。**二次切片**（SentenceSplitter / TableRowSplitter 分支）+ `chunk_id`/`milvus_id` | `10003` | 移植自 `ingest_file.py` 的分支决策树 + `chunk_identity.py` + `table_splitter.py` |
| **embed-service** | 切片 → 向量 + 待写入载荷。**只算不落库** | `10004` | 移植自 `ingest_file.py` 的 embedding 与 `_document_to_dict` |

**编排器**（orchestrator，端口 `10000`）把四步串起来，支持 HTTP 与 MQ 两种传输。

### 关键设计决定（来自你的选择）

1. **解析服务保留内部切片能力**——不做剥离。因此解析服务的产物已经是"解析侧最终切片"，
   带有 `pre_chunked` / `chunking_owner` 标记的格式（MD、PPT）会被下游跳过二次切片，
   其余格式（PDF/DOCX/XLSX/图片）仍走 chunk-service 的二次切片——**与原单体行为一致**。
2. **向量化不落库**——`embed-service` 只产出 `vectors` 与 `payloads`（可直接写入 Milvus 的行载荷），
   写库与事务由调用方决定。
3. **传输层抽象**——同一套编排逻辑跑在 `HTTPTransport` / `MqTransport` / `HybridTransport` 上，
   由 `INGEST_TRANSPORT=http|hybrid|mq` 切换。其中 **`hybrid`（解析走 HTTP、其余走 MQ）
   是当前唯一可用的 MQ 形态**：解析服务是逐字复制来的既有服务，只认 multipart 上传，
   没有 `source_uri` 取件能力。详见 [`docs/01-架构设计.md`](docs/01-架构设计.md#3-编排器与传输层)。

---

## 2. 链路

```
                    ┌──────────────────────────────────────────┐
   文件 / 元素 ───► │        orchestrator  (:10000)            │
                    │  解析 → 过滤 → 二次切片 → 向量化          │
                    └───┬────────┬─────────┬──────────┬────────┘
                        │        │         │          │
              HTTP/MQ   │        │         │          │
                        ▼        ▼         ▼          ▼
                 parse-service filter  chunk-service embed-service
                    (:9998)    (:10002)  (:10003)     (:10004)
                        │        │         │          │
                 元素(含解析侧切片) 清洗后元素 最终切片   向量+载荷(不落库)
```

详细设计见 [`docs/01-架构设计.md`](docs/01-架构设计.md)，
接口与数据模型见 [`docs/02-接口契约.md`](docs/02-接口契约.md)，
与原实现的逐条差异见 [`docs/03-迁移与差异说明.md`](docs/03-迁移与差异说明.md)，
已执行的验证与真实输出见 [`docs/04-验证记录.md`](docs/04-验证记录.md)。

---

## 3. 目录结构

```
reemoon-ingest-microservices/
├─ README.md
├─ .env.example
├─ pyproject.toml                     # uv workspace 根
├─ docs/
│  ├─ 01-架构设计.md
│  ├─ 02-接口契约.md
│  ├─ 03-迁移与差异说明.md
│  └─ 04-验证记录.md
├─ packages/
│  └─ ingest_contracts/               # 四服务共享的 pydantic 契约 + 传输端口
│     └─ src/ingest_contracts/
│        ├─ elements.py               # Element / collection 映射
│        ├─ stages.py                 # Parse/Filter/Chunk/Embed 的请求与响应
│        ├─ transport.py              # StageName / Transport 协议 / MQ 信封
│        └─ pipeline.py               # IngestOptions / IngestResult
├─ services/
│  ├─ parse-service/                  # 逐字复制，未改动
│  │  └─ PROVENANCE.md                # 来源、排除项、为何零改动
│  ├─ filter-service/
│  ├─ chunk-service/
│  ├─ embed-service/
│  └─ orchestrator/
└─ scripts/
   └─ verify_all.ps1                  # 一键跑全部离线自检
```

---

## 4. 快速开始

### 4.1 离线自检（不需要装任何东西、不连任何外部服务）

用本机 conda python 即可（它自带 pydantic / httpx / numpy / yaml）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\verify_all.ps1
```

等价的手工命令（`PYTHONPATH` 必须带上契约包与目标服务根目录）：

```powershell
$env:PYTHONIOENCODING='utf-8'
$root='D:\Work\dshwork\reemoon-ingest-microservices'
$env:PYTHONPATH="$root\packages\ingest_contracts\src;$root\services\orchestrator"
Set-Location "$root\services\orchestrator"
& 'D:\CompilePackage\conda\python.exe' -m tests.selfcheck
```

> 注意：**不要把 python 的输出用管道接给 `Select-Object`**，本机执行沙箱会拒绝这种
> 管道捕获并报 `Access is denied`。直接让程序打印到 stdout 即可。

### 4.1b 真机冒烟（真实 socket，不需要装依赖）

用 stdlib 起四个阶段的桩服务（端口由 OS 分配），再用**真实 HTTP** 把编排器跑通：

```powershell
$root='D:\Work\dshwork\reemoon-ingest-microservices'
$env:PYTHONIOENCODING='utf-8'
$env:PYTHONPATH="$root\packages\ingest_contracts\src;$root\services\orchestrator"
Set-Location $root
& 'D:\CompilePackage\conda\python.exe' scripts\dev_stub_services.py --smoke
```

它会打印每个阶段的耗时、调用次数与断言结果。同一个脚本也可以只起服务供手工联调：

```powershell
& 'D:\CompilePackage\conda\python.exe' scripts\dev_stub_services.py --serve
# parse 9998 / filter 10002 / chunk 10003 / embed 10004
```

`scripts\verify_all.ps1` 会一并跑契约自检、四个服务自检与这次真机冒烟。

### 4.1c 全链路对拍（四个**真实服务**，一键起停）

比上面那层更强：解析桩 → **真实 filter-service** → **真实 chunk-service** →
**真实 embed-service**，每个阶段一个独立进程、独立 `PYTHONPATH`，全程真实 HTTP。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_e2e.ps1
```

它会自动起停四个服务进程、等就绪、跑 `scripts/e2e_pipeline.py`，失败时打印各服务日志。
只用解析阶段是桩（真实解析服务需要 Python ≥3.14 + `unstructured` 全家桶 + 远程 OCR/VLM）。

也可以手工起（各一个终端）：

```powershell
$env:PYTHONPATH="$contracts";                 python scripts\serve_stage.py --stage parse-stub --port 18998
$env:PYTHONPATH="$contracts;$filterService";  python scripts\serve_stage.py --stage filter     --port 18002
$env:PYTHONPATH="$contracts;$chunkService";   python scripts\serve_stage.py --stage chunk      --port 18003
$env:PYTHONPATH="$contracts;$embedService";   $env:INGEST_EMBED_BACKEND='stub'
                                              python scripts\serve_stage.py --stage embed      --port 18004
```

`scripts/serve_stage.py` 只做 HTTP 编解码，业务逻辑一律调用各服务**真实的**
`run_filter` / `run_chunk` / `run_embed`（所以这层验证是有意义的，不是桩对桩）。

### 4.2 真实启动（需要装依赖）

每个服务是独立的 Python 项目。用 uv workspace 一次装齐：

```powershell
uv sync --all-packages --extra http
```

然后逐个起（每个一个终端）：

```powershell
uv run --package ingest-orchestrator    uvicorn app.main:app --port 10000   # 编排器
uv run --package ingest-filter-service  uvicorn app.main:app --port 10002
uv run --package ingest-chunk-service   uvicorn app.main:app --port 10003
uv run --package ingest-embed-service   uvicorn app.main:app --port 10004
# 解析服务：进入自己的目录用它的既有方式启动（端口 9998）
cd services\parse-service; uv run python run.py
```

### 4.3 调一次

```powershell
curl.exe -X POST http://127.0.0.1:10000/v1/ingest `
  -F "file=@切片测试样例.txt" `
  -F "document_id=doc-demo-1" `
  -F "business_domain_code=domain-a" `
  -F "kb_code=kb-1" `
  -F "level=2"
```

---

## 5. 与现有单体的关系

| 原单体位置 | 新归属 |
|---|---|
| `unstructured_parser/`（整服务） | `services/parse-service/`（逐字复制） |
| `reemoon-ai-sys/app/ai/ingest/file_parser.py::_parse_by_external_api` | 编排器的 `HTTPTransport` 解析阶段 |
| `reemoon-ai-sys/app/ai/ingest/text_cleaner.py` | `services/filter-service` |
| `reemoon-ai-sys/app/constants/ingest_metadata.py` | `services/filter-service` |
| `reemoon-ai-sys/app/ai/ingest/ingest_file.py::_build_text_code_nodes / _build_table_nodes / _process_single_collection` | `services/chunk-service` |
| `reemoon-ai-sys/app/ai/ingest/chunk_identity.py` | `services/chunk-service` |
| `reemoon-ai-sys/app/ai/ingest/table_splitter.py` | `services/chunk-service` |
| `reemoon-ai-sys/app/ai/ingest/ingest_file.py::get_embedding_model / _document_to_dict` | `services/embed-service` |
| `reemoon-ai-sys/app/services/document_service.py::ingest_from_local_file`（编排） | `services/orchestrator/app/pipeline.py` |
| Milvus 写入 / MySQL 落库 / 孤儿清理 / 补偿回滚 | **不在本次范围**（编排器只产出待写入载荷） |

---

## 6. 当前状态

| 模块 | 状态 | 验证 |
|---|---|---|
| `packages/ingest_contracts` | ✅ 完成 | 18/18 |
| `services/parse-service` | ✅ 完成（逐字复制，零改动） | 92 文件 SHA-256 逐字节一致 |
| `services/filter-service` | ✅ 完成 | 156/156（含与源仓库的 AST 差分对照 + 截断默认关闭的专项断言） |
| `services/chunk-service` | ✅ 完成 | 33/33（降级路径）、37/37（有 llama-index-core）+ identity 差分 17/17 + 独立行为校验 29/29 |
| `services/embed-service` | ✅ 完成（v0.3.0） | 42/42 |
| `services/orchestrator` | ✅ 完成（http / hybrid / mq 三种传输） | 59/59 |
| **全链路对拍（四个真实服务）** | ✅ 打通 | **22/22** |
| 文档 + 校验工具 | ✅ 4 份文档 + 8 个脚本 | `.env.example` 变量名校验 8/8 |

### 验证层次（由弱到强）

```powershell
# 1) 语法编译 + 契约 + 四个服务自检 + identity 差分 + 行为交叉校验
#    + 环境变量校验 + 假逻辑桩冒烟（不需要起服务）→ 10 项检查，结尾 ALL PASS
powershell -ExecutionPolicy Bypass -File scripts\verify_all.ps1

# 2) 全链路对拍：四个**真实服务**各自一个进程，走真实 HTTP → 22 项断言
powershell -ExecutionPolicy Bypass -File scripts\run_e2e.ps1

# 3) 切片保真度：真实 filter + 真实 chunk，把 chunk 拼回去与原文逐字符比对
#    （**不做向量化**）→ 35 文档 / 23 万字符，清洗后基线 100% 覆盖、零丢失零臆造
powershell -ExecutionPolicy Bypass -File scripts\run_fidelity.ps1

# 4) 长文档压力测试：超长输入会不会被截断/被拒 → 5 个超长用例 + 服务内存
powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1

# 5) 极端规模扫描（10 MB 级）：时间/内存拐点 → 12 个规模点 + 每点服务内存
powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1 -ScaleMb 10
```

已执行的验证与真实输出见 [`docs/04-验证记录.md`](docs/04-验证记录.md)。

### 全链路对拍抓到的五个问题（四个已修 + 一个为设计取舍）

微服务化最容易犯的错是"接口字段不足以表达原实现的语义"，信息在服务边界上静默丢失。
这一层验证连抓到四处，外加一个口径统一：

| # | 问题 | 后果 | 状态 |
|---|---|---|---|
| 1 | 解析端点写成了 `/v1/parse`（真实是 `/api/v1/extractor`） | 解析阶段 404 | ✅ 已修 |
| 2 | `ParseResult.document_id` 必填，但解析服务响应里没有它 | `chunk_id` 全错（它依赖 `document_id`） | ✅ 已修 |
| 3 | `Chunk` 缺 `kb_code`/`level`/`source`/`doc_id` 等顶层字段 | 载荷里 `level` 恒 1、`kb_code` 恒空 | ✅ 已修 |
| 4 | 非 table 的 `dense_text` 少了 metadata 前缀 | 同一 chunk 新旧链路**向量不同**，灰度对拍全线不一致 | ✅ 已修 |
| 5 | **切片口径不统一**：解析侧只给 md/ppt 打了 `pre_chunked`，其余格式被二次切片 | 单元素文档（`.txt`）被序号闸门**整篇拒收**；ASCII 文本被**静默截断** | ✅ **已统一**，见 §7.6 |

其中 #1 #3 #5 是**在全链路对拍与保真度校验里现形**的 —— 四个服务各自的单元自检当时全绿。
详见 [`docs/03-迁移与差异说明.md`](docs/03-迁移与差异说明.md) 第 4.6–4.11 节。

### 另外发现一条继承自原实现的高危边缘

**中文 513~600 字的块会让整篇文档入库失败**：解析侧按**字符**封顶 600，
而主服务 `SentenceSplitter` 的预算按 **token** 限 512（中文约 1 字符 = 1 token）。
超预算的块被切开后，两个节点继承同一个 `element_id` → 触发
「解析侧全局序号重复」硬闸门 → 整篇失败，且**重试无解**。

这不是本次拆分引入的（原实现是同一份代码），本次做的是把它**变成可观测、可测**。
机理、实测换算与三种可选修法见 [`docs/04-验证记录.md`](docs/04-验证记录.md) 第 7.5 节。

**已在真实文档上复现**：切片保真度校验（`scripts\run_fidelity.ps1`）在 35 个文档里
命中 **5 个**被拒绝 —— 2 个 `.txt` + 3 个 `.mmd`，它们都只产出 1 个元素：

```
ChunkError: [ingest] 解析侧全局序号重复，拒绝写入 Milvus/MySQL: duplicates=[0]
```

而且这 5 个文档在退到 `legacy` 模式后，切片内容的清洗后覆盖率都是 **100.00%**
—— 说明**切片内容本身没问题，是序号契约把它们挡在门外**。

> 代码走查（未运行原单体）：原单体里 `.txt` 走本地 `parse_txt`，返回的
> `ParsedElement` metadata 里没有 `element_id`，而 `chunk_index_mode` 对非 md
> 一律是 `parser_element_id`（`document_service.py:1793-1798`），
> 所以原单体可能更早就以「切片缺少合法的解析侧 element_id」拒绝掉 `.txt`。
> 这一点**我无法运行原单体确认**。

---

## 7. 已知差距与边界

### 7.1 本次范围外（按你的选择，不是缺陷）

- **写库侧未实现**：向量化只产出 `payloads`（可直接写入 Milvus 的行载荷），
  Milvus upsert/flush、MySQL `document_chunks` 写入、孤儿清理、快照回滚都留在调用方。
- **密级口径未在服务内重算**：`effective_level = max(兜底, 文档, KB, 领域)`
  （原 `document_service.resolve_document_levels`）目前只作为 `level` 参数透传，
  未在服务内实现为共享能力。

### 7.2 环境限制（已验证的替代方案）

| 项 | 限制 | 现状 |
|---|---|---|
| 四个服务的 **fastapi 路由**未经 uvicorn 启动 | 本机装不上 fastapi | 用 `scripts/serve_stage.py`（stdlib HTTP 壳）调用**真实 domain 实现**，因此 HTTP 层之外的一切都被真实验证过；`/health`、`/v1/<stage>` 的路由注册也有断言（filter-service 的 F 组用注入的假 fastapi 验证过） |
| **真实 Ollama / Milvus / Redis** 不可达 | 内网服务 | embed 用 `DeterministicStubBackend`（离线桩，**禁止生产**）；MQ 用 `InMemoryBroker`；`RedisStreamBroker` 只做过静态审查 |
| **真实解析服务** | 需 Python ≥3.14 + `unstructured` 全家桶 + 远程 OCR/VLM | 对拍用**逐字段同构**的解析桩 |

### 7.3 需要部署时注意的

- **`llama-index-core` 是 chunk-service 的生产必需依赖**。没有它就走降级 splitter，
  而降级实现的 token 近似会**低估**真 token 数（实测 真 560 vs 近似 480），
  方向上偏向"侥幸通过"，不是安全的保守。装法见
  [`services/chunk-service/README.md`](services/chunk-service/README.md) 的
  「如何跑逐字节等价的 splitter」。
- **`parse-service` 的 MQ 取件**：它只认 multipart 上传，没有 `source_uri` 能力，
  所以 `INGEST_TRANSPORT=mq` 下解析阶段会**显式报错**。当前用
  `INGEST_TRANSPORT=hybrid`（解析走 HTTP、其余走 MQ）绕过，这是可用的生产形态。
- **`filter-service` 的默认值与单体不逐字节等价**：需要按
  [`docs/03-迁移与差异说明.md`](docs/03-迁移与差异说明.md) 第 4.5 节显式配置
  （尤其是 `INGEST_FILTER_SKIP_CLEAN_CONTENT_TYPES=code,table`）。
  **`.env.example` 里的默认值已按"链路整体与单体一致"调好，不要改回去**。
- **`INTERNAL_IMAGE_UPLOAD_TOKEN` 在解析服务源码里有硬编码默认值**
  （`app/core/utils/config.py:85-88`，服务零改动故未修）—— 上线前应改为环境变量注入并轮换。

### 7.4 长文档会不会被截断？—— 已实测

**会，而且只对 ASCII 密集的文本。** 链路上有两个单位不一致的上限：
`SentenceSplitter(chunk_size=512)` 是 **token**，`TextTruncator` 的 1200 是 **字符**
（默认 `fail_on_truncate=False`，静默截断）。

| 用例 | 结果 |
|---|---|
| 多元素 **136 KB `.md`**（291 元素，生产口径） | ✅ 100% 覆盖、零丢失，切片 45–626 字符 |
| 真实 **416 / 441 KB ASCII 日志** | ⚠️ 单元素 → 生产口径被拒；legacy 下覆盖 100%（有 1 块被截断但损失 ≤ overlap，净丢失 0） |
| 合成 **200,000 字中文** 单元素 | ✅ 0 块命中 1200、覆盖 100% |
| 合成 **200,000 字符 ASCII** 单元素 | ❌ **154 个切片全部长度恰好 1200**，覆盖 92.47%，**净丢失 12,619 字符（6.3%）**；实测单块被砍 211–509 字符（`1709 → 1200`） |

**所以：**

* **长文档本身不是问题** —— 只要走解析侧预切片（≤600 字符/元素，即 pdf/docx/md/xlsx
  的真实形态），多元素长文档完全正常。
* **危险组合是"单元素 + ASCII 密集"** —— 例如 `.txt` 日志。若按长段落整块切分，
  每个切片被砍可接近 **30%~40%**。
* 被砍掉的尾巴**如果不超过 `chunk_overlap` 窗口，净内容不会丢**（下一块会重新包含它），
  所以"有截断"与"有净丢失"是两件事 —— 实测里真实日志是前者，合成 ASCII 是后者。

一键复现：`powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1`
详细数据见 [`docs/04-验证记录.md`](docs/04-验证记录.md) 第 6.10 节。

### 7.4b 极端规模（10 MB 级）：拐点在哪？—— 已实测

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1 -ScaleMb 10
```

**① 时间：生产形态没有拐点。**

| 形态 | 10 MB 总耗时 | 增长指数（0.5→10 MB） |
|---|---|---|
| 多元素 `.md`（16,667 元素，真实生产形态） | **4.6 s**（真 splitter）/ 5.0 s（降级） | **0.86–1.16，全程线性** |
| 单元素（`.txt` 形态） | 16.0 s（真）/ 15.1 s（降级） | 真实现线性；**降级实现在 4→8 MB 有台阶（指数 1.67 / 2.01，两次复现）** |

那条台阶只出现在**降级 fallback splitter** 上，真 `llama-index` 是 0.97。根因未确证。

**② 内存：真正的"拐点"不在规模上，在实现上。**

| 指标 | 降级 fallback | **真 llama-index** |
|---|---|---|
| 用过分词器后的**常驻基线** | ~40–56 MB | **~178–207 MB** |
| 10 MB 单元素文档**峰值工作集** | 192 MB | **331 MB** |
| 10 MB 多元素文档当前工作集 | 55–71 MB | 199–213 MB |

常驻基线分解（实测）：裸 CPython 18.9 MB → `import llama_index.core` **116 MB** →
构造 splitter（tiktoken 词表）**156 MB** → 首次 split_text **167 MB**。

⇒ **装 `llama-index-core` 的 chunk-service 每个副本要多约 140 MB 常驻**，这是部署时
最该按副本数乘的基数。而且 Python 不把峰值还给系统，**峰值由"见过的最大单个请求"决定并长期保留**。

**③ 截断在真实现下更严重**：10 MB 单元素 → 6,214 块**全部**长度恰好 1200，净丢失 **21.6%**
（降级：7,280 块全命中，净丢 10.8%）。因为真实现装得更满（每块 ~1609 字符 vs ~1374），
被 1200 砍掉的比例更大 —— **这反过来印证了根源就是 token/字符单位不一致**。
理论上限约 40%（若每块装到接近 `512 token ≈ 2048` 字符）。

**④ 10 MB 级没有崩溃/超时/OOM**（失败点 0）。

### 7.5 继承自原实现的已知风险（未修改行为）

1. **中文 513~600 字的块会让整篇文档入库失败**（见上一节）；三种可选修法在
   [`docs/04-验证记录.md`](docs/04-验证记录.md) 第 7.5 节。
2. 正常 chunk 之间**零 overlap**（`overlap_all=False`）。
3. `table_markdown` 在解析侧生成后又被 pop，最终 metadata 里没有它。
4. 表头超 300 字符时库主动放弃重复表头，续块丢列名且只告警。
5. `CHUNKING_NEW_AFTER_N_CHARS=900` 被硬上限 600 静默夹掉。
6. table **旧链路**的 `dense_text` 是整表 `table_text`，与单体的"分片 HTML 的 EMBED 渲染"不等价
   （已登记为已知不等价；新链路默认开启且已证明逐字节等价）。

完整清单（含源文件:行号）见
[`docs/04-验证记录.md`](docs/04-验证记录.md) 与
[`docs/03-迁移与差异说明.md`](docs/03-迁移与差异说明.md) 第 3 节。

### 7.6 ★ 统一切片口径：所有格式只切一次

**所有格式的第一次切片统一由解析侧的 chunking 完成，下游不再二次切片。**

解析服务的 `parse()` 每个分支（pdf / 图片 / doc / docx / ppt / md / txt / xlsx / else）
最后都落到 `_apply_chunking`，所以它返回的**每个元素都已经是 ≤600 字符的最终切片**；
但它只在 **md / ppt** 两个出口打了 `pre_chunked` 标记，导致其余格式被再切一遍。

编排器现在在解析边界统一补齐标记（`INGEST_UNIFY_PARSER_CHUNKING=true`，默认开），
**并带一道契约守卫**（`INGEST_PARSER_CHUNK_MAX_CHARS=600`）：
若某个元素超过 600 字符（说明解析侧其实没切片，例如 `CHUNKING_ENABLED=false`），
直接抛 `ParserChunkContractError` **响亮失败**，而不是让它被下游静默截到 1200。

**实测效果（同一套 35 文档 / 24 万字符）：**

| 指标 | 旧口径（两次切片） | 新口径（统一） |
|---|---|---|
| 被硬闸门拒绝的文档 | **5** | **0** ✅ |
| 清洗后基线覆盖率 | 99.06% | **100.00%**（差异 0） ✅ |
| 命中 1200 的截断块 | 5 | **0** ✅ |

复现对比：

```powershell
scripts\run_fidelity.ps1              # 统一口径（默认）→ PASS
scripts\run_fidelity.ps1 -NoUnify     # 旧口径，重现 5 个拒收 + 截断
```

这**有意偏离单体行为**：单体对 `.txt` 不切片却用 `parser_element_id` 口径入库，
且对所有格式都做两次切片 —— 统一后切片语义收敛为**唯一一次、由解析侧的语义切片器完成**。
详见 [`docs/03-迁移与差异说明.md`](docs/03-迁移与差异说明.md) 第 4.11 节。

### 7.7 ⚠️ 源仓库是活的：快照会随时间漂移

`services/parse-service/` 是 **12:16 那一刻**对 `unstructured_parser` 的逐字复制
（当时验证过 92 个文件 SHA-256 全一致）。但源仓库在本次会话期间**又被人改了**
（14:12–14:45，共 10 个文件）。用 `scripts/check_source_snapshot.py` 量化：

```
双方共有并逐字节一致 : 86
双方共有但内容不同   : 5      ← excel_service / image_recognizer / md_service×2 / config
源里新增（我们没有） : 1      ← app/core/chunking/table_header.py
```

**这会让"差分对照"类测试变红** —— filter-service 的 G 组（3 项）与 chunk-service 的
"参考实现对照"（1 项）现在失败，原因是源仓库多了
`content_type_downgrade_reason`、`table_format` 等字段、`LIGHT_METADATA_FIELDS` 从
123 项变 125 项。**这不是移植写错了，而是基准动了** —— 差分测试正是在按设计工作。

处置二选一：**①重新同步**快照（与线上一致，但失去"我们这份没动过"的可追溯性）；
**②钉住基准**（把对照基准固定在当前快照上，漂移只告警）。详见
[`services/parse-service/PROVENANCE.md`](services/parse-service/PROVENANCE.md)。

### 7.8 ★ 已做的优化（按官方文档校准 + 实测驱动）

| # | 优化 | 依据 | 效果（实测） |
|---|---|---|---|
| 1 | **chunk-service 不再加载 llama_index**（惰性导入） | 统一切片口径后默认路径不需要 splitter | 常驻 **−142 MB**（10 MB 文档峰值 328 → 186 MB；250 KB 后 200 → 41.6 MB） |
| 2 | **契约守卫改为按元素类型限额** | unstructured 官方文档 + 真实分块器实测 | 修掉一个会让**每篇文档都失败**的 bug（见下） |

**优化 2 的来龙去脉（值得记一笔）**：上一轮我加的守卫"一刀切 600"，实测发现解析侧
**合法**输出就会超过它：

```
现状参数下：227 个块，均值 623 / 中位 662 / **最大 801**
  ← _attach_context 把前后邻居叠进正式 text（CONTEXT_NEIGHBOR_CHARS=100 × 2 = +200）
表格（table_column_group_failed=True）：7 个块，**6 个超过 600**，最大 1552
  ← 宽表自适应兜底窗口 CHUNKING_TABLE_MAX_CHARACTERS=2000
```

⇒ 阈值改为实测推导：**text/code 1000**（>801 留余量，<下游 1200 截断线）、
**table 2400**（2000 + 200 叠加 + 余量）。

复现测量：

```powershell
$env:PYTHONPATH='D:\Code\reemoon-ai-develop\unstructured_parser'
$env:NUMBA_DISABLE_JIT='1'      # 绕过 numba 在 PYTHONPATH 场景下的 cache locator 报错
& 'D:\Code\reemoon-ai-develop\unstructured_parser\.venv\Scripts\python.exe' `
    scripts\measure_parser_chunking_params.py
```

### 7.9 一个被实测否定的优化（诚实记录）

按 unstructured 官方文档，`new_after_n_chars`（软上限）应 **<** `max_characters`（硬上限），
而我们配的是反的（900 > 600，被 `from_config` 静默夹成 600）。直觉上该改，但**实测不支持**：

| 参数组 | 块数 | "源元素被切开"次数 |
|---|---|---|
| 现状（600 / 600） | 227 | 25 |
| 官方建议比例（600 / 400） | **272（+20%）** | **25（不变）** |
| 对照：放大硬上限（900 / 600） | 186（−18%） | **8（−68%）** |

在本项目语料上，把软上限调小只增加块数、**不减少任何文本切开**（段落元素普遍小于软上限，
块是从整元素组装的）。真正有效的是**放大硬上限**，但那是产品决策（块更大 = 上下文更全、
检索更粗）且会突破下游 600 的假设 → **本次不改，只登记证据**。
详见 [`docs/04-验证记录.md`](docs/04-验证记录.md) §6.14.3。

---

## 8. 可视化控制台（console-service + console-ui）

链路之外的两个组件，用来**看得见、改得动**：

```
services/console-service/     Python 标准库 HTTP 后端（端口 10010），契约见 API.md
console-ui/                   SoybeanAdmin 2.1.0 前端（Vue3 + Vite7 + NaiveUI）
```

### 四个功能

| # | 功能 | 实现要点 |
|---|---|---|
| 1 | **上传文件** | `POST /upload` **两种请求体都收**：multipart/form-data（与解析器同一样式）+ 原始字节流 + `X-File-Name`（现有前端用的那条）；统一落到"本地副本 + storage-service（`purpose=document`）" |
| 2 | **查看解析结果 + 二次切片** | 左右对比解析元素与切片结果；每个 chunk 带 `origin.resplit` 判定它是否被**二次切片**，点一侧联动高亮另一侧 |
| 3 | **全部控制开关** | 后端**从各服务源码自动抽取**（402 个 / 45 组），注释即说明；三态值 default/override/effective；写入 `.console/overrides.env` 并提示需重启哪个服务 |
| 4 | **组件接入** | redis / mysql / mq / 注册中心 / 模型 / VLM / OCR / 图片存储，**真实连通性探测**（不是只 ping 端口） |

### ★ 统一上传样式（控制台 ↔ 解析器 ↔ storage-service）

原来控制台与解析器的上传是**两套**：控制台发原始字节流、自己写 `.console/uploads/`，
解析器发 multipart 走 storage-service。现在两者统一到**同一个对象存储服务**上：

| | 请求体 | 鉴权 | 落到哪 |
|---|---|---|---|
| **解析器**（零改动） | `multipart/form-data`（`file` + `document_id`/`source_type`/`source_ref`/`sha256`） | `X-Internal-Token` | storage-service，**不传** `purpose` → `images/{document_id}/{sha256}{suffix}` |
| **控制台**（新） | `multipart/form-data`（`file` + 可选 `document_id`/`kb_code`/`business_domain_code`/`source_type`） | 默认不校验；`CONSOLE_REQUIRE_INTERNAL_TOKEN=true` 时要求 `X-Internal-Token` | 本地副本 `.console/uploads/<doc_id>/` **+** storage-service，`purpose=document` → `documents/{document_id}/{sha256}{suffix}` |

几条刻意的取舍：

* **不传 `purpose` 时行为逐字节等价**（键、响应形状、去重、状态码都不变）——
  解析器那条路一个字都不用改，自检里连 `data` 的键集合都比对过。
* **控制台仍在本机留一份副本**：storage-service 是可选依赖，它没起的时候控制台必须
  还能跑流水线（降级 + `warnings`），不能让一个存储服务拖死整条链路。
* **`read_source` 先本地、后 storage**：本地最快；storage 是"本地被清了 / 换了机器"
  时的兜底（新增的 `GET /v1/internal/objects/download`，**流式**返回，不整块进内存）。
* **删文档顺带删 storage 对象**（幂等，"已不存在"算成功）。
* **对外信封 `{ok, document}` 不变**，只新增 `document.storage` 与 `warnings` ——
  前端不需要为这次改动做任何修改（见 [`services/console-service/API.md`](services/console-service/API.md) §4）。

还有一个顺手修掉的坑：`parse_mode=emulate` 遇到**非文本格式**（`.pdf`/`.docx`/图片……）时，
`run.warnings` 里会明确说"emulate 只是按 UTF-8 解码、结果是乱码、要看真实结果请用
`parse_mode=real`"，**但照跑不拦**——"看一眼乱码长什么样"也是有用的排障手段。

### 第 4 项的探测是真探

| 组件 | 探测方式 |
|---|---|
| redis / mq | RESP `PING` → `PONG`，再 `INFO server` 取版本；mq 额外查 Stream 键 |
| mysql | 读服务端**初始握手包**，解出版本号与协议版本 |
| 注册中心 | 按 kind 打各自健康端点（nacos `/nacos/v1/console/health/readiness`、consul `/v1/status/leader`、eureka `/eureka/apps`） |
| 模型 / VLM | Ollama `GET /api/tags` 拉模型列表，并校验配置的模型**是否真的存在** |
| OCR / 图片存储 | HTTP 探活；**任何 HTTP 响应（含 4xx/405）都算可达**，否则会把"服务在跑但没有 GET 路由"误报成不可用 |

### 第 3 项为什么是"读源码"而不是手写清单

解析服务一个文件就有 **297** 个配置项，手写必然与代码漂移。后端改成解析各服务的
`_get_bool/_get_int/_env*/_env_value/os.getenv` 调用，**变量名/类型/默认值/说明/分组全部来自代码**，
加一个新开关不用改控制台。已覆盖三种代码形态（模块级常量、dataclass/pydantic + `from_env`、
`payload[...]` 赋值），并会把 `legacy_name="旧名"` 这类**兼容旧变量名**单独列出来。

### 怎么跑

```powershell
# 后端
cd services\console-service
$env:PYTHONPATH="$PWD\..\..\packages\ingest_contracts\src;$PWD"
& 'D:\CompilePackage\conda\python.exe' -m app.server      # http://127.0.0.1:10010

# 前端
cd ..\..\console-ui
pnpm install ; pnpm run dev                               # http://localhost:9527
pnpm run build                                            # -> dist/
```

一键真机验证（会自己起控制台、起 filter/chunk、上传、跑流水线、切开关、测组件、收尾清理）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_console_e2e.ps1
```

### 验证结果

| 套件 | 结果 |
|---|---|
| `services/console-service/tests/selfcheck.py`（离线） | **102 / 102** |
| `scripts/run_console_e2e.ps1`（真机端到端） | **55 / 55** |
| `console-ui` 构建 | `vite build --mode prod` **成功**，`dist/` 198 文件 / 14.7 MB |

端到端里最有代表性的一条：**旧口径（粗切 4000 字符且不打 `pre_chunked`）下，
17 个解析元素被切成 96 块，其中 95 块被正确标记为「二次切片」**
（note：`该解析元素被切成 6 个 chunk`）—— 这正是历史上 `.txt` 那种"整篇一个元素"
被下游切开、多块继承同一 `element_id` 从而撞硬闸门的那个形态。

### 两个环境坑（都已实测定位，写在 `console-ui/CONSOLE.md`）

1. **受限沙箱下 `pnpm install` 会以 1 退出，但包已装好** —— 失败的是两个 postinstall
   脚本的 `spawn EPERM`（`@parcel/watcher` / `typeit`），`vite build` 不需要它们。
2. **`vite build` 必须在放宽权限的会话/普通终端里跑** —— esbuild 的 JS API 把子进程
   stdio 写死成 `['pipe','pipe','inherit']`，而沙箱禁止创建命名管道（`esbuild.exe --version`
   本身正常）。实测提权后一次通过。

---

## 9. 可插拔存储服务（services/storage-service，端口 10020）

**一个通用对象存储服务**：既替代主服务的图片上传 / 回滚删除接口，也承担控制台的文档
上传与读回。让存储后端变成配置项（`STORAGE_BACKEND = local | minio | oss`），
**解析器与数据库形态都不变**：local 后端的逻辑桶名是 `local`、`image_minio_path` 是
**相对对象键**，所以切后端不需要改解析器、也不需要洗数据。

| 能力 | 路由 | 谁在用 |
|---|---|---|
| 上传（`purpose` 可选） | `POST /v1/internal/images/upload` | 解析器（**不传 purpose** → `images/…`）/ 控制台（`purpose=document` → `documents/…`） |
| 回滚删除 | `POST /v1/internal/images/delete` | 解析器 |
| **下载（新增）** | `GET /v1/internal/objects/download?bucket=..&key=..` | 控制台读源文件 / 运维取件；**流式**，`Content-Length` 明确，找不到 → 404 |

* **契约逐字段兼容**解析服务源码（`image_uploader.py` 的
  `_post_image_upload` / `upload_image` / `_post_image_delete` / `_decode_delete_response`、
  `object_created` 的回滚语义），完整对照表见
  [`services/storage-service/API.md`](services/storage-service/API.md)。
  自检里有一组**源码级契约守卫**：直接读那份源码，断言我们依赖的字段/头确实存在。
* **`purpose` 缺省时逐字节等价**：键模板、响应形状（连 `data` 的键集合）、去重判定、
  状态码全部与加该字段之前一致 —— "不破坏解析器那条路"是硬保证，不是口头承诺。
* **零第三方依赖**：HTTP 用标准库 `http.server`；multipart 自己按 boundary 解析
  （**不 import `cgi`** —— 3.13 已移除）；minio 后端用 stdlib `hmac` **自签 AWS SigV4**；
  oss 后端自签 `OSS <ak>:<base64(hmac-sha1)>`；pydantic 是可选增强。
* **自签的正确性有已知答案测试**：SigV4 用 **AWS 官方测试套件 `get-vanilla` 向量**
  比对签名（逐位相同），OSS 签名用**独立实现**照官方公式复算。
* 鉴权失败按源码期望返回 **401**（4xx → 解析器不重试、立刻硬失败），
  去重命中返回 `object_existed=true, object_created=false`（回滚不会误删别人的对象）。

```powershell
cd services\storage-service
$env:PYTHONPATH="$PWD\..\..\packages\ingest_contracts\src;$PWD"
python -m app.server --check     # 配置自检（缺参数时点名环境变量，退出码 2；打印三条路由+两个键模板）
python -m app.server             # 默认 :10020，后端 local
python -m tests.selfcheck        # 离线自检 362 项（含真 socket multipart 往返 + 下载端点 + purpose）
python -m tests.e2e_storage --subprocess   # 真子进程起服务 + urllib 真实上传/删除
```

解析器侧**只改环境变量**（服务本身零改动）：

```
IMAGE_STORAGE_API_URL=http://127.0.0.1:10020/v1/internal/images/upload
IMAGE_STORAGE_DELETE_API_URL=http://127.0.0.1:10020/v1/internal/images/delete
INTERNAL_IMAGE_UPLOAD_TOKEN=<与本服务 STORAGE_INTERNAL_TOKEN 相同的值>
```

控制台侧（**同样只改环境变量**，见 `.env.example` 的「可视化控制台」一节）：

```
CONSOLE_STORAGE_ENABLED=true
CONSOLE_STORAGE_URL=http://127.0.0.1:10020
CONSOLE_STORAGE_TOKEN=<同上>            # 别名 STORAGE_INTERNAL_TOKEN / INTERNAL_IMAGE_UPLOAD_TOKEN
CONSOLE_REQUIRE_INTERNAL_TOKEN=false    # 默认关：现有前端不带令牌
```

| 套件 | 结果 |
|---|---|
| `services/storage-service/tests/selfcheck.py`（离线） | **362 / 362** |
| `tests/e2e_storage.py --subprocess`（真服务 + 真实 urllib multipart） | **32 / 32** |

未验证项（本机不可达）如实登记在 `API.md` §6：**真实 MinIO / 真实 OSS 未连过**，
只做了签名算法级的已知答案比对（下载路径在 minio/oss 两端的组装有单测，但没连过真服务）。
