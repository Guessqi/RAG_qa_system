<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { NAlert, NButton, NEmpty, NSpin } from 'naive-ui';
import IconRefresh from '~icons/lucide/refresh-cw';
import { type QueueMonitorResponse, errorText, fetchQueueMonitor } from '@/service/api/ingest-console';
import '@/styles/css/ingest-workspace.css';

const loading = ref(false);
const error = ref('');
const data = ref<QueueMonitorResponse | null>(null);
const autoRefresh = ref(true);
let timer: ReturnType<typeof setInterval> | undefined;
const summary = computed(() => data.value?.summary || { stream_count: 0, messages: 0, pending: 0, lag: 0, consumers: 0 });
const groups = computed(() => (data.value?.streams || []).flatMap(stream => stream.groups.map(group => ({ stream: stream.name, ...group }))));
async function load(silent = false) {
  if (!silent) loading.value = true;
  error.value = '';
  try {
    const response = await fetchQueueMonitor();
    if (response.error || !response.data) { data.value = null; error.value = response.error ? errorText(response.error) : '队列监控没有返回数据'; }
    else data.value = response.data;
  } catch (caught) { data.value = null; error.value = errorText(caught); }
  finally { loading.value = false; }
}
function formatIdle(ms: number) { if (ms < 1000) return `${ms} ms`; if (ms < 60000) return `${Math.round(ms / 1000)} 秒`; return `${Math.round(ms / 60000)} 分钟`; }
onMounted(() => { load(); timer = setInterval(() => { if (autoRefresh.value) load(true); }, 10000); });
onUnmounted(() => { if (timer) clearInterval(timer); });
</script>

<template>
  <main class="ingest-workspace">
    <header class="iw-page-head"><div><div class="iw-eyebrow">QUEUE OBSERVABILITY</div><h1>队列监控</h1><p class="iw-subtitle">只读查看 Redis Streams、Consumer Groups、待确认消息与消费积压。</p></div><div class="iw-head-actions"><label class="iw-auto-refresh"><input v-model="autoRefresh" type="checkbox"/>每 10 秒刷新</label><NButton :loading="loading" @click="load()"><template #icon><IconRefresh/></template>立即刷新</NButton></div></header>
    <NAlert v-if="error" type="warning" :bordered="false" class="iw-alert"><b>暂时无法读取队列</b><br/>{{ error }}。请在“基础连接”中检查 Redis MQ 配置与连通性。</NAlert>
    <section class="iw-metrics">
      <article class="iw-metric"><div class="iw-metric-head">Stream 数量</div><div class="iw-metric-number">{{ summary.stream_count }}</div><div class="iw-metric-note">匹配当前 stream 前缀</div></article>
      <article class="iw-metric"><div class="iw-metric-head">消息总量</div><div class="iw-metric-number">{{ summary.messages }}</div><div class="iw-metric-note">各 Stream 的当前长度</div></article>
      <article class="iw-metric"><div class="iw-metric-head">待确认 PEL</div><div class="iw-metric-number">{{ summary.pending }}</div><div class="iw-metric-note">Consumer Group 未 ACK</div></article>
      <article class="iw-metric"><div class="iw-metric-head">消费积压</div><div class="iw-metric-number">{{ summary.lag }}</div><div class="iw-metric-note">各 Consumer Group Lag 合计</div></article>
    </section>
    <NSpin :show="loading">
      <section class="iw-panel">
        <div class="iw-panel-head"><h2>Redis Streams <span class="iw-count">{{ data?.prefix || '—' }}*</span></h2><span class="iw-queue-address">{{ data?.address || '未连接' }}<template v-if="data"> · {{ data.elapsed_ms }} ms</template></span></div>
        <div v-if="data?.streams.length" class="iw-table-scroll"><table class="iw-doc-table iw-stream-table"><thead><tr><th>Stream</th><th>消息</th><th>Groups</th><th>Consumers</th><th>PEL</th><th>Lag</th><th>最新 ID</th></tr></thead><tbody><tr v-for="stream in data.streams" :key="stream.name"><td><b>{{ stream.name }}</b></td><td>{{ stream.length }}</td><td>{{ stream.group_count }}</td><td>{{ stream.consumer_count }}</td><td>{{ stream.pending }}</td><td>{{ stream.lag }}</td><td class="iw-time">{{ stream.last_generated_id || '—' }}</td></tr></tbody></table></div>
        <div v-else class="iw-empty"><NEmpty :description="error ? '队列不可用，暂无实时数据' : '已连接 Redis，但当前前缀下没有 Stream'"/></div>
      </section>
      <section class="iw-queue-lower">
        <div class="iw-panel"><div class="iw-panel-head"><h2>Consumer Groups <span class="iw-count">{{ groups.length }}</span></h2></div><div v-if="groups.length" class="iw-consumer-list"><article v-for="group in groups" :key="group.stream + group.name"><div><b>{{ group.name }}</b><small>{{ group.stream }} · 最近投递 {{ group.last_delivered_id || '—' }}</small></div><span>{{ group.consumer_count }} consumers · {{ group.pending }} PEL · {{ group.lag }} lag</span><ul v-if="group.consumers.length"><li v-for="consumer in group.consumers" :key="consumer.name"><b>{{ consumer.name }}</b><span>{{ consumer.pending }} pending · idle {{ formatIdle(consumer.idle_ms) }}</span></li></ul></article></div><div v-else class="iw-empty"><NEmpty description="没有发现 Consumer Group；当前 request/reply Stream 也可能未使用消费组"/></div></div>
        <div class="iw-panel iw-retry-note"><div class="iw-panel-head"><h2>重试与死信</h2></div><div><b>当前传输协议未暴露独立的重试队列和死信队列。</b><p>这里不使用估算或演示数据。后续引入统一重试策略时，可在同一监控接口中增加 retry / dead-letter 指标和处置入口。</p><RouterLink to="/ingest/endpoints" class="iw-link">检查 MQ 连接配置 →</RouterLink></div></div>
      </section>
    </NSpin>
  </main>
</template>
