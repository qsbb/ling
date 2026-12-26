// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { PrivateDrafts } from './components/PrivateDrafts';
import { WorldExtrasPanel } from './components/WorldExtrasPanel';
import { privateSourcesChanged } from './privateWorks';

const path = '/v1/life/drafts';
const first = { activity_id: 'a', version: 3, title: '雨夜', state: 'completed', started_at: null };
const second = { ...first, activity_id: 'b', title: '河边' };
const rain = '雨落在了屋檐上。';
const river = '河岸的白鹭抬起头。';

function deferred() {
  let send!: (value: Response) => void;
  const promise = new Promise<Response>(resolve => { send = resolve; });
  return { promise, send };
}

function fixture() {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  vi.stubGlobal('BroadcastChannel', undefined);
  const calls: string[] = [];
  const api = {
    calls,
    list: async () => Response.json([first, second]),
    body: async (url: string) => Response.json({ text: url.includes('/a?') ? rain : river }),
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    if (!url.startsWith(path)) return new Response(null, { status: 404 });
    expect(init.cache).toBe('no-store');
    calls.push(url);
    return url === path ? api.list() : api.body(url);
  }));
  return api;
}

async function open() {
  fireEvent.click(screen.getByText('试写的私稿'));
  await screen.findByText('雨夜');
}

function read(title: string) {
  const row = screen.getByText(title).closest('article')!;
  fireEvent.click(within(row).getByText('阅读私稿'));
}

const tick = () => act(() => vi.advanceTimersByTimeAsync(5000));
const focus = () => act(async () => { window.dispatchEvent(new Event('focus')); });

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('阅读中只复查清单，重排和撤销邀请不换稿，远端改版后收起旧正文', async () => {
  const api = fixture();
  render(<StrictMode><PrivateDrafts /></StrictMode>);
  expect(api.calls).toHaveLength(0);
  await open();
  read('雨夜');
  const paper = await screen.findByText(rain);
  api.list = async () => Response.json([second, first]);
  await tick();
  await act(async () => privateSourcesChanged('access'));
  expect(api.calls).toEqual([path, path + '/a?version=3', path]);
  expect(screen.getByText(rain)).toBe(paper);
  api.list = async () => Response.json([{ ...first, version: 4, title: '雨后' }]);
  await tick();
  expect(screen.queryByText(rain)).toBeNull();
  expect(screen.queryByText('雨夜')).toBeNull();
  expect(screen.getByText('雨后')).toBeTruthy();
  expect(api.calls.filter(url => url.includes('?version'))).toHaveLength(1);
  read('雨后');
  await screen.findByText(rain);
  expect(api.calls.at(-1)).toBe(path + '/a?version=4');
  fireEvent.click(screen.getByText('试写的私稿'));
  await waitFor(() => expect(screen.queryByText('雨后')).toBeNull());
  const count = api.calls.length;
  await focus();
  await act(() => vi.advanceTimersByTimeAsync(61_000));
  expect(api.calls).toHaveLength(count);
});

it('退到后台收起题名和正文，回来只读获准的同一版本', async () => {
  const api = fixture();
  const hidden = vi.spyOn(document, 'hidden', 'get');
  const visibility = async (value: boolean) => {
    hidden.mockReturnValue(value);
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
  };
  render(<PrivateDrafts />);
  await open();
  read('雨夜');
  const paper = await screen.findByText(rain);
  await visibility(true);
  expect(screen.queryByText(rain)).toBeNull();
  expect(screen.queryByText('雨夜')).toBeNull();
  await tick();
  await focus();
  expect(api.calls).toHaveLength(2);
  await visibility(false);
  expect(await screen.findByText(rain)).not.toBe(paper);
  expect(api.calls).toEqual([path, path + '/a?version=3', path, path + '/a?version=3']);
  await visibility(true);
  api.list = async () => Response.json([second]);
  await visibility(false);
  expect(screen.getByText('河边')).toBeTruthy();
  expect(screen.queryByText(rain)).toBeNull();
  expect(api.calls.at(-1)).toBe(path);
});

it.each([403, 503, 200])('重新聚焦时清单异常（%s），收起旧稿并允许手动重试', async status => {
  const api = fixture();
  render(<PrivateDrafts />);
  await open();
  read('雨夜');
  await screen.findByText(rain);
  const success = api.list;
  api.list = async () => status === 200 ? Response.json([{ activity_id: 'a' }]) : new Response(null, { status });
  await focus();
  expect(screen.queryByText(rain)).toBeNull();
  expect(screen.queryByText('雨夜')).toBeNull();
  expect(screen.getByText(status === 403 ? '当前账号无法查看私稿。' : '私稿列表暂时无法读取，请稍后刷新。')).toBeTruthy();
  api.list = success;
  fireEvent.click(screen.getByText('刷新私稿'));
  await screen.findByText('雨夜');
  expect(screen.queryByText(rain)).toBeNull();
  read('河边');
  await screen.findByText(river);
});

it.each([200, 503])('正文异常（%s）时可重新点开，收起后只定时复查清单', async status => {
  const api = fixture();
  const valid = api.body;
  api.body = async () => Response.json({}, { status });
  render(<PrivateDrafts />);
  await open();
  read('雨夜');
  await screen.findByText('私稿暂时无法打开，请稍后重试。');
  fireEvent.click(screen.getByText('收起私稿'));
  api.body = valid;
  read('雨夜');
  await screen.findByText(rain);
  fireEvent.click(screen.getByText('收起私稿'));
  const size = api.calls.length;
  api.list = async () => Response.json([]);
  await tick();
  expect(api.calls).toHaveLength(size);
  await act(() => vi.advanceTimersByTimeAsync(55_000));
  expect(api.calls.slice(size)).toEqual([path]);
  expect(screen.queryByText('雨夜')).toBeNull();
});

it('换稿后旧正文不能覆盖，撤销后迟到的清单也不能重新挂回', async () => {
  const api = fixture();
  const oldBody = deferred(), oldList = deferred();
  api.body = async url => url.includes('/a?') ? oldBody.promise : Response.json({ text: river });
  render(<PrivateDrafts />);
  await open();
  await act(async () => read('雨夜'));
  expect(api.calls.at(-1)).toBe(path + '/a?version=3');
  read('河边');
  const paper = await screen.findByText(river);
  await act(async () => oldBody.send(Response.json({ text: rain })));
  expect(screen.getByText(river)).toBe(paper);
  expect(screen.queryByText(rain)).toBeNull();
  api.list = async () => oldList.promise;
  await tick();
  expect(api.calls.at(-1)).toBe(path);
  api.list = async () => Response.json([]);
  await act(async () => privateSourcesChanged());
  expect(screen.queryByText(river)).toBeNull();
  await act(async () => oldList.send(Response.json([first, second])));
  expect(screen.getByText('暂时没有可查看的私稿。')).toBeTruthy();
  expect(screen.queryByText('河边')).toBeNull();
});

it('另一端在取阅途中撤回稿件，轮询查不到后旧正文迟到也不显示', async () => {
  const api = fixture();
  const pending = deferred();
  api.body = async () => pending.promise;
  render(<PrivateDrafts />);
  await open();
  await act(async () => read('雨夜'));
  expect(api.calls.at(-1)).toBe(path + '/a?version=3');
  api.list = async () => Response.json([second]);
  await tick();
  await act(async () => pending.send(Response.json({ text: rain })));
  expect(screen.queryByText('雨夜')).toBeNull();
  expect(screen.queryByText(rain)).toBeNull();
  expect(screen.getByText('河边')).toBeTruthy();
});

it('移除所有者身份后取消旧请求，重新切换身份不继承选中的稿件', async () => {
  const api = fixture();
  const pending = deferred();
  api.body = async () => pending.promise;
  const { rerender } = render(<WorldExtrasPanel practiceOwner />);
  await open();
  await act(async () => read('雨夜'));
  expect(api.calls.at(-1)).toBe(path + '/a?version=3');
  rerender(<WorldExtrasPanel />);
  const count = api.calls.length;
  await focus();
  await act(async () => pending.send(Response.json({ text: rain })));
  expect(api.calls).toHaveLength(count);
  expect(screen.queryByText('试写的私稿')).toBeNull();
  api.list = async () => Response.json([second]);
  rerender(<WorldExtrasPanel practiceOwner />);
  fireEvent.click(screen.getByText('试写的私稿'));
  await screen.findByText('河边');
  expect(screen.queryByText('雨夜')).toBeNull();
  expect(screen.queryByText(rain)).toBeNull();
});
