import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { fileURLToPath } from 'node:url';
import { chromium, type Browser, type BrowserContext } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';

const root = fileURLToPath(new URL('..', import.meta.url));
let browser: Browser | null = null;
let server: ViteDevServer | null = null;
let address = '';
let error: string | null = null;
const contexts: BrowserContext[] = [];

type TestPolicyValue = string | boolean | number | { minutes: number; turns: number } | null;
type TestFieldKey =
  | 'persona_id'
  | 'private_may_stay_silent'
  | 'group_mention_requires_reply'
  | 'group_attention_deferred'
  | 'group_turn_budget'
  | 'rest_may_skip';
type TestField = {
  global_value: TestPolicyValue;
  instance_override: TestPolicyValue;
  has_instance_override: boolean;
  session_override: TestPolicyValue;
  has_session_override: boolean;
  effective: TestPolicyValue;
  source: 'global' | 'instance' | 'session';
};
type TestFields = Record<TestFieldKey, TestField>;

const initialFields: TestFields = {
  persona_id: {
    global_value: 'p-global', instance_override: null, has_instance_override: false,
    session_override: null, has_session_override: false, effective: 'p-global', source: 'global',
  },
  private_may_stay_silent: {
    global_value: true, instance_override: null, has_instance_override: false,
    session_override: false, has_session_override: true, effective: false, source: 'session',
  },
  group_mention_requires_reply: {
    global_value: true, instance_override: null, has_instance_override: false,
    session_override: null, has_session_override: false, effective: true, source: 'global',
  },
  group_attention_deferred: {
    global_value: true, instance_override: false, has_instance_override: true,
    session_override: null, has_session_override: false, effective: false, source: 'instance',
  },
  group_turn_budget: {
    global_value: 4, instance_override: null, has_instance_override: false,
    session_override: 5, has_session_override: true, effective: 5, source: 'session',
  },
  rest_may_skip: {
    global_value: true, instance_override: null, has_instance_override: false,
    session_override: false, has_session_override: true, effective: false, source: 'session',
  },
};

beforeAll(async () => {
  try {
    server = await createServer({ configFile: false, root, plugins: [react()], logLevel: 'silent', server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const socket = server.httpServer?.address();
    if (!socket || typeof socket === 'string') throw new Error('Vite 没有可用端口');
    address = `http://127.0.0.1:${socket.port}`;
    browser = await chromium.launch();
  } catch (cause) {
    error = cause instanceof Error ? cause.message : String(cause);
  }
}, 90000);

afterEach(async () => {
  while (contexts.length) await contexts.pop()?.close();
});
afterAll(async () => { await browser?.close(); await server?.close(); });

const json = (body: unknown, status = 200) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });

function resolvedFields(fields: TestFields): TestFields {
  return Object.fromEntries(Object.entries(fields).map(([key, field]) => {
    const result = { ...field };
    if (result.has_session_override) {
      result.effective = result.session_override;
      result.source = 'session';
    } else if (result.has_instance_override) {
      result.effective = result.instance_override;
      result.source = 'instance';
    } else {
      result.effective = result.global_value;
      result.source = 'global';
    }
    return [key, result];
  })) as TestFields;
}

function withoutInstanceOverrides(fields: TestFields): TestFields {
  return resolvedFields(Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, {
    ...field,
    instance_override: null,
    has_instance_override: false,
  }])) as TestFields);
}

function policyView(
  fields: TestFields,
  revision: number,
  originStatus: 'known' | 'unknown' | 'not_applicable',
) {
  const privateField = fields.private_may_stay_silent;
  return {
    field: 'private_may_stay_silent',
    global_value: privateField.global_value,
    override: privateField.has_session_override ? privateField.session_override : null,
    effective: privateField.effective,
    source: privateField.source,
    fields,
    origin_status: originStatus,
    instance_scope: originStatus === 'known' ? 'onebot' : null,
    instance_id: originStatus === 'known' ? 'test-instance' : null,
    global_revision: 0,
    instance_revision: 0,
    session_revision: revision,
  };
}

function applyChange(
  change: { set: Partial<Record<TestFieldKey, TestPolicyValue>>; clear: TestFieldKey[] },
  base: TestFields = initialFields,
): TestFields {
  const fields = structuredClone(base);
  for (const key of change.clear) {
    const field = fields[key];
    field.session_override = null;
    field.has_session_override = false;
  }
  for (const [key, value] of Object.entries(change.set)) {
    const field = fields[key as TestFieldKey];
    field.session_override = value ?? null;
    field.has_session_override = true;
  }
  return resolvedFields(fields);
}

async function openChat(
  role: 'owner' | 'member',
  width: number,
  originStatus: 'known' | 'unknown' | 'not_applicable' = 'not_applicable',
  channel: 'web' | 'onebot' | 'qqbot' = 'web',
  peerId?: string,
  recognition?: 'available' | 'unavailable',
) {
  if (!browser) throw new Error(error ?? '浏览器未启动');
  const context = await browser.newContext({
    viewport: { width, height: 850 },
    userAgent: recognition ? 'Mozilla/5.0 Chrome/153.0.0.0' : undefined,
  });
  contexts.push(context);
  const page = await context.newPage();
  if (recognition) {
    await page.addInitScript(status => {
      class LocalSpeech {
        static async available() { return status; }
        get processLocally() { return true; }
        set processLocally(_value: boolean) {}
        start() { throw Error('不能在打开聊天时启动麦克风'); }
      }
      Object.defineProperty(window, 'SpeechRecognition', { value: LocalSpeech });
    }, recognition);
  }
  const requests: Array<{ method: string; body: unknown }> = [];
  const session = { schema_version: 'v1', session_id: 'w', window_id: 'w', actor_id: 'a', subject_id: 's', title: peerId ? `onebot-test:group:${peerId}` : '测试', channel, peer_id: peerId ?? null, created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z', message_count: 0, archived: false };
  let currentOriginStatus = originStatus;
  let manuallyBound = originStatus === 'known';
  let savedFields = originStatus !== 'known'
    ? withoutInstanceOverrides(structuredClone(initialFields))
    : structuredClone(initialFields);
  let savedRevision = 0;
  await page.route('**/*', async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === '/v1/auth/me') return route.fulfill(json({ user: { id: 'u', username: 'test', role, subject_id: 's', display_name: '用户' }, test_mode: false }));
    if (path === '/v1/sessions') return route.fulfill(json({ sessions: [session] }));
    if (path === '/v1/sessions/w/messages') return route.fulfill(json({ messages: [], active_turn: null }));
    if (path === '/v1/personas') return route.fulfill(json({ items: [{ id: 'p-global', persona_id: 'p-global', name: 'default', display_name: '全局人格' }], active_persona_id: 'p-global', total: 1 }));
    if (path === '/v1/sessions/w/dialogue-policy' && req.method() === 'GET') {
      const fields = resolvedFields(savedFields);
      return route.fulfill(json(policyView(fields, savedRevision, currentOriginStatus)));
    }
    if (path === '/v1/sessions/w/dialogue-policy/preview' && req.method() === 'POST') {
      const body = req.postDataJSON() as { set: Partial<Record<TestFieldKey, TestPolicyValue>>; clear: TestFieldKey[] };
      requests.push({ method: 'preview', body });
      const proposedFields = applyChange(body, savedFields);
      return route.fulfill(json({
        current: policyView(resolvedFields(savedFields), savedRevision, currentOriginStatus),
        proposed: {
          override: proposedFields.private_may_stay_silent.session_override,
          effective: proposedFields.private_may_stay_silent.effective,
          source: proposedFields.private_may_stay_silent.source,
          fields: proposedFields,
        },
        preview_token: `token-${requests.length}`,
        expires_at: 9999999999,
      }));
    }
    if (path === '/v1/sessions/w/dialogue-policy' && req.method() === 'PUT') {
      const body = req.postDataJSON() as { set: Partial<Record<TestFieldKey, TestPolicyValue>>; clear: TestFieldKey[]; preview_token: string };
      requests.push({ method: 'save', body });
      savedFields = applyChange(body, savedFields);
      savedRevision += 1;
      return route.fulfill(json(policyView(savedFields, savedRevision, currentOriginStatus)));
    }
    if (path === '/v1/sessions/w/origin-binding' && req.method() === 'GET') {
      return route.fulfill(json({
        scope: channel,
        candidates: [{ scope: channel, instance_id: 'test-instance', display_name: '测试实例', enabled: true }],
        manually_bound: manuallyBound,
      }));
    }
    if (path === '/v1/sessions/w/origin-binding/preview' && req.method() === 'POST') {
      const body = req.postDataJSON() as { scope: 'onebot' | 'qqbot'; instance_id: string };
      requests.push({ method: 'origin-preview', body });
      const target = { scope: body.scope, instance_id: body.instance_id, display_name: '测试实例', enabled: true };
      return route.fulfill(json({
        current: policyView(resolvedFields(savedFields), savedRevision, currentOriginStatus),
        proposed: policyView(resolvedFields(savedFields), savedRevision, 'known'),
        target,
        preview_token: 'origin-token',
        expires_at: 9999999999,
      }));
    }
    if (path === '/v1/sessions/w/origin-binding' && req.method() === 'PUT') {
      const body = req.postDataJSON() as { scope: 'onebot' | 'qqbot' | null; instance_id: string | null; preview_token: string };
      requests.push({ method: 'origin-save', body });
      manuallyBound = body.scope !== null && body.instance_id !== null;
      currentOriginStatus = manuallyBound ? 'known' : 'unknown';
      return route.fulfill(json(policyView(resolvedFields(savedFields), savedRevision, currentOriginStatus)));
    }
    if (path.startsWith('/v1/')) return route.fulfill(json({ error: { code: 'not_found', message: '目标不存在', retriable: false } }, 404));
    return route.continue();
  });
  await page.goto(`${address}/s/w`, { waitUntil: 'domcontentloaded' });
  await page.locator('[data-testid="message-scroll"]').waitFor();
  return { page, requests, session };
}

describe('Web 会话对话设置', () => {
  it('保存当前群的分段上限，也可恢复默认', async (ctx) => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page } = await openChat('owner', 375, 'known', 'onebot', '100200300');
    const writes: unknown[] = [];
    await page.route('**/v1/sessions/w/group-reply-limit', (route) => {
      const body = route.request().postDataJSON();
      writes.push({ method: route.request().method(), body });
      return route.fulfill(json(body));
    });
    await page.getByRole('button', { name: '会话设置' }).click();
    const limit = page.getByLabel('每轮回复条数上限');
    const save = page.getByRole('button', { name: '保存', exact: true });
    expect(await limit.inputValue()).toBe('');
    await limit.selectOption('2');
    await save.click();
    await expect.poll(() => save.isDisabled()).toBe(true);
    expect(await limit.inputValue()).toBe('2');
    await limit.selectOption('');
    await save.click();
    await expect.poll(() => writes).toEqual([
      { method: 'PUT', body: { max_parts: 2 } },
      { method: 'PUT', body: { max_parts: null } },
    ]);
  }, 20000);

  it('快捷加入和移除当前群，不覆盖其他群或发送者', async (ctx) => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page } = await openChat('owner', 375, 'known', 'onebot', '100200300');
    let groups = ['100200301'];
    let generation = 4;
    const writes: unknown[] = [];
    await page.route('**/v1/settings/connectors', (route) => route.fulfill(json({ access: {
      editable: true, generation, fields: [
        { key: 'LING_ACCESS_MODE', value: 'whitelist' },
        { key: 'LING_ACCESS_LIST', value: ['100200302'] },
        { key: 'LING_ACCESS_GROUPS', value: groups },
      ],
    } })));
    await page.route('**/v1/settings/connectors/access', (route) => {
      const req = route.request();
      const body = req.postDataJSON() as { set: { LING_ACCESS_GROUPS: string[] } };
      writes.push({ method: req.method(), generation: req.headers()['if-match'], body });
      groups = body.set.LING_ACCESS_GROUPS;
      generation += 1;
      return route.fulfill(json({ state: 'active', generation }));
    });
    await page.getByRole('button', { name: '会话设置' }).click();
    const control = page.getByRole('checkbox', { name: '本群在白名单中' });
    await expect.poll(() => control.isEnabled()).toBe(true);
    expect(await control.isChecked()).toBe(false);
    await control.click();
    await expect.poll(async () => await control.isEnabled() && await control.isChecked()).toBe(true);
    await control.click();
    await expect.poll(async () => await control.isEnabled() && !(await control.isChecked())).toBe(true);
    expect(writes).toEqual([
      { method: 'PUT', generation: '4', body: { set: { LING_ACCESS_GROUPS: ['100200301', '100200300'] }, clear: [] } },
      { method: 'PUT', generation: '5', body: { set: { LING_ACCESS_GROUPS: ['100200301'] }, clear: [] } },
    ]);
  }, 20000);

  for (const width of [375, 1440]) {
    it(`逐字段显示来源并预览保存 set 与 clear，宽度 ${width}`, async (ctx) => {
      if (error) { console.warn(error); ctx.skip(); return; }
      const { page, requests } = await openChat('owner', width, 'known', 'onebot', '100200300');
      await page.getByRole('button', { name: '会话设置' }).click();
      const panel = page.getByRole('region', { name: '会话设置' });
      await panel.getByText('全局人格 · 全局').waitFor();
      expect(await panel.getByText(/群里被点名|必须回应|私聊回应偏好/).count()).toBe(0);
      await panel.getByText('即时判断 · 账号 test-instance').waitFor();
      expect(await panel.getByLabel('群聊判断').locator('option').first().textContent()).toContain('跟随账号 test-instance');
      await panel.getByLabel('休息时').selectOption('inherit');
      await panel.getByLabel('人格').selectOption('persona:none');
      await panel.getByLabel('群聊判断').selectOption('value:false');
      await panel.getByLabel('普通接话上限').selectOption('custom');
      await panel.getByRole('spinbutton', { name: '分钟内' }).fill('17');
      await panel.getByRole('spinbutton', { name: '轮' }).fill('8');
      await panel.getByRole('button', { name: '预览更改' }).click();
      await panel.getByText('仍会判断 · 本会话 → 可以稍后处理 · 全局').waitFor();
      await panel.getByText('即时判断 · 平台实例 → 即时判断 · 本会话').waitFor();
      expect(requests[0]).toEqual({
        method: 'preview',
        body: {
          set: { persona_id: null, group_attention_deferred: false, group_turn_budget: { minutes: 17, turns: 8 } },
          clear: ['rest_may_skip'],
        },
      });
      await panel.getByRole('button', { name: '确认保存' }).click();
      await panel.getByText('可以稍后处理 · 全局').waitFor();
      await panel.getByText('不注入人格 · 本会话').waitFor();
      expect(requests[1]).toEqual({
        method: 'save',
        body: {
          set: { persona_id: null, group_attention_deferred: false, group_turn_budget: { minutes: 17, turns: 8 } },
          clear: ['rest_may_skip'],
          preview_token: 'token-1',
        },
      });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    }, 20000);
  }

  it('私聊可单独恢复沉默设置，不呈现群聊处理选项', async ctx => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page, requests } = await openChat('owner', 375, 'known', 'onebot');
    await page.getByRole('button', { name: '会话设置' }).click();
    const panel = page.getByRole('region', { name: '会话设置' });
    await panel.getByText('希望尽量回应 · 本会话').waitFor();
    expect(await panel.getByText(/群里被点名|群聊判断|普通接话上限/).count()).toBe(0);
    await panel.getByLabel('私聊回应偏好').selectOption('inherit');
    await panel.getByRole('button', { name: '预览更改' }).click();
    await panel.getByText('希望尽量回应 · 本会话 → 按人设判断 · 全局').waitFor();
    await panel.getByRole('button', { name: '确认保存' }).click();
    await panel.getByText('按人设判断 · 全局').waitFor();
    expect(requests[1]).toEqual({
      method: 'save', body: { set: {}, clear: ['private_may_stay_silent'], preview_token: 'token-1' },
    });
  }, 20000);

  it('编辑预览内容后会重新获取预览令牌', async (ctx) => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page, requests } = await openChat('owner', 375, 'known', 'onebot', '100200300');
    await page.getByRole('button', { name: '会话设置' }).click();
    const panel = page.getByRole('region', { name: '会话设置' });
    await panel.getByLabel('普通接话上限').selectOption('custom');
      await panel.getByRole('spinbutton', { name: '分钟内' }).fill('17');
      await panel.getByRole('spinbutton', { name: '轮' }).fill('8');
    await panel.getByRole('button', { name: '预览更改' }).click();
    await panel.getByRole('button', { name: '返回修改' }).click();
    await panel.getByRole('spinbutton', { name: '轮' }).fill('9');
    await panel.getByRole('button', { name: '预览更改' }).click();
    expect(requests).toEqual([
      { method: 'preview', body: { set: { group_turn_budget: { minutes: 17, turns: 8 } }, clear: [] } },
      { method: 'preview', body: { set: { group_turn_budget: { minutes: 17, turns: 9 } }, clear: [] } },
    ]);
    await panel.getByText('17 分钟内 9 轮 · 本会话').waitFor();
  }, 20000);

  it('历史平台窗口来源未知时不套用实例覆盖', async (ctx) => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page } = await openChat('owner', 375, 'unknown', 'onebot', '100200300');
    await page.getByRole('button', { name: '会话设置' }).click();
    const panel = page.getByRole('region', { name: '会话设置' });
    await panel.getByText('平台实例来源未知', { exact: false }).waitFor();
    await panel.getByText('稍后一起看 · 全局', { exact: true }).waitFor();
    expect(await panel.getByText('即时判断 · 平台实例', { exact: true }).count()).toBe(0);
  }, 20000);

  it('历史平台会话可预览并确认来源绑定', async (ctx) => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page, requests } = await openChat('owner', 375, 'unknown', 'onebot');
    await page.getByRole('button', { name: '会话设置' }).click();
    const panel = page.getByRole('region', { name: '会话设置' });
    const origin = panel.getByRole('region', { name: '平台来源' });
    await origin.getByLabel('平台实例来源').selectOption('onebot:test-instance');
    await origin.getByRole('button', { name: '预览绑定' }).click();
    await origin.getByText('来源未知 → 测试实例').waitFor();
    await origin.getByRole('button', { name: '确认' }).click();
    await origin.getByText('onebot/test-instance').waitFor();
    expect(requests).toEqual([
      { method: 'origin-preview', body: { scope: 'onebot', instance_id: 'test-instance' } },
      { method: 'origin-save', body: { scope: 'onebot', instance_id: 'test-instance', preview_token: 'origin-token' } },
    ]);
  }, 20000);

  for (const width of [375, 1440]) {
    it(`重复点击只切换同一个会话面板，宽度 ${width}`, async (ctx) => {
      if (error) { console.warn(error); ctx.skip(); return; }
      const { page } = await openChat('owner', width);
      const button = page.getByRole('button', { name: '会话设置' });
      // 面板**只挂载一份**：收起时整个卸载，展开时重新挂载同一条会话。
      // 所以「开着」= 存在且可见，「收起」= 0 个；任何时刻都不会出现第 2 个。
      const panel = page.locator('#active-window-policy .window-policy');
      for (const open of [true, false, true, false, true]) {
        await button.click();
        await expect.poll(() => button.getAttribute('aria-expanded')).toBe(String(open));
        await expect.poll(() => panel.count()).toBe(open ? 1 : 0);
        expect(await panel.count()).toBeLessThanOrEqual(1);
      }
    }, 20000);
  }

  for (const [width, channel] of [[320, 'web'], [375, 'onebot'], [1440, 'onebot']] as const) {
    it(`会话工具单排显示，信息与设置共用一个侧栏，${channel} ${width}px`, async ctx => {
      if (error) { console.warn(error); ctx.skip(); return; }
      const { page } = await openChat('owner', width, 'known', channel, undefined, 'available');
      const bar = page.locator('.chat-titlebar__actions');
      const labels = ['搜索消息', '她的视角', '会话设置', '会话信息'];
      if (channel === 'web') {
        labels.unshift('语音通话');
        await bar.getByRole('button', { name: '语音通话' }).waitFor();
      }
      const buttons = bar.getByRole('button');
      await bar.getByRole('button', { name: '会话设置' }).waitFor();
      expect(await buttons.evaluateAll(nodes => nodes.map(n => n.getAttribute('aria-label')))).toEqual(labels);
      expect(await buttons.evaluateAll(nodes => {
        const rects = nodes.map(n => n.getBoundingClientRect());
        return nodes.every((n, i) => {
          const r = rects[i]!;
          return n.querySelector('svg') && !n.textContent?.trim() && r.top === rects[0]!.top &&
            r.left >= 0 && r.right <= innerWidth && n.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
        });
      })).toBe(true);
      const panel = page.getByTestId('chat-inspector-panel');
      await bar.getByRole('button', { name: '搜索消息' }).click();
      await page.getByTestId('in-chat-search-input').waitFor();
      await bar.getByRole('button', { name: '她的视角' }).click();
      await page.getByTestId('chat-pov-panel').waitFor();
      const settings = bar.getByRole('button', { name: '会话设置' });
      await settings.click();
      await panel.getByRole('region', { name: '会话设置' }).waitFor();
      expect(await panel.getByRole('tab').count()).toBe(0);
      expect(await panel.getByRole('button', { name: /关闭|收起面板/ }).count()).toBe(1);
      await page.keyboard.press('Escape');
      expect(await settings.evaluate(n => n === document.activeElement)).toBe(true);
      const info = bar.getByRole('button', { name: '会话信息' });
      await info.click();
      await panel.getByTestId('session-details').waitFor();
      expect(await panel.getByRole('button', { name: '取阅作品' }).count()).toBe(channel === 'web' ? 1 : 0);
      if (channel === 'web') {
        await panel.getByRole('button', { name: '取阅作品' }).click();
        const dialog = page.getByRole('dialog', { name: '本会话的定稿' });
        await dialog.waitFor();
        await page.keyboard.press('Escape');
        await dialog.waitFor({ state: 'detached' });
        expect(await panel.isVisible()).toBe(true);
      }
      await panel.getByRole('button', { name: '改名' }).click();
      await page.getByRole('textbox', { name: '会话名称' }).waitFor();
      expect(await panel.count()).toBe(0);
    }, 20000);
  }

  it('更多里的置顶跟随服务端结果，失败时保留原状态并可重试', async ctx => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page, session } = await openChat('owner', 375, 'known', 'onebot', '100200300');
    const writes: unknown[] = [];
    let pinned = false;
    await page.route('**/v1/sessions', route => route.fulfill(json({ sessions: [{ ...session, pinned }] })));
    await page.route('**/v1/sessions/w/pin', route => {
      const body = route.request().postDataJSON();
      writes.push([route.request().method(), body]);
      if (writes.length === 1) return route.fulfill(json({ error: { code: 'forbidden' } }, 403));
      pinned = body.pinned;
      return route.fulfill(json({ ...session, pinned }));
    });
    await page.getByTestId('chat-overview-toggle').click();
    const panel = page.getByTestId('chat-inspector-panel');
    await panel.getByTestId('session-details').waitFor();
    const toggle = panel.getByRole('switch', { name: '置顶会话' });
    expect(await toggle.count()).toBe(1);
    await toggle.click();
    const failure = page.getByText(/置顶失败/);
    await failure.waitFor();
    expect(await failure.evaluate(node => {
      const box = node.getBoundingClientRect();
      return node.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
    })).toBe(true);
    expect(await toggle.isChecked()).toBe(false);
    await toggle.click();
    await expect.poll(() => toggle.isChecked()).toBe(true);
    expect(await failure.count()).toBe(0);
    await toggle.click();
    await expect.poll(() => toggle.isChecked()).toBe(false);
    expect(writes).toEqual([['POST', { pinned: true }], ['POST', { pinned: true }], ['POST', { pinned: false }]]);
    await panel.getByTestId('density-compact').click();
    await page.locator('.messages__list--compact').waitFor({ state: 'attached' });
    await panel.getByText('会话详情', { exact: true }).click();
    await panel.getByText(session.title, { exact: true }).waitFor();
  }, 20000);

  it('平台普通成员看不到改名和置顶，空群不显示发言人', async ctx => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page } = await openChat('member', 375, 'known', 'onebot', '100200300');
    await page.getByTestId('chat-overview-toggle').click();
    const panel = page.getByTestId('chat-inspector-panel');
    await panel.getByTestId('session-details').waitFor();
    expect(await panel.getByRole('button', { name: '改名' }).count()).toBe(0);
    expect(await panel.getByRole('switch').count()).toBe(0);
    expect(await panel.getByText('最近发言').count()).toBe(0);
  }, 20000);

  it('本地识别不可用时不提供通话入口，仍可使用其他会话工具', async ctx => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page } = await openChat('owner', 375, 'not_applicable', 'web', undefined, 'unavailable');
    await page.getByRole('button', { name: '会话信息' }).click();
    await page.getByTestId('session-details').waitFor();
    expect(await page.getByTestId('voice-call-toggle').count()).toBe(0);
  }, 20000);

  it('成员看不到修改入口', async (ctx) => {
    if (error) { console.warn(error); ctx.skip(); return; }
    const { page } = await openChat('member', 1440, 'not_applicable', 'web', undefined, 'available');
    const bar = page.locator('.chat-titlebar__actions');
    await bar.getByRole('button', { name: '会话信息' }).click();
    await page.getByTestId('session-details').waitFor();
    expect(await page.getByRole('switch', { name: '置顶会话' }).count()).toBe(1);
    expect(await bar.getByRole('button', { name: '语音通话' }).count()).toBe(0);
    expect(await page.getByRole('button', { name: /会话设置|她的视角/ }).count()).toBe(0);
  }, 20000);
});

it('日志详情支持键盘展开，缓冲淘汰旧行后仍展开原消息', async (ctx) => {
  if (error) { console.warn(error); ctx.skip(); return; }
  const { page } = await openChat('owner', 375);
  const makeLog = (second: number, message: string) => ({
    timestamp: `2026-11-14T00:00:0${second}Z`, level: 'info', logger: 'ling.behavior',
    kind: 'behavior', event_name: 'inbound_received', message,
    attributes: { attributes: { reason: '这个原因只在详情里', external_event_id: `fixture-${second}` } },
  });
  const current = makeLog(2, 'QQ 群里夜落星河说：「[image]」 · 暂缓处理');
  let items = [makeLog(1, '旧记录'), current];
  await page.route('**/v1/logs*', (route) => route.fulfill(json({ items, buffered: 2, capacity: 2 })));
  await page.route('**/v1/logs/events*', (route) => route.fulfill(json({
    items: [], cursor: 0, has_more: false, gap: false,
  })));
  await page.goto(address + '/logs?view=events');
  await page.getByRole('button', { name: '更多筛选' }).click();
  await page.getByRole('link', { name: '本进程日志 →', exact: true }).click();
  expect(new URL(page.url()).search).toBe('?view=legacy');
  const row = page.getByTestId('logs-row').filter({ hasText: current.message });
  const summary = row.locator('summary');
  await summary.waitFor();
  expect(await row.getByText('这个原因只在详情里', { exact: true }).isVisible()).toBe(false);
  await summary.press('Enter');
  await row.getByText('这个原因只在详情里', { exact: true }).waitFor();
  items = [current, makeLog(3, '新记录')];
  await page.getByText('新记录', { exact: true }).waitFor();
  expect(await row.getByText('这个原因只在详情里', { exact: true }).isVisible()).toBe(true);
  expect(await page.getByTestId('logs-row').filter({ hasText: '新记录' }).locator('details[open]').count()).toBe(0);
}, 20000);
