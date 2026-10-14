/**
 * 「开关」—— 一个跨全部服务的**开关板**。
 *
 * 与「过滤字段」「切片 Token」的差别在**视角**：那两页按业务概念解释性地展示某个服务的
 * 分组，这一页按**开关类型**组织 —— 只把"能拨的东西"摊开：
 *
 * * 布尔开关（`kind === 'bool'`）按 `group.service_title` 折叠成一个个服务面板；
 * * 枚举（`kind === 'str'` 且 `choices` 非空）单独一个区。
 *
 * 三态照旧：`default`（源码默认）/ `override`（控制台写入）/ `effective`（实际生效），
 * 控件上显示的是 `override ?? effective`，保存时**只提交改动过的项**。
 *
 * 这里**不**做"新增配置项"—— 那是「Setting」页的事。
 */
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { useRoute } from 'vue-router';
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NEmpty,
  NInput,
  NSelect,
  NSpin,
  NSwitch,
  NTag,
  NTooltip
} from 'naive-ui';
import IconMdiMagnify from '~icons/mdi/magnify';
import IconMdiRefresh from '~icons/mdi/refresh';
import ServiceLights from '../_shared/service-lights.vue';
import { askRestartServices } from '../_shared/service-restart';
import {
  type ConfigGroup,
  type ConfigItem,
  type ConfigValueTriple,
  errorText,
  fetchConfigCatalog,
  fetchConfigValues,
  resetConfigValues,
  saveConfigValues
} from '@/service/api/ingest-console';
import { castByKind, displayValue, sameValue } from '../_shared';

defineOptions({ name: 'IngestSwitches' });

/** 本页只会出现 bool 与枚举字符串，所以草稿值就这几种 */
type DraftValue = string | boolean | null;

const route = useRoute();

const loading = ref(false);
const saving = ref(false);
const resetting = ref(false);
const errorMessage = ref('');

const catalog = ref<ConfigGroup[]>([]);
const values = ref<Record<string, ConfigValueTriple>>({});
const draft = ref<Record<string, DraftValue>>({});

/** 「Setting」页每行的「跳到开关页」会带 `?q=<变量名>`，这里当搜索词用 */
const keyword = ref(typeof route.query.q === 'string' ? route.query.q : '');
const onlyModified = ref(false);
const onlyNonDefault = ref(false);
const expandedServices = ref<string[]>([]);

// --------------------------------------------------------------------------- //
// 目录切分：布尔开关 / 枚举
// --------------------------------------------------------------------------- //
const allItems = computed<ConfigItem[]>(() => catalog.value.flatMap(group => group.items));

const boolItems = computed<ConfigItem[]>(() => allItems.value.filter(item => item.kind === 'bool'));

const enumItems = computed<ConfigItem[]>(() =>
  allItems.value.filter(item => item.kind === 'str' && !!(item.choices && item.choices.length))
);

const boardItems = computed<ConfigItem[]>(() => [...boolItems.value, ...enumItems.value]);

const itemByName = computed(() => {
  const map = new Map<string, ConfigItem>();
  boardItems.value.forEach(item => map.set(item.name, item));
  return map;
});

const groupByName = computed(() => {
  const map = new Map<string, ConfigGroup>();
  catalog.value.forEach(group => group.items.forEach(item => map.set(item.name, group)));
  return map;
});

function groupTitleOf(name: string): string {
  const group = groupByName.value.get(name);
  return group?.title || '';
}

/** 一个服务面板（布尔开关按 `group.service_title` 聚合） */
interface ServicePanel {
  key: string;
  title: string;
  /** 该服务**全部**布尔开关数（含被过滤掉的） */
  total: number;
  items: ConfigItem[];
}

const servicePanels = computed<ServicePanel[]>(() => {
  const map = new Map<string, ServicePanel>();

  boolItems.value.forEach(item => {
    const group = groupByName.value.get(item.name);
    const title = group?.service_title || group?.service || '未分组';
    const key = group?.service || title;

    let panel = map.get(key);
    if (!panel) {
      panel = { key, title, total: 0, items: [] };
      map.set(key, panel);
    }

    panel.items.push(item);
    panel.total += 1;
  });

  return Array.from(map.values()).sort((a, b) => a.title.localeCompare(b.title));
});

// --------------------------------------------------------------------------- //
// 三态读写
// --------------------------------------------------------------------------- //
function tripleOf(name: string): ConfigValueTriple | undefined {
  return values.value[name];
}

function isOverride(name: string): boolean {
  const triple = tripleOf(name);
  if (!triple) return false;
  return triple.override !== null && triple.override !== undefined;
}

/** 控件上的当前值：`override ?? effective`（没有值记录时退回目录默认） */
function currentOf(item: ConfigItem): unknown {
  const triple = tripleOf(item.name);
  if (!triple) return item.default;
  return triple.override !== null && triple.override !== undefined ? triple.override : triple.effective;
}

function effectiveOf(name: string): unknown {
  return tripleOf(name)?.effective;
}

function isDirty(name: string): boolean {
  const item = itemByName.value.get(name);
  if (!item || !(name in draft.value)) return false;
  return !sameValue(draft.value[name], currentOf(item));
}

const modifiedNames = computed(() => boardItems.value.filter(item => isDirty(item.name)).map(item => item.name));

const overriddenCount = computed(() => boardItems.value.filter(item => isOverride(item.name)).length);

function asBool(name: string): boolean {
  return draft.value[name] === true;
}

function asEnum(name: string): string | null {
  const value = draft.value[name];
  if (value === null || value === undefined || value === '') return null;
  return typeof value === 'string' ? value : String(value);
}

function setBool(name: string, value: unknown) {
  draft.value[name] = value === true;
}

/** 枚举：清空（`null`）= 删除该覆盖，回到默认 */
function setEnum(name: string, value: unknown) {
  draft.value[name] = value === null || value === undefined ? null : String(value);
}

function optionsOf(item: ConfigItem) {
  return (item.choices || []).map(choice => ({ label: choice, value: choice }));
}

// --------------------------------------------------------------------------- //
// 过滤
// --------------------------------------------------------------------------- //
function matches(item: ConfigItem): boolean {
  if (onlyModified.value && !isDirty(item.name)) return false;
  if (onlyNonDefault.value && sameValue(effectiveOf(item.name), item.default)) return false;

  const word = keyword.value.trim().toLowerCase();
  if (!word) return true;

  return (
    item.name.toLowerCase().includes(word) ||
    String(item.doc || '')
      .toLowerCase()
      .includes(word)
  );
}

const visiblePanels = computed(() =>
  servicePanels.value
    .map(panel => ({ ...panel, items: panel.items.filter(matches) }))
    .filter(panel => panel.items.length > 0)
);

const visibleEnumItems = computed(() => enumItems.value.filter(matches));

/** 搜索时把命中的服务面板全部展开（手动的折叠状态在搜索期间不生效） */
const expandedNames = computed<string[]>(() =>
  keyword.value.trim() ? visiblePanels.value.map(panel => panel.key) : expandedServices.value
);

function onExpandedChange(names: Array<string | number>) {
  expandedServices.value = names.map(name => String(name));
}

// --------------------------------------------------------------------------- //
// 加载 / 保存 / 重置
// --------------------------------------------------------------------------- //
function rebuildDraft() {
  const next: Record<string, DraftValue> = {};

  boardItems.value.forEach(item => {
    const current = currentOf(item);
    if (item.kind === 'bool') {
      next[item.name] = current === true || current === 'true';
    } else {
      next[item.name] = current === null || current === undefined ? null : String(current);
    }
  });

  draft.value = next;
}

async function load() {
  loading.value = true;
  errorMessage.value = '';

  const [catalogResult, valuesResult] = await Promise.all([fetchConfigCatalog(), fetchConfigValues()]);

  if (catalogResult.error || !catalogResult.data) {
    errorMessage.value = catalogResult.error ? errorText(catalogResult.error) : '读取开关目录失败';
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

  rebuildDraft();
  // 开关板的意义就是"一眼看到全部开关"，所以默认全展开
  expandedServices.value = servicePanels.value.map(panel => panel.key);

  loading.value = false;
}

/** 只有改动过的项才会被提交；枚举清空 → `null`（删除覆盖） */
function buildPayload(): Record<string, unknown> {
  const payload: Record<string, unknown> = {};

  modifiedNames.value.forEach(name => {
    const item = itemByName.value.get(name);
    if (!item) return;

    const value = draft.value[name];
    payload[name] = item.kind === 'bool' ? castByKind('bool', value) : value === null ? null : String(value);
  });

  return payload;
}

async function save() {
  const payload = buildPayload();
  const names = Object.keys(payload);

  if (!names.length) {
    window.$message?.info('没有需要保存的改动');
    return;
  }

  saving.value = true;
  errorMessage.value = '';

  const { data, error } = await saveConfigValues(payload);

  saving.value = false;

  if (error || !data) {
    errorMessage.value = error ? errorText(error) : '保存失败';
    return;
  }

  const changed = data.changed?.length ?? 0;
  const skipped = data.unknown?.length ?? 0;
  window.$message?.success(
    skipped ? `已保存 ${changed} 项覆盖值（${skipped} 项不在配置目录里，已跳过）` : `已保存 ${changed} 项覆盖值`
  );

  await load();
  askRestartServices(data.restart_required || []);
}

/** 放弃修改 = 重新读一遍服务端的三态值 */
async function discard() {
  await load();
  window.$message?.info('已放弃未保存的改动');
}

function resetAll() {
  window.$dialog?.warning({
    title: '重置全部覆盖',
    content: `这会清空控制台写入的全部覆盖值（含「Setting」页里的自定义项），回到源码默认 / 环境变量。当前有 ${overriddenCount.value} 个开关被覆盖过。确认继续？`,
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
      await load();
      askRestartServices(data.restart_required || []);
    }
  });
}

onMounted(load);
</script>

<template>
  <div>
    <ServiceLights />

    <!-- 统计 + 说明 -->
    <NCard :bordered="false" class="card-wrapper mt-16px" size="small">
      <div class="flex flex-wrap items-center gap-12px">
        <span class="text-13px font-500">开关板</span>
        <NTag size="small" :bordered="false">布尔开关 {{ boolItems.length }} 个</NTag>
        <NTag size="small" :bordered="false" :type="enumItems.length ? 'info' : 'default'">
          枚举 {{ enumItems.length }} 个
        </NTag>
        <NTag size="small" :bordered="false" :type="overriddenCount ? 'warning' : 'default'">
          已覆盖 {{ overriddenCount }} 个
        </NTag>
        <NTooltip trigger="hover">
          <template #trigger>
            <span class="cursor-help text-12px op-50">三态说明</span>
          </template>
          <div class="max-w-360px leading-20px">
            default = 源码默认 / override = 控制台写入 / effective = 实际生效。<br />
            开关上显示的是 <span class="font-mono">override ?? effective</span>；
            只有改动过的项才会被 POST /config/values 提交。
          </div>
        </NTooltip>

        <div class="flex-1" />

        <NButton size="small" :loading="resetting" @click="resetAll">全部重置</NButton>
      </div>

      <p class="mb-0 mt-8px text-12px leading-20px op-60">
        这一页<span class="font-500">按开关类型</span>看：跨全部服务，只列可以拨的布尔开关与枚举。要按业务概念理解某个服务的分组，看「过滤字段」「切片 Token」；要新增 / 删除自定义配置项，去「Setting」。
      </p>

      <NAlert v-if="errorMessage" class="mt-12px" type="error" :bordered="false" :title="errorMessage" />
    </NCard>

    <!-- 工具条 -->
    <NCard :bordered="false" class="card-wrapper mt-16px" size="small">
      <div class="flex flex-wrap items-center gap-12px">
        <NInput v-model:value="keyword" class="w-260px" clearable placeholder="搜索变量名 / 说明">
          <template #prefix>
            <IconMdiMagnify class="op-50" />
          </template>
        </NInput>

        <div class="flex items-center gap-8px">
          <NSwitch v-model:value="onlyModified" size="small" />
          <span class="text-13px">只看已修改</span>
        </div>

        <div class="flex items-center gap-8px">
          <NSwitch v-model:value="onlyNonDefault" size="small" />
          <span class="text-13px">只看非默认</span>
        </div>

        <NTag :bordered="false" size="small" :type="modifiedNames.length ? 'warning' : 'default'">
          {{ modifiedNames.length }} 项待保存
        </NTag>

        <div class="flex-1" />

        <NButton size="small" quaternary :loading="loading" @click="load">
          <template #icon>
            <IconMdiRefresh />
          </template>
          重新读取
        </NButton>
      </div>
    </NCard>

    <NSpin :show="loading">
      <!-- ① 布尔开关：按服务折叠 -->
      <NCard :bordered="false" class="card-wrapper mt-16px" title="布尔开关（按服务）">
        <template #header-extra>
          <NTag size="tiny" :bordered="false">{{ boolItems.length }} 个</NTag>
        </template>

        <NEmpty
          v-if="!visiblePanels.length"
          size="small"
          :description="boolItems.length ? '没有匹配的开关' : '目录里没有 bool 开关（检查后端 GET /config/catalog）'"
          class="py-24px"
        />

        <NCollapse v-else :expanded-names="expandedNames" @update:expanded-names="onExpandedChange">
          <NCollapseItem v-for="panel in visiblePanels" :key="panel.key" :name="panel.key">
            <template #header>
              <div class="flex flex-wrap items-center gap-8px">
                <span class="text-14px font-500">{{ panel.title }}</span>
                <NTag size="tiny" :bordered="false">
                  显示 {{ panel.items.length }} / 共 {{ panel.total }} 个开关
                </NTag>
              </div>
            </template>

            <div class="sw-table">
              <article
                v-for="item in panel.items"
                :key="item.name"
                class="sw-row"
                :class="{ 'sw-row--override': isOverride(item.name), 'sw-row--dirty': isDirty(item.name) }"
              >
                <div class="min-w-0">
                  <div class="flex flex-wrap items-center gap-6px">
                    <span class="break-all font-mono text-13px">{{ item.name }}</span>
                    <NTag v-if="isOverride(item.name)" size="tiny" type="warning" :bordered="false">已覆盖</NTag>
                    <NTag v-if="isDirty(item.name)" size="tiny" type="info" :bordered="false">未保存</NTag>
                    <span v-if="groupTitleOf(item.name)" class="text-11px op-40">{{ groupTitleOf(item.name) }}</span>
                  </div>
                  <div class="mt-4px text-12px leading-18px op-70">
                    <NTooltip v-if="item.doc" trigger="hover" placement="right" :style="{ maxWidth: '460px' }">
                      <template #trigger>
                        <span class="line-clamp-2 cursor-help">{{ item.doc }}</span>
                      </template>
                      <div class="max-w-440px whitespace-pre-wrap leading-20px">{{ item.doc }}</div>
                    </NTooltip>
                    <span v-else class="op-45">（源码里没有写说明）</span>
                  </div>
                </div>

                <div class="text-12px leading-18px op-60">
                  <div>默认：{{ displayValue(item.default) }}</div>
                  <div>生效：{{ displayValue(effectiveOf(item.name)) }}</div>
                </div>

                <div class="flex items-center justify-end gap-8px">
                  <NSwitch :value="asBool(item.name)" @update:value="value => setBool(item.name, value)" />
                </div>
              </article>
            </div>
          </NCollapseItem>
        </NCollapse>
      </NCard>

      <!-- ② 枚举：同样属于"可调开关"，单独一个区 -->
      <NCard :bordered="false" class="card-wrapper mt-16px" title="枚举（下拉选择）">
        <template #header-extra>
          <NTag size="tiny" :bordered="false">{{ enumItems.length }} 个</NTag>
        </template>

        <p class="mb-12px mt-0 text-12px leading-20px op-60">
          目录里 <span class="font-mono">kind === "str"</span> 且带 <span class="font-mono">choices</span> 的项。
          清空下拉 = 删除该覆盖（回到默认）。
        </p>

        <NEmpty
          v-if="!visibleEnumItems.length"
          size="small"
          :description="enumItems.length ? '没有匹配的枚举' : '目录里没有枚举项（`kind === str` 且 `choices` 非空）'"
          class="py-24px"
        />

        <div v-else class="sw-table">
          <article
            v-for="item in visibleEnumItems"
            :key="item.name"
            class="sw-row"
            :class="{ 'sw-row--override': isOverride(item.name), 'sw-row--dirty': isDirty(item.name) }"
          >
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-6px">
                <span class="break-all font-mono text-13px">{{ item.name }}</span>
                <NTag v-if="isOverride(item.name)" size="tiny" type="warning" :bordered="false">已覆盖</NTag>
                <NTag v-if="isDirty(item.name)" size="tiny" type="info" :bordered="false">未保存</NTag>
                <span v-if="groupTitleOf(item.name)" class="text-11px op-40">{{ groupTitleOf(item.name) }}</span>
              </div>
              <div class="mt-4px text-12px leading-18px op-70">
                <NTooltip v-if="item.doc" trigger="hover" placement="right" :style="{ maxWidth: '460px' }">
                  <template #trigger>
                    <span class="line-clamp-2 cursor-help">{{ item.doc }}</span>
                  </template>
                  <div class="max-w-440px whitespace-pre-wrap leading-20px">{{ item.doc }}</div>
                </NTooltip>
                <span v-else class="op-45">（源码里没有写说明）</span>
              </div>
            </div>

            <div class="text-12px leading-18px op-60">
              <div>默认：{{ displayValue(item.default) }}</div>
              <div>生效：{{ displayValue(effectiveOf(item.name)) }}</div>
            </div>

            <NSelect
              class="w-full"
              :value="asEnum(item.name)"
              :options="optionsOf(item)"
              clearable
              placeholder="未设置"
              @update:value="value => setEnum(item.name, value)"
            />
          </article>
        </div>
      </NCard>
    </NSpin>

    <!-- 底部固定操作条 -->
    <NCard :bordered="false" class="card-wrapper sticky bottom-0 z-10 mt-16px" size="small">
      <div class="flex flex-wrap items-center gap-12px">
        <span class="text-13px">
          已修改
          <span class="font-500" :class="modifiedNames.length ? 'text-#f0a020' : ''">{{ modifiedNames.length }}</span>
          项
        </span>
        <span class="text-12px op-55">保存只提交改动过的项；枚举清空 = 删除该覆盖</span>

        <div class="flex-1" />

        <NButton size="small" :disabled="!modifiedNames.length || saving" @click="discard">放弃修改</NButton>
        <NButton
          type="primary"
          size="small"
          :loading="saving"
          :disabled="!modifiedNames.length"
          @click="save"
        >
          保存
        </NButton>
      </div>
    </NCard>
  </div>
</template>

<style scoped>
.sw-table {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sw-row {
  display: grid;
  grid-template-columns: minmax(260px, 1.6fr) minmax(150px, 0.8fr) minmax(120px, 0.5fr);
  gap: 12px;
  align-items: center;
  padding: 8px 10px;
  border-left: 3px solid transparent;
  border-radius: 6px;
  transition: background-color 0.2s;
}

.sw-row--override {
  border-left-color: #f0a020;
  background-color: rgba(240, 160, 32, 0.1);
}

.sw-row--dirty {
  border-left-color: #2080f0;
  background-color: rgba(32, 128, 240, 0.1);
}

@media (max-width: 900px) {
  .sw-row {
    grid-template-columns: 1fr;
  }
}
</style>
