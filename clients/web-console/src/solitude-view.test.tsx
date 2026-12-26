// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { WorldExtrasPanel } from './components/WorldExtrasPanel';
import { privateSourcesChanged } from './privateWorks';

const root = '/v1/life/reflection';
const thought = { activity_id: 'draft-a', kind: 'question', text: '为什么走动时反而能想到结尾？' };

function serve(changed = false) {
  const history: RequestInit[] = [];
  let value: typeof thought | null = thought;
  vi.stubGlobal('fetch', vi.fn(async (input: string, init: RequestInit) => {
    if (!input.startsWith(root)) return new Response(null, { status: 404 });
    history.push(init);
    if (input === root) return Response.json(value);
    if (input !== root + '/clear' || init.method !== 'POST') return new Response(null, { status: 405 });
    if (changed) {
      value = { ...thought, text: '后来，我想写一段关于雨的故事。' };
      return Response.json({}, { status: 409 });
    }
    value = null;
    return new Response(null, { status: 204 });
  }));
  return history;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it('reads only in the expanded owner section and clears just the confirmed revision', async () => {
  const history = serve();
  const { rerender } = render(<WorldExtrasPanel />);
  expect(screen.queryByText('独处时的想法')).toBeNull();
  rerender(<WorldExtrasPanel practiceOwner />);
  const heading = screen.getByText('独处时的想法');
  expect(history).toHaveLength(0);
  fireEvent.click(heading);
  await screen.findByText(thought.text);
  expect(history[0]?.cache).toBe('no-store');
  fireEvent.click(heading);
  await waitFor(() => expect(screen.queryByText(thought.text)).toBeNull());
  fireEvent.click(heading);
  const clear = await screen.findByText('清除独处想法');
  expect(history).toHaveLength(2);
  const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValue(true);
  fireEvent.click(clear);
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining('保留'));
  expect(history).toHaveLength(2);
  fireEvent.click(clear);
  await screen.findByText('已清除独处想法和疑问。');
  expect(JSON.parse(String(history[2]?.body))).toEqual({ expected_activity_id: thought.activity_id });
  expect(screen.queryByText(thought.text)).toBeNull();
  fireEvent.click(screen.getByText('刷新想法'));
  await screen.findByText('暂时没有可查看的想法。');
});

it('drops stale text and asks for a new choice on conflict, never resubmitting automatically', async () => {
  const history = serve(true);
  render(<WorldExtrasPanel practiceOwner />);
  fireEvent.click(screen.getByText('独处时的想法'));
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  fireEvent.click(await screen.findByText('清除独处想法'));
  await screen.findByText('内容已变化，请刷新后重新确认。');
  expect(screen.queryByText(thought.text)).toBeNull();
  fireEvent.click(screen.getByText('刷新想法'));
  await screen.findByText('后来，我想写一段关于雨的故事。');
  expect(history.filter((item) => item.method === 'POST')).toHaveLength(1);
});

it('私稿只在所有者展开后读取，过期稿号不能替换为另一版', async () => {
  const seen: string[] = [];
  let available = true;
  vi.stubGlobal('fetch', vi.fn(async (path: string, init: RequestInit) => {
    if (!path.startsWith('/v1/life/drafts')) return new Response(null, { status: 404 });
    expect(init.cache).toBe('no-store');
    seen.push(path);
    if (path === '/v1/life/drafts') return Response.json(available
      ? [{activity_id: 'cup', version: 3, state: 'paused', title: '缺口瓷杯', started_at: null}] : []);
    available = false;
    return new Response(null, {status: 404});
  }));
  const {rerender} = render(<WorldExtrasPanel />);
  expect(screen.queryByText('试写的私稿')).toBeNull();
  rerender(<WorldExtrasPanel practiceOwner />);
  expect(seen).toHaveLength(0);
  fireEvent.click(screen.getByText('试写的私稿'));
  await screen.findByText('缺口瓷杯');
  expect(seen).toEqual(['/v1/life/drafts']);
  fireEvent.click(screen.getByText('阅读私稿'));
  await screen.findByText('暂时没有可查看的私稿。');
  expect(screen.queryByText('缺口瓷杯')).toBeNull();
  expect(seen).toEqual(['/v1/life/drafts', '/v1/life/drafts/cup?version=3', '/v1/life/drafts']);
});

it('来源更正后即使原来请求的正文才到达也不会展示', async () => {
  vi.stubGlobal('BroadcastChannel', undefined);
  let reply!: (value: Response) => void;
  const response = new Promise<Response>(resolve => { reply = resolve; });
  let available = true;
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/v1/life/drafts') return Response.json(available
      ? [{activity_id: 'lamp', version: 1, state: 'completed', title: '灯罩上的星', started_at: null}] : []);
    if (path.endsWith('/drafts/lamp?version=1')) return response;
    return new Response(null, {status: 404});
  }));
  render(<WorldExtrasPanel practiceOwner />);
  fireEvent.click(screen.getByText('试写的私稿'));
  fireEvent.click(await screen.findByText('阅读私稿'));
  await screen.findByText('正在核对稿件…');
  available = false;
  await act(async () => privateSourcesChanged());
  await screen.findByText('暂时没有可查看的私稿。');
  await act(async () => reply(Response.json({text:'旧版结尾'})));
  expect(screen.queryByText('灯罩上的星')).toBeNull();
  expect(screen.queryByText('旧版结尾')).toBeNull();
});
