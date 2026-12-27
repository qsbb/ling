// @vitest-environment jsdom
/**
 * QQ Phase 3：按群的群聊性格、群黑话管理（含跨群可见性）与兴趣度决策日志。
 *
 * ## 夹具
 *
 * 假后端照抄 `src/ling/api/routes/group_culture.py` + `domains/memory/group_jargon.py`
 * （提交 04fc7be）的行为：
 *
 * - `GET /groups`、`GET /{gid}/jargon` 返回**裸数组**；
 * - `POST /{gid}/jargon` 是按「群 + 归一化词条」的 upsert，`extra=forbid`：
 *   请求体带 `id` 一律 422（前端若误发 id，这里会红）；任何保存都把来源记为 `manual`；
 * - `DELETE` 成功是 204、无响应体；
 * - `PATCH /{gid}/settings` 只改请求体里出现的键（`exclude_unset`）。
 *
 * 每条正向断言尽量配一条反向：
 * - 「可跨群」只有在总开关打开时才生效 → 同一词条在开 / 关两种状态下各断言一次；
 * - 切换可见性 → 断言请求体里是**翻转后**的值，失败时界面回滚；
 * - 性格保存只发改了的键 → 没改的键不能出现在请求体里，且写到的是**当前所选的群**。
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { GroupCulturePanel } from './components/GroupCulturePanel';
import { GroupDecisionBadges } from './components/GroupDecisionBadges';
import { LogsList } from './components/LogsPage';
import {
  activityLabel,
  crossGroupCountFromLogEntry,
  crossGroupEffective,
  decisionFromLogEntry,
  formatGroupDecision,
  fromPercent,
  nextVisibility,
  normalizeCulture,
  normalizeTerm,
  personalityPatch,
  toPercent,
} from './groupCulture';
import type { GroupCultureSettings, GroupJargonItem, LogEntry } from './types';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

interface Call {
  url: string;
  method: string;
  body: Record<string, unknown> | null;
}

const GROUP_A = '100200300';
const GROUP_B = '100200301';
const NOW = '2026-12-02T10:00:00Z';

function culture(groupId: string, overrides: Partial<GroupCultureSettings> = {}): GroupCultureSettings {
  return {
    group_id: groupId,
    jargon_learning_enabled: false,
    allow_cross_group_export: true,
    activity_level: 0.5,
    repeat_willingness: 0.2,
    poke_preference: 'auto',
    updated_at: null,
    ...overrides,
  };
}

function jargonItem(groupId: string, overrides: Partial<GroupJargonItem> & Pick<GroupJargonItem, 'id' | 'term'>): GroupJargonItem {
  return {
    group_id: groupId,
    meaning: '',
    usage_example: '',
    tone: '',
    weight: 1,
    source: 'manual',
    visibility: 'group_only',
    enabled: true,
    created_at: NOW,
    updated_at: NOW,
    effective_weight: 1,
    ...overrides,
  };
}

function makeJargon(): Record<string, GroupJargonItem[]> {
  return {
    [GROUP_A]: [
      jargonItem(GROUP_A, {
        id: 'jrg_dian',
        term: '典',
        meaning: '经典言论，带点调侃',
        usage_example: '这话太典了',
        tone: '调侃',
        source: 'auto',
        visibility: 'cross_group_ok',
        weight: 3,
        effective_weight: 2.4,
      }),
      jargonItem(GROUP_A, { id: 'jrg_mo', term: '摸了', meaning: '今天不干活了' }),
    ],
    [GROUP_B]: [jargonItem(GROUP_B, { id: 'jrg_ye', term: '修仙', meaning: '熬夜', enabled: false })],
  };
}

interface FakeOptions {
  exportA?: boolean;
  failJargonSave?: boolean;
  failSettings?: boolean;
}

const JARGON_INPUT_KEYS = new Set(['term', 'meaning', 'usage_example', 'tone', 'weight', 'visibility', 'enabled']);
const CULTURE_INPUT_KEYS = new Set([
  'jargon_learning_enabled',
  'allow_cross_group_export',
  'activity_level',
  'repeat_willingness',
  'poke_preference',
]);

function installFakeBackend(options: FakeOptions = {}) {
  const calls: Call[] = [];
  const groups = [
    culture(GROUP_A, {
      jargon_learning_enabled: true,
      allow_cross_group_export: options.exportA ?? false,
      updated_at: NOW,
    }),
    culture(GROUP_B, { activity_level: 0.9, poke_preference: 'banter', updated_at: NOW }),
  ];
  const jargon = makeJargon();
  let seq = 0;

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : null;
    calls.push({ url, method, body });

    if (url === '/v1/group-culture/groups' && method === 'GET') return jsonResponse(groups);

    const match = /^\/v1\/group-culture\/([^/]+)\/(jargon|settings)(?:\/([^/]+))?$/.exec(url);
    if (!match) return jsonResponse({ error: { code: 'not_found', message: url } }, 404);
    const groupId = decodeURIComponent(match[1]!);
    const kind = match[2];
    const list = (jargon[groupId] ??= []);

    if (kind === 'settings' && method === 'PATCH') {
      if (options.failSettings) return jsonResponse({ error: { code: 'internal', message: 'boom' } }, 500);
      if (Object.keys(body ?? {}).some((k) => !CULTURE_INPUT_KEYS.has(k))) {
        return jsonResponse({ error: { code: 'validation_failed', message: 'extra' } }, 422);
      }
      const index = groups.findIndex((g) => g.group_id === groupId);
      const next = { ...groups[index]!, ...(body as object), updated_at: NOW } as GroupCultureSettings;
      groups[index] = next;
      return jsonResponse(next);
    }
    if (kind === 'jargon' && method === 'GET') return jsonResponse(list);
    if (kind === 'jargon' && method === 'POST') {
      if (options.failJargonSave) return jsonResponse({ error: { code: 'internal', message: 'boom' } }, 500);
      const payload = body ?? {};
      if (Object.keys(payload).some((k) => !JARGON_INPUT_KEYS.has(k)) || !payload.meaning) {
        return jsonResponse({ error: { code: 'validation_failed', message: 'bad body' } }, 422);
      }
      const term = normalizeTerm(String(payload.term));
      const index = list.findIndex((x) => x.term === term);
      const fields = { ...payload, term } as Partial<GroupJargonItem>;
      if (index >= 0) {
        const updated = { ...list[index]!, ...fields, source: 'manual', updated_at: NOW };
        list[index] = updated;
        return jsonResponse(updated);
      }
      seq += 1;
      const created = jargonItem(groupId, { id: `jrg_new_${seq}`, ...fields, term });
      list.push(created);
      return jsonResponse(created);
    }
    if (kind === 'jargon' && method === 'DELETE' && match[3]) {
      const id = decodeURIComponent(match[3]);
      const before = list.length;
      jargon[groupId] = list.filter((x) => x.id !== id);
      if (jargon[groupId]!.length === before) return jsonResponse({ error: { code: 'not_found', message: 'x' } }, 404);
      return new Response(null, { status: 204 });
    }
    return jsonResponse({ error: { code: 'not_found', message: url } }, 404);
  });

  vi.stubGlobal('fetch', fetchMock);
  return { calls, jargon, groups };
}

async function renderPanel(options: FakeOptions = {}, terms = true) {
  const backend = installFakeBackend(options);
  render(<GroupCulturePanel active={terms ? 'terms' : 'interaction'} />);
  await screen.findByTestId(terms ? 'group-jargon-item-jrg_dian' : 'group-personality-card');
  return backend;
}

/* ------------------------------------------------------------ 纯逻辑 */

describe('groupCulture helpers', () => {
  it('does not present an interest signal as a decision to send', () => {
    expect(formatGroupDecision({ decision: 'consider', score: 1, reason_code: 'group_scene' })).toBe(
      '交给角色判断 · 群聊动态',
    );
  });

  it('formats a group_interest_decided payload', () => {
    expect(formatGroupDecision({ decision: 'light_react', score: 0.42, reason_code: 'light_interest' })).toBe(
      '群聊决策: light_react · score=0.42 · 有点兴趣',
    );
    expect(
      formatGroupDecision({ decision: 'defer_and_watch', score: 0.6, reason_code: 'watch_topic', defer_seconds: 5 }),
    ).toBe('群聊决策: defer_and_watch · score=0.60 · 话题有点意思，先看看 · 观望 5s');
    expect(formatGroupDecision({ decision: 'ignore', score: 0, reason_code: 'mystery_code' })).toBe(
      '群聊决策: ignore · score=0.00 · mystery_code',
    );
  });

  it('cross-group export only takes effect when the item is cross_group_ok, enabled, AND the switch is on', () => {
    const item = { visibility: 'cross_group_ok' as const, enabled: true };
    expect(crossGroupEffective(item, true)).toBe(true);
    expect(crossGroupEffective(item, false)).toBe(false);
    expect(crossGroupEffective({ ...item, enabled: false }, true)).toBe(false);
    expect(crossGroupEffective({ ...item, visibility: 'group_only' }, true)).toBe(false);
  });

  it('flips visibility both ways', () => {
    expect(nextVisibility('group_only')).toBe('cross_group_ok');
    expect(nextVisibility('cross_group_ok')).toBe('group_only');
  });

  it('maps backend 0–1 values to slider percents and back', () => {
    expect(toPercent(0.42, 0.5)).toBe(42);
    expect(toPercent(7, 0.5)).toBe(100);
    expect(toPercent('x', 0.2)).toBe(20);
    expect(fromPercent(85)).toBe(0.85);
    expect(activityLabel(0)).toContain('潜水');
    expect(activityLabel(100)).toContain('话痨');
  });

  it('normalizes missing keys to backend defaults, unknown poke to auto', () => {
    expect(normalizeCulture({ group_id: GROUP_A, poke_preference: 'bogus' as never })).toEqual(culture(GROUP_A));
  });

  it('personality patch contains only changed keys, in backend units', () => {
    const saved = culture(GROUP_A);
    expect(personalityPatch(saved, { activity: 50, repeat: 20, poke: 'auto' })).toEqual({});
    expect(personalityPatch(saved, { activity: 85, repeat: 20, poke: 'poke_back' })).toEqual({
      activity_level: 0.85,
      poke_preference: 'poke_back',
    });
  });

  it('normalizes terms like the backend (NFKC + whitespace + case)', () => {
    expect(normalizeTerm('  ＹＹＤ  ')).toBe('yyd');
    expect(normalizeTerm('a   b')).toBe('a b');
  });

  it('reads decisions only from group_interest_decided, from either attribute layer', () => {
    const payload = { decision: 'reply', score: 1, reason_code: 'directly_addressed', defer_seconds: null };
    const inner = { event_name: 'group_interest_decided', attributes: { attributes: payload } };
    const outer = { event_name: 'group_interest_decided', attributes: payload };
    expect(decisionFromLogEntry(inner)?.reason_code).toBe('directly_addressed');
    expect(decisionFromLogEntry(outer)?.decision).toBe('reply');
    // 同样的键出现在别的事件里，不能被当成群聊决策
    expect(decisionFromLogEntry({ event_name: 'turn_completed', attributes: payload })).toBeNull();
    expect(decisionFromLogEntry({ event_name: 'group_interest_decided', attributes: { score: 1 } })).toBeNull();
  });

  it('cross-group count comes from mutual_group_jargon_count > 0', () => {
    expect(crossGroupCountFromLogEntry({ attributes: { attributes: { mutual_group_jargon_count: 2 } } })).toBe(2);
    expect(crossGroupCountFromLogEntry({ attributes: { mutual_group_jargon_count: 0 } })).toBe(0);
    expect(crossGroupCountFromLogEntry({ attributes: {} })).toBe(0);
  });
});

/* ------------------------------------------------------------ 群聊性格（按群） */

describe('GroupPersonalityCard', () => {
  it('shows the selected group personality and PATCHes only changed keys to that group', async () => {
    const { calls } = await renderPanel({}, false);
    expect(screen.queryByTestId('group-activity-slider')).toBeNull();
    expect(screen.queryByTestId('group-personality-save')).toBeNull();

    fireEvent.click(within(screen.getByRole('radiogroup', { name: '跟读群消息' })).getByRole('radio', { name: '不允许' }));
    fireEvent.click(within(screen.getByRole('radiogroup', { name: '回应戳一戳' })).getByRole('radio', { name: '不允许' }));
    expect(screen.queryByTestId('group-poke-poke_back')).toBeNull();
    expect(calls.some(call => call.method === 'PATCH')).toBe(false);
    fireEvent.click(screen.getByTestId('group-personality-save'));

    await screen.findByText('群互动偏好已保存。');
    const patch = calls.find((c) => c.method === 'PATCH');
    expect(patch?.url).toBe(`/v1/group-culture/${GROUP_A}/settings`);
    expect(patch?.body).toEqual({ repeat_willingness: 0, poke_preference: 'ignore' });
    expect(screen.queryByTestId('group-personality-save')).toBeNull();
  });

  it('switching group shows that group\'s own personality, dropping the unsaved draft', async () => {
    await renderPanel({}, false);
    fireEvent.click(within(screen.getByRole('radiogroup', { name: '跟读群消息' })).getByRole('radio', { name: '不允许' }));
    fireEvent.change(screen.getByTestId('group-culture-select'), { target: { value: GROUP_B } });
    await screen.findByText(/旧版活跃度为 90/);
    expect(screen.getByText(/旧版活跃度为 90/)).toBeTruthy();
    expect(screen.getByText(/被戳时可以开个玩笑/)).toBeTruthy();
    expect(screen.queryByTestId('group-personality-save')).toBeNull();
  });
});

/* ------------------------------------------------------------ 群黑话 */

describe('GroupJargonManager', () => {
  it('lists entries with source tags, visibility pills and enabled switches', async () => {
    await renderPanel({ exportA: true });
    const row = screen.getByTestId('group-jargon-item-jrg_dian');
    expect(within(row).getByText('典')).toBeTruthy();
    expect(within(row).getByText('经典言论，带点调侃')).toBeTruthy();
    expect(within(row).getByText('例：这话太典了')).toBeTruthy();
    expect(screen.getByTestId('group-jargon-source-jrg_dian').textContent).toBe('自动学习');
    expect(screen.getByTestId('group-jargon-source-jrg_mo').textContent).toBe('手动');
    expect(screen.getByTestId('group-jargon-visibility-jrg_dian').textContent).toBe('可跨群');
    expect(screen.getByTestId('group-jargon-visibility-jrg_mo').textContent).toBe('仅本群');
    expect((screen.getByTestId('group-jargon-enabled-jrg_dian') as HTMLInputElement).checked).toBe(true);
    expect(screen.queryByTestId('group-cross-export-off-hint')).toBeNull();
  });

  it('marks cross_group_ok entries as not effective while the export switch is off', async () => {
    await renderPanel({ exportA: false });
    expect(screen.getByTestId('group-jargon-visibility-jrg_dian').textContent).toBe('可跨群（未生效）');
    expect(screen.getByTestId('group-cross-export-off-hint')).toBeTruthy();
  });

  it('turning the export switch on PATCHes only that key and clears the dormant mark', async () => {
    const { calls } = await renderPanel({ exportA: false });
    fireEvent.click(screen.getByTestId('group-cross-export-toggle'));
    await waitFor(() => expect(screen.getByTestId('group-jargon-visibility-jrg_dian').textContent).toBe('可跨群'));
    const patch = calls.find((c) => c.method === 'PATCH');
    expect(patch?.url).toBe(`/v1/group-culture/${GROUP_A}/settings`);
    expect(patch?.body).toEqual({ allow_cross_group_export: true });
  });

  it('rolls the switch back when the settings PATCH fails', async () => {
    await renderPanel({ failSettings: true });
    const toggle = screen.getByTestId('group-auto-learn-toggle') as HTMLInputElement;
    expect(toggle.checked).toBe(true);
    fireEvent.click(toggle);
    await screen.findByRole('alert');
    expect((screen.getByTestId('group-auto-learn-toggle') as HTMLInputElement).checked).toBe(true);
  });

  it('one-click visibility toggle POSTs the whole entry with the flipped value and no id', async () => {
    const { calls } = await renderPanel({ exportA: true });
    fireEvent.click(screen.getByTestId('group-jargon-visibility-jrg_mo'));
    await waitFor(() => expect(screen.getByTestId('group-jargon-visibility-jrg_mo').textContent).toBe('可跨群'));
    const post = calls.find((c) => c.method === 'POST');
    expect(post?.url).toBe(`/v1/group-culture/${GROUP_A}/jargon`);
    expect(post?.body).toEqual({
      term: '摸了',
      meaning: '今天不干活了',
      usage_example: '',
      tone: '',
      weight: 1,
      visibility: 'cross_group_ok',
      enabled: true,
    });
  });

  it('reverts the visibility pill when the save fails', async () => {
    await renderPanel({ exportA: true, failJargonSave: true });
    fireEvent.click(screen.getByTestId('group-jargon-visibility-jrg_mo'));
    await screen.findByRole('alert');
    expect(screen.getByTestId('group-jargon-visibility-jrg_mo').textContent).toBe('仅本群');
  });

  it('owner edits turn an auto entry into manual (server decides), disabling keeps visibility', async () => {
    const { calls } = await renderPanel({ exportA: true });
    fireEvent.click(screen.getByTestId('group-jargon-enabled-jrg_dian'));
    await waitFor(() => expect(screen.getByTestId('group-jargon-source-jrg_dian').textContent).toBe('手动'));
    expect((screen.getByTestId('group-jargon-enabled-jrg_dian') as HTMLInputElement).checked).toBe(false);
    expect(calls.find((c) => c.method === 'POST')?.body).toMatchObject({
      term: '典',
      enabled: false,
      visibility: 'cross_group_ok',
      weight: 3,
    });
  });

  it('adds a manual entry, validating empty meaning and normalized duplicates first', async () => {
    const { calls } = await renderPanel();
    fireEvent.click(screen.getByTestId('group-jargon-add'));
    fireEvent.change(screen.getByTestId('group-jargon-term-input'), { target: { value: '绷不住' } });
    fireEvent.click(screen.getByTestId('group-jargon-save'));
    expect(screen.getByTestId('group-jargon-form-error').textContent).toContain('释义');

    fireEvent.change(screen.getByTestId('group-jargon-term-input'), { target: { value: ' 典 ' } });
    fireEvent.change(screen.getByTestId('group-jargon-meaning-input'), { target: { value: '重复' } });
    fireEvent.click(screen.getByTestId('group-jargon-save'));
    expect(screen.getByTestId('group-jargon-form-error').textContent).toContain('已经有「典」');
    expect(calls.some((c) => c.method === 'POST')).toBe(false);

    fireEvent.change(screen.getByTestId('group-jargon-term-input'), { target: { value: '绷不住' } });
    fireEvent.change(screen.getByTestId('group-jargon-meaning-input'), { target: { value: '忍不住笑' } });
    fireEvent.change(screen.getByTestId('group-jargon-tone-input'), { target: { value: '玩笑' } });
    fireEvent.change(screen.getByTestId('group-jargon-visibility-input'), { target: { value: 'cross_group_ok' } });
    fireEvent.click(screen.getByTestId('group-jargon-save'));

    await screen.findByTestId('group-jargon-item-jrg_new_1');
    expect(calls.find((c) => c.method === 'POST')?.body).toEqual({
      term: '绷不住',
      meaning: '忍不住笑',
      usage_example: '',
      tone: '玩笑',
      visibility: 'cross_group_ok',
      enabled: true,
    });
    expect(screen.getByTestId('group-jargon-source-jrg_new_1').textContent).toBe('手动');
  });

  it('edits keep the term read-only and upsert by that term', async () => {
    const { calls } = await renderPanel();
    fireEvent.click(screen.getByTestId('group-jargon-edit-jrg_mo'));
    expect((screen.getByTestId('group-jargon-term-input') as HTMLInputElement).readOnly).toBe(true);
    const meaning = screen.getByTestId('group-jargon-meaning-input') as HTMLInputElement;
    expect(meaning.value).toBe('今天不干活了');
    fireEvent.change(meaning, { target: { value: '摸鱼收工' } });
    fireEvent.click(screen.getByTestId('group-jargon-save'));
    await screen.findByText('摸鱼收工');
    expect(calls.find((c) => c.method === 'POST')?.body).toMatchObject({ term: '摸了', meaning: '摸鱼收工', weight: 1 });
    // upsert 命中同一条：没有多出第二条
    expect(screen.getAllByTestId(/^group-jargon-item-/)).toHaveLength(2);
  });

  it('deletes only after confirmation (204, no body)', async () => {
    const { calls } = await renderPanel();
    fireEvent.click(screen.getByTestId('group-jargon-delete-jrg_mo'));
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false);
    fireEvent.click(screen.getByTestId('group-jargon-confirm-delete-jrg_mo'));
    await waitFor(() => expect(screen.queryByTestId('group-jargon-item-jrg_mo')).toBeNull());
    expect(calls.find((c) => c.method === 'DELETE')?.url).toBe(`/v1/group-culture/${GROUP_A}/jargon/jrg_mo`);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('switching groups loads that group\'s entries and switches', async () => {
    const { calls } = await renderPanel();
    fireEvent.change(screen.getByTestId('group-culture-select'), { target: { value: GROUP_B } });
    await screen.findByTestId('group-jargon-item-jrg_ye');
    expect(screen.queryByTestId('group-jargon-item-jrg_dian')).toBeNull();
    expect(calls.some((c) => c.method === 'GET' && c.url === `/v1/group-culture/${GROUP_B}/jargon`)).toBe(true);
    expect((screen.getByTestId('group-auto-learn-toggle') as HTMLInputElement).checked).toBe(false);
    expect(screen.getByTestId('group-jargon-item-jrg_ye').className).toContain('gc-item--disabled');
  });

  it('shows an empty state when there are no groups', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse([])));
    render(<GroupCulturePanel active="interaction" />);
    await screen.findByTestId('group-culture-no-groups');
    expect(screen.queryByTestId('group-personality-card')).toBeNull();
  });
});

/* ------------------------------------------------------------ 日志页决策透视 */

function logEntry(event: string, attributes: Record<string, unknown>, message = '群聊兴趣度已判定'): LogEntry {
  return {
    timestamp: '2026-12-02T10:00:00+00:00',
    level: 'INFO',
    logger: 'ling.kernel.inbound_intake',
    message,
    event_name: event,
    attributes,
    kind: 'behavior',
  };
}

describe('logs: group interest decisions', () => {
  it('shows the decision chip on a group_interest_decided row', () => {
    render(
      <LogsList
        items={[
          logEntry('group_interest_decided', {
            attributes: {
              window_id: 'win_1',
              turn_id: null,
              decision: 'light_react',
              score: 0.42,
              reason_code: 'light_interest',
              defer_seconds: null,
              repeat_candidate: false,
            },
          }),
        ]}
        level="all"
        showLogger={false}
      />,
    );
    expect(screen.getByTestId('logs-group-decision-chip').textContent).toBe(
      '群聊决策: light_react · score=0.42 · 有点兴趣',
    );
    expect(screen.queryByTestId('logs-group-decision-cross')).toBeNull();
  });

  it('shows a cross-group hint when context carries mutual_group_jargon_count', () => {
    render(
      <LogsList
        items={[logEntry('context_compiled', { attributes: { mutual_group_jargon_count: 2 } }, '对话上下文已装配')]}
        level="all"
        showLogger={false}
      />,
    );
    expect(screen.getByTestId('logs-group-decision-cross').textContent).toBe('命中共同群友的跨群梗 ×2（来源群不公开）');
    expect(screen.queryByTestId('logs-group-decision-chip')).toBeNull();
  });

  it('renders nothing extra for other events, even with look-alike keys', () => {
    render(
      <LogsList
        items={[logEntry('turn_completed', { attributes: { decision: 'reply', score: 1 } }, '普通日志')]}
        level="all"
        showLogger={false}
      />,
    );
    expect(screen.queryByTestId('logs-group-decision')).toBeNull();
  });

  it('badge tone follows the action', () => {
    render(<GroupDecisionBadges decision={{ decision: 'reply', score: 0.9, reason_code: 'topic_interest' }} />);
    expect(screen.getByTestId('group-decision-chip').className).toContain('gc-decision__chip--reply');
  });
});
