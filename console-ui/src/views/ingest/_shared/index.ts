/**
 * 摄入链路页面的共用小工具（格式化 / 值比较）。
 *
 * 只放纯函数，不放副作用。
 */

/** 字节数 → 人类可读 */
export function formatBytes(size?: number | null): string {
  if (typeof size !== 'number' || !Number.isFinite(size) || size < 0) return '—';

  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = size;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }

  const digits = unit === 0 ? 0 : value >= 100 ? 0 : value >= 10 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[unit]}`;
}

/** ISO 时间 → `YYYY-MM-DD HH:mm:ss`（解析不了就原样返回） */
export function formatDateTime(value?: string | null): string {
  if (!value) return '—';

  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;

  const pad = (input: number) => String(input).padStart(2, '0');

  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes()
  )}:${pad(date.getSeconds())}`;
}

/** 毫秒 → `12 ms` / `1.20 s` */
export function formatDuration(ms?: number | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms)) return '—';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

/** 取前 n 位（sha256 前 8 位等） */
export function shortDigest(value?: string | null, length = 8): string {
  if (!value) return '—';
  return value.slice(0, length);
}

/** 任意值 → 单行展示文本 */
export function displayValue(value: unknown): string {
  if (value === null || value === undefined) return 'null';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'string') return value === '' ? '（空）' : value;
  if (Array.isArray(value)) return value.length ? value.map(item => String(item)).join(', ') : '[]';
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

/** `list` 类型的值 → `string[]`（也兼容 naive-ui `DynamicTagsOption`） */
export function parseListValue(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.map(item => {
      if (item && typeof item === 'object' && 'value' in item) return String((item as { value: unknown }).value);
      return String(item);
    });
  }
  if (typeof value === 'string') {
    return value
      .split(',')
      .map(item => item.trim())
      .filter(Boolean);
  }
  return [];
}

/** 宽松相等（字符串化后比较），用于判断"这一项有没有被改过" */
export function sameValue(a: unknown, b: unknown): boolean {
  const aEmpty = a === null || a === undefined;
  const bEmpty = b === null || b === undefined;
  if (aEmpty || bEmpty) return aEmpty && bEmpty;

  if (typeof a === 'boolean' || typeof b === 'boolean') return Boolean(a) === Boolean(b);

  if (Array.isArray(a) || Array.isArray(b)) {
    const left = parseListValue(a);
    const right = parseListValue(b);
    return left.length === right.length && left.every((item, index) => item === right[index]);
  }

  if (typeof a === 'number' || typeof b === 'number') {
    const left = Number(a);
    const right = Number(b);
    if (Number.isFinite(left) && Number.isFinite(right)) return left === right;
  }

  return String(a) === String(b);
}

/** 把用户输入按 `kind` 归一成后端要的值 */
export function castByKind(kind: string | undefined, value: unknown): unknown {
  // ⚠️ `null` 必须原样保留：目录里"静态解析不出默认值"的项 effective 就是 null，
  // 若在下面走 Number() 会变成 0，于是每一项都显示成"已修改"。
  if (value === null || value === undefined) return null;

  if (kind === 'int') {
    const num = Number(value);
    return Number.isFinite(num) ? Math.trunc(num) : value;
  }
  if (kind === 'float') {
    const num = Number(value);
    return Number.isFinite(num) ? num : value;
  }
  if (kind === 'bool') return value === true || value === 'true';
  if (kind === 'list') return parseListValue(value);
  return typeof value === 'object' ? displayValue(value) : String(value);
}
