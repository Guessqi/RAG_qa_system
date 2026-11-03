<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { NAlert, NButton, NEmpty, NInput, NInputNumber, NModal, NSelect, NSpin } from 'naive-ui';
import IconActivity from '~icons/lucide/activity';
import IconLayers from '~icons/lucide/layers';
import IconChip from '~icons/lucide/cpu';
import IconScan from '~icons/lucide/scan-line';
import IconSettings from '~icons/lucide/settings-2';
import IconRefresh from '~icons/lucide/refresh-cw';
import IconPlus from '~icons/lucide/plus';
import IconSearch from '~icons/lucide/search';
import IconPlug from '~icons/lucide/plug';
import IconArrow from '~icons/lucide/arrow-up-right';
import IconClock from '~icons/lucide/clock-3';
import { useThemeStore } from '@/store/modules/theme';
import {
  type ComponentTestResult, type ModelConnection, type ModelDraft,
  errorText, fetchModelConnections, saveModelConnection, testModelConnection
} from '@/service/api/ingest-console';
import { displayValue, formatDateTime, formatDuration } from '../_shared';

defineOptions({ name: 'IngestModels' });

const router = useRouter();
const themeStore = useThemeStore();
const MODEL_META = {
  ocr: { name: 'OCR 文字识别', description: '提取文档文字、表格与版面结构', icon: IconScan, color: '#668aa5', tint: '#eef3f8' },
  vlm: { name: '视觉模型', description: '理解图片内容、图表语义与场景', icon: IconChip, color: '#8982b5', tint: '#f2f0fa' },
  embedding: { name: '嵌入模型', description: '将文档切片转为语义检索向量', icon: IconLayers, color: '#658b80', tint: '#eff6f2' }
};
const categories = [
  { key: 'all', label: '全部模型' }, { key: 'ocr', label: '文字识别' },
  { key: 'vlm', label: '视觉理解' }, { key: 'embedding', label: '嵌入向量' }
];
const protocolNames = { ollama: 'Ollama', openai: 'OpenAI 兼容', pp_structure: 'PP-Structure 兼容' };
const modes = [{ label: '本地部署（IP / 服务地址）', value: 'local' }, { label: 'API Key 调用', value: 'api_key' }];
const protocols = [{ label: 'Ollama', value: 'ollama' }, { label: 'OpenAI 兼容（vLLM / Xinference 等）', value: 'openai' }];
const ocrProtocols = [{ label: '结构化 OCR（PP-Structure 兼容）', value: 'pp_structure' }];
const keyHeaders = [
  { label: 'Authorization: Bearer <API Key>', value: 'Authorization' },
  { label: 'X-API-Key: <API Key>', value: 'X-API-Key' },
  { label: 'api-key: <API Key>', value: 'api-key' }
];

const models = ref<ModelConnection[]>([]);
const loading = ref(false);
const error = ref('');
const category = ref('all');
const keyword = ref('');
const saving = reactive<Record<string, boolean>>({});
const testing = reactive<Record<string, boolean>>({});
const messages = reactive<Record<string, string>>({});
const results = reactive<Record<string, ComponentTestResult | null>>({});
const restart = reactive<Record<string, string>>({});
const busy = computed(() => Object.values(saving).some(Boolean) || Object.values(testing).some(Boolean));
const connected = computed(() => models.value.filter(model => results[model.key]?.ok === true).length);
const failed = computed(() => models.value.filter(model => results[model.key]?.ok === false).length);
const untested = computed(() => models.value.length - connected.value - failed.value);
const lastChecked = computed(() => {
  const times = Object.values(results).map(result => Date.parse(result?.at || '')).filter(Number.isFinite);
  return times.length ? formatDateTime(new Date(Math.max(...times)).toISOString()) : '尚未检测';
});
const visibleModels = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  return models.value.filter(model =>
    (category.value === 'all' || model.key === category.value) &&
    (!query || [MODEL_META[model.key].name, model.model, model.base_url, protocolNames[model.protocol]].join(' ').toLowerCase().includes(query))
  );
});
const restartNotices = computed(() => Object.entries(restart).filter(([, value]) => value).map(([key, value]) => ({ key, value })));
function status(key: string) {
  if (testing[key]) return { kind: 'pending', text: '检测中' };
  const result = results[key];
  if (!result) return { kind: 'pending', text: '待检测' };
  return result.ok ? { kind: 'healthy', text: '连接通过' } : { kind: 'error', text: '连接异常' };
}

const configOpen = ref(false);
const pickerOpen = ref(false);
const editing = ref<ModelDraft | null>(null);
const draftResult = ref<ComponentTestResult | null>(null);
const draftInfo = computed(() => Object.entries(draftResult.value?.info || {}).map(([key, value]) => ({ key, value: displayValue(value) })));
watch(editing, () => { draftResult.value = null; }, { deep: true });

async function load() {
  loading.value = true;
  error.value = '';
  try {
    const response = await fetchModelConnections();
    if (response.error || !response.data) error.value = response.error ? errorText(response.error) : '读取模型设置失败';
    else {
      const order = ['ocr', 'vlm', 'embedding'];
      models.value = response.data.models.sort((a, b) => order.indexOf(a.key) - order.indexOf(b.key));
      Object.keys(results).forEach(key => delete results[key]);
      Object.keys(messages).forEach(key => delete messages[key]);
    }
  } catch (caught) {
    error.value = errorText(caught);
  } finally {
    loading.value = false;
  }
}
function openConfig(model: ModelConnection) {
  editing.value = { ...model, api_key: '', clear_api_key: false };
  messages[model.key] = '';
  draftResult.value = null;
  pickerOpen.value = false;
  configOpen.value = true;
}
function changeMode(draft: ModelDraft, mode: 'local' | 'api_key') {
  draft.mode = mode;
  draft.protocol = draft.key === 'ocr' ? 'pp_structure' : mode === 'api_key' ? 'openai' : 'ollama';
  draft.base_url = '';
  draft.model = '';
  draft.api_key = '';
  draftResult.value = null;
}
function values(draft: ModelDraft): Record<string, unknown> {
  return {
    mode: draft.mode, protocol: draft.protocol, base_url: draft.base_url, model: draft.model,
    api_key: draft.api_key, clear_api_key: draft.clear_api_key,
    timeout_s: draft.timeout_s, dim: draft.dim, api_key_header: draft.api_key_header
  };
}
async function save(draft: ModelDraft) {
  saving[draft.key] = true;
  messages[draft.key] = '';
  try {
    const response = await saveModelConnection(draft.key, values(draft));
    if (response.error || !response.data) messages[draft.key] = response.error ? errorText(response.error) : '保存失败';
    else {
      const index = models.value.findIndex(model => model.key === draft.key);
      if (index >= 0) models.value[index] = response.data.model;
      results[draft.key] = null;
      restart[draft.key] = MODEL_META[draft.key].name + '已保存。重启 ' + response.data.restart_required.join('、') +
        ' 服务后生效；统一启动时，请按 Ctrl+C 后重新执行 python run.py。';
      draft.api_key = '';
      draftResult.value = null;
      configOpen.value = false;
      window.$message?.success(draft.title + ' 已保存');
    }
  } catch (caught) {
    messages[draft.key] = errorText(caught);
  } finally {
    saving[draft.key] = false;
  }
}
async function test(model: ModelConnection, useDraft = false) {
  testing[model.key] = true;
  messages[model.key] = '';
  if (useDraft) draftResult.value = null;
  try {
    // 卡片只测试已保存配置；弹窗可测试未保存的表单值。
    const response = await testModelConnection(model.key, useDraft ? values(model as ModelDraft) : { timeout_s: model.timeout_s });
    if (response.error || !response.data) messages[model.key] = response.error ? errorText(response.error) : '连接测试失败';
    else if (useDraft) draftResult.value = response.data.result;
    else results[model.key] = { ...response.data.result, at: new Date().toISOString() };
  } catch (caught) {
    messages[model.key] = errorText(caught);
  } finally {
    testing[model.key] = false;
  }
}
onMounted(load);
</script>

<template>
  <div class="models-page" :class="{ 'is-dark': themeStore.darkMode }">
    <header class="page-head">
      <div>
        <div class="eyebrow">MODELS &amp; CONNECTIONS</div>
        <h1>模型设置</h1>
        <p class="subtitle">连接识别、理解与向量模型，为文档处理链路提供智能能力。</p>
      </div>
      <div class="head-actions">
        <button class="ui-button" :disabled="loading || busy || configOpen" @click="load"><IconRefresh :class="{ spinning: loading }" />刷新配置</button>
        <button class="ui-button primary" :disabled="loading || busy || !models.length" @click="pickerOpen = true"><IconPlus />配置模型</button>
      </div>
    </header>

    <NAlert v-if="error" type="error" :bordered="false" class="page-alert">{{ error }}</NAlert>
    <NAlert v-for="notice in restartNotices" :key="notice.key" type="warning" :bordered="false" closable class="page-alert" @close="restart[notice.key] = ''">{{ notice.value }}</NAlert>

    <section class="overview" aria-label="模型连接概览" :aria-busy="loading">
      <div class="overview-heading">
        <div class="overview-title"><IconActivity />接入概览</div>
        <div class="overview-time">{{ loading ? '正在读取配置' : '本次会话最近检测：' + lastChecked }}</div>
      </div>
      <div class="stat"><div class="stat-label"><i class="dot healthy"></i>连接通过</div><div class="stat-bottom"><strong>{{ connected }}</strong><span>本次检测通过</span></div></div>
      <div class="stat"><div class="stat-label"><i class="dot pending"></i>待检测</div><div class="stat-bottom"><strong>{{ untested }}</strong><span>尚无检测结果</span></div></div>
      <div class="stat"><div class="stat-label"><i class="dot error"></i>连接异常</div><div class="stat-bottom"><strong>{{ failed }}</strong><span>需要关注</span></div></div>
    </section>

    <section aria-label="文档处理模型">
      <div class="section-head"><h2>文档处理模型 <span class="count">{{ models.length }}</span></h2><span class="section-note">本地部署 / API Key 两种接入方式</span></div>
      <div class="toolbar">
        <div class="category-tabs" aria-label="模型分类">
          <button v-for="item in categories" :key="item.key" :class="{ active: category === item.key }" :aria-pressed="category === item.key" @click="category = item.key">{{ item.label }}<span v-if="item.key === 'all'">{{ models.length }}</span></button>
        </div>
        <div class="search-box"><IconSearch /><input v-model="keyword" aria-label="搜索模型或服务地址" placeholder="搜索模型名称或服务地址" /></div>
      </div>
      <NSpin :show="loading">
        <div class="model-grid">
          <article v-for="model in visibleModels" :key="model.key" class="model-card">
            <div class="card-top">
              <div class="model-icon" :style="{ color: MODEL_META[model.key].color, background: MODEL_META[model.key].tint }"><component :is="MODEL_META[model.key].icon" /></div>
              <span class="status-badge" :class="status(model.key).kind" :title="results[model.key]?.detail"><i class="dot" :class="status(model.key).kind"></i>{{ status(model.key).text }}</span>
            </div>
            <h3>{{ MODEL_META[model.key].name }}</h3>
            <p class="description">{{ MODEL_META[model.key].description }}</p>
            <dl class="connection-details">
              <dt>调用方式</dt><dd><span class="mode-pill">{{ model.mode === 'local' ? '本地部署' : 'API Key' }}</span></dd>
              <dt>服务协议</dt><dd>{{ protocolNames[model.protocol] }}</dd>
              <dt>服务地址</dt><dd class="mono" :title="model.base_url">{{ model.base_url || '未配置' }}</dd>
              <dt>{{ model.key === 'ocr' ? '模型部署' : '模型名称' }}</dt><dd :title="model.model">{{ model.key === 'ocr' ? '由识别服务端指定' : model.model || '未配置' }}</dd>
              <dt>API Key</dt><dd>{{ model.api_key_configured ? '已配置 · 密钥已隐藏' : model.mode === 'api_key' ? '未配置' : '未设置' }}</dd>
            </dl>
            <div v-if="messages[model.key] || results[model.key]?.ok === false" class="connection-error" role="status">{{ messages[model.key] || results[model.key]?.detail }}</div>
            <div class="card-footer">
              <span class="latency" :class="{ error: results[model.key]?.ok === false }"><IconActivity />{{ results[model.key] ? formatDuration(results[model.key]?.elapsed_ms) : '尚未检测' }}</span>
              <div class="card-actions">
                <button class="text-button" :disabled="busy || loading" @click="test(model)">{{ testing[model.key] ? '检测中' : '测试连接' }}</button>
                <button class="text-button accent" :disabled="busy || loading" @click="openConfig(model)"><IconSettings />配置</button>
              </div>
            </div>
          </article>
          <div v-if="!visibleModels.length && !loading" class="empty-state"><NEmpty :description="models.length ? '没有找到匹配的模型，试试其他关键词' : '暂无模型配置，请检查控制台后端'" /></div>
        </div>
      </NSpin>
    </section>

    <section class="connection-guide" aria-label="模型连接说明">
      <div><IconActivity /><h2>检测范围</h2></div>
      <p>嵌入、视觉模型读取模型列表，检查连接、鉴权与模型名称；OCR 会提交一张小型测试图片，检查结构化接口。连接通过不代表实际文档识别效果或向量维度已经验证。</p>
    </section>
    <div class="component-callout"><div><IconPlug /><span>Redis、MySQL、消息队列与对象存储，在组件接入中独立管理。</span></div><button @click="router.push('/ingest/endpoints')">前往组件接入<IconArrow /></button></div>
    <footer class="page-footnote"><span><IconClock />保存后需重启相关服务生效</span><span>密钥由后端保存，不在配置响应中回传明文</span></footer>

    <NModal v-model:show="pickerOpen" preset="card" title="选择要配置的模型" class="model-dialog" :style="{ width: '540px', maxWidth: 'calc(100vw - 32px)' }">
      <div class="model-picker">
        <button v-for="model in models" :key="model.key" @click="openConfig(model)">
          <span class="picker-icon" :style="{ color: MODEL_META[model.key].color, background: MODEL_META[model.key].tint }"><component :is="MODEL_META[model.key].icon" /></span>
          <span>{{ MODEL_META[model.key].name }}<small>{{ model.key }}</small></span><IconSettings />
        </button>
      </div>
    </NModal>

    <NModal v-model:show="configOpen" preset="card" :title="editing ? '配置 ' + MODEL_META[editing.key].name : '配置模型'" class="model-dialog" :mask-closable="!busy" :close-on-esc="!busy" :closable="!busy" :style="{ width: '580px', maxWidth: 'calc(100vw - 32px)' }">
      <template v-if="editing">
        <p class="dialog-description">{{ MODEL_META[editing.key].description }}。选择调用方式后，填写对应的连接信息。</p>
        <div class="config-field"><label class="field-label" for="model-mode">调用方式</label><NSelect id="model-mode" :value="editing.mode" :options="modes" :disabled="busy" @update:value="value => editing && changeMode(editing, value)" /></div>
        <div v-if="editing.mode === 'local'" class="config-field"><label class="field-label" for="model-protocol">服务协议</label><NSelect id="model-protocol" v-model:value="editing.protocol" :options="editing.key === 'ocr' ? ocrProtocols : protocols" :disabled="busy" /></div>
        <div class="config-field">
          <label class="field-label" for="model-address">{{ editing.key === 'ocr' ? 'OCR 完整接口地址' : editing.mode === 'local' ? '服务地址（IP + 端口）' : 'API 基址' }}</label>
          <NInput id="model-address" v-model:value="editing.base_url" :disabled="busy" :placeholder="editing.key === 'ocr' ? 'http://192.168.1.10:8001/ocr_structure' : editing.protocol === 'ollama' ? 'http://192.168.1.10:11434' : 'https://供应商域名/v1'" />
          <p class="field-help">{{ editing.key === 'ocr' ? '填写完整识别地址，兼容 file 上传和 PP-Structure 结构化响应。' : '填写基址，不附加 /embeddings 或 /chat/completions。' }}</p>
        </div>
        <div v-if="editing.key !== 'ocr'" class="config-field"><label class="field-label" for="model-name">模型名称</label><NInput id="model-name" v-model:value="editing.model" :disabled="busy" placeholder="填写服务中实际存在的模型名称" /></div>
        <NAlert v-else type="info" :bordered="false" class="dialog-result">OCR 模型由服务端部署，保留文字、坐标、表格与版面结构。供应商专有格式需要对应适配。</NAlert>
        <div v-if="editing.protocol === 'openai' || editing.key === 'ocr'" class="config-field">
          <label class="field-label" for="model-key">API Key <span v-if="editing.api_key_configured" class="key-state">已配置</span></label>
          <NInput id="model-key" v-model:value="editing.api_key" :disabled="busy" type="password" show-password-on="click" :placeholder="editing.api_key_configured ? '留空保持已保存密钥' : editing.mode === 'api_key' ? '请输入 API Key' : '本地服务无鉴权时可留空'" />
          <div class="key-hint"><span class="field-help">密钥仅由后端保存，不回传明文。</span><NButton v-if="editing.api_key_configured" size="tiny" quaternary :disabled="busy" @click="editing.clear_api_key = !editing.clear_api_key">{{ editing.clear_api_key ? '取消清除密钥' : '保存时清除密钥' }}</NButton></div>
          <p v-if="editing.clear_api_key" class="clear-key-note">保存时将清除已保存密钥；API Key 模式须提供有效密钥。</p>
        </div>
        <div v-if="editing.key === 'ocr'" class="config-field"><label class="field-label" for="model-key-header">API Key 请求头</label><NSelect id="model-key-header" v-model:value="editing.api_key_header" :options="keyHeaders" :disabled="busy" /></div>
        <div class="config-field"><label class="field-label" for="model-timeout">请求超时（秒）</label><NInputNumber id="model-timeout" v-model:value="editing.timeout_s" :disabled="busy" :min="1" :max="1800" /></div>
        <NAlert v-if="editing.key === 'embedding'" type="info" :bordered="false" class="dialog-result">当前向量契约要求 1024 维，请选择输出维度匹配的模型。</NAlert>
        <NAlert v-if="editing.key === 'ocr'" type="info" :bordered="false" class="dialog-result">测试连接会向该 OCR 地址提交一张小型测试图片。</NAlert>
        <NAlert v-if="messages[editing.key]" type="error" :bordered="false" class="dialog-result">{{ messages[editing.key] }}</NAlert>
        <NAlert v-if="draftResult" :type="draftResult.ok ? 'success' : 'error'" :bordered="false" class="dialog-result">
          <div>{{ draftResult.detail }}</div>
          <p class="field-help">耗时 {{ formatDuration(draftResult.elapsed_ms) }} · 使用当前表单值，尚未保存</p>
          <details v-if="draftInfo.length" class="test-details"><summary>检测详情</summary><div v-for="entry in draftInfo" :key="entry.key"><b>{{ entry.key }}</b>：{{ entry.value }}</div></details>
        </NAlert>
        <div class="dialog-actions">
          <NButton :disabled="busy" @click="configOpen = false">取消</NButton>
          <NButton :loading="testing[editing.key]" :disabled="busy && !testing[editing.key]" @click="test(editing, true)">测试表单连接</NButton>
          <NButton color="#087f72" :loading="saving[editing.key]" :disabled="busy && !saving[editing.key]" @click="save(editing)">保存配置</NButton>
        </div>
      </template>
    </NModal>
  </div>
</template>

<style scoped>
.models-page {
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
.models-page.is-dark {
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
.models-page button { font: inherit; cursor: pointer; }
.models-page button:disabled { cursor: not-allowed; opacity: .5; }
.models-page button:focus-visible, .search-box:focus-within { outline: 2px solid #80baad; outline-offset: 3px; }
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
.model-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 18px; }
.model-card { min-width: 0; background: var(--paper); border: 1px solid var(--line); border-radius: 10px; padding: 21px 21px 0; transition: transform .18s, box-shadow .18s, border-color .18s; }
.model-card:hover { transform: translateY(-2px); box-shadow: 0 6px 22px #163e3210; border-color: #b7d1c8; }
.card-top { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.model-icon { display: grid; place-items: center; width: 41px; height: 41px; border-radius: 10px; }
.model-icon svg { width: 23px; height: 23px; }
.status-badge { display: inline-flex; align-items: center; gap: 6px; padding: 4px 7px; border-radius: 4px; font-size: 10px; background: var(--soft); color: var(--green); white-space: nowrap; }
.status-badge.pending { background: #bc8d3e10; color: #a38b56; }
.status-badge.error { background: #d66b5610; color: var(--error); }
.model-card h3 { font-size: 16px; font-weight: 600; margin: 17px 0 6px; }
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
.component-callout { display: flex; justify-content: space-between; align-items: center; gap: 16px; margin-top: 18px; padding: 15px 18px; background: var(--soft); border: 1px solid #91b7a724; border-radius: 8px; color: var(--muted); font-size: 11px; }
.component-callout > div { display: flex; align-items: center; gap: 9px; }
.component-callout svg { width: 17px; height: 17px; flex-shrink: 0; color: var(--teal); }
.component-callout button { display: flex; align-items: center; gap: 4px; color: var(--teal); background: none; border: 0; font-size: 11px; white-space: nowrap; }
.component-callout button svg { width: 14px; height: 14px; }
.page-footnote { display: flex; justify-content: space-between; gap: 12px; font-size: 10px; color: var(--muted); margin-top: 21px; }
.page-footnote span { display: flex; align-items: center; gap: 5px; }
.page-footnote svg { width: 12px; height: 12px; }
.model-dialog .dialog-description { color: #81909a; font-size: 12px; line-height: 1.8; margin: 0 0 20px; }
.config-field { margin-bottom: 16px; }
.field-label { display: block; margin-bottom: 7px; font-size: 12px; font-weight: 500; }
.field-help { margin: 5px 0 0; color: #8c9aa2; font-size: 11px; line-height: 1.7; }
.dialog-result { margin-top: 16px; }
.dialog-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 9px; padding-top: 20px; }
.test-details { font-size: 11px; margin-top: 10px; line-height: 1.8; overflow-wrap: anywhere; }
.test-details summary { cursor: pointer; color: #81909a; }
.model-picker { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.model-picker button { display: flex; align-items: center; gap: 10px; border: 1px solid #879b9b2b; border-radius: 8px; padding: 14px 12px; cursor: pointer; text-align: left; background: transparent; color: inherit; }
.model-picker button:hover { border-color: #80baad; }
.picker-icon { display: grid; place-items: center; width: 34px; height: 34px; border-radius: 8px; }
.picker-icon svg { width: 19px; height: 19px; }
.model-picker small { display: block; font-size: 10px; color: #8c9aa2; margin-top: 4px; }
.model-picker button > svg { width: 13px; margin-left: auto; color: #8c9aa2; }
.spinning { animation: rotate 1s linear infinite; }
@keyframes rotate { to { transform: rotate(360deg); } }
@media (min-width: 1600px) { .models-page { padding: 35px 38px 25px; } .model-grid { gap: 22px; } .model-card { padding: 25px 25px 0; } .card-footer { min-height: 54px; } }
@media (max-width: 1200px) { .model-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } .overview { gap: 12px; padding: 20px; } .stat { padding-left: 16px; } .stat-bottom span { display: none; } .toolbar { align-items: stretch; flex-direction: column; } .search-box { width: 100%; } }
@media (max-width: 700px) {
  .models-page { padding: 20px 16px; }
  .page-head { flex-direction: column; align-items: flex-start; gap: 18px; }
  .page-head h1 { font-size: 24px; }
  .overview { grid-template-columns: repeat(3, 1fr); }
  .overview-heading { grid-column: 1 / -1; display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 8px; }
  .overview-time { margin: 0; }
  .stat { border: 0; padding: 0; }
  .model-grid { grid-template-columns: 1fr; }
  .category-tabs { gap: 0; }
  .category-tabs button { padding: 8px 9px; }
  .component-callout { align-items: flex-start; }
  .component-callout > div { line-height: 1.8; align-items: flex-start; }
  .page-footnote { font-size: 9px; flex-wrap: wrap; }
}
@media (max-width: 420px) { .model-picker { grid-template-columns: 1fr; } }
@media (prefers-reduced-motion: reduce) { .model-card, .ui-button { transition: none; } .spinning { animation: none; } }

.section-note { color: var(--muted); font-size: 11px; }
.mode-pill { display: inline-block; color: var(--teal); background: var(--soft); padding: 1px 6px; border-radius: 4px; font-size: 10px; }
.connection-guide { background: var(--paper); border: 1px solid var(--line); padding: 18px 20px; border-radius: 9px; margin-top: 25px; }
.connection-guide > div { display: flex; align-items: center; gap: 8px; }
.connection-guide svg { width: 16px; height: 16px; color: var(--teal); }
.connection-guide h2 { margin: 0; font-weight: 600; font-size: 12px; }
.connection-guide p { margin: 10px 0 0; font-size: 11px; color: var(--muted); line-height: 1.9; }
.model-dialog :deep(.n-card__content) { max-height: 76vh; overflow-y: auto; }
.model-dialog .config-field { margin-top: 16px; }
.key-state { font-size: 10px; color: #438f73; background: #eaf6f2; border-radius: 4px; margin-left: 7px; padding: 2px 6px; }
.key-hint { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 5px; }
.clear-key-note { color: #bc8d3e; font-size: 11px; margin: 5px 0 0; }
@media (max-width: 700px) { .section-note { display: none; } .key-hint { flex-wrap: wrap; } }
</style>
