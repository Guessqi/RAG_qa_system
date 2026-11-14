<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { NAlert, NButton, NSpin } from 'naive-ui';
import IconArrowRight from '~icons/lucide/arrow-right';
import IconRefresh from '~icons/lucide/refresh-cw';
import { type ServiceInfo, errorText, fetchServices } from '@/service/api/ingest-console';
import '@/styles/css/ingest-workspace.css';

const loading = ref(false);
const error = ref('');
const services = ref<ServiceInfo[]>([]);
const stages = computed(() => [
  { key: 'parse', index: '01', title: '文档解析', description: 'Unstructured Parser 提取元素、版面与元数据。', service: findService(['parser', 'unstructured']), route: '/ingest/endpoints' },
  { key: 'filter', index: '02', title: '内容清洗', description: '过滤噪声、规范字段并保留来源信息。', service: findService(['filter']), route: '/ingest/filter' },
  { key: 'chunk', index: '03', title: '智能切片', description: '按规则和语义边界生成可检索切片。', service: findService(['chunk']), route: '/ingest/chunking' },
  { key: 'embed', index: '04', title: '向量化', description: '通过已配置模型生成 Embedding。', service: findService(['embed', 'model']), route: '/ingest/models' },
  { key: 'sink', index: '05', title: '输出写入', description: '把标准化结果交付到启用的输出目标。', service: undefined, route: '/ingest/outputs' }
]);
function findService(names: string[]) { return services.value.find(item => names.some(name => `${item.name} ${item.title || ''}`.toLowerCase().includes(name))); }
async function load() {
  loading.value = true; error.value = '';
  try {
    const response = await fetchServices();
    if (response.error || !response.data) error.value = response.error ? errorText(response.error) : '服务状态没有返回数据';
    else services.value = response.data.services || [];
  } catch (caught) { error.value = errorText(caught); }
  finally { loading.value = false; }
}
onMounted(load);
</script>

<template>
  <main class="ingest-workspace">
    <header class="iw-page-head"><div><div class="iw-eyebrow">PROCESSING PIPELINE</div><h1>解析流水线</h1><p class="iw-subtitle">用统一契约串联解析、清洗、切片、向量化与输出，每个阶段可独立替换。</p></div><NButton :loading="loading" @click="load"><template #icon><IconRefresh/></template>刷新状态</NButton></header>
    <NAlert v-if="error" type="error" :bordered="false" class="iw-alert">{{ error }}</NAlert>
    <NSpin :show="loading">
      <section class="iw-stage-grid">
        <article v-for="stage in stages" :key="stage.key" class="iw-stage-card">
          <div class="iw-stage-top"><span>{{ stage.index }}</span><i :class="{ online: stage.service?.alive, unknown: !stage.service }"></i></div>
          <h2>{{ stage.title }}</h2><p>{{ stage.description }}</p>
          <div class="iw-stage-service"><b>{{ stage.service?.title || stage.service?.name || '配置驱动阶段' }}</b><small v-if="stage.service">{{ stage.service.alive ? '服务在线' : '服务离线' }} · {{ stage.service.url }}</small><small v-else>状态由运行任务与目标配置决定</small></div>
          <RouterLink :to="stage.route">查看配置 <IconArrowRight/></RouterLink>
        </article>
      </section>
      <section class="iw-panel iw-contract-panel"><div><div class="iw-eyebrow">CONTRACT FIRST</div><h2>阶段之间只传递标准化文档契约</h2><p>解析器、模型和数据库连接器都通过接口适配，避免把产品锁定在单一组件上。</p></div><RouterLink to="/ingest/dictionary" class="iw-button">查看数据字典</RouterLink></section>
    </NSpin>
  </main>
</template>
