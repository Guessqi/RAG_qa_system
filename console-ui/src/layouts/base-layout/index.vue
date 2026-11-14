<script setup lang="ts">
import { computed, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import IconActivity from '~icons/lucide/activity';
import IconBell from '~icons/lucide/bell';
import IconBook from '~icons/lucide/book-open';
import IconBoxes from '~icons/lucide/boxes';
import IconChevron from '~icons/lucide/chevron-right';
import IconCpu from '~icons/lucide/cpu';
import IconDatabase from '~icons/lucide/database';
import IconFile from '~icons/lucide/file-text';
import IconHome from '~icons/lucide/house';
import IconMenu from '~icons/lucide/menu';
import IconMoon from '~icons/lucide/moon';
import IconPlug from '~icons/lucide/plug';
import IconSearch from '~icons/lucide/search';
import IconSettings from '~icons/lucide/settings-2';
import IconSun from '~icons/lucide/sun';
import IconUpload from '~icons/lucide/upload-cloud';
import { useThemeStore } from '@/store/modules/theme';
import '@/styles/css/product-shell.css';

defineOptions({ name: 'BaseLayout' });

interface NavItem { label: string; path: string; icon: typeof IconHome; badge?: string }

const route = useRoute();
const router = useRouter();
const themeStore = useThemeStore();
const collapsed = ref(false);
const mobileOpen = ref(false);
const headerSearch = ref('');
const groups: Array<{ label: string; items: NavItem[] }> = [
  { label: '工作空间', items: [
    { label: '总览', path: '/home', icon: IconHome },
    { label: '处理任务', path: '/ingest/tasks', icon: IconFile },
    { label: '上传文档', path: '/ingest/upload', icon: IconUpload }
  ] },
  { label: '处理与输出', items: [
    { label: '解析流水线', path: '/ingest/pipeline', icon: IconBoxes },
    { label: '队列监控', path: '/ingest/queue', icon: IconActivity },
    { label: '输出目标', path: '/ingest/outputs', icon: IconDatabase }
  ] },
  { label: '系统管理', items: [
    { label: '模型服务', path: '/ingest/models', icon: IconCpu },
    { label: '基础连接', path: '/ingest/endpoints', icon: IconPlug },
    { label: '数据字典', path: '/ingest/dictionary', icon: IconBook },
    { label: '系统设置', path: '/ingest/settings', icon: IconSettings }
  ] }
];
const flatItems = groups.flatMap(group => group.items);
const current = computed(() => flatItems.find(item => route.path === item.path));
function active(item: NavItem) { return route.path === item.path }
function go(path: string) { mobileOpen.value = false; router.push(path) }
function submitSearch() {
  const keyword = headerSearch.value.trim().toLowerCase();
  if (!keyword) return;
  const matched = flatItems.find(item => item.label.toLowerCase().includes(keyword) || item.path.toLowerCase().includes(keyword));
  if (matched) { headerSearch.value = ''; go(matched.path); }
}
</script>

<template>
  <div class="product-layout" :class="{ collapsed, 'mobile-open': mobileOpen, dark: themeStore.darkMode }">
    <aside class="product-sider">
      <button class="product-brand" aria-label="返回总览" @click="go('/home')"><span class="product-brand-mark"><IconFile /></span><span class="product-brand-copy"><strong>Unstructured</strong><small>DOCUMENT INTELLIGENCE</small></span></button>
      <div class="product-workspace"><span class="product-workspace-icon">UP</span><span class="product-workspace-copy"><strong>通用解析平台</strong><small>Production workspace</small></span><IconChevron class="product-workspace-chevron" /></div>
      <nav class="product-nav" aria-label="主导航"><section v-for="group in groups" :key="group.label"><div class="product-nav-label">{{ group.label }}</div><button v-for="item in group.items" :key="item.path" class="product-nav-item" :class="{ active: active(item) }" :title="collapsed ? item.label : undefined" @click="go(item.path)"><component :is="item.icon" /><span>{{ item.label }}</span><b v-if="item.badge" class="product-nav-badge">{{ item.badge }}</b></button></section></nav>
      <footer class="product-sider-foot"><div class="product-runtime"><span><i></i>控制台在线</span><b>v0.2</b></div><div class="product-profile"><span class="product-avatar">管</span><span><strong>平台管理员</strong><small>本地控制台</small></span></div></footer>
    </aside>
    <button class="product-overlay" aria-label="关闭导航" @click="mobileOpen = false"></button>
    <section class="product-main">
      <header class="product-header"><button class="product-icon-button mobile-only" aria-label="打开导航" @click="mobileOpen = true"><IconMenu /></button><div class="product-crumb"><span>通用解析平台</span><i>/</i><strong>{{ current?.label || '工作台' }}</strong></div><label class="product-search"><IconSearch /><input v-model="headerSearch" list="product-nav-search" placeholder="搜索页面并回车跳转" @keydown.enter.prevent="submitSearch" /><datalist id="product-nav-search"><option v-for="item in flatItems" :key="item.path" :value="item.label">{{ item.path }}</option></datalist><kbd>Enter</kbd></label><div class="product-header-actions"><span class="product-environment"><i></i>本地环境</span><button class="product-icon-button desktop-only" :aria-label="collapsed ? '展开侧栏' : '收起侧栏'" @click="collapsed = !collapsed"><IconMenu /></button><button class="product-icon-button" :aria-label="themeStore.darkMode ? '切换浅色模式' : '切换深色模式'" @click="themeStore.toggleThemeScheme"><IconSun v-if="themeStore.darkMode" /><IconMoon v-else /></button><button class="product-icon-button" aria-label="通知"><IconBell /></button></div></header>
      <main class="product-content"><RouterView /></main>
    </section>
  </div>
</template>
