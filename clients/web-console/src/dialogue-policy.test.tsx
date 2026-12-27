// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DialoguePage } from './components/DialoguePage';
import { ToolStatus } from './components/ToolStatus';

afterEach(() => {
  cleanup();
  window.history.replaceState(null, '', '/');
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('dialogue policy & tool status', () => {
  it('fetches /v1/settings/config only once when mounting DialoguePage', async () => {
    let configCalls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/v1/settings/config') {
          configCalls += 1;
          return json({
            dialogue: {
              group_turn_budget: 3,
              proactive_daily_limit: 2,
              quiet_start_minute: 1380,
              quiet_end_minute: 420,
              private_may_stay_silent: 0,
              group_mention_requires_reply: 1,
              proactive_delivery_enabled: 0,
              group_reply_delivery_enabled: 0,
              tools_enabled: 0,
              rest_may_skip: 1,
              inbound_merge_enabled: 1,
              reply_when_available: 0,
              voice_willingness: 'natural',
              voice: { kind: 'none' },
            },
            memory: {},
            life: {},
            providers: [],
          });
        }
        return json({});
      }),
    );

    render(<DialoguePage onBack={() => {}} />);
    await screen.findByText('私聊偏好');
    expect(screen.queryByText('群聊发言预算')).toBeNull();
    expect(screen.queryByText('她用谁的声音')).toBeNull();
    expect(screen.queryByText('允许对话调用工具')).toBeNull();
    expect(configCalls).toBe(1);
  });

  it('keeps group delivery separate from timing and limits without forcing replies', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({
      dialogue: { direct_inbound_debug: false, group_mention_requires_reply: false, group_turn_budget: 3 },
    })));
    render(<DialoguePage onBack={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /^调试模式/ }));
    await screen.findByText(/私聊直接回复，群聊立即判断是否开口/);
    fireEvent.click(screen.getByTestId('dialogue-tab-groups'));
    fireEvent.click(await screen.findByRole('button', { name: /^默认规则/ }));
    await screen.findByRole('radiogroup', { name: '群聊回复' });
    const summary = screen.getByText('普通消息处理');
    const details = summary.closest('details')!;
    expect(details.open).toBe(false);
    fireEvent.click(summary);
    expect(details.open).toBe(true);
    expect(screen.queryByText(/群里被点名|必须回应/)).toBeNull();
    expect(screen.getByText('稍后一起看')).toBeTruthy();
    expect(screen.getByText(/沿用旧版五分钟上限/)).toBeTruthy();
    expect(screen.getByText(/每群单独计数/)).toBeTruthy();
  });

  it('loads tool status via api.toolStatus()', async () => {
    const fetchMock = vi.fn(async () =>
      json({
        tools_enabled: true,
        search_configured: false, browser_search_enabled: true, bilibili_search_enabled: true,
        profiles: { 'dialogue.fast': 'ready' },
        manifest_valid: true,
        manifest_revision: 'rev-1',
        plugins: [{ id: 'catalog', name: '目录', enabled: true }],
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const { container } = render(<ToolStatus />);
    const details = container.querySelector('details')!;
    details.open = true;
    fireEvent(details, new Event('toggle'));

    await waitFor(() => expect(screen.getByText(/网页浏览、B 站/)).toBeTruthy());
    expect(screen.queryByRole('button', { name: /授权普通私聊/ })).toBeNull();
    expect(fetchMock).toHaveBeenCalledWith(
      '/v1/settings/tool-status',
      expect.objectContaining({ cache: 'no-store', credentials: 'same-origin' }),
    );
  });
});



it('keeps the account limit independent from the global value and binds the preview', async () => {
  const base = { has_instance_override: false, instance_override: null };
  const fields = {
    group_mention_requires_reply: { ...base, global_value: false },
    group_attention_deferred: { ...base, global_value: true },
    group_turn_budget: { ...base, global_value: 6 },
  };
  const calls: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/instances')) return json({ items: [{ display_name: '一号', instance_id: 'alpha' }] });
    if (url.includes('dialogue-policy')) {
      if (init?.body) calls.push(JSON.parse(String(init.body)));
      if (url.endsWith('/preview')) return json({ proposed: { fields, affected_active_windows: 1,
        affected_archived_windows: 0 }, preview_token: 'review' });
      return json({ fields });
    }
    return json({ dialogue: { group_turn_budget: 'unlimited' } });
  }));
  const { GroupAccounts } = await import('./components/GroupAccounts');
  const onDirtyChange = vi.fn();
  const view = render(<GroupAccounts revision={0} onDirtyChange={onDirtyChange} />);
  await screen.findByText(/一号 · onebot/);
  fireEvent.change(screen.getByLabelText(/接收账号/), { target: { value: 'onebot/alpha' } });
  await screen.findByText('跟随全局 · 5 分钟内 6 轮');
  expect(screen.queryByText(/群里被点名|必须回应/)).toBeNull();
  fireEvent.change(screen.getByLabelText('普通接话上限'), { target: { value: 'unlimited' } });
  fireEvent.click(screen.getByText('预览账号变更'));
  await screen.findByText('确认保存账号设置');
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  fields.group_turn_budget.global_value = 9;
  view.rerender(<GroupAccounts revision={1} onDirtyChange={onDirtyChange} />);
  await screen.findByText('跟随全局 · 5 分钟内 9 轮');
  expect((screen.getByLabelText('普通接话上限') as HTMLSelectElement).value).toBe('unlimited');
  expect(screen.queryByText('确认保存账号设置')).toBeNull();
  fireEvent.click(screen.getByText('预览账号变更'));
  fireEvent.click(await screen.findByText('确认保存账号设置'));
  await screen.findByText('已保存账号设置');
  const change = { set: { group_turn_budget: 'unlimited' }, clear: [] };
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  expect(calls).toEqual([change, change, { ...change, preview_token: 'review' }]);
});


it('saves optional group background to the current session without saving the example', async () => {
  const calls: unknown[] = [];
  const initial = { instance_id: 'alpha', revision: null, text: '' };
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    expect(String(input)).toBe('/v1/group-culture/windows/w1/advice');
    if (init?.body) {
      const body = JSON.parse(String(init.body));
      calls.push(body);
      return json({ ...body, revision: 'updated' });
    }
    return json(initial);
  }));
  const { GroupAdvice, GroupLinks } = await import('./components/GroupAdvice');
  render(<><GroupAdvice sessionId="w1" instanceId="alpha" onDirtyChange={vi.fn()} /><GroupLinks sessionId="w1" /></>);
  const editor = await screen.findByLabelText(/本群背景/);
  expect((editor as HTMLTextAreaElement).value).toBe('');
  expect(calls).toHaveLength(0);
  fireEvent.change(editor, { target: { value: '常分开发图' } });
  fireEvent.click(screen.getByText('保存背景'));
  await screen.findByText('已保存');
  expect(calls).toEqual([{ ...initial, text: '常分开发图' }]);
  expect(screen.getByText('查看 Ling 对本群的看法').getAttribute('href')).toBe('/relationships?tab=views&group=w1');
});


it('群背景遇到冲突时先对照，再按最新版本保存调整后的草稿', async () => {
  const { GroupAdvice } = await import('./components/GroupAdvice');
  const initial = { instance_id: 'alpha', revision: 'r1', text: '每周讨论' };
  const latest = { ...initial, revision: 'r2', text: '周六讨论' };
  const writes: unknown[] = [];
  let reads = 0;
  const dirty = vi.fn();
  vi.stubGlobal('fetch', vi.fn(async (_input, init?: RequestInit) => {
    if (!init?.body) return json(++reads === 1 ? initial : latest);
    const body = JSON.parse(String(init.body));
    writes.push(body);
    if (body.revision !== 'r2') return json({ error: { code: 'conflict', message: '背景已更改' } }, 409);
    return json({ ...body, revision: 'r3' });
  }));
  render(<GroupAdvice sessionId="w1" instanceId="alpha" onDirtyChange={dirty} />);
  const editor = await screen.findByRole<HTMLTextAreaElement>('textbox');
  fireEvent.change(editor, { target: { value: '读书会' } });
  fireEvent.click(screen.getByText('保存背景'));
  await screen.findByRole('alert');
  expect(editor.value).toBe('读书会');
  expect(screen.queryByText('保存背景')).toBeNull();
  fireEvent.click(screen.getByText('查看最新背景'));
  await screen.findByText('周六讨论');
  expect(editor.value).toBe('读书会');
  expect(dirty).toHaveBeenLastCalledWith('w1', true);
  expect(writes).toEqual([{ ...initial, text: '读书会' }]);
  fireEvent.change(editor, { target: { value: '读书会，周六讨论' } });
  fireEvent.click(screen.getByText('保存我的修改'));
  await screen.findByText('已保存');
  expect(writes).toEqual([{ ...initial, text: '读书会' }, { ...latest, text: '读书会，周六讨论' }]);
  expect(dirty).toHaveBeenLastCalledWith('w1', false);
  expect(screen.queryByText('采用最新背景')).toBeNull();
});

it('初次读取核对接收账号，对照时若内容已一致，不再要求写入', async () => {
  const { GroupAdvice } = await import('./components/GroupAdvice');
  const dirty = vi.fn();
  const responses = [
    json({ instance_id: 'bravo', revision: 'r1', text: '其他群的背景' }),
    json({ instance_id: 'alpha', revision: 'r2', text: '周五讨论' }),
    json({ error: { code: 'conflict', message: '背景已更改' } }, 409),
    json({ instance_id: 'alpha', revision: 'r3', text: '周日讨论' }),
  ];
  const fetch = vi.fn(async () => responses.shift());
  vi.stubGlobal('fetch', fetch);
  render(<GroupAdvice sessionId="w1" instanceId="alpha" onDirtyChange={dirty} />);
  await screen.findByText(/接收账号已变更/);
  expect(screen.queryByRole('textbox')).toBeNull();
  expect(screen.queryByText('其他群的背景')).toBeNull();
  fireEvent.click(screen.getByText('重试'));
  const editor = await screen.findByRole<HTMLTextAreaElement>('textbox');
  fireEvent.change(editor, { target: { value: '周日讨论' } });
  fireEvent.click(screen.getByText('保存背景'));
  fireEvent.click(await screen.findByText('查看最新背景'));
  await screen.findByText(/无需保存/);
  expect(editor.value).toBe('周日讨论');
  expect(dirty).toHaveBeenLastCalledWith('w1', false);
  expect(fetch).toHaveBeenCalledTimes(4);
  expect(screen.queryByText('保存我的修改')).toBeNull();
});

it('对照背景时可重试，接收账号变动时不回填其他账号的内容，采用对方的清空操作不产生写入', async () => {
  const { GroupAdvice } = await import('./components/GroupAdvice');
  const initial = { instance_id: 'alpha', revision: 'r1', text: '周六讨论' };
  const results = [
    json(initial), json({ error: { code: 'internal', message: '读取失败' } }, 500),
    json({ ...initial, instance_id: 'bravo', text: '另一账号背景' }),
    json({ ...initial, revision: 'r2', text: '' }),
  ];
  let writes = 0;
  vi.stubGlobal('fetch', vi.fn(async (_input, init?: RequestInit) => {
    if (!init?.body) return results.shift();
    writes++;
    return json({ error: { code: 'conflict', message: '背景已更改' } }, 409);
  }));
  render(<GroupAdvice sessionId="w1" instanceId="alpha" />);
  const editor = await screen.findByRole<HTMLTextAreaElement>('textbox');
  fireEvent.change(editor, { target: { value: '读书会' } });
  fireEvent.click(screen.getByText('保存背景'));
  fireEvent.click(await screen.findByText('查看最新背景'));
  await screen.findByText('读取失败');
  fireEvent.click(screen.getByText('查看最新背景'));
  await screen.findByText(/接收账号已变更/);
  expect(screen.queryByText('另一账号背景')).toBeNull();
  expect(screen.queryByText('保存我的修改')).toBeNull();
  expect(editor.value).toBe('读书会');
  fireEvent.click(screen.getByText('查看最新背景'));
  fireEvent.click(await screen.findByText('采用最新背景'));
  expect(editor.value).toBe('');
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText('保存背景')).toBeNull();
  expect(writes).toBe(1);
});

it('群互动按接收窗口独立保存，切换分区保留草稿，换群后清除未保存内容', async () => {
  const writes: [string, unknown][] = [];
  const groups = [
    { group_id: '10', accounts: [{ session_id: 'w/1', instance_id: '甲' }, { session_id: 'w2', instance_id: '乙' }] },
    { group_id: '20', accounts: [{ session_id: 'w3', instance_id: '乙' }] },
  ];
  vi.stubGlobal('fetch', vi.fn(async (input, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/groups')) return json(groups);
    if (url.endsWith('/jargon')) return json([]);
    if (url.endsWith('/advice')) {
      if (init?.body) {
        const body = JSON.parse(String(init.body));
        writes.push([url, body]);
        if (writes.length === 1) return json({ error: { code: 'internal', message: '暂时无法保存' } }, 500);
        return json({ ...body, revision: 'new' });
      }
      return json({ instance_id: url.includes('w%2F1') ? '甲' : '乙', revision: 'original', text: '' });
    }
    return json({});
  }));
  window.history.replaceState(null, '', '/settings/dialogue?tab=groups&section=interaction');
  render(<DialoguePage onBack={() => {}} />);
  const first = await screen.findByRole('group', { name: '账号 甲' });
  const second = screen.getByRole('group', { name: '账号 乙' });
  const one = await within(first).findByLabelText(/本群背景/) as HTMLTextAreaElement;
  const two = await within(second).findByLabelText(/本群背景/) as HTMLTextAreaElement;
  expect(within(first).getByRole('link', { name: '编辑本群关系设定' }).getAttribute('href'))
    .toBe('/relationships?tab=groups&group=w%2F1');
  expect(within(second).getByRole('link', { name: '查看 Ling 对本群的看法' }).getAttribute('href'))
    .toBe('/relationships?tab=views&group=w2');
  fireEvent.change(one, { target: { value: '画画' } });
  fireEvent.change(two, { target: { value: '摄影' } });
  fireEvent.click(screen.getByRole('button', { name: /^群黑话/ }));
  fireEvent.click(await screen.findByRole('button', { name: '新增词条' }));
  fireEvent.change(screen.getByTestId('group-jargon-term-input'), { target: { value: '开画' } });
  fireEvent.click(screen.getByTestId('dialogue-tab-replies'));
  fireEvent.click(screen.getByTestId('dialogue-tab-groups'));
  expect((screen.getByTestId('group-jargon-term-input') as HTMLInputElement).value).toBe('开画');
  fireEvent.click(screen.getByRole('button', { name: /^群互动/ }));
  expect(writes).toEqual([]);
  fireEvent.click(within(first).getByText('保存背景'));
  await within(first).findByRole('alert');
  expect(one.value).toBe('画画');
  fireEvent.click(within(first).getByText('保存背景'));
  await within(first).findByText('已保存');
  expect(writes).toEqual(Array(2).fill(['/v1/group-culture/windows/w%2F1/advice', {
    instance_id: '甲', revision: 'original', text: '画画',
  }]));
  expect(two.value).toBe('摄影');
  expect(screen.getByText(/切换群会舍弃/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText('当前群'), { target: { value: '20' } });
  const next = await screen.findByLabelText(/本群背景/);
  expect(screen.queryByText(/切换群会舍弃/)).toBeNull();
  expect((next as HTMLTextAreaElement).value).toBe('');
  expect(screen.queryByText('已保存')).toBeNull();
  expect(screen.getByTestId('dialogue-tab-groups').dataset.pending).toBe('false');
});
