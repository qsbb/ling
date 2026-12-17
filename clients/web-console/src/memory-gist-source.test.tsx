// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { GistEditor } from './components/memory/GistEditor';
import type { GistDetail } from './types';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const item: GistDetail = {
  id: 'practice', revision: 2, title: '琴房使用', gist: '旁听生这学期只有周四晚上能借琴。',
  detail: null, edited: false, muted: false, source_count: 2,
};

it.each([0, 1])('核对时段时只打开所选来源 %i，收起后不再显示', async (position) => {
  const original = '本学期只限每周四晚上七点一刻到八点。';
  const source = vi.spyOn(api, 'gistSource').mockResolvedValue({
    role: 'user', text: original, at: '2026-09-01T00:00:00Z',
  });
  const entry = { ...item, time_source: position };
  render(<GistEditor item={entry} onChanged={vi.fn()} />);
  expect(screen.getByText(entry.gist)).toBeTruthy();
  expect(screen.queryByText(original)).toBeNull();
  expect(source).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: '核对原话 ' + (2 - position) })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: '核对时段原话 ' + (position + 1) }));
  expect(await screen.findByText(original)).toBeTruthy();
  expect(source).toHaveBeenCalledExactlyOnceWith(entry, position, expect.any(AbortSignal));
  fireEvent.click(screen.getByRole('button', { name: '收起原话 ' + (position + 1) }));
  expect(screen.queryByText(original)).toBeNull();
  expect(source).toHaveBeenCalledTimes(1);
});

it('普通经历不标注时段', () => {
  render(<GistEditor item={item} onChanged={vi.fn()} />);
  expect(screen.queryByRole('button', { name: /核对时段原话/ })).toBeNull();
  expect(screen.getAllByRole('button', { name: /核对原话/ })).toHaveLength(2);
});
