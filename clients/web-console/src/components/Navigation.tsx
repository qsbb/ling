/**
 * 左导航（桌面 56px rail ↔ 200px 展开）与窄屏抽屉（portal 到 body）。
 * 抽屉必须 portal 到 body，避免 `.app-header` 的 `backdrop-filter` 限制 fixed 包含块。
 */
import { useEffect, useRef, useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { legacyRedirectTarget, parseRoute, routePath, useLocationHref, type Route } from '../route';
import type { UserInfo } from '../types';
import { available as appAvailable, deviceSource } from '../dorm/apps';
import { isToolsTab } from '../tabs';
import { useFocusTrap } from '../shell';
import { AppearancePicker } from './AppearancePicker';
import {
  NavIcon as NavListIcon,
  SearchIcon,
  ChatIcon,
  ChevronIcon,
  CloseIcon,
  DashboardIcon,
  ExtensionsIcon,
  LifeIcon,
  LogoutIcon,
  LogsIcon,
  MemoryIcon,
  PersonaIcon,
  RelationshipsIcon,
  SettingsIcon,
  SlidersIcon,
  RefreshIcon,
  SendIcon,
  AttachIcon,
  CheckIcon,
} from './Icons';

type Area = 'daily' | 'system';

export type NavSectionId =
  | 'dashboard' | 'agentChat' | 'chat' | 'memory' | 'persona' | 'relationships'
  | 'world' | 'apps' | 'logs' | 'backup' | 'about' | 'model'
  | 'extensions' | 'plugins' | 'settings' | 'messages' | 'performance'
  | 'events' | 'calls' | 'jobs' | 'tests' | 'maintenance' | 'tasks' | 'tools' | 'access' | 'dialogue';

type NavGroupId = 'inbox' | 'interaction' | 'character' | 'reach' | 'diagnostics' | 'maintenance' | 'settings';

export interface NavItemSpec {
  id: NavSectionId;
  testid: string;
  label: string;
  path: string;
  group: NavGroupId;
  access?: 'owner' | 'admin' | 'operator';
}

export const NAV_REGISTRY: readonly NavItemSpec[] = [
  { id: 'dashboard', testid: 'nav-dashboard', label: '总览', path: '/dashboard', group: 'interaction' },
  { id: 'agentChat', testid: 'nav-agent-chat', label: '和 Ling 聊天', path: '/chat', group: 'interaction' },
  { id: 'chat', testid: 'nav-chat', label: '平台会话', path: '/', group: 'interaction' },
  { id: 'memory', testid: 'nav-memory', label: '记忆', path: '/memory', group: 'character' },
  { id: 'persona', testid: 'nav-persona', label: '人设', path: '/persona', group: 'character' },
  { id: 'dialogue', testid: 'nav-dialogue', label: '对话设置', path: '/settings/dialogue', group: 'character', access: 'owner' },
  { id: 'relationships', testid: 'nav-relationships', label: '关系', path: '/relationships', group: 'character' },
  { id: 'world', testid: 'nav-world', label: '世界', path: '/world', group: 'character' },
  { id: 'apps', testid: 'nav-apps', label: '应用', path: '/dashboard?view=apps', group: 'reach' },
  { id: 'logs', testid: 'nav-logs', label: '系统概览', path: '/logs', group: 'inbox', access: 'operator' },
  { id: 'messages', testid: 'nav-messages', label: '消息排查', path: '/logs?view=messages', group: 'diagnostics', access: 'operator' },
  { id: 'performance', testid: 'nav-performance', label: '回复耗时', path: '/logs?view=performance', group: 'diagnostics', access: 'operator' },
  { id: 'events', testid: 'nav-events', label: '事件日志', path: '/logs?view=events', group: 'diagnostics', access: 'operator' },
  { id: 'calls', testid: 'nav-calls', label: '调用记录', path: '/logs?view=calls', group: 'diagnostics', access: 'operator' },
  { id: 'jobs', testid: 'nav-jobs', label: '后台运行记录', path: '/logs?view=jobs', group: 'diagnostics', access: 'operator' },
  { id: 'maintenance', testid: 'nav-checks', label: '系统检查', path: '/settings/maintenance', group: 'maintenance', access: 'owner' },
  { id: 'tests', testid: 'nav-tests', label: '功能测试', path: '/settings/maintenance?view=tests', group: 'maintenance', access: 'owner' },
  { id: 'tasks', testid: 'nav-tasks', label: '维护记录', path: '/settings/maintenance?view=tasks', group: 'maintenance', access: 'owner' },
  { id: 'backup', testid: 'nav-backup', label: '备份与恢复', path: '/settings/backup-restore', group: 'maintenance', access: 'owner' },
  { id: 'about', testid: 'nav-about', label: '版本与更新', path: '/settings/about', group: 'maintenance' },
  { id: 'model', testid: 'nav-model', label: '模型与生成', path: '/settings/model', group: 'settings' },
  { id: 'extensions', testid: 'nav-extensions', label: '渠道与设备', path: '/extensions', group: 'settings', access: 'owner' },
  { id: 'access', testid: 'nav-access', label: '访问权限', path: '/extensions?tab=access', group: 'settings', access: 'owner' },
  { id: 'tools', testid: 'nav-tools', label: '工具与插件', path: '/extensions?tab=capabilities', group: 'settings', access: 'owner' },
  { id: 'plugins', testid: 'nav-plugins', label: '外部插件', path: '/settings/plugins', group: 'settings', access: 'admin' },
  { id: 'settings', testid: 'nav-settings', label: '个人设置', path: '/settings', group: 'settings' },
];

const AREAS: Record<Area, NavGroupId[]> = {
  daily: ['interaction', 'character', 'reach'],
  system: ['inbox', 'diagnostics', 'maintenance', 'settings'],
};

export const PRIMARY_NAV = NAV_REGISTRY.filter((item) => item.group === 'interaction' || item.group === 'character');
export const SETTINGS_NAV = NAV_REGISTRY.find((item) => item.id === 'settings')!;
const VERSION_NAV = NAV_REGISTRY.find((item) => item.id === 'about')!;

const ICONS: Record<NavSectionId, ReactElement> = {
  dashboard: <DashboardIcon />,
  chat: <ChatIcon />,
  agentChat: <SendIcon size={17} />,
  memory: <MemoryIcon />,
  persona: <PersonaIcon />,
  relationships: <RelationshipsIcon />,
  world: <LifeIcon />,
  extensions: <ExtensionsIcon />,
  access: <RelationshipsIcon />,
  apps: <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
    <rect x="2" y="4" width="8" height="8" rx="2" />
    <rect x="13" y="3" width="8" height="8" rx="2" transform="rotate(20 17 7)" />
    <rect x="2" y="14" width="8" height="8" rx="2" />
    <rect x="12" y="14" width="8" height="8" rx="2" />
  </svg>,
  logs: <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
    <path d="M2 12h5l3-8 4 16 3-8h5" />
  </svg>,
  messages: <ChatIcon />,
  performance: <LogsIcon />,
  events: <NavListIcon />,
  calls: <SendIcon size={17} />,
  jobs: <RefreshIcon size={17} />,
  maintenance: <CheckIcon />,
  tests: <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" strokeLinecap="round">
    <path d="M8 3h8m-6 0v6l-6 10a1.3 1.3 0 001 2h14a1.3 1.3 0 001-2L14 9V3M8 14h8"/>
  </svg>,
  tasks: <LifeIcon />,
  tools: <ExtensionsIcon />,
  settings: <SettingsIcon />,
  backup: <AttachIcon size={17} />,
  about: <RefreshIcon size={17} />,
  model: <SlidersIcon />,
  dialogue: <SlidersIcon />,
  plugins: <ExtensionsIcon />,
};

// 旧书签按跳转目标归类，避免 /settings/memory 等路径先闪到「系统」。
export function activeNavId(route: Route, admin = false, href = ''): NavSectionId | null {
  const params = new URLSearchParams(href.split('?')[1]);
  const view = params.get('view');
  switch (route.name) {
    case 'dashboard':
      return view === 'apps' ? 'apps' : 'dashboard';
    case 'live':
    case 'desktop':
      return 'apps';
    case 'logs':
      if (view === 'messages' && params.get('models') === '1') return 'calls';
      if (view === 'messages' || view === 'performance' || view === 'events' || view === 'calls' || view === 'jobs') return view;
      if (view === 'legacy') return 'events';
      return params.has('entry') ? 'messages' : 'logs';
    case 'maintenance':
      return view === 'tasks' || view === 'tests' ? view : 'maintenance';
    case 'extensions':
      if (params.get('tab') === 'access') return 'access';
      return isToolsTab(params.get('tab')) ? 'tools' : 'extensions';
    case 'memoryGraph':
      return 'memory';
    case 'connectors':
      return 'extensions';
    case 'plugins':
      return admin ? 'plugins' : 'tools';
    case 'privacy':
    case 'account':
      return 'settings';
    case 'legacyRedirect':
      return activeNavId(legacyRedirectTarget(route.to), admin);
    case 'notFound':
      return null;
    default:
      return route.name;
  }
}

interface AppNavStatus {
  liveTone?: 'live' | 'attention' | 'neutral';
  desktopPending?: boolean;
}

interface NavItemProps extends AppNavStatus {
  item: NavItemSpec;
  active: boolean;
  expanded: boolean;
  onGo: (path: string) => void;
}

function NavItem({ item, active, expanded, liveTone, desktopPending, onGo }: NavItemProps): ReactElement {
  const pending = item.id === 'apps' && desktopPending;
  return (
    <button
      type="button"
      data-testid={item.testid}
      className={`sidenav__item${active ? ' sidenav__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      title={pending ? '应用 · 桌面待确认' : expanded ? undefined : item.label}
      aria-description={pending ? '桌面待确认' : undefined}
      onClick={() => onGo(item.path)}
    >
      <span className="sidenav__icon" aria-hidden="true">
        {ICONS[item.id]}
      </span>
      <span className="sidenav__label">{item.label}</span>
      {item.id === 'apps' && (liveTone || pending) && (
        <span className="sidenav__app-status" aria-hidden="true">
          {liveTone && <span className="live-nav-dot" data-tone={liveTone} />}
          {pending && <span className="sidenav__pending">桌面待确认</span>}
        </span>
      )}
    </button>
  );
}

type MenuProps = Omit<SidenavProps, 'onToggle'>;

export function allowedPages(owner: boolean, admin = false): readonly NavItemSpec[] {
  const pages = NAV_REGISTRY.filter(({ access }) => !access ||
    (access === 'operator' ? owner || admin : access === 'owner' ? owner : admin && !owner));
  if (owner || !admin) return pages;
  return pages.map(item => item.id === 'logs' ? { ...item, label: '诊断总览' } : item);
}

function areaOf(item: NavItemSpec): Area {
  return AREAS.system.includes(item.group) ? 'system' : 'daily';
}

// 分区只记可导航的页面及其子页。不把搜索词、日志编号或表单内容存到浏览器。
function areaPage(href: string, user: UserInfo) {
  const route = parseRoute(href);
  if (route.name === 'notFound' || route.name === 'legacyRedirect') return;
  const admin = user.role === 'admin';
  const owner = user.role === 'owner';
  if ((route.name === 'live' || route.name === 'desktop') && !appAvailable(route.name, owner)) return;
  const active = activeNavId(route, admin, href);
  const item = allowedPages(owner, admin).find(page => page.id === active);
  if (!item) return;
  const params = new URLSearchParams(href.split('?')[1]);
  const page = new URLSearchParams();
  for (const key of ['view', 'tab', 'mode', 'metrics', 'models', 'symptom', 'channel', 'measure']) {
    const value = params.get(key);
    if (value && /^[a-zA-Z0-9_-]+$/.test(value)) page.set(key, value);
  }
  if (route.name === 'dashboard' && (page.get('view') === 'apps' || page.get('view') === 'room')) {
    const app = params.get('app');
    if (appAvailable(app, owner)) {
      page.set('app', app);
      const from = page.get('view') === 'room' && deviceSource(app, params.get('from'));
      if (from) page.set('from', from);
    }
  }
  if (active === 'messages' && !page.has('view')) page.set('view', 'messages');
  return { area: areaOf(item), path: routePath(route) + (page.size ? '?' + page : '') };
}

export function useAreaNavigation(user: UserInfo, onGo: (path: string) => void) {
  const href = useLocationHref();
  const prefix = 'ling.nav.' + user.id + '.' + user.role + '.';
  const last = useRef(new Map<string, string>());
  // 只记录已经进入的页面。取消未保存提醒时，菜单和目标页都留在原处。
  useEffect(() => {
    const page = areaPage(href, user);
    if (!page) return;
    const key = prefix + page.area;
    last.current.set(key, page.path);
    try { window.sessionStorage.setItem(key, page.path); } catch { /* 浏览器禁止存储时只在内存中记住。 */ }
  }, [href, prefix, user]);

  return (area: Area, fallback: string) => {
    const key = prefix + area;
    let saved = last.current.get(key);
    if (!saved) {
      try { saved = window.sessionStorage.getItem(key) ?? undefined; } catch { /* 同上。 */ }
    }
    const page = saved ? areaPage(saved, user) : undefined;
    onGo(page?.area === area ? page.path : fallback);
  };
}

function SystemFolder({ group, items, active, expanded, onGo }: {
  group: 'diagnostics' | 'maintenance'; items: NavItemSpec[];
} & Pick<MenuProps, 'active' | 'expanded' | 'onGo'>) {
  const selected = items.some(item => item.id === active);
  const [open, toggle] = useState(selected);
  const label = group === 'diagnostics' ? '排查与日志' : '系统维护';
  return <li className="sidenav__folder">
    <button type="button" aria-expanded={open} title={expanded ? undefined : label}
      className={`sidenav__item${selected && !open ? ' sidenav__item--active' : ''}`}
      onClick={() => toggle(!open)}>
      <span className="sidenav__icon" aria-hidden="true">
        {group === 'diagnostics' ? <SearchIcon size={17}/> :
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
            <path d="M21 6a6 6 0 0 1-7.5 7.5l-7 7a2.1 2.1 0 0 1-3-3l7-7A6 6 0 0 1 18 3l-4 4 3 3z"/>
          </svg>}
      </span>
      <span className="sidenav__label">{label}</span>
      {expanded && <ChevronIcon size={14} className="sidenav__disclosure" />}
    </button>
    {open && <ul className="sidenav__list">
      {items.map(item => <li key={item.id} className="sidenav__list-item">
        <NavItem item={item} active={active === item.id} expanded={expanded} onGo={onGo} />
      </li>)}
    </ul>}
  </li>;
}

function NavigationMenu({ owner, admin, active, expanded, liveTone, desktopPending, version, onGo, onArea }: MenuProps): ReactElement {
  const available = allowedPages(Boolean(owner), admin);
  const current = available.find(item => item.id === active);
  const area = current ? areaOf(current) : 'daily';
  function switchArea(target: Area) {
    if (current && area === target) return;
    const fallback = target === 'daily' ? '/dashboard' : owner || admin ? '/logs' : '/settings';
    if (onArea) onArea(target, fallback);
    else onGo(fallback);
  }
  const groups = AREAS[area].map(key => ({
    key, items: !owner && !admin && key === 'settings'
      ? [SETTINGS_NAV, ...available.filter(item => item.group === key && item.id !== 'settings')]
      : available.filter(item => item.group === key && item.id !== 'about'),
  })).filter(group => group.items.length > 0);

  return (
    <>
      <div className="sidenav__areas" role="group" aria-label="导航分区">
        <button type="button" data-testid="nav-daily" aria-pressed={area === 'daily'}
          onClick={() => switchArea('daily')}>日常</button>
        <button type="button" data-testid="nav-system" aria-pressed={area === 'system'}
          onClick={() => switchArea('system')}>系统</button>
      </div>
      <nav className="sidenav__nav" aria-label="主导航">
        {groups.map(({ key, items }, index) => (
          <ul key={key} className="sidenav__list" data-nav-group={key}
            data-group-first={index > 0 && (area === 'daily' || key === 'settings') ? 'true' : undefined}>
            {expanded && key === 'settings' && <li className="sidenav__heading">设置</li>}
            {key === 'diagnostics' || key === 'maintenance' ?
              <SystemFolder group={key} items={items} active={active} expanded={expanded} onGo={onGo} /> :
              items.map((item) => (
              <li key={item.testid} className="sidenav__list-item">
                <NavItem item={item} active={active === item.id} expanded={expanded} onGo={onGo}
                  liveTone={owner ? liveTone : undefined} desktopPending={owner && desktopPending} />
              </li>
            ))}
          </ul>
        ))}
        <div className="sidenav__foot">
          {area === 'system' ?
            <button type="button" data-testid={VERSION_NAV.testid} onClick={() => onGo(VERSION_NAV.path)}
              className={`sidenav__item${active === 'about' ? ' sidenav__item--active' : ''}`}
              aria-current={active === 'about' ? 'page' : undefined}
              title={`${VERSION_NAV.label} · v${version ?? '—'}`}>
              <span className="sidenav__icon" aria-hidden="true">{ICONS.about}</span>
              <span className="sidenav__label">{VERSION_NAV.label}</span>
              {expanded && <small className="sidenav__release">v{version ?? '—'}</small>}
            </button> : <VersionBadge version={version} onGo={onGo} />}
        </div>
      </nav>
    </>
  );
}

interface VersionBadgeProps {
  version: string | null;
  onGo: (path: string) => void;
}

/**
 * 版本号 badge（底部）。读不到版本时写 `v—` 而不是编一个数字：
 * 一个假装是版本号的占位符比空白更容易被当真。
 *
 * 更新可用 badge 是 Step 5 的事（DESIGN §6），这里只做版本号。
 */
export function VersionBadge({ version, onGo }: VersionBadgeProps): ReactElement {
  const text = version ? `v${version}` : 'v—';
  return (
    <button
      type="button"
      data-testid="nav-version"
      className="sidenav__version"
      title={version ? `当前版本 ${version}，打开「版本与更新」` : '版本号未读到，打开「版本与更新」'}
      aria-label={version ? `版本 ${version}` : '版本号未读到'}
      onClick={() => onGo(VERSION_NAV.path)}
    >
      <span className="sidenav__version-dot" aria-hidden="true" />
      <span className="sidenav__version-text">{text}</span>
    </button>
  );
}

export interface SidenavProps extends AppNavStatus {
  active: NavSectionId | null;
  onArea?: ReturnType<typeof useAreaNavigation>;
  expanded: boolean;
  version: string | null;
  owner?: boolean;
  admin?: boolean;
  onToggle: () => void;
  onGo: (path: string) => void;
}

/** 桌面左导航：56px 图标 rail ↔ 200px 展开。 */
export function Sidenav({ active, expanded, version, owner = false, admin, liveTone, desktopPending, onToggle, onGo, onArea }: SidenavProps): ReactElement {
  return (
    <aside
      className="sidenav"
      data-testid="sidenav"
      data-expanded={expanded ? 'true' : 'false'}
      aria-label="侧边导航"
    >
      <button
        type="button"
        className="sidenav__toggle"
        data-testid="nav-toggle"
        aria-expanded={expanded}
        aria-label={expanded ? '收起导航' : '展开导航'}
        title={expanded ? '收起导航' : '展开导航'}
        onClick={onToggle}
      >
        <ChevronIcon className={expanded ? 'sidenav__chevron' : 'sidenav__chevron sidenav__chevron--rail'} />
      </button>
      <NavigationMenu key={active} active={active} onArea={onArea} owner={owner} admin={admin}
        expanded={expanded} version={version} liveTone={liveTone} desktopPending={desktopPending} onGo={onGo} />
      <AppearancePicker />
    </aside>
  );
}

export interface NavDrawerProps extends AppNavStatus {
  open: boolean;
  active: NavSectionId | null;
  onArea?: ReturnType<typeof useAreaNavigation>;
  version: string | null;
  owner?: boolean;
  admin?: boolean;
  /** 抽屉底部账号区显示的名字（`display_name || username`）。 */
  accountName: string;
  onClose: () => void;
  onGo: (path: string) => void;
  onLogout: () => void;
}

/**
 * 抽屉的**内容**（不含 portal 外壳）。
 *
 * 单独拆出来是为了能在 `nav.test.ts` 里用 `renderToStaticMarkup` 断言它的
 * 结构与无障碍属性——`react-dom/server` 不支持 portal，整棵渲染会直接抛错。
 * 真实抽屉只是「portal + scrim + 这个面板」，E2E 量的仍然是同一份 DOM。
 */
export function NavDrawerPanel({
  active,
  version,
  owner = false,
  admin,
  liveTone,
  desktopPending,
  accountName,
  onArea,
  onClose,
  onGo,
  onLogout,
}: Omit<NavDrawerProps, 'open'>): ReactElement {
  return (
    <aside className="nav-drawer__panel" role="dialog" aria-modal="true" aria-label="导航">
      <div className="nav-drawer__head">
        <span className="nav-drawer__brand">
          <span className="brand__dot" aria-hidden="true" />
          <span className="brand__text">ling</span>
        </span>
        <button
          type="button"
          className="icon-button nav-drawer__close"
          data-testid="nav-close"
          aria-label="关闭导航"
          onClick={onClose}
        >
          <CloseIcon />
        </button>
      </div>

      <NavigationMenu key={active} active={active} onArea={onArea} owner={owner} admin={admin}
        expanded version={version} liveTone={liveTone} desktopPending={desktopPending} onGo={onGo} />

      <AppearancePicker />

      {/*
        账号区放在 `aria-label="主导航"` 这个 landmark **之外**：
        它是「退出」这个动作 + 当前是谁，不是一个导航目的地。放在里面会让
        「主导航里有哪些项」的断言把账号/退出也算进去（桌面 rail 没有它们，
        两边就不再是同一套导航），也不符合 nav landmark 的语义。
        数据里用户名与退出按钮都在这一区（`nav-account` / `nav-logout`）。
      */}
      <div className="nav-drawer__account" data-testid="nav-account" role="group" aria-label="账号">
        <span className="nav-drawer__user" title={accountName}>
          {accountName}
        </span>
        <button
          type="button"
          className="sidenav__item nav-drawer__logout"
          data-testid="nav-logout"
          onClick={onLogout}
        >
          <span className="sidenav__icon" aria-hidden="true">
            <LogoutIcon />
          </span>
          <span className="sidenav__label">退出登录</span>
        </button>
      </div>
    </aside>
  );
}

/**
 * 窄屏导航抽屉（portal 到 `document.body`）。
 *
 * 关闭时**整棵卸载**：留在 DOM 里的话，`[data-testid^="nav-"]` 会同时命中
 * 隐藏的抽屉项和顶栏 brand，E2E 点到的可能是不可见的那个。
 */
export function NavDrawer({
  open,
  active,
  version,
  owner,
  admin,
  liveTone,
  desktopPending,
  accountName,
  onArea,
  onClose,
  onGo,
  onLogout,
}: NavDrawerProps): ReactElement | null {
  const rootRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(rootRef, open);

  if (!open) return null;
  if (typeof document === 'undefined') return null;

  return createPortal(
    <div className="nav-drawer" data-testid="nav-drawer" ref={rootRef}>
      <button
        type="button"
        tabIndex={-1}
        className="nav-drawer__scrim"
        data-testid="nav-scrim"
        aria-label="关闭导航"
        onClick={onClose}
      />
      <NavDrawerPanel
        active={active}
        version={version}
        owner={owner}
        admin={admin}
        liveTone={liveTone}
        desktopPending={desktopPending}
        accountName={accountName}
        onArea={onArea}
        onClose={onClose}
        onGo={onGo}
        onLogout={onLogout}
      />
    </div>,
    document.body,
  );
}
