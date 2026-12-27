// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { computer } from './computerUse';
import { refreshDesktopAttention, useDesktopAttention } from './useDesktopAttention';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it('非所有者不查询，撤掉权限时立即清除提醒并忽略迟到的结果', async () => {
  const check = vi.spyOn(computer, 'attention').mockResolvedValue(true);
  const { result, rerender } = renderHook(useDesktopAttention, { initialProps: false });
  expect(check).not.toHaveBeenCalled();
  await act(async () => rerender(true));
  expect(result.current).toBe(true);
  let finish!: (value: boolean) => void;
  check.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  act(refreshDesktopAttention);
  const [signal] = check.mock.lastCall!;
  rerender(false);
  expect(signal.aborted).toBe(true);
  expect(result.current).toBe(false);
  await act(async () => finish(true));
  check.mockResolvedValue(false);
  rerender(true);
  expect(result.current).toBe(false);
  await act(async () => {});
});

it('隐藏页面停止查询，恢复时立即核对，网络错误后可重新显示提醒', async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  const check = vi.spyOn(computer, 'attention').mockResolvedValue(true);
  const changeVisibility = (value: boolean) => act(async () => {
    hidden.mockReturnValue(value);
    document.dispatchEvent(new Event('visibilitychange'));
  });
  const { result } = renderHook(() => useDesktopAttention(true));
  expect(check).not.toHaveBeenCalled();
  await changeVisibility(false);
  expect(result.current).toBe(true);
  check.mockRejectedValueOnce(new Error('offline'));
  await act(async () => { await vi.advanceTimersToNextTimerAsync(); });
  expect(result.current).toBe(false);
  await act(async () => { await vi.advanceTimersToNextTimerAsync(); });
  expect(result.current).toBe(true);
  await changeVisibility(true);
  check.mockClear();
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(check).not.toHaveBeenCalled();
  expect(result.current).toBe(false);
});
