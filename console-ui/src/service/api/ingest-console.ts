/**
 * 摄入链路控制台（console-service）的请求层。
 *
 * ## 为什么要另建一个 request 实例
 *
 * `@/service/request` 认的是 `{ code, msg, data }` 信封（SoybeanAdmin 的 mock 后端），
 * 而 console-service 的信封是 `{ ok, error: { code, message } }`：
 *
 * * 成功：`{ "ok": true, ... }`
 * * 失败：`{ "ok": false, "error": { "code": "not_found", "message": "文档不存在: abc" } }`
 *
 * 所以这里用 `createFlatRequest` 另建一个实例（baseURL `/console-api`，由 Vite 代理
 * 转发到 `http://127.0.0.1:10010`），对外仍然是工程统一的 `{ data, error }` 形状。
 *
 * 契约见 `services/console-service/API.md`（冻结版 v1）。
 * 类型**就近 export**，不写进全局 `src/typings/api.d.ts`。
 */
import type { AxiosResponse } from 'axios';
import type { AxiosError } from '@sa/axios';
import { createFlatRequest } from '@sa/axios';

/** 前端统一走的代理前缀，见 `vite.config.ts` 的 `server.proxy` */
export const CONSOLE_BASE_URL = '/console-api';

/** 后端基址（仅用于提示文案） */
export const CONSOLE_BACKEND = '127.0.0.1:10010';

/** 连不上后端时的统一提示 */
export const BACKEND_DOWN_MESSAGE = `控制台后端未启动（${CONSOLE_BACKEND}）`;

/** 单文件上传上限的提示（后端 `CONSOLE_MAX_UPLOAD_BYTES`，默认 64 MB） */
export const UPLOAD_LIMIT_MESSAGE = '超过上传上限（CONSOLE_MAX_UPLOAD_BYTES，默认 64 MB）';

// --------------------------------------------------------------------------- //
// 信封与错误
// --------------------------------------------------------------------------- //
export interface ConsoleErrorPayload {
  code?: string;
  message?: string;
}

/** console-service 的统一信封 */
export interface ConsoleEnvelope {
  ok?: boolean;
  error?: ConsoleErrorPayload | null;
  [key: string]: unknown;
}

/** 上传（原生 XHR）用的失败结构，尽量与 axios 的 error 长得一样 */
export interface ConsoleFailure {
  message: string;
  code?: string;
  status?: number;
}

function pickBackendMessage(payload: unknown): string | null {
  if (!payload || typeof payload !== 'object') return null;

  const { error } = payload as ConsoleEnvelope;
  if (error && typeof error === 'object' && typeof error.message === 'string' && error.message) {
    return error.message;
  }

  return null;
}

/**
 * 把任意请求错误翻译成给人看的一句话。
 *
 * 优先级：后端 `error.message` 原文 → 413 上传上限 → 500/连不上（后端未启动）→ 兜底。
 */
export function resolveConsoleErrorMessage(error: unknown): string {
  const axiosError = error as AxiosError<ConsoleEnvelope> | undefined;
  const response = axiosError?.response;

  if (response) {
    const backendMessage = pickBackendMessage(response.data);

    if (response.status === 413) {
      return backendMessage || `文件${UPLOAD_LIMIT_MESSAGE}`;
    }

    if (backendMessage) return backendMessage;

    if (response.status >= 500) {
      // Vite 代理在后端没起来时会回 500 / 空体，这种情况比"后端内部错误"更常见
      return `${BACKEND_DOWN_MESSAGE}，或后端内部错误（HTTP ${response.status}）`;
    }

    return `请求失败（HTTP ${response.status}）`;
  }

  const code = axiosError?.code;
  if (code === 'ECONNABORTED' || code === 'ETIMEDOUT') {
    return `请求超时：${BACKEND_DOWN_MESSAGE}`;
  }

  if (!axiosError || !axiosError.message || code === 'ERR_NETWORK' || code === 'ERR_BAD_RESPONSE') {
    return BACKEND_DOWN_MESSAGE;
  }

  return axiosError.message;
}

/** 页面里渲染错误文案的统一入口（兼容 axios error / ConsoleFailure / 任意值） */
export function errorText(error: unknown): string {
  if (!error) return '';
  if (typeof error === 'string') return error;

  const failure = error as ConsoleFailure;
  if (typeof failure.message === 'string' && failure.message) return failure.message;

  return '未知错误';
}

// --------------------------------------------------------------------------- //
// 请求实例
// --------------------------------------------------------------------------- //
export const consoleRequest = createFlatRequest<ConsoleEnvelope, ConsoleEnvelope, Record<string, unknown>>(
  {
    baseURL: CONSOLE_BASE_URL,
    // 组件连通性探测（8 个 × 4s）与 `/upload` 都可能偏慢，给足时间
    timeout: 120_000,
    headers: {
      'Content-Type': 'application/json'
    }
  },
  {
    transform(response: AxiosResponse<ConsoleEnvelope>) {
      return response.data;
    },
    isBackendSuccess(response) {
      const payload = response.data;
      // 有的端点是 204/空体，这里按"没写 ok:false 就算成功"处理
      return !payload || payload.ok !== false;
    },
    async onBackendFail() {
      // 交给调用方（页面）就地展示，不弹全局提示
      return null;
    },
    onError(error) {
      // 覆盖成给人看的文案，页面读 `error.message` 即可
      error.message = resolveConsoleErrorMessage(error);
    }
  }
);

// --------------------------------------------------------------------------- //
// §1 健康与总览
// --------------------------------------------------------------------------- //
export interface PipelineService {
  name: string;
  title?: string;
  kind: 'managed' | 'external' | string;
  url?: string;
  port?: number;
  alive: boolean;
  reachable_port?: boolean;
  pid?: number | null;
  health?: unknown;
  log?: string | null;
  started_at?: string | null;
  note?: string | null;
}

export interface HealthResponse extends ConsoleEnvelope {
  service: string;
  version: string;
  pipeline: PipelineService[];
}

/** `GET /health` */
export function fetchHealth() {
  return consoleRequest<HealthResponse>({ url: '/health' });
}

// --------------------------------------------------------------------------- //
// §2 配置开关
// --------------------------------------------------------------------------- //
export type ConfigKind = 'bool' | 'int' | 'float' | 'str' | 'list' | string;

export interface ConfigItem {
  name: string;
  kind: ConfigKind;
  default: unknown;
  doc?: string | null;
  choices?: string[] | null;
  min?: number | null;
  max?: number | null;
  note?: string | null;
  line?: number | null;
}

export interface ConfigGroup {
  key: string;
  title: string;
  service: string;
  service_title?: string;
  source: string;
  restart_required?: string | null;
  items: ConfigItem[];
}

export interface ConfigCatalogResponse extends ConsoleEnvelope {
  groups: ConfigGroup[];
  total?: number;
  /** API.md 里的名字 */
  uncurated?: string[];
  /** 后端实际返回的名字（`config_catalog.build_catalog`） */
  documented_not_in_code?: string[];
}

/** `GET /config/catalog` */
export function fetchConfigCatalog() {
  return consoleRequest<ConfigCatalogResponse>({ url: '/config/catalog' });
}

/** 三态值：default（源码默认）/ override（控制台写入）/ effective（实际生效） */
export interface ConfigValueTriple {
  default: unknown;
  override: unknown;
  effective: unknown;
  source: 'override' | 'env' | 'default' | string;
  /** 覆盖文件里的**原始文本**（`override` 是解析后的值）；没有覆盖时缺省 / `null` */
  override_raw?: string | null;
  /** 目录里的类型（后端按目录回填；覆盖文件里的自定义项没有） */
  kind?: ConfigKind;
  /** 归属服务（目录里的 `group.service`） */
  service?: string | null;
  /** 改了要重启哪个服务 */
  restart_required?: string | null;
}

/**
 * 覆盖文件里有、**配置目录里没有**的项 —— 也就是用户在覆盖文件里自己加的变量。
 *
 * `value` 目前与 `raw` 相同，都是字符串（后端不解析自定义项的类型）。
 */
export interface ConfigExternalValue {
  name: string;
  raw: string;
  value: string;
}

export interface ConfigValuesResponse extends ConsoleEnvelope {
  overrides_file: string;
  values: Record<string, ConfigValueTriple>;
  /** 覆盖文件里的总条数（含自定义项） */
  overrides_count?: number;
  /** 覆盖文件里有、配置目录里没有的项 */
  external?: ConfigExternalValue[];
}

/** `GET /config/values` */
export function fetchConfigValues() {
  return consoleRequest<ConfigValuesResponse>({ url: '/config/values' });
}

export interface ConfigChange {
  name: string;
  from: unknown;
  to: unknown;
}

export interface ConfigSaveResponse extends ConsoleEnvelope {
  changed: ConfigChange[];
  restart_required: string[];
  overrides_file: string;
  /** 目录里没有的变量名（`allow_unknown` 为假时不会写入） */
  unknown?: string[];
  /** 本次**新写入**且不在目录里的名字 */
  added?: string[];
  /** 本次改动过的、不在目录里的名字 → 前端提示"不确定哪个服务会读它" */
  unknown_changed?: string[];
  overrides_count?: number;
  previous_count?: number;
}

export interface SaveConfigValuesOptions {
  /**
   * `true` → 目录里没有的变量名**也照写**（「Setting」页的自定义配置项用它）。
   *
   * 缺省 / `false`：照旧进响应里的 `unknown` 且不落盘 —— 这时请求体里不带
   * `allow_unknown`，保证既有页面的请求与后端行为完全不变。
   */
  allowUnknown?: boolean;
}

/** `POST /config/values`（传 `null` 表示删除该覆盖） */
export function saveConfigValues(values: Record<string, unknown>, options: SaveConfigValuesOptions = {}) {
  return consoleRequest<ConfigSaveResponse>({
    url: '/config/values',
    method: 'post',
    data: options.allowUnknown ? { values, allow_unknown: true } : { values }
  });
}

/** `POST /config/reset`（清空全部覆盖） */
export function resetConfigValues() {
  return consoleRequest<ConfigSaveResponse>({ url: '/config/reset', method: 'post', data: {} });
}

export interface ConfigPreviewResponse extends ConsoleEnvelope {
  text: string;
}

/** `GET /config/preview`（将要写入的 `.env` 文本） */
export function fetchConfigPreview() {
  return consoleRequest<ConfigPreviewResponse>({ url: '/config/preview' });
}

export interface MetadataList {
  name: string;
  doc: string;
  items: string[];
}

export interface MetadataScalar {
  name: string;
  doc: string;
  value: unknown;
}

/** 按源码注释分组的一组字段（`groups[]`） */
export interface MetadataGroup {
  /**
   * 该组字段在源码里的上方注释；**第一组通常为空字符串**（列表顶部那些通用解析字段），
   * 前端展示时兜底成「通用解析字段」。
   */
  comment: string;
  fields: string[];
}

/** 单个字段的上限与用途标记（`field_details[]`，一行一个字段） */
export interface MetadataFieldDetail {
  name: string;
  /** 该字段的字数上限；没有显式上限时是默认上限（见 `DEFAULT_METADATA_TEXT_LIMIT`） */
  limit?: number | null;
  /** `false` 表示源码里没写上限，落到了默认上限（需要注意的那一类） */
  limit_explicit?: boolean;
  /** 必留：参与 embedding 前拼接 */
  required_for_embed?: boolean;
  /** 会喂给 LLM */
  for_llm?: boolean;
  /** 属于轻量上下文（`LIGHT_CONTEXT_FIELDS`） */
  in_light_context?: boolean;
}

export interface MetadataFieldsResponse extends ConsoleEnvelope {
  total: number;
  source: string;
  source_abs?: string;
  mtime?: string;
  /** 多行策略说明（源码 docstring + 列表上方注释），解释「为什么只留这些」 */
  policy?: string;
  /** 按源码注释分组的字段清单（通常 5 组） */
  groups?: MetadataGroup[];
  /** 每字段的上限与用途标记 */
  field_details?: MetadataFieldDetail[];
  /** 必留字段（主服务的 `EMBED_METADATA_WHITELIST`） */
  required: string[];
  /** 主服务 `LIGHT_METADATA_FIELDS` 的清单 */
  fields: string[];
  lists?: MetadataList[];
  limits?: Record<string, number>;
  scalars?: MetadataScalar[];
}

/** `GET /config/metadata-fields`（只读，主服务源码常量） */
export function fetchMetadataFields() {
  return consoleRequest<MetadataFieldsResponse>({ url: '/config/metadata-fields' });
}

// --------------------------------------------------------------------------- //
// §3 组件接入
// --------------------------------------------------------------------------- //
export interface ComponentField {
  name: string;
  label: string;
  kind: 'str' | 'int' | 'bool' | string;
  default: unknown;
  placeholder?: string;
  secret: boolean;
  doc?: string;
}

export interface ComponentTestResult {
  ok: boolean;
  elapsed_ms: number;
  detail: string;
  info: Record<string, unknown>;
  /** 只有 `last_test` 里带 */
  at?: string;
}

export interface ComponentSpec {
  key: string;
  title: string;
  doc: string;
  fields: ComponentField[];
  values: Record<string, unknown>;
  last_test?: ComponentTestResult | null;
}

export interface ComponentsResponse extends ConsoleEnvelope {
  components: ComponentSpec[];
}

/** `GET /components` */
export function fetchComponents() {
  return consoleRequest<ComponentsResponse>({ url: '/components' });
}

export interface ComponentSaveResponse extends ConsoleEnvelope {
  key: string;
  values: Record<string, unknown>;
}

/** `POST /components/{key}` */
export function saveComponentValues(key: string, values: Record<string, unknown>) {
  return consoleRequest<ComponentSaveResponse>({
    url: `/components/${encodeURIComponent(key)}`,
    method: 'post',
    data: { values }
  });
}

export interface ComponentTestResponse extends ConsoleEnvelope {
  key: string;
  result: ComponentTestResult;
}

/**
 * `POST /components/{key}/test`
 *
 * ⚠️ HTTP 200 也可能带 `result.ok === false` —— 探活失败**不是**接口错误。
 */
export function testComponent(key: string, values?: Record<string, unknown>) {
  return consoleRequest<ComponentTestResponse>({
    url: `/components/${encodeURIComponent(key)}/test`,
    method: 'post',
    data: values ? { values } : {}
  });
}

export interface ComponentTestAllResponse extends ConsoleEnvelope {
  results: Record<string, ComponentTestResult>;
}

/** `POST /components/test-all` */
export function testAllComponents() {
  return consoleRequest<ComponentTestAllResponse>({ url: '/components/test-all', method: 'post', data: {} });
}

// --------------------------------------------------------------------------- //
// §4 文件上传与文档
// --------------------------------------------------------------------------- //
export interface DocumentRunSummary {
  run_id: string;
  at: string;
  stages?: string[];
  ok: boolean;
  element_count?: number;
  chunk_count?: number;
  elapsed_ms?: number;
}

export interface DocumentMeta {
  doc_id: string;
  name: string;
  size: number;
  sha256?: string;
  suffix: string;
  uploaded_at: string;
  kb_code?: string;
  business_domain_code?: string;
  runs?: DocumentRunSummary[];
  warnings?: string[];
}

export interface DocumentsResponse extends ConsoleEnvelope {
  documents: DocumentMeta[];
}

/** `GET /documents` */
export function fetchDocuments() {
  return consoleRequest<DocumentsResponse>({ url: '/documents' });
}

export interface UploadResponse extends ConsoleEnvelope {
  document: DocumentMeta;
}

export interface DeleteDocumentResponse extends ConsoleEnvelope {
  deleted?: string;
}

/** `DELETE /documents/{doc_id}` */
export function deleteDocument(docId: string) {
  return consoleRequest<DeleteDocumentResponse>({
    url: `/documents/${encodeURIComponent(docId)}`,
    method: 'delete'
  });
}

export interface PipelineItem {
  element_id?: string;
  chunk_id?: string;
  chunk_index?: number;
  content_type?: string;
  text?: string;
  char_count?: number;
  truncated?: boolean;
  metadata?: Record<string, unknown>;
  origin?: { element_id?: string; resplit?: boolean; note?: string };
}

export interface PipelineStage {
  ok?: boolean;
  count?: number;
  elapsed_ms?: number;
  error?: string;
  mode?: string;
  elements?: PipelineItem[];
  chunks?: PipelineItem[];
  warnings?: unknown[];
  fallback_note?: string;
}

export interface PipelineRun {
  run_id: string;
  at: string;
  ok: boolean;
  elapsed_ms?: number;
  options?: RunPipelineOptions;
  stages?: Record<string, PipelineStage>;
  errors?: { stage?: string; code?: string; message?: string }[];
  warnings?: unknown[];
}

export interface DocumentDetailResponse extends ConsoleEnvelope {
  document: Omit<DocumentMeta, 'runs'>;
  run: PipelineRun | null;
}

/** `GET /documents/{doc_id}` */
export function fetchDocumentDetail(docId: string) {
  return consoleRequest<DocumentDetailResponse>({ url: `/documents/${encodeURIComponent(docId)}` });
}

export interface RunPipelineOptions {
  parse_mode?: 'real' | 'emulate';
  enable_filter?: boolean;
  enable_chunk?: boolean;
  chunk_index_mode?: string;
  unify_parser_chunking?: boolean;
  parser_chunk_max_chars?: number;
}

/** `POST /documents/{doc_id}/run` */
export function runDocumentPipeline(docId: string, options: RunPipelineOptions = {}) {
  return consoleRequest<DocumentDetailResponse>({
    url: `/documents/${encodeURIComponent(docId)}/run`,
    method: 'post',
    data: options,
    timeout: 30 * 60 * 1000
  });
}

export interface UploadFileOptions {
  /** 可选头 `X-Kb-Code` */
  kbCode?: string;
  /** 可选头 `X-Business-Domain-Code` */
  businessDomainCode?: string;
  onProgress?: (loaded: number, total: number, percent: number) => void;
}

export interface UploadFlatResult {
  data: UploadResponse | null;
  error: ConsoleFailure | null;
}

function toUploadFailure(status: number, payload: ConsoleEnvelope | null): ConsoleFailure {
  const backendMessage = pickBackendMessage(payload);
  const code = payload?.error?.code;

  if (status === 413) {
    return {
      message: backendMessage || `文件${UPLOAD_LIMIT_MESSAGE}`,
      code: code || 'too_large',
      status
    };
  }

  if (backendMessage) {
    return { message: backendMessage, code, status };
  }

  if (status >= 500) {
    return { message: `${BACKEND_DOWN_MESSAGE}，或后端内部错误（HTTP ${status}）`, status };
  }

  return { message: `上传失败（HTTP ${status}）`, status };
}

/**
 * `POST /upload` —— **原始字节流**（不是 multipart），用原生 XHR 以便拿到真实进度。
 *
 * 头：`X-File-Name`（URL 编码，必填）、`X-Kb-Code` / `X-Business-Domain-Code`（可选）。
 *
 * 返回工程统一的 `{ data, error }` 形状；`error.message` 是后端 `error.message` 原文。
 */
export function uploadDocument(file: File, options: UploadFileOptions = {}): Promise<UploadFlatResult> {
  return new Promise<UploadFlatResult>(resolve => {
    const xhr = new XMLHttpRequest();

    xhr.open('POST', `${CONSOLE_BASE_URL}/upload`, true);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.setRequestHeader('X-File-Name', encodeURIComponent(file.name));

    const kbCode = options.kbCode?.trim();
    const businessDomainCode = options.businessDomainCode?.trim();
    if (kbCode) xhr.setRequestHeader('X-Kb-Code', kbCode);
    if (businessDomainCode) xhr.setRequestHeader('X-Business-Domain-Code', businessDomainCode);

    xhr.upload.addEventListener('progress', event => {
      if (!event.lengthComputable) return;
      const percent = event.total > 0 ? Math.round((event.loaded / event.total) * 100) : 0;
      options.onProgress?.(event.loaded, event.total, percent);
    });

    xhr.addEventListener('load', () => {
      let payload: ConsoleEnvelope | null = null;
      try {
        payload = JSON.parse(xhr.responseText) as ConsoleEnvelope;
      } catch {
        payload = null;
      }

      if (xhr.status >= 200 && xhr.status < 300 && payload && payload.ok !== false) {
        options.onProgress?.(file.size, file.size, 100);
        resolve({ data: payload as UploadResponse, error: null });
        return;
      }

      resolve({ data: null, error: toUploadFailure(xhr.status, payload) });
    });

    xhr.addEventListener('error', () => {
      resolve({ data: null, error: { message: BACKEND_DOWN_MESSAGE, code: 'network' } });
    });

    xhr.addEventListener('timeout', () => {
      resolve({ data: null, error: { message: `上传超时：${BACKEND_DOWN_MESSAGE}`, code: 'timeout' } });
    });

    xhr.addEventListener('abort', () => {
      resolve({ data: null, error: { message: '上传已取消', code: 'aborted' } });
    });

    xhr.send(file);
  });
}

// --------------------------------------------------------------------------- //
// §5 服务进程管理
// --------------------------------------------------------------------------- //
export interface ServiceInfo {
  name: string;
  title?: string;
  kind: 'managed' | 'external' | string;
  url: string;
  port: number;
  alive: boolean;
  reachable_port?: boolean;
  pid?: number | null;
  health?: unknown;
  log?: string | null;
  started_at?: string | null;
  note?: string | null;
}

export interface ServicesResponse extends ConsoleEnvelope {
  services: ServiceInfo[];
}

/** `GET /services` */
export function fetchServices() {
  return consoleRequest<ServicesResponse>({ url: '/services' });
}

// --------------------------------------------------------------------------- //
// Redis Streams 队列监控（只读）
// --------------------------------------------------------------------------- //
export interface QueueConsumer {
  name: string;
  pending: number;
  idle_ms: number;
  inactive_ms: number;
}

export interface QueueGroup {
  name: string;
  consumers: QueueConsumer[];
  consumer_count: number;
  pending: number;
  lag: number;
  last_delivered_id: string;
}

export interface QueueStream {
  name: string;
  length: number;
  last_generated_id: string;
  groups: QueueGroup[];
  group_count: number;
  pending: number;
  lag: number;
  consumer_count: number;
}

export interface QueueMonitorSummary {
  stream_count: number;
  messages: number;
  pending: number;
  lag: number;
  consumers: number;
}

export interface QueueMonitorResponse extends ConsoleEnvelope {
  configured: boolean;
  backend: string;
  prefix: string;
  address: string;
  elapsed_ms: number;
  streams: QueueStream[];
  summary: QueueMonitorSummary;
}

/** `GET /queue/monitor`：读取 Redis Streams，不修改消息状态。 */
export function fetchQueueMonitor() {
  return consoleRequest<QueueMonitorResponse>({ url: '/queue/monitor' });
}

export type ServiceAction = 'start' | 'stop' | 'restart';

export interface ServiceActionResponse extends ConsoleEnvelope {
  services: ServiceInfo[];
  action?: string;
  name?: string;
  result?: Record<string, unknown>;
}

/** `POST /services/{name}/{action}` */
export function runServiceAction(name: string, action: ServiceAction) {
  return consoleRequest<ServiceActionResponse>({
    url: `/services/${encodeURIComponent(name)}/${action}`,
    method: 'post',
    data: {}
  });
}

export interface ServiceLogResponse extends ConsoleEnvelope {
  text: string;
  lines: number;
  path?: string;
  size?: number;
}

/** `GET /services/{name}/log?tail=200` */
export function fetchServiceLog(name: string, tail = 200) {
  return consoleRequest<ServiceLogResponse>({
    url: `/services/${encodeURIComponent(name)}/log`,
    params: { tail }
  });
}

// --------------------------------------------------------------------------- //
// §6 数据字典（`GET /dictionary`，只读参考资料）
//
// 一个接口带回四份资料：契约模型（contracts）、Milvus 集合结构（collections）、
// 元数据字段白名单（metadata，与 `GET /config/metadata-fields` 同形）、说明（前端静态）。
// 形状已冻结；后端不可用时各段可独立降级（`available:false` / `ok:false` / 空数组）。
// --------------------------------------------------------------------------- //
/** 契约模型（dataclass）的一个字段 */
export interface DictionaryField {
  name: string;
  type: string;
  required?: boolean;
  default?: unknown;
  description?: string;
}

/** 一个契约模型，`source` 形如 `packages/ingest_contracts/src/ingest_contracts/elements.py:110` */
export interface DictionaryContract {
  name: string;
  module?: string;
  doc?: string;
  source?: string;
  fields?: DictionaryField[];
}

/** Milvus 集合的字段定义（`max_length` 只在 VARCHAR 上有意义） */
export interface DictionaryCollectionField {
  name: string;
  type: string;
  max_length?: number | null;
  nullable?: boolean;
  primary?: boolean;
  auto_id?: boolean;
  note?: string | null;
}

export interface DictionaryIndex {
  name: string;
  field?: string;
  note?: string | null;
}

export interface DictionaryFunction {
  name: string;
  note?: string | null;
}

/** Milvus 集合段（源码 `app/ai/retrievals/milvus_schema.py`） */
export interface DictionaryCollections {
  source?: string;
  source_abs?: string;
  mtime?: string;
  /** 读不到主服务源码时为 `false`，此时展示 `error.message` 原文 */
  available?: boolean;
  constants?: Record<string, unknown>;
  element_type_to_collection?: Record<string, string>;
  all_collections?: string[];
  fields?: DictionaryCollectionField[];
  indexes?: DictionaryIndex[];
  functions?: DictionaryFunction[];
  error?: ConsoleErrorPayload | null;
}

/**
 * `/dictionary` 里的 `metadata`：与 `GET /config/metadata-fields` 完全同形。
 *
 * 整体 `Partial`：后端 `ok:false` 时只有 `ok` / `error`，其余键会缺。
 */
export type DictionaryMetadata = Partial<MetadataFieldsResponse>;

export interface DictionaryResponse extends ConsoleEnvelope {
  contracts?: DictionaryContract[];
  collections?: DictionaryCollections | null;
  metadata?: DictionaryMetadata | null;
}

/** `GET /dictionary`（只读参考资料；负责把「源码里长什么样」摊开给人看） */
export function fetchDictionary() {
  return consoleRequest<DictionaryResponse>({ url: '/dictionary' });
}

export interface ModelConnection {
  key: 'embedding' | 'vlm' | 'ocr';
  title: string;
  mode: 'local' | 'api_key';
  protocol: 'ollama' | 'openai' | 'pp_structure';
  api_key_header?: 'Authorization' | 'X-API-Key' | 'api-key';
  base_url: string;
  model: string;
  timeout_s: number;
  dim: number;
  api_key_configured: boolean;
}

export type ModelDraft = ModelConnection & { api_key: string; clear_api_key: boolean };

export function fetchModelConnections() {
  return consoleRequest<ConsoleEnvelope & { models: ModelConnection[] }>({ url: '/models' });
}

export function saveModelConnection(key: string, values: Record<string, unknown>) {
  return consoleRequest<ConsoleEnvelope & { model: ModelConnection; restart_required: string[] }>({
    url: `/models/${key}`, method: 'post', data: { values }
  });
}

export function testModelConnection(key: string, values: Record<string, unknown>) {
  return consoleRequest<ConsoleEnvelope & { result: ComponentTestResult }>({
    url: `/models/${key}/test`, method: 'post', data: { values },
    timeout: key === 'ocr' ? (Math.min(1800, Math.max(1, Number(values.timeout_s) || 120)) + 10) * 1000 : 120_000
  });
}

// --------------------------------------------------------------------------- //
// §7 解析输出目标
// --------------------------------------------------------------------------- //
export type OutputConnectorKey = 'milvus' | 'pgvector' | 'elasticsearch' | 'qdrant' | 'weaviate' | 'http_api';

export interface OutputConnector {
  key: OutputConnectorKey;
  title: string;
  description: string;
  protocol: 'tcp' | 'http';
  defaults: Record<string, unknown>;
}

export interface OutputTarget {
  id: string;
  name: string;
  connector: OutputConnectorKey;
  enabled: boolean;
  dim: number;
  host?: string;
  port?: number;
  base_url?: string;
  database?: string;
  schema?: string;
  table?: string;
  collection?: string;
  index?: string;
  path?: string;
  username?: string;
  password_configured?: boolean;
  api_key_configured?: boolean;
  token_configured?: boolean;
  created_at?: string;
  updated_at?: string;
  last_test?: ComponentTestResult | null;
}

export interface OutputsResponse extends ConsoleEnvelope {
  connectors: OutputConnector[];
  targets: OutputTarget[];
}

export function fetchOutputTargets() {
  return consoleRequest<OutputsResponse>({ url: '/outputs' });
}

export function createOutputTarget(values: Record<string, unknown>) {
  return consoleRequest<ConsoleEnvelope & { target: OutputTarget }>({
    url: '/outputs', method: 'post', data: { values }
  });
}

export function updateOutputTarget(id: string, values: Record<string, unknown>) {
  return consoleRequest<ConsoleEnvelope & { target: OutputTarget }>({
    url: `/outputs/${encodeURIComponent(id)}`, method: 'post', data: { values }
  });
}

export function deleteOutputTarget(id: string) {
  return consoleRequest<ConsoleEnvelope & { deleted: boolean }>({
    url: `/outputs/${encodeURIComponent(id)}`, method: 'delete'
  });
}

export function testOutputTarget(id: string, values?: Record<string, unknown>) {
  return consoleRequest<ConsoleEnvelope & { result: ComponentTestResult }>({
    url: `/outputs/${encodeURIComponent(id)}/test`, method: 'post', data: values ? { values } : {}
  });
}
