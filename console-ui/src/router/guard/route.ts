import type { RouteKey } from '@elegant-router/types';
import type { Router } from 'vue-router';
import { useRouteStore } from '@/store/modules/route';

/** 控制台加载本地路由，不依赖 token、用户信息或远程权限接口。 */
export function createRouteGuard(router: Router) {
  router.beforeEach(async (to, from) => {
    const routeStore = useRouteStore();
    let initialized = false;
    if (!routeStore.isInitConstantRoute) {
      await routeStore.initConstantRoute();
      initialized = true;
    }
    if (!routeStore.isInitAuthRoute) {
      await routeStore.initAuthRoute();
      initialized = true;
    }
    if (to.name === 'login' || to.path === '/login' || to.path.startsWith('/login/')) {
      return { name: 'ingest_upload' as RouteKey, replace: true };
    }
    // 注册路由后重新匹配深链接，保留查询和 hash。
    if (initialized) {
      return { path: to.path, query: to.query, hash: to.hash, replace: true };
    }
    if (to.meta.href) {
      window.open(to.meta.href, '_blank');
      return { path: from.path, query: from.query, hash: from.hash, replace: true };
    }
    return undefined;
  });
}
