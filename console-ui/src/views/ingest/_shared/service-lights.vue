<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { NAlert, NButton, NCard, NSpin, NTag, NTooltip } from 'naive-ui';
import IconMdiRefresh from '~icons/mdi/refresh';
import { type PipelineService, errorText, fetchHealth } from '@/service/api/ingest-console';

defineOptions({ name: 'IngestServiceLights' });

const loading = ref(false);
const services = ref<PipelineService[]>([]);
const errorMessage = ref('');

/** 拉 `/health` 的 `pipeline[]`；后端没起来时明确提示 */
async function load() {
  loading.value = true;

  const { data, error } = await fetchHealth();

  if (error || !data) {
    services.value = [];
    errorMessage.value = error ? errorText(error) : '健康检查返回为空';
  } else {
    services.value = data.pipeline || [];
    errorMessage.value = '';
  }

  loading.value = false;
}

onMounted(load);
</script>

<template>
  <NCard :bordered="false" class="card-wrapper" size="small">
    <div class="flex flex-wrap items-center gap-12px">
      <span class="text-13px font-500">服务存活</span>

      <NSpin :show="loading" size="small">
        <div class="flex flex-wrap items-center gap-8px">
          <NTooltip v-for="item in services" :key="item.name" trigger="hover" placement="bottom-start">
            <template #trigger>
              <button
                type="button"
                class="flex cursor-pointer items-center gap-6px border-none bg-transparent px-8px py-4px rd-6px transition-colors hover:bg-#f2f2f2 dark:hover:bg-#2a2a2a"
                @click="load"
              >
                <span class="size-10px rd-full" :class="item.alive ? 'bg-#18a058' : 'bg-#d03050'" />
                <span class="text-13px">{{ item.name }}</span>
                <NTag size="tiny" :bordered="false" :type="item.kind === 'managed' ? 'info' : 'default'">
                  {{ item.kind }}
                </NTag>
              </button>
            </template>
            <div class="max-w-360px leading-20px">
              <div class="font-500">{{ item.title || item.name }}</div>
              <div>地址：{{ item.url || '—' }}</div>
              <div>端口：{{ item.port ?? '—' }}</div>
              <div>状态：{{ item.alive ? '存活' : '不可达' }}</div>
              <div>类型：{{ item.kind === 'managed' ? '受管（控制台可启停）' : '外部依赖（只能探活）' }}</div>
              <div v-if="item.pid">PID：{{ item.pid }}</div>
              <div v-if="item.note">说明：{{ item.note }}</div>
            </div>
          </NTooltip>

          <span v-if="!services.length && !loading && !errorMessage" class="text-13px op-60">没有服务信息</span>
        </div>
      </NSpin>

      <NButton size="tiny" quaternary :loading="loading" @click="load">
        <template #icon>
          <IconMdiRefresh />
        </template>
        刷新
      </NButton>
      <span class="text-12px op-50">点灯也可刷新</span>
    </div>

    <NAlert v-if="errorMessage" class="mt-8px" type="error" :bordered="false" :title="errorMessage">
      请先在项目根目录启动 console-service（监听 127.0.0.1:10010），或确认 Vite 代理
      <span class="font-mono">/console-api</span> 指向正确。
    </NAlert>
  </NCard>
</template>

<style scoped></style>
