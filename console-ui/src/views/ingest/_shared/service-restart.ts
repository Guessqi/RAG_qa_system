/**
 * 「改完配置 → 要不要现在重启」的统一处理。
 *
 * 三处会用到：
 * * `POST /config/values` 的 `restart_required`（改了目录里已有变量 → 知道重启谁）
 * * `unknown_changed`（改的是覆盖文件里的自定义变量 → 不知道谁读它，只能重启全部受管服务）
 * * `POST /config/reset`
 *
 * `_shared/index.ts` 只放纯函数，所以带副作用的这部分单独一个文件。
 * 行为与 `config-group-editor.vue` 里内联的那份保持一致（那边保持原样不动）。
 */
import { errorText, fetchServices, runServiceAction } from '@/service/api/ingest-console';

/** 去重 + 丢掉空值（后端可能回 `null` / 空字符串） */
export function uniqueServiceNames(names: (string | null | undefined)[]): string[] {
  return Array.from(new Set(names.filter((name): name is string => typeof name === 'string' && !!name.trim())));
}

/** 逐个重启，返回重启失败的服务名（成功的会就地弹提示） */
export async function restartServices(names: (string | null | undefined)[]): Promise<string[]> {
  const failed: string[] = [];

  for (const name of uniqueServiceNames(names)) {
    const { error } = await runServiceAction(name, 'restart');
    if (error) {
      failed.push(name);
      window.$message?.error(`重启 ${name} 失败：${errorText(error)}`);
    } else {
      window.$message?.success(`${name} 已重启`);
    }
  }

  return failed;
}

/**
 * `restart_required` 非空 → 弹窗问一句「是否现在重启」。
 *
 * `names` 为空时什么都不做（保存成功但不需要重启是最常见的情况）。
 */
export function askRestartServices(names: (string | null | undefined)[], content?: string): void {
  const unique = uniqueServiceNames(names);
  if (!unique.length) return;

  window.$dialog?.warning({
    title: '需要重启服务',
    content: content || `以下服务需要重启才能生效：${unique.join('、')}，是否现在重启？`,
    positiveText: '现在重启',
    negativeText: '稍后手动重启',
    onPositiveClick: async () => {
      await restartServices(unique);
    }
  });
}

/**
 * 「重启全部受管服务」——只对 `kind === 'managed'` 的（`external` 是外部依赖，控制台管不了）。
 *
 * 先二次确认，再逐个重启；返回实际重启的服务名。
 */
export async function askRestartAllManaged(reason?: string): Promise<string[]> {
  const { data, error } = await fetchServices();

  if (error || !data) {
    window.$message?.error(error ? `读取服务列表失败：${errorText(error)}` : '读取服务列表失败');
    return [];
  }

  const managed = (data.services || []).filter(service => service.kind === 'managed').map(service => service.name);

  if (!managed.length) {
    window.$message?.info('没有受管服务（`kind === "managed"`）可重启');
    return [];
  }

  const detail = reason ? `${reason}\n\n` : '';

  window.$dialog?.warning({
    title: '重启全部受管服务',
    content: `${detail}将逐个重启：${managed.join('、')}。确认继续？`,
    positiveText: '全部重启',
    negativeText: '取消',
    onPositiveClick: async () => {
      await restartServices(managed);
    }
  });

  return managed;
}
