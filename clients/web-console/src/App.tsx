import { lazy, Suspense, useCallback, useEffect, useRef, useState, type ComponentType, type ReactElement } from 'react';
import { api, setUnauthorizedHandler } from './api';
import { ChangePasswordView } from './components/ChangePasswordView';
import { AppStatusContext, type AppStatus } from './dorm/apps';
import { useDesktopAttention } from './useDesktopAttention';
import type { DormMemory } from './dorm/Dorm';
import type { DashboardCache } from './components/DashboardPage';
import { LoginView } from './components/LoginView';
import { LiveHeader, LiveStopDialog, useCurrentLive } from './components/LiveControls';
import { PageSearch } from './components/PageSearch';
import { TestModeBanner } from './components/TestModeBanner';
import { AlertIcon, LogoutIcon, MenuIcon, NavIcon } from './components/Icons';
import { NavDrawer, Sidenav, activeNavId, useAreaNavigation } from './components/Navigation';
import { useNarrowLayout, useNavExpanded, useOverlay } from './shell';
import './dashboard.css';
import './live.css';
import { legacyRedirectTarget, navigate, routePath, useRoute, type Route } from './route';
import { liveStatus } from './live';
import type { AuthResponse, UserInfo } from './types';

// 导航、登录和外观留在常驻外壳中，页面只在首次访问时载入。
function loadPage<Props>(load: () => Promise<ComponentType<Props>>) {
  return lazy(async () => {
    try {
      return { default: await load() };
    } catch {
      return { default: PageLoadError };
    }
  });
}

function PageLoadError() {
  return (
    <section className="page">
      <h1 className="page__title">页面加载失败</h1>
      <p role="alert">请检查网络连接，或刷新页面获取最新版本。</p>
      <div>
        <button type="button" className="button button--primary" onClick={() => window.location.reload()}>刷新页面</button>
      </div>
    </section>
  );
}

const ChatPage = loadPage(() => import('./components/ChatPage').then((m) => m.ChatPage));
const AboutPage = loadPage(() => import('./components/AboutPage').then((m) => m.AboutPage));
const AccountPage = loadPage(() => import('./components/AccountPage').then((m) => m.AccountPage));
const BackupRestorePage = loadPage(() => import('./components/BackupRestorePage').then((m) => m.BackupRestorePage));
const DashboardPage = loadPage(() => import('./components/DashboardPage').then((m) => m.DashboardPage));
const DesktopPage = loadPage(() => import('./components/DesktopPage').then((m) => m.DesktopPage));
const ConsentPage = loadPage(() => import('./components/ConsentPage').then((m) => m.ConsentPage));
const ConnectorsPage = loadPage(() => import('./components/ConnectorsPage').then((m) => m.ConnectorsPage));
const ExtensionsPage = loadPage(() => import('./components/ExtensionsPage').then((m) => m.ExtensionsPage));
const ExternalPluginsPage = loadPage(() => import('./components/ExternalPluginsPage').then((m) => m.ExternalPluginsPage));
const LifeNowPage = loadPage(() => import('./components/LifeNowPage').then((m) => m.LifeNowPage));
const LivePage = loadPage(() => import('./components/LivePage').then((m) => m.LivePage));
const SystemWorkspace = loadPage(() => import('./components/SystemWorkspace').then((m) => m.SystemWorkspace));
const LogsPage = loadPage(() => import('./components/LogsPage').then((m) => m.LogsPage));
const MemoryPage = loadPage(() => import('./components/MemoryPage').then((m) => m.MemoryPage));
const DialoguePage = loadPage(() => import('./components/DialoguePage').then((m) => m.DialoguePage));
const PersonaPage = loadPage(() => import('./components/PersonaPage').then((m) => m.PersonaPage));
const IdentityPage = loadPage(() => import('./components/IdentityPage').then((m) => m.IdentityPage));
const SettingsHub = loadPage(() => import('./components/SettingsHub').then((m) => m.SettingsHub));
const SettingsPage = loadPage(() => import('./components/SettingsPage').then((m) => m.SettingsPage));

// Generic chat buttons always talk to Ling. The platform inbox can send as the connected account.
const webChat = routePath({ name: 'agentChat', sessionId: null });

type AuthState =
  | { status: 'loading' }
  | { status: 'anonymous' }
  | { status: 'authenticated'; user: UserInfo; testMode: boolean };

/**
 * 主区页面分发。
 *
 * 这里是**唯一**决定「哪条路由渲染哪个页面」的地方，并且刻意写成
 * `switch` + `default` 里的 `never` 赋值：`Route` 是封闭联合，新增一个
 * 路由名却忘了加 `case` 时 `pnpm exec tsc --noEmit` 会直接报错。
 *
 * 之前这里是 `<main>` 里一条三元链，尾巴兜底成 `<PersonaPage/>`：
 * `/dashboard` 漏了分支没人发现，于是总览被塞进 `<header>`、主区显示的是
 * 角色设定表单——三元链的兜底把「漏了一个分支」这个编译期错误变成了
 * 一个静默的运行时错误。
 */
export function mainPage(props: MainPageProps): ReactElement {
  const { route, user, sidebarOpen, onCloseSidebar, onTestMode, onUserChange, onLogout, onGo } = props;
  const goSystem = () => onGo(user.role === 'owner' || user.role === 'admin' ? '/logs' : '/settings');
  const goSettings = () => onGo(routePath({ name: 'settings' }));
  const goChat = () => onGo(webChat);

  switch (route.name) {
    case 'dashboard':
      return (
        <AppStatusContext.Provider value={props.appStatus ?? {}}>
          <DashboardPage
            owner={user.role === 'owner'}
            roomMemory={props.roomMemory}
            cache={props.dashboardCache}
            onOpenNow={() => onGo(routePath({ name: 'world' }))}
            onOpenChat={goChat}
            onOpenSettings={goSettings}
            onOpenRelationships={() => onGo(routePath({ name: 'relationships' }))}
            onOpenModel={() => onGo(routePath({ name: 'model' }))}
          />
        </AppStatusContext.Provider>
      );
    case 'chat':
    case 'agentChat':
      return (
        <ChatPage
          key={route.name}
          mode={route.name === 'agentChat' ? 'agent' : 'platform'}
          sessionId={route.sessionId}
          user={user}
          sidebarOpen={sidebarOpen}
          onCloseSidebar={onCloseSidebar}
          onTestMode={onTestMode}
          onOpenSettings={goSettings}
        />
      );
    case 'world':
      return <LifeNowPage onBack={goChat} liveActivity={props.liveActivity} practiceOwner={user.role === 'owner'} />;
    case 'extensions':
      return user.role === 'owner'
        ? <ExtensionsPage onBack={goSystem} siteUrl={props.siteUrl} />
        : <ForbiddenPage title="扩展与渠道" detail="扩展与渠道由所有者管理。" onGo={onGo} />;
    case 'live':
      return user.role === 'owner' && props.live ? (
        <LivePage current={props.live.data} statusError={props.live.error} refresh={props.live.refresh}
          onGo={onGo} onStop={props.onStopLive ?? (() => undefined)} />
      ) : <ForbiddenPage title="直播控制台" detail="直播控制台由所有者管理。" onGo={onGo} />;
    case 'settings':
      return <SettingsHub key={user.subject_id} onBack={user.role === 'member' ? undefined : goSystem} onOpen={onGo} />;
    case 'dialogue':
      return user.role === 'owner' ? <DialoguePage onBack={goChat} />
        : <ForbiddenPage title="对话设置" detail="对话设置由所有者管理。" onGo={onGo} />;
    case 'model':
      return <SettingsPage owner={user.role === 'owner'} onBack={goSystem} onTestMode={onTestMode} />;
    case 'memory':
      return <MemoryPage user={user} />;
    case 'memoryGraph':
      return <MemoryPage user={user} forcedTab="graph" />;
    case 'maintenance':
    case 'logs': {
      const owner = user.role === 'owner';
      if (!owner && (route.name === 'maintenance' || user.role !== 'admin')) {
        return <ForbiddenPage title="系统诊断与维护" detail={route.name === 'maintenance' ? '维护操作仅对所有者开放。' : '查看诊断需要管理员或所有者权限。'} onGo={onGo} />;
      }
      const search = typeof window === 'undefined' ? '' : window.location.search;
      const active = activeNavId(route, !owner, search);
      if (route.name === 'logs' && new URLSearchParams(search).get('view') === 'legacy') return <LogsPage />;
      const view = active === 'tests' || active === 'tasks' || active === 'events' || active === 'calls' || active === 'jobs' || active === 'messages' || active === 'performance'
        ? active : active === 'maintenance' ? 'checks' : 'overview';
      return <SystemWorkspace key={user.id + ':' + user.role + ':' + view} user={user} view={view} />;
    }
    case 'desktop':
      return user.role === 'owner' ? (
        <DesktopPage siteUrl={props.siteUrl} pending={props.appStatus?.desktopPending} />
      ) : (
        <DesktopForbiddenPage />
      );
    case 'privacy':
      return <ConsentPage onBack={goSettings} subjectId={user.subject_id} />;
    case 'account':
      return (
        <AccountPage
          username={user.username}
          owner={user.role === 'owner'}
          key={user.id}
          onBack={goSettings}
          onRenamed={(name) => onUserChange({ ...user, username: name })}
          onLogout={onLogout}
        />
      );
    case 'relationships':
      return <IdentityPage onBack={goChat} viewer={user} />;
    case 'about':
      return <AboutPage onBack={goSystem} user={user} />;
    case 'backup':
      return user.role === 'owner'
        ? <BackupRestorePage onBack={goSystem} />
        : <ForbiddenPage title="备份与恢复" detail="备份与恢复由所有者管理。" onGo={onGo} />;
    case 'connectors':
      return user.role === 'owner' ? <ConnectorsPage onBack={goSystem} />
        : <ForbiddenPage title="渠道与设备" detail="渠道与设备由所有者管理。" onGo={onGo} />;
    case 'plugins':
      return user.role === 'owner' || user.role === 'admin' ? <ExternalPluginsPage onBack={goSystem} showToolStatus={user.role === 'admin'} />
        : <ForbiddenPage title="外部插件" detail="外部插件由管理员或所有者管理。" onGo={onGo} />;
    case 'persona':
      return <PersonaPage owner={user.role === 'owner'} onBack={goChat} />;
    case 'legacyRedirect':
      return mainPage({ ...props, route: legacyRedirectTarget(route.to) });
    case 'notFound':
      return <NotFoundPage onGo={onGo} />;
    default:
      return <UnknownRoutePage route={route} onGo={onGo} />;
  }
}

function ForbiddenPage({
  title,
  detail,
  onGo,
}: {
  title: string;
  detail: string;
  onGo: (path: string) => void;
}): ReactElement {
  return (
    <section className="page page--narrow">
      <div className="state-box" role="alert">
        <AlertIcon />
        <div className="state-box__body">
          <strong>{title}</strong>
          <p className="page__hint">{detail}</p>
        </div>
        <div className="state-box__actions">
          <button type="button" className="button button--primary" onClick={() => onGo(routePath({ name: 'dashboard' }))}>
            回到总览
          </button>
          <button type="button" className="button button--ghost" onClick={() => onGo(webChat)}>
            回到聊天
          </button>
        </div>
      </div>
    </section>
  );
}

export function NotFoundPage({
  detail,
  onGo,
}: {
  detail?: string;
  onGo: (path: string) => void;
}): ReactElement {
  return (
    <div className="page page--narrow">
      <div className="state-box" role="alert" data-testid="unknown-route">
        <AlertIcon />
        <div className="state-box__body">
          <strong>无法识别的路由</strong>
          <p>
            {detail ? `这个地址（${detail}）没有对应的界面。` : '这个地址没有对应的界面。'}
          </p>
        </div>
        <div className="state-box__actions">
          <button
            type="button"
            className="button button--primary"
            data-testid="unknown-route-home"
            onClick={() => onGo(routePath({ name: 'dashboard' }))}
          >
            回到总览
          </button>
          <button
            type="button"
            className="button button--ghost"
            onClick={() => onGo(webChat)}
          >
            回到聊天
          </button>
        </div>
      </div>
    </div>
  );
}

export function UnknownRoutePage({
  route,
  onGo,
}: {
  route: never;
  onGo: (path: string) => void;
}): ReactElement {
  const unknown = route as unknown as { name?: unknown };
  return <NotFoundPage detail={String(unknown?.name ?? '未知')} onGo={onGo} />;
}

export function DesktopForbiddenPage(): ReactElement {
  return (
    <section className="page page--narrow" data-testid="desktop-forbidden">
      <h1 className="page__title">Windows 桌面任务</h1>
      <div className="state-box" role="alert">
        <AlertIcon />
        <div className="state-box__body">
          <strong>这个页面只对所有者开放</strong>
          <p>
            配对、暂停和管理电脑操作权限都需要所有者身份。
            当前账号是普通成员，接口会返回 403。
          </p>
        </div>
      </div>
    </section>
  );
}

/**
 * 启动命令里要填的 Ling 地址。
 *
 * 用当前页面的 `origin`：所有者就是从这台机器的这个地址登录的，Windows 那台
 * 电脑要访问的也是同一个地址（反代后面则由反代决定 origin）。取不到 origin
 * （SSR/静态渲染）时给空串，`launchCommand` 会显示一个占位符而不是编一个域名。
 */
export function siteUrlOf(): string {
  if (typeof window === 'undefined') return '';
  return window.location.origin;
}

export interface MainPageProps {
  route: Route;
  user: UserInfo;
  /** 聊天页的会话列表开关；由壳层持有，顶栏菜单按钮与页面共用。 */
  sidebarOpen: boolean;
  onCloseSidebar: () => void;
  onTestMode: (value: boolean) => void;
  onUserChange: (user: UserInfo) => void;
  onLogout: () => void;
  /** 关闭侧栏后再跳转；所有导航都走这里，避免某处忘了收侧栏。 */
  onGo: (path: string) => void;
  dashboardCache?: DashboardCache;
  roomMemory?: DormMemory;
  appStatus?: AppStatus;
  live?: ReturnType<typeof useCurrentLive>;
  liveActivity?: string;
  onStopLive?: () => void;
  /** 当前站点的 origin，拼配对命令里的 `--url` 用。 */
  siteUrl: string;
}

export interface AppShellProps {
  route: Route;
  user: UserInfo;
  testMode: boolean;
  onLogout: () => void;
  onTestMode: (value: boolean) => void;
  onUserChange: (user: UserInfo) => void;
}

/**
 * 版本号（底部 badge 用）。
 *
 * 读 `/v1/version` 一次；失败就退回 `null`（界面显示 `v—`）。
 * 不编一个数字：假装是版本号的占位符比空白更容易被当真。
 * 更新可用 badge 是 DESIGN §6 Step 5 的事，这里只做版本号。
 */
function useAppVersion(): string | null {
  const [version, setVersion] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    api
      .version()
      .then((info) => {
        if (!cancelled) setVersion(info.current?.trim() || null);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);
  return version;
}

/**
 * 登录后的壳层：页头（brand / 账号区）+ 左导航 + 主区。
 *
 * 单独抽成组件是为了能在 `dashboard.test.ts` 里把它渲染成 HTML，
 * 断言「总览在主区里、页头里没有」——这个缺陷此前没有任何测试能发现，
 * 因为没人能断言页头与主区各装了什么。
 *
 * 三件事收在这里，页面组件一概不碰：
 * 1. **浮层只有一片**（`useOverlay`）：导航抽屉与聊天页会话列表共用一个槽位，
 *    打开一片必然挤掉另一片，不会出现两层 scrim 叠罗汉；
 * 2. **窄屏只渲染抽屉**：≤900px 不渲染桌面 rail，避免隐藏的重复 testid；
 * 3. **离开当前页就收浮层**：路由一变（含浏览器后退）立刻关掉，不从新页面
 *    带着一层遮罩开局。
 *
 * 页头只剩 brand 与账号区（用户名 + 退出）：Step 1 的「总览 / 设置 / 生活 /
 * 角色」这四个过渡入口已在 Step 2 删除，因为它们与左导航逐项重复，而左导航是
 * 「当前页」的唯一权威来源。**一个入口都没丢**：总览/设置/人设/生活在 rail 与
 * 抽屉里，退出在桌面页头、窄屏抽屉底部（`nav-account` / `nav-logout`）。
 *
 * 账号区按同一个断点只渲染一份：桌面在页头，窄屏在抽屉。两边同时渲染会让
 * `nav-logout` 在 DOM 里出现两次（其中一个还 `display:none`），E2E 点到的可能
 * 是藏起来的那个——和 Step 1 不渲染隐藏导航项是同一个理由。
 */
export function AppShell({
  route,
  user,
  testMode,
  onLogout,
  onTestMode,
  onUserChange,
}: AppShellProps) {
  const dashboardCache = useRef<DashboardCache['current']>(null);
  const roomMemory = useRef<DormMemory>({ camera: { current: null } });
  const narrow = useNarrowLayout();
  const overlay = useOverlay();
  const nav = useNavExpanded();
  const version = useAppVersion();
  const active = activeNavId(route, user.role === 'admin', typeof window === 'undefined' ? '' : window.location.search);
  const live = useCurrentLive(user.role === 'owner', route.name === 'live');
  const owner = user.role === 'owner';
  const liveRun = live.data?.session;
  const running = liveRun && liveRun.state !== 'ended' ? liveRun : null;
  const livePresentation = running ? liveStatus(running, !live.error) : null;
  const liveActivity = livePresentation?.tone === 'live' ? livePresentation.label
    : live.data?.planned_connector_id && !live.error ? '计划直播' : undefined;
  const desktopPending = useDesktopAttention(owner);
  const [confirmLiveStop, setConfirmLiveStop] = useState<string | null>(null);
  const stopId = running?.state !== 'stopping' ? running?.id : undefined;

  useEffect(() => {
    if (!stopId) return;
    const open = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.shiftKey && event.code === 'KeyL') {
        event.preventDefault();
        setConfirmLiveStop(stopId);
      }
    };
    window.addEventListener('keydown', open);
    return () => window.removeEventListener('keydown', open);
  }, [stopId]);

  const onGo = useCallback(
    (path: string) => {
      overlay.close();
      navigate(path);
    },
    [overlay],
  );

  const onArea = useAreaNavigation(user, onGo);

  // 进入聊天页后补全首个会话地址时，用户可能已重新打开导航。
  // 切换页面或从一个具体会话切到另一个时才收起浮层。
  const isConversationPage = route.name === 'chat' || route.name === 'agentChat';
  const previousRoute = useRef(route);
  useEffect(() => {
    const previous = previousRoute.current;
    previousRoute.current = route;
    if (previous.name !== route.name || (
      (previous.name === 'chat' || previous.name === 'agentChat') &&
      isConversationPage && previous.sessionId !== null && previous.sessionId !== route.sessionId
    )) overlay.close();
  }, [route, isConversationPage, overlay.close]);

  /*
   * 旧地址重定向：`parseRoute` 只负责报告「这条旧地址该去哪」（返回
   * `{name:'legacyRedirect', to}`），**改地址栏是壳层的事**——路由表不碰
   * `history`，这样 `route.ts` 仍然是纯函数，单测可以直接断言它。
   *
   * 用 `replace` 不是 `push`：旧书签不该在后退栈里留一层，否则人点一次后退
   * 又被重定向回来，看起来像「后退键坏了」。
   *
   * 依赖是一个字符串而不是 `route` 对象：`parseRoute` 每次都新建对象，
   * 以对象做依赖会每渲染都跑一遍 effect。
   */
  const legacyTo = route.name === 'legacyRedirect' ? route.to : null;
  useEffect(() => {
    if (legacyTo) navigate(legacyTo, { replace: true });
  }, [legacyTo]);

  // 视口从窄屏拉宽（或反过来）时，抽屉不该继续占着屏幕：收掉并解锁滚动。
  useEffect(() => {
    if (!narrow && overlay.active === 'nav') overlay.close();
  }, [narrow, overlay]);

  return (
    <div className="app">
      <header className="app-header">
        {narrow ? (
          <button
            type="button"
            className="icon-button app-header__nav-toggle"
            data-testid="nav-open"
            aria-label="打开导航"
            aria-haspopup="dialog"
            aria-expanded={overlay.active === 'nav'}
            onClick={() => overlay.open('nav')}
          >
            <NavIcon />
          </button>
        ) : null}
        {/*
          聊天页的会话列表入口：aria-label 不许改（w0_browser.mjs 依赖），
          并且只在 ≤900 是真正的入口——>900 由 nav.css 隐藏（桌面上会话列表
          是常驻的一列，这个按钮点了没有可开可关的东西，见 nav.css 的说明）。
        */}
        {isConversationPage ? (
          <button
            type="button"
            className="icon-button app-header__menu"
            aria-label="打开会话列表"
            aria-expanded={overlay.active === 'session'}
            onClick={() => overlay.open('session')}
          >
            <MenuIcon />
          </button>
        ) : null}
        {/*
          brand 的 testid 从 `nav-chat` 改成 `brand-home`：原先它与左导航的
          「对话」项同名，DOM 里两个 `nav-chat` 会让任何忘了限定作用域的
          E2E 取到 brand（它是 logo，不是导航项）。改名后 `nav-chat` 只剩
          左导航/抽屉里那一处，`w0_browser` / `dashboard_browser` 同步改用
          `brand-home`（它们要的就是「点 logo 回聊天」）。
        */}
        <button
          type="button"
          data-testid="brand-home"
          className="brand"
          onClick={() => onGo(routePath({ name: 'chat', sessionId: null }))}
          aria-label="ling 首页"
        >
          <span className="brand__dot" aria-hidden="true" />
          <span className="brand__text">ling</span>
        </button>
        <button type="button" className="ghost-button app-header__chat"
          data-testid="agent-chat-entry"
          onClick={() => onGo(webChat)}>
          聊天
        </button>
        <div className="app-header__spacer" />
        <PageSearch owner={owner} admin={user.role === 'admin'} onGo={onGo} />
        {running ? <LiveHeader run={running} reachable={!live.error} onGo={() => onGo('/live')}
          onStop={() => setConfirmLiveStop(running.id)} /> : null}
        {/*
          桌面账号区：用户名 + 退出。窄屏不渲染——那里的归宿是抽屉底部的
          `nav-account`（同一个断点只出现一份 `nav-logout`）。
        */}
        {narrow ? null : (
          <div className="app-header__account">
            <span className="app-header__user">{user.display_name || user.username}</span>
            <button
              type="button"
              data-testid="nav-logout"
              className="header-link"
              onClick={onLogout}
            >
              <LogoutIcon size={15} /> 退出
            </button>
          </div>
        )}
      </header>

      {testMode ? <TestModeBanner /> : null}

      <div className="app__body">
        {narrow ? null : (
          <Sidenav
            active={active}
            onArea={onArea}
            expanded={nav.expanded}
            version={version}
            owner={owner}
            admin={user.role === 'admin'}
            liveTone={livePresentation?.tone}
            desktopPending={desktopPending}
            onToggle={nav.toggle}
            onGo={onGo}
          />
        )}
        <div className="app__column">
          <main className="app-main">
            {/* 切换页面时立即卸载旧页面，录音、轮询等资源不能等新脚本加载完才释放。 */}
            <Suspense key={route.name} fallback={<div className="page" role="status">正在打开页面…</div>}>
              {mainPage({
                route,
                user,
                dashboardCache,
                roomMemory: roomMemory.current,
                sidebarOpen: overlay.active === 'session',
                onCloseSidebar: overlay.close,
                onTestMode,
                onUserChange,
                onLogout,
                onGo,
                live,
                liveActivity,
                appStatus: { desktopPending, liveLabel: livePresentation?.label },
                siteUrl: siteUrlOf(),
                onStopLive: () => { if (stopId) setConfirmLiveStop(stopId); },
              })}
            </Suspense>
          </main>
        </div>
      </div>

      {narrow ? (
        <NavDrawer
          open={overlay.active === 'nav'}
          active={active}
          onArea={onArea}
          version={version}
          owner={owner}
          admin={user.role === 'admin'}
          liveTone={livePresentation?.tone}
          desktopPending={desktopPending}
          accountName={user.display_name || user.username}
          onClose={overlay.close}
          onGo={onGo}
          onLogout={onLogout}
        />
      ) : null}
      {running && running.id === confirmLiveStop ? <LiveStopDialog run={running}
        onClose={() => setConfirmLiveStop(null)}
        onStopped={() => { setConfirmLiveStop(null); live.refresh(); }} /> : null}
    </div>
  );
}

export default function App() {
  const route = useRoute();
  const [auth, setAuth] = useState<AuthState>({ status: 'loading' });

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setAuth({ status: 'anonymous' });
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    let cancelled = false;
    api
      .me()
      .then((me) => {
        if (!cancelled) setAuth({ status: 'authenticated', user: me.user, testMode: me.test_mode });
      })
      .catch(() => {
        if (!cancelled) setAuth({ status: 'anonymous' });
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleLogin = (response: AuthResponse) => {
    setAuth({ status: 'authenticated', user: response.user, testMode: response.test_mode });
    // 登录后先给总览，而不是直接把聊天框推到人脸上
    navigate('/dashboard');
  };

  const handleLogout = useCallback(() => {
    void api
      .logout()
      .catch(() => undefined)
      .finally(() => {
        setAuth({ status: 'anonymous' });
        navigate('/dashboard');
      });
  }, []);

  const handleTestMode = useCallback((value: boolean) => {
    setAuth((current) =>
      current.status === 'authenticated' && current.testMode !== value
        ? { ...current, testMode: value }
        : current,
    );
  }, []);

  const handleUserChange = useCallback((user: UserInfo) => {
    setAuth((current) => (current.status === 'authenticated' ? { ...current, user } : current));
  }, []);

  if (auth.status === 'loading') {
    return (
      <div className="splash">
        <span className="spinner" aria-hidden="true" />
        <span>ling 正在醒来…</span>
      </div>
    );
  }

  if (auth.status === 'anonymous') {
    return <LoginView onSuccess={handleLogin} />;
  }

  // 首次安装的随机口令还没改：整页接管，不给任何绕过入口。
  // 后端也会在改密前对所有 /v1/auth/* 之外的请求返回 403，这里是同一件事的两侧。
  if (auth.user.must_change_password) {
    return (
      <ChangePasswordView
        username={auth.user.username}
        onSuccess={() => {
          setAuth({
            status: 'authenticated',
            user: { ...auth.user, must_change_password: false },
            testMode: auth.testMode,
          });
        }}
        onLogout={() => {
          void api.logout().catch(() => undefined);
          setAuth({ status: 'anonymous' });
        }}
      />
    );
  }

  return (
    <AppShell
      key={JSON.stringify([auth.user.id, auth.user.subject_id, auth.user.role])}
      route={route}
      user={auth.user}
      testMode={auth.testMode}
      onLogout={handleLogout}
      onTestMode={handleTestMode}
      onUserChange={handleUserChange}
    />
  );
}
