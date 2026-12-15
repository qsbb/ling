// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { WorldExtrasPanel } from './components/WorldExtrasPanel';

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
