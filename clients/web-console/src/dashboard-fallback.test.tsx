// 模型说明、推荐查看间隔与实际查看记录属于不同来源。
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  DashboardBody,
  PhoneBody,
} from './components/DashboardPage';
import type { FallbackNotice } from './types';

const NOOP = () => undefined;
const AS_OF = '2026-11-08T02:30:00Z';

const PHONE_FALLBACK_EMPTY: FallbackNotice = {
  upstream: 'schedule',
  used: true,
  state: 'empty',
  source: 'domain_default',
  reason: '今天还没有日程，先按默认每 20 分钟看一次手机',
};

/** 正常：日程按她的时间轴算出来的。`reason` 必须是 null。 */
const PHONE_NO_FALLBACK: FallbackNotice = {
  upstream: 'schedule',
  used: false,
  state: 'ready',
  source: 'upstream',
  reason: null,
};

/** 场景不明时 presence 段的标记（`presence/service.py::SCENE_DEFAULT_REASON`）。 */
const PRESENCE_FALLBACK: FallbackNotice = {
  upstream: 'scene',
  used: true,
  state: 'empty',
  source: 'domain_default',
  reason: '场景不明（没有有效场景 / 已过期），按未知处理，不冒充她在做什么',
};

function renderPhone(data: Record<string, unknown>): string {
  return renderToStaticMarkup(h(PhoneBody, { data, asOf: AS_OF, timezone: 'Asia/Shanghai' }));
}

function renderDashboard(sections: Record<string, unknown>, owner = false): string {
  return renderToStaticMarkup(
    h(DashboardBody, {
      owner,
      data: { schema_version: 'v1', generated_at: AS_OF, timezone: 'Asia/Shanghai', sections } as never,
      onOpenNow: NOOP,
      onOpenChat: NOOP,
      onOpenSettings: NOOP,
      onRetry: NOOP,
    }),
  );
}

/** 一块「查到了、非空」的分段。 */
function section(data: Record<string, unknown>): Record<string, unknown> {
  return { status: 'ok', as_of: AS_OF, data };
}

/** 其余分段给一份最小可用载荷，让整页能渲染出来（只关心 phone / presence 两块）。 */
function sectionsWith(overrides: Record<string, Record<string, unknown>>): Record<string, unknown> {
  const base: Record<string, Record<string, unknown>> = {
    activity: section({ state: 'running', kind: 'reading', origin: 'simulated' }),
    presence: section({
      availability: 'available',
      social_load: 20,
      describe: '状态正常，可以随时说话',
      fallback: { ...PHONE_NO_FALLBACK, upstream: 'scene' },
    }),
    affect: section({ emotion: 'calm', intensity: 0.4 }),
    phone: section({
      state: 'idle',
      last_looked_at: '2026-11-08T02:10:00Z',
      next_look_at: '2026-11-08T02:50:00Z',
      next_look_interval_minutes: 20,
      fallback: PHONE_NO_FALLBACK,
    }),
    proactive: section({ pending_count: 0, delivery_enabled: false, gate_reasons: [] }),
    agenda: section({ plans: [], commitments: [], goals: [] }),
    memories: section({ items: [] }),
    timeline: section({ items: [] }),
    relationship: section({ familiarity: 0.2, trust: 0.1 }),
    connectivity: section({ channels: [], bound_model_roles: [] }),
  };
  return { ...base, ...overrides };
}

describe('手机只显示有记录的行为和明确的下次考虑时间', () => {
  it.each([0, 10, 45])('间隔 %i 分钟不能证明看过手机，也不能排定下次查看', (minutes) => {
    const data = { next_look_interval_minutes: minutes, fallback: PHONE_FALLBACK_EMPTY };
    const markup = renderDashboard(sectionsWith({ phone: { status: 'empty', as_of: AS_OF, data } }));
    expect(markup).toContain('暂无查看记录');
    expect(markup).not.toMatch(/分钟看一次|默认|还没拿起|手机放下|下次考虑|还没有日程/);
  });

  it('单有设备预期时仍保留未读空态，不暴露内部目的', () => {
    const data = {
      expected_devices: {
        phone: { available: true, notices: false, purpose: '私人用途' },
        computer: { in_use: true, available: false },
      },
    };
    const html = renderPhone(data);
    expect(html).toContain('暂无查看记录');
    expect(html).toContain('本段预期');
    expect(html).toContain('手机 方便查看，察觉不到提醒');
    expect(html).toContain('电脑 在用，不便查看');
    expect(html).not.toMatch(/私人用途|上次查看|下次考虑查看/);
  });

  it('只有下次考虑时间也不能推断已经看过', () => {
    const html = renderPhone({ state: 'idle', next_look_at: '2026-11-08T02:31:00Z', fallback: PHONE_FALLBACK_EMPTY });
    expect(html).toContain('暂无查看记录');
    expect(html).toMatch(/下次考虑查看 \d\d:\d\d/);
    expect(html).not.toMatch(/手机放下|上次查看|默认/);
  });

  it.each(['2026-11-08T02:29:00Z', AS_OF, null, 'bad-date'])('过期、到点或缺失的下一次时间 %s 不当成未来', (next) => {
    const markup = renderDashboard(sectionsWith({
      phone: section({ state: 'idle', last_looked_at: '2026-11-08T02:10:00Z', next_look_at: next }),
    }));
    expect(markup).toContain('上次查看 10:10');
    expect(markup).not.toContain('下次考虑查看');
  });

  it('日期不同要显示日期，无法确认采集时间时不推断下次', () => {
    const data = { last_looked_at: '2026-11-07T02:10:00Z', next_look_at: '2026-11-09T02:20:00Z' };
    const markup = renderPhone(data);
    expect(markup).toContain('上次查看 11-07 10:10');
    expect(markup).toContain('下次考虑查看 11-09 10:20');
    expect(renderToStaticMarkup(h(PhoneBody, { data }))).not.toContain('下次考虑查看');
  });

  it.each([PHONE_NO_FALLBACK, PHONE_FALLBACK_EMPTY, undefined])('上次和下次独立于推荐间隔的来源', (fallback) => {
    const html = renderPhone({
      state: 'idle', last_looked_at: '2026-11-08T02:10:00Z',
      next_look_at: '2026-11-08T02:50:00Z', fallback,
    });
    expect(html).toMatch(/上次查看 \d\d:10/);
    expect(html).toMatch(/下次考虑查看 \d\d:50/);
    expect(html).not.toMatch(/暂无查看记录|默认|真实状态/);
  });

  it('正在看时只显示应用和起始时间', () => {
    const html = renderPhone({
      state: 'watching', watching_app: 'qq', watching_since: AS_OF,
      next_look_at: AS_OF, fallback: PHONE_FALLBACK_EMPTY,
    });
    expect(html).toContain('正在看手机');
    expect(html).toContain('qq');
    expect(html).toMatch(/从 \d\d:30 起/);
    expect(html).not.toMatch(/下次|默认|等她收起/);
  });

  it('手机读取失败保留重试，不能当作无查看记录', () => {
    const html = renderDashboard(sectionsWith({ phone: { status: 'unavailable', as_of: '' } }));
    expect(html).toContain('暂时读不到这块数据');
    expect(html).toContain('重试');
    expect(html).not.toContain('暂无查看记录');
  });
});

describe('场景、睡眠和交流负担独立呈现', () => {
  it.each([
    ['available', 0, '正常', '已经睡着了。'],
    ['low', 80, '较重', '昨晚半夜醒过一回，躺了一阵才又睡着。'],
  ] as const)('主人可读睡眠经过，%s 只表示交流负担', (availability, social_load, label, summary) => {
    const data = sectionsWith({
      presence: section({ availability, social_load, sleep_summary: summary }),
      connectivity: section({ channels: [], bound_model_roles: ['dialogue.fast'] }),
    });
    const html = renderDashboard(data, true);
    expect(html).toContain(summary);
    expect(html).toContain('交流负担' + label);
    expect(html).toContain('data-testid="dash-交流负担"');
    expect(html).not.toMatch(/精力|有点乏|可用性|可以聊|在休息/);
    expect(renderDashboard(data)).not.toContain(summary);
  });

  function withScene(scene: Record<string, unknown>, activity = { status: 'empty', data: {}, as_of: AS_OF }) {
    return renderDashboard(sectionsWith({
      activity,
      presence: section({
        availability: 'resting', social_load: 30,
        describe_note: '状态正常，可以随时说话', describe: '你现在很累',
        scene: { note: '你此刻的状态：这是你的模拟生活', ...scene },
        fallback: scene.state === 'unknown' ? PRESENCE_FALLBACK : undefined,
      }),
    }));
  }

  it.each([true, false])('空场景（expired=%s）仅呈现一处空态，旧版 resting 只保留交流负担数值', (expired) => {
    const html = withScene({ state: 'unknown', expired, note: '上一次的场景已经过期' });
    expect(html.match(/暂无当前活动记录/g)).toHaveLength(1);
    expect(html).not.toMatch(/在休息|可以聊|交流负担正常|交流负担较重/);
    expect(html).toMatch(/data-testid="dash-交流负担"[\s\S]*<strong>30<\/strong>/);
    expect(html).not.toMatch(/已过期|随时说话|你现在很累|默认值|真实状态|场景不明/);
  });

  it('把日程里的散步和内部忙闲分类分开，超过有效期后不继续声称外出', () => {
    const walk = {state:'errand', expired:false, origin:'simulated', simulation_name:'散步',
      valid_until:'2099-01-02T00:30:00Z'};
    const running = withScene(walk);
    expect(running).toContain('正在散步');
    expect(running).not.toMatch(/外出办事|你此刻的状态/);
    const ended = withScene({...walk, valid_until:'2020-01-01T00:30:00Z'});
    expect(ended).toContain('暂无当前活动记录');
    expect(ended).not.toMatch(/正在散步|外出办事/);
    const body = withScene({...walk, state:'focus', simulation_name:'日常活动'});
    expect(body).toContain('正在进行日常活动');
    expect(body).not.toMatch(/正在吃饭|正在喝水/);
    expect(withScene({...walk, expired:true})).not.toContain('散步');
    expect(withScene({...walk, origin:'tool_receipt'})).toContain('外出办事');
  });

  it('有当前活动时只呈现活动本身和来源', () => {
    const html = withScene({ state: 'chat', expired: false, origin: 'simulated' },
      { status: 'ok', as_of: AS_OF, data: { state: 'running', kind: 'reading', origin: 'tool_receipt' } });
    expect(html).toContain('读书');
    expect(html).toContain('工具回执');
    expect(html).not.toMatch(/正在聊天|你的模拟生活|暂无当前活动记录/);
  });

  it('有效场景区分模拟与工具回执，过期场景不冒充当前活动', () => {
    const scene = { state: 'chat', expired: false, origin: 'simulated' };
    const active = withScene(scene);
    expect(active).toContain('正在聊天');
    expect(active).toContain('模拟日常');
    expect(active).not.toMatch(/你的模拟生活|暂无当前活动记录|随时说话/);
    const observed = withScene({ ...scene, origin: 'tool_receipt' });
    expect(observed).toContain('工具回执');
    expect(observed).not.toContain('模拟日常');
    const expired = withScene({ ...scene, expired: true });
    expect(expired).toContain('暂无当前活动记录');
    expect(expired).not.toContain('正在聊天');
  });
});

describe('正在忙什么：媒体活动是真实状态，不是含糊的「在忙」', () => {
  it('自己的会话：说出在看什么、从什么时候起', () => {
    const html = renderDashboard({
      phone: section({ state: 'idle' }),
      media: section({
        kind: 'video_watch',
        started_at: '2026-11-08T02:12:00Z',
        in_my_session: true,
        activity_id: 'act_1',
      }),
    });
    expect(html).toContain('正在忙什么');
    expect(html).toContain('正在看视频');
    expect(html.match(/看视频/g)).toHaveLength(1);
    // 起算时间要给出来，否则"正在看"没有时间感
    expect(html).toMatch(/从 \d{2}:\d{2} 起/);
    // 自己这边不该出现"细节不在这一侧"那句
    expect(html).not.toContain('细节不在这一侧');
  });

  it('别人的会话：只说"正忙着看东西"，不说在看什么、也不说细节在哪', () => {
    const html = renderDashboard({
      phone: section({ state: 'idle' }),
      media: section({
        kind: 'bilibili_feed',
        started_at: '2026-11-08T02:12:00Z',
        in_my_session: false,
      }),
    });
    expect(html).toContain('正忙着看东西');
    expect(html).not.toMatch(/刷视频|别的会话|细节不在这一侧/);
  });

  it('没有媒体活动时整张卡不渲染（不摆空壳）', () => {
    const html = renderDashboard({
      phone: section({ state: 'idle' }),
      media: { status: 'empty', data: {} },
    });
    expect(html).not.toContain('正在忙什么');
  });

  it('直播状态使用可读名称', () => {
    const html = renderDashboard({
      phone: section({ state: 'idle' }),
      media: section({ kind: 'livestream', started_at: null, in_my_session: true }),
    });
    expect(html).toContain('正在看直播');
  });
});
