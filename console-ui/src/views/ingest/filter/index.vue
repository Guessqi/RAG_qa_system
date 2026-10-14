<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { NAlert, NCard, NEmpty, NInput, NScrollbar, NSpace, NSpin, NSwitch, NTag, NTooltip } from 'naive-ui';
import ServiceLights from '../_shared/service-lights.vue';
import ConfigGroupEditor from '../_shared/config-group-editor.vue';
import {
  type ConfigGroup,
  type MetadataFieldsResponse,
  errorText,
  fetchConfigCatalog,
  fetchMetadataFields
} from '@/service/api/ingest-console';

defineOptions({ name: 'IngestFilter' });

// --------------------------------------------------------------------------- //
// (a) 过滤服务的可调开关 —— 数据源 GET /config/catalog 里 service === 'filter' 的分组
// --------------------------------------------------------------------------- //
const catalogLoading = ref(false);
const catalogError = ref('');
const filterGroups = ref<ConfigGroup[]>([]);

async function loadCatalog() {
  catalogLoading.value = true;

  const { data, error } = await fetchConfigCatalog();

  if (error || !data) {
    catalogError.value = error ? errorText(error) : '读取开关目录失败';
    filterGroups.value = [];
  } else {
    catalogError.value = '';
    filterGroups.value = (data.groups || []).filter(group => group.service === 'filter');
  }

  catalogLoading.value = false;
}

// --------------------------------------------------------------------------- //
// (b) 元数据字段白名单 —— GET /config/metadata-fields（只读）
// --------------------------------------------------------------------------- //
const metadata = ref<MetadataFieldsResponse | null>(null);
const metadataLoading = ref(false);
const metadataError = ref('');
const metadataKeyword = ref('');
const onlyRequired = ref(false);

function isRequired(field: string): boolean {
  return (metadata.value?.required || []).includes(field);
}

const requiredFields = computed(() => metadata.value?.required || []);

const visibleFields = computed(() => {
  const list = metadata.value?.fields || [];
  const word = metadataKeyword.value.trim().toLowerCase();

  return list.filter(field => {
    if (onlyRequired.value && !isRequired(field)) return false;
    return !word || field.toLowerCase().includes(word);
  });
});

const requiredCountInView = computed(() => visibleFields.value.filter(field => isRequired(field)).length);

async function loadMetadata() {
  metadataLoading.value = true;

  const { data, error } = await fetchMetadataFields();

  if (error || !data) {
    metadata.value = null;
    metadataError.value = error ? errorText(error) : '读取元数据字段清单失败';
  } else {
    metadata.value = data;
    metadataError.value = '';
  }

  metadataLoading.value = false;
}

onMounted(() => {
  loadCatalog();
  loadMetadata();
});
</script>

<template>
  <NSpace vertical :size="16">
    <ServiceLights />

    <NCard :bordered="false" class="card-wrapper">
      <NAlert v-if="catalogError" class="mb-12px" type="error" :bordered="false" :title="catalogError" />
      <NSpin :show="catalogLoading">
        <ConfigGroupEditor
          :groups="filterGroups"
          title="过滤服务开关（可改）"
          description="来自 GET /config/catalog 中 service === 'filter' 的分组。三态：default 是源码默认、override 是控制台写入、effective 是实际生效；标「已覆盖」的行表示控制台写过值。保存时只提交改动过的项，响应里 restart_required 非空会提示重启。"
          empty-hint="目录里没有 filter 服务的分组（检查后端 GET /config/catalog）"
        />
      </NSpin>
    </NCard>

    <NCard :bordered="false" class="card-wrapper" title="元数据字段白名单（只读）">
      <template #header-extra>
        <NTag size="tiny" type="info" :bordered="false">只读</NTag>
      </template>

      <p class="mb-12px mt-0 text-12px leading-20px op-65">
        这是主服务源码里的常量（<span class="font-mono">{{
          metadata?.source || 'reemoon-ai-sys/app/constants/ingest_metadata.py'
        }}</span
        >），<span class="font-500">改它要改代码</span>，控制台只负责展示，保证「哪些字段会被入库、哪些会被丢掉」看得见。
      </p>

      <NAlert v-if="metadataError" class="mb-12px" type="error" :bordered="false" :title="metadataError" />

      <div class="mb-12px flex flex-wrap items-center gap-12px">
        <NInput v-model:value="metadataKeyword" class="w-240px" clearable placeholder="搜索字段名" />
        <div class="flex items-center gap-8px">
          <NSwitch v-model:value="onlyRequired" size="small" />
          <span class="text-13px">只看必留字段</span>
        </div>
        <template v-if="metadata">
          <NTag size="small" :bordered="false">白名单共 {{ metadata.total }} 个字段</NTag>
          <NTag size="small" type="warning" :bordered="false">必留 {{ requiredFields.length }} 个</NTag>
          <NTag size="small" :bordered="false">当前显示 {{ visibleFields.length }} 个</NTag>
          <span v-if="metadata.mtime" class="text-12px op-50">源码 mtime：{{ metadata.mtime }}</span>
        </template>
      </div>

      <NSpin :show="metadataLoading">
        <NEmpty
          v-if="!visibleFields.length"
          size="small"
          :description="metadata ? '没有匹配的字段' : '没有读到字段清单'"
          class="py-24px"
        />

        <NScrollbar v-else style="max-height: 360px">
          <div class="flex flex-wrap gap-8px pr-8px">
            <NTooltip
              v-for="field in visibleFields"
              :key="field"
              trigger="hover"
              :disabled="!isRequired(field)"
              placement="top"
            >
              <template #trigger>
                <NTag
                  size="small"
                  :bordered="false"
                  :type="isRequired(field) ? 'warning' : 'default'"
                  class="font-mono"
                >
                  {{ field }}
                  <span v-if="isRequired(field)" class="ml-4px text-11px">必留</span>
                </NTag>
              </template>
              在 EMBED_METADATA_WHITELIST 里 —— 参与 embedding 前拼接，必须保留
            </NTooltip>
          </div>
        </NScrollbar>

        <div v-if="visibleFields.length" class="mt-8px text-12px op-55">
          其中必留 <span class="font-500">{{ requiredCountInView }}</span> 个（橙色标「必留」）。
        </div>
      </NSpin>
    </NCard>
  </NSpace>
</template>

<style scoped></style>
