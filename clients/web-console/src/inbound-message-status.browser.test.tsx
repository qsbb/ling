import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import { chromium, type Browser, type BrowserContext } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import type { InboundTraceEntry, InboundTracePhase, LogEntry } from './types';

const root = fileURLToPath(new URL('..', import.meta.url));
let browser: Browser;
let server: ViteDevServer;
let address: string;
const contexts: BrowserContext[] = [];
const at = '2026-12-03T02:00:00Z';
const second = '2026-12-03T02:00:05Z';
const nextCheck = '2026-12-03T02:00:04Z';

function phase(
  status: InboundTracePhase['status'],
  reason: string,
  reason_label: string,
  rest: Partial<InboundTracePhase> = {},
): InboundTracePhase {
  return { at, status, reason, reason_label, ...rest };
}

function inbound(id: string, current: InboundTracePhase, extra: Partial<InboundTraceEntry> = {}): InboundTraceEntry {
  return { id, current, history: [], channel: 'onebot', is_group: false, ...extra };
}

beforeAll(async () => {
  server = await createServer({
    configFile: false, root, plugins: [react()], logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 },
  });
  await server.listen();
  const binding = server.httpServer?.address();
  if (!binding || typeof binding === 'string') throw new Error('Vite has no local port');
  address = `http://127.0.0.1:${binding.port}`;
  browser = await chromium.launch();
}, 90000);

afterEach(async () => {
  while (contexts.length) await contexts.pop()?.close();
});
afterAll(async () => {
  await browser?.close();
  await server?.close();
});

async function openLogs(state: {
  items: InboundTraceEntry[];
  reads: number;
  denied?: boolean;
  raw?: LogEntry[];
  byId?: Record<string, InboundTraceEntry>;
  selectedRequests?: string[];
}, { selectView = true } = {}) {
  const context = await browser.newContext({ viewport: { width: 375, height: 720 } });
  contexts.push(context);
  const page = await context.newPage();
  await page.route('**/v1/**', async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path === '/v1/auth/me') {
      return route.fulfill({ json: { user: {
        id: 'u', username: 'test', role: state.denied ? 'member' : 'owner',
        subject_id: 's', display_name: '用户',
      }, test_mode: false } });
    }
    if (path === '/v1/logs') {
      const items = state.raw ?? [];
      return route.fulfill({ json: { items, buffered: items.length, capacity: 500, denied_total: 0 } });
    }
    if (path === '/v1/logs/inbound') {
      state.reads += 1;
      const id = url.searchParams.get('entry_id');
      if (id) state.selectedRequests?.push(id);
      const item = id ? state.byId?.[id] : undefined;
      const items = id ? (item ? [item] : []) : state.items;
      return state.denied
        ? route.fulfill({ status: 403, json: { detail: 'do not display server details' } })
        : route.fulfill({ json: { items, capacity: 500, history_limit: 5 } });
    }
    return route.fulfill({ json: {} });
  });
  await page.goto(`${address}/logs?view=legacy`);
  if (selectView) await page.getByRole('button', { name: '消息处理状态' }).click();
  return page;
}

describe('入站消息状态 /logs Chromium', () => {
  it.each([[375, 'light'], [1280, 'dark'], [375, 'dark'], [1280, 'light']] as const)(
    '文字送达与贴表情结果分别可查（%i %s）', async (width, theme) => {
      const delivered = phase('delivered', 'delivery_confirmed', '平台已确认送达');
      const page = await openLogs({ reads: 0, items: [
        inbound('accepted', delivered, { is_group: true, emoji_likes: [{ status: 'accepted' }] }),
        inbound('declined', delivered, { is_group: true, emoji_likes: [{ status: 'rejected', code: 4087 }] }),
        inbound('unknown', delivered, { is_group: true, emoji_likes: [{ status: 'uncertain' }] }),
      ] }, { selectView: false });
      await page.setViewportSize({ width, height: 760 });
      await page.evaluate((value) => localStorage.setItem('ling.theme', value), theme);
      await page.goto(address + '/logs?view=messages');
      await page.getByRole('searchbox', { name: '搜索消息记录' }).fill('4087');
      await page.getByText('最近 3 条中匹配 1 条').waitFor();
      await page.getByText('贴表情被拒绝', { exact: true }).waitFor();
      await page.locator('.sys-row').click();
      await page.getByRole('heading', { name: delivered.reason_label }).waitFor();
      await page.getByText('贴表情 · 平台已拒绝（错误码 4087）').waitFor();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.reload();
      await page.getByText('发送不确定', { exact: true }).click();
      await page.getByText('最近 3 条中匹配 1 条').waitFor();
      await page.locator('.sys-row').click();
      await page.getByText('贴表情 · 结果未确认，请先核对原消息').waitFor();
    }, 15000,
  );

  it.each([
    [375, 'light', false], [1280, 'dark', false], [375, 'dark', false], [1280, 'light', false],
    [375, 'light', true], [1280, 'dark', true], [375, 'dark', true], [1280, 'light', true],
  ] as const)(
    '消息排查能搜索错误码，仅展示本轮的重试记录（%i %s 群聊=%s）', async (width, theme, is_group) => {
      const reason = is_group ? 'group_format' : 'private_action_unoffered';
      const failed = phase('generation_failed', reason, is_group ? '群聊动作格式无效' : '动作或对象不在本轮私聊菜单内', { turn_id: 'new' });
      const retry = phase('processing', is_group ? 'group_action_retry' : 'private_action_retry',
        is_group ? '群聊动作格式无效，正在重新生成' : '私聊动作声明无效，正在重新生成', { turn_id: 'new' });
      const page = await openLogs({ reads: 0, items: [
        inbound('before', phase('provider_failed', 'provider_error', '模型调用未完成', { turn_id: 'old' }), { is_group, history: [retry] }),
        inbound('after', failed, { is_group, history: [retry] }),
      ] }, { selectView: false });
      await page.setViewportSize({ width, height: 760 });
      await page.evaluate((value) => localStorage.setItem('ling.theme', value), theme);
      await page.goto(address + '/logs?view=messages');
      await page.locator('.sys-row').first().waitFor();
      expect(await page.getByText(/本轮已请求重新生成/).count()).toBe(0);
      await page.getByRole('searchbox', { name: '搜索消息记录' }).fill(reason);
      await page.getByText('最近 2 条中匹配 1 条').waitFor();
      await page.locator('.sys-row').click();
      await page.getByRole('heading', { name: failed.reason_label }).waitFor();
      await page.getByText(reason, { exact: true }).waitFor();
      const label = is_group ? '首次群聊动作格式无效' : '首次私聊动作声明无效';
      expect(await page.getByText(label + '，本轮已请求重新生成 1 次。').isVisible()).toBe(true);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }, 15000,
  );

  it('空列表不推断回复情况，保留隐私提示', async () => {
    const page = await openLogs({ items: [], reads: 0 });
    await page.getByText('暂无近期处理记录。', { exact: true }).waitFor();
    expect(await page.locator('[data-testid="inbound-trace-viewport"]').innerText()).toBe('暂无近期处理记录。');
    expect(await page.getByText('仅显示处理记录，隐藏消息正文。').isVisible()).toBe(true);
    expect(await page.locator('body').innerText()).not.toMatch(/未记录不代表|旧日志没有诊断/);
  }, 15000);

  it('等待不是失败，按消息 ID 更新为渠道已确认，连发合并仍保留每条消息', async () => {
    const wait = phase('waiting', 'debounce', '正在等待你说完', {
      next_check_at: nextCheck,
      settings: [{ key: 'dialogue.inbound_merge_enabled', source: 'global', value: true },
        { key: 'dialogue.group_turn_budget', source: 'global', value: { minutes: 17, turns: 8 } }],
    });
    const sleep = phase('waiting', 'sleep', '她正在睡觉，消息还在等候', {
      settings: [
        { key: 'dialogue.reply_when_available', source: 'connector', value: true },
        { key: 'dialogue.rest_may_skip', source: 'window', value: false },
        { key: 'onebot_defer_enabled', source: 'window', value: false },
      ],
    });
    const state = { items: [inbound('in1', wait), inbound('in2', sleep)], reads: 0 };
    const page = await openLogs(state);
    const first = page.locator('[data-message-id="in1"]');
    const secondRow = page.locator('[data-message-id="in2"]');
    await first.getByText('正在等待你说完').waitFor();
    await expect(first.locator('summary').innerText()).resolves.not.toMatch(/失败|未回复/);
    await first.locator('summary').first().click();
    expect(await first.locator(`time[datetime="${nextCheck}"]`).isVisible()).toBe(true);
    await secondRow.locator('summary').first().click();
    await secondRow.getByText('下次检查').count().then((count) => expect(count).toBe(0));
    for (const name of ['QQ 私聊有空才回', '休息时稍后处理', '允许晚点回']) {
      await secondRow.getByText(name, { exact: false }).waitFor();
    }
    expect(await secondRow.getByText('当前会话 · 关闭', { exact: false }).count()).toBe(2);
    expect(await first.innerText()).toContain('17 分钟内 8 轮');
    const sent = phase('delivered', 'platform_accepted', '渠道确认已送达', {
      settings: [{ key: 'dialogue.group_turn_budget', source: 'global', value: 'unlimited' }],
      at: second, turn_id: 'merged-turn', parts_sent: 2, parts_total: 2,
    });
    state.items = [inbound('in2', sent, { history: [sleep] }), inbound('in1', sent, { history: [wait] })];
    await page.getByRole('button', { name: '刷新' }).click();
    await first.getByText('已回复', { exact: true }).waitFor();
    expect(await page.getByTestId('inbound-trace-row').count()).toBe(2);
    await secondRow.getByText('已回复', { exact: true }).waitFor();
    expect(await first.getByText('2 / 2 段获渠道确认').isVisible()).toBe(true);
    expect(await first.getByText('merged-turn').isVisible()).toBe(true);
    expect(await secondRow.getByText('merged-turn').isVisible()).toBe(true);
    expect(await first.getByText('正在等待你说完').isVisible()).toBe(false);
    expect(await first.innerText()).toContain('不限');
    await first.getByText('先前阶段（1）').click();
    expect(await first.innerText()).toContain('17 分钟内 8 轮');
    expect(await first.getByText('正在等待你说完', { exact: false }).isVisible()).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
  }, 15000);

  it('群 @ 证据与终态独立，不把未确认投递显示成已回复', async () => {
    const state = { reads: 0, items: [
      inbound('self', phase('model_silence', 'model_chose_silence', '模型明确选择沉默', {
        platform_has_at: true, platform_at_self: true, mentions_actor: true, directed: true,
      }), { is_group: true }),
      inbound('other', phase('rule_skip', 'observe_only', '此接入器仅观察', {
        platform_has_at: true, platform_at_self: false, mentions_actor: false, directed: false,
      }), { is_group: true }),
      inbound('failed', phase('send_failed', 'partial_delivery', '不是所有分段都获渠道确认', {
        parts_sent: 1, parts_total: 2,
      })),
      inbound('unknown', phase('delivery_unknown', 'no_receipt', '没有可靠的投递回执')),
      inbound('provider', phase('provider_failed', 'provider_timeout', '模型提供商没有及时回应')),
      inbound('generation', phase('generation_failed', 'no_output', '生成没有产出可发送内容')),
    ] };
    const page = await openLogs(state);
    await page.getByText('未回复 · 模型选择').waitFor();
    const ownRow = page.locator('[data-message-id="self"]');
    const other = page.locator('[data-message-id="other"]');
    await ownRow.locator('summary').click();
    await other.locator('summary').click();
    expect(await ownRow.locator('dd').allTextContents()).toEqual(['self', '是', '是', '是', '是']);
    expect(await other.locator('dd').allTextContents()).toEqual(['other', '是', '否', '否', '否']);
    await page.getByText('未回复 · 规则跳过').waitFor();
    await page.getByText('失败 · 发送').click();
    await page.getByText('partial_delivery', { exact: true }).waitFor();
    await page.getByText('1 / 2 段获渠道确认').waitFor();
    await page.getByText('失败 · 模型提供商').waitFor();
    await page.getByText('失败 · 生成').waitFor();
    await page.getByText('投递未确认').waitFor();
    expect(await page.getByText('已回复', { exact: true }).count()).toBe(0);
  });

  it('运行日志展开后，一次点击按精确 ID 打开不在近期列表内的消息', async () => {
    const found = 'in_' + 'a'.repeat(40);
    const missing = 'in_' + 'b'.repeat(40);
    const raw = (message: string, id?: string): LogEntry => ({
      timestamp: at, level: 'info', logger: 'ling.kernel.inbound', kind: 'behavior',
      event_name: 'inbound_received', message, attributes: { attributes: { inbound_diagnostic_id: id } },
    });
    const selectedRequests: string[] = [];
    const state = {
      reads: 0,
      items: [inbound('recent', phase('waiting', 'debounce', '正在等待你说完'))],
      raw: [raw('已关联消息', found), raw('过期关联消息', missing), raw('旧日志没有关联')],
      byId: { [found]: inbound(found, phase('delivered', 'delivery_confirmed', '平台已确认送达')) },
      selectedRequests,
    };
    const page = await openLogs(state, { selectView: false });
    const row = (message: string) => page.getByTestId('logs-row').filter({
      has: page.getByText(message, { exact: true }),
    });
    await row('旧日志没有关联').locator('summary').click();
    expect(await row('旧日志没有关联').getByRole('button', { name: '这条消息的处理状态' }).count()).toBe(0);
    await row('已关联消息').locator('summary').click();
    await row('已关联消息').getByRole('button', { name: '这条消息的处理状态' }).click();
    await page.locator(`[data-message-id="${found}"]`).getByText('已回复', { exact: true }).waitFor();
    expect(selectedRequests).toContain(found);
    expect(await page.locator('[data-message-id="recent"]').count()).toBe(0);
    await page.getByRole('button', { name: '返回近期消息' }).click();
    await page.locator('[data-message-id="recent"]').waitFor();
    expect(await page.locator(`[data-message-id="${found}"]`).count()).toBe(0);
    await page.getByRole('button', { name: '运行日志', exact: true }).click();
    await row('过期关联消息').locator('summary').click();
    await row('过期关联消息').getByRole('button', { name: '这条消息的处理状态' }).click();
    await page.getByText('未找到这条消息的处理记录。').waitFor();
    expect(selectedRequests).toContain(missing);
  });

  it('暂停停止真实请求，继续后恢复；没有日志权限时显示明确错误', async () => {
    const state = { reads: 0, items: [] };
    const page = await openLogs(state);
    await page.getByText('暂无近期处理记录。', { exact: false }).waitFor();
    await page.clock.install();
    await page.getByRole('button', { name: '暂停' }).click();
    const before = state.reads;
    await page.clock.fastForward(10_000);
    expect(state.reads).toBe(before);
    expect(await page.getByRole('button', { name: '刷新' }).isDisabled()).toBe(true);
    await page.getByRole('button', { name: '继续' }).click();
    await expect.poll(() => state.reads).toBeGreaterThan(before);

    const denied = { reads: 0, items: [], denied: true };
    const deniedPage = await openLogs(denied, { selectView: false });
    await deniedPage.getByText('查看诊断需要管理员或所有者权限。').waitFor();
    expect(denied.reads).toBe(0);
    expect(await deniedPage.getByText('do not display server details').count()).toBe(0);
  });
});

it('实际日志接口与历史行只按成对的分段证据显示比例', async () => {
  const samples: { phases: Record<string, { reason: string }> } =
    JSON.parse(readFileSync(new URL('../../../tests/fixtures/turn_receipts.json', import.meta.url), 'utf8'));
  const items = Object.entries(samples.phases).map(([id, raw]) => inbound(
    id, { at, reason_label: raw.reason, ...raw } as InboundTracePhase,
  ));
  items[0]!.history = [{ at, ...samples.phases.conflict, reason_label: '旧错误标签' } as InboundTracePhase];
  const page = await openLogs({ reads: 0, items });
  const row = (id: string) => page.locator(`[data-message-id="${id}"]`);
  await row('full').getByText('已回复', { exact: true }).waitFor();
  for (const id of Object.keys(samples.phases)) {
    const item = row(id);
    await item.locator('summary').first().click();
    const summary = await item.locator('summary').first().innerText();
    expect(summary).toContain(id === 'full' || id === 'legacy' ? '已回复' : id === 'failed' ? '失败 · 发送' : '投递未确认');
    const details = await item.locator('dl').first().innerText();
    if (id === 'full') expect(details).toContain('2 / 2');
    else if (id === 'zero') expect(details).toContain('0 / 2');
    else if (['partial', 'failed', 'conflict'].includes(id)) expect(details).toContain('1 / 2');
    else expect(details).not.toContain('段获渠道确认');
  }
  await row('full').getByText('先前阶段（1）').click();
  const history = await row('full').getByTestId('inbound-trace-history').innerText();
  expect(history).toContain('投递未确认');
  expect(history).not.toContain('旧错误标签');
}, 15000);
