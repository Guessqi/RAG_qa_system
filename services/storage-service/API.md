# storage-service 契约说明

本服务替代原主服务（`reemoon-ai-sys`）的**图片上传 / 回滚删除**两个内部接口，
把"存到哪"变成配置项：`STORAGE_BACKEND = local | minio | oss`。

它现在是一个**通用对象存储服务**，两条上传路径共用同一个后端、同一套鉴权与去重语义：

| `purpose`（可选字段） | 键模板 | 谁在用 |
|---|---|---|
| 不传 / `image`（默认） | `STORAGE_KEY_TEMPLATE` → `images/{document_id}/{sha256}{suffix}` | **解析器**（契约逐字兼容，见 §1） |
| `document` | `STORAGE_DOCUMENT_KEY_TEMPLATE` → `documents/{document_id}/{sha256}{suffix}` | **控制台**（普通文档上传，见 §1.6） |

另外新增了一个**下载**接口（§2b）：按对象键把原始字节**流式**读回，控制台用它把
源文件读回去跑流水线。删除仍是 §2 那个 JSON 接口。

**契约以解析服务的源码为准**（`services/parse-service/` 是逐字复制且**零改动**的那份），
目标是"解析器一个字都不用改"：

* 请求/响应解读、回滚语义：
  [`app/core/img_service/image_uploader.py`](../parse-service/app/core/img_service/image_uploader.py)
* 配置变量的语义与默认值：
  [`app/core/utils/config/storage_config.py`](../parse-service/app/core/utils/config/storage_config.py)

自检里有一组**源码级契约守卫**（`tests/selfcheck.py` 第 8a 组）：直接读上面那份源码，
逐条断言我们依赖的字段/头/调用形态确实存在 —— 保证这里列的字段不是我们发明的。

---

## 1. 上传：`POST /v1/internal/images/upload`

### 1.1 客户端怎么发（`_post_image_upload`，L155-169）

| 项 | 值 | 源码位置 |
|---|---|---|
| 方法/体 | `POST`，`multipart/form-data` | L155-168 |
| 请求头 | `X-Internal-Token: <token>`，**仅当** `IMAGE_STORAGE_AUTH_ENABLED=true` | L241-243 |
| 文件字段 | `file` → `(filename, data, mime_type)` | L158-160 |
| 普通字段 | `document_id` / `source_type` / `source_ref` / `sha256` | L161-166 |
| 可选字段 | `purpose`（`image` 默认 / `document`）、`page`、`bbox`（后两个只回显） | 本服务扩展 |
| 超时 | `IMAGE_STORAGE_TIMEOUT`（默认 30s） | L167 |
| 重试 | `IMAGE_STORAGE_MAX_ATTEMPTS`（默认 3），退避 `RETRY_BACKOFF` | L246-266 |

`sha256` 是**客户端本地算好的**（L239 `hashlib.sha256(data).hexdigest()`）。我们会校验：
声明值与实际内容不一致 → `400 sha256_mismatch`（防止传输损坏被当成新对象写进去）。

字段顺序不作要求（`file` 在前在后都能解析）。**不接受 chunked 传输编码**（返回 `411`，
`requests` 发字节时带 `Content-Length`，不受影响）。

### 1.2 我们返回什么 → 客户端怎么读（`upload_image` L267-344）

我们固定返回 HTTP 200 + 下面这个信封（`code/msg/data` 是**权威形态**）：

```json
{
  "code": "0000",
  "msg": "success",
  "data": {
    "bucket": "local",
    "path": "images/<document_id>/<sha256>.png",
    "object_name": "images/<document_id>/<sha256>.png",
    "sha256": "…64位hex…",
    "size": 12345,
    "mime_type": "image/png",
    "object_created": true,
    "object_existed": false,
    "storage_backend": "local",
    "etag": "…",
    "url": ""
  },
  "image_upload_status": "success",
  "image_minio_bucket": "local",
  "image_minio_path": "images/<document_id>/<sha256>.png",
  "image_upload_error": null,
  "object_created": true,
  "object_existed": false,
  "storage_backend": "local",
  "url": ""
}
```

逐字段对照（左＝客户端读法，右＝我们的保证）：

| 客户端读法 | 源码位置 | 我们给的值 | 缺了会怎样 |
|---|---|---|---|
| `payload["code"] == "0000"` | L295 | 成功恒为 `"0000"` | 非 0000 → 客户端记 `api_failed:<msg>` |
| `payload["data"]` 必须是 dict | L302 | 成功时是 dict | 否则 `invalid_data_shape` |
| `data["bucket"]` | L315 | **逻辑桶名**：local→`"local"`，minio/oss→真实桶名 | 缺失 → `invalid_data_fields:missing_bucket_or_path` |
| `data["path"]` 或 `data["object_name"]` | L316 | 同一个**相对对象键**（两者都给） | 同上 |
| `data["sha256"]` | L328 | 本次内容的 sha256 | 缺了用客户端本地的值 |
| `data["size"]` | L329 | 字节数 | 缺了用客户端本地的值 |
| `data["mime_type"]` | L330 | 小写 mime | 缺了用客户端本地的值 |
| `data["object_created"]` | L335-336 | 本次**是否新建** | 缺了 → 客户端按"未知"处理，**不回滚**（宁可留垃圾也不误删） |
| `data["object_existed"]` | L337-338 | 写入前是否已存在 | 同上（仅登记） |

**回滚语义（关键）**：`rollback_uploaded_image`（L516-550）只在
`image_upload_status == "success"` **且** `image_object_created is True` 时才删。
所以**去重命中必须报 `object_created=false`** —— 否则会把别的文档正在用的对象删掉。
我们就是这样做的（见 §3 去重）。

`page` / `bbox`（L339-342）是客户端**本地**补进 metadata 的，上传请求里本来没有这两个字段。
只有当调用方额外把它们放进表单时，我们才原样回显（不伪造默认值）。

### 1.5b `purpose`：第二条键模板（通用对象存储）

上传请求体可以多带一个**可选**字段 `purpose`：

| `purpose` | 键模板 | 键长什么样 | 谁在用 |
|---|---|---|---|
| **不传** / `""` / `image` | `STORAGE_KEY_TEMPLATE` | `images/<document_id>/<sha256><后缀>` | **解析器**（老路径） |
| `document` | `STORAGE_DOCUMENT_KEY_TEMPLATE` | `documents/<document_id>/<sha256><后缀>` | 控制台（普通文档） |

约束与保证：

* **不传 `purpose` 时，键、响应形状、去重判定、状态码与加该字段之前逐字节等价** ——
  响应里**不会**多出 `purpose` 键（自检第 9 组逐字段断言了这件事，连 `data` 的键集合
  都比对）。这是"不破坏解析器那条路"的硬保证。
* 只有**显式传了**（且非空白）才回显 `purpose`：顶层和 `data` 里各一份。
* 取值**大小写不敏感**（`DOCUMENT` 也认）；其它取值 → `400 invalid_purpose`，
  报错里列出可选值（不给默认值兜底，避免"写错了前缀还不知道"）。
* 两条模板共用同一套安全校验（`keys.py`）：`document_id` 里的 `..` / 绝对路径一样被拒。

两个模板的默认值：

```
STORAGE_KEY_TEMPLATE=images/{document_id}/{sha256}{suffix}          # purpose 缺省/image
STORAGE_DOCUMENT_KEY_TEMPLATE=documents/{document_id}/{sha256}{suffix}  # purpose=document
```

### 1.6 扁平镜像字段（`image_*`）为什么也在

`_PUBLIC_IMAGE_UPLOAD_KEYS`（L58-65）是**元素 metadata 的键名**：
`image_upload_status` / `image_minio_bucket` / `image_minio_path` / `image_upload_error`。
解析器是在本地组装这些键的（L324-338），并不从我们的响应里读它们；但为了让"任何按
扁平键读取的消费方"（脚本、控制台、后续新消费者）拿到同一份值，我们在响应里**镜像**
了这几个键：

| 镜像键 | 取值 |
|---|---|
| `image_upload_status` | `success` / `failed`（见 §1.5；`disabled` 是纯客户端态，不经过网络） |
| `image_minio_bucket` | 同 `data.bucket` |
| `image_minio_path` | 同 `data.path` |
| `image_upload_error` | 成功为 `null`，失败为可读原因 |

### 1.4 `image_upload_status` 取值域

| 取值 | 出现在哪 |
|---|---|
| `success` | 上传成功 |
| `failed` | 任何失败（客户端 `_failed_upload_result`；我们所有非 0000 响应） |
| `disabled` | `IMAGE_STORAGE_ENABLED=false` 时的正常跳过 —— **纯客户端态**，不会打网络 |

本服务只产出 `success` / `failed`。

### 1.5 失败面：HTTP 状态 vs 业务 `code`

解析器的重试判定是 `retry.is_retryable_http`（`retry.py:71-82`）：
**4xx 不重试（429 除外），5xx/429 重试**；而 `_post_image_upload` 先
`response.raise_for_status()`（L169）再读 JSON，所以：

* **非 2xx** → 不读业务码，直接当请求异常处理（4xx 立刻硬失败，5xx 重试后硬失败）
* **2xx + `code != "0000"`** → 记一条 `api_failed:<msg>` 失败（不重试）

我们按下表映射：

| HTTP | `code` | 场景 | 客户端行为 |
|---|---|---|---|
| 200 | `0000` | 成功（含去重命中） | 用 `data` 里的 bucket/path |
| 400 | `missing_document_id` | 缺 `document_id` | 不重试，硬失败 |
| 400 | `empty_image_payload` | `file` 空/缺失 | 不重试 |
| 400 | `invalid_multipart` | 不是合法 multipart | 不重试 |
| 400 | `invalid_object_key` | `document_id` 非法（空/`..`/绝对路径） | 不重试 |
| 400 | `invalid_sha256` / `sha256_mismatch` | 声明摘要非法/不一致 | 不重试 |
| 401 | `401` | `X-Internal-Token` 缺失或不匹配 | **不重试**，冒泡 `ImageUploadError`（配置错了要响亮失败） |
| 413 | `image_too_large` | 超过 `STORAGE_MAX_UPLOAD_BYTES` | 不重试 |
| 500 | `storage_write_failed` | 后端写入失败（S3/OSS 5xx、本地 IO） | **重试**（3 次后硬失败） |
| 500 | `storage_internal_error` | 兜底未预期异常 | 重试 |
| 503 | `storage_config_error` | 后端配置缺失（点名环境变量） | 重试（3 次后硬失败） |

> **为什么鉴权失败是 401 而不是"200 + 业务错误体"**：源码里 401/403 属于 4xx，
> `is_retryable_http` 判为不可重试 → `call_with_retry` 立刻抛出 →
> `upload_image` 包成 `ImageUploadError`（硬失败）。若返回 200+非 0000，反而会被
> 降级成 metadata 里的一条失败记录（非严格模式下"静默"）。所以 401 才是与源码
> 期望一致的形态。响应体仍然是 JSON 业务错误体（便于看日志定位）。

---

## 2. 回滚删除：`POST /v1/internal/images/delete`

### 2.1 请求（`_post_image_delete` L379-402）

```http
POST /v1/internal/images/delete
X-Internal-Token: <token>
Content-Type: application/json

{"document_id": "…", "bucket": "local", "object_name": "images/…/….png",
 "source_type": "pdf_figure", "source_ref": "page-3-fig-2"}
```

* `bucket` / `object_name` 就是上传响应里的 `image_minio_bucket` / `image_minio_path`
  （`rollback_uploaded_image` L535-536）。
* 我们额外接受 `path` 作为 `object_name` 的别名（容错）。
* 重试：`IMAGE_STORAGE_DELETE_MAX_ATTEMPTS`（默认 3），且
  `_is_retryable_delete_exception` **对所有失败都重试**（L51-53）。

### 2.2 响应（`_decode_delete_response` L405-428）

客户端只认两件事：`response.raise_for_status()`（2xx）与 `payload["code"] == "0000"`。

```json
{"code": "0000", "msg": "success",
 "data": {"bucket": "local", "object_name": "images/…/….png", "path": "images/…/….png",
          "deleted": true, "existed": true, "storage_backend": "local",
          "document_id": "…", "source_type": "…", "source_ref": "…"},
 "object_existed": true, "object_created": false}
```

| HTTP | `code` | 场景 |
|---|---|---|
| 200 | `0000` | 删除完成，**包括"对象本来就不存在"**（幂等：`deleted=false, existed=false`） |
| 400 | `missing_document_id` / `missing_object_name` / `invalid_object_name` | 字段缺失/键非法 |
| 400 | `invalid_json` | 请求体不是 JSON 对象 |
| 401 | `401` | 令牌不匹配 |
| 409 | `bucket_mismatch` | 请求的 bucket ≠ 当前后端逻辑桶名（**见下**） |
| 500 | `storage_delete_failed` | 后端删除失败 |
| 503 | `storage_config_error` | 后端配置缺失 |

**幂等**：客户端对删除的**所有**失败都会重试（L51-53），把"对象已经没了"报成失败只会
让回滚反复重试并最终抛 `ImageDeleteError`，掩盖真正的问题。所以对象不存在 = 成功。

**`bucket_mismatch` 是刻意的**：如果上传时是 `local`（桶名 `local`）、回滚时
`STORAGE_BACKEND` 已切成 `minio`，请求里的 `bucket=local` 与当前逻辑桶名不一致 ——
拿错的桶去删可能删掉**别的对象**。宁可响亮失败，也不猜。

---

## 2b. 下载：`GET /v1/internal/objects/download`

解析器的契约里**没有**下载（它只上传图片）。这是本服务为"通用对象存储"新增的能力：
控制台要把源文件读回去跑流水线（`read_source`），运维也常常想直接取回一个对象。

### 2b.1 请求

```http
GET /v1/internal/objects/download?bucket=local&key=documents%2Fdoc-1%2F%3Csha256%3E.md
X-Internal-Token: <token>
```

| 查询参数 | 必填 | 说明 |
|---|---|---|
| `key` | 是 | 对象键（相对键，就是上传响应里的 `path`）。别名：`object_name`、`path` |
| `bucket` | 否 | 传了就必须等于当前后端的**逻辑桶名**，否则 `409` |

请求头与上传/删除同一套：`X-Internal-Token`（`STORAGE_AUTH_ENABLED=true` 时校验）。

### 2b.2 响应（成功）

**原始字节**，不是 JSON：

| 响应头 | 值 |
|---|---|
| `Content-Type` | 存对象时的 mime（本地后端按文件后缀推） |
| `Content-Length` | 对象字节数；**后端没给长度时改用 `Transfer-Encoding: chunked`**（自己组帧），绝不为了算长度把对象读进内存 |
| `X-Object-Bucket` / `X-Object-Key` / `X-Storage-Backend` | 回显实际读到的对象坐标（调用方不必解析 URL 就能核对） |
| `ETag` | 后端有给才带 |

**是流式的**：本地后端按 64 KB 分片读文件；minio/oss 后端把 `GET` 的响应流保持打开、
边读边写。所以 20 MB 级的对象不会在服务端占一份完整内存。

### 2b.3 失败面

| HTTP | `code` | 场景 |
|---|---|---|
| 400 | `missing_object_name` | 既没传 `key` 也没传别名 |
| 400 | `invalid_object_name` | 键非法（`../`、绝对路径） |
| 401 | `401` | 令牌缺失或不匹配 |
| **404** | `not_found` | **对象确实不存在**（JSON 错误体，不是空响应） |
| 405 | `method_not_allowed` | 用 POST 打这个路由（只接受 GET） |
| 409 | `bucket_mismatch` | `bucket` ≠ 当前后端逻辑桶名 |
| 500 | `storage_read_failed` / `storage_internal_error` | 后端读取失败 |
| 503 | `storage_config_error` | 后端配置缺失 |

**404 是这里新增的语义**：上传从来不需要区分"对象不存在"，删除把"不存在"当成功（幂等），
只有下载必须区分 —— 所以 `StorageObjectNotFound` 是独立异常类型，不会被兜底成 500。

---

## 3. 环境变量

主名统一 `STORAGE_*`；带 `别名` 的那几个沿用解析服务既有的名字，**别名只在主名未设置
（或为空白）时生效** —— 这样"只配一边"也能跑通。

| 变量 | 默认 | 说明 |
|---|---|---|
| `STORAGE_BACKEND` | `local` | `local` / `minio` / `oss` |
| `STORAGE_HOST` | `0.0.0.0` | 监听地址 |
| `STORAGE_PORT` | `10020` | 监听端口 |
| `STORAGE_UPLOAD_PATH` | `/v1/internal/images/upload` | 上传路由 |
| `STORAGE_DELETE_PATH` | `/v1/internal/images/delete` | 删除路由 |
| `STORAGE_DOWNLOAD_PATH` | `/v1/internal/objects/download` | **下载**路由（§2b） |
| `STORAGE_AUTH_ENABLED` | `true` | 别名 `INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED` |
| `STORAGE_INTERNAL_TOKEN` | 同解析服务的硬编码默认值 | 别名 `INTERNAL_IMAGE_UPLOAD_TOKEN`；**生产必须轮换且两边一致** |
| `STORAGE_DEDUP` | `true` | 同键同内容是否复用（决定 `object_created`） |
| `STORAGE_KEY_TEMPLATE` | `images/{document_id}/{sha256}{suffix}` | **`purpose` 缺省 / `image`** 的键模板（解析器那条路，**不要改形态**） |
| `STORAGE_DOCUMENT_KEY_TEMPLATE` | `documents/{document_id}/{sha256}{suffix}` | **`purpose=document`** 的键模板（控制台上传的文档） |
| `STORAGE_MAX_UPLOAD_BYTES` | `20971520`（20 MB） | 别名 `IMAGE_STORAGE_MAX_BYTES` |
| `STORAGE_BACKEND_TIMEOUT_S` | `30` | 别名 `IMAGE_STORAGE_TIMEOUT` |
| `STORAGE_LOCAL_ROOT` | `<服务根>/.storage` | 本地后端落盘根目录 |
| `STORAGE_LOCAL_URL_PREFIX` | 空 | 本地后端的可访问 URL 前缀（空则不生成 url） |
| `STORAGE_MINIO_ENDPOINT` | 空 | 可带 scheme：`127.0.0.1:9000` / `https://s3.example.com`（也支持带基础路径） |
| `STORAGE_MINIO_ACCESS_KEY` / `_SECRET_KEY` | 空 | S3 凭证 |
| `STORAGE_MINIO_BUCKET` | `images` | S3 桶名（响应里的逻辑桶名就是它） |
| `STORAGE_MINIO_SECURE` | `false` | 无 scheme 时的默认协议 |
| `STORAGE_MINIO_REGION` | `us-east-1` | SigV4 作用域里的 region |
| `STORAGE_MINIO_PATH_STYLE` | `true` | path-style / virtual-host |
| `STORAGE_MINIO_PREFIX` | 空 | 键前缀 |
| `STORAGE_OSS_ENDPOINT` | 空 | 如 `oss-cn-hangzhou.aliyuncs.com`（bucket 进子域） |
| `STORAGE_OSS_ACCESS_KEY_ID` / `_ACCESS_KEY_SECRET` | 空 | OSS 凭证 |
| `STORAGE_OSS_BUCKET` | 空 | OSS 桶名 |
| `STORAGE_OSS_PREFIX` | 空 | 键前缀 |
| `STORAGE_OSS_SECURE` | `true` | 无 scheme 时的默认协议 |
| `STORAGE_OSS_S3_COMPATIBLE` | `false` | `true` = 端点兼容 S3，复用 minio 的 SigV4 实现 |
| `STORAGE_OSS_REGION` | `us-east-1` | **仅** S3 兼容模式用 |
| `STORAGE_OSS_PATH_STYLE` | `true` | **仅** S3 兼容模式用 |

键模板占位符：`{document_id}` `{sha256}` `{sha256_2}` `{sha256_8}` `{suffix}` `{ext}`
`{filename}` `{stem}` `{source_type}` `{yyyy}` `{mm}` `{dd}`。
**两个模板**（`STORAGE_KEY_TEMPLATE` 与 `STORAGE_DOCUMENT_KEY_TEMPLATE`）共用这套占位符；
未知占位符 / 绝对路径 / 含 `..` 的模板在**启动自检期**就报错，且报错会点名**是哪一个**模板。

配置错误一律给**可读**报错（点名变量），不是 `KeyError`：

```
STORAGE_BACKEND=minio 缺少必填配置：STORAGE_MINIO_ENDPOINT、STORAGE_MINIO_ACCESS_KEY、STORAGE_MINIO_SECRET_KEY。
请设置对应环境变量后重启（或改用 STORAGE_BACKEND=local）
```

---

## 4. 三个后端的一致性保证

| 维度 | local | minio（S3 SigV4） | oss（原生签名） |
|---|---|---|---|
| 请求签名 | — | `AWS4-HMAC-SHA256`（stdlib `hmac` 自签） | `OSS <ak>:<base64(hmac-sha1)>`（stdlib 自签） |
| 写对象 | 同目录临时文件 + `os.replace`（原子） | `PUT`（去重时带 `If-None-Match: *` 并发保护） | `PUT` + `Content-MD5`（去重时带 `x-oss-forbid-overwrite`） |
| 存在性判断 | `os.stat` | `HEAD` | `HEAD` |
| 去重精度 | **精确**：比对已存在文件的 sha256 | ETag(=内容 MD5) + 大小；分片 ETag 退化为只比大小 | 同 minio |
| 删除 | `unlink` + 清理空目录 | `DELETE`（404 = 已不存在，仍算成功） | `DELETE`（同左） |
| 逻辑桶名 | `local` | 真实桶名 | 真实桶名 |
| 响应 `path` | **相对键**（不是绝对路径） | 相对键 | 相对键 |

* **不自动建桶**：桶不存在时给 `NoSuchBucket` + 提示（`mc mb`），避免服务偷偷改基础设施。
* **禁用环境代理**：内网 MinIO/OSS 走代理会静默失败，所以 HTTP 层显式 `ProxyHandler({})`。
* **去重命中**（同键且同内容）→ 响 `object_existed=true, object_created=false`，不重写对象。
  自定义模板若把 `{sha256}` 去掉，可能出现"同键不同内容"：此时**覆盖写**并如实报
  `object_created=true, object_existed=true`（回滚会删掉这一版；默认模板不会有这种情况）。

---

## 5. 怎么跑

```powershell
cd services\storage-service
$env:PYTHONPATH="$PWD\..\..\packages\ingest_contracts\src;$PWD"
$env:PYTHONIOENCODING='utf-8'

python -m app.server --check    # 只做配置自检（0=可以启动，2=配置有问题）
                                # 会打印三条路由 + 两个键模板 + 后端自描述
python -m app.server            # 默认 :10020，后端 local
python -m tests.selfcheck       # 离线自检（362 项，含真 socket multipart 往返、下载端点）
python -m tests.e2e_storage --subprocess   # 真子进程起服务 + urllib 真实上传/删除
```

解析器侧（**零改动**，只改环境变量）：

```
IMAGE_STORAGE_ENABLED=true
IMAGE_STORAGE_API_URL=http://127.0.0.1:10020/v1/internal/images/upload
IMAGE_STORAGE_DELETE_API_URL=http://127.0.0.1:10020/v1/internal/images/delete
INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED=true
INTERNAL_IMAGE_UPLOAD_TOKEN=<与本服务 STORAGE_INTERNAL_TOKEN 相同的值>
```

切后端只改环境变量，**解析器与数据库形态都不变**：

```powershell
# MinIO
$env:STORAGE_BACKEND='minio'
$env:STORAGE_MINIO_ENDPOINT='127.0.0.1:9000'
$env:STORAGE_MINIO_ACCESS_KEY='minioadmin'; $env:STORAGE_MINIO_SECRET_KEY='minioadmin'
$env:STORAGE_MINIO_BUCKET='images'; $env:STORAGE_MINIO_PATH_STYLE='true'

# 阿里云 OSS（原生签名）
$env:STORAGE_BACKEND='oss'
$env:STORAGE_OSS_ENDPOINT='oss-cn-hangzhou.aliyuncs.com'
$env:STORAGE_OSS_ACCESS_KEY_ID='…'; $env:STORAGE_OSS_ACCESS_KEY_SECRET='…'
$env:STORAGE_OSS_BUCKET='mybucket'; $env:STORAGE_OSS_PREFIX='ingest'
```

其它路由：`GET /health`（配置 + 后端可用性，**不回显密钥**）、`GET /`（极简说明页）、
`GET <上传/删除路由>` → `405`（控制台组件探活会打 GET，任何 HTTP 响应都算可达）、
`POST <下载路由>` → `405`。

---

## 6. 已知取舍与未验证项

**取舍**

1. **鉴权失败用 401**：理由见 §1.5（与源码的重试判定一致，硬失败而非静默降级）。
2. **`STORAGE_INTERNAL_TOKEN` 默认值复刻了解析服务源码里的硬编码默认值**：否则"两边都不配
   token"的开箱场景根本连不上（解析服务零改动，它发的就是这个值）。**生产必须轮换**。
3. **`page` / `bbox` 只回显不伪造**：上传请求里没有它们，客户端是本地补进 metadata 的。
4. **不自动建桶**、**禁止 chunked**、**禁用环境代理**：都是为了"错就响亮地错"。
5. **`bucket_mismatch` 409**：宁可让回滚失败，也不拿错的桶名去删。
6. **本地后端把逻辑桶名固定为 `local`**：让数据库里 `image_minio_bucket` 的形态在三种后端下
   一致（切后端不需要洗数据）。

**未验证**（本机做不到，如实登记）

1. **真实 MinIO / 真实 OSS 未连过**：沙箱装不了 `minio`/`oss2`/`boto3`，也没有可达的内网
   端点。已做的替代验证：SigV4 用 **AWS 官方测试套件 `get-vanilla` 向量**做已知答案比对
   （签名逐位相同）；OSS 签名用**独立实现**（照官方 StringToSign 公式重写）复算；
   请求头/URL/Host 组装有断言。**真实服务的端到端仍需在有 MinIO/OSS 的环境跑一次。**
2. **S3 分片上传（ETag 带 `-N`）**：只做了"退化为比大小"的保守处理，未实测。
3. **`If-None-Match: *` 在少数兼容网关上的行为**：不认（501）时会自动退化成普通 PUT 重试，
   这条降级路径没有真实网关可验。
4. **HTTPS / TLS / IPv6 端点**：只有解析与 URL 组装有单测，没有真连接。
5. **大文件（20 MB 级）性能与内存**：上传体是**整体读进内存**的（multipart 解析 + sha256），
   与解析服务"本地预检查 20 MB 再上传"的口径一致；未做流式落盘。
