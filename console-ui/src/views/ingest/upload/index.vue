<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { NAlert, NAutoComplete, NEmpty, NInput, NSpin } from 'naive-ui';
import IconUpload from '~icons/lucide/upload';
import IconGrid from '~icons/lucide/layout-grid';
import IconFile from '~icons/lucide/file-text';
import IconSettings from '~icons/lucide/settings-2';
import IconRefresh from '~icons/lucide/refresh-cw';
import IconSearch from '~icons/lucide/search';
import IconX from '~icons/lucide/x';
import { useThemeStore } from '@/store/modules/theme';
import { type DocumentMeta } from '@/service/api/ingest-console';
import { type UploadJob, useIngestStore } from '@/store/modules/ingest';
import DocumentTable from '../_shared/document-table.vue';
import DocumentResults from '../_shared/document-results.vue';
import { formatBytes } from '../_shared';
import '@/styles/css/ingest-workspace.css';

defineOptions({ name: 'IngestUpload' });

const themeStore = useThemeStore();
const store = useIngestStore();
const route = useRoute();
const router = useRouter();
const fileInput = ref<HTMLInputElement | null>(null);
const dragging = ref(false);
const keyword = ref('');
const resultOpen = ref(false);
const resultDocId = ref('');
const knowledgeBases = computed(() => [...new Set(store.documents.map(document => document.kb_code).filter((value): value is string => Boolean(value)))]);
const visibleDocuments = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  return store.documents.filter(document => !query || [document.name, document.kb_code, document.doc_id].join(' ').toLowerCase().includes(query));
});
const steps = computed(() => store.options.process ? ['解析', ...(store.options.enableFilter ? ['清洗'] : []), ...(store.options.enableChunk ? ['切片'] : [])].join(' → ') : '保存原始文件');
function addFiles(files?: FileList | null) { if (files && !store.batchRunning) store.addFiles(files); }
function pickFiles() { if (!store.batchRunning) fileInput.value?.click(); }
function onChange(event: Event) { const input = event.target as HTMLInputElement; addFiles(input.files); input.value = ''; }
function onDrop(event: DragEvent) { dragging.value = false; addFiles(event.dataTransfer?.files); }
function label(job: UploadJob) {
  if (job.state === 'done') return job.processed ? '处理完成' : '上传完成';
  return { pending: '等待上传', uploading: '上传 ' + job.percent + '%', processing: '处理中', failed: '失败' }[job.state];
}
function view(document: DocumentMeta) { resultDocId.value = document.doc_id; resultOpen.value = true; }
function viewJob(job: UploadJob) { resultDocId.value = job.docId; resultOpen.value = true; }
async function process(document: DocumentMeta) {
  const ok = await store.processDocument(document.doc_id);
  if (ok) window.$message?.success('文档处理完成');
  else window.$message?.error(store.documentErrors[document.doc_id] || '处理失败');
}
function confirmDelete(document: DocumentMeta) {
  window.$dialog?.warning({
    title: '删除文档',
    content: '确认删除「' + document.name + '」及其全部运行记录？此操作不可撤销。',
    positiveText: '删除', negativeText: '取消',
    onPositiveClick: async () => {
      const error = await store.removeDocument(document.doc_id);
      if (error) window.$message?.error('删除失败：' + error);
      else window.$message?.success('文档已删除');
    }
  });
}
watch(() => route.query.doc_id, value => {
  if (typeof value === 'string' && value) { resultDocId.value = value; resultOpen.value = true; }
}, { immediate: true });
onMounted(() => store.refreshDocuments());
</script>

<template>
  <div class="ingest-workspace" :class="{ 'is-dark': themeStore.darkMode }">
    <header class="iw-page-head">
      <div><div class="iw-eyebrow">UPLOAD &amp; PROCESS</div><h1>上传与处理</h1><p class="iw-subtitle">选择文档，设置处理方式，其余交给流水线。</p></div>
      <button class="iw-button" @click="router.push('/home')"><IconGrid />返回工作台</button>
    </header>
    <div class="iw-upload-layout">
      <div class="iw-upload-main">
        <section class="iw-panel iw-upload-card">
          <h2 class="iw-section-title"><span class="iw-step-number">01</span>选择文件</h2>
          <p class="iw-caption">支持多格式文档批量添加，可在下方检查上传队列。</p>
          <div class="iw-dropzone" :class="{ dragging }" role="button" tabindex="0" :aria-disabled="store.batchRunning" aria-label="选择或拖入文件" @click="pickFiles" @keydown.enter.prevent="pickFiles" @keydown.space.prevent="pickFiles" @dragover.prevent="dragging = !store.batchRunning" @dragleave.prevent="dragging = false" @drop.prevent="onDrop">
            <div class="iw-drop-icon"><IconUpload /></div><h3>拖拽文件至此，或 <span>选择文件</span></h3><p>支持批量选择 · 单文件默认上限 64 MB</p>
            <div class="iw-formats"><span>PDF</span><span>Word</span><span>PPT</span><span>Excel</span><span>Markdown</span><span>图片</span></div>
          </div>
          <input ref="fileInput" type="file" multiple hidden :disabled="store.batchRunning" @change="onChange" />
          <div class="iw-queue-head"><h3>上传队列 <span>{{ store.jobs.length }} 个文件</span></h3><button class="iw-link" :disabled="store.batchRunning || !store.jobs.length" @click="store.clearJobs()">清空队列</button></div>
          <article v-for="job in store.jobs" :key="job.id" class="iw-queue-item">
            <span class="iw-file-icon"><IconFile /></span>
            <div class="iw-queue-info">
              <div class="iw-queue-name" :title="job.name">{{ job.name }}</div>
              <div class="iw-queue-meta">{{ formatBytes(job.size) }}<span v-if="job.docId"> · 已保存原始文件</span></div>
              <div v-if="job.state === 'uploading' || job.state === 'processing' || job.state === 'done'" class="iw-progress" :class="{ indeterminate: job.state === 'processing' }"><i :style="job.state === 'processing' ? undefined : { width: job.percent + '%' }"></i></div>
              <div v-if="job.message" class="iw-queue-error">{{ job.message }}</div>
              <div v-for="(warning, index) in job.warnings" :key="index" class="iw-queue-warning">{{ warning }}</div>
              <button v-if="job.docId && (job.state === 'done' || job.state === 'failed')" class="iw-link" @click="viewJob(job)">查看记录</button>
            </div>
            <span class="iw-queue-label" :class="job.state">{{ label(job) }}</span>
            <button class="iw-remove" :disabled="store.batchRunning" :aria-label="'移除 ' + job.name" @click="store.removeJob(job.id)"><IconX /></button>
          </article>
          <div v-if="!store.jobs.length" class="iw-empty"><NEmpty size="small" description="尚未添加文件，点击上方区域开始选择" /></div>
        </section>
        <section class="iw-panel iw-upload-card">
          <h2 class="iw-section-title"><span class="iw-step-number">02</span>归属与处理配置</h2>
          <p class="iw-caption">为这批文档指定归属，方便后续检索和管理。</p>
          <div class="iw-form-grid">
            <div class="iw-field"><label for="upload-kb">知识库标识 <span>可选</span></label><NAutoComplete id="upload-kb" v-model:value="store.options.kbCode" :options="knowledgeBases" :disabled="store.batchRunning" placeholder="选择已有标识，或直接输入" /><p class="iw-field-help">从已有文档中选择，留空表示不指定。</p></div>
            <div class="iw-field"><label for="upload-domain">业务领域标识 <span>可选</span></label><NInput id="upload-domain" v-model:value="store.options.businessDomainCode" :disabled="store.batchRunning" placeholder="例如：rnd、production、support" clearable /></div>
          </div>
          <div class="iw-preset-note"><span>切片策略使用当前服务配置，本次可选择是否执行清洗与切片。</span><button class="iw-link" @click="router.push('/ingest/chunking')">查看切片配置 ↗</button></div>
        </section>
        <section v-if="store.batchMessage || store.batchRunning" class="iw-batch-status" aria-live="polite">
          {{ store.batchRunning ? store.stopRequested ? '已请求停止，等待当前文件完成。' : '正在上传与处理，请稍候。' : store.batchMessage }}
          <small>上传百分比来自实际传输；处理阶段等待服务返回，不显示估算进度。</small>
        </section>
      </div>
      <aside class="iw-panel iw-options">
        <h2 class="iw-option-heading"><IconSettings />处理选项</h2>
        <div class="iw-mode"><button :class="{ active: store.options.process }" :disabled="store.batchRunning" @click="store.options.process = true">上传并处理</button><button :class="{ active: !store.options.process }" :disabled="store.batchRunning" @click="store.options.process = false">仅上传</button></div>
        <p class="iw-option-caption">{{ store.options.process ? '上传后调用真实解析服务，并执行所选处理步骤。' : '先保存原始文档，之后再按需要发起处理。' }}</p>
        <template v-if="store.options.process">
          <label class="iw-option"><input v-model="store.options.enableFilter" type="checkbox" :disabled="store.batchRunning" /><span><strong>内容清洗</strong><small>去除噪声，规范文本与元数据</small></span></label>
          <label class="iw-option"><input v-model="store.options.enableChunk" type="checkbox" :disabled="store.batchRunning" /><span><strong>文本切片</strong><small>按当前策略组织可检索内容</small></span></label>
          <label class="iw-option off"><input type="checkbox" disabled /><span><strong>生成向量</strong><small>尚未接入控制台处理流程</small></span></label>
        </template>
        <div class="iw-option-summary"><div>本批次 <b>{{ store.jobs.length }} 个文件</b></div><div>文件大小 <b>{{ formatBytes(store.queuedBytes) }}</b></div><div>处理方式 <b>{{ steps }}</b></div></div>
        <button class="iw-button primary full" :disabled="store.batchRunning || !store.retryableJobs.length" @click="store.startBatch()"><IconUpload />{{ store.batchRunning ? '正在执行' : store.options.process ? '开始上传并处理' : '开始上传' }}</button>
        <button v-if="store.batchRunning" class="iw-button full" :disabled="store.stopRequested" @click="store.stopRequested = true">{{ store.stopRequested ? '等待当前文件完成' : '完成当前文件后停止' }}</button>
        <p class="iw-button-note">处理失败后可再次提交，复用已上传文件。<br>页面切换会保留本浏览器的当前队列。</p>
      </aside>
    </div>
    <section class="iw-panel iw-document-section">
      <div class="iw-panel-head"><h2>已上传文档 <span class="iw-count">{{ store.documents.length }}</span></h2><div class="iw-head-actions"><div class="iw-search"><IconSearch /><input v-model="keyword" placeholder="搜索文档名称或知识库" aria-label="搜索文档名称或知识库" /></div><button class="iw-link" :disabled="store.documentsLoading" @click="store.refreshDocuments()"><IconRefresh class="size-14px" :class="{ 'iw-spin': store.documentsLoading }" /></button></div></div>
      <NAlert v-if="store.documentsError" type="error" :bordered="false" class="iw-alert">{{ store.documentsError }}</NAlert>
      <NSpin :show="store.documentsLoading"><DocumentTable :documents="visibleDocuments" allow-delete @view="view" @process="process" @delete="confirmDelete" /></NSpin>
      <div class="iw-panel-footer"><span>查看真实解析、清洗与切片结果，支持失败重试</span><span>共 {{ visibleDocuments.length }} 份匹配文档</span></div>
    </section>
    <footer class="iw-bottom-note"><span>仅上传不执行解析；上传并处理使用真实解析服务</span><span>向量结果与向量库写入尚未接入此页面</span></footer>
    <DocumentResults v-model:show="resultOpen" :doc-id="resultDocId" />
  </div>
</template>
