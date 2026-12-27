// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { GistControls, GistEditor } from './components/memory/GistEditor';
import { MemoryRecallDebugger } from './components/MemoryRecallDebugger';
import type { GistDetail, GistHistory } from './types';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const windows = [
  { id: 'w1', title: '旅行', channel: 'web' },
  { id: 'w2', title: '图书馆', channel: 'web' },
];
const model = { model_id: 'example', destination: 'model.example', model_ref: 'v1' };
const preview = (id?: string): GistHistory => ({
  state: 'idle', queued: 0, skipped: 0, messages: 8, eligible: id ? 11 : 8,
  imports: {
    eligible: id ? 3 : 0, covered: 4, needs_window: id ? 0 : 3, needs_model: 2,
    windows, window_id: id || null, model, model_characters: 2087, scope_ref: id ? 'set-' + id : null, section_length: 2000,
  },
});

async function openHistory() {
  vi.spyOn(api, 'gistHistory').mockImplementation(async (_, id) => preview(id));
  const start = vi.spyOn(api, 'controlHistory').mockResolvedValue({
    state: 'running', run: 'job', queued: 0, skipped: 0,
  });
  render(<GistControls onReload={vi.fn()} pending={0} />);
  fireEvent.click(screen.getByText('整理旧记录'));
  fireEvent.change(await screen.findByLabelText('整理范围'), { target: { value: 'imports' } });
  expect(screen.queryByText(/开始整理/)).toBeNull();
  fireEvent.change(screen.getByLabelText('接续到私聊'), { target: { value: 'w1' } });
  await screen.findByText(/model.example/);
  return start;
}

it('选中导入记录时默认只处理短摘要，切换窗口后之前的模型同意不再有效', async () => {
  const start = await openHistory();
  expect(screen.getByText('开始整理 3 条')).toBeTruthy();
  fireEvent.click(screen.getByRole('checkbox'));
  expect(screen.getByText('开始整理 5 条')).toBeTruthy();
  fireEvent.change(screen.getByLabelText('接续到私聊'), { target: { value: 'w2' } });
  fireEvent.click(await screen.findByText('开始整理 3 条'));
  await screen.findByText(/分批整理中/);
  expect(start).toHaveBeenCalledExactlyOnceWith('start', undefined, { scope: 'imports', window_id: 'w2' });
});

it('显式同意后提交所选窗口、模型和预览范围', async () => {
  const start = await openHistory();
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.click(screen.getByText('开始整理 5 条'));
  await screen.findByText(/分批整理中/);
  expect(start).toHaveBeenCalledExactlyOnceWith('start', undefined, {
    scope: 'imports', window_id: 'w1', scope_ref: 'set-w1', model_ref: 'v1', allow_model_transfer: true,
  });
});

const entry: GistDetail = {
  kind: 'archive', id: 'old', revision: 3, title: '雨后', gist: '在水里看到了路灯的倒影。',
  edited: false, muted: false, source_count: 1, detail: null, can_review: true,
};

it('核对旧摘要按 Unicode 码点标出依据，遗忘使用对应来源位置和影响票据', async () => {
  const item = { ...entry, kind: 'period' as const, relation: 'update' as const, source_count: 2, archive_positions: [1] };
  vi.spyOn(api, 'gistSource').mockResolvedValue({
    role: 'archive', text: '🐾雨后路灯倒影。', span: [3, 7], source: 'astrbot_livingmemory', at: '2026-08-08T12:00:00Z',
  });
  const impact = vi.spyOn(api, 'gistImpact').mockResolvedValue({ ticket: 't1', turns: 0, events: 3, shares: 0 });
  const change = vi.spyOn(api, 'changeGist').mockResolvedValue(undefined);
  const reload = vi.fn();
  render(<GistEditor item={item} onChanged={reload} />);
  expect(screen.getByText('核对原话 1')).toBeTruthy();
  fireEvent.click(screen.getByText('核对旧摘要 2'));
  expect((await screen.findByText('路灯倒影')).tagName).toBe('MARK');
  expect(screen.getByText(/LivingMemory/)).toBeTruthy();
  fireEvent.click(screen.getByText('忘掉这条来源'));
  fireEvent.click(await screen.findByText('确认忘掉'));
  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  expect(impact).toHaveBeenCalledExactlyOnceWith(item, 'forget', 1);
  expect(change).toHaveBeenCalledExactlyOnceWith(item, { action: 'forget', ticket: 't1', position: 1 });
});

it('只有确认后才把两段大意交给展示的模型核对', async () => {
  const other = { id: 'new', title: '取景', revision: 5, gist: '在美术社画明信片。', kind: 'live' as const };
  const find = vi.spyOn(api, 'comparableGists').mockResolvedValue({ items: [other], model });
  const submit = vi.spyOn(api, 'reviewGists').mockResolvedValue({ state: 'pending' });
  render(<GistEditor item={entry} onChanged={vi.fn()} />);
  expect(find).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('和另一段经历一起整理'));
  fireEvent.change(await screen.findByLabelText('选择另一段经历'), { target: { value: 'new' } });
  expect(screen.getByText(other.gist)).toBeTruthy();
  expect(screen.getByText(/model.example/)).toBeTruthy();
  expect(submit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('确认发送并整理'));
  await screen.findByText(/已排队/);
  expect(submit).toHaveBeenCalledExactlyOnceWith(entry, other, model.model_ref);
  expect(screen.queryByText('确认发送并整理')).toBeNull();
});

it('可在核对来源后分开保留误合并的经历，取消时不更改', async () => {
  const change = vi.spyOn(api, 'changeGist').mockResolvedValue(undefined);
  const reload = vi.fn();
  const pair = { ...entry, kind: 'period' as const, relation: 'merge' as const, can_review: false };
  const { rerender } = render(<GistEditor item={pair} onChanged={reload} />);
  expect(screen.queryByText('分开保留')).toBeNull();
  const item = { ...pair, can_unmerge: true };
  rerender(<GistEditor item={item} onChanged={reload} />);
  fireEvent.click(screen.getByText('分开保留'));
  expect(screen.getByText(/恢复整理前的两段经历/)).toBeTruthy();
  fireEvent.click(screen.getByText('取消'));
  expect(change).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('分开保留'));
  fireEvent.click(screen.getByText('确认分开'));
  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  expect(change).toHaveBeenCalledExactlyOnceWith(item, { action: 'unmerge' });
});

it('保留所选的对照记录，区分排队、未完成和没有关联，刷新不会重发', async () => {
  const item = { id: 'e', title: '旧书店', revision: 2, gist: '喜欢门外的银杏。', kind: 'live' as const };
  const page = (review_state: 'pending' | 'interrupted' | 'empty') => ({ model, items: [{ ...item, review_state }] });
  vi.spyOn(api, 'comparableGists')
    .mockResolvedValueOnce(page('pending'))
    .mockResolvedValueOnce(page('interrupted'))
    .mockResolvedValueOnce(page('empty'));
  const send = vi.spyOn(api, 'reviewGists').mockResolvedValue({ state: 'pending' });
  const reload = vi.fn();
  render(<GistEditor item={entry} onChanged={reload} />);
  fireEvent.click(screen.getByText('和另一段经历一起整理'));
  fireEvent.change(await screen.findByLabelText('选择另一段经历'), { target: { value: item.id } });
  fireEvent.click(screen.getByText('刷新整理结果'));
  await screen.findByText(/上次整理未完成/);
  expect(send).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('确认发送并整理'));
  fireEvent.click(await screen.findByText('刷新整理结果'));
  await screen.findByText(/没有足够依据建立关联/);
  expect(screen.getByText(item.gist)).toBeTruthy();
  expect(screen.queryByText('确认发送并整理')).toBeNull();
  expect(send).toHaveBeenCalledExactlyOnceWith(entry, expect.objectContaining({ id: 'e' }), model.model_ref);
  expect(reload).not.toHaveBeenCalled();
});

it('仅在本人私聊场景传递窗口，切到群聊清掉私聊结果', async () => {
  vi.spyOn(api, 'recallWindows').mockResolvedValue({ windows: windows.slice(0, 1), gist_mode: 'active', budget: 3 });
  const run = vi.fn().mockResolvedValue({ hits: [], rendered_evidence: '模拟窗口的旧摘要' });
  render(<MemoryRecallDebugger onRun={run} />);
  await screen.findByLabelText('模拟私聊窗口');
  fireEvent.change(screen.getByTestId('recall-debug-query'), { target: { value: '雨后的事呢？' } });
  fireEvent.click(screen.getByTestId('recall-debug-submit'));
  await waitFor(() => expect(run).toHaveBeenCalledTimes(1));
  expect(run.mock.calls[0]![0].window_id).toBe('w1');
  fireEvent.click(screen.getByTestId('recall-debug-scope-group'));
  expect(screen.queryByLabelText('模拟私聊窗口')).toBeNull();
  expect(screen.queryByText(/模拟窗口的旧摘要/)).toBeNull();
  fireEvent.click(screen.getByTestId('recall-debug-submit'));
  await waitFor(() => expect(run).toHaveBeenCalledTimes(2));
  expect(run.mock.calls[1]![0].scope).toBe('group');
  expect(run.mock.calls[1]![0]).not.toHaveProperty('window_id');
});
