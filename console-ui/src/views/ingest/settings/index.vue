/**
 * 「Setting」—— 配置管理台：显示全部配置 + 新增自定义配置项。
 *
 * 三段：
 * 1. 配置文件与预览：覆盖文件路径、`overrides_count`、`GET /config/preview` 看将要写入的
 *    `.env`、全部重置。
 * 2. 自定义配置项（可增删）：`GET /config/values` 的 `external` —— 覆盖文件里有、配置目录里
 *    没有的变量。写入时带 `allow_unknown: true`；响应里的 `unknown_changed` 用来提醒
 *    "不确定哪个服务会读它，建议重启全部受管服务"。
 * 3. 全部配置（只读总览）：`GET /config/catalog` 的全部项，两级折叠，纯只读。
 *
 * 这一页**不**改开关（那是「开关」页的事），只负责"看得见"和"加自定义项"。
 */
<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpin,
  NTag,
  NTooltip
} from 'naive-ui';
import IconMdiContentCopy from '~icons/mdi/content-copy';
import IconMdiMagnify from '~icons/mdi/magnify';
import IconMdiRefresh from '~icons/mdi/refresh';
import IconMdiTuneVariant from '~icons/mdi/tune-variant';
import ServiceLights from '../_shared/service-lights.vue';
import { askRestartAllManaged, askRestartServices } from '../_shared/service-restart';
import {
  type ConfigExternalValue,
  type ConfigGroup,
  type ConfigItem,
  type ConfigSaveResponse,
  type ConfigValueTriple,
  errorText,
  fetchConfigCatalog,
  fetchConfigPreview,
  fetchConfigValues,
  resetConfigValues,
  saveConfigValues
} from '@/service/api/ingest-console';
import { displayValue } from '../_shared';

defineOptions({ name: 'IngestSettings' });

const router = useRouter();

const loading = ref(false);
const resetting = ref(false);
const errorMessage = ref('');

const catalog = ref<ConfigGroup[]>([]);
const values = ref<Record<string, ConfigValueTriple>>({});
const overridesFile = ref('');
const overridesCount = ref<number | null>(null);
const external = ref<ConfigExternalValue[]>([]);

function tripleOf(name: string): ConfigValueTriple | undefined {
  return values.value[name];
}

function isOverridden(name: string): boolean {
  const triple = tripleOf(name);
  if (!triple) return false;
  return triple.override !== null && triple.override !== undefined;
}

/** 目录里写过覆盖的名字（含外部项，外部项不在 `values` 里，单独拼） */
const overrideNames = computed(() =>
  Object.keys(values.value).filter(name => isOverridden(name)).concat(external.value.map(item => item.name))
);

const overridesCountLabel = computed(() => overridesCount.value ?? overrideNames.value.length);

async function load() {
  loading.value = true;
  errorMessage.value = '';

  const [catalogResult, valuesResult] = await Promise.all([fetchConfigCatalog(), fetchConfigValues()]);

  if (catalogResult.error || !catalogResult.data) {
    errorMessage.value = catalogResult.error ? errorText(catalogResult.error) : '读取配置目录失败';
    loading.value = false;
    return;
  }

  if (valuesResult.error || !valuesResult.data) {
    errorMessage.value = valuesResult.error ? errorText(valuesResult.error) : '读取配置值失败';
    loading.value = false;
    return;
  }

  catalog.value = catalogResult.data.groups || [];
  values.value = valuesResult.data.values || {};
  overridesFile.value = valuesResult.data.overrides_file || '';
  overridesCount.value = valuesResult.data.overrides_count ?? null;
  external.value = valuesResult.data.external || [];

  loading.value = false;
}

// --------------------------------------------------------------------------- //
// 复制（与「数据字典」页同样的就地反馈，不依赖 NMessageProvider）
// --------------------------------------------------------------------------- //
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
// 段 1：预览 / 全部重置
// --------------------------------------------------------------------------- //
const previewVisible = ref(false);
const previewLoading = ref(false);
const previewText = ref('');

async function openPreview() {
  previewLoading.value = true;
  errorMessage.value = '';

  const { data, error } = await fetchConfigPreview();

  previewLoading.value = false;

  if (error || !data) {
    errorMessage.value = error ? errorText(error) : '读取预览失败';
    return;
  }

  previewText.value = data.text || '';
  previewVisible.value = true;
}

function resetAll() {
  const names = overrideNames.value;
  const preview = names.slice(0, 12).join('、');
  const rest = names.length > 12 ? ` 等共 ${names.length} 项` : '';

  window.$dialog?.warning({
    title: '重置全部覆盖',
    content: names.length
      ? `这会清空覆盖文件里的全部 ${names.length} 条，回到源码默认 / 环境变量。将删除：${preview}${rest}。确认继续？`
      : '覆盖文件里目前没有任何覆盖项，仍然要执行重置吗？',
    positiveText: '重置',
    negativeText: '取消',
    onPositiveClick: async () => {
      resetting.value = true;
      errorMessage.value = '';

      const { data, error } = await resetConfigValues();

      resetting.value = false;

      if (error || !data) {
        errorMessage.value = error ? errorText(error) : '重置失败';
        return;
      }

      window.$message?.success('已重置全部覆盖值');
      unknownChanged.value = [];
      await load();
      askRestartServices(data.restart_required || []);
    }
  });
}

// --------------------------------------------------------------------------- //
// 段 2：自定义配置项
// --------------------------------------------------------------------------- //
/** 覆盖文件里没有类型信息，按值文本推断（只影响展示） */
function inferKind(raw: string): string {
  const text = (raw || '').trim();
  if (/^(true|false)$/i.test(text)) return 'bool';
  if (/^-?\d+$/.test(text)) return 'int';
  if (/^[+-]?(\d+\.\d*|\.\d+)([eE][+-]?\d+)?$/.test(text)) return 'float';
  if (text.includes(',')) return 'list';
  return 'str';
}

/** 保存后若 `unknown_changed` 非空，这里存名字用于提示"重启全部受管服务" */
const unknownChanged = ref<string[]>([]);

function handleSaveResponse(data: ConfigSaveResponse) {
  unknownChanged.value = data.unknown_changed || [];
  askRestartServices(data.restart_required || []);
}

function removeExternal(item: ConfigExternalValue) {
  window.$dialog?.warning({
    title: '删除自定义配置项',
    content: `将从覆盖文件里删除 ${item.name}（POST /config/values 传 null），确认继续？`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      const { data, error } = await saveConfigValues({ [item.name]: null }, { allowUnknown: true });

      if (error || !data) {
        window.$message?.error(error ? `删除失败：${errorText(error)}` : '删除失败');
        return;
      }

      window.$message?.success(`已删除 ${item.name}（${data.changed?.length ?? 0} 项变更）`);
      await load();
      handleSaveResponse(data);
    }
  });
}

// --------------------------------------------------------------------------- //
// 段 2：新增（NModal 表单）
// --------------------------------------------------------------------------- //
const NAME_PATTERN = /^[A-Z][A-Z0-9_]*$/;
const BOOL_TRUE_PATTERN = /^(true|1|yes|on)$/i;
const BOOL_ANY_PATTERN = /^(true|false|1|0|yes|no|on|off)$/i;

const ADD_KIND_OPTIONS = [
  { label: 'str（字符串）', value: 'str' },
  { label: 'int（整数）', value: 'int' },
  { label: 'float（小数）', value: 'float' },
  { label: 'bool（true / false）', value: 'bool' },
  { label: 'list（逗号分隔）', value: 'list' }
];

const addVisible = ref(false);
const addSubmitting = ref(false);
const addForm = reactive({ name: '', value: '', kind: 'str', note: '' });

/** 变量名 → 服务（用来实时提示"目录里已存在"） */
const catalogServiceOfName = computed(() => {
  const map = new Map<string, string>();
  catalog.value.forEach(group => {
    const title = group.service_title || group.service || '未标注服务';
    group.items.forEach(item => map.set(item.name, title));
  });
  return map;
});

const nameError = computed(() => {
  const name = addForm.name.trim();
  if (!name) return '';
  return NAME_PATTERN.test(name) ? '' : '只能是大写字母、数字、下划线，且以字母开头';
});

const nameHint = computed(() => {
  const name = addForm.name.trim();
  if (!name || nameError.value) return '';
  const service = catalogServiceOfName.value.get(name);
  return service ? `这个变量名在配置目录里已存在（属于「${service}」），保存会覆盖它。` : '';
});

const valueError = computed(() => {
  const text = addForm.value.trim();
  if (!text) return '值必填';

  if (addForm.kind === 'int') {
    return /^-?\d+$/.test(text) ? '' : '要写整数（可带负号）';
  }
  if (addForm.kind === 'float') {
    return Number.isFinite(Number(text)) ? '' : '要写数字';
  }
  if (addForm.kind === 'bool') {
    return BOOL_ANY_PATTERN.test(text) ? '' : '要写 true / false（也接受 1/0、yes/no、on/off）';
  }
  if (addForm.kind === 'list') {
    return text.split(',').filter(part => part.trim()).length ? '' : '逗号分隔，至少写一项';
  }
  return '';
});

const canSubmit = computed(() => !!addForm.name.trim() && !nameError.value && !valueError.value);

/** 值 → 写进覆盖文件的文本（bool 写 true/false，list 用逗号连接） */
function normalizeValue(kind: string, raw: string): string {
  const text = raw.trim();

  if (kind === 'bool') return BOOL_TRUE_PATTERN.test(text) ? 'true' : 'false';
  if (kind === 'list') {
    return text
      .split(',')
      .map(part => part.trim())
      .filter(Boolean)
      .join(',');
  }
  if (kind === 'int') return String(Math.trunc(Number(text)));
  if (kind === 'float') return String(Number(text));
  return raw;
}

function openAdd() {
  addForm.name = '';
  addForm.value = '';
  addForm.kind = 'str';
  addForm.note = '';
  addVisible.value = true;
}

async function submitAdd() {
  if (!canSubmit.value || addSubmitting.value) return;

  const name = addForm.name.trim();
  const value = normalizeValue(addForm.kind, addForm.value);

  addSubmitting.value = true;

  const { data, error } = await saveConfigValues({ [name]: value }, { allowUnknown: true });

  addSubmitting.value = false;

  if (error || !data) {
    window.$message?.error(error ? `写入失败：${errorText(error)}` : '写入失败');
    return;
  }

  window.$message?.success(`已写入 ${name}=${value}（${data.changed?.length ?? 0} 项变更）`);
  addVisible.value = false;
  await load();
  handleSaveResponse(data);
}

// --------------------------------------------------------------------------- //
// 段 3：全部配置（只读总览）
// --------------------------------------------------------------------------- //
const overviewKeyword = ref('');
const onlyOverridden = ref(false);

const expandedServiceNames = ref<string[]>([]);
const expandedGroupNames = ref<string[]>([]);

interface OverviewGroup {
  key: string;
  title: string;
  restartRequired?: string | null;
  total: number;
  items: ConfigItem[];
}

interface OverviewService {
  key: string;
  title: string;
  total: number;
  groups: OverviewGroup[];
}

function overviewMatches(item: ConfigItem): boolean {
  if (onlyOverridden.value && !isOverridden(item.name)) return false;

  const word = overviewKeyword.value.trim().toLowerCase();
  if (!word) return true;

  return (
    item.name.toLowerCase().includes(word) ||
    String(item.doc || '')
      .toLowerCase()
      .includes(word)
  );
}

const overviewServices = computed<OverviewService[]>(() => {
  const map = new Map<string, OverviewService>();

  catalog.value.forEach(group => {
    const items = group.items.filter(overviewMatches);
    if (!items.length) return;

    const key = group.service || group.service_title || 'unknown';
    const title = group.service_title || group.service || '未标注服务';

    let service = map.get(key);
    if (!service) {
      service = { key, title, total: 0, groups: [] };
      map.set(key, service);
    }

    service.groups.push({
      key: `${key}::${group.key}`,
      title: group.title,
      restartRequired: group.restart_required,
      total: items.length,
      items
    });
    service.total += items.length;
  });

  return Array.from(map.values()).sort((a, b) => a.title.localeCompare(b.title));
});

const overviewTotal = computed(() => overviewServices.value.reduce((sum, service) => sum + service.total, 0));
const catalogTotal = computed(() => catalog.value.reduce((sum, group) => sum + group.items.length, 0));

/** 有搜索条件时强制展开命中的部分，免得"搜到了却看不见" */
const overviewFiltering = computed(() => !!overviewKeyword.value.trim() || onlyOverridden.value);

const expandedServices = computed<string[]>(() =>
  overviewFiltering.value ? overviewServices.value.map(service => service.key) : expandedServiceNames.value
);

const expandedGroups = computed<string[]>(() =>
  overviewFiltering.value
    ? overviewServices.value.flatMap(service => service.groups.map(group => group.key))
    : expandedGroupNames.value
);

function onServicesExpanded(names: Array<string | number>) {
  expandedServiceNames.value = names.map(name => String(name));
}

function onGroupsExpanded(names: Array<string | number>) {
  expandedGroupNames.value = names.map(name => String(name));
}

function expandAll() {
  expandedServiceNames.value = overviewServices.value.map(service => service.key);
  expandedGroupNames.value = overviewServices.value.flatMap(service => service.groups.map(group => group.key));
}

function collapseAll() {
  expandedServiceNames.value = [];
  expandedGroupNames.value = [];
}

const catalogLoading = computed(() => catalog.value.length === 0 && loading.value);

function defaultOf(item: ConfigItem): unknown {
  const triple = tripleOf(item.name);
  return triple && triple.default !== undefined ? triple.default : item.default;
}

function effectiveOf(item: ConfigItem): unknown {
  return tripleOf(item.name)?.effective;
}

/** 「跳到开关页」：带上变量名，开关页会把它当搜索词并自动展开 */
function gotoSwitch(name: string) {
  router.push({ name: 'ingest_switches', query: { q: name } });
}

onMounted(load);
</script>

<template>
  <div>
    <ServiceLights />

    <NAlert v-if="errorMessage" class="mt-16px" type="error" :bordered="false" :title="errorMessage" />

    <NSpin :show="loading">
      <!-- ① 配置文件与预览 -->
      <NCard :bordered="false" class="card-wrapper mt-16px" title="① 配置文件与预览">
        <div class="flex flex-col gap-12px">
          <div class="flex flex-wrap items-center gap-8px">
            <span class="text-13px font-500">覆盖文件</span>
            <span class="break-all font-mono text-13px">{{ overridesFile || '（后端未返回 overrides_file）' }}</span>
            <NButton size="tiny" quaternary :disabled="!overridesFile" @click="copyText(overridesFile, 'file')">
              <template #icon>
                <IconMdiContentCopy />
              </template>
              {{ copiedKey === 'file' ? '已复制' : '复制路径' }}
            </NButton>
          </div>

          <div class="flex flex-wrap items-center gap-12px">
            <NTag size="small" :bordered="false" :type="overridesCountLabel ? 'warning' : 'default'">
              当前覆盖项 {{ overridesCountLabel }} 条
            </NTag>
            <span class="text-12px op-55">
              其中自定义项 {{ external.length }} 条（覆盖文件里有、配置目录里没有的）
            </span>

            <div class="flex-1" />

            <NButton type="primary" :loading="previewLoading" @click="openPreview">查看将要写入的 .env</NButton>
            <NButton :loading="resetting" @click="resetAll">全部重置</NButton>
          </div>

          <p class="m-0 text-12px leading-20px op-60">
            「全部重置」会清空覆盖文件里的<span class="font-500">所有</span>条目（含下面段 2 的自定义项），回到源码默认 / 环境变量；
            改过目录里已有变量的服务会需要重启。
          </p>
        </div>
      </NCard>

      <!-- ② 自定义配置项 -->
      <NCard :bordered="false" class="card-wrapper mt-16px" title="② 自定义配置项（可增删）">
        <template #header-extra>
          <div class="flex items-center gap-8px">
            <NTag size="tiny" :bordered="false">{{ external.length }} 条</NTag>
            <NButton size="tiny" type="primary" @click="openAdd">新增配置项</NButton>
          </div>
        </template>

        <p class="mb-12px mt-0 text-12px leading-20px op-60">
          这些变量在覆盖文件里、但<span class="font-500">配置目录里没有</span> —— 也就是用户自己加的。
          写入时带 <span class="font-mono">allow_unknown: true</span>，后端照写不误；但"哪个服务会读它"只能靠约定。
        </p>

        <NAlert
          v-if="unknownChanged.length"
          class="mb-12px"
          type="warning"
          :bordered="false"
          title="这些变量不在配置目录里，无法确定哪个服务会读它"
        >
          <div class="mb-8px break-all font-mono text-12px">{{ unknownChanged.join('、') }}</div>
          <div class="flex flex-wrap items-center gap-8px">
            <span class="text-12px">建议重启全部受管服务让所有服务重新读 .env。</span>
            <NButton size="tiny" type="warning" @click="askRestartAllManaged('刚才改动的自定义变量不在配置目录里。')">
              重启全部受管服务
            </NButton>
            <NButton size="tiny" quaternary @click="unknownChanged = []">知道了</NButton>
          </div>
        </NAlert>

        <NEmpty v-if="!external.length" size="small" description="覆盖文件里没有自定义项" class="py-24px" />

        <div v-else class="cfg-table">
          <div class="cfg-head">
            <span>变量名</span>
            <span>值</span>
            <span>类型推断</span>
            <span class="text-right">操作</span>
          </div>

          <article v-for="item in external" :key="item.name" class="cfg-row">
            <span class="break-all font-mono text-13px">{{ item.name }}</span>
            <span class="break-all font-mono text-13px">{{ item.value }}</span>
            <NTooltip trigger="hover">
              <template #trigger>
                <span><NTag size="tiny" :bordered="false">{{ inferKind(item.value) }}</NTag></span>
              </template>
              后端不解析自定义项的类型，这里只按值文本猜一个，仅供展示
            </NTooltip>
            <div class="flex justify-end">
              <NButton size="tiny" quaternary type="error" @click="removeExternal(item)">删除</NButton>
            </div>
          </article>
        </div>
      </NCard>

      <!-- ③ 全部配置（只读总览） -->
      <NCard :bordered="false" class="card-wrapper mt-16px" title="③ 全部配置（只读总览）">
        <template #header-extra>
          <NTag size="tiny" type="info" :bordered="false">只读</NTag>
        </template>

        <NAlert class="mb-12px" type="info" :bordered="false">
          这一页只负责"显示配置"，不在这里改；要拨开关请去
          <NButton text type="primary" class="px-4px" @click="router.push({ name: 'ingest_switches' })">
            「开关」页
          </NButton>
          （每行右侧的小图标也能跳过去）。
        </NAlert>

        <div class="mb-12px flex flex-wrap items-center gap-12px">
          <NInput v-model:value="overviewKeyword" class="w-260px" clearable placeholder="搜索变量名 / 说明">
            <template #prefix>
              <IconMdiMagnify class="op-50" />
            </template>
          </NInput>

          <NButton size="small" :type="onlyOverridden ? 'primary' : 'default'" @click="onlyOverridden = !onlyOverridden">
            只看已覆盖
          </NButton>

          <NTag size="small" :bordered="false">目录共 {{ catalogTotal }} 项</NTag>
          <NTag size="small" :bordered="false" :type="overviewTotal !== catalogTotal ? 'warning' : 'default'">
            当前显示 {{ overviewTotal }} 项
          </NTag>

          <div class="flex-1" />

          <NButton size="small" quaternary @click="expandAll">展开全部</NButton>
          <NButton size="small" quaternary @click="collapseAll">折叠全部</NButton>
          <NButton size="small" quaternary :loading="loading" @click="load">
            <template #icon>
              <IconMdiRefresh />
            </template>
            重新读取
          </NButton>
        </div>

        <NSpin :show="catalogLoading">
          <NEmpty
            v-if="!overviewServices.length"
            size="small"
            :description="catalogTotal ? '没有匹配的配置项' : '目录为空（检查后端 GET /config/catalog）'"
            class="py-24px"
          />

          <NCollapse v-else :expanded-names="expandedServices" @update:expanded-names="onServicesExpanded">
            <NCollapseItem v-for="service in overviewServices" :key="service.key" :name="service.key">
              <template #header>
                <div class="flex flex-wrap items-center gap-8px">
                  <span class="text-14px font-500">{{ service.title }}</span>
                  <NTag size="tiny" :bordered="false">{{ service.total }} 项</NTag>
                  <NTag size="tiny" :bordered="false">{{ service.groups.length }} 个分组</NTag>
                </div>
              </template>

              <NCollapse :expanded-names="expandedGroups" @update:expanded-names="onGroupsExpanded">
                <NCollapseItem v-for="group in service.groups" :key="group.key" :name="group.key">
                  <template #header>
                    <div class="flex flex-wrap items-center gap-8px">
                      <span class="text-13px font-500">{{ group.title }}</span>
                      <NTag size="tiny" :bordered="false">{{ group.total }} 项</NTag>
                      <NTag v-if="group.restartRequired" size="tiny" type="warning" :bordered="false">
                        改后需重启 {{ group.restartRequired }}
                      </NTag>
                    </div>
                  </template>

                  <div class="cfg-table">
                    <article
                      v-for="item in group.items"
                      :key="item.name"
                      class="cfg-row cfg-row--wide"
                      :class="{ 'cfg-row--override': isOverridden(item.name) }"
                    >
                      <div class="min-w-0">
                        <div class="flex flex-wrap items-center gap-6px">
                          <span class="break-all font-mono text-13px">{{ item.name }}</span>
                          <NTag v-if="isOverridden(item.name)" size="tiny" type="warning" :bordered="false">
                            已覆盖
                          </NTag>
                        </div>
                        <div v-if="item.doc" class="line-clamp-2 mt-4px text-12px leading-18px op-60">
                          {{ item.doc }}
                        </div>
                      </div>

                      <div>
                        <NTag size="tiny" :bordered="false">{{ item.kind }}</NTag>
                      </div>

                      <div class="text-12px leading-18px op-60">
                        <div>默认：{{ displayValue(defaultOf(item)) }}</div>
                        <div>生效：{{ displayValue(effectiveOf(item)) }}</div>
                      </div>

                      <div class="flex justify-end">
                        <NTooltip v-if="item.kind === 'bool'" trigger="hover">
                          <template #trigger>
                            <NButton size="tiny" quaternary @click="gotoSwitch(item.name)">
                              <template #icon>
                                <IconMdiTuneVariant />
                              </template>
                            </NButton>
                          </template>
                          跳到「开关」页拨这个开关
                        </NTooltip>
                      </div>
                    </article>
                  </div>
                </NCollapseItem>
              </NCollapse>
            </NCollapseItem>
          </NCollapse>
        </NSpin>
      </NCard>
    </NSpin>

    <!-- 预览 .env -->
    <NModal v-model:show="previewVisible" preset="card" title="将要写入的 .env" class="w-720px max-w-92vw">
      <p class="mb-8px mt-0 break-all text-12px op-60">
        覆盖文件：<span class="font-mono">{{ overridesFile || '—' }}</span>（只含覆盖项）
      </p>
      <pre class="preview-box">{{ previewText || '（当前没有任何覆盖项，写入后覆盖文件会是空的）' }}</pre>
      <template #footer>
        <div class="flex justify-end gap-8px">
          <NButton :disabled="!previewText" @click="copyText(previewText, 'preview')">
            {{ copiedKey === 'preview' ? '已复制' : '复制' }}
          </NButton>
          <NButton @click="previewVisible = false">关闭</NButton>
        </div>
      </template>
    </NModal>

    <!-- 新增配置项 -->
    <NModal
      v-model:show="addVisible"
      preset="card"
      title="新增自定义配置项"
      class="w-640px max-w-92vw"
      :mask-closable="false"
    >
      <NForm label-placement="top">
        <NFormItem
          label="变量名"
          required
          :validation-status="nameError ? 'error' : undefined"
          :feedback="nameError"
        >
          <NInput v-model:value="addForm.name" class="font-mono" placeholder="例如 MY_CUSTOM_FLAG" />
        </NFormItem>

        <NAlert v-if="nameHint" class="mb-16px" type="warning" :bordered="false">{{ nameHint }}</NAlert>

        <NFormItem
          label="值"
          required
          :validation-status="valueError ? 'error' : undefined"
          :feedback="valueError"
        >
          <NInput v-model:value="addForm.value" placeholder="例如 1" />
        </NFormItem>

        <NFormItem label="类型（只影响前端校验与写出的文本格式）">
          <NSelect v-model:value="addForm.kind" :options="ADD_KIND_OPTIONS" />
        </NFormItem>

        <NFormItem label="说明（可选，仅前端记录，不落盘）">
          <NInput v-model:value="addForm.note" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" />
        </NFormItem>
      </NForm>

      <p class="mb-0 mt-0 text-12px leading-20px op-60">
        提交：<span class="font-mono">{ "values": { "{{ addForm.name.trim() || 'NAME' }}": "..." }, "allow_unknown": true }</span>
      </p>

      <template #footer>
        <div class="flex justify-end gap-8px">
          <NButton @click="addVisible = false">取消</NButton>
          <NButton type="primary" :loading="addSubmitting" :disabled="!canSubmit" @click="submitAdd">写入</NButton>
        </div>
      </template>
    </NModal>
  </div>
</template>

<style scoped>
.cfg-table {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.cfg-head,
.cfg-row {
  display: grid;
  grid-template-columns: minmax(220px, 1.4fr) minmax(160px, 1fr) 90px 90px;
  gap: 12px;
  align-items: center;
}

.cfg-row--wide {
  grid-template-columns: minmax(260px, 1.6fr) 90px minmax(200px, 1fr) 60px;
}

.cfg-head {
  padding: 0 10px 4px;
  font-size: 12px;
  opacity: 0.55;
}

.cfg-row {
  padding: 8px 10px;
  border-left: 3px solid transparent;
  border-radius: 6px;
  transition: background-color 0.2s;
}

.cfg-row--override {
  border-left-color: #f0a020;
  background-color: rgba(240, 160, 32, 0.1);
}

.preview-box {
  max-height: 50vh;
  margin: 0;
  padding: 12px;
  overflow: auto;
  border-radius: 8px;
  background-color: rgba(128, 128, 128, 0.12);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 20px;
  white-space: pre-wrap;
  word-break: break-all;
}

@media (max-width: 900px) {
  .cfg-row,
  .cfg-row--wide {
    grid-template-columns: 1fr;
  }
}
</style>
