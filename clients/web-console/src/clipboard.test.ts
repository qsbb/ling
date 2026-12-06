// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { copyPlainText } from './clipboard';

it('uses the granted clipboard API without invoking the legacy command', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  const command = vi.fn();
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  Object.defineProperty(document, 'execCommand', { configurable: true, value: command });
  try {
    expect(await copyPlainText('桌面连接信息')).toBe(true);
    expect(writeText).toHaveBeenCalledWith('桌面连接信息');
    expect(command).not.toHaveBeenCalled();
  } finally {
    Reflect.deleteProperty(navigator, 'clipboard');
    Reflect.deleteProperty(document, 'execCommand');
  }
});
