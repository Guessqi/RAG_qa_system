# parse-service 来源与本项目对它的处理

## 来源

| 项 | 值 |
|---|---|
| 源目录 | `D:\Code\reemoon-ai-develop\unstructured_parser` |
| 复制时间 | 见本目录文件时间戳（复制自 2026-09 的仓库快照） |
| 复制方式 | 逐字复制，**未修改任何文件** |
| 排除项 | `.venv/`（1.39 GB，44k 文件）、`__pycache__/`（复制后已清理） |
| 包含项 | `app/`（176 文件）、`config/table_column_groups.yaml`、`wheels/`（离线 wheel）、`run.py`、`Dockerfile`、`pyproject.toml`、`uv.lock`、`readme.md`、`.python-version`、`.gitignore` |

### 保真性验证（已执行）

对 `app/`、`config/`、`wheels/` 与 7 个顶层文件逐个做 SHA-256 比对（排除 `__pycache__`）：

```
=== 复制保真性比对结果 ===
逐字节一致: 92
内容不同  : 0
缺失      : 0
结论: 解析服务为逐字复制，零改动 ✅
```

复现命令：

```powershell
$src='D:\Code\reemoon-ai-develop\unstructured_parser'
$dst='D:\Work\dshwork\reemoon-ingest-microservices\services\parse-service'
# 对 $src 下每个（非 __pycache__）文件与 $dst 同名文件比对 Get-FileHash -Algorithm SHA256
```

### ⚠️ 源仓库是活的：上述结论只对复制那一刻成立

上面那次比对是在**复制当时（12:16）**做的。本次会话进行期间，源仓库被人继续修改，
因此 `services/parse-service/` 相对源仓库**已经落后**。用
`scripts/check_source_snapshot.py` 可以随时量化：

```
双方共有并逐字节一致 : 86
双方共有但内容不同   : 5      ← 源已被改
源里**新增**（我们没有）: 1    ← chunking/table_header.py
```

| 相对路径 | 快照时间 | 源时间 |
|---|---|---|
| `app/core/excel_service/excel_service.py` | 10-12 10:21:27 | 10-14 14:45:38 |
| `app/core/img_service/image_recognizer.py` | 10-12 10:21:27 | 10-14 14:12:41 |
| `app/core/md_service/normalizer.py` | 10-13 17:22:33 | 10-14 14:43:32 |
| `app/core/md_service/service.py` | 10-13 17:22:33 | 10-14 14:43:49 |
| `app/core/utils/config.py` | 10-13 18:38:28 | 10-14 14:18:57 |
| `app/core/chunking/table_header.py` | —（不存在） | 10-14 14:43:17（**新增**） |

处置二选一：

1. **重新同步**：把源的最新版本再复制过来（会失去"我们这份没动过"的可追溯性，
   但换来与线上一致）；
2. **钉住快照**：把差分对照类测试的基准钉在当前快照上，源漂移只作告警不作失败。

> 注意 `reemoon-ai-sys` 侧同样在漂移：`app/constants/ingest_metadata.py`（14:13）、
> `app/ai/ingest/ingest_file.py`（14:17）都被改过，这正是 filter-service 的 G 组
> 与 chunk-service 的"参考实现对照"变红的原因（不是我们移植错了）。


## 为什么零改动

你的决议是「复用现有代码，不做其他处理，**特别是保留解析里的切片能力**」。
因此本服务**保持原样**，包括：

* `app/core/chunking/`（`chunk_items`、`ChunkOptions`、列分组、行分批、表头重复、上下文注入）
* `app/core/unstructured_parser.py` 的格式分发与 `_apply_chunking` 调用
* `mark_pre_chunked_chunks` / `_apply_ppt_chunking` 的 `pre_chunked` 标记逻辑

## 端口

沿用其原生 **9998**（`run.py:10` 与 `Dockerfile` 均为 9998）。
契约包 `ingest_contracts.transport.DEFAULT_PORTS[StageName.PARSE]` 已对齐为 9998，
因此**不需要改动这里任何一行**就能被编排器发现。

## 启动

它有自己的依赖（`unstructured[docx,md,pdf,xlsx]`、`pdfplumber`、`python-pptx`、
`pypdfium2`、`openpyxl` 等，`requires-python>=3.14.4`），与其余三个服务**分开安装**：

```powershell
cd services\parse-service
uv sync            # 或用它自带的 wheels/ 离线装
uv run python run.py     # 监听 0.0.0.0:9998
```

## 外部依赖（运行期需要，本服务不自带）

* **OCR**：远程 PP-StructureV3，`POST http://10.1.85.122:8001/ocr_structure`
  （multipart 字段名必须是 `file`）
* **VLM**：Ollama `qwen3-vl:2b`，`POST {OLLAMA_URI}/api/chat`
* **图片落盘**：回传主服务的内部接口
  `POST http://127.0.0.1:9999/v1/internal/images/upload`（头 `X-Internal-Token`）
* **LibreOffice**：`.doc` → `.docx` 转换（容器内已装）

> ⚠️ 安全提示（移植时发现）：`app/core/utils/config.py:85-88` 有**硬编码的
> `INTERNAL_IMAGE_UPLOAD_TOKEN` 默认值**，OCR/VLM 的内网地址也硬编码
> （`config.py:171,235`）。这些**不在本次拆分范围内**，但上线前应改为环境变量注入。

## 契约对齐

它的 `POST /api/v1/extractor` 响应形如：

```json
{"status": "success", "filename": "...", "file_type": "pdf",
 "elements_count": 12,
 "elements": [{"doc_id": null, "element_id": "0", "parent_id": null,
               "type": "NarrativeText", "content_type": "text",
               "text": "...", "metadata": {}}],
 "warnings": []}
```

共享契约的 `ParseResult` 用 `extra="allow"` 容纳 `elements_count` 等额外键，
`Element` 用 `extra="allow"` 容纳解析器未来新增的字段 —— 因此**无需改动本服务**即可互通。

`warnings[].stage ∈ {ocr, vlm, upload, figure}` 被视为**必需失败**，
编排器默认会让整单失败（对齐原 `file_parser.py:392-403` 的语义）。
