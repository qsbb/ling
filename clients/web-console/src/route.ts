import { useSyncExternalStore } from 'react';
import type { SessionRecord } from './types';

/** 路由、已读游标和列表角标共用同一条渠道边界。 */
export function sessionMode(session: SessionRecord): 'agent' | 'platform' {
  return (session.channel ?? 'web') === 'web' ? 'agent' : 'platform';
}

export type Route =
  | { name: 'dashboard' }
  | { name: 'chat'; sessionId: string | null }
  | { name: 'agentChat'; sessionId: string | null }
  | { name: 'world' }
  | { name: 'extensions' }
  | { name: 'live' }
  | { name: 'settings' }
  | { name: 'model' }
  | { name: 'dialogue' }
  | { name: 'memory' }
  | { name: 'memoryGraph' }
  | { name: 'privacy' }
  | { name: 'persona' }
  | { name: 'relationships' }
  | { name: 'account' }
  | { name: 'about' }
  | { name: 'backup' }
  | { name: 'connectors' }
  | { name: 'plugins' }
  | { name: 'logs' }
  | { name: 'maintenance' }
  | { name: 'desktop' }
  | { name: 'legacyRedirect'; to: string }
  | { name: 'notFound' };

export const LEGACY_REDIRECTS: Readonly<Record<string, string>> = {
  '/settings/memory': '/memory?tab=settings',
  '/settings/life': '/world?tab=rhythm',
  '/settings/identity': '/relationships',
};

export function parseRoute(href: string): Route {
  const [pathname = '', query] = href.split('?');
  const path = pathname.replace(/\/+$/, '') || '/';
  const redirected = LEGACY_REDIRECTS[path];
  if (redirected) return { name: 'legacyRedirect', to: redirected };
  if (path === '/') return { name: 'chat', sessionId: null };
  if (path === '/chat') return { name: 'agentChat', sessionId: null };
  if (path === '/dashboard') return { name: 'dashboard' };
  if (path === '/world' || path === '/life') return { name: 'world' };
  if (path === '/extensions') return { name: 'extensions' };
  if (path === '/live') return { name: 'live' };
  if (path === '/memory/graph') return { name: 'memoryGraph' };
  if (path === '/memory') return { name: 'memory' };
  if (path === '/settings/model') return { name: 'model' };
  if (path === '/settings/privacy') return { name: 'privacy' };
  if (path === '/settings/about') return { name: 'about' };
  if (path === '/settings/backup-restore') return { name: 'backup' };
  if (path === '/settings/connectors') return { name: 'connectors' };
  if (path === '/settings/plugins') return { name: 'plugins' };
  if (path === '/settings') return { name: 'settings' };
  if (path === '/settings/dialogue') return { name: 'dialogue' };
  if (path === '/persona') {
    const tab = new URLSearchParams(query).get('tab');
    if (tab === 'dialogue') return { name: 'legacyRedirect', to: '/settings/dialogue' };
    if (tab === 'expressions') return { name: 'legacyRedirect', to: '/settings/dialogue?tab=expressions' };
    return { name: 'persona' };
  }
  if (path === '/relationships') return { name: 'relationships' };
  if (path === '/settings/maintenance') return { name: 'maintenance' };
  if (path === '/logs') return { name: 'logs' };
  if (path === '/desktop') return { name: 'desktop' };
  if (path === '/settings/account') return { name: 'account' };
  const match = /^\/(s|chat)\/([^/]+)$/.exec(path);
  if (match && match[2]) {
    const name = match[1] === 'chat' ? 'agentChat' : 'chat';
    try {
      return { name, sessionId: decodeURIComponent(match[2]) };
    } catch {
      return { name, sessionId: match[2] };
    }
  }
  return { name: 'notFound' };
}

export function legacyRedirectTarget(to: string): Route {
  const path = to.split('?')[0] ?? '/';
  const route = parseRoute(path);
  return route.name === 'legacyRedirect' ? { name: 'notFound' } : route;
}

export function routePath(route: Route): string {
  switch (route.name) {
    case 'dashboard':
      return '/dashboard';
    case 'world':
      return '/world';
    case 'extensions':
      return '/extensions';
    case 'live':
      return '/live';
    case 'settings':
      return '/settings';
    case 'dialogue':
      return '/settings/dialogue';
    case 'model':
      return '/settings/model';
    case 'memory':
      return '/memory';
    case 'memoryGraph':
      return '/memory/graph';
    case 'privacy':
      return '/settings/privacy';
    case 'persona':
      return '/persona';
    case 'relationships':
      return '/relationships';
    case 'account':
      return '/settings/account';
    case 'about':
      return '/settings/about';
    case 'backup':
      return '/settings/backup-restore';
    case 'connectors':
      return '/settings/connectors';
    case 'plugins':
      return '/settings/plugins';
    case 'maintenance':
      return '/settings/maintenance';
    case 'logs':
      return '/logs';
    case 'desktop':
      return '/desktop';
    case 'agentChat':
      return route.sessionId ? `/chat/${encodeURIComponent(route.sessionId)}` : '/chat';
    case 'chat':
      return route.sessionId ? `/s/${encodeURIComponent(route.sessionId)}` : '/';
    case 'legacyRedirect':
      return route.to;
    case 'notFound':
      throw new Error('notFound 路由没有可导航的 URL');
  }
}

// 先处理浏览器的历史跳转，再通知 React。若先通知订阅者，旧编辑器会在
// 同一事件内卸载，未保存提示和它的监听器也会随之消失。
let guardedHref: string | undefined;
let allowSamePage = false;
let subscribers = 0;
function checkHistory(event: PopStateEvent) {
  if (!event.isTrusted || !guardedHref || guardedHref === window.location.href) return;
  if (allowSamePage && new URL(guardedHref).pathname === window.location.pathname) {
    guardedHref = window.location.href;
    return;
  }
  event.stopImmediatePropagation();
  window.history.pushState(null, '', guardedHref);
  // 目标现在是前一条历史。放弃改动后编辑器解除守卫，再回到这条记录。
  window.dispatchEvent(new CustomEvent('ling:before-navigate', {
    cancelable: true, detail: () => window.history.back(),
  }));
}

function subscribe(callback: () => void): () => void {
  if (subscribers++ === 0) window.addEventListener('popstate', checkHistory, true);
  window.addEventListener('popstate', callback);
  return () => {
    window.removeEventListener('popstate', callback);
    if (--subscribers === 0) window.removeEventListener('popstate', checkHistory, true);
  };
}

function getSnapshot(): string {
  return `${window.location.pathname}${window.location.search}`;
}

export function useRoute(): Route {
  const location = useSyncExternalStore(subscribe, getSnapshot, () => '/');
  return parseRoute(location);
}

export function useLocationHref(): string {
  return useSyncExternalStore(subscribe, getSnapshot, () => '/');
}

/** 设置编辑器可先在原位提示，确认后才执行同一次导航。 */
export function onNavigationAttempt(guard: (proceed: () => void) => void, allowTabs = false) {
  const intercept = (event: Event) => {
    event.preventDefault();
    guard((event as CustomEvent<() => void>).detail);
  };
  guardedHref = window.location.href;
  allowSamePage = allowTabs;
  window.addEventListener('ling:before-navigate', intercept);
  return () => {
    guardedHref = undefined;
    allowSamePage = false;
    window.removeEventListener('ling:before-navigate', intercept);
  };
}

type VisitOptions = { replace?: boolean; state?: Record<string, string> };

export function navigate(path: string, options: VisitOptions = {}): void {
  const proceed = () => visit(path, options);
  if (allowSamePage && new URL(path, window.location.href).pathname === window.location.pathname) {
    proceed();
    guardedHref = window.location.href;
    return;
  }
  const event = new CustomEvent('ling:before-navigate', { cancelable: true, detail: proceed });
  if (window.dispatchEvent(event)) proceed();
}

function visit(path: string, options: VisitOptions) {
  if (options.replace) {
    window.history.replaceState(options.state ?? null, '', path);
  } else {
    window.history.pushState(options.state ?? null, '', path);
  }
  window.dispatchEvent(new PopStateEvent('popstate'));
}
