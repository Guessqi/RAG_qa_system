// Isolated navigation regression: no browser, backend, token or listening server.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { transformSync } from 'esbuild';
import { createMemoryHistory, createRouter } from 'vue-router';

const source = await readFile(new URL('../src/router/guard/route.ts', import.meta.url), 'utf8');
const { code } = transformSync(
  source.replace(/^import .*;\n/gm, '').replace('export function', 'function'),
  { loader: 'ts' }
);
const createGuard = new Function('useRouteStore', `${code}\nreturn createRouteGuard;`);
const component = { render: () => null };

for (const [target, expected] of [
  ['/', '/home'],
  ['/login', '/home'],
  ['/login/pwd-login?redirect=/home', '/home'],
  ['/ingest/chunking?document=demo#result', '/ingest/chunking?document=demo#result'],
  ['/unknown', '/unknown']
]) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { name: 'root', path: '/', redirect: '/home' },
      { name: 'not-found', path: '/:pathMatch(.*)*', component }
    ]
  });
  const store = {
    isInitConstantRoute: false,
    isInitAuthRoute: false,
    async initConstantRoute() {
      router.addRoute({ name: 'login', path: '/login/:module?', component });
      this.isInitConstantRoute = true;
    },
    async initAuthRoute() {
      router.addRoute({ name: 'home', path: '/home', component });
      router.addRoute({ name: 'ingest_upload', path: '/ingest/upload', component });
      router.addRoute({ name: 'ingest_chunking', path: '/ingest/chunking', component });
      this.isInitAuthRoute = true;
    }
  };
  createGuard(() => store)(router);
  await router.push(target);
  assert.equal(router.currentRoute.value.fullPath, expected);
  if (target === '/unknown') assert.equal(router.currentRoute.value.name, 'not-found');
  else assert.notEqual(router.currentRoute.value.name, 'not-found');
  console.log(`PASS ${target} -> ${expected}`);
}
