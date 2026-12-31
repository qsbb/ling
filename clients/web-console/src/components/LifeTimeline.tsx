import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api';
import { eventTime, isResting, planTitle, restByItem, restSummary } from '../life/restModel';
import { RestLines } from './RestLines';
import { VideoActivityLinks } from './VideoActivityLinks';
import { explainError, type ExplainedError } from '../errors';
import {
  LAYER_LABEL,
  OUTLINE_FORCE_PROMPT,
  OUTLINE_IDLE_VIEW,
  OUTLINE_POLL_MAX_MS,
  OUTLINE_POLL_MS,
  OUTLINE_SUBMITTING_NOTE,
  SEGMENT_MAX_HEIGHT,
  SEGMENT_MIN_HEIGHT,
  SEGMENT_PX_PER_MINUTE,
  TIMELINE_STATE_COPY,
  INTENT_SOURCE_LABEL,
  activityName,
  activityProgress,
  activitySegments,
  bodyActions,
  simulatedName,
  recordsForDisplay,
  buildSegmentTree,
  dayActivities,
  isActivityRecord,
  showSimulationOrigin,
  commitmentTag,
  createOutlineScheduler,
  currentScene,
  dreamView,
  evidenceLabel,
  factOriginLabel,
  factStateLabel,
  formatDayTimeInZone,
  formatFullDayTimeInZone,
  formatInZone,
  formatRangeInZone,
  formatRecordRange,
  formatUnplannedRange,
  intentDayRange,
  intentSourceLabel,
  intentStateLabel,
  isLiveNow,
  isOutlineSuccess,
  isOutlineTerminal,
  jobStateCopy,
  mergeDayTimeline,
  newRequestId,
  nextPlannedSegment,
  outlineButtonLabel,
  outlineViewFromError,
  outlineViewFromJob,
  outlineViewTerminal,
  reasonCode,
  safeTimeZone,
  scheduleActionFor,
  segmentEmptyText,
  segmentHeightPx,
  segmentPhase,
  sourceLabel,
  submitFailureCopy,
  timezoneGapNote,
  timezoneSourceLabel,
  visibleRange,
  type DayRecord,
  type DayTimeline,
  type DisplayWindow,
  type DreamView,
  type OutlineJobApi,
  type OutlineJobView,
  type OutlineScheduler,
  type OutlineSchedulerOptions,
  type OutlineViewPhase,
  type SegmentNode,
  type SegmentPhase,
  type StateCopy,
} from '../life/timelineModel';
import type {
  DayIntentSummary,
  DreamCard,
  LifeTimelineFact,
  LifeTimelineOut,
  LifeTimelineSegment,
  RestPeriod,
} from '../types';
import { AgendaControls, type SegmentAction } from './AgendaControls';
import { useTimelineClock } from '../life/useTimelineClock';
import { AlertIcon, ChevronIcon, RefreshIcon } from './Icons';
import '../timeline.css';

export {
  INTENT_SOURCE_LABEL,
  LAYER_LABEL,
  OUTLINE_FORCE_PROMPT,
  OUTLINE_IDLE_VIEW,
  OUTLINE_POLL_MAX_MS,
  OUTLINE_POLL_MS,
  OUTLINE_SUBMITTING_NOTE,
  SEGMENT_MAX_HEIGHT,
  SEGMENT_MIN_HEIGHT,
  SEGMENT_PX_PER_MINUTE,
  TIMELINE_STATE_COPY,
  activityName,
  buildSegmentTree,
  commitmentTag,
  createOutlineScheduler,
  currentScene,
  dreamView,
  evidenceLabel,
  factOriginLabel,
  factStateLabel,
  formatDayTimeInZone,
  formatFullDayTimeInZone,
  formatInZone,
  formatRangeInZone,
  formatRecordRange,
  intentDayRange,
  intentSourceLabel,
  intentStateLabel,
  isLiveNow,
  isOutlineSuccess,
  isOutlineTerminal,
  jobStateCopy,
  mergeDayTimeline,
  newRequestId,
  nextPlannedSegment,
  outlineButtonLabel,
  outlineViewFromError,
  outlineViewFromJob,
  outlineViewTerminal,
  reasonCode,
  safeTimeZone,
  scheduleActionFor,
  segmentEmptyText,
  segmentHeightPx,
  segmentPhase,
  sourceLabel,
  submitFailureCopy,
  timezoneGapNote,
  visibleRange,
};
export type {
  DayRecord,
  DayTimeline,
  DreamView,
  OutlineJobApi,
  OutlineJobView,
  OutlineScheduler,
  OutlineSchedulerOptions,
  OutlineViewPhase,
  SegmentNode,
  SegmentPhase,
  StateCopy,
};

interface RecordRowProps {
  owner?: boolean;
  record: DayRecord;
  now: Date;
  timeZone: string;
  timeline: DisplayWindow;
  loose?: boolean;
  testIdPrefix: string;
  planEnd?: string;
}

export function RecordRow({ record, now, timeZone, timeline, loose = false, testIdPrefix, planEnd, owner = false }: RecordRowProps) {
  const fact = record.fact;
  if (!isActivityRecord(fact)) {
    return <li className="tl-check" data-testid={`tl-check-${fact.activity_id}`}>
      {factStateLabel(fact, now, planEnd)}
    </li>;
  }
  const live = isLiveNow(fact, now);
  const actions = bodyActions(fact, owner, now);
  const visible = visibleRange(fact, timeline);
  const day = formatFullDayTimeInZone(timeline.display_window_start_at, timeZone).slice(0, 10);
  const shown = fact.started_at && !fact.ended_at
    ? eventTime(fact.started_at, timeZone, day) + ' 起'
    : formatRecordRange(visible, timeZone) || '时间未知';
  const realRange =
    fact.started_at && fact.ended_at
      ? `${formatDayTimeInZone(fact.started_at, timeZone)}–${formatDayTimeInZone(fact.ended_at, timeZone)}`
      : '';
  return (
    <li
      className={`tl-fact tl-fact--solid${live ? ' tl-fact--live' : ''}${loose ? ' tl-fact--loose' : ''}`}
      data-testid={`${testIdPrefix}-${fact.activity_id}`}
      data-evidence={fact.evidence_kind}
      data-state={fact.state}
      data-origin={fact.origin}
    >
      {actions.length ? <span className="tl-fact__actions">{actions.map((action, i) =>
        <span className="tl-fact__name" key={i}>
          {eventTime(action.occurred_at, timeZone, day)} {action.description}
        </span>
      )}</span> : <span className="tl-fact__name">{simulatedName(fact) ?? activityName(fact.kind)}</span>}
      <span className="tl-fact__label">{factStateLabel(fact, now)}</span>
      <span className="tl-fact__time">
        {actions.length ? '活动时段 ' : ''}{shown}
        {visible.crossesForward ? ' · 跨到次日' : ''}
        {visible.crossesBackward ? ' · 从前一天延续' : ''}
      </span>
      {(fact.origin !== 'simulated' || showSimulationOrigin(fact)) &&
        <span className="tl-fact__kind">{factOriginLabel(fact.origin)}</span>}
      {realRange && (visible.crossesForward || visible.crossesBackward) ? (
        <span className="tl-fact__real">真实起止 {realRange}</span>
      ) : null}
      {live && fact.scene_valid_until ? (
        <span className="tl-fact__scene">情景有效至 {eventTime(fact.scene_valid_until, timeZone, day)}</span>
      ) : null}
      {owner && <VideoActivityLinks area="timeline" item={fact} />}
    </li>
  );
}

function SegmentFacts({
  records, planEnd, owner,
  now,
  timeZone,
  timeline,
}: {
  records: readonly DayRecord[];
  owner: boolean;
  planEnd: string;
  now: Date;
  timeZone: string;
  timeline: DisplayWindow;
}) {
  if (records.length === 0) return null;
  return (
    <ul className="tl-seg__facts">
      {records.map((record) => (
        <RecordRow
          key={record.fact.activity_id}
          owner={owner}
          record={record}
          now={now}
          timeZone={timeZone}
          timeline={timeline}
          testIdPrefix="tl-fact"
          planEnd={planEnd}
        />
      ))}
    </ul>
  );
}

interface TimelineLinks {
  inspected?: {segmentId: string};
  segmentAction?: SegmentAction;
  onCalendar?: () => void;
}

interface SegmentRowProps extends TimelineLinks {
  node: SegmentNode;
  owner: boolean;
  rests: ReadonlyMap<LifeTimelineSegment, RestPeriod[]>;
  depth: number;
  bySegment: ReadonlyMap<string, DayRecord[]>;
  now: Date;
  timeZone: string;
  timeline: DisplayWindow;
  collapsed: ReadonlySet<string>;
  onToggle: (segmentId: string) => void;
}

function SegmentRow({ node, owner, rests, depth, bySegment, now, timeZone, timeline, collapsed, onToggle, inspected,
  segmentAction, onCalendar }: SegmentRowProps) {
  const segment = node.segment;
  const phase = segmentPhase(segment, now);
  const hasChildren = node.children.length > 0;
  const isCollapsed = collapsed.has(segment.segment_id);
  const shownSegments = isCollapsed ? activitySegments(node) : [segment];
  const periods = shownSegments.flatMap(s => rests.get(s) ?? []);
  const day = formatFullDayTimeInZone(timeline.display_window_start_at, timeZone).slice(0, 10);
  const {night, title, episode, times, others, unrecorded} =
    restSummary(segment, periods, rests.has(segment), now, timeZone, day);
  const progress = hasChildren ? activityProgress(node, bySegment, now) : null;
  const child = isCollapsed && progress?.step ? progress : null;
  const ownFacts = recordsForDisplay(bySegment.get(segment.segment_id) ?? [])
    .filter(r => isActivityRecord(r.fact) || (!periods.length && !progress?.step && !night));
  const nextStep = phase !== 'past' && !ownFacts.some(record =>
    ['skipped', 'elapsed', 'delegated', 'simulated'].includes(record.fact.schedule_outcome ?? ''),
  ) && node.children.find(({segment:s}) => Date.parse(s.display_start_at) > now.getTime()
    && (s.anchor_kind !== 'sleep' || Date.parse(s.start_at) > now.getTime()) && !rests.has(s)
    && !bySegment.get(s.segment_id)?.some(r => r.fact.schedule_outcome !== 'pending'))?.segment;
  const tag = night ? null : commitmentTag(segment);
  const status = times ? times.range
    : periods.length || ownFacts.length ? null
    : child ? (showSimulationOrigin(child.fact) ? '步骤 · 模拟 · ' : '步骤 · ') + factStateLabel(child.fact, now, child.segment.end_at)
    : night ? owner && unrecorded && '暂无休息记录'
    : phase === 'now' && !progress ? '当前计划' : null;
  const highlighted = episode ? isResting(episode, now) : !child && !night;
  const layer = LAYER_LABEL[segment.layer] ?? segment.layer;
  const target = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (inspected?.segmentId !== segment.segment_id) return;
    target.current?.scrollIntoView?.({ block: 'center' });
    target.current?.focus({ preventScroll: true });
  }, [inspected, segment.segment_id]);
  const end = segment.display_end_at === timeline.display_window_end_at ? '24:00' : formatInZone(segment.display_end_at, timeZone);

  return (
    <li
      className={`tl-item tl-item--${phase}`}
      ref={target} tabIndex={-1}
      data-testid={`tl-seg-${segment.segment_id}`}
      data-phase={phase}
      data-layer={segment.layer}
      data-status={segment.status}
    >
      <div className="tl-item__time" aria-hidden="true">
        <span>{formatInZone(segment.display_start_at, timeZone)}</span>
        <span className="tl-item__time-end">{end}</span>
      </div>

      <div
        className={`tl-seg tl-seg--plan tl-seg--layer-${segment.layer} tl-seg--${phase}`}
        style={{ minHeight: `${segmentHeightPx(segment)}px` }}
        title={`${night ? '休息时段' : title}｜计划起止 ${formatDayTimeInZone(segment.start_at, timeZone)}–${formatDayTimeInZone(segment.end_at, timeZone)}（${timeZone}）｜计划日 ${segment.plan_day}`}
      >
        {segment.continues_from_previous_day ? (
          <span className="tl-seg__edge tl-seg__edge--from" data-testid="tl-continues-from">
            ← 前一天
          </span>
        ) : null}
        <div className="tl-seg__head">
          {hasChildren ? (
            <button
              type="button"
              className="tl-seg__toggle"
              aria-expanded={!isCollapsed}
              aria-label={`${isCollapsed ? '展开' : '收起'}${title}的步骤`}
              data-testid={`tl-toggle-${segment.segment_id}`}
              onClick={() => onToggle(segment.segment_id)}
            >
              <ChevronIcon size={13} />
              <span>{isCollapsed ? '展开步骤' : '收起步骤'}</span>
            </button>
          ) : null}
          {((!night && periods.length > 0) || ownFacts.some(({fact}) => simulatedName(fact) || fact.body_actions?.length)) &&
            <span className="tl-seg__tag">原计划</span>}
          <span className="tl-seg__title">{title}</span>
          {tag && tag !== title ? <span className="tl-seg__tag">{tag}</span> : null}
          {status && <span className={highlighted ? 'tl-seg__now' : 'tl-seg__history'}>{status}</span>}
        </div>
        {!night && segment.detail && <p className="life-plan-detail">{segment.detail}</p>}
        <RestLines periods={others} earlier={!!episode} now={now} zone={timeZone} day={day} />
        <div className="tl-seg__meta">
          {depth > 0 && <span>{layer}</span>}
          <span>{sourceLabel(segment.source)}</span>
          <span className="tl-seg__range">
            {phase !== 'upcoming' || periods.length ? '原定 ' : ''}
            {segment.continues_next_day || segment.continues_from_previous_day
              ? `${formatDayTimeInZone(segment.start_at, timeZone)}–${formatDayTimeInZone(segment.end_at, timeZone)}`
              : `${formatInZone(segment.display_start_at, timeZone)}–${end}`}
          </span>
        </div>
        {nextStep && isCollapsed && <p className="life-plan-detail">
          计划下一步 · {formatInZone(nextStep.display_start_at, timeZone)} {planTitle(nextStep, now)}
        </p>}
        {segment.managed_by === 'calendar' ? onCalendar &&
          <button type="button" className="link-button tl-manage" onClick={onCalendar}>在月历中查看</button>
          : segmentAction?.(segment)}
        <SegmentFacts records={ownFacts} owner={owner} planEnd={segment.end_at} now={now} timeZone={timeZone} timeline={timeline} />
        {segment.continues_next_day ? (
          <span className="tl-seg__edge tl-seg__edge--next" data-testid="tl-continues-next">
            → 次日
          </span>
        ) : null}
      </div>

      {hasChildren && !isCollapsed ? (
        <ol className="tl-children tl-children--depth" data-testid={`tl-children-${segment.segment_id}`}>
          {node.children.map((child) => (
            <SegmentRow
              key={child.segment.segment_id}
              node={child} owner={owner} rests={rests}
              depth={depth + 1}
              bySegment={bySegment}
              now={now}
              timeZone={timeZone}
              timeline={timeline}
              collapsed={collapsed}
              onToggle={onToggle}
              inspected={inspected}
              segmentAction={segmentAction}
              onCalendar={onCalendar}
            />
          ))}
        </ol>
      ) : null}
    </li>
  );
}

export interface TimelineTrackProps extends TimelineLinks {
  owner?: boolean;
  segments: readonly LifeTimelineSegment[];
  bySegment: ReadonlyMap<string, DayRecord[]>;
  timeZone: string;
  timeline: DisplayWindow;
  now: Date;
  defaultCollapsed?: readonly string[];
}

export function TimelineTrack({
  segments, owner = false,
  bySegment,
  timeZone,
  timeline,
  now,
  defaultCollapsed, inspected, segmentAction, onCalendar,
}: TimelineTrackProps) {
  const tree = useMemo(() => buildSegmentTree(segments), [segments]);
  const rests = restByItem(tree.flatMap(activitySegments), now, owner);
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(
    () => new Set(defaultCollapsed ?? tree.map(node => node.segment.segment_id)),
  );
  useEffect(() => {
    if (!inspected) return;
    setCollapsed(previous => {
      if (!previous.has(inspected.segmentId)) return previous;
      const next = new Set(previous);
      next.delete(inspected.segmentId);
      return next;
    });
  }, [inspected]);
  const toggle = (segmentId: string) => {
    setCollapsed((current) => {
      const next = new Set(current);
      if (next.has(segmentId)) next.delete(segmentId);
      else next.add(segmentId);
      return next;
    });
  };
  return (
    <ol className="tl-track" aria-label="一天的计划时间轴">
      {tree.map((node) => (
        <SegmentRow
          key={node.segment.segment_id}
          node={node} owner={owner} rests={rests}
          depth={0}
          bySegment={bySegment}
          now={now}
          timeZone={timeZone}
          timeline={timeline}
          collapsed={collapsed}
          onToggle={toggle}
          inspected={inspected}
          segmentAction={segmentAction}
          onCalendar={onCalendar}
        />
      ))}
    </ol>
  );
}

export function TimelineHeader({
  timeline,
  onRetry,
}: {
  timeline: LifeTimelineOut;
  onRetry?: () => void;
}) {
  const copy = TIMELINE_STATE_COPY[timeline.state];
  const code = reasonCode(timeline);
  const gap = timezoneGapNote(timeline);
  const count = dayActivities(timeline.segments).length;
  const explanation = timeline.reason_explanation ?? (
    timeline.state === 'degraded' || timeline.state === 'failed' ? '具体原因暂不明确。' : null
  );
  const lastModelOutline = formatFullDayTimeInZone(
    timeline.last_model_outline_at,
    timeline.display_timezone,
  );
  return (
    <header className="tl-head">
      <div className="tl-heading">
        <div>
          <span className="tl-day__label">当日日程</span>
          <h3 className="tl-heading__date">{timeline.display_date}</h3>
          <span className="tl-day__tz">{timeline.display_timezone}</span>
        </div>
        {timeline.state !== 'unavailable' ? (
          <span className="tl-heading__count">{count} 项安排</span>
        ) : null}
      </div>
      {gap ? (
        <p className="tl-days__note" data-testid="tl-tz-note">
          {gap}
        </p>
      ) : null}

      <p className="tl-state" data-testid="tl-state" data-state={timeline.state}>
        <strong>{copy.label}</strong>
        {onRetry && timeline.state === 'unavailable' ? (
          <button type="button" className="button button--small" onClick={onRetry}>
            <RefreshIcon /> 重试
          </button>
        ) : null}
      </p>
      {explanation ? (
        <p className="tl-reason" data-testid="tl-reason">{explanation}</p>
      ) : null}
      <details className="tl-diagnostics" data-testid="tl-diagnostics">
        <summary>生成详情与时区</summary>
        <div className="tl-diagnostics__body">
          <div className="tl-days">
            <div className="tl-day" data-testid="tl-display-day">
              <span className="tl-day__label">你的今天（展示日）</span>
              <strong className="tl-day__value">{timeline.display_date}</strong>
              <span className="tl-day__tz">
                {timeline.display_timezone}
                <span className="tl-day__src">· {timezoneSourceLabel(timeline.display_timezone_source)}</span>
              </span>
            </div>
            <div className="tl-day" data-testid="tl-plan-day">
              <span className="tl-day__label">她的计划日</span>
              <strong className="tl-day__value">{timeline.plan_day}</strong>
              <span className="tl-day__tz">
                {timeline.actor_timezone}
                <span className="tl-day__src">· {timezoneSourceLabel(timeline.actor_timezone_source)}</span>
              </span>
            </div>
          </div>
          {code ? (
            <code className="tl-state__code" data-testid="tl-reason-code">
              原因码：{code}
            </code>
          ) : null}
          <p className="tl-last-model" data-testid="tl-last-model">
            最近一次模型生成成功（所有日期） · {lastModelOutline || '未知'}
          </p>
          <dl className="tl-times">
            <div className="tl-times__row">
              <dt>生成到期</dt>
              <dd data-testid="tl-due-at">{formatDayTimeInZone(timeline.outline_due_at, timeline.display_timezone)}</dd>
            </div>
            <div className="tl-times__row">
              <dt>计划最近变更</dt>
              <dd data-testid="tl-generated-at">
                {timeline.generated_at
                  ? formatDayTimeInZone(timeline.generated_at, timeline.display_timezone)
                  : '未知'}
              </dd>
            </div>
            <div className="tl-times__row">
              <dt>计划版本</dt>
              <dd>
                r{timeline.revision}
                {!timeline.has_private_content && timeline.superseded_segment_count > 0
                  ? ` · 已替换 ${timeline.superseded_segment_count} 个时段`
                  : ''}
              </dd>
            </div>
          </dl>
        </div>
      </details>

    </header>
  );
}

function UnplannedPeriods({ timeline }: { timeline: LifeTimelineOut }) {
  const unplanned = timeline.unplanned;
  if (!unplanned || timeline.hidden_segment_count > 0) return null;
  const timeZone = timeline.display_timezone;
  return (
    <section className="tl-unplanned" data-testid="tl-unplanned">
      <h4>未安排的时段</h4>
      <p>
        计划范围 {formatUnplannedRange(unplanned.scope_start_at, unplanned.scope_end_at, timeZone)}
      </p>
      {unplanned.periods.length ? (
        <ul>
          {unplanned.periods.map((period) => (
            <li key={`${period.start_at}-${period.end_at}`}>
              {formatUnplannedRange(period.start_at, period.end_at, timeZone)}
            </li>
          ))}
        </ul>
      ) : (
        <p>这个范围内已有计划覆盖全部时段。</p>
      )}
    </section>
  );
}

export function TimelineChecks({
  checks,
  timeZone, now,
}: {
  now: Date;
  checks: readonly LifeTimelineFact[];
  timeZone: string;
}) {
  if (!checks.length) return null;
  return (
    <details className="tl-checks" data-testid="tl-checks" data-count={checks.length}>
      <summary>
        <span className="tl-checks__title">到时记录</span>
        <span className="tl-checks__count">{checks.length}</span>
        <span className="tl-checks__hint">执行情况未确认</span>
      </summary>
      <ul className="tl-checks__list">
        {checks.map((fact) => (
          <li
            key={fact.activity_id}
            className="tl-check"
            data-testid={`tl-check-${fact.activity_id}`}
            data-evidence={fact.evidence_kind}
          >
            {fact.schedule_outcome ? <span>{factStateLabel(fact, now)}</span> : <>
              <span className="tl-check__time">
                {formatRangeInZone(fact.started_at, fact.ended_at, timeZone) || '时间未知'}
              </span>
              <span className="tl-check__origin">{factOriginLabel(fact.origin)}</span>
              <span className="tl-check__label">{activityName(fact.kind)} · 时间到了</span>
            </>}
          </li>
        ))}
      </ul>
    </details>
  );
}

export function IntentSection({
  intents,
}: {
  intents: readonly DayIntentSummary[];
}) {
  return (
    <section className="tl-intents" aria-label="未来 7 天的意向" data-testid="tl-intents">
      <h3 className="tl-intents__title">未来 7 天的意向</h3>
      {intents.length === 0 ? (
        <p className="tl-intents__empty">
          暂无可见意向
        </p>
      ) : (
        <ul className="tl-intents__list">
          {intents.map((intent) => (
            <li key={intent.intention_id} className="tl-intent" data-testid={`tl-intent-${intent.intention_id}`}>
              <span className="tl-intent__days">{intentDayRange(intent)}</span>
              <span className="tl-intent__state">{intentStateLabel(intent.state)}</span>
              <span className="tl-intent__source">{intentSourceLabel(intent.source_kind)}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function DreamCardView({ dream }: { dream: DreamCard | null | undefined }) {
  const view = dreamView(dream);
  return (
    <section className="tl-dream" aria-label="梦" data-testid="tl-dream" data-dream-view={view}>
      <h3 className="tl-dream__title">梦</h3>
      {view === 'none' ? (
        <p className="tl-dream__none">暂无梦境记录。</p>
      ) : null}
      {view === 'restricted' && dream ? (
        <>
          <div className="tl-dream__head">
            {dream.origin === 'simulated' ? (
              <span className="tl-dream__badge" data-testid="tl-dream-simulated">
                模拟梦景
              </span>
            ) : null}
          </div>
          <p className="tl-dream__restricted" data-testid="tl-dream-restricted">
            私密梦境，正文已隐藏。
          </p>
        </>
      ) : null}
      {view === 'content' && dream ? (
        <>
          <div className="tl-dream__head">
            {dream.origin === 'simulated' ? (
              <span className="tl-dream__badge" data-testid="tl-dream-simulated">
                模拟梦景
              </span>
            ) : null}
          </div>
          {dream.status === 'no_dream' ? (
            <p className="tl-dream__none">当晚没有留下梦境片段。</p>
          ) : null}
          {dream.title ? <p className="tl-dream__heading">{dream.title}</p> : null}
          {dream.narrative ? (
            <p className="tl-dream__text">{dream.narrative}</p>
          ) : dream.status !== 'no_dream' ? (
            <p className="tl-dream__none">未记录正文。</p>
          ) : null}
        </>
      ) : null}
    </section>
  );
}

export interface LifeTimelineProps extends TimelineLinks {
  owner?: boolean;
  timeline: LifeTimelineOut;
  now?: Date;
  defaultCollapsed?: readonly string[];
  onRetry?: () => void;
}

export function LifeTimeline({ timeline, now, defaultCollapsed, onRetry, ...links }: LifeTimelineProps) {
  const at = useTimelineClock(now, timeline);
  const timeZone = timeline.display_timezone;
  const merged = mergeDayTimeline(timeline, links.owner, at);
  return (
    <section className="tl" data-testid="life-timeline" data-state={timeline.state}>
      <TimelineHeader timeline={timeline} onRetry={onRetry} />
      {timeline.state !== 'unavailable' ? (
        <>
          {timeline.segments.length || merged.loose.length || timeline.unplanned ? (
            <div className="tl-plans">
              {timeline.segments.length > 0 ? (
                <>
                  <h3 className="tl-plans__title">
                    {timeline.action?.position === 'tomorrow' ? '明日计划' : timeline.action ? '今日计划' : '当天计划'}
                  </h3>
                  <TimelineTrack
                    segments={timeline.segments}
                    bySegment={merged.bySegment}
                    timeZone={timeZone}
                    timeline={timeline}
                    now={at}
                    key={timeline.display_date + '/' + timeline.revision}
                    defaultCollapsed={defaultCollapsed}
                    {...links}
                  />
                </>
              ) : null}
              {merged.loose.length > 0 ? (
                <section className="tl-loose" data-testid="tl-loose">
                  <h4 className="tl-loose__title">未关联计划的活动</h4>
                  <ul className="tl-loose__list">
                    {merged.loose.map((record) => (
                      <RecordRow
                        key={record.fact.activity_id}
                        owner={links.owner}
                        record={record}
                        now={at}
                        timeZone={timeZone}
                        timeline={timeline}
                        loose
                        testIdPrefix="tl-fact-loose"
                      />
                    ))}
                  </ul>
                </section>
              ) : null}
              <UnplannedPeriods timeline={timeline} />
            </div>
          ) : null}
          <TimelineChecks checks={merged.checks} timeZone={timeZone} now={at} />
          <IntentSection intents={timeline.intents} />
          <DreamCardView dream={timeline.dream} />
        </>
      ) : null}
    </section>
  );
}

export interface GenerateScheduleButtonProps {
  planDay: string;
  action: 'generate' | 'regenerate';
  busy: boolean;
  status: string | null;
  statusTone: 'info' | 'error';
  onGenerate: () => void;
  forcePrompt: string;
  heading?: React.ReactNode;
  label?: string;
  check?: boolean;
  currentResult?: boolean;
  onDismiss?: () => void;
}

export function GenerateScheduleButton({
  planDay, action, busy, status, statusTone, onGenerate, forcePrompt, heading, label, check, currentResult, onDismiss,
}: GenerateScheduleButtonProps) {
  const [confirming, setConfirming] = useState(false);
  const primary = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const close = () => {
    setConfirming(false);
    primary.current?.focus({ preventScroll: true });
  };
  useEffect(() => {
    if (busy) setConfirming(false);
    else if (confirming) cancel.current?.focus({preventScroll: true});
  }, [busy, confirming]);

  return (
    <div className="tl-gen" data-testid="tl-generate"
      onKeyDown={event => { if (confirming && event.key === 'Escape') close(); }}>
      <div className="tl-gen__row life-section-heading">
        {heading}
        <button ref={primary} type="button" className="button button--small tl-gen__button"
          data-testid="tl-generate-button" data-action={action} data-target-day={planDay}
          disabled={busy} aria-busy={busy} aria-expanded={confirming}
          onClick={() => check ? onGenerate() : setConfirming(!confirming)}>
          {busy ? <span className="spinner" aria-hidden="true" /> : <RefreshIcon />}
          {label ?? outlineButtonLabel(action, busy)}
        </button>
      </div>
      {confirming && !busy ? (
        <div className="tl-gen__confirm" data-testid="tl-generate-confirm" role="group" aria-label="确认日程范围">
          <p className="tl-gen__confirm-text">{forcePrompt}</p>
          <div className="tl-gen__confirm-actions">
            <span>可能调用生活规划模型</span>
            <button ref={cancel} type="button" className="button button--small button--ghost"
              data-testid="tl-generate-cancel" onClick={close}>取消</button>
            <button type="button" className="button button--small button--primary"
              data-testid="tl-generate-confirm-ok" onClick={() => { close(); onGenerate(); }}>
              确认{action === 'regenerate' ? '刷新' : '生成'}
            </button>
          </div>
        </div>
      ) : status ? (
        <div className={`tl-gen__status tl-gen__status--${statusTone}`}
          data-testid="tl-generate-status" data-tone={statusTone} data-current={currentResult} role="status" aria-live="polite">
          <span>{status}</span>
          {onDismiss && <button type="button" className="ghost-button" onClick={onDismiss} aria-label="收起结果">×</button>}
        </div>
      ) : null}
    </div>
  );
}

interface ScheduleHeaderProps {
  timeline: LifeTimelineOut;
  onChange: (value: LifeTimelineOut, started?: number) => void;
  heading: React.ReactNode;
  asleep?: boolean;
  client?: TimelinePanelApi;
  options?: Pick<OutlineSchedulerOptions, 'pollMs' | 'maxMs' | 'sleep' | 'makeRequestId'>;
}

export function ScheduleHeader({timeline, heading, client = api, onChange, asleep, options}: ScheduleHeaderProps) {
  const scope = timeline.action;
  const [view, setView] = useState<OutlineJobView>(OUTLINE_IDLE_VIEW);
  const [readFailed, setReadFailed] = useState(false);
  const current = useRef({timeline, onChange});
  current.current = {timeline, onChange};
  const mounted = useRef(false);
  const reload = async () => {
    const before = current.current.timeline;
    const started = Date.now();
    try {
      const next = await client.lifeTimeline(before.action?.position === 'today' ? undefined : before.display_date);
      if (!mounted.current || before !== current.current.timeline) return;
      if (next.state === 'unavailable') { setReadFailed(true); return; }
      setReadFailed(false);
      current.current.onChange(next, started);
    } catch {
      if (mounted.current) setReadFailed(true);
    }
  };
  const { pollMs, maxMs, sleep, makeRequestId } = options ?? {};
  const scheduler = useMemo(() => createOutlineScheduler({
    api: client, onChange: next => { if (mounted.current) setView(next); },
    onSettled: result => { if (mounted.current && outlineViewTerminal(result)) void reload(); },
    ...(scope ? {scope: {intent: scope.intent, expected_revision: scope.revision, expected_timezone: timeline.actor_timezone}} : {}),
    ...(pollMs === undefined ? {} : {pollMs}), ...(maxMs === undefined ? {} : {maxMs}),
    ...(sleep ? {sleep} : {}), ...(makeRequestId ? {makeRequestId} : {}),
  }), [client, scope?.plan_day, scope?.intent, scope?.revision, timeline.actor_timezone, pollMs, maxMs, sleep, makeRequestId]);

  useEffect(() => {
    mounted.current = true;
    if (scope?.job_id) void scheduler.resume(scope.job_id);
    return () => { mounted.current = false; };
  }, [scheduler, scope?.job_id]);

  if (!scope || timeline.state === 'unavailable') return <div className="life-section-heading">{heading}</div>;
  const busy = view.phase === 'submitting' || view.phase === 'polling';
  const unknown = view.phase === 'timeout' || (view.phase === 'error' && !!view.jobId);
  const retry = !!scheduler.pendingRequestId;
  const later = scope.position === 'tomorrow';
  const review = scope.intent === 'review';
  const verb = review ? '刷新' : scope.revision > 0 ? '补排' : '生成';
  const target = later ? '明天的安排' : asleep ? '醒来后的安排和今晚的作息' : '今天余下的安排';
  const zone = timeline.actor_timezone !== timeline.display_timezone || timeline.display_date !== scope.plan_day
    ? `按她当地时间 ${scope.plan_day}（${timeline.actor_timezone}）。` : '';
  const reread = readFailed || !!view.needsRead;
  const label = reread ? '重新读取' : busy ? (view.phase === 'submitting' ? '正在提交…' : '正在规划…')
    : unknown ? '查看进度' : retry ? '重试提交' : verb + (later ? '明天的' : '') + '日程';
  const refreshed = !readFailed && view.phase === 'ready' && view.revision === scope.revision
    && timeline.plan_day === scope.plan_day && timeline.revision === view.revision;
  const added = refreshed ? dayActivities(timeline.segments).map(node => node.segment)
    .filter(s => s.plan_day === scope.plan_day && s.revision === scope.revision && !s.anchor_kind) : [];
  const note = readFailed ? '未能读取最新安排，当前仍显示旧内容。' :
    added.length ? `${view.note} 本次更新包括${added.slice(0, 2).map(s => s.title).join('、')}。` : view.note;
  const error = readFailed || unknown || view.phase === 'failed' || view.phase === 'error';
  return <GenerateScheduleButton
    key={scope.plan_day + '/' + scope.revision}
    planDay={scope.plan_day} action={review ? 'regenerate' : 'generate'} heading={heading} label={label}
    busy={busy} check={reread || unknown || retry} status={busy ? null : note} currentResult={refreshed}
    statusTone={error ? 'error' : 'info'}
    forcePrompt={`${zone}${review ? '重新考虑' : '规划'}${target}？会保留已开始的时段和确认的约定。她可以留白${review ? '，也可以不改' : ''}。${asleep ? '这次不会叫醒她。' : ''}`}
    {...(!unknown && !reread && !retry ? {onDismiss: () => setView(OUTLINE_IDLE_VIEW)} : {})}
    onGenerate={() => {
      if (reread) {
        if (view.needsRead) setView(OUTLINE_IDLE_VIEW);
        void reload();
        return;
      }
      if (unknown && view.jobId) { void scheduler.resume(view.jobId); return; }
      setView({phase: 'submitting', note: OUTLINE_SUBMITTING_NOTE, jobId: null});
      if (retry) void scheduler.retry();
      else void scheduler.submit(scope.plan_day, review);
    }}
  />;
}

export interface TimelinePanelApi extends OutlineJobApi {
  lifeTimeline(date?: string): Promise<LifeTimelineOut>;
}

export interface LifeTimelinePanelProps extends Pick<TimelineLinks, 'inspected' | 'onCalendar'> {
  title?: string;
  embedded?: boolean;
  /** 核对身体变化时暂时收起旧依据，日程编辑器和草稿保持挂载。 */
  recordsHidden?: boolean;
  ownerControls?: 'full' | 'day';
  client?: TimelinePanelApi;
  timeline?: LifeTimelineOut | null;
  onTimelineChange?: (timeline: LifeTimelineOut, started?: number) => void;
  pollMs?: number;
  maxMs?: number;
  sleep?: (ms: number) => Promise<void>;
  makeRequestId?: () => string;
}

export function LifeTimelinePanel({
  title = '今天的时间轴',
  embedded = false,
  recordsHidden = false,
  ownerControls,
  client = api,
  timeline: initialTimeline = null,
  onTimelineChange,
  pollMs,
  maxMs,
  sleep,
  makeRequestId, inspected, onCalendar,
}: LifeTimelinePanelProps) {
  const [timeline, setTimeline] = useState<LifeTimelineOut | null>(initialTimeline);
  const [loading, setLoading] = useState(initialTimeline === null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const readId = useRef(0);
  useEffect(() => () => { ++readId.current; }, [initialTimeline, recordsHidden]);
  const load = useCallback(async () => {
    const request = ++readId.current;
    const started = Date.now();
    setLoading(true);
    setError(null);
    try {
      const next = await client.lifeTimeline(initialTimeline?.display_date);
      if (request !== readId.current) return;
      if (!initialTimeline || next.state !== 'unavailable') setTimeline(next);
      onTimelineChange?.(next, started);
    } catch (cause) {
      if (request === readId.current) setError(explainError(cause));
    } finally {
      if (request === readId.current) setLoading(false);
    }
  }, [client, initialTimeline, onTimelineChange]);

  useEffect(() => {
    if (initialTimeline === null) void load();
  }, [initialTimeline, load]);

  useEffect(() => {
    if (initialTimeline !== null) {
      setTimeline(initialTimeline);
      setLoading(false);
    }
  }, [initialTimeline]);

  return (
    <div className="tl-panel" data-testid="life-timeline-panel">
      {timeline?.action && !embedded ? (
        <ScheduleHeader key={timeline.action.plan_day} timeline={timeline} client={client}
          heading={<h2 className="life-section tl-panel__title">{title}</h2>}
          onChange={(next, started) => { setTimeline(next); onTimelineChange?.(next, started); }}
          options={{...(pollMs === undefined ? {} : {pollMs}), ...(maxMs === undefined ? {} : {maxMs}),
                    ...(sleep ? {sleep} : {}), ...(makeRequestId ? {makeRequestId} : {})}} />
      ) : <h2 className="life-section tl-panel__title">{title}</h2>}
      {loading && !timeline ? <p className="page__hint">正在读取时间轴…</p> : null}
      {error ? (
        <div className="banner banner--error" role="alert">
          <AlertIcon />
          <div>
            <strong>{error.reason}</strong>
            {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
          </div>
          <button type="button" className="button button--small" onClick={() => void load()}>
            <RefreshIcon /> 重试
          </button>
        </div>
      ) : null}

      {timeline && (ownerControls && client === api ?
        <AgendaControls key={timeline.display_date + '/' + timeline.revision} day={timeline.display_date}
          timezone={timeline.display_timezone} dayOnly={ownerControls === 'day'} onChange={() => void load()}>
          {segmentAction => !recordsHidden && <LifeTimeline owner timeline={timeline} onRetry={() => void load()}
            inspected={inspected} segmentAction={segmentAction} onCalendar={onCalendar} />}
        </AgendaControls>
        : !recordsHidden && <LifeTimeline timeline={timeline} onRetry={() => void load()} inspected={inspected} />)}
    </div>
  );
}
