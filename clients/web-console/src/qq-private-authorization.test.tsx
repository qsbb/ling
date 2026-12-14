// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api, type QQGrant } from './api';
import { QQCapabilityPanel } from './components/QQCapabilityPanel';

vi.mock('./components/QQDeviceGrantPanel', () => ({ QQDeviceGrantPanel: () => null }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const tools = ['qqbot_objects', 'qqbot_c2c_reply', 'qqbot_recall_own'];
const send = '补发私聊文字';
const recall = '撤回刚补发的文字';
const select = (label: string) => screen.getByLabelText<HTMLSelectElement>(label);

async function open(grant: QQGrant) {
  vi.spyOn(api, 'qqCapabilities').mockResolvedValue({
    catalog: [], operations: [], windows: [{
      id: 'q', title: '测试', channel: 'qqbot', visibility: 'subject_private',
      bound: true, subject_id: 'owner', grant_revision: grant.revision,
    }],
  });
  vi.spyOn(api, 'qqGrant').mockResolvedValue(grant);
  const save = vi.spyOn(api, 'setQQGrant').mockImplementation(async (_, data) => (
    { ...data, revision: data.revision + 1 }
  ));
  render(<QQCapabilityPanel />);
  fireEvent.change(await screen.findByLabelText('来源窗口'), { target: { value: 'q' } });
  await screen.findByText('当前私聊的操作限制');
  return save;
}

it('官方私聊沿用本窗口的日常操作，无需确认。只有调整限制后才能保存', async () => {
  const save = await open({ revision: 0, target_window_id: 'q', tools, automatic: tools.slice(1) });
  const disclosure = screen.getByText('当前私聊的操作限制');
  expect(disclosure.closest('details')?.open).toBe(false);
  fireEvent.click(disclosure);
  expect(select(send).value).toBe('auto');
  expect(select(recall).value).toBe('auto');
  expect(screen.getByText(/仅能撤回两分钟内本人发送且有回执的消息，以 QQ 确认为准/)).toBeTruthy();
  expect(screen.queryByRole('button', {name: /保存/})).toBeNull();
  fireEvent.change(select(recall), {target: {value: 'ask'}});
  fireEvent.change(select(recall), {target: {value: 'auto'}});
  expect(screen.queryByRole('button', {name: /保存/})).toBeNull();
  expect(save).not.toHaveBeenCalled();
  fireEvent.change(select(send), {target: {value: 'off'}});
  expect(select(recall).value).toBe('ask');
  fireEvent.click(screen.getByRole('button', {name: '保存 2 项授权'}));
  await waitFor(() => expect(save).toHaveBeenCalledWith('q', {
    revision: 0, target_window_id: 'q', tools: ['qqbot_objects', 'qqbot_recall_own'], automatic: [],
  }));
});

it('已逐项限制的私聊按旧设置显示，打开面板不能恢复权限', async () => {
  const save = await open({ revision: 3, target_window_id: 'q', tools: ['qqbot_c2c_reply'] });
  expect(screen.getByText('当前私聊的操作限制').closest('details')?.open).toBe(true);
  expect(select(send).value).toBe('ask');
  expect(select(recall).value).toBe('off');
  expect(select(recall).querySelector<HTMLOptionElement>('[value=auto]')?.disabled).toBe(true);
  expect(save).not.toHaveBeenCalled();
});
