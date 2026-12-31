/**
 * 总览：登录后「她此刻怎样」的全局快照。
 * 每块标注采集时刻 as_of，区分 empty 与 unavailable，候选不等于已发送。
 */
import { lazy, Suspense, createContext, useContext, useCallback, useEffect, useRef, useState } from 'react';
import { eventTime, isResting, restByItem, restSummary } from '../life/restModel';
import { useTimelineClock } from '../life/useTimelineClock';
import { RestLines } from './RestLines';
import { panelNames } from '../dashboardPanels';
import { commitmentKind, commitmentStatus } from '../life/commitments';
import { DashboardRoom } from './DashboardRoom';
import { RecentStories } from './DashboardStories';
import type { DormMemory } from '../dorm/Dorm';
import { navigate, useLocationHref } from '../route';
import { api, ApiError } from '../api';
import {
  activityName, factOriginLabel, formatDayTimeInZone, formatInZone, formatRangeInZone,
  intentDayRange, intentSourceLabel, intentStateLabel, ongoingActivity,
} from '../life/timelineModel';
import { explainError, type ExplainedError } from '../errors';
import { formatClock, formatDayTime, isToday } from '../format';
import { EMOTION_LABELS, ORIGIN_LABELS as ORIGIN_LABEL } from '../shared/labels';
import type {
  DashboardPayload,
  DashboardSection,
  IntentTeaserOut,
  OutlineRelation,
  TimelineState,
  TodayOutlineItem,
  TodayOutlineOut,
} from '../types';
import { AlertIcon, RefreshIcon } from './Icons';
import '../life-overview.css';

export { formatClock, formatDayTime, isToday };

const Dorm = lazy(() => import('../dorm/Dorm'));

interface DashboardPageProps {
  owner?: boolean;
  roomMemory?: DormMemory;
  onOpenNow: () => void;
  onOpenChat: () => void;
  onOpenSettings: () => void;
  onOpenRelationships?: () => void;
  onOpenModel?: () => void;
  cache?: DashboardCache;
}

const STATE_LABEL: Record<string, string> = {
  proposed: '想去',
  running: '进行中',
  paused: '暂停',
  completed: '做完',
  failed: '没做成',
  cancelled: '取消',
};

// 旧版 resting 没有提供交流负担的判断，也不能据此认定她在休息。
const LOAD_LABEL: Record<string, string> = {
  available: '正常',
  low: '较重',
};

const PLAN_LEVEL_LABEL: Record<string, string> = {
  tentative: '还没定',
  confirmed: '已约定',
  soft: '随口提的',
};

export function emotionLabel(value: unknown): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '未知';
  return EMOTION_LABELS[raw] ?? raw;
}

const PLAN_STATE_LABEL: Record<string, string> = {
  planned: '计划中',
  active: '进行中',
  done: '已结束',
  cancelled: '已取消',
  skipped: '跳过了',
};

export { commitmentStateLabel } from '../life/commitments';

export function planStateLabel(value: unknown): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '';
  return PLAN_STATE_LABEL[raw] ?? raw;
}

export type CardSpan = 3 | 6 | 12;

export const CARD_LIST_PREVIEW = 3;

// 同一分钟采集的分段共用页头时间。单独刷新的分段保留各自的采集时间。
const SnapshotTime = createContext<Pick<DashboardPayload, 'generated_at' | 'timezone'> | null>(null);

export interface CardProps {
  title: string;
  section?: DashboardSection;
  loading?: boolean;
  span?: CardSpan;
  /**
   * 锚点目标。
   *
   * 只给「渠道与模型」用：它在页尾，读不到时页顶那条告警要能跳过来，
   * 否则人得自己判断"她说不出话"是哪里出的问题。
   */
  id?: string;
  action?: { label: string; onClick: () => void };
  /**
   * 这块读不到时的重试。
   *
   * 服务端只有一个聚合 `/v1/dashboard`，所以"重试这一块"实际是重新取整页；
   * 已经拿到的卡片会原样留着，不会退回加载态，只有仍是 unavailable 的那块
   * 继续显示告警——这样一次局部失败不会被放大成整页失败。
   */
  onRetry?: () => void;
  /** 空态中仍有可展示的信息，例如主动联系权限。 */
  renderWhenEmpty?: boolean;
  children: (data: Record<string, unknown>) => React.ReactNode;
}

/**
 * 统一的卡片外壳。
 *
 * 三态在这里一次处理完：加载中/空/失败各有各的样子，领域卡片只管
 * "拿到数据之后怎么画"。这样任何一块的失败都不会传染给整页。
 */
export function Card({
  title,
  section,
  loading = false,
  span = 6,
  id,
  action,
  onRetry,
  renderWhenEmpty,
  children,
}: CardProps) {
  const snapshot = useContext(SnapshotTime);
  const snapshotMinute = Math.floor(Date.parse(snapshot?.generated_at ?? '') / 60_000);
  const asOf = section?.as_of;
  const status = section?.status ?? (loading ? 'loading' : 'missing');
  return (
    <section
      className={`dash-card dash-card--span${span}`}
      data-testid={`dash-${title}`}
      {...(id ? { id } : {})}
    >
      <header className="dash-card__head">
        <h3 className="dash-card__title">{title}</h3>
        <div className="dash-card__meta">
          {(status === 'ok' || status === 'empty') && asOf &&
            Math.floor(Date.parse(asOf) / 60_000) !== snapshotMinute ? (
              <time dateTime={asOf}>更新于 {snapshot ? formatInZone(asOf, snapshot.timezone) : formatClock(asOf)}</time>
            ) : null}
          {action ? (
            <button type="button" className="dash-card__action" onClick={action.onClick}>
              {action.label}
            </button>
          ) : null}
        </div>
      </header>
      <div className="dash-card__body">
        {status === 'loading' ? (
          <p className="dash-card__muted" role="status">正在读取这块数据…</p>
        ) : status === 'missing' ? (
          <p className="dash-card__muted" role="status">服务端未返回这块数据。</p>
        ) : status === 'unavailable' && section?.reason === 'forbidden' ? (
          <p className="dash-card__muted" role="status">无权查看这块数据。</p>
        ) : status === 'unavailable' ? (
          /*
           * 分段级"读不到"必须和"确实没有"（`empty`）长得不一样：
           * 前者是故障、后者是事实。整页失败用 `.dash-error` 告警面板，
           * 这里用卡内的小号告警条——两者的分量与范围也不同。
           */
          <div className="dash-card__unavailable" role="status">
            <AlertIcon size={13} />
            <span className="dash-card__unavailable-text">暂时读不到这块数据。</span>
            {onRetry ? (
              <button type="button" className="dash-card__retry" onClick={onRetry}>
                重试
              </button>
            ) : null}
          </div>
        ) : status === 'empty' && !renderWhenEmpty ? (
          <p className="dash-card__muted">{emptyText(title)}</p>
        ) : (
          children((section?.data as Record<string, unknown>) ?? {})
        )}
      </div>
    </section>
  );
}

/**
 * 区块标题（「现在 / 接下来 / 已留下的记录 / 连接状态」）。
 *
 * 12 列网格里的整行元素（`grid-column: 1 / -1`）。加它是因为原来 12 张卡
 * 平铺在同一个网格里，人只能逐张读卡片标题才知道哪张是"此刻"、哪张是
 * "未来"；区块标题把顺序写死在版面上，而不是留给读者自己归纳。
 */
export function DashboardZone({ id, title }: { id: string; title: string }) {
  return (
    <header className="dash-zone" data-zone={id}>
      <h2 className="dash-zone__title">{title}</h2>
    </header>
  );
}

const SCENE_LABEL: Record<string, string> = {
  chat: '正在聊天',
  focus: '正在忙',
  rest: '正在休息',
  errand: '外出办事',
};

// 旧响应里的场景说明既含模型提示词，又可能把无记录写成过期。只展示有效的结构化状态。
function CurrentScene({ presence }: { presence?: DashboardSection }) {
  const scene = presence?.data?.scene as Record<string, unknown> | undefined;
  const name = scene?.origin === 'simulated' && typeof scene.simulation_name === 'string'
    ? scene.simulation_name.trim() : '';
  const until = name && typeof scene?.valid_until === 'string' ? scene.valid_until : null;
  const now = useTimelineClock(undefined, null, until);
  const present = presence?.status === 'ok' && scene?.expired === false && scene.state !== 'unknown';
  const label = !present ? null : name
    ? until && Date.parse(until) > now.getTime() && ongoingActivity(name)
    : SCENE_LABEL[String(scene.state)];
  if (!label || !scene) return <p className="dash-card__muted">暂无当前活动记录</p>;
  return (
    <p className="dash-now__line">
      <strong>{label}</strong>
      <span className="dash-now__kind">{factOriginLabel(String(scene.origin ?? ''))}</span>
    </p>
  );
}

const MEDIA_KIND_LABELS: Record<string, string> = {
  video_watch: '看视频',
  bilibili_feed: '刷视频',
  livestream: '看直播',
};

export function MediaBody({ data }: { data: Record<string, unknown> }) {
  const label = data.in_my_session === true ? MEDIA_KIND_LABELS[String(data.kind)] : undefined;
  return (
    <p className="dash-now__line">
      <strong>{label ? `正在${label}` : '正忙着看东西'}</strong>
      {data.started_at ? <span className="dash-now__kind">从 {formatClock(String(data.started_at))} 起</span> : null}
    </p>
  );
}

function deviceExpectation(devices: unknown, key: 'phone' | 'computer'): string | null {
  if (!devices || typeof devices !== 'object') return null;
  const item = (devices as Record<string, unknown>)[key];
  if (!item || typeof item !== 'object') return null;
  const { available, in_use, notices } = item as Record<string, unknown>;
  const facts = [
    in_use === true ? '在用' : in_use === false ? '未在用' : null,
    available === true ? '方便查看' : available === false ? '不便查看' : null,
    notices === false ? '察觉不到提醒' : notices === true ? '能察觉提醒' : null,
  ].filter(Boolean);
  if (!facts.length) return null;
  return (key === 'phone' ? '手机' : '电脑') + ' ' + facts.join('，');
}

/** 计划预期与实际记录分开显示。 */
export function PhoneBody({ data, asOf, timezone }: {
  data: Record<string, unknown>;
  asOf?: string;
  timezone?: string;
}) {
  const format = (value: unknown) => {
    const stamp = String(value ?? '');
    const dayTime = timezone ? formatDayTimeInZone : formatDayTime;
    const zone = timezone ?? 'UTC';
    const full = dayTime(stamp, zone);
    return asOf && dayTime(asOf, zone).slice(0, 5) === full.slice(0, 5)
      ? (timezone ? formatInZone(stamp, zone) : formatClock(stamp))
      : full;
  };
  if (data.state === 'watching') {
    return (
      <p className="dash-now__line">
        <strong>正在看手机</strong>
        {data.watching_app ? <span className="dash-now__kind">{String(data.watching_app)}</span> : null}
        {data.watching_since ? <span className="dash-now__kind">从 {format(data.watching_since)} 起</span> : null}
      </p>
    );
  }
  const last = format(data.last_looked_at);
  const next = asOf && Date.parse(String(data.next_look_at ?? '')) > Date.parse(asOf)
    ? format(data.next_look_at) : '';
  const device = data.last_device === 'phone' ? '手机' : data.last_device === 'computer' ? '电脑' : '';
  const plans = [deviceExpectation(data.expected_devices, 'phone'), deviceExpectation(data.expected_devices, 'computer')];
  return (
    <>
      <p className="dash-now__line dash-device-history">
        {last ? <strong>上次查看 {last}{device && ' · ' + device}</strong> : <span className="dash-card__muted">暂无查看记录</span>}
        {next ? <span className="dash-now__kind">下次考虑查看 {next}</span> : null}
      </p>
      {plans.some(Boolean) && (
        <div className="dash-devices">
          <span>本段预期</span>
          <div>{plans.map((plan) => plan && <div key={plan}>{plan}</div>)}</div>
        </div>
      )}
    </>
  );
}

function emptyText(title: string): string {
  switch (title) {
    case '此刻':
      return '暂无当前活动记录';
    case '交流负担':
      return '暂时没有交流负担记录。';
    case '情绪':
      return '暂时没有状态记录。';
    case '消息查看':
      return '暂无查看记录';
    case '近期生活':
      return '近三天暂无记录';
    case '最近记住的事':
      return '暂无可见的长期记忆';
    case '关系':
      return '尚无关系记录。';
    case '渠道与模型':
      return '尚未配置渠道或绑定模型。';
    default:
      return '暂无内容。';
  }
}

/**
 * 「能不能发 / 为什么不能发」这一行。
 *
 * 后端在 `empty` 分支里同样会带 `delivery_enabled` 与 `gate_reason`（真实响应
 * 就是这样：0 条候选 + "OneBot 没有声明支持主动推送"）。所以没有候选时也必须
 * 把门控读出来——否则人只看到"没有待处理的候选"，会以为一旦有候选就会自动发出去，
 * 而实际上这个渠道根本不支持主动联系。设计上要求这块同时给出「几条候选 / 能不能发 /
 * 为什么不能发」三件事，缺一件就会误导。
 */
export function proactiveDeliveryLine(data: Record<string, unknown>): string {
  if (typeof data.delivery_enabled !== 'boolean') return '发送能力未知';
  if (data.delivery_enabled) return '渠道可用';
  const reason = String(data.gate_reason ?? '').trim();
  return `不会发出：${reason || '渠道没有给出原因'}`;
}

function hasAgenda(section?: DashboardSection): boolean {
  if (!section || section.status === 'unavailable') return true;
  return ['appointments', 'plans', 'commitments', 'goals'].some((key) => {
    const rows = section.data?.[key];
    return Array.isArray(rows) && rows.length > 0;
  });
}

export function AgendaBody({ data }: { data: Record<string, unknown> }): React.ReactElement {
  const timezone = useContext(SnapshotTime)?.timezone ?? 'UTC';
  const appointments = (data.appointments as Array<Record<string, unknown>>) ?? [];
  const plans = (data.plans as Array<Record<string, unknown>>) ?? [];
  const commitments = (data.commitments as Array<Record<string, unknown>>) ?? [];
  const goals = (data.goals as Array<Record<string, unknown>>) ?? [];
  const plansShown = plans.slice(0, CARD_LIST_PREVIEW);
  const commitmentsShown = commitments.slice(0, CARD_LIST_PREVIEW);
  return (
    <>
      {appointments.length > 0 ? (
        <ul className="dash-list" aria-label="已约定">
          {appointments.slice(0, CARD_LIST_PREVIEW).map((a) => (
            <li key={String(a.plan_id)} className="dash-list__row dash-list__row--life">
              <span className="dash-list__kind">
                {formatRangeInZone(String(a.start_at), String(a.end_at), timezone)}
              </span>
              <span className="dash-list__text">{String(a.title ?? '')}</span>
              <span className="dash-list__meta">已约定</span>
            </li>
          ))}
        </ul>
      ) : null}
      {appointments.length > CARD_LIST_PREVIEW ? (
        <p className="dash-card__muted">另有 {appointments.length - CARD_LIST_PREVIEW} 条约定</p>
      ) : null}
      {plansShown.length > 0 ? (
        <ul className="dash-list" aria-label="单独登记的计划">
          {plansShown.map((v) => (
            <li key={String(v.plan_id)} className="dash-list__row dash-list__row--life">
              <span className="dash-list__kind">{formatDayTime(String(v.start_at ?? ''))}</span>
              <span className="dash-list__text">{String(v.title ?? '')}</span>
              <span className="dash-list__meta">
                {isToday(String(v.start_at ?? '')) ? null : (
                  <span className="dash-list__flag">不是今天</span>
                )}
                {String(v.state ?? '') === 'planned' ? null : (
                  <span className="dash-list__state">{planStateLabel(v.state)}</span>
                )}
                {PLAN_LEVEL_LABEL[String(v.commitment_level)] ? (
                  <span className="dash-list__state">
                    {PLAN_LEVEL_LABEL[String(v.commitment_level)]}
                  </span>
                ) : null}
              </span>
            </li>
          ))}
        </ul>
      ) : null}
      {plans.length > plansShown.length ? (
        <p className="dash-card__muted">另有 {plans.length - plansShown.length} 条计划</p>
      ) : null}
      {commitmentsShown.length > 0 ? (
        <ul className="dash-list" aria-label="提醒与约定">
          {commitmentsShown.map((c) => {
            const state = String(c.state ?? '');
            const inactive = state !== 'active';
            return (
              <li key={String(c.commitment_id)} className="dash-list__row dash-list__row--life">
                <span className="dash-list__kind">{formatDayTimeInZone(String(c.due_at ?? ''), timezone)}</span>
                <span className="dash-list__text">{String(c.text ?? '')}</span>
                <span
                  className={`dash-list__meta${inactive ? ' dash-list__meta--inactive' : ''}`}
                >
                  <span className="dash-list__state">
                    {commitmentKind(c.duration_minutes)} · {commitmentStatus({
                      state, duration_minutes: c.duration_minutes, delivery_state: c.delivery_state,
                    })}
                  </span>
                </span>
              </li>
            );
          })}
        </ul>
      ) : null}
      {commitments.length > commitmentsShown.length ? (
        <p className="dash-card__muted">另有 {commitments.length - commitmentsShown.length} 条提醒与约定</p>
      ) : null}
      {goals.length > 0 ? (
        <p className="dash-card__muted">
          目标 · {goals.map((g) => String(g.title ?? '')).join('、')}
        </p>
      ) : null}
    </>
  );
}

/**
 * `today_outline.items[].relation` 的中文（契约 §11.9 / 后端 `OutlineRelation`）。
 *
 * 三个值**不能合并**：`now` 是"当前计划"，`next` 是"接下来（可能）"，
 * `anchor` 才是"已约定"。把 next 写成"在做"、把 anchor 写成"打算"，
 * 都会让人把计划当承诺 / 把承诺当计划。
 */
export const RELATION_LABEL: Record<OutlineRelation, string> = {
  now: '当前计划',
  next: '接下来',
  anchor: '已约定',
};

export function relationLabel(value: unknown): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '';
  return RELATION_LABEL[raw as OutlineRelation] ?? raw;
}

/**
 * `state` 的短文案（总览用；完整解释在生活页时间轴顶部）。
 *
 * 六种都要有：把 `empty` 和 `unavailable` 说成同一句，就是"查不到"与
 * "确实没有"最典型的混淆。
 */
export const OUTLINE_STATE_LABEL: Record<TimelineState, string> = {
  ready: '已生成',
  degraded: '按作息规则安排',
  failed: '生成失败',
  pending: '等待生成',
  empty: '暂无日程',
  unavailable: '暂时无法读取日程',
};

export function outlineStateLabel(value: unknown): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '';
  return OUTLINE_STATE_LABEL[raw as TimelineState] ?? raw;
}

/** 契约 §11.9 的 `intent_teaser.items[].state`（与时间轴的 `intents[]` 同一套）。 */
export function intentTeaserStateLabel(value: unknown): string {
  return intentStateLabel(String(value ?? '').trim());
}

export function intentTeaserSourceLabel(value: unknown): string {
  return intentSourceLabel(String(value ?? '').trim());
}

// 摘要未选中时段，不等同于全天没有日程。
export function TodayOutlineBody({ data, owner = false, hasAppointments = false, onCalendar }: {
  owner?: boolean;
  data: Record<string, unknown>;
  hasAppointments?: boolean;
  onCalendar?: () => void;
}): React.ReactElement {
  const outline = data as unknown as Partial<TodayOutlineOut>;
  const state = String(outline.state ?? '');
  const items = outline.items ?? [];
  const timeZone = String(outline.display_timezone ?? 'UTC');
  const displayDate = String(outline.display_date ?? '');
  const planDay = String(outline.plan_day ?? '');
  // 展示日和计划日可能不同（契约 §11.2）。
  const zonesDiffer = Boolean(displayDate && planDay && displayDate !== planDay);
  const now = useTimelineClock(undefined, null, ...items.flatMap(item => [item.start_at, item.end_at,
    ...(item.rest_periods ?? []).flatMap(p => [p.started_at, p.ended_at, p.valid_until])]));
  const rests = restByItem(items, now, owner);
  const fmt = (iso: string) => displayDate ? eventTime(iso, timeZone, displayDate) : formatInZone(iso, timeZone);
  const current = (item: TodayOutlineItem) =>
    Date.parse(item.start_at) <= now.getTime() && Date.parse(item.end_at) > now.getTime();
  const noCurrent = state === 'ready' && !items.some(item =>
    current(item) || rests.get(item)?.some(p => isResting(p, now)));
  return (
    <>
      {/* 「今天是哪天」压在页头（`dash__subtitle`）里，卡片里不再重复一遍。 */}
      {zonesDiffer ? (
        <p className="dash-card__muted" data-testid="dash-outline-tz-note">
          她的计划日 {planDay}（{outline.actor_timezone}） · 你的今天 {displayDate}（{timeZone}）
        </p>
      ) : null}
      {state !== 'ready' ? (
        <p className="dash-card__muted" data-testid="dash-outline-state">
          {outlineStateLabel(state) || '日程状态未知'}
        </p>
      ) : noCurrent ? (
        <p className="dash-card__muted" data-testid="dash-outline-empty">
          {items.length ? '当前时段暂无安排'
            : hasAppointments ? '日程已生成，暂无其他安排' : '日程已生成，接下来暂无安排'}
        </p>
      ) : null}
      {items.length > 0 ? (
        <ul className="dash-list" data-testid="dash-outline-list">
          {items.map((item, index) => {
            const {title, episode, times, others, unrecorded} =
              restSummary(item, rests.get(item) ?? [], rests.has(item), now, timeZone, displayDate);
            const relation = current(item) && item.relation === 'next' ? 'now' : item.relation;
            const elapsed = Date.parse(item.end_at) <= now.getTime();
            const label = times ? '实际记录'
              : elapsed ? relation === 'anchor' ? '原约定' : '原计划' : relationLabel(relation);
            return <li
              key={`${item.segment_id ?? item.title}-${index}`}
              className="dash-list__row dash-list__row--life"
              data-relation={relation}
            >
              <span className={`dash-list__kind dash-relation dash-relation--${relation}`}>{label}</span>
              <div className="dash-list__text">
                {item.relation === 'anchor' && onCalendar ? (
                  <button className="day-appointment" onClick={onCalendar} title="在小屋日历中查看">
                    {title} <span aria-hidden="true">›</span>
                  </button>
                ) : title}
                {owner && unrecorded && <span className="dash-card__muted"> · 暂无休息记录</span>}
                <RestLines periods={others} earlier={!!episode} now={now} zone={timeZone} day={displayDate} />
              </div>
              <span className="dash-list__meta">
                {times ? times.range : fmt(item.start_at) + '–' + fmt(item.end_at)}
              </span>
            </li>;
          })}
        </ul>
      ) : null}
    </>
  );
}

export function IntentTeaserBody({ data }: { data: Record<string, unknown> }): React.ReactElement {
  const teaser = data as unknown as Partial<IntentTeaserOut>;
  const items = teaser.items ?? [];
  return (
    <>
      {items.length === 0 ? (
        <p className="dash-card__muted" data-testid="dash-intent-empty">未来 7 天暂无新打算</p>
      ) : (
        <ul className="dash-list" data-testid="dash-intent-list">
          {items.map((item) => (
            <li key={item.intention_id} className="dash-list__row dash-list__row--life">
              <span className="dash-list__kind">
                {intentDayRange(item)}
              </span>
              <span className="dash-list__text">{item.title}</span>
              <span className="dash-list__meta">
                <span className="dash-list__state">{intentTeaserStateLabel(item.state)}</span>
                {intentTeaserSourceLabel(item.source_kind) ? (
                  <span className="dash-list__kind">
                    {intentTeaserSourceLabel(item.source_kind)}
                  </span>
                ) : null}
              </span>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

/**
 * 优先回答当下状态和接下来的安排。历史细项与诊断默认收起。
 */
export function DashboardBody({
  data,
  owner = false,
  roomMemory,
  onOpenNow,
  onOpenChat,
  onOpenSettings,
  onOpenRelationships,
  onOpenModel,
  onRetry,
  loadingDetails = false,
}: {
  data: DashboardPayload;
  owner?: boolean;
  roomMemory?: DormMemory;
  onOpenNow: () => void;
  onOpenChat: () => void;
  onOpenSettings: () => void;
  onOpenRelationships?: () => void;
  onOpenModel?: () => void;
  onRetry: () => void;
  loadingDetails?: boolean;
}) {
  const s = data.sections;
  const loadingSchedule = loadingDetails && data.layout === 'overview';
  const loadingRecent = loadingDetails && data.layout !== 'overview';
  const appointments = s.agenda?.status === 'ok' ? s.agenda.data?.appointments : null;
  const presence = s.presence?.status === 'ok' ? s.presence.data : null;
  const affect = s.affect?.status === 'ok' ? s.affect.data : null;
  const loadLabel = presence && LOAD_LABEL[String(presence.availability)];
  const pending = s.proactive?.status === 'ok' ? Number(s.proactive.data?.pending_count ?? 0) : 0;
  const status = useRef<HTMLDetailsElement>(null);
  const bound = s.connectivity?.data?.bound_model_roles;
  const needsModel = s.connectivity?.status === 'ok' && Array.isArray(bound)
    && !bound.includes('dialogue.fast') && !bound.includes('dialogue.deep');
  return (
    <SnapshotTime.Provider value={data}>
      <div className="dash-board">
        {needsModel ? (
          <div className="dash-jump" role="status">
            <span>尚未绑定对话模型，聊天可能无法回复。</span>
            <button type="button" className="dash__refresh" onClick={onOpenModel ?? onOpenSettings}>去配置模型</button>
          </div>
        ) : null}
        <DashboardRoom
          owner={owner}
          memory={roomMemory}
          data={data}
          now={<>
            <div className="dash-board__actions">
              <DashboardZone id="now" title="此刻" />
              {!needsModel && loadLabel && (
                <span className={'availability ' + String(presence?.availability)}>交流负担{loadLabel}</span>
              )}
              {!needsModel && <button type="button" className="button day-chat" onClick={onOpenChat}>去聊天</button>}
            </div>
            <div className="day-intro">
              <Card title="此刻" section={s.activity} renderWhenEmpty onRetry={onRetry}>
                {(d) => {
                  if (s.activity?.status === 'empty') return <CurrentScene presence={s.presence} />;
                  const kind = String(d.kind ?? '');
                  const label = /\p{Script=Han}/u.test(kind) ? kind : activityName(kind);
                  const running = d.state === 'running' && label !== '活动记录';
                  return (
                    <>
                      <p className="dash-now__line">
                        {running ? (
                          <strong>正在<span>{label}</span></strong>
                        ) : (
                          <>
                            <strong>{STATE_LABEL[String(d.state)] ?? '活动记录'}</strong>
                            {label !== '活动记录' ? <span>{label}</span> : null}
                          </>
                        )}
                        <span className="dash-now__kind">{factOriginLabel(String(d.origin ?? ''))}</span>
                      </p>
                      {d.place_id || d.started_at ? (
                        <p className="dash-card__muted">
                          {[d.place_id === 'home' ? '家中' : d.place_id,
                            d.started_at && formatInZone(String(d.started_at), data.timezone) + ' 开始'].filter(Boolean).join(' · ')}
                        </p>
                      ) : null}
                    </>
                  );
                }}
              </Card>
              {affect?.emotion ? (
                <p className="day-thought">
                  <span>{emotionLabel(affect.emotion)}</span>
                  {affect.cause ? <span>{String(affect.cause)}</span> : null}
                </p>
              ) : null}
              {owner && presence?.sleep_summary && <p className="day-thought">{presence.sleep_summary}</p>}
            </div>
            {/*
              媒体活动与消息查看各自记录。
            */}
            {s.media?.status !== 'empty' && (s.media || data.layout === 'overview') ? (
              <Card title="正在忙什么" span={6} section={s.media} onRetry={onRetry}>
                {(d) => <MediaBody data={d} />}
              </Card>
            ) : null}
            {pending > 0 && (
              <button className="day-warn" onClick={() => {
                if (status.current?.open) status.current.scrollIntoView({ block: 'nearest' });
                else if (status.current) status.current.open = true;
              }}>
                {pending} 条主动联系候选，尚未发送 ›
              </button>
            )}
          </>}
          schedule={calendar => (
            <section className="dash-board__stream" aria-label="接下来">
              <div className="dash-board__actions">
                <DashboardZone id="next" title="今天的安排" />
                <button type="button" className="dash__refresh" onClick={onOpenNow}>查看世界</button>
              </div>

              <Card title="今天的安排" section={s.today_outline} loading={loadingSchedule} renderWhenEmpty onRetry={onRetry}>
                {(d) => <TodayOutlineBody data={d} owner={owner} onCalendar={calendar} hasAppointments={Array.isArray(appointments) && appointments.length > 0} />}
              </Card>

              {hasAgenda(s.agenda) ? (
                <Card title="单独登记" section={s.agenda} loading={loadingSchedule} renderWhenEmpty onRetry={onRetry}>
                  {(d) => <AgendaBody data={d} />}
                </Card>
              ) : null}

              <Card
                title="未来意向"
                span={12}
                section={s.intent_teaser} loading={loadingSchedule}
                renderWhenEmpty
                onRetry={onRetry}
              >
                {(d) => <IntentTeaserBody data={d} />}
              </Card>
            </section>
          )}
          recent={(
            <section className="dash-board__stream" data-zone="records" aria-label="近期生活">
              <Card title="近期生活" section={s.timeline} loading={loadingRecent} onRetry={onRetry}
                action={{ label: '查看日记 ›', onClick: () => navigate('/world?tab=diary') }}>
                {d => <RecentStories items={((d.items as Record<string, unknown>[]) ?? []).slice(0, CARD_LIST_PREVIEW)}
                  timezone={data.timezone} />}
              </Card>
            </section>
          )}
        >
          <details className="dash-board__details" ref={status}>
            <summary>状态详情</summary>
            <div className="dash-board__current">
              <Card title="交流负担" span={3} section={s.presence} onRetry={onRetry}>
                {(d) => (
                  <p className="dash-now__line">
                    <strong>{String(d.social_load ?? '?')}</strong>
                    {loadLabel && <span className="dash-now__kind">{loadLabel}</span>}
                  </p>
                )}
              </Card>

              <Card title="情绪" span={3} section={s.affect} onRetry={onRetry}>
                {(d) => (
                  <>
                    <p className="dash-now__line">
                      <strong>{emotionLabel(d.emotion)}</strong>
                      <span className="dash-now__kind">
                        强度 {Math.round(Number(d.intensity ?? 0) * 100)}%
                      </span>
                    </p>
                    {d.cause ? <p className="dash-card__muted">因为：{String(d.cause)}</p> : null}
                  </>
                )}
              </Card>

              <Card title="消息查看" span={6} section={s.phone} loading={loadingSchedule} renderWhenEmpty onRetry={onRetry}>
                {(d) => <PhoneBody data={d} asOf={s.phone?.as_of || data.generated_at} timezone={data.timezone} />}
              </Card>

              {/*
                没有候选时也照常渲染：`empty` 分支的载荷里带着门控（能不能发、为什么
                不能发），用一句"没有待处理的候选"盖掉它，就等于把「渠道不支持主动
                联系」这件事藏起来了。
              */}
              <Card title="主动联系" span={6} section={s.proactive} loading={loadingRecent} renderWhenEmpty onRetry={onRetry}>
                {(d) => {
                  const pending = Number(d.pending_count ?? 0);
                  const draft = (d.top as Record<string, unknown> | null)?.draft_text;
                  return (
                    <>
                      <p className="dash-now__line">
                        {pending > 0 ? (
                          <strong>{pending} 条候选</strong>
                        ) : <span className="dash-card__muted">暂无待发消息</span>}
                        <span className="dash-now__kind">{proactiveDeliveryLine(d)}</span>
                      </p>
                      {typeof draft === 'string' && draft.trim() ? (
                        <p className="dash-quote">“{draft}”</p>
                      ) : null}
                    </>
                  );
                }}
              </Card>
            </div>
          </details>
          <details className="dash-board__details">
            <summary>记忆与关系</summary>
            <div className="dash-board__main">
              <Card title="最近记住的事" span={6} section={s.memories} loading={loadingDetails} onRetry={onRetry}>
                {(d) => {
                  const items = (d.items as Array<Record<string, unknown>>) ?? [];
                  return (
                    <ul className="dash-list">
                      {items.slice(0, CARD_LIST_PREVIEW).map((m) => (
                        <li key={String(m.memory_id)} className="dash-list__row">
                          <span className="dash-list__kind">{String(m.kind ?? '')}</span>
                          <span className="dash-list__text">{String(m.text ?? '')}</span>
                          <span className="dash-list__meta">
                            {ORIGIN_LABEL[String(m.origin)] ?? String(m.origin ?? '')}
                          </span>
                        </li>
                      ))}
                    </ul>
                  );
                }}
              </Card>

              <Card
                title="关系"
                span={12}
                section={s.relationship} loading={loadingDetails}
                onRetry={onRetry}
                action={{ label: '查看关系', onClick: onOpenRelationships ?? onOpenSettings }}
              >
                {(d) => (
                  <>
                    <p className="dash-now__line">
                      <strong>最近互动</strong>
                      <span>{d.last_interaction_at ? formatDayTimeInZone(String(d.last_interaction_at), data.timezone) : '还没有'}</span>
                    </p>
                  </>
                )}
              </Card>
            </div>
          </details>

          <details className="dash-board__details" open={s.connectivity?.status === 'unavailable' || undefined}>
            <summary data-zone="connectivity">连接状态</summary>
            <Card
              title="渠道与模型"
              span={12}
              id="dash-connectivity"
              section={s.connectivity} loading={loadingDetails}
              onRetry={onRetry}
              action={{ label: '去设置', onClick: onOpenSettings }}
            >
              {(d) => {
                const channels = (d.channels as Array<Record<string, unknown>>) ?? [];
                const bound = (d.bound_model_roles as string[]) ?? [];
                return (
                  <>
                    <ul className="dash-list">
                      {channels.map((ch) => (
                        <li key={String(ch.channel)} className="dash-list__row">
                          <span className="dash-list__kind">{String(ch.channel)}</span>
                          <span className="dash-list__text">
                            {ch.degraded ? '暂时无法读取渠道状态' : ch.configured ? '已配置' : `未配置${ch.reason ? `（${String(ch.reason)}）` : ''}`}
                          </span>
                        </li>
                      ))}
                    </ul>
                    <p className="dash-card__muted">
                      {bound.length > 0
                        ? `已绑定模型职责：${bound.join('、')}`
                        : '尚未绑定模型职责。'}
                    </p>
                    {bound.length === 0 ? (
                      <button type="button" className="button" onClick={onOpenSettings}>
                        去配置模型
                      </button>
                    ) : null}
                  </>
                );
              }}
            </Card>
          </details>
        </DashboardRoom>
      </div>
    </SnapshotTime.Provider>
  );
}

const DASHBOARD_CACHE_TTL_MS = 60_000;

// Counts and channel information can be dated snapshots. A draft needs a fresh read.
function withoutDraft(value: DashboardPayload): DashboardPayload {
  const panel = value.sections.proactive;
  if (!panel?.data?.top) return value;
  const data = { ...panel.data };
  delete data.top;
  return { ...value, sections: { ...value.sections, proactive: { ...panel, data } } };
}

interface DashboardSnapshot {
  data: DashboardPayload;
  cachedAt: number;
}

export interface DashboardCache {
  current: DashboardSnapshot | null;
}

export function DashboardPage(props: DashboardPageProps) {
  const query = new URLSearchParams(useLocationHref().split('?')[1]);
  const view = query.get('view');
  if (view === 'room' || view === 'apps') {
    return (
      <Suspense fallback={<div className="page__loading" role="status">正在打开…</div>}>
        <Dorm memory={props.roomMemory} owner={!!props.owner} mode={view} app={query.get('app')} from={query.get('from')} />
      </Suspense>
    );
  }
  return <Overview {...props} />;
}

function Overview({
  owner,
  roomMemory,
  onOpenNow,
  onOpenChat,
  onOpenSettings,
  onOpenRelationships,
  onOpenModel,
  cache,
}: DashboardPageProps) {
  const [data, setData] = useState<DashboardPayload | null>(() => {
    const snapshot = cache?.current;
    return snapshot && Date.now() - snapshot.cachedAt <= DASHBOARD_CACHE_TTL_MS
      ? snapshot.data
      : null;
  });
  const [loading, setLoading] = useState<boolean>(data === null);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  /**
   * 后台刷新失败的时刻。
   *
   * `error` 只留给"第一次就没拿到"的整页失败；定时刷新/手动刷新失败时页面
   * 上已经有旧卡片，**不能**把它们换成错误面板——那样人正在读的状态会突然
   * 消失。但也不能把旧数据当实时：页头写明哪次刷新没成功，卡片上的
   * 「更新于」保持旧时刻不变。
   */
  const [refreshFailedAt, setRefreshFailedAt] = useState<string | null>(null);

  const active = useRef<AbortController | null>(null);
  const [loadingDetails, setLoadingDetails] = useState(false);
  const [detailError, setDetailError] = useState(false);

  const load = useCallback(async () => {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    const signal = controller.signal;
    setRefreshing(true);
    setDetailError(false);

    const store = (value: DashboardPayload) => {
      if (cache) cache.current = { data: withoutDraft(value), cachedAt: Date.now() };
      setData(value);
    };

    try {
      const core = await api.dashboard(signal, 'core', 'overview');
      if (signal.aborted) return;
      if (core.scope === 'details') throw new Error('未收到总览首屏');
      setLoading(false);
      setError(null);
      setRefreshFailedAt(null);
      // Older backends ignore the query and return an unmarked full response.
      if (core.scope !== 'core') {
        store(core);
        return;
      }
      // A successful new core supersedes the previous viewer and permission snapshot.
      store(core);
      setLoadingDetails(true);
      try {
        const details = await api.dashboard(signal, 'details', core.layout);
        if (signal.aborted) return;
        if (details.scope !== 'details' || details.layout !== core.layout || details.timezone !== core.timezone) {
          throw new Error('总览详情与首屏不匹配');
        }
        store({ ...core, sections: { ...core.sections, ...details.sections } });
      } catch (cause) {
        if (signal.aborted) return;
        if (cause instanceof ApiError && (cause.status === 401 || cause.status === 403)) throw cause;
        const sections = { ...core.sections };
        for (const key of panelNames('details', core.layout)) {
          sections[key] = { status: 'unavailable', as_of: '', data: null };
        }
        store({ ...core, sections });
        setDetailError(true);
      } finally {
        if (!signal.aborted) setLoadingDetails(false);
      }
    } catch (cause) {
      if (signal.aborted) return;
      if (cause instanceof ApiError && (cause.status === 401 || cause.status === 403)) {
        if (cache) cache.current = null;
        setData(null);
      } else {
        setData(current => current && withoutDraft(current));
      }
      const explained = explainError(cause);
      setError((current) => current ?? explained);
      setRefreshFailedAt((current) => current ?? new Date().toISOString());
    } finally {
      if (active.current === controller) active.current = null;
      if (!signal.aborted) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [cache]);

  useEffect(() => {
    // Let a synchronous unmount (including StrictMode's first cleanup) cancel the read before fetch.
    let disposed = false;
    const refreshVisible = () => {
      if (document.visibilityState === 'visible') void load();
    };
    queueMicrotask(() => { if (!disposed) refreshVisible(); });
    const visibilityChanged = () => {
      if (document.visibilityState === 'hidden') {
        active.current?.abort();
        active.current = null;
        setLoadingDetails(false);
        setRefreshing(false);
        setData(current => current && withoutDraft(current));
      } else refreshVisible();
    };
    document.addEventListener('visibilitychange', visibilityChanged);
    // In-flight refreshes never overlap, and navigating away cancels both phases.
    const timer = window.setInterval(refreshVisible, DASHBOARD_CACHE_TTL_MS);
    return () => {
      disposed = true;
      document.removeEventListener('visibilitychange', visibilityChanged);
      active.current?.abort();
      active.current = null;
      window.clearInterval(timer);
    };
  }, [load]);

  if (loading) {
    return (
      <div className="page">
        <div className="page__loading">
          <span className="spinner" aria-hidden="true" /> 正在读取她的状态…
        </div>
      </div>
    );
  }

  // 只有**一次都没成功**时才是整页失败：没数据可降级，只能整体重试。
  if (!data) {
    return (
      <div className="page">
        <div className="dash-error" role="alert">
          <AlertIcon />
          <div>
            <strong>{error?.reason ?? '读取失败'}</strong>
            <p>{error?.hint ?? '请稍后重试。'}</p>
          </div>
          <button type="button" className="button" onClick={() => void load()}>
            <RefreshIcon /> 重试
          </button>
        </div>
      </div>
    );
  }

  const s = data.sections;
  const reload = () => void load();
  const outlineData = s.today_outline?.data ?? {};
  // 页头的一句话摘要：只说已经拿到的事实，读不到的块不在这里下结论。
  const displayDate = String(outlineData.display_date ?? '');

  return (
    <div className="page dash room-overview" tabIndex={-1}>
      <div className="overview-track">
        <div className="overview-pin">
          <header className="dash__head">
            <div className="dash__heading">
              <h1 className="dash__title">总览</h1>
              {displayDate ? <p className="dash__subtitle">{displayDate}</p> : null}
            </div>
            <div className="dash__meta">
              <button type="button" className="dash__refresh" onClick={() => navigate('/dashboard?view=room')}>宿舍</button>
              <button type="button" className="dash__refresh" onClick={() => navigate('/dashboard?view=apps')}>应用</button>
              <time dateTime={data.generated_at}>更新于 {formatInZone(data.generated_at, data.timezone)}</time>
              {refreshing ? (
                <span className="dash__refreshing" role="status" data-testid="dash-refreshing">
                  <span className="spinner" aria-hidden="true" /> 同步中…
                </span>
              ) : null}
              {refreshFailedAt ? (
                <span className="dash__stale" role="status" data-testid="dash-refresh-failed">
                  {formatClock(refreshFailedAt)} 刷新失败，保留上次数据
                </span>
              ) : null}
              <button type="button" className="dash__refresh" disabled={refreshing} onClick={reload}>
                <RefreshIcon /> 刷新
              </button>
            </div>
          </header>

          {s.connectivity?.status === 'unavailable' && s.connectivity.reason !== 'forbidden' ? (
            // 页尾那块坏了，人在首屏根本滚不下去，而它正是"她没反应"最可能的原因。
            <a className="dash-jump" href="#dash-connectivity" data-testid="dash-connectivity-alert">
              暂时无法读取渠道与模型，查看详情
            </a>
          ) : null}

          {detailError ? (
            <p className="dash-jump" role="status">部分详情未能更新。</p>
          ) : null}
          <DashboardBody
            owner={owner}
            roomMemory={roomMemory}
            data={data}
            loadingDetails={loadingDetails}
            onOpenNow={onOpenNow}
            onOpenChat={onOpenChat}
            onOpenSettings={onOpenSettings}
            onOpenRelationships={onOpenRelationships}
            onOpenModel={onOpenModel}
            onRetry={reload}
          />
        </div>
      </div>
    </div>
  );
}
