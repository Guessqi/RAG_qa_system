/**
 * 配置开关编辑器 —— 「过滤字段」页与「切片 Token」页共用。
 *
 * 数据源是 `GET /config/catalog` 切出来的一组分组 + `GET /config/values` 的三态值：
 * `default`（源码默认）/ `override`（控制台写入）/ `effective`（实际生效）。
 *
 * 三态在界面上必须看得出来，所以：
 * * `override !== null` 的行打「已覆盖」标签并高亮；
 * * 每行同时显示 `default` 与 `effective`；
 * * 只有**改动过**的项才会被 `POST /config/values` 提交。
 */
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import {
  NAlert,
  NButton,
  NDynamicTags,
  NEmpty,
  NInput,
  NInputNumber,
  NSelect,
  NSpin,
  NSwitch,
  NTag,
  NTooltip
} from 'naive-ui';
import IconMdiMagnify from '~icons/mdi/magnify';
import IconMdiRefresh from '~icons/mdi/refresh';
import {
  type ConfigGroup,
  type ConfigItem,
  type ConfigValueTriple,
  errorText,
  fetchConfigValues,
  resetConfigValues,
  runServiceAction,
  saveConfigValues
} from '@/service/api/ingest-console';
import { castByKind, displayValue, parseListValue, sameValue } from './index';

defineOptions({ name: 'IngestConfigGroupEditor' });

interface Props {
  /** 要渲染的分组（调用方已经从 catalog 里切好） */
  groups: ConfigGroup[];
  /** 区块标题 */
  title?: string;
  /** 区块说明 */
  description?: string;
  /** 一个开关都没有时的提示 */
  emptyHint?: string;
  /** 只要这些变量名（留空 = 全要） */
  only?: string[];
}

const props = withDefaults(defineProps<Props>(), {
  title: '',
  description: '',
  emptyHint: '没有可显示的开关',
  only: () => []
});

type DraftValue = string | number | boolean | null | string[];

const loading = ref(false);
const saving = ref(false);
const resetting = ref(false);
const errorMessage = ref('');
const values = ref<Record<string, ConfigValueTriple>>({});
const draft = ref<Record<string, DraftValue>>({});
const keyword = ref('');
const onlyModified = ref(false);

const items = computed<ConfigItem[]>(() => {
  const only = props.only;
  const all = props.groups.flatMap(group => group.items);
  if (!only.length) return all;
  return all.filter(item => only.includes(item.name));
});

const visibleGroups = computed(() => {
  const word = keyword.value.trim().toLowerCase();

  return props.groups
    .map(group => ({
      ...group,
      items: group.items
        .filter(item => (props.only.length ? props.only.includes(item.name) : true))
        .filter(item => {
          if (onlyModified.value && !isDirty(item.name)) return false;
          if (!word) return true;
          return (
            item.name.toLowerCase().includes(word) ||
            String(item.doc || '')
              .toLowerCase()
              .includes(word)
          );
        })
    }))
    .filter(group => group.items.length > 0);
});

const modifiedNames = computed(() => items.value.filter(item => isDirty(item.name)).map(item => item.name));

function tripleOf(name: string): ConfigValueTriple | undefined {
  return values.value[name];
}

function isOverride(name: string): boolean {
  const triple = tripleOf(name);
  if (!triple) return false;
  return triple.override !== null && triple.override !== undefined;
}

function baselineOf(name: string): unknown {
  const triple = tripleOf(name);
  if (!triple) return undefined;
  return isOverride(name) ? triple.override : triple.effective;
}

function effectiveOf(name: string): unknown {
  return tripleOf(name)?.effective;
}

function isDirty(name: string): boolean {
  if (!(name in draft.value)) return false;
  return !sameValue(draft.value[name], baselineOf(name));
}

// --------------------------------------------------------------------------- //
// 控件读写（模板里只用这些函数，避免动态类型的 v-model）
// --------------------------------------------------------------------------- //
function asString(name: string): string {
  const value = draft.value[name];
  if (value === null || value === undefined) return '';
  return typeof value === 'string' ? value : String(value);
}

function asNumber(name: string): number | null {
  const value = draft.value[name];
  if (value === null || value === undefined || value === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

function asBool(name: string): boolean {
  return draft.value[name] === true;
}

function asList(name: string): string[] {
  return parseListValue(draft.value[name]);
}

function setBool(name: string, value: unknown) {
  draft.value[name] = value === true;
}

function setNumber(name: string, value: unknown) {
  if (value === null || value === undefined || value === '') {
    draft.value[name] = null;
    return;
  }
  const num = Number(value);
  draft.value[name] = Number.isFinite(num) ? num : null;
}

function setString(name: string, value: unknown) {
  draft.value[name] = value === null || value === undefined ? '' : String(value);
}

function setList(name: string, value: unknown) {
  draft.value[name] = parseListValue(value);
}

/**
 * `NDynamicTags` 的 `onUpdate:value` 是两个函数类型的联合
 * （`(value: string[]) => void | (value: DynamicTagsOption[]) => void`），
 * 模板里的内联箭头函数拿不到上下文类型（会报 TS7006），所以这里做好柯里化。
 */
function listHandler(name: string) {
  return (value: string[]) => setList(name, value);
}

function optionsOf(item: ConfigItem) {
  return (item.choices || []).map(choice => ({ label: choice, value: choice }));
}

// --------------------------------------------------------------------------- //
// 加载 / 保存 / 重置
// --------------------------------------------------------------------------- //
async function loadValues() {
  loading.value = true;
  errorMessage.value = '';

  const { data, error } = await fetchConfigValues();

  if (error || !data) {
    errorMessage.value = error ? errorText(error) : '读取配置值失败';
    loading.value = false;
    return;
  }

  values.value = data.values || {};

  const next: Record<string, DraftValue> = {};
  items.value.forEach(item => {
    const triple = values.value[item.name];
    const current = triple ? (triple.override !== null && triple.override !== undefined ? triple.override : triple.effective) : item.default;
    next[item.name] = castByKind(item.kind, current) as DraftValue;
  });
  draft.value = next;

  loading.value = false;
}

/** `restart_required` 非空 → 问一句要不要现在重启 */
function askRestart(names: string[]) {
  const unique = Array.from(new Set(names.filter(Boolean)));
  if (!unique.length) return;

  window.$dialog?.warning({
    title: '需要重启服务',
    content: `以下服务需要重启才能生效：${unique.join('、')}，是否现在重启？`,
    positiveText: '现在重启',
    negativeText: '稍后手动重启',
    onPositiveClick: async () => {
      for (const name of unique) {
        const { error } = await runServiceAction(name, 'restart');
        if (error) {
          window.$message?.error(`重启 ${name} 失败：${errorText(error)}`);
        } else {
          window.$message?.success(`${name} 已重启`);
        }
      }
    }
  });
}

async function save() {
  const names = modifiedNames.value;
  if (!names.length) {
    window.$message?.info('没有需要保存的改动');
    return;
  }

  const payload: Record<string, unknown> = {};
  items.value
    .filter(item => names.includes(item.name))
    .forEach(item => {
      payload[item.name] = castByKind(item.kind, draft.value[item.name]);
    });

  saving.value = true;
  errorMessage.value = '';

  const { data, error } = await saveConfigValues(payload);

  saving.value = false;

  if (error || !data) {
    errorMessage.value = error ? errorText(error) : '保存失败';
    return;
  }

  const changed = data.changed?.length ?? 0;
  window.$message?.success(`已保存 ${changed} 项覆盖值`);

  await loadValues();
  askRestart(data.restart_required || []);
}

function resetAll() {
  window.$dialog?.warning({
    title: '重置全部覆盖',
    content: '这会清空控制台写入的全部覆盖值（回到源码默认 / 环境变量），确认继续？',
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
      await loadValues();
      askRestart(data.restart_required || []);
    }
  });
}

onMounted(loadValues);
</script>

<template>
  <div>
    <header v-if="title || description" class="mb-12px">
      <h3 v-if="title" class="m-0 text-15px font-500">{{ title }}</h3>
      <p v-if="description" class="m-0 mt-4px text-12px leading-20px op-60">{{ description }}</p>
    </header>

    <div class="mb-12px flex flex-wrap items-center gap-12px">
      <NInput v-model:value="keyword" class="w-240px" clearable placeholder="搜索变量名 / 说明">
        <template #prefix>
          <IconMdiMagnify class="op-50" />
        </template>
      </NInput>

      <div class="flex items-center gap-8px">
        <NSwitch v-model:value="onlyModified" size="small" />
        <span class="text-13px">只看已修改</span>
      </div>

      <NTag :bordered="false" size="small" :type="modifiedNames.length ? 'warning' : 'default'">
        {{ modifiedNames.length }} 项待保存
      </NTag>

      <div class="flex-1" />

      <NButton type="primary" size="small" :loading="saving" :disabled="!modifiedNames.length" @click="save">
        保存
      </NButton>
      <NButton size="small" :loading="resetting" @click="resetAll">重置全部</NButton>
      <NButton size="small" quaternary :loading="loading" @click="loadValues">
        <template #icon>
          <IconMdiRefresh />
        </template>
        重新读取
      </NButton>
    </div>

    <NAlert v-if="errorMessage" class="mb-12px" type="error" :bordered="false" :title="errorMessage" />

    <NSpin :show="loading">
      <NEmpty v-if="!visibleGroups.length" size="small" :description="emptyHint" class="py-24px" />

      <section v-for="group in visibleGroups" :key="group.key" class="mb-16px">
        <div class="mb-8px flex flex-wrap items-center gap-8px">
          <span class="text-14px font-500">{{ group.title }}</span>
          <NTag size="tiny" :bordered="false">{{ group.items.length }} 项</NTag>
          <NTag v-if="group.restart_required" size="tiny" type="warning" :bordered="false">
            改后需重启 {{ group.restart_required }}
          </NTag>
          <NTooltip trigger="hover">
            <template #trigger>
              <span class="cursor-help font-mono text-12px op-45">{{ group.source }}</span>
            </template>
            开关目录由后端从该源码文件自动抽取，注释即说明
          </NTooltip>
        </div>

        <div class="cfg-table">
          <article
            v-for="item in group.items"
            :key="item.name"
            class="cfg-row"
            :class="{ 'cfg-row--override': isOverride(item.name), 'cfg-row--dirty': isDirty(item.name) }"
          >
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-6px">
                <span class="break-all font-mono text-13px">{{ item.name }}</span>
                <NTag v-if="isOverride(item.name)" size="tiny" type="warning" :bordered="false">已覆盖</NTag>
                <NTag v-if="isDirty(item.name)" size="tiny" type="info" :bordered="false">未保存</NTag>
                <NTag size="tiny" :bordered="false">{{ item.kind }}</NTag>
              </div>
              <div class="mt-4px flex flex-wrap items-center gap-8px text-12px op-60">
                <span>默认：{{ displayValue(item.default) }}</span>
                <span>生效：{{ displayValue(effectiveOf(item.name)) }}</span>
                <span v-if="item.note" class="text-#f0a020">{{ item.note }}</span>
              </div>
            </div>

            <div>
              <!-- bool -->
              <NSwitch
                v-if="item.kind === 'bool'"
                :value="asBool(item.name)"
                @update:value="value => setBool(item.name, value)"
              />

              <!-- int / float -->
              <NInputNumber
                v-else-if="item.kind === 'int' || item.kind === 'float'"
                class="w-full"
                :value="asNumber(item.name)"
                :min="item.min ?? undefined"
                :max="item.max ?? undefined"
                :precision="item.kind === 'float' ? 2 : 0"
                :show-button="false"
                placeholder="未设置"
                @update:value="value => setNumber(item.name, value)"
              />

              <!-- choices 非空 → 下拉 -->
              <NSelect
                v-else-if="item.choices && item.choices.length"
                :value="asString(item.name) || null"
                :options="optionsOf(item)"
                clearable
                @update:value="value => setString(item.name, value)"
              />

              <!-- list → 动态标签 -->
              <NDynamicTags
                v-else-if="item.kind === 'list'"
                :value="asList(item.name)"
                @update:value="listHandler(item.name)"
              />

              <!-- 其余 → 普通输入 -->
              <NInput
                v-else
                :value="asString(item.name)"
                placeholder="未设置"
                @update:value="value => setString(item.name, value)"
              />
            </div>

            <div class="min-w-0 text-12px leading-18px op-70">
              <NTooltip v-if="item.doc" trigger="hover" placement="left" :style="{ maxWidth: '460px' }">
                <template #trigger>
                  <span class="line-clamp-2 cursor-help">{{ item.doc }}</span>
                </template>
                <div class="max-w-440px whitespace-pre-wrap leading-20px">{{ item.doc }}</div>
              </NTooltip>
              <span v-else class="op-45">（源码里没有写说明）</span>
            </div>
          </article>
        </div>
      </section>
    </NSpin>
  </div>
</template>

<style scoped>
.cfg-table {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.cfg-row {
  display: grid;
  grid-template-columns: minmax(240px, 1.4fr) minmax(180px, 1fr) minmax(200px, 1.2fr);
  gap: 12px;
  align-items: center;
  padding: 8px 10px;
  border-left: 3px solid transparent;
  border-radius: 6px;
  transition: background-color 0.2s;
}

.cfg-row--override {
  border-left-color: #f0a020;
  background-color: rgba(240, 160, 32, 0.1);
}

.cfg-row--dirty {
  border-left-color: #2080f0;
  background-color: rgba(32, 128, 240, 0.1);
}

@media (max-width: 900px) {
  .cfg-row {
    grid-template-columns: 1fr;
  }
}
</style>
