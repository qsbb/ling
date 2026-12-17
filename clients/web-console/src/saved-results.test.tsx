// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SavedResults } from './components/SavedResults';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
it('opens the version named in this chat only on request and closes it on session changes', async () => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([
    { id: 'w', ref: 8, revision: 3, title: '我的小稿', at: '2026-01-01T12:00:00Z' },
  ])).mockResolvedValueOnce(Response.json({ body: '仅此一份' }));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(<SavedResults key="a" session="a" />);
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('取阅作品'));
  fireEvent.click(await screen.findByText('我的小稿'));
  expect(await screen.findByText('仅此一份')).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(['/v1/sessions/a/saved-results','/v1/sessions/a/saved-results/w/3/8']);
  rerender(<SavedResults key="b" session="b" />);
  expect(screen.queryByText('仅此一份')).toBeNull();
});
