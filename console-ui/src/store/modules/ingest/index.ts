import { computed, reactive, ref } from 'vue';
import { defineStore } from 'pinia';
import {
  type DocumentMeta, type PipelineRun, type RunPipelineOptions,
  deleteDocument, errorText, fetchDocuments, runDocumentPipeline, uploadDocument
} from '@/service/api/ingest-console';

export interface UploadJob {
  id: number;
  name: string;
  size: number;
  state: 'pending' | 'uploading' | 'processing' | 'done' | 'failed';
  percent: number;
  docId: string;
  message: string;
  warnings: string[];
  processed: boolean;
}

export interface BatchOptions {
  process: boolean;
  kbCode: string;
  businessDomainCode: string;
  enableFilter: boolean;
  enableChunk: boolean;
}

export function latestRun(document: DocumentMeta) {
  return document.runs?.[document.runs.length - 1];
}

export const useIngestStore = defineStore('ingest-workspace', () => {
  const documents = ref<DocumentMeta[]>([]);
  const documentsLoading = ref(false);
  const documentsError = ref('');
  const jobs = ref<UploadJob[]>([]);
  const batchRunning = ref(false);
  const stopRequested = ref(false);
  const batchMessage = ref('');
  const activeDocuments = reactive<Record<string, boolean>>({});
  const documentErrors = reactive<Record<string, string>>({});
  const recentRuns = reactive<Record<string, PipelineRun>>({});
  const files = new Map<number, File>();
  const identities = new Map<string, number>();
  const options = reactive<BatchOptions>({ process: true, kbCode: '', businessDomainCode: '', enableFilter: true, enableChunk: true });
  let seed = 0;
  let listRequest: Promise<void> | null = null;

  const processingCount = computed(() => Object.values(activeDocuments).filter(Boolean).length + jobs.value.filter(job => job.state === 'uploading').length);
  const retryableJobs = computed(() => jobs.value.filter(job => ['pending', 'failed'].includes(job.state) && files.has(job.id) && job.size <= 64 * 1024 * 1024));
  const queuedBytes = computed(() => jobs.value.reduce((sum, job) => sum + job.size, 0));

  function addFiles(list: FileList | File[]) {
    if (batchRunning.value) return;
    for (const file of Array.from(list)) {
      const identity = file.name + ':' + file.size + ':' + file.lastModified;
      if (identities.has(identity)) continue;
      const oversized = file.size > 64 * 1024 * 1024;
      const job: UploadJob = { id: ++seed, name: file.name, size: file.size,
        state: oversized ? 'failed' : 'pending', percent: 0, docId: '',
        message: oversized ? '文件超过 64 MB，请选择较小的文件。' : '', warnings: [], processed: false };
      jobs.value.push(job);
      files.set(job.id, file);
      identities.set(identity, job.id);
    }
  }
  function removeJob(id: number) {
    if (batchRunning.value) return;
    jobs.value = jobs.value.filter(job => job.id !== id);
    files.delete(id);
    for (const [identity, value] of identities) if (value === id) identities.delete(identity);
  }
  function clearJobs() {
    if (batchRunning.value) return;
    jobs.value = [];
    files.clear();
    identities.clear();
  }
  function refreshDocuments(): Promise<void> {
    if (listRequest) return listRequest;
    documentsLoading.value = true;
    documentsError.value = '';
    listRequest = (async () => {
      try {
        const response = await fetchDocuments();
        if (response.error || !response.data) documentsError.value = response.error ? errorText(response.error) : '读取文档失败';
        else documents.value = response.data.documents || [];
      } catch (error) { documentsError.value = errorText(error); }
      finally { documentsLoading.value = false; listRequest = null; }
    })();
    return listRequest;
  }
  function documentState(document: DocumentMeta) {
    if (activeDocuments[document.doc_id]) return { key: 'running', label: '处理中' };
    if (documentErrors[document.doc_id]) return { key: 'failed', label: '处理异常' };
    const run = recentRuns[document.doc_id] || latestRun(document);
    return !run ? { key: 'pending', label: '已上传' } : run.ok ? { key: 'done', label: '处理完成' } : { key: 'failed', label: '处理失败' };
  }
  async function processDocument(docId: string, payload?: RunPipelineOptions) {
    if (activeDocuments[docId]) return false;
    activeDocuments[docId] = true;
    documentErrors[docId] = '';
    try {
      const response = await runDocumentPipeline(docId, payload || {
        parse_mode: 'real', enable_filter: options.enableFilter, enable_chunk: options.enableChunk
      });
      if (response.error || !response.data?.run) throw new Error(response.error ? errorText(response.error) : '处理接口没有返回结果');
      const run = response.data.run;
      recentRuns[docId] = run;
      if (!run.ok) documentErrors[docId] = run.errors?.map(item => item.message).filter(Boolean).join('；') || '文档处理失败，请查看结果详情';
      return run.ok;
    } catch (error) {
      documentErrors[docId] = errorText(error);
      return false;
    } finally {
      activeDocuments[docId] = false;
      await refreshDocuments();
    }
  }
  async function startBatch() {
    if (batchRunning.value || !retryableJobs.value.length) return;
    const batch = [...retryableJobs.value];
    const config = { ...options };
    batchRunning.value = true;
    stopRequested.value = false;
    batchMessage.value = '';
    let done = 0;
    let failed = 0;
    try {
      for (const job of batch) {
        if (stopRequested.value) break;
        job.message = '';
        try {
          // 解析失败重试复用已上传文档，避免重复上传。
          if (!job.docId) {
            const file = files.get(job.id);
            if (!file) throw new Error('原始文件已失效，请重新选择');
            job.state = 'uploading';
            job.percent = 0;
            const response = await uploadDocument(file, {
              kbCode: config.kbCode, businessDomainCode: config.businessDomainCode,
              onProgress: (_loaded, _total, percent) => { job.percent = percent; }
            });
            if (response.error || !response.data?.document?.doc_id) throw new Error(response.error ? errorText(response.error) : '上传失败');
            job.docId = response.data.document.doc_id;
            job.warnings = response.data.document.warnings || [];
            job.percent = 100;
            await refreshDocuments();
          }
          if (config.process) {
            job.state = 'processing';
            const ok = await processDocument(job.docId, { parse_mode: 'real', enable_filter: config.enableFilter, enable_chunk: config.enableChunk });
            if (!ok) throw new Error(documentErrors[job.docId] || '处理失败');
            job.processed = true;
          }
          job.state = 'done';
          done++;
        } catch (error) {
          job.state = 'failed';
          job.message = errorText(error);
          failed++;
        }
      }
      batchMessage.value = (stopRequested.value ? '已停止后续任务。' : '本批次已结束。') + '完成 ' + done + ' 个，失败 ' + failed + ' 个。';
    } finally {
      batchRunning.value = false;
      await refreshDocuments();
    }
  }
  async function removeDocument(docId: string) {
    if (activeDocuments[docId] || batchRunning.value) return '当前有任务正在执行，请结束后再删除';
    try {
      const response = await deleteDocument(docId);
      if (response.error) return errorText(response.error);
      delete recentRuns[docId];
      delete documentErrors[docId];
      for (const job of jobs.value) if (job.docId === docId) { job.docId = ''; job.processed = false; job.state = 'pending'; }
      await refreshDocuments();
      return '';
    } catch (error) { return errorText(error); }
  }
  return { documents, documentsLoading, documentsError, jobs, options, batchRunning, stopRequested,
    batchMessage, activeDocuments, documentErrors, recentRuns, processingCount, retryableJobs, queuedBytes,
    addFiles, removeJob, clearJobs, refreshDocuments, documentState, processDocument, startBatch, removeDocument };
});
