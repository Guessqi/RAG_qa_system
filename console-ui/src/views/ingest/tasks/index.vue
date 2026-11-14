<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { NAlert, NButton, NSelect } from 'naive-ui';
import IconRefresh from '~icons/lucide/refresh-cw';
import IconSearch from '~icons/lucide/search';
import IconUpload from '~icons/lucide/upload';
import type { DocumentMeta } from '@/service/api/ingest-console';
import { useIngestStore } from '@/store/modules/ingest';
import DocumentResults from '../_shared/document-results.vue';
import DocumentTable from '../_shared/document-table.vue';
import '@/styles/css/ingest-workspace.css';

const store = useIngestStore();
const search = ref('');
const status = ref('all');
const resultOpen = ref(false);
const selectedId = ref('');
const statusOptions = [
  { label: '全部状态', value: 'all' }, { label: '处理中', value: 'running' },
  { label: '处理完成', value: 'done' }, { label: '处理失败', value: 'failed' }, { label: '已上传', value: 'pending' }
];
const filtered = computed(() => store.documents.filter(document => {
  const keyword = search.value.trim().toLowerCase();
  const matched = !keyword || [document.name, document.doc_id, document.kb_code].some(value => String(value || '').toLowerCase().includes(keyword));
  return matched && (status.value === 'all' || store.documentState(document).key === status.value);
}));
const counts = computed(() => ({
  total: store.documents.length,
  running: store.documents.filter(item => store.documentState(item).key === 'running').length,
  done: store.documents.filter(item => store.documentState(item).key === 'done').length,
  failed: store.documents.filter(item => store.documentState(item).key === 'failed').length
}));
function view(document: DocumentMeta) { selectedId.value = document.doc_id; resultOpen.value = true; }
async function remove(document: DocumentMeta) {
  if (!window.confirm(`确认删除“${document.name}”及其本地处理记录？`)) return;
  const message = await store.removeDocument(document.doc_id);
  if (message) window.$message?.error(message);
}
onMounted(() => store.refreshDocuments());
</script>

<template>
  <main class="ingest-workspace">
    <header class="iw-page-head">
      <div><div class="iw-eyebrow">PROCESSING TASKS</div><h1>处理任务</h1><p class="iw-subtitle">查看上传文档的真实处理状态、阶段结果和异常信息。</p></div>
      <div class="iw-head-actions"><NButton :loading="store.documentsLoading" @click="store.refreshDocuments"><template #icon><IconRefresh /></template>刷新</NButton><RouterLink to="/ingest/upload" class="iw-button primary"><IconUpload />新建任务</RouterLink></div>
    </header>
    <NAlert v-if="store.documentsError" type="error" :bordered="false" class="iw-alert">{{ store.documentsError }}</NAlert>
    <section class="iw-metrics">
      <article class="iw-metric"><div class="iw-metric-head">全部任务</div><div class="iw-metric-number">{{ counts.total }}</div><div class="iw-metric-note">控制台保存的文档</div></article>
      <article class="iw-metric"><div class="iw-metric-head">处理中</div><div class="iw-metric-number">{{ counts.running }}</div><div class="iw-metric-note">当前进程内正在执行</div></article>
      <article class="iw-metric"><div class="iw-metric-head">已完成</div><div class="iw-metric-number">{{ counts.done }}</div><div class="iw-metric-note">最近一次运行成功</div></article>
      <article class="iw-metric"><div class="iw-metric-head">异常</div><div class="iw-metric-number">{{ counts.failed }}</div><div class="iw-metric-note">最近一次运行失败</div></article>
    </section>
    <section class="iw-panel">
      <div class="iw-panel-head"><h2>任务列表 <span class="iw-count">{{ filtered.length }}</span></h2><div class="iw-task-filters"><NSelect v-model:value="status" :options="statusOptions" size="small" class="iw-status-select"/><label class="iw-search"><IconSearch/><input v-model="search" placeholder="搜索名称、ID 或知识库"/></label></div></div>
      <DocumentTable :documents="filtered" allow-delete :page-size="10" @view="view" @process="document => store.processDocument(document.doc_id)" @delete="remove"/>
    </section>
    <DocumentResults v-model:show="resultOpen" :doc-id="selectedId"/>
  </main>
</template>
