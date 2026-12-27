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

it('同一授权项只勾选一次，搜索能区分实现、别名和分开的资料赞权限', async () => {
  const row = (tool_id:string, action:string, label:string, versions=['4.18.42','snowluma-2.4.2']) => ({
    tool_id, action, label, versions, capability_id:tool_id, grant_key:tool_id, channel:'onebot', route:'napcat',
    category:'R', evidence:'示例', model_callable:true, requires_confirmation:false, effect:'read_only',
  });
  vi.spyOn(api, 'qqCapabilities').mockResolvedValue({
    windows: [{id:'w',title:'测试',channel:'onebot',visibility:'subject_private',subject_id:'owner',
      bound:true,grant_revision:1}], operations: [], catalog: [
      row('qq_send_group_sign','set_group_sign','群签到.执行签到',['4.18.42']),
      row('qq_send_group_sign','send_group_sign','群签到.执行签到'),
      {...row('qq_get_profile_like','get_profile_like','互动.查看资料点赞'), audience:'account_private'},
      row('qq_profile_like_people','get_profile_like','互动.查看给本账号点过赞的人'),
      {...row('qq_send_like','send_like','互动.赞资料'), requires_confirmation:true, effect:'external_write'},
      {...row('qq_set_essence_msg','set_essence_msg','设为精华'),
        group_only_versions:['snowluma-2.4.2'], allowed_role:'administrator_or_owner'},
      {...row('qq_check','check_url_safely','固定结果',['4.18.42']), model_callable:false},
    ],
  });
  vi.spyOn(api,'qqGrant').mockResolvedValue({revision:1, target_window_id:'w', tools:[]});
  const save = vi.spyOn(api,'setQQGrant').mockImplementation(async (_, value)=>({...value, revision:2}));
  render(<QQCapabilityPanel />);
  fireEvent.change(await screen.findByLabelText('来源窗口'),{target:{value:'w'}});
  await screen.findByText('当前私聊的操作限制');
  fireEvent.click(screen.getByText('完整能力目录'));
  const query = (value:string)=>fireEvent.change(screen.getByLabelText('筛选能力'),{target:{value}});
  expect(screen.getAllByLabelText('群签到.执行签到')).toHaveLength(1);
  expect(screen.getByLabelText<HTMLInputElement>('固定结果').disabled).toBe(true);
  expect(screen.getByText(/SnowLuma 2.4.2 仅限群聊 · 需群主或管理员/)).toBeTruthy();
  fireEvent.change(select('适用平台与版本'), {target:{value:'NapCat 4.18.42'}});
  expect(screen.queryByText(/仅限群聊/)).toBeNull();
  fireEvent.change(select('适用平台与版本'), {target:{value:'SnowLuma 2.4.2'}});
  expect(screen.getByText(/仅限群聊 · 需群主或管理员/)).toBeTruthy();
  fireEvent.change(select('适用平台与版本'), {target:{value:''}});
  query('set_group_sign');
  expect(screen.getByLabelText('群签到.执行签到')).toBeTruthy();
  query('SL 名片点赞');
  expect(screen.getAllByRole('checkbox')).toHaveLength(3);
  expect(screen.getByText(/仅限私聊/)).toBeTruthy();
  fireEvent.click(screen.getByLabelText('互动.赞资料'));
  fireEvent.change(select('授权状态'),{target:{value:'review'}});
  expect(screen.getAllByRole('checkbox')).toHaveLength(1);
  query('没有这个动作');
  expect(screen.getByText(/没有匹配的能力/)).toBeTruthy();
  query('');
  fireEvent.change(select('授权状态'),{target:{value:'selected'}});
  expect(screen.getByLabelText<HTMLInputElement>('互动.赞资料').checked).toBe(true);
  expect(save).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'保存 1 项授权'}));
  await waitFor(()=>expect(save).toHaveBeenCalledWith('w',expect.objectContaining({tools:['qq_send_like']})));
});
