/**
 * 左导航（桌面 56px rail ↔ 200px 展开）与窄屏抽屉（portal 到 body）。
 *
 * 视觉参考 `shots/ia-research/proto/`（A 方案已通过），但**没有**照抄那边的
 * 代码结构：原型是 `data-route` + `innerHTML` 拼字符串的单页演示，这里接的是
 * 真实路由（`routePath()`）与真实的登录态壳层，导航项由数据表驱动，
 * 当前项用 `aria-current="page"` 表达，不靠 class 名。
 *
 * 两条硬约束决定了这里的形状：
 * 1. **顺序是产品契约**：总览 → 对话 → 记忆 → 人设 → 关系 → 生活 → 日志，
 *    底部固定「设置」+ 版本号。顺序写在 `PRIMARY_NAV` 里，测试按顺序断言。
 *    「日志」排在「生活」之后、「设置」之前：它和设置在性质上是一类（程序与运维），
 *    但它是**常驻入口**——出问题时第一件事就是看它，不该再进设置里点两层。
 *    「关系」插在「人设」与「生活」之间，理由见 `PRIMARY_NAV` 上的注释。
 * 2. 抽屉必须 **portal 到 body**：`.app-header` 有 `backdrop-filter: blur(10px)`，
 *    它会让 header 成为 `position: fixed` 的包含块——抽屉若留在 header 里，
 *    `inset: 0` 只盖住 header 自己那 56px，正文照样露在下面。
 */
import { useRef, useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { legacyRedirectTarget, type Route } from '../route';
import { useFocusTrap } from '../shell';
import { applyTheme, getStoredTheme, type ThemeMode } from '../theme';
import {
  ChatIcon,
  ChevronIcon,
  CloseIcon,
  DashboardIcon,
  DesktopIcon,
  LifeIcon,
  LogoutIcon,
  LogsIcon,
  MemoryIcon,
  PersonaIcon,
  RelationshipsIcon,
  SettingsIcon,
  StopIcon,
} from './Icons';

/** 一级导航项的身份（与路由名分开：`now` 路由对应的是「生活」这一项）。 */
export type NavSectionId =
  | 'dashboard'
  | 'chat'
  | 'memory'
  | 'persona'
  | 'relationships'
  | 'world'
  | 'extensions'
  | 'live'
  | 'logs'
  /** Windows 桌面任务：**只对所有者**出现的入口。 */
  | 'desktop'
  | 'settings';

export type NavGroupId = 'interaction' | 'character' | 'reach' | 'system';

export interface NavItemSpec {
  id: NavSectionId;
  /** E2E / 单测的公开选择器；改名必须同步改测试。 */
  testid: string;
  label: string;
  path: string;
  /** 语义分组，供声明式导航注册表、分组渲染与未来快捷搜索复用。 */
  group?: NavGroupId;
  /** 仅所有者可见。 */
  ownerOnly?: boolean;
  /** 供未来全局快捷跳转（Cmd/Ctrl+K）检索的关键词。 */
  keywords?: readonly string[];
}

/**
 * 声明式全站导航注册表（4 大语义域）：
 * 1. interaction（交互空间）：总览、对话
 * 2. character（角色与认知）：记忆、人设、关系、生活
 * 3. reach（舞台与延伸 · 仅所有者）：直播、桌面
 * 4. system（系统与运维 · 底部收口）：日志、设置
 */
export const NAV_REGISTRY: readonly NavItemSpec[] = [
  { id: 'dashboard', testid: 'nav-dashboard', label: '总览', path: '/dashboard', group: 'interaction', keywords: ['总览', '仪表盘', 'dashboard'] },
  { id: 'chat', testid: 'nav-chat', label: '对话', path: '/', group: 'interaction', keywords: ['对话', '聊天', 'chat'] },
  { id: 'memory', testid: 'nav-memory', label: '记忆', path: '/memory', group: 'character', keywords: ['记忆', '星图', '冲突', '召回', 'memory'] },
  { id: 'persona', testid: 'nav-persona', label: '人设', path: '/persona', group: 'character', keywords: ['人设', '角色', '性格', '表情', 'persona'] },
  { id: 'relationships', testid: 'nav-relationships', label: '关系', path: '/relationships', group: 'character', keywords: ['关系', '身份', '账号', 'relationships'] },
  { id: 'world', testid: 'nav-world', label: '世界', path: '/world', group: 'character', keywords: ['世界', '日程', '世界书', '作息', 'world'] },
  { id: 'extensions', testid: 'nav-extensions', label: '扩展', path: '/extensions', group: 'reach', ownerOnly: true, keywords: ['扩展', '渠道', 'mcp', '插件', 'extensions'] },
  { id: 'live', testid: 'nav-live', label: '直播', path: '/live', group: 'reach', ownerOnly: true, keywords: ['直播', '舞台', 'vts', 'obs', 'live'] },
  { id: 'desktop', testid: 'nav-desktop', label: '桌面', path: '/desktop', group: 'reach', ownerOnly: true, keywords: ['桌面', '伴生端', 'desktop'] },
  { id: 'logs', testid: 'nav-logs', label: '日志', path: '/logs', group: 'system', keywords: ['日志', '排障', 'logs'] },
];

export const INTERACTION_NAV: readonly NavItemSpec[] = NAV_REGISTRY.filter((i) => i.group === 'interaction');
export const CHARACTER_NAV: readonly NavItemSpec[] = NAV_REGISTRY.filter((i) => i.group === 'character');
export const REACH_NAV: readonly NavItemSpec[] = NAV_REGISTRY.filter((i) => i.group === 'reach');
export const LOGS_NAV: NavItemSpec = NAV_REGISTRY.find((i) => i.id === 'logs')!;

/** 向后兼容导出：主导航项集合（交互空间 + 角色与认知）。 */
export const PRIMARY_NAV: readonly NavItemSpec[] = [...INTERACTION_NAV, ...CHARACTER_NAV];
export const LIVE_GROUP: readonly NavItemSpec[] = REACH_NAV;

/**
 * 桌面侧栏与窄屏抽屉共用分组顺序（不含底部固定系统区）。
 * 「日志」已归入底部系统与运维区，与「设置」相邻。
 */
export function navGroups(forOwner: boolean): readonly (readonly NavItemSpec[])[] {
  return forOwner
    ? [INTERACTION_NAV, CHARACTER_NAV, REACH_NAV]
    : [INTERACTION_NAV, CHARACTER_NAV];
}

export function visibleNav(forOwner: boolean): readonly NavItemSpec[] {
  return [...navGroups(forOwner).flat(), LOGS_NAV];
}

/** 底部固定项：设置（程序与运维）。版本号 badge 单独渲染。 */
export const SETTINGS_NAV: NavItemSpec = {
  id: 'settings',
  testid: 'nav-settings',
  label: '设置',
  path: '/settings',
};

/** 版本号 badge 的落点：`/settings/about`（「关于与维护」留在这里，用户已拍板）。 */
export const VERSION_NAV: NavItemSpec = {
  id: 'settings',
  testid: 'nav-version',
  label: '版本',
  path: '/settings/about',
};

const ICONS: Record<NavSectionId, ReactElement> = {
  dashboard: <DashboardIcon />,
  chat: <ChatIcon />,
  memory: <MemoryIcon />,
  persona: <PersonaIcon />,
  relationships: <RelationshipsIcon />,
  world: <LifeIcon />,
  extensions: <SettingsIcon />,
  desktop: <DesktopIcon />,
  live: <StopIcon />,
  logs: <LogsIcon />,
  settings: <SettingsIcon />,
};

/**
 * 路由 → 高亮哪一项。
 *
 * - `/` 与 `/s/:id` 都算「对话」（`/s/:id` 只是当前会话的指针，不是新的一页）；
 * - `/settings` 与它下面**仍留在设置里**的子页都高亮「设置」——这是 SHOTS_REPORT
 *   §5.7 里「打开设置子页时顶栏没有任何一项是当前页」的直接修复；
 * - `/life` 对应「生活」（路由名仍叫 `now`，重命名是后面步骤的事）；
 * - `/relationships` 是**自己的一项**，不再算「设置」：把它留在 settings 分组里，
 *   打开关系页时左导航会指向一个不是当前页的地方。
 *
 * **旧路径按目标页的高亮算**，不按地址栏前缀：`/settings/memory` 现在只是一个
 * `replace` 前的中间态，它真正会停在 `/memory?tab=settings`——高亮「设置」再
 * 闪成「记忆」等于把中间态画给用户看。同理 `/settings/identity` 的高亮必须是
 * 「关系」而不是「设置」，否则从旧书签进来会先亮一下设置再跳走。
 * 目标页的高亮由 `legacyRedirectTarget` 给出，与 `replace` 之后完全一致。
 */
export function activeNavId(route: Route): NavSectionId | null {
  switch (route.name) {
    case 'dashboard':
      return 'dashboard';
    case 'chat':
      return 'chat';
    case 'memory':
    case 'memoryGraph':
      return 'memory';
    case 'persona':
      return 'persona';
    case 'relationships':
      return 'relationships';
    case 'world':
      return 'world';
    case 'extensions':
    case 'connectors':
    case 'plugins':
      return 'extensions';
    case 'live':
      return 'live';
    case 'logs':
      return 'logs';
    case 'desktop':
      return 'desktop';
    case 'settings':
    case 'model':
    case 'privacy':
    case 'account':
    case 'about':
    case 'backup':
      return 'settings';
    case 'legacyRedirect':
      // 递归只有一层：`legacyRedirectTarget` 对"目标又是旧地址"返回 `notFound`。
      return activeNavId(legacyRedirectTarget(route.to));
    case 'notFound':
      // 404 页不属于任何一项：宁可不标，也不要把人指到一个不对的地方。
      return null;
    default: {
      const exhaustive: never = route;
      return exhaustive;
    }
  }
}

interface NavItemProps {
  item: NavItemSpec;
  active: boolean;
  expanded: boolean;
  liveTone?: 'live' | 'attention' | 'neutral';
  onGo: (path: string) => void;
}

function NavItem({ item, active, expanded, liveTone, onGo }: NavItemProps): ReactElement {
  return (
    <button
      type="button"
      data-testid={item.testid}
      className={`sidenav__item${active ? ' sidenav__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      title={expanded ? undefined : item.label}
      onClick={() => onGo(item.path)}
    >
      <span className="sidenav__icon" aria-hidden="true">
        {ICONS[item.id]}
      </span>
      <span className="sidenav__label">{item.label}</span>
      {/*
        状态点只是「现在在播 / 待开播」的补充，**不承担入口的可见性**：
        `nav-live` 本身对所有者恒在，没有状态点时它就是一个普通导航项。
        `aria-hidden`：它没有可读语义，状态已由 aria-current 与页内文案表达。
      */}
      {item.id === 'live' && liveTone ? <span className="live-nav-dot" data-tone={liveTone} aria-hidden="true" /> : null}
    </button>
  );
}

/**
 * 导航组列表：组与组之间**只靠间距 + 一条分隔线**表达，不加标题、不加说明。
 *
 * 组只有一项时（直播组当前就是），分隔线是唯一的组信号——这正是要的：
 * 它表达「从这里开始是另一类东西」，而不必先给这一类起好名字。
 * 后续同类功能直接往 `LIVE_GROUP` 里加，分隔线之后的整段就是它们的位置。
 *
 * 为什么分组渲染只出现在这里：桌面 rail、展开态、窄屏抽屉**共用这一个循环**，
 * 抽屉不会漏掉分组、也不会多写一份顺序。
 */
function NavGroups({
  owner,
  active,
  expanded,
  liveTone,
  onGo,
}: {
  owner: boolean;
  active: NavSectionId | null;
  expanded: boolean;
  liveTone?: 'live' | 'attention' | 'neutral';
  onGo: (path: string) => void;
}): ReactElement {
  const groups = navGroups(owner);
  return (
    <>
      {groups.map((group, index) => (
        <ul
          key={group[0]?.group ?? group[0]?.testid ?? `group-${index}`}
          className="sidenav__list"
          data-nav-group={group[0]?.group ?? `group-${index}`}
          data-group-first={index > 0 ? 'true' : undefined}
        >
          {group.map((item) => (
            <li key={item.testid} className="sidenav__list-item">
              <NavItem item={item} active={active === item.id} expanded={expanded} liveTone={liveTone} onGo={onGo} />
            </li>
          ))}
        </ul>
      ))}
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
      title={version ? `当前版本 ${version}，打开「关于与维护」` : '版本号未读到，打开「关于与维护」'}
      aria-label={version ? `版本 ${version}` : '版本号未读到'}
      onClick={() => onGo(VERSION_NAV.path)}
    >
      <span className="sidenav__version-dot" aria-hidden="true" />
      <span className="sidenav__version-text">{text}</span>
    </button>
  );
}

const THEME_CYCLE: readonly ThemeMode[] = ['light', 'dark', 'system'];

const THEME_LABELS: Record<ThemeMode, string> = {
  light: '浅色',
  dark: '夜间',
  system: '跟随系统',
};

function ThemeIcon({ mode }: { mode: ThemeMode }): ReactElement {
  if (mode === 'dark') {
    return (
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
        <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
      </svg>
    );
  }
  if (mode === 'system') {
    return (
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
        <circle cx="12" cy="12" r="9" />
        <path d="M12 3v18" />
        <path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none" opacity="0.35" />
      </svg>
    );
  }
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41" />
    </svg>
  );
}

function ThemeToggleButton({ expanded }: { expanded: boolean }): ReactElement {
  const [mode, setMode] = useState<ThemeMode>(() => getStoredTheme());
  const label = THEME_LABELS[mode];

  function handleCycle(): void {
    const idx = THEME_CYCLE.indexOf(mode);
    const next = THEME_CYCLE[(idx + 1) % THEME_CYCLE.length] ?? 'light';
    applyTheme(next);
    setMode(next);
  }

  return (
    <button
      type="button"
      data-testid="theme-toggle"
      data-theme-mode={mode}
      className="btn sidenav__theme-btn"
      aria-label={`切换主题，当前：${label}`}
      title={expanded ? `当前主题：${label}（点击切换）` : `主题：${label}（点击切换）`}
      onClick={handleCycle}
    >
      <span className="sidenav__theme-icon" aria-hidden="true">
        <ThemeIcon mode={mode} />
      </span>
      <span className="sidenav__theme-label">{label}</span>
    </button>
  );
}

export interface SidenavProps {
  active: NavSectionId | null;
  expanded: boolean;
  version: string | null;
  /** 是否展示所有者可用的直播与桌面入口。 */
  owner?: boolean;
  liveTone?: 'live' | 'attention' | 'neutral';
  onToggle: () => void;
  onGo: (path: string) => void;
}

/** 桌面左导航：56px 图标 rail ↔ 200px 展开。 */
export function Sidenav({ active, expanded, version, owner = false, liveTone, onToggle, onGo }: SidenavProps): ReactElement {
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
      <nav className="sidenav__nav" aria-label="主导航">
        <NavGroups owner={owner} active={active} expanded={expanded} liveTone={liveTone} onGo={onGo} />
        <div className="sidenav__foot" data-nav-group="system">
          <NavItem
            item={LOGS_NAV}
            active={active === LOGS_NAV.id}
            expanded={expanded}
            onGo={onGo}
          />
          <NavItem
            item={SETTINGS_NAV}
            active={active === SETTINGS_NAV.id}
            expanded={expanded}
            onGo={onGo}
          />
          <VersionBadge version={version} onGo={onGo} />
        </div>
      </nav>
      <div className="sidenav__theme">
        <ThemeToggleButton expanded={expanded} />
      </div>
    </aside>
  );
}

export interface NavDrawerProps {
  open: boolean;
  active: NavSectionId | null;
  version: string | null;
  /** 同 `SidenavProps.owner`：所有者可访问性，不是场次状态。 */
  owner?: boolean;
  liveTone?: 'live' | 'attention' | 'neutral';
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
  liveTone,
  accountName,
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

      <nav className="sidenav__nav" aria-label="主导航">
        <NavGroups owner={owner} active={active} expanded liveTone={liveTone} onGo={onGo} />
        <div className="sidenav__foot" data-nav-group="system">
          <NavItem item={LOGS_NAV} active={active === LOGS_NAV.id} expanded onGo={onGo} />
          <NavItem item={SETTINGS_NAV} active={active === SETTINGS_NAV.id} expanded onGo={onGo} />
          <VersionBadge version={version} onGo={onGo} />
        </div>
      </nav>

      <div className="sidenav__theme">
        <ThemeToggleButton expanded />
      </div>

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
  liveTone,
  accountName,
  onClose,
  onGo,
  onLogout,
}: NavDrawerProps): ReactElement | null {
  const rootRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(rootRef, open, onClose);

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
        liveTone={liveTone}
        accountName={accountName}
        onClose={onClose}
        onGo={onGo}
        onLogout={onLogout}
      />
    </div>,
    document.body,
  );
}
