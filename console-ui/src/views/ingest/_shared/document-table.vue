<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { NEmpty, NPagination } from 'naive-ui';
import IconFile from '~icons/lucide/file-text';
import { type DocumentMeta } from '@/service/api/ingest-console';
import { latestRun, useIngestStore } from '@/store/modules/ingest';
import { formatBytes, formatDateTime } from './index';

const props = withDefaults(defineProps<{ documents: DocumentMeta[]; allowDelete?: boolean; pageSize?: number }>(), { allowDelete: false, pageSize: 8 });
defineEmits<{ view: [document: DocumentMeta]; process: [document: DocumentMeta]; delete: [document: DocumentMeta] }>();
const store = useIngestStore();
const page = ref(1);
const rows = computed(() => props.documents.slice((page.value - 1) * props.pageSize, page.value * props.pageSize));
watch(() => props.documents, () => { page.value = 1; });
function count(document: DocumentMeta) {
  return store.recentRuns[document.doc_id]?.stages?.chunk?.count ?? latestRun(document)?.chunk_count ?? '—';
}
function fileStyle(document: DocumentMeta) {
  if (/docx?/i.test(document.suffix)) return 'word';
  if (/xlsx?|csv/i.test(document.suffix)) return 'sheet';
  return /md|txt/i.test(document.suffix) ? 'markdown' : '';
}
</script>

<template>
  <div v-if="documents.length" class="iw-table-scroll">
    <table class="iw-doc-table">
      <thead><tr><th>文档名称</th><th>知识库</th><th>处理状态</th><th>切片数</th><th>更新时间</th><th class="iw-align-right">操作</th></tr></thead>
      <tbody><tr v-for="document in rows" :key="document.doc_id">
        <td><div class="iw-document-cell"><span class="iw-file-icon" :class="fileStyle(document)"><IconFile /></span><div><b>{{ document.name }}</b><small>{{ formatBytes(document.size) }} · {{ document.suffix || '文件' }}</small></div></div></td>
        <td>{{ document.kb_code || '未指定' }}</td>
        <td><span class="iw-status" :class="store.documentState(document).key" :title="store.documentErrors[document.doc_id]"><i></i>{{ store.documentState(document).label }}</span></td>
        <td>{{ count(document) }}</td>
        <td class="iw-time">{{ formatDateTime(store.recentRuns[document.doc_id]?.at || latestRun(document)?.at || document.uploaded_at) }}</td>
        <td><div class="iw-row-actions">
          <button class="iw-link" @click="$emit('view', document)">{{ store.documentState(document).key === 'failed' ? '查看异常' : '查看结果' }}</button>
          <button class="iw-link muted" :disabled="store.batchRunning || store.activeDocuments[document.doc_id]" @click="$emit('process', document)">{{ latestRun(document) || store.recentRuns[document.doc_id] ? '重新处理' : '开始处理' }}</button>
          <button v-if="allowDelete" class="iw-link danger" :disabled="store.batchRunning || store.activeDocuments[document.doc_id]" @click="$emit('delete', document)">删除</button>
        </div></td>
      </tr></tbody>
    </table>
  </div>
  <div v-else class="iw-empty"><NEmpty description="暂无匹配文档" /></div>
  <div v-if="documents.length > pageSize" class="iw-pagination"><NPagination v-model:page="page" :page-size="pageSize" :item-count="documents.length" size="small" /></div>
</template>
