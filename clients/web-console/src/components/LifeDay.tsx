import { Fragment } from 'react';
import { activeBodyRest, eventTime, isResting, planTitle, restByItem, restSummary } from '../life/restModel';
import { RestLines } from './RestLines';
import { primarySleep } from './SleepRecord';
import type { CalendarDay } from '../life/calendarModel';
import {
  activityProgress, activitySegments, dayActivities, factOriginLabel, factStateLabel, formatFullDayTimeInZone,
  bodyActions, isActivityRecord, ongoingActivity, segmentEmptyText, showSimulationOrigin, simulatedName,
} from '../life/timelineModel';
import { useTimelineClock } from '../life/useTimelineClock';
import type { ActivityResponse, LifeTimelineOut, LifeTimelineSegment } from '../types';
import {
  ScheduleHeader,
  activityName,
  currentScene,
  formatInZone,
  isLiveNow,
  mergeDayTimeline,
  nextPlannedSegment,
} from './LifeTimeline';

/*
 * 活动类型的映射只在 LifeTimeline 里存一份（`activityName`）。这里保留
 * `activityKind` 这个名字给旧调用点，实现直接委托——两份映射表迟早会漂。
 */

const INTENT_STATE: Record<string, string> = {
  proposed: '一个念头',
  planned: '想安排在',
  confirmed: '已确认这天',
};

/** @deprecated 用 `activityName`：它能在类型缺失/null/未知时说「活动记录」。 */
export function activityKind(kind: string): string {
  return activityName(kind);
}

export function futureSegments(timeline: LifeTimelineOut, now = new Date()): LifeTimelineSegment[] {
  const time = now.getTime();
  return dayActivities(timeline.segments)
    .map(node => node.segment)
    .filter(segment => Date.parse(segment.display_end_at) > time);
}

export function dayLabel(date: string): string {
  const [year, month, day] = date.split('-');
  return year && month && day ? `${Number(month)}月${Number(day)}日` : date;
}

/** 一幅安静的书桌，只表达生活场景，不替未知的活动作证。 */
export function LifeIllustration({ active }: { active: boolean }) {
  return (
    <svg className="life-scene" viewBox="0 0 360 250" fill="none" aria-hidden="true">
      <ellipse cx="186" cy="214" rx="142" ry="17" fill="#d7cbb5" opacity=".36" />
      <path d="M247 31v94" stroke="#c9baa1" strokeWidth="1.5" />
      <rect x="219" y="12" width="94" height="103" rx="47" fill="#ebe3d3" />
      <circle cx="272" cy="57" r="23" fill="#f4ca83" className="life-scene__sun" />
      <path d="M220 99c21-14 38-6 49 6 17-12 32-10 44-3v13h-93Z" fill="#d4d7be" />
      <path d="M67 177h226v10H67zM82 187h8v34h-8zM269 187h8v34h-8z" fill="#ae8769" />
      <path d="M62 173c0-4 4-7 8-7h215c5 0 9 3 9 7v5H62Z" fill="#d4b18d" />
      <path d="m117 132 64 6-7 31-64-6Z" fill="#faf6e9" stroke="#bdab8f" />
      <path d="m181 138 54-9 7 31-68 9Z" fill="#fffaf0" stroke="#bdab8f" />
      <path d="m126 143 38 4m-40 4 32 3m37-6 29-5m-27 12 34-6" stroke="#d2c3aa" strokeLinecap="round" />
      <path d="m200 128 22-23" stroke="#647a63" strokeWidth="3" strokeLinecap="round" />
      <path d="M94 166v-18h23v18" fill="#eee6d3" stroke="#b9a98c" />
      <path d="M117 152c11-2 11 13 0 11" stroke="#b9a98c" strokeWidth="2" />
      <path d="M103 141c-5-8 5-9 1-16m6 16c-4-6 5-8 2-13" stroke="#c7b99e" strokeLinecap="round" className="life-scene__steam" />
      <path d="M281 164v-40" stroke="#8a795f" strokeWidth="3" />
      <path d="M264 104h34l12 28h-58Z" fill={active ? '#e7bb75' : '#ddd5c3'} />
      <ellipse cx="282" cy="162" rx="23" ry="4" fill="#a98e6b" />
      <path d="M37 221h289" stroke="#d4c6ae" strokeLinecap="round" />
    </svg>
  );
}

interface LifeDayProps {
  timeline: LifeTimelineOut | null;
  timelineFailed?: boolean;
  onScheduleChange?: (value: LifeTimelineOut, started?: number) => void;
  onInspect?: (segmentId: string) => void;
  owner?: boolean;
  calendar?: CalendarDay;
  onCalendar?: () => void;
  /**
   * 时间轴拿不到时的兜底来源：`/v1/activity` 的 current。
   *
   * 只在**没有时间线**时用它——时间线是首选依据（它带 scene_valid_until，
   * 能判断情景是否过期）。活动接口没有有效期字段，所以这条路径上情景的有效性
   * 无从确认；界面据此只写"正在做"，**不写**有效期。
   */
  fallbackCurrent?: ActivityResponse['current'] | null;
  /** 来自上一次成功读取中同一活动的情景截止时间。 */
  fallbackValidUntil?: string | null;
  /** 判断"此刻"的参照时刻（测试可钉住）。 */
  now?: Date;
  rest?: import('./BodyPanel').BodyView | null;
  onInspectSleep?: (id: string) => void;
}

/**
 * 首屏阅读视图：此刻 → 接下来 → 今天的安排与已留下的记录。
 *
 * 三处口径在这里收敛成一处：**活动记录只从 `mergeDayTimeline()` 来**。
 * 以前这一块自己按 `state === 'completed'` 另筛了一遍「今天留下的片段」，
 * 与时间线里那两处的口径都不一样——同一件事在页面上有三种说法。
 */
export function LifeDay({
  timeline, timelineFailed = false, fallbackCurrent, fallbackValidUntil, rest, now, onScheduleChange, onInspect,
  owner = false, calendar, onCalendar, onInspectSleep,
}: LifeDayProps) {
  const focus = owner ? timeline?.day_focus?.trim() : '';
  const revisit = owner ? timeline?.revisit_note?.trim() : '';
  const preparations = calendar?.preparations ?? [];
  const at = useTimelineClock(now, timeline, rest?.since, rest?.until, fallbackCurrent?.ended_at, fallbackValidUntil,
    ...preparations.map(item => item.start));
  const zone = timeline?.display_timezone ?? rest?.timezone ?? browserTimeZone();
  const day = timeline?.display_date ?? formatFullDayTimeInZone(at.toISOString(), zone).slice(0, 10);
  const sleepDay = rest?.timezone ? formatFullDayTimeInZone(at.toISOString(), rest.timezone).slice(0, 10) : day;
  const sleep = owner && rest?.sleep_sessions && primarySleep(rest.sleep_sessions.filter(item =>
    item.ended_at && (item.day === sleepDay || item.recap_day === sleepDay)));
  const planned = dayActivities(timeline?.segments ?? []);
  const periods = restByItem(planned.flatMap(activitySegments), at, owner);
  const restsToday = Array.from(periods.values()).flat();
  const active = restsToday.find(p => isResting(p, at));
  const bodyRest = owner ? activeBodyRest(rest, at) : null;
  const actualRest = bodyRest ?? (active ? {mode:active.kind, since:active.started_at, until:active.valid_until} : null);
  const merged = timeline ? mergeDayTimeline(timeline, owner, at) : null;
  const scene = timeline ? currentScene(timeline.facts, at) : null;
  /*
   * 时间线读不到时，仍要回答"此刻她是不是在做着什么"——但只能给出活动接口
   * 明确说的 `running`。计划时段**永远**不能顶替它（那是打算，不是事实）。
   */
  // 同一条模拟活动的情景已失效时，不能只靠 running 恢复。独立操作另有前台回执。
  // undefined 表示上次没有该活动，null 表示读到了活动但没有有效情景。
  const sceneEnd = fallbackValidUntil ? Date.parse(fallbackValidUntil) : NaN;
  const validFallback = fallbackValidUntil === undefined || fallbackCurrent?.origin !== 'simulated'
    || sceneEnd > at.getTime() || (fallbackCurrent.started_at && Date.parse(fallbackCurrent.started_at) >= sceneEnd);
  const fallbackScene = !timeline && fallbackCurrent?.state === 'running' && validFallback
    && (!fallbackCurrent.schedule_outcome || fallbackCurrent.schedule_outcome === 'simulating')
    && (!fallbackCurrent.started_at || Date.parse(fallbackCurrent.started_at) <= at.getTime())
    && (!fallbackCurrent.ended_at || Date.parse(fallbackCurrent.ended_at) > at.getTime()) ? fallbackCurrent : null;
  const headlineKind = scene ? scene.kind : fallbackScene ? fallbackScene.kind : null;
  const lastAction = bodyActions(scene, owner, at).at(-1);
  const liveTitle = ongoingActivity(simulatedName(scene ?? fallbackScene) ?? activityName(headlineKind));
  const headlineStart = scene ? scene.started_at : fallbackScene ? fallbackScene.started_at : null;
  const headlineUntil = scene ? scene.scene_valid_until : null;
  const origin = scene?.origin ?? fallbackScene?.origin;
  const linked = scene?.schedule_segment_id && planned.find(node =>
    activitySegments(node).some(s => s.segment_id === scene.schedule_segment_id));
  const next = timeline ? nextPlannedSegment(timeline.segments, at, merged?.bySegment, periods) : null;
  const prepare = preparations.find(item => Date.parse(item.start) > at.getTime() &&
    (!next || Date.parse(item.prepare) < Date.parse(next.display_start_at)));
  // 同一活动可以有多次动作回执。逐次计数，不再重复计算外层活动。
  const recentCount = (merged?.records.reduce((total, {fact}) => {
    const actions = bodyActions(fact, owner, at);
    return total + (actions.length || (isLiveNow(fact, at) ? 0 : 1));
  }, 0) ?? 0)
    + restsToday.filter(p => !isResting(p, at)).length;
  const intents = timeline?.intents ?? [];

  return (
    <>
      <section
        className={`life-hero ${headlineKind ? 'life-hero--active' : ''}`}
        data-testid="life-presence"
        data-activity={actualRest ? actualRest.mode : headlineKind ? 'running' : 'unknown'}
      >
        <div className="life-hero__copy">
          <div className="life-hero__eyebrow"><span className="life-hero__dot" />
            {!actualRest && lastAction ? '最近的动作' : '此刻的她'}
          </div>
          {actualRest ? (
            <>
              <h2 data-testid="life-now-headline">{actualRest.mode === 'sleep' ? '正在睡觉' : '正在小休'}</h2>
              <div className="life-hero__meta" data-testid="life-now-basis">
                <span>模拟生活</span>
                {actualRest.since && <span>{eventTime(actualRest.since, zone, day)} 起</span>}
                {actualRest.until && <span>计划至 {eventTime(actualRest.until, zone, day)}</span>}
              </div>
            </>
          ) : headlineKind ? (
            <>
              <h2 data-testid="life-now-headline">
                {lastAction?.description ?? liveTitle}
              </h2>
              <div className="life-hero__meta" data-testid="life-now-basis">
                {origin ? <span>{factOriginLabel(origin)}</span> : null}
                {lastAction ? <span>{eventTime(lastAction.occurred_at, zone, day)}</span> : headlineStart ? (
                  <span>
                    {eventTime(headlineStart, zone, day)} 起
                  </span>
                ) : null}
                {headlineUntil && !lastAction ? (
                  <span>情景有效至 {eventTime(headlineUntil, zone, day)}</span>
                ) : null}
              </div>
              {linked && onInspect && <button type="button" className="life-plan-link"
                onClick={() => onInspect(linked.segment.segment_id)}>查看关联安排 · {planTitle(linked.segment, at)}</button>}
              {fallbackScene?.note ? (
                <p className="life-hero__note" data-testid="life-now-note">{fallbackScene.note}</p>
              ) : null}
            </>
          ) : (
            <h2 data-testid="life-now-headline">
              {timelineFailed || timeline?.state === 'unavailable'
                ? '暂时无法确认当前活动'
                : timeline ? '暂无当前活动记录' : '正在读取当前活动…'}
            </h2>
          )}
          {sleep && <>
            <p>{sleep.summary}{sleep.feeling && <> 醒来的感受是「{sleep.feeling}」</>}</p>
            {onInspectSleep && <button type="button" className="life-plan-link"
              onClick={() => onInspectSleep(sleep.id)}>查看睡眠经过 ›</button>}
          </>}
        </div>
        <LifeIllustration active={Boolean(headlineKind && !actualRest)} />
      </section>

      {timeline && prepare ? (
        <section className="life-next" data-testid="life-next">
          <span className="life-next__label">接下来</span>
          <strong className="life-next__title">{prepare.title}</strong>
          <span className="life-next__time">
            建议 {formatInZone(prepare.prepare, timeline.display_timezone)} 开始准备 · {''}
            {!formatFullDayTimeInZone(prepare.start, timeline.display_timezone).startsWith(timeline.display_date) && '次日 '}
            {formatInZone(prepare.start, timeline.display_timezone)} 起
          </span>
        </section>
      ) : timeline && next ? (
        <section className="life-next" data-testid="life-next">
          <span className="life-next__label">接下来</span>
          <strong className="life-next__title">{planTitle(next, at)}</strong>
          <time className="life-next__time">
            {formatInZone(next.display_start_at, timeline.display_timezone)} 起
          </time>
        </section>
      ) : null}

      {!timelineFailed && timeline ? (
        <section className="life-today" aria-labelledby="life-today-title">
          {onScheduleChange && timeline.action?.position === 'today' ? (
            <ScheduleHeader key={timeline.action.plan_day} timeline={timeline} onChange={onScheduleChange}
              asleep={actualRest?.mode === 'sleep'}
              heading={<><h2 id="life-today-title">今天</h2><time>{dayLabel(timeline.display_date)}</time></>} />
          ) : <div className="life-section-heading">
            <h2 id="life-today-title">今天</h2><time>{dayLabel(timeline.display_date)}</time>
          </div>}
          {focus && focus !== revisit && <p className="life-day-focus">{focus}</p>}
          {revisit && (
            <p className="life-day-revisit">
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
                strokeWidth="1.7" strokeLinecap="round" role="img" aria-label="稍后再想">
                <circle cx="12" cy="12" r="9" />
                <path d="M12 7v5l3.5 2" />
              </svg>
              <span>{revisit}</span>
            </p>
          )}
          {calendar?.notes.length && onCalendar ? <button type="button" className="life-day-note" onClick={onCalendar}>
            {calendar.notes.join(' · ')} <span>查看月历 ›</span>
          </button> : null}
          {planned.length === 0 ? (
            <p className="life-day-empty" data-testid="life-day-empty">{segmentEmptyText(timeline)}</p>
          ) : (
            <ol className="life-day-list" data-testid="life-plan-list">
              {planned.map((node) => {
                const {segment} = node;
                const rests = activitySegments(node).flatMap(s => periods.get(s) ?? []);
                const {night, episode, times, title, others, unrecorded} =
                  restSummary(segment, rests, periods.has(segment), at, zone, day);
                const latest = merged && activityProgress(node, merged.bySegment, at);
                const progress = latest && !night && (!rests.length || isActivityRecord(latest.fact)) ? latest : null;
                // 步骤只说明该步骤的进展，不能拿它的起止替代整件事。
                const record = progress && !progress.step && isActivityRecord(progress.fact) ? progress.fact : null;
                const actions = bodyActions(record, owner, at);
                const firstAction = actions[0];
                const observed = firstAction?.description ?? (rests.length ? null : simulatedName(record));
                const displayTitle = observed ?? title;
                const started = record?.started_at && Date.parse(record.started_at) <= at.getTime()
                  ? eventTime(record.started_at, zone, day) : '';
                const ended = started && record?.ended_at && Date.parse(record.ended_at) <= at.getTime()
                  ? eventTime(record.ended_at, zone, day) : '';
                const phase = firstAction ? 'past' : episode ? isResting(episode, at) ? 'now' : 'past'
                  : record && started ? isLiveNow(record, at) ? 'now' : 'past' : dayPhase(segment, at);
                const status = night ? owner && unrecorded && '暂无休息记录'
                  : !progress && (rests.length || phase === 'past' ? '原计划' : phase === 'now' ? '当前计划' : '');
                return (
                  <li key={segment.segment_id} data-phase={phase} data-testid={`life-plan-${segment.segment_id}`}
                    data-latest={segment.plan_day === timeline.action?.plan_day && segment.source === 'model'
                      && segment.revision === timeline.revision}>
                    <time>{firstAction ? eventTime(firstAction.occurred_at, zone, day)
                      : times ? times.start : started || (segment.continues_from_previous_day
                      ? <>前一天<br />{formatInZone(segment.start_at, zone)}</>
                      : formatInZone(segment.display_start_at, zone))}</time>
                    <span className="life-day-list__line"><i /></span>
                    <div>
                      <div className="life-plan-copy">
                        {onInspect ? <button type="button" className="life-plan-link"
                          onClick={() => onInspect(segment.segment_id)}>
                          <strong>{displayTitle}</strong>
                          <span aria-hidden="true">›</span>
                        </button> : <strong>{displayTitle}</strong>}
                        {firstAction ? <span className="life-plan-status">模拟记录</span> : progress && <span className="life-plan-status">
                          {progress.step && '步骤 · '}
                          {showSimulationOrigin(progress.fact) && '模拟 · '}
                          {factStateLabel(progress.fact, at, progress.segment.end_at)}
                        </span>}
                        {status && <span className="life-plan-status">{status}</span>}
                        {times && <span className="life-plan-status">{times.finish}</span>}
                        {!night && !observed && segment.detail && <p className="life-plan-detail">{segment.detail}</p>}
                        <RestLines periods={others} earlier={!!episode} now={at} zone={zone} day={day} />
                      </div>
                      {ended && !actions.length ? <span>至 {ended}</span> : !started && !times && (
                        <span>{progress && '原定'}{segment.continues_next_day
                          ? `至次日 ${formatInZone(segment.end_at, zone)}`
                          : segment.display_end_at === timeline.display_window_end_at
                            ? '至 24:00'
                            : `至 ${formatInZone(segment.display_end_at, zone)}`}</span>
                      )}
                    </div>
                    {actions.slice(1).map((action,i) => <Fragment key={i}>
                      <time>{eventTime(action.occurred_at, zone, day)}</time>
                      <span className="life-day-list__line"><i /></span>
                      <div><strong>{action.description}</strong></div>
                    </Fragment>)}
                  </li>
                );
              })}
            </ol>
          )}
          {recentCount > 0 && timeline ? (
            <p className="life-happened-count" data-testid="life-happened">
              今日活动记录 {recentCount} 条
            </p>
          ) : null}
        </section>
      ) : null}

      {intents.length ? (
        <section className="life-later" aria-labelledby="life-later-title">
          <h2 id="life-later-title">未来意向</h2>
          <div className="life-later__items">
            {intents.slice(0, 3).map((intent) => (
              <div key={intent.intention_id}>
                <span>{INTENT_STATE[intent.state] ?? intent.state}</span>
                <strong>{dayLabel(intent.target_start_day)}{intent.target_end_day !== intent.target_start_day ? ` — ${dayLabel(intent.target_end_day)}` : ''}</strong>
              </div>
            ))}
          </div>
        </section>
      ) : null}
    </>
  );
}


/** 兼容旧调用点：`activity` 参数不再参与渲染（见文件头注释）。 */
export type { ActivityResponse };

/**
 * 没有时间线时的时间格式来源。
 *
 * 只有"时间轴读不到"这一条路径会走到这里；此时**不猜用户的展示时区**
 * （后端给的 display_timezone 才是权威），退回浏览器时区并把时刻精确到分钟，
 * 这样最坏情况也只是钟点可能与偏好时区不同，而不是显示一个错误的日期。
 */
function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/** 已过去 / 此刻 / 未到，按**展示区间**判，只用于画状态。 */
export function dayPhase(segment: LifeTimelineSegment, now: Date): 'past' | 'now' | 'upcoming' {
  const start = new Date(segment.display_start_at).getTime();
  const end = new Date(segment.display_end_at).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) return 'upcoming';
  if (end <= now.getTime()) return 'past';
  if (start <= now.getTime()) return 'now';
  return 'upcoming';
}
