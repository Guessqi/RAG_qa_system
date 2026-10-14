<script setup lang="ts">
/**
 * 数据字典（只读参考资料）。**主体是元数据**：一个文件入库时到底哪些字段会被写进
 * Milvus 的 `metadata` JSON、哪些会被丢掉、每个字段能有多长，全在这里。
 *
 * 数据源只有一个：`GET /dictionary`（见 `services/console-service/API.md` 与
 * `@/service/api/ingest-console` 的 §6）。它一次带回四份资料：
 *
 * 1. `metadata`     —— 元数据字段白名单（与 `GET /config/metadata-fields` **同一个对象**）
 * 2. `contracts`    —— 契约模型（packages/ingest_contracts）
 * 3. `collections`  —— Milvus 集合结构（主服务 app/ai/retrievals/milvus_schema.py）
 * 4. 「说明」       —— 纯前端静态内容，解释数据形态、两个 id 的算法与 metadata 的角色
 *
 * 三段都可能各自降级：`metadata.ok === false`、`collections.available === false`、
 * `contracts` 为空数组。降级只影响自己那个 Tab，原文照抄后端的 `error.message`。
 *
 * 注：naive-ui 2.44.1 **没有** `NTypography` 这个壳组件，只有排版子组件
 * （`NP` / `NH4` / `NUl` / `NLi`，共用同一套 Typography 主题），「说明」Tab 用的就是它们。
 */
import { computed, onMounted, ref, watch } from 'vue';
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NEmpty,
  NGi,
  NGrid,
  NH4,
  NInput,
  NLi,
  NRadioButton,
  NRadioGroup,
  NScrollbar,
  NSpace,
  NSpin,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  NTooltip,
  NUl,
  NP
} from 'naive-ui';
import ServiceLights from '../_shared/service-lights.vue';
import { displayValue } from '../_shared';
import {
  type DictionaryCollectionField,
  type DictionaryCollections,
  type DictionaryContract,
  type DictionaryMetadata,
  type DictionaryResponse,
  type MetadataFieldDetail,
  errorText,
  fetchDictionary
} from '@/service/api/ingest-console';

defineOptions({ name: 'IngestDictionary' });

/** 常量卡片的展示顺序；后端多给的键追加在后面 */
const CONSTANT_ORDER = [
  'DENSE_DIM',
  'TEXT_MAX_LENGTH',
  'KB_CODE_MAX_LENGTH',
  'TEXT_FIELD',
  'DENSE_FIELD',
  'SPARSE_FIELD'
];

/** `TextTruncator` 的字符上限（与「切片 Token」页保持一致） */
const TEXT_TRUNCATOR_LIMIT = 1200;

/** 元数据字段没有显式上限时的兜底默认值（`DEFAULT_METADATA_TEXT_LIMIT` 读不到时用） */
const FALLBACK_METADATA_LIMIT = 500;

/** 元数据字段总表的一行 */
interface MetadataRow {
  name: string;
  limit: number | null;
  /** true = 源码里写了显式上限；false = 落到默认上限 */
  limitExplicit: boolean;
  requiredForEmbed: boolean;
  forLlm: boolean;
  inLightContext: boolean;
}

// --------------------------------------------------------------------------- //
// 拉取字典
// --------------------------------------------------------------------------- //
const loading = ref(false);
const loadError = ref('');
const dictionary = ref<DictionaryResponse | null>(null);

/** 元数据是主角，默认就落在第一个 Tab */
const activeTab = ref('metadata');

async function load() {
  loading.value = true;

  const { data, error } = await fetchDictionary();

  if (error || !data) {
    dictionary.value = null;
    loadError.value = error ? errorText(error) : '读取数据字典失败';
  } else {
    dictionary.value = data;
    loadError.value = '';
  }

  loading.value = false;
}

onMounted(load);

// --------------------------------------------------------------------------- //
// 通用小工具
// --------------------------------------------------------------------------- //
/** `null` / `undefined` 显示成破折号，其余交给 `displayValue` */
function defaultText(value: unknown): string {
  if (value === null || value === undefined) return '—';
  return displayValue(value);
}

/** 不区分大小写的包含判断（`text` 为空返回 false） */
function hasText(text: string | null | undefined, needle: string): boolean {
  return !!text && !!needle && text.toLowerCase().includes(needle);
}

/** 「已复制」反馈：不依赖 NMessageProvider，就地闪一下 */
const copiedKey = ref('');
let copyTimer: ReturnType<typeof setTimeout> | null = null;

async function copyText(text: string | null | undefined, key: string) {
  const value = (text || '').trim();
  if (!value) return;

  let ok = false;

  try {
    await navigator.clipboard.writeText(value);
    ok = true;
  } catch {
    ok = false;
  }

  if (!ok) {
    // 兜底：非安全上下文 / 老浏览器没有 clipboard API
    const area = document.createElement('textarea');
    area.value = value;
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();

    try {
      ok = document.execCommand('copy');
    } catch {
      ok = false;
    }

    document.body.removeChild(area);
  }

  copiedKey.value = ok ? key : '';

  if (copyTimer) clearTimeout(copyTimer);
  copyTimer = setTimeout(() => {
    copiedKey.value = '';
  }, 1500);
}

// --------------------------------------------------------------------------- //
// Tab 1 元数据字段（主角）
// --------------------------------------------------------------------------- //
const metadata = computed<DictionaryMetadata | null>(() => dictionary.value?.metadata || null);

const metadataFailed = computed(() => !!metadata.value && metadata.value.ok === false);

/** 后端返回 `ok:false` 时的原文（读不到源码时通常是提示配 CONSOLE_MAIN_SERVER_ROOT） */
const metadataErrorText = computed(() => {
  const data = metadata.value;
  if (!data) return '';
  if (data.error?.message) return data.error.message;
  return data.ok === false ? '后端返回 ok:false，且没有给出 error.message' : '';
});

const metadataSource = computed(() => metadata.value?.source || 'reemoon-ai-sys/app/constants/ingest_metadata.py');
const metadataSourceAbs = computed(() => metadata.value?.source_abs || metadata.value?.source || '');
const metadataMtime = computed(() => metadata.value?.mtime || '');
const metadataPolicy = computed(() => (metadata.value?.policy || '').trim());
const metadataRequired = computed(() => metadata.value?.required || []);
const metadataLists = computed(() => metadata.value?.lists || []);
const metadataScalars = computed(() => metadata.value?.scalars || []);

/** `limits`（per-field 显式上限） */
const metadataLimits = computed(() =>
  Object.entries(metadata.value?.limits || {}).map(([field, limit]) => ({ field, limit }))
);

/** 没写显式上限的字段落到这个值（优先读 `DEFAULT_METADATA_TEXT_LIMIT`） */
const defaultLimit = computed(() => {
  const scalar = metadataScalars.value.find(item => item.name === 'DEFAULT_METADATA_TEXT_LIMIT');
  const value = Number(scalar?.value);
  return Number.isFinite(value) && value > 0 ? value : FALLBACK_METADATA_LIMIT;
});

/**
 * 字段总表的数据源。
 *
 * 优先用后端的 `field_details`；**旧版后端没有这个键**时，用
 * `fields` + `required` + `lists` + `limits` 就地合成，保证页面仍然可用。
 */
const metadataRows = computed<MetadataRow[]>(() => {
  const data = metadata.value;
  if (!data) return [];

  const limits = data.limits || {};
  const details = data.field_details || [];

  if (details.length) {
    return details.map((detail: MetadataFieldDetail) => {
      const explicit = detail.limit_explicit === true;
      const limit = detail.limit ?? (explicit ? limits[detail.name] : null) ?? defaultLimit.value;

      return {
        name: detail.name,
        limit: typeof limit === 'number' ? limit : defaultLimit.value,
        limitExplicit: explicit,
        requiredForEmbed: detail.required_for_embed === true,
        forLlm: detail.for_llm === true,
        inLightContext: detail.in_light_context === true
      };
    });
  }

  const listIndex = new Map<string, Set<string>>();
  for (const list of data.lists || []) listIndex.set(list.name, new Set(list.items || []));
  const inList = (listName: string, field: string) => listIndex.get(listName)?.has(field) === true;
  const requiredSet = new Set(data.required || []);

  return (data.fields || []).map(name => {
    const explicitLimit = limits[name];
    const hasExplicitLimit = typeof explicitLimit === 'number';

    return {
      name,
      limit: hasExplicitLimit ? explicitLimit : defaultLimit.value,
      limitExplicit: hasExplicitLimit,
      requiredForEmbed: requiredSet.has(name) || inList('EMBED_METADATA_WHITELIST', name),
      forLlm: inList('LLM_METADATA_WHITELIST', name),
      inLightContext: inList('LIGHT_CONTEXT_FIELDS', name)
    };
  });
});

const metadataTotal = computed(() => metadata.value?.total ?? metadataRows.value.length);
const explicitLimitCount = computed(() => metadataRows.value.filter(row => row.limitExplicit).length);
const requiredForEmbedCount = computed(() => metadataRows.value.filter(row => row.requiredForEmbed).length);

const rowsByName = computed(() => {
  const map = new Map<string, MetadataRow>();
  for (const row of metadataRows.value) map.set(row.name, row);
  return map;
});

// 筛选：搜索框 + 三个开关，同时作用于「分组视图」与「字段总表」
const fieldKeyword = ref('');
const onlyRequiredForEmbed = ref(false);
const onlyExplicitLimit = ref(false);
const onlyForLlm = ref(false);

const hasFieldFilter = computed(
  () => !!fieldKeyword.value.trim() || onlyRequiredForEmbed.value || onlyExplicitLimit.value || onlyForLlm.value
);

function resetFieldFilters() {
  fieldKeyword.value = '';
  onlyRequiredForEmbed.value = false;
  onlyExplicitLimit.value = false;
  onlyForLlm.value = false;
}

const visibleRows = computed(() => {
  const needle = fieldKeyword.value.trim().toLowerCase();

  return metadataRows.value.filter(row => {
    if (onlyRequiredForEmbed.value && !row.requiredForEmbed) return false;
    if (onlyExplicitLimit.value && !row.limitExplicit) return false;
    if (onlyForLlm.value && !row.forLlm) return false;

    return !needle || row.name.toLowerCase().includes(needle);
  });
});

/** 视图二选一：分组视图 / 字段总表 */
const metadataView = ref('groups');

interface MetadataGroupView {
  key: string;
  title: string;
  fields: string[];
}

/** `groups` 按源码注释分组；旧版后端没有 groups 时退化成「通用解析字段」一组 */
const metadataGroups = computed<MetadataGroupView[]>(() => {
  const groups = metadata.value?.groups || [];

  if (groups.length) {
    return groups.map((group, index) => ({
      key: `g${index}`,
      title: (group.comment || '').trim() || '通用解析字段',
      fields: group.fields || []
    }));
  }

  const fields = metadata.value?.fields || [];
  return fields.length ? [{ key: 'g0', title: '通用解析字段', fields }] : [];
});

/** 分组视图也要跟随筛选：命中的字段留在组里，整组都没命中就隐藏 */
const visibleGroups = computed(() => {
  const visibleNames = new Set(visibleRows.value.map(row => row.name));
  const index = rowsByName.value;

  return metadataGroups.value
    .map(group => ({
      ...group,
      fields: group.fields.filter(field => !index.has(field) || visibleNames.has(field))
    }))
    .filter(group => group.fields.length > 0);
});

const defaultOpenGroups = computed(() => (metadataGroups.value[0] ? [metadataGroups.value[0].key] : []));

function rowOf(field: string): MetadataRow | undefined {
  return rowsByName.value.get(field);
}

/** 标签配色优先级：必留 > 给 LLM > 轻量上下文 > 仅记录 */
function rowTagType(row: MetadataRow | undefined): 'warning' | 'info' | 'success' | 'default' {
  if (!row) return 'default';
  if (row.requiredForEmbed) return 'warning';
  if (row.forLlm) return 'info';
  if (row.inLightContext) return 'success';
  return 'default';
}

function rowTip(field: string): string {
  const row = rowOf(field);
  if (!row) return '后端没有给出这个字段的详情';

  const limitText = row.limitExplicit
    ? `显式上限 ${defaultText(row.limit)} 字`
    : `无显式上限，落到默认 ${defaultText(row.limit)} 字`;

  const flags = [
    row.requiredForEmbed ? '必留（参与 embedding 前拼接）' : '',
    row.forLlm ? '会给 LLM' : '',
    row.inLightContext ? '轻量上下文' : ''
  ].filter(Boolean);

  return `${limitText}${flags.length ? ` · ${flags.join(' / ')}` : ' · 仅记录，不参与 embedding 也不给 LLM'}`;
}

// --------------------------------------------------------------------------- //
// Tab 2 契约模型
// --------------------------------------------------------------------------- //
const keyword = ref('');
const selectedName = ref('');

const word = computed(() => keyword.value.trim().toLowerCase());
const contracts = computed<DictionaryContract[]>(() => dictionary.value?.contracts || []);
const contractCount = computed(() => contracts.value.length);

/** 搜索同时过滤「模型名 / 模块 / 文档 / 字段名」 */
const matchedContracts = computed<DictionaryContract[]>(() => {
  const needle = word.value;
  if (!needle) return contracts.value;

  return contracts.value.filter(contract => {
    if (hasText(contract.name, needle) || hasText(contract.module, needle) || hasText(contract.doc, needle)) return true;

    return (contract.fields || []).some(field => hasText(field.name, needle));
  });
});

// 选中的模型必须还在过滤结果里，否则自动跳到第一个
watch(
  () => matchedContracts.value.map(contract => contract.name).join('|'),
  () => {
    if (!matchedContracts.value.some(contract => contract.name === selectedName.value)) {
      selectedName.value = matchedContracts.value[0]?.name || '';
    }
  },
  { immediate: true }
);

const selectedContract = computed<DictionaryContract | null>(
  () => matchedContracts.value.find(contract => contract.name === selectedName.value) || null
);

/** 关键字命中的是「模型本身」（而不是某个字段） */
const selectedNameMatched = computed(() => {
  const contract = selectedContract.value;
  const needle = word.value;
  if (!contract || !needle) return true;

  return hasText(contract.name, needle) || hasText(contract.module, needle) || hasText(contract.doc, needle);
});

const visibleContractFields = computed(() => {
  const contract = selectedContract.value;
  if (!contract) return [];

  const fields = contract.fields || [];
  const needle = word.value;

  // 命中模型名 → 该模型全部字段；只命中字段名 → 只列命中字段（搜索框旁的说明里写明）
  if (!needle || selectedNameMatched.value) return fields;

  return fields.filter(
    field => hasText(field.name, needle) || hasText(field.type, needle) || hasText(field.description, needle)
  );
});

function fieldDescription(field: { description?: string }): string {
  return field.description && field.description.trim() ? field.description : '—';
}

// --------------------------------------------------------------------------- //
// Tab 3 Milvus 集合
// --------------------------------------------------------------------------- //
const collections = computed<DictionaryCollections | null>(() => dictionary.value?.collections || null);

/** 后端读不到主服务源码时的原文（`available:false`） */
const collectionsErrorText = computed(() => {
  const data = collections.value;
  if (!data) return '';
  if (data.error?.message) return data.error.message;
  if (data.available === false) return '读不到主服务源码，且后端没有给出 error.message';
  return '';
});

const collectionConstants = computed(() => {
  const constants = collections.value?.constants || {};
  const keys = Object.keys(constants);
  const ordered = [
    ...CONSTANT_ORDER.filter(key => keys.includes(key)),
    ...keys.filter(key => !CONSTANT_ORDER.includes(key))
  ];

  return ordered.map(key => ({ key, value: constants[key] }));
});

const elementTypeMap = computed(() =>
  Object.entries(collections.value?.element_type_to_collection || {}).map(([elementType, collection]) => ({
    elementType,
    collection
  }))
);

const collectionFields = computed<DictionaryCollectionField[]>(() => collections.value?.fields || []);
const collectionIndexes = computed(() => collections.value?.indexes || []);
const collectionFunctions = computed(() => collections.value?.functions || []);
const allCollections = computed(() => collections.value?.all_collections || []);

/** `VARCHAR` + `max_length` → `VARCHAR(65535)` */
function collectionFieldType(field: DictionaryCollectionField): string {
  const type = field.type || '—';
  if (field.max_length === null || field.max_length === undefined) return type;

  return `${type}(${field.max_length})`;
}
</script>

<template>
  <NSpace vertical :size="16">
    <ServiceLights />

    <NCard :bordered="false" class="card-wrapper" title="数据字典（只读参考资料）">
      <template #header-extra>
        <NTag size="tiny" type="info" :bordered="false">只读</NTag>
      </template>

      <p class="mb-12px mt-0 text-12px leading-20px op-65">
        一个 <span class="font-mono">GET /dictionary</span> 带回四份资料，<span class="font-500">主体是「元数据字段」</span
        >：一个文件入库时哪些字段会写进 Milvus 的 <span class="font-mono">metadata</span> JSON、哪些会被丢掉、每个字段能有多长。
        之外还有<span class="font-500">契约模型</span>（解析/切片的输入输出）、<span class="font-500">Milvus 集合</span
        >（向量库的表结构与常量）与<span class="font-500">说明</span>。全部只读，改任何一项都要改源码。
      </p>

      <NAlert v-if="loadError" class="mb-12px" type="error" :bordered="false" :title="loadError">
        页面需要后端的 <span class="font-mono">GET /dictionary</span>；该接口出错时四个 Tab 都没有数据，但不会影响其它页面。
      </NAlert>

      <NSpin :show="loading">
        <NTabs v-model:value="activeTab" type="line" animated>
          <!-- ------------------------------------------------------------------ -->
          <!-- Tab 1 元数据字段（主角，默认页）                                    -->
          <!-- ------------------------------------------------------------------ -->
          <NTabPane name="metadata">
            <template #tab>
              <span>元数据字段</span>
              <NTag v-if="metadataTotal" size="tiny" :bordered="false" class="ml-6px">{{ metadataTotal }}</NTag>
            </template>

            <NEmpty v-if="!metadata" class="py-24px" size="small" description="字典响应里没有 metadata 段" />

            <template v-else>
              <NAlert v-if="metadataFailed" class="mb-12px" type="error" :bordered="false" :title="metadataErrorText">
                这是后端 <span class="font-mono">metadata.ok === false</span> 时的原文（读不到主服务源码时通常是提示用
                <span class="font-mono">CONSOLE_MAIN_SERVER_ROOT</span> 指定源码根目录），其它 Tab 不受影响。
              </NAlert>

              <!-- 顶部：两张大数字卡 + 来源 -->
              <NGrid :x-gap="12" :y-gap="12" responsive="screen" item-responsive>
                <NGi span="24 s:12 m:6">
                  <div class="h-full rd-8px bg-#f8f8f8 px-14px py-12px dark:bg-#262626">
                    <div class="text-12px op-60">白名单字段总数（total）</div>
                    <div class="mt-4px text-28px font-500 leading-34px">{{ metadataTotal }}</div>
                    <div class="mt-2px text-12px op-55">会进入 metadata JSON 的字段名总数</div>
                  </div>
                </NGi>
                <NGi span="24 s:12 m:6">
                  <div class="h-full rd-8px bg-#f8f8f8 px-14px py-12px dark:bg-#262626">
                    <div class="text-12px op-60">必留（required）</div>
                    <div class="mt-4px text-28px font-500 leading-34px color-#d03050">{{ metadataRequired.length }}</div>
                    <div class="mt-2px text-12px op-55">参与 embedding 前拼接，绝对不能丢</div>
                  </div>
                </NGi>
                <NGi span="24 m:12">
                  <div class="h-full rd-8px bg-#f8f8f8 px-14px py-12px dark:bg-#262626">
                    <div class="text-12px op-60">来源（主服务源码常量，改它要改代码）</div>
                    <div class="mt-6px flex items-center gap-8px">
                      <span class="min-w-0 truncate font-mono text-13px">{{ metadataSource }}</span>
                      <NButton size="tiny" quaternary @click="copyText(metadataSourceAbs, 'metadata-source')">
                        {{ copiedKey === 'metadata-source' ? '已复制' : '复制路径' }}
                      </NButton>
                    </div>
                    <div class="mt-6px text-12px op-55">源码 mtime：{{ metadataMtime || '—' }}</div>
                    <div class="mt-2px text-12px op-55">来自主服务源码常量，改它要改代码（控制台只读）。</div>
                    <div class="mt-2px text-12px op-55">
                      只有 {{ explicitLimitCount }} 个字段有显式字数上限，其余都落到默认 {{ defaultLimit }} 字。
                    </div>
                  </div>
                </NGi>
              </NGrid>

              <!-- 策略说明：为什么只留这些 -->
              <div class="mt-16px">
                <div class="mb-6px text-13px font-500">策略说明（policy，源码 docstring 原文）</div>
                <div
                  v-if="metadataPolicy"
                  class="rd-8px border border-solid border-#e0e0e6 px-14px py-12px text-13px leading-22px whitespace-pre-wrap op-85 dark:border-#333"
                >
                  {{ metadataPolicy }}
                </div>
                <div v-else class="text-12px op-55">后端没有下发 policy（旧版接口只给出字段清单）。</div>
              </div>

              <!-- 筛选（同时作用于分组视图与字段总表） -->
              <div class="mt-16px mb-10px flex flex-wrap items-center gap-12px">
                <NInput v-model:value="fieldKeyword" class="w-220px" clearable placeholder="搜索字段名" />
                <div class="flex items-center gap-6px">
                  <NSwitch v-model:value="onlyRequiredForEmbed" size="small" />
                  <span class="text-13px">只看必留</span>
                </div>
                <div class="flex items-center gap-6px">
                  <NSwitch v-model:value="onlyExplicitLimit" size="small" />
                  <span class="text-13px">只看有显式长度上限</span>
                </div>
                <div class="flex items-center gap-6px">
                  <NSwitch v-model:value="onlyForLlm" size="small" />
                  <span class="text-13px">只看给 LLM</span>
                </div>
                <NTag size="small" :bordered="false">显示 {{ visibleRows.length }} / {{ metadataRows.length }}</NTag>
                <NTag size="small" type="success" :bordered="false">必留 {{ requiredForEmbedCount }}</NTag>
                <NButton v-if="hasFieldFilter" size="tiny" quaternary @click="resetFieldFilters">清空筛选</NButton>
              </div>

              <div class="mb-10px flex flex-wrap items-center gap-12px">
                <NRadioGroup v-model:value="metadataView" size="small">
                  <NRadioButton value="groups">分组视图</NRadioButton>
                  <NRadioButton value="table">字段总表</NRadioButton>
                </NRadioGroup>
                <span class="text-12px op-55">
                  分组视图按源码注释分组（共 {{ metadataGroups.length }} 组）；字段总表一行一个字段，带长度上限与三个用途标记。
                </span>
              </div>

              <!-- 分组视图 -->
              <template v-if="metadataView === 'groups'">
                <div class="mb-8px flex flex-wrap items-center gap-8px text-12px op-60">
                  <span>标签颜色：</span>
                  <NTag size="tiny" type="warning" :bordered="false">必留</NTag>
                  <NTag size="tiny" type="info" :bordered="false">给 LLM</NTag>
                  <NTag size="tiny" type="success" :bordered="false">轻量上下文</NTag>
                  <NTag size="tiny" :bordered="false">仅记录</NTag>
                  <span>悬停标签可看长度上限与用途。</span>
                </div>

                <NEmpty v-if="!visibleGroups.length" class="py-24px" size="small" description="没有匹配的字段" />

                <NCollapse v-else :default-expanded-names="defaultOpenGroups">
                  <NCollapseItem v-for="group in visibleGroups" :key="group.key" :name="group.key">
                    <template #header>
                      <div class="flex w-full items-center justify-between gap-12px pr-8px">
                        <span class="text-13px leading-20px">{{ group.title }}</span>
                        <NTag size="tiny" :bordered="false">{{ group.fields.length }} 字段</NTag>
                      </div>
                    </template>

                    <div class="flex flex-wrap gap-6px">
                      <NTooltip v-for="field in group.fields" :key="field" trigger="hover" placement="top">
                        <template #trigger>
                          <NTag size="small" :bordered="false" :type="rowTagType(rowOf(field))" class="font-mono">
                            {{ field }}
                          </NTag>
                        </template>
                        {{ rowTip(field) }}
                      </NTooltip>
                    </div>
                  </NCollapseItem>
                </NCollapse>
              </template>

              <!-- 字段总表 -->
              <template v-else>
                <NEmpty v-if="!visibleRows.length" class="py-24px" size="small" description="没有匹配的字段" />

                <NScrollbar v-else style="max-height: 560px">
                  <div class="overflow-x-auto pr-8px">
                    <table class="dict-table w-full text-13px">
                      <thead>
                        <tr>
                          <th class="text-left">字段名</th>
                          <th class="text-left">长度上限</th>
                          <th class="text-left">必留</th>
                          <th class="text-left">给 LLM</th>
                          <th class="text-left">轻量上下文</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr v-for="row in visibleRows" :key="row.name">
                          <td class="font-mono whitespace-nowrap">{{ row.name }}</td>
                          <td class="whitespace-nowrap">
                            <span class="font-mono" :class="row.limitExplicit ? '' : 'op-45'">
                              {{ defaultText(row.limit) }}
                            </span>
                            <NTag v-if="!row.limitExplicit" class="ml-4px" size="tiny" :bordered="false">默认</NTag>
                          </td>
                          <td>
                            <NTag v-if="row.requiredForEmbed" size="tiny" type="warning" :bordered="false">必留</NTag>
                            <span v-else class="op-35">—</span>
                          </td>
                          <td>
                            <NTag v-if="row.forLlm" size="tiny" type="info" :bordered="false">是</NTag>
                            <span v-else class="op-35">—</span>
                          </td>
                          <td>
                            <NTag v-if="row.inLightContext" size="tiny" type="success" :bordered="false">是</NTag>
                            <span v-else class="op-35">—</span>
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </NScrollbar>
              </template>

              <!-- per-field 显式上限 -->
              <template v-if="metadataLimits.length">
                <div class="mt-18px mb-6px text-13px font-500">
                  per-field 显式上限（limits，共 {{ metadataLimits.length }} 条）
                </div>
                <div class="overflow-x-auto">
                  <table class="dict-table w-full text-13px">
                    <thead>
                      <tr>
                        <th class="text-left">字段</th>
                        <th class="text-left">字数上限</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="item in metadataLimits" :key="item.field">
                        <td class="font-mono whitespace-nowrap">{{ item.field }}</td>
                        <td class="font-mono whitespace-nowrap">{{ defaultText(item.limit) }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <div class="mt-6px text-12px leading-20px op-60">
                  没在这里列出的字段都落到默认 {{ defaultLimit }} 字（
                  <span class="font-mono">DEFAULT_METADATA_TEXT_LIMIT</span>
                  ），也就是上面总表里标「默认」的那批。
                </div>
              </template>

              <!-- 标量 -->
              <template v-if="metadataScalars.length">
                <div class="mt-18px mb-6px text-13px font-500">相关标量（scalars）</div>
                <NGrid :x-gap="12" :y-gap="12" responsive="screen" item-responsive>
                  <NGi v-for="item in metadataScalars" :key="item.name" span="24 s:12 m:8">
                    <div class="h-full rd-8px border border-solid border-#e0e0e6 px-12px py-10px dark:border-#333">
                      <div class="truncate font-mono text-12px">{{ item.name }}</div>
                      <div class="mt-6px font-mono text-16px font-500">{{ defaultText(item.value) }}</div>
                      <div class="mt-4px text-12px leading-18px op-60">{{ item.doc || '—' }}</div>
                    </div>
                  </NGi>
                </NGrid>
              </template>

              <!-- 四张白名单 -->
              <div v-if="metadataLists.length" class="mt-18px">
                <div class="mb-6px text-13px font-500">白名单（lists，各自一组）</div>
                <NSpace vertical :size="10">
                  <div v-for="list in metadataLists" :key="list.name" class="rd-8px bg-#f8f8f8 px-12px py-10px dark:bg-#262626">
                    <div class="flex flex-wrap items-baseline gap-8px">
                      <span class="font-mono text-13px font-500">{{ list.name }}</span>
                      <NTag size="tiny" :bordered="false">{{ (list.items || []).length }} 项</NTag>
                    </div>
                    <div class="mt-4px text-12px leading-18px op-65">{{ list.doc || '—' }}</div>
                    <NScrollbar style="max-height: 160px">
                      <div class="mt-6px flex flex-wrap gap-6px pr-8px">
                        <NTag v-for="item in list.items || []" :key="item" size="small" :bordered="false" class="font-mono">
                          {{ item }}
                        </NTag>
                      </div>
                    </NScrollbar>
                  </div>
                </NSpace>
              </div>
            </template>
          </NTabPane>

          <!-- ------------------------------------------------------------------ -->
          <!-- Tab 2 契约模型                                                     -->
          <!-- ------------------------------------------------------------------ -->
          <NTabPane name="contracts">
            <template #tab>
              <span>契约模型</span>
              <NTag v-if="contractCount" size="tiny" :bordered="false" class="ml-6px">{{ contractCount }}</NTag>
            </template>

            <div class="mb-12px flex flex-wrap items-center gap-12px">
              <NInput v-model:value="keyword" class="w-280px" clearable placeholder="搜索模型名 / 模块 / 字段名" />
              <NTag size="small" :bordered="false">模型 {{ matchedContracts.length }} / {{ contractCount }}</NTag>
              <NTag v-if="selectedContract" size="small" type="info" :bordered="false">
                字段 {{ visibleContractFields.length }} / {{ (selectedContract.fields || []).length }}
              </NTag>
              <span class="text-12px op-55">
                搜索同时匹配模型名、模块名与字段名。命中模型名时右侧列出该模型全部字段；只命中字段名时只列命中的字段。
              </span>
            </div>

            <NEmpty
              v-if="!contractCount"
              class="py-24px"
              size="small"
              description="字典里没有契约模型（后端 contracts 为空数组），检查 packages/ingest_contracts 是否可读"
            />

            <NEmpty v-else-if="!matchedContracts.length" class="py-24px" size="small" description="没有匹配的模型或字段" />

            <div v-else class="grid gap-12px md:grid-cols-[220px_1fr]">
              <NScrollbar style="max-height: 520px">
                <div class="flex flex-col gap-4px pr-8px">
                  <button
                    v-for="contract in matchedContracts"
                    :key="contract.name"
                    type="button"
                    class="model-item"
                    :class="{ 'model-item--active': contract.name === selectedName }"
                    @click="selectedName = contract.name"
                  >
                    <span class="truncate font-mono text-13px">{{ contract.name }}</span>
                    <span class="shrink-0 text-11px op-50">{{ (contract.fields || []).length }} 字段</span>
                  </button>
                </div>
              </NScrollbar>

              <div v-if="selectedContract">
                <div class="mb-10px">
                  <div class="flex flex-wrap items-baseline gap-8px">
                    <span class="font-mono text-16px font-500">{{ selectedContract.name }}</span>
                    <NTag v-if="selectedContract.module" size="tiny" :bordered="false" class="font-mono">
                      {{ selectedContract.module }}
                    </NTag>
                  </div>

                  <div v-if="selectedContract.doc" class="mt-4px text-13px leading-20px op-70">
                    {{ selectedContract.doc }}
                  </div>

                  <div v-if="selectedContract.source" class="mt-6px flex items-center gap-8px">
                    <span class="min-w-0 truncate font-mono text-12px op-70">{{ selectedContract.source }}</span>
                    <NButton size="tiny" quaternary @click="copyText(selectedContract.source, 'contract-source')">
                      {{ copiedKey === 'contract-source' ? '已复制' : '复制路径' }}
                    </NButton>
                  </div>
                </div>

                <div class="overflow-x-auto">
                  <table class="dict-table w-full text-13px">
                    <thead>
                      <tr>
                        <th class="text-left">name</th>
                        <th class="text-left">type</th>
                        <th class="text-left">required</th>
                        <th class="text-left">default</th>
                        <th class="text-left">description</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="field in visibleContractFields" :key="field.name">
                        <td class="font-mono whitespace-nowrap">{{ field.name }}</td>
                        <td class="font-mono whitespace-nowrap op-75">{{ field.type || '—' }}</td>
                        <td>
                          <NTag size="tiny" :bordered="false" :type="field.required ? 'warning' : 'default'">
                            {{ field.required ? '必填' : '可选' }}
                          </NTag>
                        </td>
                        <td class="font-mono whitespace-nowrap op-75">{{ defaultText(field.default) }}</td>
                        <td class="leading-19px op-80">{{ fieldDescription(field) }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>

                <div v-if="!visibleContractFields.length" class="mt-8px text-12px op-55">该模型没有字段。</div>
              </div>
            </div>
          </NTabPane>

          <!-- ------------------------------------------------------------------ -->
          <!-- Tab 3 Milvus 集合                                                  -->
          <!-- ------------------------------------------------------------------ -->
          <NTabPane name="collections">
            <template #tab>
              <span>Milvus 集合</span>
              <NTag v-if="allCollections.length" size="tiny" :bordered="false" class="ml-6px">
                {{ allCollections.length }}
              </NTag>
            </template>

            <NEmpty v-if="!collections" class="py-24px" size="small" description="字典响应里没有 collections 段" />

            <template v-else>
              <NAlert
                v-if="collectionsErrorText"
                class="mb-12px"
                type="error"
                :bordered="false"
                :title="collectionsErrorText"
              >
                <div class="text-13px leading-20px">
                  这是后端读不到主服务源码时的原文（<span class="font-mono">collections.available === false</span>）。
                </div>
                <div v-if="collections.source_abs" class="mt-4px font-mono text-12px leading-18px op-70">
                  期望的绝对路径：{{ collections.source_abs }}
                </div>
                <div class="mt-4px text-12px leading-18px op-70">
                  本 Tab 之外的三块内容不受影响；可用后端环境变量
                  <span class="font-mono">CONSOLE_MAIN_SERVER_ROOT</span> 指定主服务源码根目录。
                </div>
              </NAlert>

              <NGrid v-if="collectionConstants.length" :x-gap="12" :y-gap="12" responsive="screen" item-responsive>
                <NGi v-for="item in collectionConstants" :key="item.key" span="24 s:12 m:8 l:8 xl:4">
                  <div class="rd-8px bg-#f8f8f8 px-12px py-10px dark:bg-#262626">
                    <div class="truncate font-mono text-12px op-60">{{ item.key }}</div>
                    <div class="mt-4px truncate font-mono text-16px font-500">{{ defaultText(item.value) }}</div>
                  </div>
                </NGi>
              </NGrid>

              <div v-if="elementTypeMap.length" class="mt-16px">
                <div class="mb-8px text-13px font-500">element_type → 集合名</div>
                <NGrid :x-gap="12" :y-gap="12" responsive="screen" item-responsive>
                  <NGi v-for="item in elementTypeMap" :key="item.elementType" span="24 s:12 m:6">
                    <div class="rd-8px border border-solid border-#e0e0e6 px-12px py-10px dark:border-#333">
                      <NTag size="tiny" type="info" :bordered="false" class="font-mono">{{ item.elementType }}</NTag>
                      <div class="mt-6px truncate font-mono text-13px">{{ item.collection }}</div>
                    </div>
                  </NGi>
                </NGrid>
              </div>

              <div v-if="allCollections.length" class="mt-10px flex flex-wrap items-center gap-6px">
                <span class="text-12px op-55">全部集合：</span>
                <NTag v-for="name in allCollections" :key="name" size="small" :bordered="false" class="font-mono">
                  {{ name }}
                </NTag>
              </div>

              <NAlert class="mt-12px" type="info" :bordered="false" title="四个集合结构相同">
                这四个集合结构相同，只是 <span class="font-mono">element_type</span> 不同（text / code / table /
                image），字段、索引与常量完全一致。
              </NAlert>

              <div class="mt-16px text-13px font-500">字段</div>
              <div class="overflow-x-auto">
                <table class="dict-table w-full text-13px">
                  <thead>
                    <tr>
                      <th class="text-left">name</th>
                      <th class="text-left">type</th>
                      <th class="text-left">nullable</th>
                      <th class="text-left">note</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="field in collectionFields" :key="field.name">
                      <td class="font-mono whitespace-nowrap">
                        {{ field.name }}
                        <NTag v-if="field.primary" class="ml-4px" size="tiny" type="warning" :bordered="false">主键</NTag>
                        <NTag v-if="field.auto_id" class="ml-4px" size="tiny" :bordered="false">auto_id</NTag>
                      </td>
                      <td class="font-mono whitespace-nowrap op-75">{{ collectionFieldType(field) }}</td>
                      <td>
                        <NTag size="tiny" :bordered="false" :type="field.nullable ? 'default' : 'success'">
                          {{ field.nullable ? '可空' : '非空' }}
                        </NTag>
                      </td>
                      <td class="leading-19px op-80">{{ field.note || '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <NEmpty v-if="!collectionFields.length" class="py-16px" size="small" description="没有字段信息" />

              <template v-if="collectionIndexes.length">
                <div class="mt-16px text-13px font-500">索引</div>
                <div class="overflow-x-auto">
                  <table class="dict-table w-full text-13px">
                    <thead>
                      <tr>
                        <th class="text-left">name</th>
                        <th class="text-left">field</th>
                        <th class="text-left">note</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="index in collectionIndexes" :key="index.name">
                        <td class="font-mono whitespace-nowrap">{{ index.name }}</td>
                        <td class="font-mono whitespace-nowrap op-75">{{ index.field || '—' }}</td>
                        <td class="leading-19px op-80">{{ index.note || '—' }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </template>

              <template v-if="collectionFunctions.length">
                <div class="mt-16px text-13px font-500">函数（Function）</div>
                <div class="overflow-x-auto">
                  <table class="dict-table w-full text-13px">
                    <thead>
                      <tr>
                        <th class="text-left">name</th>
                        <th class="text-left">note</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="item in collectionFunctions" :key="item.name">
                        <td class="font-mono whitespace-nowrap">{{ item.name }}</td>
                        <td class="leading-19px op-80">{{ item.note || '—' }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </template>

              <div class="mt-12px flex flex-wrap items-center gap-8px text-12px op-60">
                <span>源码：</span>
                <span class="font-mono">{{ collections.source || '—' }}</span>
                <NButton
                  size="tiny"
                  quaternary
                  @click="copyText(collections.source_abs || collections.source, 'collections-source')"
                >
                  {{ copiedKey === 'collections-source' ? '已复制' : '复制路径' }}
                </NButton>
                <span class="op-70">mtime：{{ collections.mtime || '—' }}</span>
              </div>
            </template>
          </NTabPane>

          <!-- ------------------------------------------------------------------ -->
          <!-- Tab 4 说明（纯静态）                                                -->
          <!-- ------------------------------------------------------------------ -->
          <NTabPane name="notes">
            <template #tab>
              <span>说明</span>
            </template>

            <div class="max-w-880px">
              <NH4 prefix="bar">① 这条链路的数据形态</NH4>
              <NP>
                一个文件从上传到入库，数据换过四次「单位」。前面每换一次，字段就少一批、内容就被裁一次，出问题时先确认卡在哪一步。
              </NP>

              <div class="overflow-x-auto">
                <table class="dict-table w-full text-13px">
                  <thead>
                    <tr>
                      <th class="text-left">阶段</th>
                      <th class="text-left">单位</th>
                      <th class="text-left">关键字段</th>
                      <th class="text-left">说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td class="whitespace-nowrap font-500">解析元素</td>
                      <td class="whitespace-nowrap">1 个 element</td>
                      <td class="font-mono">element_id / element_type / content_type / text / metadata</td>
                      <td class="leading-19px op-80">
                        解析服务（unstructured）按版面切出来的最小单位：段落、表格、图片、代码块各算一个。契约见
                        <span class="font-500">Tab 2 的 Element 模型</span>。
                      </td>
                    </tr>
                    <tr>
                      <td class="whitespace-nowrap font-500">过滤后元素</td>
                      <td class="whitespace-nowrap">仍是 1 个 element</td>
                      <td class="font-mono">element_id / metadata（只剩白名单字段）</td>
                      <td class="leading-19px op-80">
                        element 数量不变，但 <span class="font-mono">metadata</span> 被裁到只留白名单字段、长字段按上限截断 ——
                        规则就是 <span class="font-500">Tab 1</span> 的 policy / groups / limits / field_details。
                      </td>
                    </tr>
                    <tr>
                      <td class="whitespace-nowrap font-500">切片（chunk）</td>
                      <td class="whitespace-nowrap">1 个 chunk</td>
                      <td class="font-mono">chunk_id / element_id / chunk_index / content_type / text</td>
                      <td class="leading-19px op-80">
                        一个 element 可能切成多个 chunk（多块继承同一个 <span class="font-mono">element_id</span>，
                        <span class="font-mono">chunk_index</span> 全局递增）。切分单位见下面的「两级切片」。
                      </td>
                    </tr>
                    <tr>
                      <td class="whitespace-nowrap font-500">向量化载荷</td>
                      <td class="whitespace-nowrap">1 条 Milvus row</td>
                      <td class="font-mono">id / text / vector / sparse_vector / metadata</td>
                      <td class="leading-19px op-80">
                        一个 chunk 落成向量库里的<b>一行</b>：dense 向量 + BM25 稀疏向量 + 文本 + 过滤后的 metadata（JSON）。
                        字段与常量见 <span class="font-500">Tab 3</span>。
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <NH4 prefix="bar" class="mt-20px">② 两个 id 是怎么算出来的</NH4>
              <NP>
                <span class="font-mono">chunk_id</span> 与 <span class="font-mono">milvus_id</span> 都是<b>纯函数</b>算出来的，
                同样的输入永远得到同样的结果（幂等，重复跑不会产生新行）：
              </NP>
              <NAlert type="info" :bordered="false">
                <div class="font-mono text-13px leading-24px">chunk_id = SHA256("doc|type|sha1(content)|occurrence")[:32]</div>
                <div class="mt-6px text-12px leading-20px op-70">
                  把「文档标识 | 元素类型 | 正文内容的 sha1 | 出现序号」拼成一个字符串再取 SHA256，截前 32 位十六进制作为
                  chunk 的身份。正文变了、位置变了，id 就变。
                </div>
                <div class="mt-10px font-mono text-13px leading-24px">milvus_id = int64_big_endian_signed(SHA256(chunk_id)[:8])</div>
                <div class="mt-6px text-12px leading-20px op-70">
                  对 <span class="font-mono">chunk_id</span> 再算一次 SHA256，取前 8 个字节按<b>大端</b>解释成<b>有符号</b>的 64
                  位整数（最高位为 1 时是负数，属正常现象），作为 Milvus 的 <span class="font-mono">id</span>。
                </div>
              </NAlert>

              <NH4 prefix="bar" class="mt-20px">③ 两级切片的单位差异（最容易踩的坑）</NH4>
              <NP>
                整条链路上有 <b>三种</b>「长度」，单位并不一致：解析侧用<b>字符</b>，下游二次切片用 <b>token</b>，
                截断器又回到<b>字符</b>。中文里 1 字符 ≈ 1 token，英文里 4 字符 ≈ 1 token —— 所以「解析侧看着没超上限」
                的文本，到下游完全可能被再切一刀。
              </NP>

              <div class="overflow-x-auto">
                <table class="dict-table w-full text-13px">
                  <thead>
                    <tr>
                      <th class="text-left">环节</th>
                      <th class="text-left">开关 / 组件</th>
                      <th class="text-left">单位</th>
                      <th class="text-left">行为</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td class="whitespace-nowrap font-500">解析侧切片</td>
                      <td class="font-mono">CHUNKING_*</td>
                      <td>
                        <NTag size="tiny" type="warning" :bordered="false">字符</NTag>
                      </td>
                      <td class="leading-19px op-80">解析服务按字符数决定要不要把长元素切开，可在「切片 Token」页调整。</td>
                    </tr>
                    <tr>
                      <td class="whitespace-nowrap font-500">下游二次切片</td>
                      <td class="font-mono">SentenceSplitter</td>
                      <td>
                        <NTag size="tiny" type="error" :bordered="false">token</NTag>
                      </td>
                      <td class="leading-19px op-80">
                        编排器按 <span class="font-mono">content_type</span> 下发请求级参数（text：chunk_size 512 / overlap
                        100；code：1500 / 0），超过就再切，多块继承同一 <span class="font-mono">element_id</span>。
                      </td>
                    </tr>
                    <tr>
                      <td class="whitespace-nowrap font-500">截断</td>
                      <td class="font-mono">TextTruncator</td>
                      <td>
                        <NTag size="tiny" type="warning" :bordered="false">字符</NTag>
                      </td>
                      <td class="leading-19px op-80">
                        {{ TEXT_TRUNCATOR_LIMIT }} 字符硬上限，超出部分<b>静默丢弃</b>、不报错，且与
                        <span class="font-mono">content_type</span> 无关。
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <NAlert class="mt-12px" type="warning" :bordered="false" title="换算心法">
                看解析侧开关时心里要换算成 token（中文按 1 字符/token、英文按 4 字符/token）；反过来看下游 512 token 时，
                要想到它大约是 512 个汉字或 2048 个 ASCII 字符。两边都看住，才不会出现「没超上限却被切」或「被截断了却没报错」。
              </NAlert>

              <NH4 prefix="bar" class="mt-20px">④ metadata 是一个 JSON 字段</NH4>
              <NP>
                最终落库的 <span class="font-mono">metadata</span> 是 Milvus 里的一个 <b>JSON 字段</b>，内容就是
                <b>Tab 1 那套白名单过滤之后</b>的结果：白名单外的键直接丢掉，长字段按上限截断。它的全部规则来源只有四处：
              </NP>
              <NUl>
                <NLi>
                  <span class="font-mono">policy</span>：为什么只留这些 —— 正文、表格 HTML、章节树为什么不进 metadata，
                  源码 docstring 里写了理由（Tab 1 的「策略说明」）。
                </NLi>
                <NLi>
                  <span class="font-mono">groups</span> / <span class="font-mono">field_details</span>：留下哪些字段（按源码注释分组），
                  以及每个字段的 <span class="font-mono">limit</span>、是否必留、是否给 LLM、是否属于轻量上下文。
                </NLi>
                <NLi>
                  <span class="font-mono">limits</span> 与默认值：显式上限只有 {{ metadataLimits.length }} 条，
                  其余字段全部落到默认 {{ defaultLimit }} 字（标「默认」的那批就是被它截断的）。
                </NLi>
                <NLi>
                  <span class="font-mono">lists</span>（4 张白名单）：<span class="font-mono">LIGHT_METADATA_FIELDS</span> 是总白名单，
                  另外三张分别决定「参与 embedding」「给 LLM」「轻量上下文」。
                </NLi>
              </NUl>
              <NP>
                想查「某个字段到底进没进库」：先在 Tab 1 搜索该字段，看它在不在总表里、是否被标「默认」截断；
                再看它的三个用途标记。想查「库里这一行是什么类型」：看 metadata 里的
                <span class="font-mono">element_type</span>，它决定落在 Tab 3 的哪个集合。
              </NP>

              <NP class="mt-16px op-60" :depth="3">
                本页所有内容都由后端只读下发（<span class="font-mono">GET /dictionary</span>），控制台不会写回任何值。
              </NP>
            </div>
          </NTabPane>
        </NTabs>
      </NSpin>
    </NCard>
  </NSpace>
</template>

<style scoped>
.dict-table {
  border-collapse: collapse;
}

.dict-table th {
  padding: 8px 10px;
  font-weight: 500;
  white-space: nowrap;
  border-bottom: 1px solid rgba(128, 128, 128, 0.24);
  opacity: 0.65;
}

.dict-table td {
  padding: 10px;
  vertical-align: top;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
}

.model-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 6px 10px;
  font: inherit;
  color: inherit;
  text-align: left;
  cursor: pointer;
  background: transparent;
  border: none;
  border-radius: 6px;
  transition: background-color 0.2s;
}

.model-item:hover {
  background: rgba(128, 128, 128, 0.12);
}

.model-item--active {
  background: rgba(24, 160, 88, 0.14);
}

.model-item--active:hover {
  background: rgba(24, 160, 88, 0.2);
}
</style>
