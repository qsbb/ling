import { afterEach, expect, it, vi } from 'vitest';

import { api } from './api';

const grant = {
  revision: 1, target_window_id: 'gallery', tools: ['qq_get_qun_album_list'],
  independent_browse_label: '周末影社',
};
const device = {
  instance_id: 'test', receiver: 'owner', window_id: 'gallery', subject_id: 'group',
  actions: ['open'], targets: ['album'],
};

afterEach(() => { vi.restoreAllMocks(); });

// A mock that only parses the body would also accept text/plain, which
// the owner write routes reject. Let Request apply the default headers.
it.each([
  ['PUT', '/settings/qq-capabilities/windows/gallery', grant, () => api.setQQGrant('gallery', grant)],
  ['POST', '/settings/qq-capabilities/operations/op/cancel', { digest: 'd' }, () => api.qqDecision('op', 'cancel', 'd')],
  ['PUT', '/settings/tool-plugins/notes/natural', { revision: 'r', enabled: true }, () => api.setNaturalGrant('notes', 'r', true)],
  ['POST', '/settings/tool-activity/mcp/op/confirm', { digest: 'd' }, () => api.mcpDecision('op', 'confirm', 'd')],
  ['PUT', '/settings/tool-activity/windows/gallery', { revision: 1, paused: true }, () => api.setToolLimit('gallery', 1, true)],
  ['POST', '/settings/tool-activity/restore', { key: 'tools_enabled', revision: 1 }, () => api.restoreTool('tools_enabled', 1)],
  ['PUT', '/desktop/qq/grant', device, () => api.saveQQDevice(device)],
  ['POST', '/desktop/qq/reconcile', { operation_id: 'op', group_number: '123' }, () => api.reconcileQQDevice('op', '123')],
] as const)('工具管理写入使用 JSON %s %s', async (method, path, body, submit) => {
  const send = vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({}));
  await submit();
  expect(send).toHaveBeenCalledTimes(1);
  const [url, options] = send.mock.calls[0]!;
  expect(url).toBe('/v1' + path);
  const request = new Request(new URL(String(url), 'https://example.test'), options);
  expect(request.method).toBe(method);
  expect(request.headers.get('content-type')).toBe('application/json');
  expect(await request.json()).toEqual(body);
});
