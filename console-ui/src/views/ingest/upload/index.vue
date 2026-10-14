<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { NAlert, NButton, NCard, NEmpty, NInput, NProgress, NSpace, NTag, NTooltip } from 'naive-ui';
import IconMdiCloudUploadOutline from '~icons/mdi/cloud-upload-outline';
import IconMdiRefresh from '~icons/mdi/refresh';
import ServiceLights from '../_shared/service-lights.vue';
import { formatBytes, formatDateTime, shortDigest } from '../_shared';
import {
  type DocumentMeta,
  type UploadResponse,
  deleteDocument,
  errorText,
  fetchDocuments,
  uploadDocument
} from '@/service/api/ingest-console';

defineOptions({ name: 'IngestUpload' });

interface UploadTask {
  id: number;
  name: string;
  size: number;
  percent: number;
  status: 'pending' | 'uploading' | 'done' | 'failed';
  docId: string;
  sha256: string;
  message: string;
}

const tasks = ref<UploadTask[]>([]);
const fileMap = new Map<number, File>();
const fileInput = ref<HTMLInputElement | null>(null);

const kbCode = ref('');
const businessDomainCode = ref('');
const dragging = ref(false);
const uploading = ref(false);
const lastUpload = ref<UploadResponse['document'] | null>(null);

const documents = ref<DocumentMeta[]>([]);
const documentsLoading = ref(false);
const documentsError = ref('');

let taskSeed = 0;

const hasPending = computed(() => tasks.value.some(task => task.status === 'pending' || task.status === 'failed'));

// --------------------------------------------------------------------------- //
// 选择文件
// --------------------------------------------------------------------------- //
function addFiles(list: FileList | null | undefined) {
  if (!list || !list.length) return;

  Array.from(list).forEach(file => {
    taskSeed += 1;
    const task: UploadTask = {
      id: taskSeed,
      name: file.name,
      size: file.size,
      percent: 0,
      status: 'pending',
      docId: '',
      sha256: '',
      message: ''
    };
    fileMap.set(task.id, file);
    tasks.value.push(task);
  });
}

function pickFiles() {
  fileInput.value?.click();
}

function onInputChange(event: Event) {
  const input = event.target as HTMLInputElement;
  addFiles(input.files);
  input.value = '';
}

function onDrop(event: DragEvent) {
  dragging.value = false;
  addFiles(event.dataTransfer?.files);
}

function removeTask(id: number) {
  tasks.value = tasks.value.filter(task => task.id !== id);
  fileMap.delete(id);
}

function clearTasks() {
  tasks.value.forEach(task => fileMap.delete(task.id));
  tasks.value = [];
}

function progressStatus(task: UploadTask): 'default' | 'success' | 'error' {
  if (task.status === 'failed') return 'error';
  if (task.status === 'done') return 'success';
  return 'default';
}

// --------------------------------------------------------------------------- //
// 上传（原始字节流 + 原生 XHR 进度）
// --------------------------------------------------------------------------- //
async function startUpload() {
  const pending = tasks.value.filter(task => task.status === 'pending' || task.status === 'failed');
  if (!pending.length) {
    window.$message?.info('没有待上传的文件');
    return;
  }

  uploading.value = true;
  lastUpload.value = null;

  for (const task of pending) {
    const file = fileMap.get(task.id);
    if (!file) continue;

    task.status = 'uploading';
    task.percent = 0;
    task.message = '';
    task.docId = '';
    task.sha256 = '';

    // eslint-disable-next-line no-await-in-loop
    const { data, error } = await uploadDocument(file, {
      kbCode: kbCode.value,
      businessDomainCode: businessDomainCode.value,
      onProgress: (_loaded, _total, percent) => {
        task.percent = percent;
      }
    });

    if (error || !data) {
      task.status = 'failed';
      task.percent = 0;
      task.message = error ? errorText(error) : '上传失败';
    } else {
      task.status = 'done';
      task.percent = 100;
      task.docId = data.document?.doc_id || '';
      task.sha256 = data.document?.sha256 || '';
      lastUpload.value = data.document;
    }
  }

  uploading.value = false;
  await loadDocuments();
}

// --------------------------------------------------------------------------- //
// 已上传文档
// --------------------------------------------------------------------------- //
async function loadDocuments() {
  documentsLoading.value = true;

  const { data, error } = await fetchDocuments();

  if (error || !data) {
    documents.value = [];
    documentsError.value = error ? errorText(error) : '读取文档列表失败';
  } else {
    documents.value = data.documents || [];
    documentsError.value = '';
  }

  documentsLoading.value = false;
}

function lastRunOf(document: DocumentMeta) {
  const runs = document.runs || [];
  return runs.length ? runs[runs.length - 1] : null;
}

function runStages(document: DocumentMeta): string[] {
  return lastRunOf(document)?.stages || [];
}

function runOk(document: DocumentMeta): boolean {
  return lastRunOf(document)?.ok === true;
}

function runCount(document: DocumentMeta, key: 'element_count' | 'chunk_count'): number | string {
  const value = lastRunOf(document)?.[key];
  return typeof value === 'number' ? value : '—';
}

function runAt(document: DocumentMeta): string {
  return lastRunOf(document)?.at || '';
}

function confirmDelete(document: DocumentMeta) {
  window.$dialog?.warning({
    title: '删除文档',
    content: `确认删除「${document.name}」（${document.doc_id}）及其全部运行记录？此操作不可撤销。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      const { error } = await deleteDocument(document.doc_id);

      if (error) {
        window.$message?.error(`删除失败：${errorText(error)}`);
        return;
      }

      window.$message?.success('已删除');
      await loadDocuments();
    }
  });
}

onMounted(loadDocuments);
</script>

<template>
  <NSpace vertical :size="16">
    <ServiceLights />

    <NCard :bordered="false" class="card-wrapper" title="上传文件">
      <template #header-extra>
        <span class="text-12px op-55">
          原始字节流（<span class="font-mono">application/octet-stream</span>），单文件上限 64 MB
        </span>
      </template>

      <div
        class="cursor-pointer border-2 border-dashed border-#d0d0d0 rounded-8px px-16px py-32px text-center transition-colors dark:border-#3a3a3a"
        :class="dragging ? 'border-primary bg-primary/6' : 'hover:border-primary'"
        @click="pickFiles"
        @dragover.prevent="dragging = true"
        @dragleave.prevent="dragging = false"
        @drop.prevent="onDrop"
      >
        <IconMdiCloudUploadOutline class="mx-auto text-40px op-45" />
        <p class="mb-0 mt-8px text-14px">把文件拖到这里，或点击选择（支持多选）</p>
        <p class="mb-0 mt-4px text-12px op-55">文件名走 <span class="font-mono">X-File-Name</span>（URL 编码）</p>
        <input ref="fileInput" type="file" multiple class="hidden" @change="onInputChange" />
      </div>

      <div class="mt-16px grid gap-12px sm:grid-cols-2">
        <div>
          <div class="mb-4px text-12px op-60">知识库 code（可选，<span class="font-mono">X-Kb-Code</span>）</div>
          <NInput v-model:value="kbCode" placeholder="留空表示不指定" clearable />
        </div>
        <div>
          <div class="mb-4px text-12px op-60">
            业务领域 code（可选，<span class="font-mono">X-Business-Domain-Code</span>）
          </div>
          <NInput v-model:value="businessDomainCode" placeholder="留空表示不指定" clearable />
        </div>
      </div>

      <div v-if="tasks.length" class="mt-16px">
        <div class="mb-8px flex items-center gap-12px">
          <span class="text-13px font-500">待上传 {{ tasks.length }} 个文件</span>
          <NButton size="tiny" quaternary :disabled="uploading" @click="clearTasks">清空</NButton>
        </div>

        <article v-for="task in tasks" :key="task.id" class="mb-10px rd-6px bg-#f8f8f8 px-12px py-10px dark:bg-#262626">
          <div class="flex flex-wrap items-center gap-8px">
            <span class="break-all text-13px">{{ task.name }}</span>
            <span class="text-12px op-55">{{ formatBytes(task.size) }}</span>

            <NTag v-if="task.status === 'pending'" size="tiny" :bordered="false">待上传</NTag>
            <NTag v-else-if="task.status === 'uploading'" size="tiny" type="info" :bordered="false">上传中</NTag>
            <NTag v-else-if="task.status === 'done'" size="tiny" type="success" :bordered="false">成功</NTag>
            <NTag v-else size="tiny" type="error" :bordered="false">失败</NTag>

            <div class="flex-1" />

            <NButton v-if="!uploading" size="tiny" quaternary @click="removeTask(task.id)">移除</NButton>
          </div>

          <NProgress
            v-if="task.status === 'uploading' || task.status === 'done' || task.status === 'failed'"
            class="mt-6px"
            type="line"
            :percentage="task.percent"
            :status="progressStatus(task)"
            :show-indicator="false"
            :height="6"
          />

          <div v-if="task.status === 'done'" class="mt-6px flex flex-wrap items-center gap-12px text-12px">
            <span>
              doc_id：<span class="font-mono">{{ task.docId }}</span>
            </span>
            <span>
              sha256：<span class="font-mono">{{ shortDigest(task.sha256) }}</span>
            </span>
          </div>

          <div v-if="task.status === 'failed'" class="mt-6px text-12px text-#d03050">{{ task.message }}</div>
        </article>

        <NButton type="primary" class="mt-8px" :loading="uploading" :disabled="!hasPending" @click="startUpload">
          开始上传
        </NButton>
      </div>

      <NAlert v-if="lastUpload" class="mt-16px" type="success" :bordered="false" title="上传成功">
        <div>doc_id：<span class="font-mono">{{ lastUpload.doc_id }}</span></div>
        <div>
          sha256：<span class="font-mono">{{ shortDigest(lastUpload.sha256) }}</span>
          <span class="op-55">（前 8 位）</span>
        </div>
        <div>大小：{{ formatBytes(lastUpload.size) }} · 后缀：{{ lastUpload.suffix }}</div>
      </NAlert>
    </NCard>

    <NCard :bordered="false" class="card-wrapper" title="已上传文档">
      <template #header-extra>
        <NButton size="tiny" quaternary :loading="documentsLoading" @click="loadDocuments">
          <template #icon>
            <IconMdiRefresh />
          </template>
          刷新
        </NButton>
      </template>

      <NAlert v-if="documentsError" class="mb-12px" type="error" :bordered="false" :title="documentsError" />

      <NEmpty v-if="!documents.length && !documentsLoading" size="small" description="还没有上传过文档" class="py-24px" />

      <div v-else class="overflow-x-auto">
        <table class="doc-table w-full text-13px">
          <thead>
            <tr>
              <th class="text-left">名称</th>
              <th class="text-left">大小</th>
              <th class="text-left">后缀</th>
              <th class="text-left">上传时间</th>
              <th class="text-left">最近一次运行</th>
              <th class="text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="document in documents" :key="document.doc_id">
              <td>
                <div class="break-all">{{ document.name }}</div>
                <div class="font-mono text-11px op-50">{{ document.doc_id }}</div>
              </td>
              <td>{{ formatBytes(document.size) }}</td>
              <td>{{ document.suffix || '—' }}</td>
              <td>{{ formatDateTime(document.uploaded_at) }}</td>
              <td>
                <template v-if="lastRunOf(document)">
                  <div class="flex flex-wrap items-center gap-6px">
                    <NTag size="tiny" :type="runOk(document) ? 'success' : 'error'" :bordered="false">
                      {{ runOk(document) ? '成功' : '失败' }}
                    </NTag>
                    <NTag v-for="stage in runStages(document)" :key="stage" size="tiny" :bordered="false">
                      {{ stage }}
                    </NTag>
                  </div>
                  <div class="mt-4px text-11px op-55">
                    元素 {{ runCount(document, 'element_count') }} · 切片 {{ runCount(document, 'chunk_count') }} ·
                    {{ formatDateTime(runAt(document)) }}
                  </div>
                </template>
                <span v-else class="op-50">尚未运行</span>
              </td>
              <td class="text-right">
                <NButton size="tiny" type="error" quaternary @click="confirmDelete(document)">删除</NButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </NCard>
  </NSpace>
</template>

<style scoped>
.doc-table {
  border-collapse: collapse;
}

.doc-table th {
  padding: 8px 10px;
  font-weight: 500;
  white-space: nowrap;
  border-bottom: 1px solid rgba(128, 128, 128, 0.24);
  opacity: 0.65;
}

.doc-table td {
  padding: 10px;
  vertical-align: top;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
}

.doc-table tbody tr:hover {
  background-color: rgba(128, 128, 128, 0.07);
}
</style>
