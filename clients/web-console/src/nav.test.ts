/**
 * 外壳（左导航 + 抽屉 + 浮层管理）的契约测试。
 *
 * 与 `dashboard.test.ts` 的分工：那边验证「路由 → 页面」和总览页本体，
 * 这边只验证**导航本身**——顺序、当前项、折叠持久化、浮层互斥、高亮归属。
 *
 * 不引入 DOM 测试库（仓库没有 jsdom 依赖，`about.test.ts` / `dashboard.test.ts`
 * 是同样的取舍）：用 `react-dom/server` 渲染字符串做结构断言；
 * 真正的 portal / 焦点陷阱 / 滚动锁 / 44×44 交给 `tests/e2e/nav_browser.mjs`。
 * `react-dom/server` **不支持 portal**，所以抽屉只渲染它的面板
 * （`NavDrawerPanel`）——真实抽屉就是「portal + scrim + 这个面板」。
 */
import { readFileSync } from 'node:fs';
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { prerender } from 'react-dom/static';
import { describe, expect, it } from 'vitest';
import { AppShell } from './App';
import {
  NavDrawerPanel,
  PRIMARY_NAV,
  SETTINGS_NAV,
  Sidenav,
  VersionBadge,
  activeNavId,
  type NavSectionId,
} from './components/Navigation';
import { LEGACY_REDIRECTS, parseRoute, routePath, type Route } from './route';
import { SETTINGS_GROUPS } from './components/SettingsHub';
import {
  NAV_EXPANDED_KEY,
  overlayReducer,
  readNavExpanded,
  writeNavExpanded,
  type OverlayId,
} from './shell';
import type { UserInfo } from './types';

const USER: UserInfo = {
  id: 'user_test',
  username: 'ling',
  role: 'owner',
  subject_id: 'subj_test',
  display_name: 'Ling',
  must_change_password: false,
};

const NOOP = () => undefined;

// 独立于产品注册表。版本徽标在两个分区都可用。
const EXPECTED_ORDER = [
  'nav-dashboard', 'nav-agent-chat', 'nav-chat', 'nav-memory', 'nav-persona', 'nav-dialogue',
  'nav-relationships', 'nav-world', 'nav-live', 'nav-desktop', 'nav-version',
];
const EXPECTED_LABELS = ['总览', '和 Ling 聊天', '平台会话', '记忆', '人设', '对话设置', '关系', '世界', '直播', '桌面'];
const EXPECTED_ORDER_MEMBER = EXPECTED_ORDER.filter((id) => !['nav-dialogue', 'nav-live', 'nav-desktop'].includes(id));
const EXPECTED_LABELS_MEMBER = EXPECTED_LABELS.filter((label) => !['对话设置', '直播', '桌面'].includes(label));

function renderShell(route: Route): string {
  return renderToStaticMarkup(
    h(AppShell, { route, user: USER, testMode: false, onLogout: NOOP, onTestMode: NOOP, onUserChange: NOOP }),
  );
}

/**
 * 侧栏单独渲染。`owner` **必须显式给**：它默认 `false`（成员视角），
 * 而顺序契约是全所有者视角——漏传时少一项，测试会红在这里而不是在别处。
 */
function renderSidenav(
  expanded: boolean,
  active: NavSectionId | null = 'dashboard',
  version: string | null = '0.1.0',
  owner = true,
): string {
  return renderToStaticMarkup(
    h(Sidenav, { active, expanded, version, owner, onToggle: NOOP, onGo: NOOP }),
  );
}

/** 抽屉面板的固定 props；账号区（`nav-account` / `nav-logout`）是窄屏的账号归宿。 */
const DRAWER_PROPS = {
  active: 'memory',
  version: '0.1.0',
  // 抽屉与桌面 rail 是同一套导航，所以这里也用所有者视角；成员视角另有一条测试。
  owner: true,
  accountName: 'Ling',
  onClose: NOOP,
  onGo: NOOP,
  onLogout: NOOP,
} as const;

function renderDrawerPanel(owner = true): string {
  return renderToStaticMarkup(h(NavDrawerPanel, { ...DRAWER_PROPS, owner }));
}

/**
 * 直播入口的可见性。**这条测的是「入口存不存在」，不是「现在在不在播」。**
 *
 * 旧实现按 `navigation_visible`（`planned || active || recent`，见
 * `api/routes/live.py:111`）显隐，结果是新实例、没配过直播的人左栏里什么都没有——
 * 他既看不到工作台，也就没有入口去完成第一次配置。所以这里的三条分别钉住：
 * 1. 所有者**没有场次也没有状态点**时，入口仍在（旧实现下这条红）；
 * 2. 常驻项与 `liveTone` 解耦：有状态点时入口不会变成另一个地址；
 * 3. 普通用户看不到它（权限在 `App.tsx` 的 `/live` 分支上，导航必须同一条线）。
 */
it('keeps the live entry for the owner even without a show (not gated by navigation_visible)', () => {
  const active = activeNavId(parseRoute('/live'));
  expect(active).toBe('live');
  // 没有场次、没有状态点：正是「新实例 / 未配置」那一档。
  const surfaces = [
    renderToStaticMarkup(h(Sidenav, { active: 'dashboard', expanded: true, version: null, owner: true, onToggle: NOOP, onGo: NOOP })),
    renderToStaticMarkup(h(NavDrawerPanel, { ...DRAWER_PROPS, owner: true })),
  ];
  for (const surface of surfaces) {
    const nav = navigationRegion(surface);
    expect(nav).toContain('data-testid="nav-live"');
    // 入口是**可点击的导航目的地**，不是只能展开的容器：直接跳 `/live`。
    expect(nav).toMatch(/data-testid="nav-live"[^>]*class="sidenav__item/);
    expect(labelsIn(nav)).toContain('直播');
    // 没有状态点时不出现那个装饰元素，避免「有圆点=有场次」被反读成「没圆点=没入口」。
    expect(nav).not.toContain('live-nav-dot');
  }
});

it('places live and desktop together after the daily content group', () => {
  const active = activeNavId(parseRoute('/live'));
  const surfaces = [
    renderToStaticMarkup(h(Sidenav, {
      active, expanded: true, version: null, owner: true, liveTone: 'attention', onToggle: NOOP, onGo: NOOP,
    })),
    renderToStaticMarkup(h(NavDrawerPanel, { ...DRAWER_PROPS, active, owner: true, liveTone: 'attention' })),
  ];
  for (const surface of surfaces) {
    const nav = navigationRegion(surface);
    // 按**元素标签**的位置排，不按字符串流：`data-nav-group="reach"` 这个属性
    // 本身也含有 `nav-live` 字样，直接 `indexOf('nav-live')` 会命中那个属性，
    // 于是位置比较变成「组容器 vs 生活项」，看起来像顺序错了。
    const at = (testid: string) => nav.indexOf(`data-testid="${testid}"`);
    // 内容链整体在直播组之前；直播组在版本号之前。
    expect(at('nav-relationships')).toBeLessThan(at('nav-live'));
    expect(at('nav-world')).toBeLessThan(at('nav-live'));
    expect(at('nav-live')).toBeLessThan(at('nav-version'));
    expect(nav).toMatch(/data-testid="nav-live"[^>]*aria-current="page"/);
    // 组结构：直播单独一个 `<ul data-nav-group="reach">`，不是平铺进主组。
    // 先定位到那个 `<ul>` 的真实起点（`data-nav-group` 出现在标签属性里，
    // 直接从属性名切会从标签中间开始，取到的就不再是「这一组」）。
    const liveListAt = nav.lastIndexOf('<ul', nav.indexOf('data-nav-group="reach"'));
    const primaryListAt = nav.lastIndexOf('<ul', nav.indexOf('data-nav-group="interaction"'));
    expect(primaryListAt).toBeGreaterThanOrEqual(0);
    expect(liveListAt).toBeGreaterThan(primaryListAt);
    // 第二个组带组边界标记（间距/分隔线的挂点）；第一个不带。
    expect(nav).toContain('data-group-first="true"');
    expect(nav.slice(primaryListAt, nav.indexOf('>', primaryListAt))).not.toContain('data-group-first');
    // 直播项在它自己的组里、而且是那一组的第一项：切到本组 `</ul>` 为止。
    const liveList = nav.slice(liveListAt, nav.indexOf('</ul>', liveListAt));
    expect(testidsIn(liveList)).toEqual(['nav-live', 'nav-desktop']);
    expect(labelsIn(liveList)).toEqual(['直播', '桌面']);
    // 主组里没有直播：分组是真的分组，不是「主组多一项、外面再套个壳」。
    const primaryList = nav.slice(primaryListAt, nav.indexOf('</ul>', primaryListAt));
    expect(primaryList).not.toContain('nav-live');
  }
});

it('does not give a non-owner the live entry, and its group disappears with it', () => {
  const html = renderToStaticMarkup(h(Sidenav, {
    active: 'dashboard', expanded: true, version: null, owner: false, onToggle: NOOP, onGo: NOOP,
  }));
  const nav = navigationRegion(html);
  expect(nav).not.toContain('nav-live');
  expect(nav).not.toContain('data-nav-group="reach"');
  // 负向断言必须配正向断言：主组照旧在，别把「没给直播」读成「导航坏了」。
  expect(testidsIn(nav)).toEqual(EXPECTED_ORDER_MEMBER);
  expect(labelsIn(nav)).toEqual(EXPECTED_LABELS_MEMBER);
});

/** 取出 `<nav aria-label="主导航">…</nav>` 这一段（取不到直接失败）。 */
function navigationRegion(html: string): string {
  const landmark = html.indexOf('aria-label="主导航"');
  expect(landmark, '找不到 aria-label="主导航" 的导航区').toBeGreaterThanOrEqual(0);
  const start = html.lastIndexOf('<nav', landmark);
  const end = html.indexOf('</nav>', start);
  expect(start, '导航区没有起点').toBeGreaterThanOrEqual(0);
  expect(end, '导航区没有闭合').toBeGreaterThan(start);
  return html.slice(start, end + '</nav>'.length);
}

function testidsIn(region: string): string[] {
  return [...region.matchAll(/data-testid="([^"]+)"/g)].map((match) => match[1] as string);
}

function labelsIn(region: string): string[] {
  return [...region.matchAll(/<span class="sidenav__label">([^<]+)<\/span>/g)].map(
    (match) => match[1] as string,
  );
}

function activeTestId(html: string): string | null {
  const current = html.indexOf('aria-current="page"');
  if (current < 0) return null;
  const at = html.lastIndexOf('data-testid="', current);
  if (at < 0) return null;
  const end = html.indexOf('"', at + 'data-testid="'.length);
  return html.slice(at + 'data-testid="'.length, end);
}

/* ------------------------------------------------------------------ 顺序 */

describe('日常和系统各自的导航顺序与权限', () => {
  it('日常区分 Web 聊天与平台会话，直播和桌面归入活动组', () => {
    expect(testidsIn(navigationRegion(renderShell({ name: 'dashboard' })))).toEqual(EXPECTED_ORDER);
  });

  it.each([
    ['owner', ['nav-logs', 'nav-model', 'nav-extensions', 'nav-access', 'nav-tools', 'nav-settings', 'nav-about']],
    ['admin', ['nav-logs', 'nav-model', 'nav-plugins', 'nav-settings', 'nav-about']],
    ['member', ['nav-settings', 'nav-model', 'nav-about']],
  ] as const)('%s 的系统分区按权限直达现有页面', (role, expected) => {
    const shell = renderToStaticMarkup(h(AppShell, {
      route: { name: 'model' }, user: { ...USER, role }, testMode: false,
      onLogout: NOOP, onTestMode: NOOP, onUserChange: NOOP,
    }));
    const drawer = renderToStaticMarkup(h(NavDrawerPanel, {
      ...DRAWER_PROPS, active: 'model', owner: role === 'owner', admin: role === 'admin',
    }));
    for (const html of [shell, drawer]) {
      expect(testidsIn(navigationRegion(html))).toEqual(expected);
      expect(html.includes('排查与日志')).toBe(role !== 'member');
      expect(html.includes('系统维护')).toBe(role === 'owner');
      expect(activeTestId(html)).toBe('nav-model');
      expect(html).toContain('data-testid="nav-system" aria-pressed="true"');
    }
  });

  it('所有者使用扩展中的插件，管理员可点独立页，两者都定位到系统', async () => {
    for (const role of ['owner', 'admin']) {
      const { prelude } = await prerender(h(AppShell, {
        route: { name: 'plugins' }, user: { ...USER, role }, testMode: false,
        onLogout: NOOP, onTestMode: NOOP, onUserChange: NOOP,
      }));
      const shell = await new Response(prelude).text();
      expect(shell).toContain('data-testid="external-plugins-page"');
      expect(activeTestId(shell)).toBe(role === 'owner' ? 'nav-tools' : 'nav-plugins');
    }
  });

  it('对话设置在日常分区高亮，桌面和抽屉均限所有者', () => {
    for (const html of [renderShell(parseRoute('/settings/dialogue')),
      renderToStaticMarkup(h(NavDrawerPanel, { ...DRAWER_PROPS, active: 'dialogue' }))]) {
      expect(html).toContain('data-testid="nav-daily" aria-pressed="true"');
      expect(activeTestId(html)).toBe('nav-dialogue');
      expect(testidsIn(navigationRegion(html))).toEqual(EXPECTED_ORDER);
    }
    const admin = renderToStaticMarkup(h(NavDrawerPanel, { ...DRAWER_PROPS, owner: false, admin: true }));
    expect(testidsIn(navigationRegion(admin))).toEqual(EXPECTED_ORDER_MEMBER);
  });

  it('普通用户只看到获授权的日常入口，顺序不变', () => {
    const html = renderToStaticMarkup(h(Sidenav, {
      active: 'dashboard', expanded: true, version: null, owner: false, onToggle: NOOP, onGo: NOOP,
    }));
    const region = navigationRegion(html);
    expect(testidsIn(region)).toEqual(EXPECTED_ORDER_MEMBER);
    expect(labelsIn(region)).toEqual(EXPECTED_LABELS_MEMBER);
    // 无权访问对话设置时，人设和关系仍相邻。
    const order = testidsIn(region);
    expect(order.indexOf('nav-relationships')).toBe(order.indexOf('nav-persona') + 1);
    expect(order).not.toContain('nav-settings');
  });

  it('导航文字的顺序同样是契约（testid 对但文字错也算错）', () => {
    expect(labelsIn(navigationRegion(renderShell({ name: 'dashboard' })))).toEqual(EXPECTED_LABELS);
  });

  it('入口仅向所有者展示：成员看不到「桌面」，其余顺序一字不变', () => {
    const member: UserInfo = { ...USER, role: 'member' };
    const html = renderToStaticMarkup(
      h(AppShell, { route: { name: 'dashboard' }, user: member, testMode: false, onLogout: NOOP, onTestMode: NOOP, onUserChange: NOOP }),
    );
    // 两条一起断：只有负向断言时，"导航整块没渲染"也会通过。
    expect(testidsIn(navigationRegion(html))).toEqual(EXPECTED_ORDER_MEMBER);
    expect(labelsIn(navigationRegion(html))).toEqual(EXPECTED_LABELS_MEMBER);
  });

  it('所有者的「桌面」项指向 /desktop，且打开时高亮它自己', () => {
    const order = testidsIn(navigationRegion(renderShell({ name: 'desktop' })));
    expect(order).toContain('nav-desktop');
    expect(activeTestId(navigationRegion(renderShell({ name: 'desktop' })))).toBe('nav-desktop');
  });

  it('设置在系统，版本号固定在两个分区底部', () => {
    for (const name of ['dashboard', 'settings'] as const) {
      const region = navigationRegion(renderShell({ name }));
      const footer = region.indexOf('sidenav__foot');
      expect(footer).toBeGreaterThanOrEqual(0);
      const version = name === 'dashboard' ? 'nav-version' : 'nav-about';
      expect(region.indexOf(`data-testid="${version}"`)).toBeGreaterThan(footer);
      expect(region.match(/data-testid="nav-(version|about)"/g)).toHaveLength(1);
      for (const item of name === 'dashboard' ? PRIMARY_NAV : [SETTINGS_NAV]) {
        const position = region.indexOf(`data-testid="${item.testid}"`);
        expect(position).toBeGreaterThanOrEqual(0);
        expect(position).toBeLessThan(footer);
      }
    }
  });

  it('只有一份主导航 landmark，且顶栏不再有「快捷导航」', () => {
    const html = renderShell({ name: 'dashboard' });
    expect(html.match(/aria-label="主导航"/g) ?? []).toHaveLength(1);
    // Step 2：顶栏那排过渡入口（总览/设置/生活/角色/退出）已删除。
    // 它们与左导航逐项重复，而左导航是「当前页」的唯一权威来源。
    expect(html).not.toContain('aria-label="快捷导航"');
    expect(html).not.toContain('data-testid="quick-');
  });

  it('版本号 badge 指向「版本与更新」，读不到版本时不编数字', () => {
    const withVersion = renderToStaticMarkup(h(VersionBadge, { version: '0.1.0', onGo: NOOP }));
    expect(withVersion).toContain('v0.1.0');
    expect(withVersion).toContain('打开「版本与更新」');
    const withoutVersion = renderToStaticMarkup(h(VersionBadge, { version: null, onGo: NOOP }));
    expect(withoutVersion).toContain('v—');
    expect(withoutVersion).not.toContain('v0.');
  });
});

/* --------------------------------------------------------------- 当前项 */

/**
 * 每条地址的「当前项」期望**逐条手写**，不从实现推导。
 *
 * 这里把三个旧地址也列进来：它们的期望是**目标页**的高亮，不是「设置」。
 * 重定向是 `replace`，人最后停在目标页；中间那一帧若把「设置」点亮，
 * 用户会看到「设置」闪一下再跳到「记忆」——把中间态画出来就是错的。
 */
const ALL_ROUTES: Array<{ route: Route; label: string; highlight: string | null }> = [
  { route: { name: 'dashboard' }, label: '/dashboard', highlight: 'nav-dashboard' },
  { route: { name: 'chat', sessionId: null }, label: '/', highlight: 'nav-chat' },
  { route: { name: 'chat', sessionId: 'sess-1' }, label: '/s/sess-1', highlight: 'nav-chat' },
  { route: { name: 'memory' }, label: '/memory', highlight: 'nav-memory' },
  { route: { name: 'memoryGraph' }, label: '/memory/graph', highlight: 'nav-memory' },
  { route: { name: 'persona' }, label: '/persona', highlight: 'nav-persona' },
  { route: { name: 'world' }, label: '/world', highlight: 'nav-world' },
  // 日志是一级页：高亮「日志」，不是「设置」。写成 settings 的话，
  // 打开日志页时左导航会指向一个不是当前页的地方。
  { route: { name: 'logs' }, label: '/logs', highlight: 'nav-logs' },
  { route: { name: 'settings' }, label: '/settings', highlight: 'nav-settings' },
  { route: { name: 'dialogue' }, label: '/settings/dialogue', highlight: 'nav-dialogue' },
  { route: { name: 'model' }, label: '/settings/model', highlight: 'nav-model' },
  { route: { name: 'privacy' }, label: '/settings/privacy', highlight: 'nav-settings' },
  { route: { name: 'account' }, label: '/settings/account', highlight: 'nav-settings' },
  { route: { name: 'about' }, label: '/settings/about', highlight: 'nav-about' },
  { route: { name: 'backup' }, label: '/settings/backup-restore', highlight: 'nav-backup' },
  { route: { name: 'agentChat', sessionId: 'w' }, label: '/chat/w', highlight: 'nav-agent-chat' },
  { route: { name: 'extensions' }, label: '/extensions', highlight: 'nav-extensions' },
  // 「关系」是一级页：高亮它自己，不是「设置」。留在 settings 分组里的话，
  // 打开关系页时左导航会指向一个不是当前页的地方。
  {
    route: { name: 'relationships' },
    label: '/relationships',
    highlight: 'nav-relationships',
  },
  {
    route: { name: 'legacyRedirect', to: '/memory?tab=settings' },
    label: '/settings/memory（旧）',
    highlight: 'nav-memory',
  },
  {
    route: { name: 'legacyRedirect', to: '/settings/dialogue' },
    label: '/persona?tab=dialogue（旧）',
    highlight: 'nav-dialogue',
  },
  {
    route: { name: 'legacyRedirect', to: '/world?tab=rhythm' },
    label: '/settings/life（旧）',
    highlight: 'nav-world',
  },
  {
    // 旧地址的高亮必须是「关系」——否则从旧书签进来会先亮一下「设置」再跳走。
    route: { name: 'legacyRedirect', to: '/relationships' },
    label: '/settings/identity（旧）',
    highlight: 'nav-relationships',
  },
  { route: { name: 'notFound' }, label: '/qa-no-such-route', highlight: null },
];

describe('当前项：aria-current="page" 唯一且指对地方', () => {
  it.each(ALL_ROUTES)('$label 只有一个当前项，且是预期的那一个', ({ route, highlight }) => {
    const html = renderShell(route);
    const marks = html.match(/aria-current="page"/g) ?? [];
    if (highlight === null) {
      expect(marks, '不存在的地址不该有当前项').toHaveLength(0);
      return;
    }
    expect(marks, `${route.name} 的当前项必须恰好一个`).toHaveLength(1);
    expect(activeTestId(html)).toBe(highlight);
  });

  it('brand testid 唯一：brand-home 与左导航的 nav-chat 不再重名，也不冒充当前页', () => {
    const html = renderShell({ name: 'dashboard' });
    // 页头 logo：唯一一个 brand-home
    expect(html.match(/data-testid="brand-home"/g) ?? []).toHaveLength(1);
    // nav-chat 只属于左导航「对话」这一项（QA-TASK102 L2：原先 brand 与它重名）
    expect(html.match(/data-testid="nav-chat"/g) ?? []).toHaveLength(1);
    expect(navigationRegion(html)).toContain('data-testid="nav-chat"');
    const headerStart = html.indexOf('<header');
    const header = html.slice(headerStart, html.indexOf('</header>', headerStart));
    expect(header).not.toContain('data-testid="nav-chat"');
    // brand 仍然没有 aria-current：当前页在左导航的「总览」上
    const brandAt = html.indexOf('data-testid="brand-home"');
    expect(brandAt, '顶栏 brand 丢了（E2E 依赖它回聊天）').toBeGreaterThanOrEqual(0);
    const brand = html.slice(brandAt, html.indexOf('</button>', brandAt));
    expect(brand).not.toContain('aria-current');
    expect(activeTestId(html)).toBe('nav-dashboard');
  });

  it('/s/:id 高亮「对话」，而不是把会话当成新的一页', () => {
    expect(activeNavId(parseRoute('/s/abc123'))).toBe('chat');
    expect(activeNavId(parseRoute('/'))).toBe('chat');
    expect(activeTestId(renderShell(parseRoute('/s/abc123')))).toBe('nav-chat');
  });

  it('系统子页有独立入口时高亮相应项，账号和隐私仍归设置', () => {
    for (const [path, id] of Object.entries({
      '/settings': 'settings', '/settings/privacy': 'settings', '/settings/account': 'settings',
      '/settings/model': 'model', '/settings/about': 'about', '/settings/backup-restore': 'backup',
    })) {
      const route = parseRoute(path);
      expect(activeNavId(route), path).toBe(id);
      expect(activeTestId(renderShell(route)), path).toBe(`nav-${id}`);
    }
  });

  it('旧地址的高亮按**目标页**算，不按地址栏前缀（重定向不闪「设置」）', () => {
    // `/settings/memory` 的首帧还挂在 /settings 前缀下，但它会在同一个 tick
    // 里被 replace 到 /memory?tab=settings。高亮必须已经是「记忆」，
    // 否则用户会看到「设置」亮一下再跳到「记忆」。
    expect(activeNavId(parseRoute('/settings/memory'))).toBe('memory');
    expect(activeNavId(parseRoute('/persona?tab=dialogue'))).toBe('dialogue');
    expect(activeNavId(parseRoute('/persona?tab=expressions'))).toBe('dialogue');
    expect(activeNavId(parseRoute('/settings/life'))).toBe('world');
    // 「关系」同理：`/settings/identity` 的前缀也是 /settings，但目标页是关系。
    expect(activeNavId(parseRoute('/settings/identity'))).toBe('relationships');
  });

  it('旧地址：重定向目标与高亮一一对应（表是唯一权威）', () => {
    for (const [from, to] of Object.entries(LEGACY_REDIRECTS)) {
      const route = parseRoute(from);
      expect(route, `${from} 没有命中重定向表`).toEqual({ name: 'legacyRedirect', to });
      const target = parseRoute(to.split('?')[0] ?? '/');
      // 高亮与「真的跳到目标页之后」完全一致
      expect(activeNavId(route), `${from} 的高亮与目标页不一致`).toBe(activeNavId(target));
      expect(activeNavId(target), `${to} 的目标页没有高亮项`).not.toBeNull();
    }
  });
});

/* ------------------------------------------------------ 旧地址重定向表（逐条） */

/**
 * Step 4 的 `LEGACY_REDIRECTS`：**逐条**各一个用例。
 *
 * 上面那条「三个旧地址：重定向目标与高亮一一对应」是**遍历表**写的，
 * 表里删掉一条它只会少跑一圈、仍然全绿。这里逐条手写：删掉表里任何一条，
 * 对应用例必须变红（变异测试见 `shots/ia-research/TASK104_REPORT.md`）。
 *
 * 表外路径同理：`/settings/unknown` 必须 `notFound`。若把精确表换成
 * `/settings/*` 通配重定向，这条会立刻红——通配会把拼错的设置子路径
 * 也悄悄导到一个能用的页面，`notFound` 要暴露的东西就再也暴露不出来。
 */
describe('旧地址重定向与未知地址', () => {
  it('/settings/memory → /memory?tab=settings（记忆与学习回到记忆页）', () => {
    expect(parseRoute('/settings/memory')).toEqual({
      name: 'legacyRedirect',
      to: '/memory?tab=settings',
    });
  });

  it('对话设置直接访问，旧人设书签仅跳一次', () => {
    expect(parseRoute('/settings/dialogue')).toEqual({ name: 'dialogue' });
    expect(parseRoute('/persona?tab=dialogue')).toEqual({
      name: 'legacyRedirect', to: '/settings/dialogue',
    });
  });

  it('/settings/life → /world?tab=rhythm（生活节奏回到生活页）', () => {
    expect(parseRoute('/settings/life')).toEqual({
      name: 'legacyRedirect',
      to: '/world?tab=rhythm',
    });
  });

  it('/settings/identity → /relationships（多用户与账号搬成一级导航「关系」）', () => {
    // 与上面三条不同：这是一次**页面搬家**，目标是整页，没有 tab 可带。
    expect(parseRoute('/settings/identity')).toEqual({
      name: 'legacyRedirect',
      to: '/relationships',
    });
    // 新地址是一条真实的一级路由，而不是设置子页
    expect(parseRoute('/relationships')).toEqual({ name: 'relationships' });
    expect(routePath({ name: 'relationships' })).toBe('/relationships');
  });

  it('表外路径一律 notFound（重定向表不许变成通配）', () => {
    // 拼错的旧地址：看起来像迁移过的，但表里没有它
    expect(parseRoute('/settings/unknown')).toEqual({ name: 'notFound' });
    // 旧地址后面多一段：不是表里的精确键
    expect(parseRoute('/settings/memory/extra')).toEqual({ name: 'notFound' });
    // 表外但没有通配兜底的兄弟路径
    expect(parseRoute('/settings/policy')).toEqual({ name: 'notFound' });
    expect(parseRoute('/settings/memroy')).toEqual({ name: 'notFound' });
    // 关系搬家的同款拼写错误也不能被导走
    expect(parseRoute('/settings/identty')).toEqual({ name: 'notFound' });
    expect(parseRoute('/relationshps')).toEqual({ name: 'notFound' });
    // 反证：通配「/settings/* → /settings」的写法会让上面几条全都变成 settings
    expect(parseRoute('/settings/unknown')).not.toEqual({ name: 'settings' });
  });
});

/**
 * 设置中心里**不再有**「关系」入口（用户原话：把多用户与账号移到左边导航栏）。
 *
 * 只断言"导航里多了关系"是不够的：设置里那条入口留着，用户仍然会从设置点进去，
 * 那这次搬迁就只是多了一个入口、少了一件该做的事。这里直接盯 `SETTINGS_GROUPS`
 * 这份数据表——它是设置页唯一的入口来源。
 */
describe('设置中心不再提供「关系」入口', () => {
  it('没有任何设置条目指向 /settings/identity', () => {
    const entries = SETTINGS_GROUPS.flatMap((group) => group.entries);
    expect(entries.map((entry) => entry.path)).not.toContain('/settings/identity');
    expect(entries.map((entry) => entry.testid)).not.toContain('open-identity');
    // 标签也不能再出现旧名字（改名要改干净，别留一个「多用户与账号」的按钮）
    expect(entries.map((entry) => entry.label)).not.toContain('多用户与账号');
  });

  it('所有设置条目都指向"留在设置里的真实子页"，不是旧地址', () => {
    const entries = SETTINGS_GROUPS.filter(group => group.key !== 'connectors').flatMap(group => group.entries);
    expect(entries.length).toBeGreaterThan(0);
    for (const entry of entries) {
      // 旧地址只该由书签/外链命中；设置页自己不能长出一条会立刻跳走的入口
      expect(LEGACY_REDIRECTS[entry.path], `${entry.key} 指向了旧地址 ${entry.path}`).toBeUndefined();
      expect(parseRoute(entry.path).name, `${entry.path} 不是真实路由`).not.toBe('notFound');
      expect(parseRoute(entry.path).name, `${entry.path} 会立刻重定向`).not.toBe('legacyRedirect');
      const id = ['model', 'about', 'backup'].includes(entry.key) ? entry.key : 'settings';
      expect(activeNavId(parseRoute(entry.path)), entry.path).toBe(id);
    }
  });

  it('关系确实在别处：主导航里有一项「关系」指向 /relationships', () => {
    const item = PRIMARY_NAV.find((nav) => nav.id === 'relationships');
    expect(item, '主导航里没有 relationships 这一项').toBeDefined();
    expect(item?.label).toBe('关系');
    expect(item?.path).toBe('/relationships');
    expect(item?.testid).toBe('nav-relationships');
  });
});

/* ------------------------------------------------------------ 折叠持久化 */

describe('桌面侧栏的折叠状态（56px ↔ 200px）', () => {
  function memoryStorage(initial: Record<string, string> = {}) {
    const map = new Map(Object.entries(initial));
    return {
      getItem: (key: string) => map.get(key) ?? null,
      setItem: (key: string, value: string) => {
        map.set(key, value);
      },
      read: (key: string) => map.get(key) ?? null,
    };
  }

  it('默认展开（第一次来的人看到的是带文字的导航）', () => {
    expect(readNavExpanded(memoryStorage())).toBe(true);
    expect(readNavExpanded(null)).toBe(true);
    expect(renderShell({ name: 'dashboard' })).toContain('data-expanded="true"');
  });

  it('折叠后写回 localStorage，重新读取仍是折叠', () => {
    const storage = memoryStorage();
    writeNavExpanded(storage, false);
    expect(storage.read(NAV_EXPANDED_KEY)).toBe('0');
    expect(readNavExpanded(storage)).toBe(false);
    writeNavExpanded(storage, true);
    expect(readNavExpanded(storage)).toBe(true);
  });

  it('存过的值就是唯一事实：不是「每次启动都重置成展开」', () => {
    expect(readNavExpanded(memoryStorage({ [NAV_EXPANDED_KEY]: '0' }))).toBe(false);
    expect(readNavExpanded(memoryStorage({ [NAV_EXPANDED_KEY]: '1' }))).toBe(true);
    // 脏数据（被人手改坏/旧版本格式）按默认展开，不要因为一个坏值把导航藏起来
    expect(readNavExpanded(memoryStorage({ [NAV_EXPANDED_KEY]: 'yes' }))).toBe(true);
  });

  it('存储不可用时不抛异常（隐私模式下页面照样能起）', () => {
    const throwing = {
      getItem: () => {
        throw new Error('denied');
      },
      setItem: () => {
        throw new Error('denied');
      },
    };
    expect(readNavExpanded(throwing)).toBe(true);
    expect(() => writeNavExpanded(throwing, false)).not.toThrow();
  });

  it('折叠态只藏视觉、不藏可访问名字（读屏仍读得到「记忆」）', () => {
    const rail = renderSidenav(false);
    expect(rail).toContain('data-expanded="false"');
    // 文字节点还在 DOM 里（CSS 做 visual hidden，而不是 display:none）
    expect(rail).toContain('<span class="sidenav__label">记忆</span>');
    const expanded = renderSidenav(true);
    expect(expanded).toContain('data-expanded="true"');
  });

  it('折叠按钮自己会报出状态（aria-expanded）', () => {
    expect(renderSidenav(true)).toContain('aria-expanded="true"');
    expect(renderSidenav(false)).toContain('aria-expanded="false"');
    // 展开态点它是「收起」，折叠态点它是「展开」
    expect(renderSidenav(true)).toContain('aria-label="收起导航"');
    expect(renderSidenav(false)).toContain('aria-label="展开导航"');
  });
});

/* ------------------------------------------------------- 抽屉与浮层互斥 */

describe('抽屉开关与浮层互斥（导航 vs 会话列表）', () => {
  it('打开一片会顶掉另一片：同一个槽位里只会有一个', () => {
    let state: OverlayId | null = null;
    state = overlayReducer(state, { type: 'open', overlay: 'nav' });
    expect(state).toBe('nav');
    // 会话列表抢走槽位 → 导航必须已经关了（否则用户看到两层遮罩）
    state = overlayReducer(state, { type: 'open', overlay: 'session' });
    expect(state).toBe('session');
    state = overlayReducer(state, { type: 'open', overlay: 'nav' });
    expect(state).toBe('nav');
    state = overlayReducer(state, { type: 'close' });
    expect(state).toBeNull();
  });

  it('toggle 只在点到自己时才关，点另一片是切换过去', () => {
    expect(overlayReducer(null, { type: 'toggle', overlay: 'nav' })).toBe('nav');
    expect(overlayReducer('nav', { type: 'toggle', overlay: 'nav' })).toBeNull();
    expect(overlayReducer('session', { type: 'toggle', overlay: 'nav' })).toBe('nav');
    // 关一个已经关掉的槽位不会凭空打开什么
    expect(overlayReducer(null, { type: 'close' })).toBeNull();
  });

  it('抽屉面板是一个带名字的模态对话框，有关闭入口与同一套导航', () => {
    const panel = renderDrawerPanel(false);
    expect(panel).toContain('role="dialog"');
    expect(panel).toContain('aria-modal="true"');
    expect(panel).toContain('aria-label="导航"');
    // 关掉它的三个入口：关闭按钮（Escape / scrim 在 E2E 里测）
    expect(panel).toContain('data-testid="nav-close"');
    expect(panel).toContain('aria-label="关闭导航"');
    // 两种角色在抽屉和桌面侧栏中分别看到相同的入口。
    expect(testidsIn(navigationRegion(panel))).toEqual(EXPECTED_ORDER_MEMBER);
    const ownerPanel = renderDrawerPanel();
    expect(testidsIn(navigationRegion(ownerPanel))).toEqual(EXPECTED_ORDER);
    // 当前页带过来，不会因为在抽屉里就丢掉高亮
    expect(activeTestId(panel)).toBe('nav-memory');
  });

  it('抽屉底部有账号区：用户名 + 退出登录（nav-account / nav-logout）', () => {
    const panel = renderDrawerPanel();
    const ids = testidsIn(panel);
    expect(ids).toContain('nav-account');
    expect(ids).toContain('nav-logout');
    const accountAt = panel.indexOf('data-testid="nav-account"');
    const account = panel.slice(accountAt, panel.indexOf('</aside>', accountAt));
    expect(account).toContain('Ling');
    expect(account).toContain('退出登录');
    // 账号区在「设置 + 版本号」之后：抽屉底部（不是塞进五项内容导航里）
    expect(panel.indexOf('data-testid="nav-version"')).toBeLessThan(accountAt);
    // 它是动作与身份，不是导航目的地：放在主导航 landmark 之外。
    expect(navigationRegion(panel)).not.toContain('nav-account');
    expect(panel).toContain('role="group"');
    expect(panel).toContain('aria-label="账号"');
  });

  it('nav-logout 是可聚焦的普通按钮（不是 tabindex=-1 / disabled 的假入口）', () => {
    const panel = renderDrawerPanel();
    const at = panel.indexOf('data-testid="nav-logout"');
    expect(at, '抽屉里没有 nav-logout').toBeGreaterThanOrEqual(0);
    const start = panel.lastIndexOf('<button', at);
    const button = panel.slice(start, panel.indexOf('</button>', at));
    expect(button).toContain('type="button"');
    // 焦点陷阱的 FOCUSABLE 选择器只收 button:not([disabled])，
    // 且会过滤掉 tabindex="-1"（scrim 就是那么排除的）。
    expect(button).not.toContain('disabled');
    expect(button).not.toContain('tabindex="-1"');
    expect(button).toContain('退出登录');
    // 顶栏那份在窄屏不渲染，所以 DOM 里不会有两个 nav-logout
    expect(panel.match(/data-testid="nav-logout"/g) ?? []).toHaveLength(1);
  });
});

/* ------------------------------------------------------------- 结构不变式 */

describe('外壳结构不变式', () => {
  it('左导航在 <main> 之外，且不与主区共用容器', () => {
    const html = renderShell({ name: 'dashboard' });
    const mainStart = html.indexOf('<main');
    const mainEnd = html.indexOf('</main>', mainStart);
    const main = html.slice(mainStart, mainEnd);
    expect(main).toContain('class="app-main"');
    // 侧栏不混进主区
    expect(main).not.toContain('class="sidenav"');
    expect(main).not.toContain('aria-label="主导航"');
    // 侧栏在主区之前（两列布局：左栏先出现）
    expect(html.indexOf('class="sidenav"')).toBeLessThan(mainStart);
  });

  it('窄屏才渲染「打开导航」与抽屉：桌面不出现重复的导航源', () => {
    const html = renderShell({ name: 'dashboard' });
    // 服务端渲染没有 window，按桌面形态渲染
    expect(html).not.toContain('data-testid="nav-open"');
    expect(html).not.toContain('nav-drawer');
  });

  it('顶栏保留 brand、聊天与账号区：没有 quick-*，旧入口在左导航里一个不少', () => {
    const html = renderShell({ name: 'dashboard' });
    const headerStart = html.indexOf('<header');
    const header = html.slice(headerStart, html.indexOf('</header>', headerStart));
    // 桌面账号区：用户名 + 退出
    expect(header).toContain('data-testid="brand-home"');
    expect(header).toContain('app-header__user');
    expect(header).toContain('data-testid="nav-logout"');
    expect(header).toContain('Ling');
    // Step 2 删除的四个过渡入口：不能以任何形式回到页头
    expect(header).not.toContain('data-testid="quick-');
    expect(header).not.toContain('aria-label="快捷导航"');
    // 「没有任何入口丢失」：原顶栏入口的目的地都由左导航覆盖
    expect(header).toContain('data-testid="agent-chat-entry"');
    const nav = navigationRegion(html) + navigationRegion(renderShell({ name: 'settings' }));
    for (const testid of ['nav-dashboard', 'nav-settings', 'nav-world', 'nav-persona']) {
      expect(nav, `左导航没有覆盖 ${testid}`).toContain(`data-testid="${testid}"`);
    }
    // 窄屏账号区在抽屉里；桌面不渲染抽屉，所以不会出现第二个 nav-logout
    expect(html).not.toContain('data-testid="nav-account"');
    expect(html.match(/data-testid="nav-logout"/g) ?? []).toHaveLength(1);
  });

  it('>900px 真正隐藏聊天页的 ≡（L1 的 CSS 契约，浏览器行为由 E2E 复验）', () => {
    const css = readFileSync(new URL('./nav.css', import.meta.url), 'utf8');
    const block = /@media\s*\(min-width:\s*901px\)\s*\{([\s\S]*?)\n\}/.exec(css)?.[1] ?? '';
    expect(block, 'nav.css 缺少 >900px 的媒体查询').not.toBe('');
    // 必须带 `.app-header` 这一级：`.icon-button { display:inline-flex }`
    // 与裸 `.app-header__menu` 同优先级（0,1,0）且源码在后，会覆盖掉隐藏规则。
    expect(block).toMatch(/\.app-header\s+\.app-header__menu\s*\{[^}]*display:\s*none/);
    // 反证：只写裸类名的「修复」在这个媒体查询里不算数
    expect(block).not.toMatch(/(^|\n)\s*\.app-header__menu\s*\{/);
  });
});
