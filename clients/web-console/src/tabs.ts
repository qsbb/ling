/**
 * 领域页的 tab 推导（DESIGN §1：tab 用 query，**不引 hash 路由**）。
 *
 * 为什么 tab 要能深链：设置瘦身把三个调参页迁回了它们所属的领域页
 * （`/settings/memory` → `/memory?tab=settings`、`/settings/dialogue` →
 * `/persona?tab=dialogue`、`/settings/life` → `/life?tab=rhythm`）。旧地址是
 * `replace` 掉的，但**新地址必须是可分享、可刷新、可后退的 URL**——
 * 否则「迁出设置」只是把入口藏起来，谁也没法直接把调参页发给别人。
 *
 * 三个 `*TabFromHref` 都**同时认旧路径**：重定向发生在壳层的 effect 里，
 * 首帧地址还是旧的；若这里只认 `?tab=`，首帧就会先开错 tab 再跳一次。
 * 记忆页的 `memoryTabFromHref`（在 `MemoryPage.tsx` 里）是同一个约定，
 * 这里只是把另外两页补齐（记忆页那个不能动：它被并行任务锁着）。
 *
 * 认不出来的 `tab` 值一律回到第一个 tab：**不猜**。拼错的 `?tab=dialgoue`
 * 如果悄悄落到调参页，人就再也不会发现自己的链接拼错了。
 */

export type PersonaTab = 'persona' | 'dialogue' | 'expressions';
export type WorldTab = 'now' | 'lorebook' | 'diary' | 'rhythm';
export type ExtensionsTab = 'connectors' | 'mcp' | 'plugins';

/** 地址拆成 pathname + query（query 不解析成对象：只需读一个 `tab`）。 */
function splitHref(href: string): { path: string; params: URLSearchParams } {
  const [rawPath = '', rawQuery = ''] = href.split('?');
  const path = rawPath.replace(/\/+$/, '') || '/';
  return { path, params: new URLSearchParams(rawQuery) };
}

/**
 * 人设页的两个 tab：角色设定（①身份与人格）与对话与主动性（⑤）。
 *
 * ⑤ 原来在 `/settings/dialogue`。放进人设页而不是设置页的理由是**用户拍板**
 * 的那条判据：设置只放程序与运维，改「她要不要开口」是行为，不是运维。
 */
export function personaTabFromHref(href: string): PersonaTab {
  const { path, params } = splitHref(href);
  if (params.get('tab') === 'dialogue') return 'dialogue';
  if (params.get('tab') === 'expressions') return 'expressions';
  if (path === '/settings/dialogue') return 'dialogue';
  return 'persona';
}

export function personaTabHref(tab: PersonaTab): string {
  if (tab === 'dialogue') return '/persona?tab=dialogue';
  if (tab === 'expressions') return '/persona?tab=expressions';
  return '/persona';
}

/**
 * 「世界」页三个分区：此刻与日程（now）、世界书与资料（lorebook）、作息规则（rhythm）。
 */
export function worldTabFromHref(href: string): WorldTab {
  const { path, params } = splitHref(href);
  if (path === '/settings/life') return 'rhythm';
  const tab = params.get('tab');
  if (tab === 'lorebook' || tab === 'diary' || tab === 'rhythm') return tab;
  return 'now';
}

export function worldTabHref(tab: WorldTab, href = '/world'): string {
  const { params } = splitHref(href);
  if (tab === 'now') params.delete('tab');
  else params.set('tab', tab);
  const query = params.toString();
  return query ? `/world?${query}` : '/world';
}

/**
 * 「扩展」页三个分区：消息渠道（connectors）、标准 MCP（mcp）、外部插件（plugins）。
 */
export function extensionsTabFromHref(href: string): ExtensionsTab {
  const { params } = splitHref(href);
  const tab = params.get('tab');
  if (tab === 'mcp' || tab === 'plugins') return tab;
  return 'connectors';
}

export function extensionsTabHref(tab: ExtensionsTab): string {
  return tab === 'connectors' ? '/extensions' : `/extensions?tab=${tab}`;
}
