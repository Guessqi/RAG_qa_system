<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { NAlert, NButton, NEmpty, NInput, NInputNumber, NModal, NPopconfirm, NSelect, NSpin, NSwitch } from 'naive-ui';
import IconActivity from '~icons/lucide/activity';
import IconCheck from '~icons/lucide/circle-check';
import IconDatabase from '~icons/lucide/database';
import IconEdit from '~icons/lucide/pencil';
import IconPlus from '~icons/lucide/plus';
import IconRefresh from '~icons/lucide/refresh-cw';
import IconSearch from '~icons/lucide/search';
import IconTrash from '~icons/lucide/trash-2';
import {
  type OutputConnector,
  type OutputConnectorKey,
  type OutputTarget,
  createOutputTarget,
  deleteOutputTarget,
  errorText,
  fetchOutputTargets,
  testOutputTarget,
  updateOutputTarget
} from '@/service/api/ingest-console';
import { useThemeStore } from '@/store/modules/theme';

defineOptions({ name: 'IngestOutputs' });

type Draft = Record<string, unknown> & {
  name: string;
  connector: OutputConnectorKey;
  enabled: boolean;
  dim: number;
};

const themeStore = useThemeStore();
const connectors = ref<OutputConnector[]>([]);
const targets = ref<OutputTarget[]>([]);
const loading = ref(false);
const error = ref('');
const keyword = ref('');
const modalOpen = ref(false);
const saving = ref(false);
const testing = ref(false);
const editingId = ref('');
const actioning = reactive<Record<string, boolean>>({});
const draft = reactive<Draft>({ name: '', connector: 'milvus', enabled: true, dim: 1024 });

const connectorOptions = computed(() => connectors.value.map(item => ({ label: item.title, value: item.key })));
const activeConnector = computed(() => connectors.value.find(item => item.key === draft.connector));
const visibleTargets = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  if (!query) return targets.value;
  return targets.value.filter(item => [item.name, item.connector, address(item), destination(item)].join(' ').toLowerCase().includes(query));
});
const enabledCount = computed(() => targets.value.filter(item => item.enabled).length);
const healthyCount = computed(() => targets.value.filter(item => item.last_test?.ok).length);

const connectorFields: Record<OutputConnectorKey, Array<{ key: string; label: string; kind?: 'number' | 'secret'; placeholder?: string }>> = {
  milvus: [
    { key: 'host', label: '主机地址' }, { key: 'port', label: '端口', kind: 'number' },
    { key: 'database', label: '数据库' }, { key: 'collection', label: '集合名称' },
    { key: 'username', label: '用户名' }, { key: 'password', label: '密码', kind: 'secret' }
  ],
  pgvector: [
    { key: 'host', label: '主机地址' }, { key: 'port', label: '端口', kind: 'number' },
    { key: 'database', label: '数据库' }, { key: 'schema', label: 'Schema' }, { key: 'table', label: '数据表' },
    { key: 'username', label: '用户名' }, { key: 'password', label: '密码', kind: 'secret' }
  ],
  elasticsearch: [
    { key: 'base_url', label: '服务地址' }, { key: 'index', label: '索引名称' },
    { key: 'username', label: '用户名' }, { key: 'password', label: '密码', kind: 'secret' },
    { key: 'api_key', label: 'API Key', kind: 'secret' }
  ],
  qdrant: [
    { key: 'base_url', label: '服务地址' }, { key: 'collection', label: '集合名称' },
    { key: 'api_key', label: 'API Key', kind: 'secret' }
  ],
  weaviate: [
    { key: 'base_url', label: '服务地址' }, { key: 'collection', label: 'Collection' },
    { key: 'api_key', label: 'API Key', kind: 'secret' }
  ],
  http_api: [
    { key: 'base_url', label: '服务地址' }, { key: 'path', label: '写入路径' },
    { key: 'api_key', label: 'API Key', kind: 'secret' }
  ]
};
const fields = computed(() => connectorFields[draft.connector] || []);

function connectorTitle(key: string) {
  return connectors.value.find(item => item.key === key)?.title || key;
}
function address(item: OutputTarget) {
  return item.base_url || (item.host ? `${item.host}:${item.port || ''}` : '未配置');
}
function destination(item: OutputTarget) {
  return item.collection || item.index || item.table || item.path || '由目标服务决定';
}
function state(item: OutputTarget) {
  if (actioning[item.id]) return { text: '检测中', kind: 'pending' };
  if (!item.last_test) return { text: '待检测', kind: 'pending' };
  return item.last_test.ok ? { text: '连接正常', kind: 'healthy' } : { text: '连接异常', kind: 'error' };
}
function resetDraft(values: Record<string, unknown>) {
  Object.keys(draft).forEach(key => delete draft[key]);
  Object.assign(draft, values);
}
function openCreate() {
  editingId.value = '';
  const first = connectors.value[0];
  resetDraft({ ...(first?.defaults || {}), name: '', connector: first?.key || 'milvus', enabled: true });
  modalOpen.value = true;
}
function openEdit(item: OutputTarget) {
  editingId.value = item.id;
  resetDraft({ ...item, password: '', api_key: '', token: '' });
  modalOpen.value = true;
}
function changeConnector(key: OutputConnectorKey) {
  const connector = connectors.value.find(item => item.key === key);
  const name = draft.name;
  const enabled = draft.enabled;
  resetDraft({ ...(connector?.defaults || {}), name, connector: key, enabled });
}
function fieldValue(key: string) {
  const value = draft[key];
  return value === null || value === undefined ? '' : String(value);
}
function fieldNumber(key: string) {
  const value = Number(draft[key]);
  return Number.isFinite(value) ? value : null;
}
function setField(key: string, value: unknown) {
  draft[key] = value;
}

async function load() {
  loading.value = true;
  error.value = '';
  try {
    const response = await fetchOutputTargets();
    if (response.error || !response.data) {
      error.value = response.error ? errorText(response.error) : '读取输出目标失败';
      return;
    }
    connectors.value = response.data.connectors || [];
    targets.value = response.data.targets || [];
  } catch (reason) {
    error.value = errorText(reason);
  } finally {
    loading.value = false;
  }
}
async function save() {
  if (!String(draft.name || '').trim()) {
    window.$message?.warning('请填写输出名称');
    return;
  }
  saving.value = true;
  try {
    const values = { ...draft };
    const response = editingId.value
      ? await updateOutputTarget(editingId.value, values)
      : await createOutputTarget(values);
    if (response.error || !response.data) {
      window.$message?.error(response.error ? errorText(response.error) : '保存失败');
      return;
    }
    modalOpen.value = false;
    window.$message?.success(editingId.value ? '输出目标已更新' : '输出目标已创建');
    await load();
  } catch (reason) {
    window.$message?.error(errorText(reason));
  } finally {
    saving.value = false;
  }
}
async function testOne(item: OutputTarget) {
  actioning[item.id] = true;
  try {
    const response = await testOutputTarget(item.id);
    if (response.error || !response.data) window.$message?.error(response.error ? errorText(response.error) : '连接测试失败');
    else window.$message?.[response.data.result.ok ? 'success' : 'warning'](response.data.result.detail);
    await load();
  } catch (reason) {
    window.$message?.error(errorText(reason));
  } finally {
    actioning[item.id] = false;
  }
}
async function testDraft() {
  if (!editingId.value) return;
  testing.value = true;
  try {
    const response = await testOutputTarget(editingId.value, { ...draft });
    if (response.error || !response.data) window.$message?.error(response.error ? errorText(response.error) : '连接测试失败');
    else window.$message?.[response.data.result.ok ? 'success' : 'warning'](response.data.result.detail);
  } catch (reason) {
    window.$message?.error(errorText(reason));
  } finally {
    testing.value = false;
  }
}
async function remove(item: OutputTarget) {
  actioning[item.id] = true;
  try {
    const response = await deleteOutputTarget(item.id);
    if (response.error) window.$message?.error(errorText(response.error));
    else {
      window.$message?.success('输出目标已删除');
      await load();
    }
  } finally {
    actioning[item.id] = false;
  }
}

onMounted(load);
</script>

<template>
  <div class="outputs-page" :class="{ 'is-dark': themeStore.darkMode }">
    <header class="page-head">
      <div>
        <div class="eyebrow">PARSE OUTPUTS &amp; VECTOR TARGETS</div>
        <h1>解析输出</h1>
        <p>管理解析结果和向量的输出位置。连接凭证由控制台后端保存，浏览器不会直接连接数据库。</p>
      </div>
      <div class="head-actions">
        <NButton secondary :disabled="loading" @click="load"><template #icon><IconRefresh /></template>刷新</NButton>
        <NButton type="primary" :disabled="loading || !connectors.length" @click="openCreate"><template #icon><IconPlus /></template>新增输出</NButton>
      </div>
    </header>

    <NAlert v-if="error" type="error" :bordered="false" class="page-alert">{{ error }}</NAlert>
    <NAlert type="info" :bordered="false" class="page-alert">
      当前页面完成连接配置与可达性测试；向量写入开关会在 Sink Worker 接入后启用，不会伪造已入库状态。
    </NAlert>

    <section class="summary-grid">
      <div class="summary-card"><span>输出目标</span><strong>{{ targets.length }}</strong><small>已保存连接</small></div>
      <div class="summary-card"><span>已启用</span><strong>{{ enabledCount }}</strong><small>可供任务选择</small></div>
      <div class="summary-card"><span>连接正常</span><strong>{{ healthyCount }}</strong><small>最近测试通过</small></div>
    </section>

    <section class="target-section">
      <div class="section-head">
        <div><h2>输出目标</h2><p>任务完成向量化后，将根据这里的目标选择对应 Sink Adapter。</p></div>
        <div class="search"><IconSearch /><input v-model="keyword" placeholder="搜索名称、类型或地址" /></div>
      </div>
      <NSpin :show="loading">
        <div v-if="visibleTargets.length" class="target-grid">
          <article v-for="item in visibleTargets" :key="item.id" class="target-card">
            <div class="card-top">
              <div class="target-icon"><IconDatabase /></div>
              <div class="target-title"><h3>{{ item.name }}</h3><span>{{ connectorTitle(item.connector) }}</span></div>
              <span class="status" :class="state(item).kind"><i></i>{{ state(item).text }}</span>
            </div>
            <dl>
              <div><dt>连接地址</dt><dd>{{ address(item) }}</dd></div>
              <div><dt>写入位置</dt><dd>{{ destination(item) }}</dd></div>
              <div><dt>向量维度</dt><dd>{{ item.dim }}</dd></div>
              <div><dt>任务状态</dt><dd>{{ item.enabled ? '已启用' : '已停用' }}</dd></div>
            </dl>
            <div v-if="item.last_test" class="test-detail" :class="item.last_test.ok ? 'ok' : 'bad'">
              <IconCheck v-if="item.last_test.ok" /><IconActivity v-else />{{ item.last_test.detail }}
            </div>
            <div class="card-actions">
              <NButton size="small" secondary :loading="actioning[item.id]" @click="testOne(item)">测试连接</NButton>
              <NButton size="small" quaternary @click="openEdit(item)"><template #icon><IconEdit /></template>编辑</NButton>
              <NPopconfirm @positive-click="remove(item)"><template #trigger><NButton size="small" quaternary type="error"><template #icon><IconTrash /></template></NButton></template>确认删除“{{ item.name }}”？</NPopconfirm>
            </div>
          </article>
        </div>
        <NEmpty v-else class="empty" :description="keyword ? '没有匹配的输出目标' : '还没有配置解析输出'">
          <template #extra><NButton v-if="!keyword && connectors.length" @click="openCreate">新增第一个输出</NButton></template>
        </NEmpty>
      </NSpin>
    </section>

    <NModal v-model:show="modalOpen" preset="card" :title="editingId ? '编辑输出目标' : '新增输出目标'" class="output-modal" :mask-closable="!saving">
      <div class="form-grid">
        <label class="field"><span>输出名称</span><NInput :value="draft.name" placeholder="例如：生产知识库向量" @update:value="value => setField('name', value)" /></label>
        <label class="field"><span>连接器类型</span><NSelect :value="draft.connector" :options="connectorOptions" :disabled="Boolean(editingId)" @update:value="changeConnector" /></label>
        <label class="field"><span>向量维度</span><NInputNumber :value="Number(draft.dim)" :min="1" :show-button="false" @update:value="value => setField('dim', value)" /></label>
        <label class="field switch-field"><span>允许任务使用</span><NSwitch :value="Boolean(draft.enabled)" @update:value="value => setField('enabled', value)" /></label>
        <label v-for="field in fields" :key="field.key" class="field">
          <span>{{ field.label }}</span>
          <NInputNumber v-if="field.kind === 'number'" :value="fieldNumber(field.key)" :show-button="false" @update:value="value => setField(field.key, value)" />
          <NInput v-else :value="fieldValue(field.key)" :type="field.kind === 'secret' ? 'password' : 'text'" :show-password-on="field.kind === 'secret' ? 'click' : undefined" :placeholder="field.kind === 'secret' && Boolean(draft[`${field.key}_configured`]) ? '留空保持已保存密钥' : field.placeholder" @update:value="value => setField(field.key, value)" />
        </label>
      </div>
      <p class="connector-note">{{ activeConnector?.description }}</p>
      <template #footer>
        <div class="modal-actions">
          <NButton v-if="editingId" secondary :loading="testing" :disabled="saving" @click="testDraft">使用当前表单测试</NButton>
          <span class="spacer"></span><NButton :disabled="saving" @click="modalOpen = false">取消</NButton><NButton type="primary" :loading="saving" @click="save">保存</NButton>
        </div>
      </template>
    </NModal>
  </div>
</template>

<style scoped>
.outputs-page { --ink:#172321; --muted:#71807d; --line:#dfe5e1; --panel:#fff; min-height:100%; padding:31px 32px; color:var(--ink); background:#f4f5f2; }
.outputs-page.is-dark { --ink:#e7eeeb; --muted:#98a7a2; --line:#2c3c38; --panel:#172320; background:#101816; }
.page-head { display:flex; justify-content:space-between; gap:24px; align-items:flex-start; margin-bottom:20px; }
.eyebrow { color:#157b6e; font-size:11px; font-weight:700; letter-spacing:.14em; }
h1 { margin:5px 0 6px; font-size:30px; } .page-head p,.section-head p { margin:0; color:var(--muted); }
.head-actions,.modal-actions,.card-actions { display:flex; gap:10px; align-items:center; }.page-alert { margin-bottom:14px; }
.summary-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; margin:18px 0; }
.summary-card,.target-section,.target-card { border:1px solid var(--line); background:var(--panel); border-radius:14px; }
.summary-card { padding:18px 20px; display:grid; grid-template-columns:1fr auto; align-items:end; }.summary-card span,.summary-card small { color:var(--muted); }.summary-card strong { grid-row:1/3; grid-column:2; font-size:30px; }.summary-card small { font-size:12px; margin-top:5px; }
.target-section { padding:20px; }.section-head { display:flex; justify-content:space-between; gap:20px; align-items:center; margin-bottom:18px; }.section-head h2 { margin:0 0 4px; }
.search { display:flex; align-items:center; gap:8px; width:280px; padding:9px 12px; border:1px solid var(--line); border-radius:9px; }.search input { width:100%; border:0; outline:0; color:var(--ink); background:transparent; }
.target-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(330px,1fr)); gap:14px; }.target-card { padding:18px; }.card-top { display:flex; align-items:center; gap:11px; }.target-icon { display:grid; place-items:center; width:40px; height:40px; border-radius:10px; color:#157b6e; background:#e8f3ef; }.target-title { flex:1; min-width:0; }.target-title h3 { margin:0; font-size:16px; }.target-title span { color:var(--muted); font-size:12px; }
.status { display:flex; align-items:center; gap:6px; padding:5px 8px; border-radius:20px; font-size:12px; background:#f2f4f7; color:var(--muted); }.status i { width:7px; height:7px; border-radius:50%; background:#a9b1bd; }.status.healthy { color:#25805d; background:#eaf7f0; }.status.healthy i { background:#38a576; }.status.error { color:#b34f4f; background:#fceded; }.status.error i { background:#d96767; }
dl { margin:18px 0 14px; display:grid; gap:8px; }dl div { display:flex; justify-content:space-between; gap:14px; }dt { color:var(--muted); }dd { margin:0; max-width:65%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-family:ui-monospace,monospace; }
.test-detail { display:flex; align-items:center; gap:7px; min-height:34px; padding:8px 10px; margin-bottom:13px; border-radius:8px; font-size:12px; }.test-detail.ok { color:#287a5b; background:#edf8f2; }.test-detail.bad { color:#aa4d4d; background:#fdefef; }.card-actions { border-top:1px solid var(--line); padding-top:13px; }.empty { padding:55px 0; }
.output-modal { width:min(760px,92vw); }.form-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:15px; }.field { display:grid; gap:7px; color:var(--muted); font-size:13px; }.switch-field { align-content:start; }.connector-note { margin:17px 0 0; padding:10px 12px; border-radius:8px; color:var(--muted); background:#f5f7fa; }.is-dark .connector-note { background:#111927; }.spacer { flex:1; }
@media (max-width:760px) { .outputs-page{padding:18px}.page-head,.section-head{align-items:stretch;flex-direction:column}.summary-grid,.form-grid{grid-template-columns:1fr}.search{width:auto}.target-grid{grid-template-columns:1fr}.head-actions{align-self:stretch}.head-actions>*{flex:1} }
</style>
