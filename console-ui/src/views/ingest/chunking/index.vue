<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { NAlert, NCard, NGi, NGrid, NInputNumber, NSelect, NSpace, NSpin, NTag, NTooltip } from 'naive-ui';
import ServiceLights from '../_shared/service-lights.vue';
import ConfigGroupEditor from '../_shared/config-group-editor.vue';
import { type ConfigGroup, errorText, fetchConfigCatalog } from '@/service/api/ingest-console';

defineOptions({ name: 'IngestChunking' });

/** 下游二次切片（**请求级**参数，编排器按 content_type 下发，不是环境变量） */
const RUNTIME_CHUNKING = [
  { contentType: 'text', chunkSize: 512, overlap: 100, note: '正文类内容；512 token 是二次切片的硬阈值' },
  { contentType: 'code', chunkSize: 1500, overlap: 0, note: '代码类内容；不重叠，避免重复语义' }
];

/** `TextTruncator` 的字符上限：超过会被**静默截断** */
const TEXT_TRUNCATOR_LIMIT = 1200;

const catalogLoading = ref(false);
const catalogError = ref('');
const parseGroups = ref<ConfigGroup[]>([]);
const chunkGroups = ref<ConfigGroup[]>([]);

const parseChunkingGroups = computed<ConfigGroup[]>(() =>
  parseGroups.value
    .map(group => ({ ...group, items: group.items.filter(item => item.name.startsWith('CHUNKING_')) }))
    .filter(group => group.items.length > 0)
);

const chunkingItemCount = computed(() =>
  parseChunkingGroups.value.reduce((sum, group) => sum + group.items.length, 0)
);

const asciiConfigItem = computed(() =>
  chunkGroups.value.flatMap(group => group.items).find(item => item.name === 'INGEST_CHUNK_ASCII_CHARS_PER_TOKEN')
);

async function loadCatalog() {
  catalogLoading.value = true;

  const { data, error } = await fetchConfigCatalog();

  if (error || !data) {
    catalogError.value = error ? errorText(error) : '读取开关目录失败';
    parseGroups.value = [];
    chunkGroups.value = [];
    catalogLoading.value = false;
    return;
  }

  catalogError.value = '';
  const groups = data.groups || [];
  parseGroups.value = groups.filter(group => group.service === 'parse');
  chunkGroups.value = groups.filter(group => group.service === 'chunk');

  const asciiDefault = Number(asciiConfigItem.value?.default);
  if (Number.isFinite(asciiDefault) && asciiDefault > 0) {
    asciiCharsPerToken.value = asciiDefault;
  }

  catalogLoading.value = false;
}

// --------------------------------------------------------------------------- //
// 换算器
// --------------------------------------------------------------------------- //
type LangMode = 'mixed' | 'ascii' | 'chinese';

const textLength = ref<number | null>(1000);
const langMode = ref<LangMode>('mixed');
const asciiCharsPerToken = ref<number>(4);

const langOptions: { label: string; value: LangMode }[] = [
  { label: '中文 / ASCII 混合（各占一半）', value: 'mixed' },
  { label: '纯 ASCII（英文、代码）', value: 'ascii' },
  { label: '纯中文', value: 'chinese' }
];

const effectiveAsciiRate = computed(() => {
  const rate = Number(asciiCharsPerToken.value);
  return Number.isFinite(rate) && rate > 0 ? rate : 4;
});

const estimate = computed(() => {
  const chars = Math.max(0, Math.floor(Number(textLength.value) || 0));
  const rate = effectiveAsciiRate.value;

  let tokens = 0;
  if (langMode.value === 'chinese') {
    tokens = chars; // 中文 ≈ 1 字符/token
  } else if (langMode.value === 'ascii') {
    tokens = chars / rate; // ASCII ≈ 4 字符/token
  } else {
    tokens = chars / 2 + chars / 2 / rate; // 混合：中英各一半
  }

  const estimatedTokens = Math.ceil(tokens);
  const willSplit = estimatedTokens > 512;
  const willTruncate = chars > TEXT_TRUNCATOR_LIMIT;

  let conclusion = '安全：既不会被 TextTruncator 截断，也落在 512 token 之内，下游不会二次切片。';
  if (willTruncate && willSplit) {
    conclusion =
      '双重风险：会先被 TextTruncator 静默截断到 1200 字符，剩下的部分仍超过 512 token、会被下游二次切开（多块继承同一 element_id，可能撞「序号重复」硬闸门）。建议在解析侧就拆成多段。';
  } else if (willTruncate) {
    conclusion = `会被静默截断：超过 TextTruncator 的 ${TEXT_TRUNCATOR_LIMIT} 字符上限，超出部分不会报错、直接丢。建议在解析侧降低 CHUNKING_MAX_CHARACTERS 或先分段。`;
  } else if (willSplit) {
    conclusion =
      '会被二次切开：虽然没超 1200 字符，但估算 token 超过 512，下游 chunk-service 会把它切成多块并继承同一 element_id，可能撞「序号重复」硬闸门。';
  }

  return { chars, rate, estimatedTokens, willSplit, willTruncate, conclusion };
});

onMounted(loadCatalog);
</script>

<template>
  <NSpace vertical :size="16">
    <ServiceLights />

    <NAlert type="warning" :bordered="false" title="根因：解析侧用「字符」，下游用「token」，两者不是一回事">
      <p class="mb-0 mt-0 text-13px leading-22px">
        上游解析服务（unstructured）的 <span class="font-mono">CHUNKING_*</span> 开关全部以
        <span class="font-500">字符</span>为单位；下游 chunk-service 的二次切片以
        <span class="font-500">token</span> 为单位。中文里 1 个字符 ≈ 1 个 token，英文里 4 个字符 ≈ 1 个 token ——
        所以「解析侧看着没超上限」的文本，到了下游完全可能超过 512 token 被再切一刀，切出来的多块继承同一个
        <span class="font-mono">element_id</span>，就会撞上「序号重复」硬闸门。
      </p>
    </NAlert>

    <NCard :bordered="false" class="card-wrapper">
      <NAlert v-if="catalogError" class="mb-12px" type="error" :bordered="false" :title="catalogError" />
      <NSpin :show="catalogLoading">
        <ConfigGroupEditor
          :groups="parseChunkingGroups"
          title="① 解析侧切片开关（单位 = 字符，可改）"
          description="来自 GET /config/catalog 中 service === 'parse' 且变量名以 CHUNKING_ 开头的项。这些是解析服务读的环境变量，改完需要重启解析服务。"
          empty-hint="目录里没有 parse 服务的 CHUNKING_* 开关"
        />
        <div v-if="chunkingItemCount" class="text-12px op-55">
          共 {{ chunkingItemCount }} 个 CHUNKING_* 开关。
        </div>
      </NSpin>
    </NCard>

    <NCard :bordered="false" class="card-wrapper" title="② 下游二次切片参数（请求级，只读）">
      <p class="mb-12px mt-0 text-12px leading-20px op-65">
        这些<span class="font-500">不是环境变量</span>，而是编排器在每次请求时按
        <span class="font-mono">content_type</span> 下发给 chunk-service 的参数。<span class="font-500"
          >改需改代码</span
        >（改动请改编排器 / 契约里的默认值）。
      </p>

      <NGrid :x-gap="16" :y-gap="16" responsive="screen" item-responsive>
        <NGi v-for="item in RUNTIME_CHUNKING" :key="item.contentType" span="24 s:24 m:12">
          <div class="rd-8px bg-#f8f8f8 px-16px py-12px dark:bg-#262626">
            <div class="flex items-center gap-8px">
              <NTag size="small" type="info" :bordered="false" class="font-mono">{{ item.contentType }}</NTag>
              <span class="text-12px op-55">请求级参数</span>
            </div>
            <div class="mt-10px flex flex-wrap items-baseline gap-24px">
              <div>
                <div class="text-12px op-60">chunk_size</div>
                <div class="text-20px font-500">{{ item.chunkSize }} <span class="text-12px op-60">token</span></div>
              </div>
              <div>
                <div class="text-12px op-60">overlap</div>
                <div class="text-20px font-500">{{ item.overlap }} <span class="text-12px op-60">token</span></div>
              </div>
            </div>
            <div class="mt-8px text-12px leading-18px op-60">{{ item.note }}</div>
          </div>
        </NGi>
      </NGrid>
    </NCard>

    <NCard :bordered="false" class="card-wrapper">
      <NSpin :show="catalogLoading">
        <ConfigGroupEditor
          :groups="chunkGroups"
          title="③ 二次切片服务开关（可改）"
          description="来自 GET /config/catalog 中 service === 'chunk' 的分组。INGEST_CHUNK_SPLITTER_BACKEND 决定用哪个切分后端，INGEST_CHUNK_ASCII_CHARS_PER_TOKEN 是 token 估算用的 ASCII 字符/token 比值。"
          empty-hint="目录里没有 chunk 服务的分组"
        />
      </NSpin>
    </NCard>

    <NCard :bordered="false" class="card-wrapper" title="④ 换算器：这段文本会不会出事？">
      <div class="grid gap-12px sm:grid-cols-3">
        <div>
          <div class="mb-4px text-12px op-60">文本长度（字符）</div>
          <NInputNumber v-model:value="textLength" class="w-full" :min="0" :show-button="false" placeholder="输入字符数" />
        </div>
        <div>
          <div class="mb-4px text-12px op-60">语言构成</div>
          <NSelect v-model:value="langMode" :options="langOptions" />
        </div>
        <div>
          <div class="mb-4px text-12px op-60">
            ASCII 字符 / token（<span class="font-mono">ASCII_CHARS_PER_TOKEN</span>）
          </div>
          <NInputNumber v-model:value="asciiCharsPerToken" class="w-full" :min="1" :max="16" :show-button="false" />
        </div>
      </div>

      <div class="mt-16px overflow-x-auto">
        <table class="calc-table w-full text-13px">
          <thead>
            <tr>
              <th class="text-left">判定项</th>
              <th class="text-left">结果</th>
              <th class="text-left">说明</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>估算 token 数</td>
              <td>
                <span class="text-16px font-500 font-mono">≈ {{ estimate.estimatedTokens }}</span>
                <span class="ml-4px text-12px op-55">token</span>
              </td>
              <td class="op-70">
                {{ estimate.chars }} 字符 ·
                {{ langMode === 'chinese' ? '中文 1 字符/token' : `${estimate.rate} 字符/token` }}
                <span v-if="langMode === 'mixed'">（中英各半：中文按 1 字符/token，ASCII 按 {{ estimate.rate }}）</span>
              </td>
            </tr>
            <tr>
              <td>超过 512 token（text 通道 <span class="font-mono">chunk_size</span>）</td>
              <td>
                <NTag size="small" :type="estimate.willSplit ? 'warning' : 'success'" :bordered="false">
                  {{ estimate.willSplit ? '会被切开' : '安全' }}
                </NTag>
              </td>
              <td class="op-70">
                {{
                  estimate.willSplit
                    ? '下游会二次切片；多块继承同一个 element_id，可能撞「序号重复」硬闸门'
                    : '在 512 token 之内，原样透传（resplit = false）'
                }}
              </td>
            </tr>
            <tr>
              <td>超过 {{ TEXT_TRUNCATOR_LIMIT }} 字符（TextTruncator 上限）</td>
              <td>
                <NTag size="small" :type="estimate.willTruncate ? 'error' : 'success'" :bordered="false">
                  {{ estimate.willTruncate ? '会被截断' : '安全' }}
                </NTag>
              </td>
              <td class="op-70">
                {{
                  estimate.willTruncate
                    ? `超出部分会被静默丢弃，不报错（${TEXT_TRUNCATOR_LIMIT} 字符上限）`
                    : '在 TextTruncator 上限之内，不会被截断'
                }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <NAlert
        class="mt-16px"
        :type="estimate.willTruncate ? 'error' : estimate.willSplit ? 'warning' : 'success'"
        :bordered="false"
        title="结论"
      >
        {{ estimate.conclusion }}
      </NAlert>

      <div class="mt-12px text-12px leading-20px op-60">
        注：<span class="font-mono">code</span> 通道的
        <span class="font-mono">chunk_size = 1500</span>（overlap 0），因此代码类内容在 1500 token 以内不会被二次切片；
        但 TextTruncator 的 {{ TEXT_TRUNCATOR_LIMIT }} 字符上限与 content_type 无关，仍然生效。
        <NTooltip trigger="hover">
          <template #trigger>
            <span class="ml-4px cursor-help underline decoration-dotted">为什么会「序号重复」？</span>
          </template>
          一个解析元素被切成多个 chunk 后，chunk_index 全局递增但 element_id 相同，主服务的契约守卫会把「同一
          element_id 出现多次」判定为序号重复，从而拒绝入库。
        </NTooltip>
      </div>
    </NCard>
  </NSpace>
</template>

<style scoped>
.calc-table {
  border-collapse: collapse;
}

.calc-table th {
  padding: 8px 10px;
  font-weight: 500;
  white-space: nowrap;
  border-bottom: 1px solid rgba(128, 128, 128, 0.24);
  opacity: 0.65;
}

.calc-table td {
  padding: 10px;
  vertical-align: top;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
}
</style>
