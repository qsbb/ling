// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { activeNavId, Sidenav, useAreaNavigation } from './components/Navigation';
import { navigate, onNavigationAttempt, useRoute } from './route';

function Menu({ id = 'a', role = 'owner' }: { id?: string; role?: string }) {
  const user = { id, role, subject_id: id, username: id, display_name: id };
  const onArea = useAreaNavigation(user, navigate);
  const active = activeNavId(useRoute(), role === 'admin', location.search);
  return <Sidenav active={active} expanded owner={role === 'owner'} admin={role === 'admin'}
    version={null} onToggle={() => {}} onGo={navigate} onArea={onArea} />;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  history.replaceState(null, '', '/');
  sessionStorage.clear();
});

const click = (id: string) => fireEvent.click(screen.getByTestId('nav-' + id));
const path = () => location.pathname + location.search;

it('首次开系统进概览，返回保留会话和日志子页，不保存搜索内容、关联编号或重复入栈', () => {
  history.replaceState(null, '', '/s/session-a');
  render(<Menu />);
  click('system');
  expect(path()).toBe('/logs');
  expect(screen.queryByTestId('nav-events')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '排查与日志' }));
  click('events');
  act(() => navigate('/logs?view=events&mode=history&q=private-word&trace_id=private-id'));
  const length = history.length;
  click('system');
  expect(history.length).toBe(length);
  expect(path()).toContain('q=private-word');
  click('daily');
  expect(path()).toBe('/s/session-a');
  click('system');
  expect(path()).toBe('/logs?view=events&mode=history');
  expect(screen.getByTestId('nav-events').getAttribute('aria-current')).toBe('page');
  expect(JSON.stringify(sessionStorage)).not.toContain('private-');
});

it('切换账号、权限变更或过期地址都不会恢复无权打开的目的地', () => {
  history.replaceState(null, '', '/settings/maintenance?view=tasks');
  const { rerender } = render(<Menu />);
  click('daily');
  expect(path()).toBe('/dashboard');
  rerender(<Menu id="another" />);
  click('system');
  expect(path()).toBe('/logs');
  click('daily');
  sessionStorage.setItem('ling.nav.a.admin.system', '/settings/maintenance?view=tasks');
  rerender(<Menu role="admin" />);
  click('system');
  expect(path()).toBe('/logs');
  expect(screen.queryByRole('button', { name: '系统维护' })).toBeNull();
  click('daily');
  sessionStorage.setItem('ling.nav.a.member.system', 'https://example.invalid/');
  rerender(<Menu role="member" />);
  click('system');
  expect(path()).toBe('/settings');
  expect(screen.queryByTestId('nav-logs')).toBeNull();
  click('daily');
  rerender(<Menu />);
  click('system');
  expect(path()).toBe('/settings/maintenance?view=tasks');
});

it('禁止网页存储仍可切换，未保存提醒取消时不改变页面与菜单', () => {
  vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw Error('blocked'); });
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw Error('blocked'); });
  history.replaceState(null, '', '/world?tab=rhythm');
  render(<Menu />);
  const blocked = vi.fn();
  const release = onNavigationAttempt(blocked);
  try {
    click('system');
    expect(blocked).toHaveBeenCalledOnce();
    expect(path()).toBe('/world?tab=rhythm');
    expect(screen.getByTestId('nav-daily').getAttribute('aria-pressed')).toBe('true');
  } finally {
    release();
  }
  click('system');
  click('daily');
  expect(path()).toBe('/world?tab=rhythm');
});

it.each([
  ['/dashboard?view=apps', 'apps'],
  ['/dashboard?view=apps&app=bilibili', 'apps'],
  ['/dashboard?view=room&app=phone', 'dashboard'],
  ['/dashboard?view=room&app=bilibili&from=phone', 'dashboard'],
  ['/live', 'apps'],
  ['/desktop?tab=computer', 'apps'],
])('日常分区恢复 %s 并高亮正确入口', (href, active) => {
  history.replaceState(null, '', href);
  render(<Menu />);
  click('system');
  click('daily');
  expect(path()).toBe(href);
  expect(screen.getByTestId('nav-' + active).getAttribute('aria-current')).toBe('page');
  click('apps');
  expect(path()).toBe('/dashboard?view=apps');
  click('dashboard');
  expect(path()).toBe('/dashboard');
  expect(screen.getByTestId('nav-dashboard').getAttribute('aria-current')).toBe('page');
});

it.each([
  ['/live', '/dashboard'],
  ['/desktop?tab=computer', '/dashboard'],
  ['/dashboard?view=apps&app=bilibili', '/dashboard?view=apps'],
  ['/dashboard?view=apps&app=private-word', '/dashboard?view=apps'],
  ['/dashboard?view=room&app=desktop', '/dashboard?view=room'],
  ['/dashboard?view=apps&app=qq&from=phone', '/dashboard?view=apps&app=qq'],
  ['/dashboard?view=room&app=qq&from=phone', '/dashboard?view=room&app=qq&from=phone'],
  ['/dashboard?view=room&app=qq&from=private-word', '/dashboard?view=room&app=qq'],
  ['/dashboard?view=room&app=web&from=phone', '/dashboard?view=room&app=web'],
])('成员切换分区只保留有权访问的应用子页 %s', (href, allowed) => {
  history.replaceState(null, '', '/settings');
  sessionStorage.setItem('ling.nav.a.member.daily', href);
  render(<Menu role="member" />);
  click('daily');
  expect(path()).toBe(allowed);
});
