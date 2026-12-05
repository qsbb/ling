// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { formatLogTimestampFull, LogsList } from './components/LogsPage';
import type { LogEntry } from './types';

const entry: LogEntry = {
  timestamp: '2026-12-01T00:03:04.567Z', level: 'info', logger: 'ling.test',
  message: '已过滤：[REDACTED]', event_name: 'sample', trace_id: 'trace-1',
  turn_id: 'turn-1', session_id: 'session-1', attributes: { detail: '[REDACTED]' },
};
const expected = [
  `[${formatLogTimestampFull(entry.timestamp)}] INFO ling.test 已过滤：[REDACTED]`,
  'event=sample trace_id=trace-1 turn_id=turn-1 session_id=session-1',
  '{\n  "detail": "[REDACTED]"\n}',
].join('\n');

function openRow() {
  render(<LogsList items={[entry, { ...entry, message: '另一行' }]} level="all" showLogger />);
  const row = screen.getAllByRole('listitem')[0]!;
  fireEvent.click(row.querySelector('summary')!);
  return within(row);
}

function simulateClipboard(modern: 'ok' | 'missing' | 'denied', legacy: 'ok' | 'false' | 'throws' | 'no-event') {
  const writeText = vi.fn(async (_text: string) => {
    if (modern === 'denied') throw new DOMException('Denied', 'NotAllowedError');
  });
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: modern === 'missing' ? undefined : { writeText } });
  const setData = vi.fn();
  const command = vi.fn((name: string) => {
    expect(name).toBe('copy');
    if (legacy === 'throws') throw new Error('No user activation');
    if (legacy === 'no-event') return true;
    if (legacy === 'false') return false;
    const event = new Event('copy', { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'clipboardData', { value: { setData } });
    document.activeElement!.dispatchEvent(event);
    return event.defaultPrevented;
  });
  Object.defineProperty(document, 'execCommand', { configurable: true, value: command });
  return { writeText, setData, command };
}

afterEach(() => {
  cleanup();
  Reflect.deleteProperty(navigator, 'clipboard');
  Reflect.deleteProperty(document, 'execCommand');
});

it('modern success writes the single existing display-safe summary without invoking the fallback', async () => {
  const clip = simulateClipboard('ok', 'throws');
  const row = openRow();
  fireEvent.click(row.getByRole('button', { name: '复制本条' }));
  await waitFor(() => expect(row.getByRole('status').textContent).toBe('已复制'));
  expect(clip.writeText.mock.calls).toEqual([[expected]]);
  expect(clip.command).not.toHaveBeenCalled();
});

it.each(['missing', 'denied'] as const)('%s Clipboard API: copies the same text without touching focus or selection', async (mode) => {
  const clip = simulateClipboard(mode, 'ok');
  const row = openRow();
  const button = row.getByRole('button', { name: '复制本条' });
  button.focus();
  const text = row.getByText(entry.message).firstChild!;
  const selection = window.getSelection()!;
  selection.setBaseAndExtent(text, 3, text, 1);
  fireEvent.click(button);
  await waitFor(() => expect(row.getByRole('status').textContent).toBe('已复制'));
  expect(clip.command).toHaveBeenCalledOnce();
  expect(clip.setData.mock.calls).toEqual([['text/plain', expected]]);
  expect(document.activeElement).toBe(button);
  expect([selection.anchorNode, selection.anchorOffset, selection.focusNode, selection.focusOffset]).toEqual([text, 3, text, 1]);
  // A later manual copy must not be intercepted by this row's handler.
  expect(button.dispatchEvent(new Event('copy', { bubbles: true, cancelable: true }))).toBe(true);
});

it.each(['false', 'throws', 'no-event'] as const)('both paths fail (%s): announce failure and expose a manually copyable summary', async (legacy) => {
  const clip = simulateClipboard('denied', legacy);
  const row = openRow();
  fireEvent.click(row.getByRole('button', { name: '复制本条' }));
  const manual = await row.findByRole('textbox', { name: '本条日志摘要' }) as HTMLTextAreaElement;
  expect(row.getByRole('status').textContent).toMatch(/复制失败/);
  expect(manual.readOnly).toBe(true);
  expect(manual.value).toBe(expected);
  expect(clip.command).toHaveBeenCalledOnce();
  expect(clip.setData).not.toHaveBeenCalled();
});
