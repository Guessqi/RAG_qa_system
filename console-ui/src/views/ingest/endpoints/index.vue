<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';
import { NAlert, NButton, NEmpty, NInput, NInputNumber, NModal, NSpin, NSwitch, NTooltip } from 'naive-ui';
import IconActivity from '~icons/lucide/activity';
import IconDatabase from '~icons/lucide/database';
import IconLayers from '~icons/lucide/layers';
import IconBox from '~icons/lucide/box';
import IconQueue from '~icons/lucide/list-tree';
import IconNetwork from '~icons/lucide/network';
import IconSettings from '~icons/lucide/settings-2';
import IconRefresh from '~icons/lucide/refresh-cw';
import IconPlus from '~icons/lucide/plus';
import IconSearch from '~icons/lucide/search';
import IconChip from '~icons/lucide/cpu';
import IconArrow from '~icons/lucide/arrow-up-right';
import IconServer from '~icons/lucide/server';
import IconClock from '~icons/lucide/clock-3';
import { useThemeStore } from '@/store/modules/theme';
import {
  type ComponentSpec, type ComponentTestResult, type ServiceAction, type ServiceInfo,
  errorText, fetchComponents, fetchServices, fetchServiceLog, runServiceAction,
  saveComponentValues, testAllComponents, testComponent
} from '@/service/api/ingest-console';
import { displayValue, formatDateTime, formatDuration } from '../_shared';

defineOptions({ name: 'IngestEndpoints' });

const router = useRouter();
const themeStore = useThemeStore();
const COMPONENT_META = {
  redis: { name: 'Redis', description: '缓存与临时状态存储', category: 'cache', icon: IconLayers, color: '#c96762', tint: '#fbedeb' },
  mysql: { name: 'MySQL', description: '文档元数据与业务数据存储', category: 'storage', icon: IconDatabase, color: '#5488a8', tint: '#eef5f9' },
  mq: { name: '消息队列', description: '异步任务分发与阶段间通信', category: 'queue', icon: IconQueue, color: '#8982b5', tint: '#f2f0fa' },
  registry: { name: '服务注册中心', description: '服务注册、发现与健康监测', category: 'service', icon: IconNetwork, color: '#658b80', tint: '#eff6f2' },
  image_storage: { name: '图片存储服务', description: '解析图片的上传与存储连接', category: 'storage', icon: IconBox, color: '#a37d53', tint: '#f8f3eb' }
};
function meta(component: ComponentSpec) {
  return COMPONENT_META[component.key as keyof typeof COMPONENT_META] || {
    name: component.title, description: component.doc, category: 'service',
    icon: IconServer, color: '#658b80', tint: '#eff6f2'
  };
}
const categories = [
  { key: 'all', label: '全部组件' }, { key: 'storage', label: '数据存储' },
  { key: 'cache', label: '缓存' }, { key: 'queue', label: '消息队列' }, { key: 'service', label: '其他服务' }
];
const category = ref('all');
const keyword = ref('');
const components = ref<ComponentSpec[]>([]);
const componentsLoading = ref(false);
const componentsError = ref('');
const drafts = reactive<Record<string, Record<string, unknown>>>({});
const saving = reactive<Record<string, boolean>>({});
const testing = reactive<Record<string, boolean>>({});
const results = reactive<Record<string, ComponentTestResult | null>>({});
const failure = reactive<Record<string, string>>({});
const testingAll = ref(false);
const summary = ref('');
const busy = computed(() => testingAll.value || Object.values(testing).some(Boolean) || Object.values(saving).some(Boolean));

function address(component: ComponentSpec) {
  const value = component.values;
  if (value.api_url || value.base_url) return String(value.api_url || value.base_url);
  if (value.host) return String(value.host) + (value.port ? ':' + String(value.port) : '');
  return '未配置';
}
function detail(component: ComponentSpec) {
  const value = component.values;
  if (component.key === 'redis') return { label: '数据库', value: 'DB ' + String(value.db ?? 0) };
  if (component.key === 'mysql') return { label: '数据库', value: String(value.database || '未指定') };
  if (component.key === 'mq') return { label: '队列类型', value: 'Redis Streams' };
  if (component.key === 'registry') return { label: '服务类型', value: String(value.kind || '未指定') };
  return { label: '用途', value: '图片上传接口' };
}
const visibleComponents = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  return components.value.filter(component => {
    const info = meta(component);
    return (category.value === 'all' || info.category === category.value) &&
      (!query || [info.name, component.key, address(component)].join(' ').toLowerCase().includes(query));
  });
});
const connected = computed(() => components.value.filter(component => results[component.key]?.ok === true).length);
const failed = computed(() => components.value.filter(component => results[component.key]?.ok === false).length);
const untested = computed(() => components.value.length - connected.value - failed.value);
const lastChecked = computed(() => {
  const times = Object.values(results).map(result => Date.parse(result?.at || '')).filter(Number.isFinite);
  return times.length ? formatDateTime(new Date(Math.max(...times)).toISOString()) : '尚未检测';
});
function status(key: string) {
  if (testing[key] || testingAll.value) return { kind: 'pending', text: '检测中' };
  const result = results[key];
  if (!result) return { kind: 'pending', text: '待检测' };
  return result.ok ? { kind: 'healthy', text: '已连接' } : { kind: 'error', text: '连接异常' };
}
function recordResult(key: string, result: ComponentTestResult) {
  results[key] = { ...result, at: result.at || new Date().toISOString() };
}

async function loadComponents() {
  componentsLoading.value = true;
  componentsError.value = '';
  try {
    const response = await fetchComponents();
    if (response.error || !response.data) {
      componentsError.value = response.error ? errorText(response.error) : '读取组件列表失败';
      return;
    }
    components.value = response.data.components || [];
    Object.keys(results).forEach(key => delete results[key]);
    components.value.forEach(component => {
      drafts[component.key] = { ...component.values };
      results[component.key] = component.last_test || null;
      failure[component.key] = '';
    });
  } catch (error) {
    componentsError.value = errorText(error);
  } finally {
    componentsLoading.value = false;
  }
}

const configOpen = ref(false);
const pickerOpen = ref(false);
const selectedKey = ref('');
const selected = computed(() => components.value.find(component => component.key === selectedKey.value));
const draftResult = ref<ComponentTestResult | null>(null);

function openConfig(component: ComponentSpec) {
  selectedKey.value = component.key;
  drafts[component.key] = { ...component.values };
  failure[component.key] = '';
  draftResult.value = null;
  pickerOpen.value = false;
  configOpen.value = true;
}
function setField(key: string, name: string, value: unknown) {
  drafts[key] ||= {};
  drafts[key][name] = value;
  draftResult.value = null;
}
function fieldString(key: string, name: string) {
  const value = drafts[key]?.[name];
  return value === null || value === undefined ? '' : String(value);
}
function fieldNumber(key: string, name: string): number | null {
  const value = drafts[key]?.[name];
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}
async function saveComponent(component: ComponentSpec) {
  saving[component.key] = true;
  failure[component.key] = '';
  try {
    const response = await saveComponentValues(component.key, drafts[component.key] || {});
    if (response.error || !response.data) {
      failure[component.key] = '保存失败：' + (response.error ? errorText(response.error) : '未知错误');
      return;
    }
    component.values = { ...response.data.values };
    drafts[component.key] = { ...response.data.values };
    component.last_test = null;
    results[component.key] = null;
    draftResult.value = null;
    summary.value = '';
    window.$message?.success(meta(component).name + ' 已保存，请重新检测连接');
    configOpen.value = false;
  } catch (error) {
    failure[component.key] = '保存失败：' + errorText(error);
  } finally {
    saving[component.key] = false;
  }
}
async function testOne(component: ComponentSpec, useDraft = false) {
  testing[component.key] = true;
  failure[component.key] = '';
  if (useDraft) draftResult.value = null;
  try {
    const response = await testComponent(component.key, useDraft ? drafts[component.key] : undefined);
    if (response.error || !response.data) {
      failure[component.key] = '测试请求失败：' + (response.error ? errorText(response.error) : '未知错误');
      return;
    }
    if (useDraft) draftResult.value = response.data.result;
    else {
      recordResult(component.key, response.data.result);
      summary.value = '';
    }
  } catch (error) {
    failure[component.key] = '测试请求失败：' + errorText(error);
  } finally {
    testing[component.key] = false;
  }
}
async function testAll() {
  testingAll.value = true;
  componentsError.value = '';
  summary.value = '';
  try {
    const response = await testAllComponents();
    if (response.error || !response.data) {
      componentsError.value = response.error ? errorText(response.error) : '检测请求失败';
      return;
    }
    const values = response.data.results || {};
    components.value.forEach(component => {
      if (values[component.key]) recordResult(component.key, values[component.key]);
    });
    const all = Object.values(values);
    summary.value = '检测完成：' + all.filter(item => item.ok).length + ' 个连接正常，' +
      all.filter(item => !item.ok).length + ' 个连接异常。';
  } catch (error) {
    componentsError.value = errorText(error);
  } finally {
    testingAll.value = false;
  }
}
const draftInfo = computed(() => Object.entries(draftResult.value?.info || {}).map(([key, value]) => ({ key, value: displayValue(value) })));

const services = ref<ServiceInfo[]>([]);
const servicesLoading = ref(false);
const servicesError = ref('');
const actioning = reactive<Record<string, boolean>>({});
const ACTION_LABEL: Record<ServiceAction, string> = { start: '启动', stop: '停止', restart: '重启' };
const SERVICE_ACTIONS: ServiceAction[] = ['start', 'stop', 'restart'];
const SERVICE_NAMES: Record<string, string> = { parse: '解析服务', filter: '过滤服务', chunk: '切片服务', embed: '向量化服务' };
const SERVICE_DESCRIPTIONS: Record<string, string> = {
  parse: '文件解析 · OCR · 图片理解', filter: '内容清洗 · 元数据过滤',
  chunk: '文本切片 · 结构化表格', embed: 'Embedding · 向量载荷生成'
};
async function loadServices() {
  servicesLoading.value = true;
  servicesError.value = '';
  try {
    const response = await fetchServices();
    if (response.error || !response.data) servicesError.value = response.error ? errorText(response.error) : '读取服务状态失败';
    else services.value = response.data.services || [];
  } catch (error) {
    servicesError.value = errorText(error);
  } finally {
    servicesLoading.value = false;
  }
}
async function act(service: ServiceInfo, action: ServiceAction) {
  actioning[service.name] = true;
  try {
    const response = await runServiceAction(service.name, action);
    if (response.error) window.$message?.error(ACTION_LABEL[action] + '失败：' + errorText(response.error));
    else window.$message?.success(service.name + ' 已' + ACTION_LABEL[action]);
    await loadServices();
  } catch (error) {
    window.$message?.error(errorText(error));
  } finally {
    actioning[service.name] = false;
  }
}
const logOpen = ref(false);
const logLoading = ref(false);
const logTitle = ref('');
const logText = ref('');
const logError = ref('');
let logRequest = 0;
async function showLog(service: ServiceInfo) {
  const request = ++logRequest;
  logTitle.value = (SERVICE_NAMES[service.name] || service.name) + ' · 日志';
  logOpen.value = true;
  logLoading.value = true;
  logText.value = '';
  logError.value = '';
  try {
    const response = await fetchServiceLog(service.name);
    if (request !== logRequest) return;
    if (response.error || !response.data) logError.value = response.error ? errorText(response.error) : '读取日志失败';
    else logText.value = response.data.text;
  } catch (error) {
    if (request === logRequest) logError.value = errorText(error);
  } finally {
    if (request === logRequest) logLoading.value = false;
  }
}

onMounted(() => {
  loadComponents();
  loadServices();
});
</script>

<template>
  <div class="components-page" :class="{ 'is-dark': themeStore.darkMode }">
    <header class="page-head">
      <div>
        <div class="eyebrow">INFRASTRUCTURE &amp; CONNECTIONS</div>
        <h1>组件接入</h1>
        <p class="subtitle">连接基础设施，让文档处理流程稳定运转。</p>
      </div>
      <div class="head-actions">
        <button class="ui-button" :disabled="busy || componentsLoading || !components.length" @click="testAll">
          <IconRefresh :class="{ spinning: testingAll }" />{{ testingAll ? '正在检测' : '检测全部连接' }}
        </button>
        <button class="ui-button primary" :disabled="componentsLoading || !components.length || busy" @click="pickerOpen = true">
          <IconPlus />配置组件
        </button>
      </div>
    </header>

    <NAlert v-if="componentsError" type="error" :bordered="false" class="page-alert">{{ componentsError }}</NAlert>
    <NAlert v-if="summary" :type="failed ? 'warning' : 'success'" :bordered="false" closable class="page-alert" @close="summary = ''">
      {{ summary }}
    </NAlert>

    <section class="overview" aria-label="组件连接概览" :aria-busy="componentsLoading">
      <div class="overview-heading">
        <div class="overview-title"><IconActivity />连接概览</div>
        <div class="overview-time">{{ componentsLoading ? '正在读取连接状态' : '最近检测：' + lastChecked }}</div>
      </div>
      <div class="stat"><div class="stat-label"><i class="dot healthy"></i>已连接</div><div class="stat-bottom"><strong>{{ connected }}</strong><span>最近检测通过</span></div></div>
      <div class="stat"><div class="stat-label"><i class="dot pending"></i>待检测</div><div class="stat-bottom"><strong>{{ untested }}</strong><span>尚无检测结果</span></div></div>
      <div class="stat"><div class="stat-label"><i class="dot error"></i>连接异常</div><div class="stat-bottom"><strong>{{ failed }}</strong><span>需要关注</span></div></div>
    </section>

    <section aria-label="基础组件">
      <div class="section-head">
        <h2>基础组件 <span class="count">{{ components.length }}</span></h2>
        <button class="quiet-button" :disabled="componentsLoading || busy || configOpen" @click="loadComponents">
          <IconRefresh :class="{ spinning: componentsLoading }" />刷新列表
        </button>
      </div>
      <div class="toolbar">
        <div class="category-tabs" aria-label="组件分类">
          <button v-for="item in categories" :key="item.key" :class="{ active: category === item.key }" :aria-pressed="category === item.key" @click="category = item.key">
            {{ item.label }}<span v-if="item.key === 'all'">{{ components.length }}</span>
          </button>
        </div>
        <div class="search-box"><IconSearch /><input v-model="keyword" aria-label="搜索组件名称或地址" placeholder="搜索组件名称或连接地址" /></div>
      </div>

      <NSpin :show="componentsLoading">
        <div class="component-grid">
          <article v-for="component in visibleComponents" :key="component.key" class="component-card">
            <div class="card-top">
              <div class="component-icon" :style="{ color: meta(component).color, background: meta(component).tint }">
                <component :is="meta(component).icon" />
              </div>
              <span class="status-badge" :class="status(component.key).kind"><i class="dot" :class="status(component.key).kind"></i>{{ status(component.key).text }}</span>
            </div>
            <h3>{{ meta(component).name }}</h3>
            <p class="description">{{ meta(component).description }}</p>
            <dl class="connection-details">
              <dt>连接地址</dt><dd class="mono" :title="address(component)">{{ address(component) }}</dd>
              <dt>{{ detail(component).label }}</dt><dd>{{ detail(component).value }}</dd>
            </dl>
            <div v-if="failure[component.key] || results[component.key]?.ok === false" class="connection-error" role="status">
              {{ failure[component.key] || results[component.key]?.detail }}
            </div>
            <div class="card-footer">
              <span class="latency" :class="{ error: results[component.key]?.ok === false }">
                <IconActivity />{{ results[component.key] ? formatDuration(results[component.key]?.elapsed_ms) : '尚未检测' }}
              </span>
              <div class="card-actions">
                <button class="text-button" :disabled="busy || componentsLoading" @click="testOne(component)">
                  {{ testing[component.key] || testingAll ? '检测中' : '测试连接' }}
                </button>
                <button class="text-button accent" :disabled="busy || componentsLoading" @click="openConfig(component)"><IconSettings />配置</button>
              </div>
            </div>
          </article>
          <div v-if="!visibleComponents.length && !componentsLoading" class="empty-state">
            <NEmpty :description="components.length ? '没有找到匹配的组件，试试其他关键词' : '暂无组件，请检查控制台后端连接'" />
          </div>
        </div>
      </NSpin>
    </section>

    <div class="model-callout">
      <div><IconChip /><span>OCR、视觉模型和嵌入模型已统一移至模型设置。</span></div>
      <button @click="router.push('/ingest/models')">前往模型设置<IconArrow /></button>
    </div>

    <section class="runtime">
      <div class="section-head">
        <h2>后端服务</h2>
        <button class="quiet-button" :disabled="servicesLoading" @click="loadServices"><IconRefresh :class="{ spinning: servicesLoading }" />刷新状态</button>
      </div>
      <NAlert v-if="servicesError" type="error" :bordered="false" class="page-alert">{{ servicesError }}</NAlert>
      <NSpin :show="servicesLoading">
        <div class="runtime-box">
          <table v-if="services.length">
            <thead><tr><th>服务名称</th><th>访问地址</th><th>运行状态</th><th>功能</th><th class="align-right">操作</th></tr></thead>
            <tbody>
              <tr v-for="service in services" :key="service.name">
                <td><div class="service-name"><IconServer /><div>{{ SERVICE_NAMES[service.name] || service.title || service.name }}<small>{{ service.name }}</small></div></div></td>
                <td class="mono">{{ service.url || '—' }}</td>
                <td><span class="service-status" :class="{ online: service.alive }"><i class="dot" :class="service.alive ? 'healthy' : 'error'"></i>{{ service.alive ? '运行中' : '不可达' }}</span></td>
                <td class="service-description">{{ SERVICE_DESCRIPTIONS[service.name] || service.note || '—' }}</td>
                <td>
                  <div class="service-actions">
                    <button class="text-button accent" @click="showLog(service)">查看日志</button>
                    <NTooltip v-for="action in SERVICE_ACTIONS" :key="action" trigger="hover">
                      <template #trigger>
                        <span><button class="text-button" :disabled="service.kind !== 'managed' || actioning[service.name] || servicesLoading" @click="act(service, action)">{{ actioning[service.name] ? '处理中' : ACTION_LABEL[action] }}</button></span>
                      </template>
                      {{ service.kind === 'managed' ? ACTION_LABEL[action] + ' ' + service.name : '外部服务，仅可查看状态，不能由控制台启停' }}
                    </NTooltip>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-else-if="!servicesLoading" class="empty-state"><NEmpty description="暂无服务状态" /></div>
        </div>
      </NSpin>
    </section>
    <footer class="page-footnote"><span><IconClock />连接状态以最近一次检测为准</span><span>组件连接与后端服务状态独立展示</span></footer>

    <NModal v-model:show="pickerOpen" preset="card" title="选择要配置的组件" class="endpoint-dialog" :style="{ width: '540px', maxWidth: 'calc(100vw - 32px)' }">
      <div class="component-picker">
        <button v-for="component in components" :key="component.key" @click="openConfig(component)">
          <span class="picker-icon" :style="{ color: meta(component).color, background: meta(component).tint }"><component :is="meta(component).icon" /></span>
          <span>{{ meta(component).name }}<small>{{ component.key }}</small></span><IconSettings />
        </button>
      </div>
    </NModal>

    <NModal v-model:show="configOpen" preset="card" :title="selected ? '配置 ' + meta(selected).name : '配置组件'" class="endpoint-dialog" :mask-closable="!busy" :close-on-esc="!busy" :closable="!busy" :style="{ width: '560px', maxWidth: 'calc(100vw - 32px)' }">
      <template v-if="selected">
        <p class="dialog-description">{{ selected.doc }}</p>
        <div v-for="field in selected.fields" :key="field.name" class="config-field">
          <label class="field-label" :for="'component-field-' + field.name">{{ field.label }}</label>
          <NSwitch v-if="field.kind === 'bool'" :id="'component-field-' + field.name" :value="drafts[selected.key]?.[field.name] === true" :disabled="busy" @update:value="value => selected && setField(selected.key, field.name, value)" />
          <NInputNumber v-else-if="field.kind === 'int'" :id="'component-field-' + field.name" :value="fieldNumber(selected.key, field.name)" :disabled="busy" :show-button="false" :placeholder="field.placeholder || '未设置'" @update:value="value => selected && setField(selected.key, field.name, value)" />
          <NInput v-else :id="'component-field-' + field.name" :value="fieldString(selected.key, field.name)" :type="field.secret ? 'password' : 'text'" :show-password-on="field.secret ? 'click' : undefined" :disabled="busy" :placeholder="field.placeholder || '未设置'" clearable @update:value="value => selected && setField(selected.key, field.name, value)" />
          <p v-if="field.doc" class="field-help">{{ field.doc }}</p>
        </div>
        <NAlert v-if="failure[selected.key]" type="error" :bordered="false" class="dialog-result">{{ failure[selected.key] }}</NAlert>
        <NAlert v-if="draftResult" :type="draftResult.ok ? 'success' : 'error'" :title="draftResult.ok ? '连接测试通过' : '连接测试未通过'" :bordered="false" class="dialog-result">
          <div>{{ draftResult.detail }}</div>
          <div class="field-help">耗时 {{ formatDuration(draftResult.elapsed_ms) }} · 使用当前表单值，尚未保存</div>
          <details v-if="draftInfo.length" class="test-details"><summary>检测详情</summary><div v-for="entry in draftInfo" :key="entry.key"><b>{{ entry.key }}</b>：{{ entry.value }}</div></details>
        </NAlert>
        <div class="dialog-actions">
          <NButton :disabled="busy" @click="configOpen = false">取消</NButton>
          <NButton :loading="testing[selected.key]" :disabled="busy && !testing[selected.key]" @click="testOne(selected, true)">测试表单连接</NButton>
          <NButton color="#087f72" :loading="saving[selected.key]" :disabled="busy && !saving[selected.key]" @click="saveComponent(selected)">保存配置</NButton>
        </div>
      </template>
    </NModal>

    <NModal v-model:show="logOpen" preset="card" :title="logTitle" class="endpoint-dialog" :style="{ width: '850px', maxWidth: 'calc(100vw - 32px)' }">
      <NSpin :show="logLoading">
        <NAlert v-if="logError" type="error" :bordered="false">{{ logError }}</NAlert>
        <pre v-else class="log-output">{{ logText || (logLoading ? '正在读取…' : '暂无日志') }}</pre>
      </NSpin>
    </NModal>
  </div>
</template>

<style scoped>
.components-page {
  --page-bg: #f5f7f8;
  --paper: #fff;
  --ink: #182b35;
  --muted: #839099;
  --line: #e8edef;
  --teal: #087f72;
  --soft: #eaf6f2;
  --inset: #f8fafb;
  --green: #438f73;
  --error: #c0765e;
  min-height: 100%;
  padding: 28px 30px 22px;
  color: var(--ink);
  background: var(--page-bg);
  border-radius: 12px;
}
.components-page.is-dark {
  --page-bg: #161f23;
  --paper: #202b30;
  --ink: #e1eaed;
  --muted: #9aaab1;
  --line: #344148;
  --teal: #75c6b5;
  --soft: #233e36;
  --inset: #19252a;
  --green: #84c8a9;
  --error: #e2a28a;
}
.components-page button { font: inherit; cursor: pointer; }
.components-page button:disabled { cursor: not-allowed; opacity: .5; }
.components-page button:focus-visible, .search-box:focus-within { outline: 2px solid #80baad; outline-offset: 3px; }
.page-head { display: flex; justify-content: space-between; align-items: center; gap: 24px; margin-bottom: 27px; }
.eyebrow { font-size: 10px; letter-spacing: 2px; color: var(--muted); font-weight: 600; margin-bottom: 9px; }
.page-head h1 { font-size: 27px; font-weight: 650; letter-spacing: -.8px; margin: 0 0 9px; }
.subtitle { font-size: 12px; color: var(--muted); margin: 0; line-height: 1.8; }
.head-actions { display: flex; gap: 10px; }
.ui-button { display: inline-flex; align-items: center; justify-content: center; gap: 7px; border: 1px solid var(--line); background: var(--paper); color: var(--ink); padding: 10px 14px; border-radius: 7px; font-size: 12px !important; white-space: nowrap; transition: .18s; }
.ui-button svg { width: 15px; height: 15px; }
.ui-button:hover { border-color: #9ec7ba; }
.ui-button.primary { color: #fff; background: #087f72; border-color: #087f72; box-shadow: 0 3px 7px #087f7212; }
.ui-button.primary:hover { background: #066e63; }
.page-alert { margin-bottom: 18px; }
.overview { display: grid; grid-template-columns: 1.35fr 1fr 1fr 1fr; gap: 20px; background: var(--paper); border: 1px solid var(--line); border-radius: 11px; padding: 24px 25px; margin-bottom: 30px; }
.overview-title { display: flex; align-items: center; gap: 8px; font-size: 13px; font-weight: 600; }
.overview-title svg { width: 18px; height: 18px; color: var(--teal); }
.overview-time { color: var(--muted); font-size: 10px; margin-top: 12px; line-height: 1.7; }
.stat { padding-left: 25px; border-left: 1px solid var(--line); }
.stat-label { font-size: 11px; color: var(--muted); display: flex; align-items: center; gap: 7px; }
.dot { display: inline-block; width: 5px; height: 5px; border-radius: 50%; background: #3d9d80; flex-shrink: 0; }
.dot.pending { background: #c9a56b; }
.dot.error { background: #d27d68; }
.stat-bottom { display: flex; align-items: baseline; gap: 11px; margin-top: 6px; }
.stat-bottom strong { font-size: 29px; font-weight: 550; letter-spacing: -1px; }
.stat-bottom span { color: var(--muted); font-size: 10px; }
.section-head { display: flex; align-items: center; justify-content: space-between; gap: 14px; margin-bottom: 17px; }
.section-head h2 { display: flex; align-items: center; gap: 9px; font-size: 15px; font-weight: 600; margin: 0; }
.count { background: var(--line); color: var(--muted); border-radius: 4px; font-size: 10px; padding: 2px 6px; font-weight: 400; }
.quiet-button { display: inline-flex; align-items: center; gap: 6px; padding: 3px 0; color: var(--muted); border: 0; background: none; font-size: 11px !important; }
.quiet-button svg { width: 13px; height: 13px; }
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 20px; }
.category-tabs { display: flex; gap: 4px; flex-wrap: wrap; }
.category-tabs button { padding: 8px 12px; border: 0; background: transparent; color: var(--muted); border-radius: 6px; font-size: 11px; }
.category-tabs button.active { background: var(--soft); color: var(--teal); font-weight: 600; }
.category-tabs button span { font-size: 9px; margin-left: 6px; opacity: .65; }
.search-box { width: 230px; display: flex; align-items: center; gap: 8px; border: 1px solid var(--line); border-radius: 7px; background: var(--paper); padding: 0 11px; }
.search-box svg { width: 14px; height: 14px; color: var(--muted); }
.search-box input { width: 100%; min-width: 0; background: transparent; color: var(--ink); height: 35px; font-size: 11px; border: 0; outline: 0; }
.search-box input::placeholder { color: var(--muted); }
.component-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 18px; }
.component-card { min-width: 0; background: var(--paper); border: 1px solid var(--line); border-radius: 10px; padding: 21px 21px 0; transition: transform .18s, box-shadow .18s, border-color .18s; }
.component-card:hover { transform: translateY(-2px); box-shadow: 0 6px 22px #163e3210; border-color: #b7d1c8; }
.card-top { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.component-icon { display: grid; place-items: center; width: 41px; height: 41px; border-radius: 10px; }
.component-icon svg { width: 23px; height: 23px; }
.status-badge { display: inline-flex; align-items: center; gap: 6px; padding: 4px 7px; border-radius: 4px; font-size: 10px; background: var(--soft); color: var(--green); white-space: nowrap; }
.status-badge.pending { background: #bc8d3e10; color: #a38b56; }
.status-badge.error { background: #d66b5610; color: var(--error); }
.component-card h3 { font-size: 16px; font-weight: 600; margin: 17px 0 6px; }
.description { font-size: 11px; color: var(--muted); margin: 0 0 21px; line-height: 1.6; }
.connection-details { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 9px; background: var(--inset); border-radius: 6px; padding: 12px; margin: 0; font-size: 11px; }
.connection-details dt { color: var(--muted); }
.connection-details dd { min-width: 0; margin: 0; text-align: right; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; color: var(--ink); opacity: .78; }
.mono { font-family: 'Cascadia Code', Consolas, monospace; }
.card-footer { display: flex; justify-content: space-between; align-items: center; gap: 8px; min-height: 49px; border-top: 1px solid var(--line); margin-top: 20px; }
.latency { font-size: 10px; color: var(--muted); display: flex; align-items: center; gap: 5px; }
.latency svg { width: 12px; height: 12px; }
.latency.error { color: var(--error); }
.card-actions { display: flex; gap: 14px; }
.text-button { display: inline-flex; align-items: center; gap: 4px; border: 0; background: none; color: var(--muted); padding: 6px 0; font-size: 11px !important; white-space: nowrap; }
.text-button.accent { color: var(--teal); font-weight: 550; }
.text-button svg { width: 12px; height: 12px; }
.text-button:hover:not(:disabled) { color: var(--teal); }
.connection-error { margin-top: 12px; font-size: 11px; color: var(--error); line-height: 1.6; overflow-wrap: anywhere; }
.empty-state { grid-column: 1 / -1; padding: 45px 20px; }
.model-callout { display: flex; justify-content: space-between; align-items: center; gap: 16px; margin-top: 18px; padding: 15px 18px; background: var(--soft); border: 1px solid #91b7a724; border-radius: 8px; color: var(--muted); font-size: 11px; }
.model-callout > div { display: flex; align-items: center; gap: 9px; }
.model-callout svg { width: 17px; height: 17px; flex-shrink: 0; color: var(--teal); }
.model-callout button { display: flex; align-items: center; gap: 4px; color: var(--teal); background: none; border: 0; font-size: 11px; white-space: nowrap; }
.model-callout button svg { width: 14px; height: 14px; }
.runtime { margin-top: 32px; }
.runtime-box { border: 1px solid var(--line); border-radius: 9px; background: var(--paper); overflow: auto; }
.runtime table { width: 100%; border-collapse: collapse; text-align: left; font-size: 11px; }
.runtime th { background: var(--inset); color: var(--muted); font-weight: 400; padding: 13px 18px; white-space: nowrap; }
.runtime td { padding: 15px 18px; border-top: 1px solid var(--line); }
.align-right { text-align: right; }
.service-name { display: flex; align-items: center; gap: 9px; white-space: nowrap; }
.service-name svg { width: 16px; height: 16px; color: var(--muted); }
.service-name small { display: block; margin-top: 3px; font-size: 9px; color: var(--muted); }
.runtime td.mono { color: var(--muted); font-size: 10px; white-space: nowrap; }
.service-status { display: inline-flex; align-items: center; gap: 6px; color: var(--error); font-size: 10px; white-space: nowrap; }
.service-status.online { color: var(--green); }
.service-description { color: var(--muted); font-size: 10px; }
.service-actions { display: flex; align-items: center; justify-content: flex-end; gap: 11px; }
.page-footnote { display: flex; justify-content: space-between; gap: 12px; font-size: 10px; color: var(--muted); margin-top: 21px; }
.page-footnote span { display: flex; align-items: center; gap: 5px; }
.page-footnote svg { width: 12px; height: 12px; }
.endpoint-dialog .dialog-description { color: #81909a; font-size: 12px; line-height: 1.8; margin: 0 0 20px; }
.config-field { margin-bottom: 16px; }
.field-label { display: block; margin-bottom: 7px; font-size: 12px; font-weight: 500; }
.field-help { margin: 5px 0 0; color: #8c9aa2; font-size: 11px; line-height: 1.7; }
.dialog-result { margin-top: 16px; }
.dialog-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 9px; padding-top: 20px; }
.test-details { font-size: 11px; margin-top: 10px; line-height: 1.8; overflow-wrap: anywhere; }
.test-details summary { cursor: pointer; color: #81909a; }
.component-picker { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.component-picker button { display: flex; align-items: center; gap: 10px; border: 1px solid #879b9b2b; border-radius: 8px; padding: 14px 12px; cursor: pointer; text-align: left; background: transparent; color: inherit; }
.component-picker button:hover { border-color: #80baad; }
.picker-icon { display: grid; place-items: center; width: 34px; height: 34px; border-radius: 8px; }
.picker-icon svg { width: 19px; height: 19px; }
.component-picker small { display: block; font-size: 10px; color: #8c9aa2; margin-top: 4px; }
.component-picker button > svg { width: 13px; margin-left: auto; color: #8c9aa2; }
.log-output { min-height: 100px; max-height: 60vh; overflow: auto; background: #15252c; color: #d4e1e7; padding: 17px; border-radius: 7px; font-size: 11px; line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
.spinning { animation: rotate 1s linear infinite; }
@keyframes rotate { to { transform: rotate(360deg); } }
@media (min-width: 1600px) { .components-page { padding: 35px 38px 25px; } .component-grid { gap: 22px; } .component-card { padding: 25px 25px 0; } .card-footer { min-height: 54px; } }
@media (max-width: 1200px) { .component-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } .overview { gap: 12px; padding: 20px; } .stat { padding-left: 16px; } .stat-bottom span { display: none; } .toolbar { align-items: stretch; flex-direction: column; } .search-box { width: 100%; } }
@media (max-width: 700px) {
  .components-page { padding: 20px 16px; }
  .page-head { flex-direction: column; align-items: flex-start; gap: 18px; }
  .page-head h1 { font-size: 24px; }
  .overview { grid-template-columns: repeat(3, 1fr); }
  .overview-heading { grid-column: 1 / -1; display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 8px; }
  .overview-time { margin: 0; }
  .stat { border: 0; padding: 0; }
  .component-grid { grid-template-columns: 1fr; }
  .category-tabs { gap: 0; }
  .category-tabs button { padding: 8px 9px; }
  .model-callout { align-items: flex-start; }
  .model-callout > div { line-height: 1.8; align-items: flex-start; }
  .runtime table { min-width: 760px; }
  .page-footnote { font-size: 9px; flex-wrap: wrap; }
}
@media (max-width: 420px) { .component-picker { grid-template-columns: 1fr; } }
@media (prefers-reduced-motion: reduce) { .component-card, .ui-button { transition: none; } .spinning { animation: none; } }
</style>
