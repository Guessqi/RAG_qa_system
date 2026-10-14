<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue';
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NGi,
  NGrid,
  NInput,
  NInputNumber,
  NSpace,
  NSpin,
  NSwitch,
  NTag,
  NTooltip
} from 'naive-ui';
import {
  type ComponentSpec,
  type ComponentTestResult,
  type ServiceAction,
  type ServiceInfo,
  errorText,
  fetchComponents,
  fetchServices,
  runServiceAction,
  saveComponentValues,
  testAllComponents,
  testComponent
} from '@/service/api/ingest-console';
import { displayValue, formatDateTime, formatDuration } from '../_shared';

defineOptions({ name: 'IngestEndpoints' });

const ACTION_LABEL: Record<ServiceAction, string> = { start: '启动', stop: '停止', restart: '重启' };
const SERVICE_ACTIONS: ServiceAction[] = ['start', 'stop', 'restart'];

// --------------------------------------------------------------------------- //
// 组件接入
// --------------------------------------------------------------------------- //
const components = ref<ComponentSpec[]>([]);
const componentsLoading = ref(false);
const componentsError = ref('');

const drafts = reactive<Record<string, Record<string, unknown>>>({});
const saving = reactive<Record<string, boolean>>({});
const testing = reactive<Record<string, boolean>>({});
const results = reactive<Record<string, ComponentTestResult | null>>({});
const failure = reactive<Record<string, string>>({});

function fieldString(key: string, name: string): string {
  const value = drafts[key]?.[name];
  if (value === null || value === undefined) return '';
  return typeof value === 'string' ? value : String(value);
}

function fieldNumber(key: string, name: string): number | null {
  const value = drafts[key]?.[name];
  if (value === null || value === undefined || value === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

function fieldBool(key: string, name: string): boolean {
  return drafts[key]?.[name] === true;
}

function setField(key: string, name: string, value: unknown) {
  if (!drafts[key]) drafts[key] = {};
  drafts[key][name] = value;
}

function infoEntries(result: ComponentTestResult | null | undefined): { key: string; value: string }[] {
  if (!result || !result.info) return [];
  return Object.entries(result.info).map(([key, value]) => ({ key, value: displayValue(value) }));
}

/**
 * 测试结果的展示视图。
 *
 * 模板里**不能**用 `results[key]!` 这种非空断言（动态键无法被 TS 收窄），
 * 所以这里统一返回一个"永远非空"的视图对象，用 `visible` 控制显隐。
 */
interface TestView {
  visible: boolean;
  type: 'success' | 'error';
  title: string;
  ok: boolean;
  elapsed: string;
  detail: string;
  info: { key: string; value: string }[];
}

function testView(key: string): TestView {
  const result = results[key];
  if (!result) {
    return { visible: false, type: 'success', title: '', ok: false, elapsed: '', detail: '', info: [] };
  }

  return {
    visible: true,
    // 探活失败不是接口错误，用红色告警展示
    type: result.ok ? 'success' : 'error',
    title: result.ok ? '连通正常' : '连通失败（不是接口错误）',
    ok: result.ok,
    elapsed: formatDuration(result.elapsed_ms),
    detail: result.detail,
    info: infoEntries(result)
  };
}

async function loadComponents() {
  componentsLoading.value = true;

  const { data, error } = await fetchComponents();

  if (error || !data) {
    components.value = [];
    componentsError.value = error ? errorText(error) : '读取组件列表失败';
    componentsLoading.value = false;
    return;
  }

  componentsError.value = '';
  components.value = data.components || [];
  components.value.forEach(component => {
    drafts[component.key] = { ...component.values };
    results[component.key] = component.last_test || null;
    failure[component.key] = '';
  });

  componentsLoading.value = false;
}

async function saveComponent(component: ComponentSpec) {
  saving[component.key] = true;
  failure[component.key] = '';

  const { data, error } = await saveComponentValues(component.key, drafts[component.key] || {});

  saving[component.key] = false;

  if (error || !data) {
    failure[component.key] = `保存失败：${error ? errorText(error) : '未知错误'}`;
    return;
  }

  drafts[component.key] = { ...data.values };
  window.$message?.success(`${component.title} 已保存`);
}

/** `useDraft = true` 时先用表单里的值测（不落盘），否则用**已保存**的值 */
async function testOne(component: ComponentSpec, useDraft: boolean) {
  testing[component.key] = true;
  failure[component.key] = '';

  const { data, error } = await testComponent(component.key, useDraft ? drafts[component.key] : undefined);

  testing[component.key] = false;

  // 只有"请求本身"失败才算失败；探测不通过是 result.ok === false
  if (error || !data) {
    failure[component.key] = `测试请求失败：${error ? errorText(error) : '未知错误'}`;
    return;
  }

  results[component.key] = data.result;
}

const testingAll = ref(false);
const summary = ref<{ ok: number; fail: number; items: { key: string; title: string; result: ComponentTestResult }[] } | null>(
  null
);

async function testAll() {
  testingAll.value = true;
  componentsError.value = '';
  summary.value = null;

  const { data, error } = await testAllComponents();

  testingAll.value = false;

  if (error || !data) {
    componentsError.value = error ? errorText(error) : '全部测试失败';
    return;
  }

  const items = Object.entries(data.results || {}).map(([key, result]) => {
    results[key] = result;
    return { key, title: components.value.find(component => component.key === key)?.title || key, result };
  });

  summary.value = {
    ok: items.filter(item => item.result.ok).length,
    fail: items.filter(item => !item.result.ok).length,
    items
  };
}

// --------------------------------------------------------------------------- //
// 服务进程管理
// --------------------------------------------------------------------------- //
const services = ref<ServiceInfo[]>([]);
const servicesLoading = ref(false);
const actioning = reactive<Record<string, boolean>>({});

async function loadServices() {
  servicesLoading.value = true;

  const { data, error } = await fetchServices();

  if (error || !data) {
    services.value = [];
    if (!componentsError.value) componentsError.value = errorText(error);
  } else {
    services.value = data.services || [];
  }

  servicesLoading.value = false;
}

async function act(service: ServiceInfo, action: ServiceAction) {
  actioning[service.name] = true;

  const { error } = await runServiceAction(service.name, action);

  actioning[service.name] = false;

  if (error) {
    window.$message?.error(`${ACTION_LABEL[action]} ${service.name} 失败：${errorText(error)}`);
  } else {
    window.$message?.success(`${service.name} 已${ACTION_LABEL[action]}`);
  }

  await loadServices();
}

onMounted(() => {
  loadComponents();
  loadServices();
});
</script>

<template>
  <NSpace vertical :size="16">
    <div class="flex flex-wrap items-center justify-between gap-12px">
      <div>
        <h2 class="m-0 text-18px font-500">接口设置</h2>
        <p class="m-0 mt-4px text-12px op-60">
          组件连接信息（卡片）与服务进程地址（下方表格）；保存后新连接由各服务重启时读取。
        </p>
      </div>
      <NButton type="primary" :loading="testingAll" @click="testAll">全部测试</NButton>
    </div>

    <NAlert v-if="componentsError" type="error" :bordered="false" :title="componentsError" />

    <NAlert v-if="summary" :bordered="false" :type="summary.fail ? 'warning' : 'success'" title="全部测试结果">
      <div class="mb-8px">
        通过 <span class="font-500 text-#18a058">{{ summary.ok }}</span> / 失败
        <span class="font-500 text-#d03050">{{ summary.fail }}</span>
      </div>
      <ul class="m-0 pl-18px leading-22px">
        <li v-for="item in summary.items" :key="item.key">
          <span :class="item.result.ok ? 'text-#18a058' : 'text-#d03050'">
            {{ item.result.ok ? '✓' : '✗' }}
          </span>
          <span class="ml-6px font-mono">{{ item.key }}</span>
          <span class="ml-6px">{{ item.title }}</span>
          <span class="ml-6px op-60">{{ formatDuration(item.result.elapsed_ms) }}</span>
          <span class="ml-6px op-75">{{ item.result.detail }}</span>
        </li>
      </ul>
    </NAlert>

    <NSpin :show="componentsLoading">
      <NEmpty v-if="!components.length && !componentsLoading" size="small" description="没有读到组件" class="py-24px" />

      <NGrid :x-gap="16" :y-gap="16" responsive="screen" item-responsive>
        <NGi v-for="component in components" :key="component.key" span="24 s:24 m:12 l:8">
          <NCard :bordered="false" class="card-wrapper h-full" size="small">
            <template #header>
              <div class="flex flex-wrap items-center gap-8px">
                <span class="text-14px">{{ component.title }}</span>
                <NTag size="tiny" :bordered="false" class="font-mono">{{ component.key }}</NTag>
              </div>
            </template>
            <template #header-extra>
              <NTag
                v-if="component.last_test"
                size="tiny"
                :type="component.last_test.ok ? 'success' : 'error'"
                :bordered="false"
              >
                上次：{{ component.last_test.ok ? '通过' : '失败' }}
              </NTag>
              <NTag v-else size="tiny" :bordered="false">未测试</NTag>
            </template>

            <p class="mb-12px mt-0 text-12px leading-18px op-65">{{ component.doc }}</p>

            <div v-for="field in component.fields" :key="field.name" class="mb-10px">
              <div class="mb-4px text-12px op-70">
                {{ field.label }}
                <NTooltip v-if="field.doc" trigger="hover">
                  <template #trigger>
                    <span class="ml-4px cursor-help underline decoration-dotted">说明</span>
                  </template>
                  {{ field.doc }}
                </NTooltip>
                <span class="ml-6px font-mono text-11px op-45">{{ field.name }}</span>
              </div>

              <NSwitch
                v-if="field.kind === 'bool'"
                :value="fieldBool(component.key, field.name)"
                @update:value="value => setField(component.key, field.name, value)"
              />
              <NInputNumber
                v-else-if="field.kind === 'int'"
                class="w-full"
                :value="fieldNumber(component.key, field.name)"
                :show-button="false"
                :placeholder="field.placeholder || '未设置'"
                @update:value="value => setField(component.key, field.name, value)"
              />
              <NInput
                v-else
                :value="fieldString(component.key, field.name)"
                :type="field.secret ? 'password' : 'text'"
                :show-password-on="field.secret ? 'click' : undefined"
                :placeholder="field.placeholder || '未设置'"
                clearable
                @update:value="value => setField(component.key, field.name, value)"
              />
            </div>

            <div class="mt-12px flex flex-wrap items-center gap-8px">
              <NButton size="small" type="primary" :loading="saving[component.key]" @click="saveComponent(component)">
                保存
              </NButton>
              <NButton size="small" :loading="testing[component.key]" @click="testOne(component, false)">
                测试连通
              </NButton>
              <NTooltip trigger="hover">
                <template #trigger>
                  <NButton size="small" quaternary :disabled="testing[component.key]" @click="testOne(component, true)">
                    用表单值测
                  </NButton>
                </template>
                用当前表单里的值做一次性探测（不落盘）
              </NTooltip>
            </div>

            <div v-if="component.last_test" class="mt-8px text-12px op-60">
              上次测试：{{ formatDateTime(component.last_test.at) }} ·
              {{ component.last_test.ok ? '通过' : '失败' }} ·
              {{ formatDuration(component.last_test.elapsed_ms) }}
            </div>

            <NAlert v-if="failure[component.key]" class="mt-8px" type="error" :bordered="false" :title="failure[component.key]" />

            <NAlert
              v-if="testView(component.key).visible"
              class="mt-8px"
              :type="testView(component.key).type"
              :bordered="false"
              :title="testView(component.key).title"
            >
              <div class="text-12px leading-20px">
                <div>
                  result.ok：<span class="font-mono">{{ testView(component.key).ok }}</span> · 耗时：{{
                    testView(component.key).elapsed
                  }}
                </div>
                <div>detail：{{ testView(component.key).detail }}</div>
                <div v-if="testView(component.key).info.length" class="mt-6px">
                  <div class="op-60">info：</div>
                  <div v-for="entry in testView(component.key).info" :key="entry.key" class="font-mono text-12px">
                    {{ entry.key }} = {{ entry.value }}
                  </div>
                </div>
              </div>
            </NAlert>
          </NCard>
        </NGi>
      </NGrid>
    </NSpin>

    <NCard :bordered="false" class="card-wrapper" title="服务地址">
      <template #header-extra>
        <NButton size="tiny" quaternary :loading="servicesLoading" @click="loadServices">刷新</NButton>
      </template>

      <NEmpty v-if="!services.length && !servicesLoading" size="small" description="没有读到服务" class="py-24px" />

      <div v-else class="overflow-x-auto">
        <table class="svc-table w-full text-13px">
          <thead>
            <tr>
              <th class="text-left">名称</th>
              <th class="text-left">地址</th>
              <th class="text-left">端口</th>
              <th class="text-left">类型</th>
              <th class="text-left">状态</th>
              <th class="text-left">说明</th>
              <th class="text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="service in services" :key="service.name">
              <td class="font-mono">{{ service.name }}</td>
              <td class="font-mono text-12px">{{ service.url || '—' }}</td>
              <td>{{ service.port }}</td>
              <td>
                <NTag size="tiny" :bordered="false" :type="service.kind === 'managed' ? 'info' : 'default'">
                  {{ service.kind }}
                </NTag>
              </td>
              <td>
                <span class="inline-block size-8px rd-full align-middle" :class="service.alive ? 'bg-#18a058' : 'bg-#d03050'" />
                <span class="ml-6px">{{ service.alive ? '存活' : '不可达' }}</span>
              </td>
              <td class="text-12px op-70">{{ service.note || '—' }}</td>
              <td class="text-right">
                <div class="flex flex-wrap justify-end gap-6px">
                  <NTooltip v-for="action in SERVICE_ACTIONS" :key="action" trigger="hover">
                    <template #trigger>
                      <span>
                        <NButton
                          size="tiny"
                          quaternary
                          :disabled="service.kind !== 'managed'"
                          :loading="actioning[service.name]"
                          @click="act(service, action)"
                        >
                          {{ ACTION_LABEL[action] }}
                        </NButton>
                      </span>
                    </template>
                    <span v-if="service.kind !== 'managed'">
                      {{ service.name }} 是外部依赖（kind={{ service.kind }}），控制台只能探活，不能启停
                    </span>
                    <span v-else>{{ ACTION_LABEL[action] }} {{ service.name }}</span>
                  </NTooltip>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </NCard>
  </NSpace>
</template>

<style scoped>
.svc-table {
  border-collapse: collapse;
}

.svc-table th {
  padding: 8px 10px;
  font-weight: 500;
  white-space: nowrap;
  border-bottom: 1px solid rgba(128, 128, 128, 0.24);
  opacity: 0.65;
}

.svc-table td {
  padding: 10px;
  vertical-align: middle;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
}
</style>
