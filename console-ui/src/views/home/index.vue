<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';
import { NAlert, NSpin } from 'naive-ui';
import IconFile from '~icons/lucide/file-text';
import IconActivity from '~icons/lucide/activity';
import IconLayers from '~icons/lucide/layers';
import IconGrid from '~icons/lucide/layout-grid';
import IconUpload from '~icons/lucide/upload';
import IconScan from '~icons/lucide/scan-line';
import IconChip from '~icons/lucide/cpu';
import IconRefresh from '~icons/lucide/refresh-cw';
import IconPlus from '~icons/lucide/plus';
import { useThemeStore } from '@/store/modules/theme';
import { latestRun, useIngestStore } from '@/store/modules/ingest';
import { type DocumentMeta, type ServiceInfo, errorText, fetchServices } from '@/service/api/ingest-console';
import DocumentTable from '@/views/ingest/_shared/document-table.vue';
import DocumentResults from '@/views/ingest/_shared/document-results.vue';
import '@/styles/css/ingest-workspace.css';

defineOptions({ name: 'Home' });

const router = useRouter();
const themeStore = useThemeStore();
const store = useIngestStore();
const tab = ref('all');
const resultOpen = ref(false);
const resultDocId = ref('');
const services = ref<ServiceInfo[]>([]);
const servicesError = ref('');
const servicesLoading = ref(false);
const filters = [{ key: 'all', label: '全部文档' }, { key: 'running', label: '处理中' }, { key: 'done', label: '已完成' }, { key: 'failed', label: '异常' }];
const processed = computed(() => store.documents.filter(document => store.recentRuns[document.doc_id] || latestRun(document)));
const completed = computed(() => store.documents.filter(document => store.documentState(document).key === 'done').length);
const totalChunks = computed(() => store.documents.reduce((sum, document) =>
  sum + (store.recentRuns[document.doc_id]?.stages?.chunk?.count ?? latestRun(document)?.chunk_count ?? 0), 0));
const successRate = computed(() => processed.value.length ?
  (processed.value.filter(document => (store.recentRuns[document.doc_id] || latestRun(document))?.ok).length / processed.value.length * 100).toFixed(1) + '%' : '—');
const recent = computed(() => [...store.documents]
  .filter(document => tab.value === 'all' || store.documentState(document).key === tab.value)
  .sort((a, b) => Number(Boolean(store.activeDocuments[b.doc_id])) - Number(Boolean(store.activeDocuments[a.doc_id])) ||
    Date.parse(store.recentRuns[b.doc_id]?.at || latestRun(b)?.at || b.uploaded_at) -
    Date.parse(store.recentRuns[a.doc_id]?.at || latestRun(a)?.at || a.uploaded_at))
  .slice(0, 6));
const days = computed(() => {
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Array.from({ length: 7 }, (_, index) => {
    const start = new Date(today);
    start.setDate(today.getDate() - 6 + index);
    const end = new Date(start);
    end.setDate(start.getDate() + 1);
    return {
      date: start.toLocaleDateString('zh-CN'),
      label: index === 6 ? '今天' : start.toLocaleDateString('zh-CN', { weekday: 'short' }).replace('周', ''),
      count: store.documents.filter(document => {
        const time = Date.parse(document.uploaded_at);
        return time >= start.getTime() && time < end.getTime();
      }).length
    };
  });
});
const chartMax = computed(() => Math.max(1, ...days.value.map(day => day.count)));
const weeklyUploads = computed(() => days.value.reduce((sum, day) => sum + day.count, 0));
const serviceNames: Record<string, string> = { parse: '解析服务', filter: '清洗服务', chunk: '切片服务', embed: '向量化服务' };
async function refresh() {
  servicesLoading.value = true;
  servicesError.value = '';
  const documents = store.refreshDocuments();
  try {
    const response = await fetchServices();
    if (response.error || !response.data) servicesError.value = response.error ? errorText(response.error) : '服务状态暂不可用';
    else services.value = response.data.services || [];
  } catch (error) { servicesError.value = errorText(error); }
  finally { servicesLoading.value = false; }
  await documents;
}
function view(document: DocumentMeta) {
  resultDocId.value = document.doc_id;
  resultOpen.value = true;
}
async function process(document: DocumentMeta) {
  const ok = await store.processDocument(document.doc_id);
  if (!ok) window.$message?.error(store.documentErrors[document.doc_id] || '处理失败');
  else window.$message?.success('文档处理完成');
}
onMounted(refresh);
</script>

<template>
  <div class="ingest-workspace" :class="{ 'is-dark': themeStore.darkMode }">
    <header class="iw-page-head">
      <div><div class="iw-eyebrow">YOUR DOCUMENT WORKSPACE</div><h1>工作台</h1><p class="iw-subtitle">每一份文档，从这里变成可用的知识。</p></div>
      <div class="iw-head-actions"><button class="iw-button" :disabled="store.documentsLoading || servicesLoading" @click="refresh"><IconRefresh :class="{ 'iw-spin': store.documentsLoading || servicesLoading }" />刷新概览</button><button class="iw-button primary" @click="router.push('/ingest/upload')"><IconPlus />上传新文档</button></div>
    </header>
    <NAlert v-if="store.documentsError" type="error" :bordered="false" class="iw-alert">{{ store.documentsError }}</NAlert>
    <div class="iw-metrics">
      <article class="iw-metric"><div class="iw-metric-head"><span>文档总量</span><span class="iw-metric-icon"><IconFile /></span></div><div class="iw-metric-number">{{ store.documentsLoading ? '—' : store.documents.length.toLocaleString() }}</div><div class="iw-metric-note">近 7 天新增 {{ weeklyUploads }} 份文档</div></article>
      <article class="iw-metric"><div class="iw-metric-head"><span>当前处理中</span><span class="iw-metric-icon"><IconActivity /></span></div><div class="iw-metric-number">{{ store.processingCount }}<small>份</small></div><div class="iw-metric-note">本浏览器当前的上传与处理请求</div></article>
      <article class="iw-metric"><div class="iw-metric-head"><span>已生成切片</span><span class="iw-metric-icon"><IconLayers /></span></div><div class="iw-metric-number">{{ store.documentsLoading ? '—' : totalChunks.toLocaleString() }}</div><div class="iw-metric-note">汇总各文档最近一次处理结果</div></article>
      <article class="iw-metric"><div class="iw-metric-head"><span>最近处理成功率</span><span class="iw-metric-icon"><IconGrid /></span></div><div class="iw-metric-number">{{ store.documentsLoading ? '—' : successRate }}</div><div class="iw-metric-note">按有运行记录的文档最近结果统计</div></article>
    </div>
    <div class="iw-dashboard-grid">
      <section class="iw-panel">
        <div class="iw-panel-head"><h2>文档处理链路</h2><span class="iw-muted">查看每一份文档的处理结果</span></div>
        <div class="iw-pipeline-summary">已有 <strong>{{ completed }}</strong> 份文档完成所选处理步骤</div>
        <div class="iw-pipeline">
          <div class="iw-pipeline-step"><div class="iw-step-circle"><IconUpload /></div><h3>文件上传</h3><p>接收与保存原始文件</p></div>
          <div class="iw-pipeline-step"><div class="iw-step-circle"><IconScan /></div><h3>内容解析</h3><p>文字、表格与版面还原</p></div>
          <div class="iw-pipeline-step"><div class="iw-step-circle"><IconLayers /></div><h3>清洗与切片</h3><p>组织可检索内容</p></div>
          <div class="iw-pipeline-step off"><div class="iw-step-circle"><IconChip /></div><h3>向量化</h3><p>尚未接入控制台流程</p></div>
        </div>
        <div class="iw-pipeline-bottom"><span>模型与基础组件独立管理</span><button class="iw-link" @click="router.push('/ingest/models')">查看模型配置 ↗</button></div>
      </section>
      <section class="iw-panel iw-chart-panel">
        <div class="iw-panel-head"><h2>近 7 天上传量</h2><span class="iw-muted">共 {{ weeklyUploads }} 份</span></div>
        <div class="iw-chart" aria-label="最近七天文档上传量"><div v-for="day in days" :key="day.date" class="iw-day" :title="day.date + ' · ' + day.count + ' 份'"><b>{{ day.count }}</b><i :style="{ height: Math.max(2, day.count / chartMax * 85) + '%' }"></i><span>{{ day.label }}</span></div></div>
        <div class="iw-chart-foot"><span>按文档上传时间统计</span><b>日均 {{ (weeklyUploads / 7).toFixed(1) }} 份</b></div>
      </section>
    </div>
    <section class="iw-panel">
      <div class="iw-panel-head"><h2>最近处理任务</h2><button class="iw-link" @click="router.push('/ingest/upload')">全部文档 →</button></div>
      <div class="iw-tabs"><button v-for="filter in filters" :key="filter.key" :class="{ active: tab === filter.key }" @click="tab = filter.key">{{ filter.label }}<span v-if="filter.key === 'all'">{{ store.documents.length }}</span></button></div>
      <NSpin :show="store.documentsLoading"><DocumentTable :documents="recent" :page-size="6" @view="view" @process="process" /></NSpin>
      <div class="iw-panel-footer"><span>展示最近 {{ recent.length }} 份文档</span><span>处理结果包含解析、清洗与切片记录</span></div>
    </section>
    <div class="iw-services"><strong>服务连接</strong><span v-if="servicesError">{{ servicesError }}</span><span v-else-if="servicesLoading">正在读取服务状态…</span><span v-else-if="!services.length">暂无服务状态</span><span v-for="service in services" :key="service.name" class="iw-service" :title="service.url"><i class="iw-service-dot" :class="{ off: !service.alive }"></i>{{ serviceNames[service.name] || service.name }} · {{ service.alive ? '可达' : '不可达' }}</span><button class="iw-link" @click="router.push('/ingest/endpoints')">组件接入 ↗</button></div>
    <footer class="iw-bottom-note"><span>数据来自当前控制台保存的文档与运行记录</span><span>页面切换会保留本浏览器的当前队列，刷新或关闭浏览器不保证任务状态保留</span></footer>
    <DocumentResults v-model:show="resultOpen" :doc-id="resultDocId" />
  </div>
</template>
