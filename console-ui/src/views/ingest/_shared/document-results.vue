<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { NAlert, NButton, NEmpty, NModal, NPagination, NSpin } from 'naive-ui';
import { type DocumentDetailResponse, errorText, fetchDocumentDetail } from '@/service/api/ingest-console';
import { displayValue, formatDuration } from './index';

const show = defineModel<boolean>('show', { required: true });
const props = defineProps<{ docId: string }>();
const loading = ref(false);
const error = ref('');
const data = ref<DocumentDetailResponse | null>(null);
const tab = ref('parse');
const page = ref(1);
let request = 0;
const tabs = [{ key: 'parse', label: '解析元素' }, { key: 'filter', label: '清洗结果' }, { key: 'chunk', label: '切片结果' }, { key: 'info', label: '运行信息' }];
const stage = computed(() => data.value?.run?.stages?.[tab.value]);
const items = computed(() => (tab.value === 'chunk' ? stage.value?.chunks : stage.value?.elements) || []);
const visible = computed(() => items.value.slice((page.value - 1) * 10, page.value * 10));
const warnings = computed(() => [...(data.value?.run?.warnings || []), ...(stage.value?.warnings || [])]);
watch(tab, () => { page.value = 1; });
async function load() {
  const token = ++request;
  loading.value = true;
  error.value = '';
  data.value = null;
  try {
    const response = await fetchDocumentDetail(props.docId);
    if (request !== token) return;
    if (response.error || !response.data) error.value = response.error ? errorText(response.error) : '读取结果失败';
    else data.value = response.data;
  } catch (caught) { if (request === token) error.value = errorText(caught); }
  finally { if (request === token) loading.value = false; }
}
watch(() => [show.value, props.docId] as const, ([open]) => {
  if (open && props.docId) { tab.value = 'parse'; page.value = 1; load(); }
  else { request++; loading.value = false; }
}, { immediate: true });
</script>

<template>
  <NModal v-model:show="show" preset="card" title="文档处理结果" class="iw-result-dialog" :style="{ width: '900px', maxWidth: 'calc(100vw - 32px)' }">
    <NSpin :show="loading">
      <NAlert v-if="error" type="error" :bordered="false">{{ error }}<NButton size="small" class="ml-8px" @click="load">重试</NButton></NAlert>
      <template v-if="data">
        <div class="iw-result-name">{{ data.document.name }}<small>{{ data.document.doc_id }}</small></div>
        <NAlert v-if="data.run?.options?.parse_mode === 'emulate'" type="warning" :bordered="false" class="iw-result-alert">这是历史模拟解析结果，不代表真实文档的解析效果。</NAlert>
        <NAlert v-if="data.run && !data.run.ok" type="error" :bordered="false" class="iw-result-alert">
          <div v-for="(item, index) in data.run.errors" :key="index">{{ item.message }}</div>
          <div v-if="!data.run.errors?.length">本次处理未成功，请查看阶段详情。</div>
        </NAlert>
        <div class="iw-result-tabs"><button v-for="item in tabs" :key="item.key" :class="{ active: tab === item.key }" @click="tab = item.key">{{ item.label }}</button><span class="iw-muted">向量化尚未接入控制台</span></div>
        <div v-if="!data.run" class="iw-empty"><NEmpty description="文件已上传，尚无处理结果" /></div>
        <div v-else-if="tab === 'info'">
          <dl class="iw-run-info"><dt>任务编号</dt><dd>{{ data.run.run_id }}</dd><dt>耗时</dt><dd>{{ formatDuration(data.run.elapsed_ms) }}</dd><dt>结果</dt><dd>{{ data.run.ok ? '处理完成' : '处理失败' }}</dd></dl>
          <div v-for="(value, key) in data.run.stages" :key="key" class="iw-result-entry"><div class="iw-result-entry-head"><b>{{ key }}</b><span>{{ value.ok ? '完成' : '失败' }} · {{ formatDuration(value.elapsed_ms) }}</span></div><p v-if="value.error">{{ value.error }}</p><p v-else>输出 {{ value.count ?? 0 }} 个元素 / 切片</p><NAlert v-if="value.fallback_note" type="warning" :bordered="false">{{ value.fallback_note }}</NAlert></div>
        </div>
        <template v-else>
          <div v-if="stage" class="iw-result-caption">共 {{ stage.count ?? items.length }} 项 · 耗时 {{ formatDuration(stage.elapsed_ms) }} · 以接口返回的预览内容为准</div>
          <NAlert v-if="stage?.error" type="error" :bordered="false" class="iw-result-alert">{{ stage.error }}</NAlert>
          <NAlert v-if="stage?.fallback_note" type="warning" :bordered="false" class="iw-result-alert">{{ stage.fallback_note }}</NAlert>
          <article v-for="(item, index) in visible" :key="item.chunk_id || item.element_id || index" class="iw-result-entry">
            <div class="iw-result-entry-head"><b>{{ item.content_type || 'text' }} · {{ item.metadata?.page || item.metadata?.page_number ? '第 ' + (item.metadata?.page || item.metadata?.page_number) + ' 页' : '无页码' }}</b><span>{{ item.chunk_id || item.element_id }} · {{ item.char_count ?? item.text?.length ?? 0 }} 字符</span></div>
            <pre>{{ item.text }}</pre>
            <p v-if="item.truncated" class="iw-truncated">当前正文预览已截断，字符总数以原始结果为准。</p>
            <p v-if="item.origin?.note" class="iw-origin">{{ item.origin.note }}</p>
            <details v-if="item.metadata && Object.keys(item.metadata).length"><summary>来源与元数据</summary><pre>{{ JSON.stringify(item.metadata, null, 2) }}</pre></details>
          </article>
          <div v-if="!items.length" class="iw-empty"><NEmpty :description="stage ? '该阶段没有返回内容' : '本次未执行该阶段'" /></div>
          <NPagination v-if="items.length > 10" v-model:page="page" :page-size="10" :item-count="items.length" size="small" />
        </template>
        <NAlert v-for="(warning, index) in warnings" :key="index" type="warning" :bordered="false" class="iw-result-alert">{{ displayValue(warning) }}</NAlert>
      </template>
    </NSpin>
  </NModal>
</template>
