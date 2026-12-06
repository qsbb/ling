import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api';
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
  buildSegmentTree,
  commitmentTag,
  createOutlineScheduler,
  currentScene,
  dreamView,
  evidenceLabel,
  factOriginLabel,
  factStateLabel,
  factsForSegment,
  formatDayTimeInZone,
  formatFullDayTimeInZone,
  formatInZone,
  formatRangeInZone,
  formatRecordRange,
  formatUnplannedRange,
  hiddenSummary,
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
  outlineIdleHint,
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
} from '../types';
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
  factsForSegment,
  formatDayTimeInZone,
  formatFullDayTimeInZone,
  formatInZone,
  formatRangeInZone,
  formatRecordRange,
  hiddenSummary,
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
  outlineIdleHint,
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
  record: DayRecord;
  now: Date;
  timeZone: string;
  timeline: DisplayWindow;
  loose?: boolean;
  testIdPrefix: string;
}

export function RecordRow({ record, now, timeZone, timeline, loose = false, testIdPrefix }: RecordRowProps) {
  const fact = record.fact;
  const live = isLiveNow(fact, now);
  const visible = visibleRange(fact, timeline);
  const shown = formatRecordRange(visible, timeZone) || '时间未知';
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
      <span className="tl-fact__name">{activityName(fact.kind)}</span>
      <span className="tl-fact__label">{factStateLabel(fact, now)}</span>
      <span className="tl-fact__time">
        {shown}
        {visible.crossesForward ? ' · 跨到次日' : ''}
        {visible.crossesBackward ? ' · 从前一天延续' : ''}
      </span>
      <span className="tl-fact__kind">{factOriginLabel(fact.origin)}</span>
      {realRange && (visible.crossesForward || visible.crossesBackward) ? (
        <span className="tl-fact__real">真实起止 {realRange}</span>
      ) : null}
      {live && fact.scene_valid_until ? (
        <span className="tl-fact__scene">情景有效至 {formatInZone(fact.scene_valid_until, timeZone)}</span>
      ) : null}
    </li>
  );
}

function SegmentFacts({
  records,
  now,
  timeZone,
  timeline,
}: {
  records: readonly DayRecord[];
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
          record={record}
          now={now}
          timeZone={timeZone}
          timeline={timeline}
          testIdPrefix="tl-fact"
        />
      ))}
    </ul>
  );
}

interface SegmentRowProps {
  node: SegmentNode;
  depth: number;
  bySegment: ReadonlyMap<string, DayRecord[]>;
  now: Date;
  timeZone: string;
  timeline: DisplayWindow;
  collapsed: ReadonlySet<string>;
  onToggle: (segmentId: string) => void;
}

function SegmentRow({ node, depth, bySegment, now, timeZone, timeline, collapsed, onToggle }: SegmentRowProps) {
  const segment = node.segment;
  const phase = segmentPhase(segment, now);
  const ownFacts = bySegment.get(segment.segment_id) ?? [];
  const hasChildren = node.children.length > 0;
  const isCollapsed = collapsed.has(segment.segment_id);
  const tag = commitmentTag(segment);
  const layer = LAYER_LABEL[segment.layer] ?? segment.layer;

  return (
    <li
      className={`tl-item tl-item--${phase}`}
      data-testid={`tl-seg-${segment.segment_id}`}
      data-phase={phase}
      data-layer={segment.layer}
      data-status={segment.status}
    >
      <div className="tl-item__time" aria-hidden="true">
        <span>{formatInZone(segment.display_start_at, timeZone)}</span>
        <span className="tl-item__time-end">{formatInZone(segment.display_end_at, timeZone)}</span>
      </div>

      <div
        className={`tl-seg tl-seg--plan tl-seg--layer-${segment.layer} tl-seg--${phase}`}
        style={{ minHeight: `${segmentHeightPx(segment)}px` }}
        title={`${segment.title}｜真实起止 ${formatDayTimeInZone(segment.start_at, timeZone)}–${formatDayTimeInZone(segment.end_at, timeZone)}（${timeZone}）｜计划日 ${segment.plan_day}`}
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
              data-testid={`tl-toggle-${segment.segment_id}`}
              onClick={() => onToggle(segment.segment_id)}
            >
              <ChevronIcon size={13} />
              <span>{isCollapsed ? '展开' : '收起'}</span>
            </button>
          ) : null}
          <span className="tl-seg__title">{segment.title}</span>
          {tag ? <span className="tl-seg__tag">{tag}</span> : null}
          {phase === 'now' ? <span className="tl-seg__now">此刻</span> : null}
        </div>
        <div className="tl-seg__meta">
          <span>{layer}</span>
          <span>{sourceLabel(segment.source)}</span>
          <span className="tl-seg__range">
            {formatRangeInZone(segment.display_start_at, segment.display_end_at, timeZone)}
          </span>
        </div>
        <SegmentFacts records={ownFacts} now={now} timeZone={timeZone} timeline={timeline} />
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
              node={child}
              depth={depth + 1}
              bySegment={bySegment}
              now={now}
              timeZone={timeZone}
              timeline={timeline}
              collapsed={collapsed}
              onToggle={onToggle}
            />
          ))}
        </ol>
      ) : null}
    </li>
  );
}

export interface TimelineTrackProps {
  segments: readonly LifeTimelineSegment[];
  bySegment: ReadonlyMap<string, DayRecord[]>;
  timeZone: string;
  timeline: DisplayWindow;
  now: Date;
  defaultCollapsed?: readonly string[];
}

export function TimelineTrack({
  segments,
  bySegment,
  timeZone,
  timeline,
  now,
  defaultCollapsed = [],
}: TimelineTrackProps) {
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(
    () => new Set(defaultCollapsed),
  );
  const tree = useMemo(() => buildSegmentTree(segments), [segments]);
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
          node={node}
          depth={0}
          bySegment={bySegment}
          now={now}
          timeZone={timeZone}
          timeline={timeline}
          collapsed={collapsed}
          onToggle={toggle}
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
  const hidden = hiddenSummary(timeline);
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
          <span className="tl-heading__count">{timeline.segments.length} 个可见时段</span>
        ) : null}
      </div>
      {gap ? (
        <p className="tl-days__note" data-testid="tl-tz-note">
          {gap}
        </p>
      ) : null}

      <p className="tl-state" data-testid="tl-state" data-state={timeline.state}>
        <strong>{copy.label}</strong>
        <span className="tl-state__hint">{copy.hint}</span>
        {onRetry && timeline.state === 'unavailable' ? (
          <button type="button" className="button button--small" onClick={onRetry}>
            <RefreshIcon /> 重试
          </button>
        ) : null}
      </p>
      {explanation ? (
        <p className="tl-reason" data-testid="tl-reason">{explanation}</p>
      ) : null}
      <p className="tl-last-model" data-testid="tl-last-model">
        最近一次模型生成成功：{lastModelOutline || '未知'}
      </p>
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
          {timeline.note && timeline.note !== copy.hint ? (
            <p className="tl-note">{timeline.note}</p>
          ) : null}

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
                {timeline.plan_state ? ` · 库里状态 ${timeline.plan_state}` : ''}
                {timeline.superseded_segment_count > 0
                  ? ` · 有 ${timeline.superseded_segment_count} 段被新版替代`
                  : ''}
              </dd>
            </div>
          </dl>
        </div>
      </details>

      {hidden ? (
        <p className="tl-private" data-testid="tl-private">
          {hidden}
        </p>
      ) : null}
    </header>
  );
}

function UnplannedPeriods({ timeline }: { timeline: LifeTimelineOut }) {
  const unplanned = timeline.unplanned;
  if (!unplanned) {
    return (
      <section className="tl-unplanned" data-testid="tl-unplanned">
        <h4>未安排的时段</h4>
        <p>未知，当前信息不足以判断。</p>
      </section>
    );
  }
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
  hiddenCount,
  timeZone,
}: {
  checks: readonly LifeTimelineFact[];
  hiddenCount: number;
  timeZone: string;
}) {
  if (checks.length === 0 && hiddenCount === 0) return null;
  const empty = checks.length === 0;
  return (
    <details className="tl-checks" data-testid="tl-checks" data-count={checks.length}>
      <summary>
        <span className="tl-checks__title">时间检查</span>
        {empty ? null : <span className="tl-checks__count">{checks.length}</span>}
        <span className="tl-checks__hint">
          {empty ? '还没有仅到时的检查。' : '只证明时间到了，不代表她做过'}
        </span>
      </summary>
      {hiddenCount > 0 ? (
        <p className="tl-checks__hidden">
          另有 {hiddenCount} 条活动因受众裁决被隐藏——不是没有发生。
        </p>
      ) : null}
      {empty ? null : (
        <ul className="tl-checks__list">
          {checks.map((fact) => (
            <li
              key={fact.activity_id}
              className="tl-check"
              data-testid={`tl-check-${fact.activity_id}`}
              data-evidence={fact.evidence_kind}
            >
              <span className="tl-check__time">
                {formatRangeInZone(fact.started_at, fact.ended_at, timeZone) || '时间未知'}
              </span>
              <span className="tl-check__origin">{factOriginLabel(fact.origin)}</span>
              <span className="tl-check__label">{activityName(fact.kind)}</span>
            </li>
          ))}
        </ul>
      )}
    </details>
  );
}

export function IntentSection({
  intents,
  horizonUnplanned,
  hiddenCount,
}: {
  intents: readonly DayIntentSummary[];
  horizonUnplanned: boolean;
  hiddenCount: number;
}) {
  return (
    <section className="tl-intents" aria-label="未来 7 天的意向" data-testid="tl-intents">
      <h3 className="tl-intents__title">未来 7 天</h3>
      {horizonUnplanned ? (
        <p className="tl-intents__horizon" data-testid="tl-horizon">
          未来日还未生成大纲／这些只是意向：不是 D+1…D+7 的日程，也没有约定任何具体时段。
        </p>
      ) : null}
      {intents.length === 0 ? (
        <p className="tl-intents__empty">
          {hiddenCount > 0
            ? `有 ${hiddenCount} 条意向因受众裁决被隐藏——不是没有。`
            : '未来 7 天还没有有来源的意向。'}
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
        <p className="tl-dream__none">梦没有记录。</p>
      ) : null}
      {view === 'restricted' && dream ? (
        <>
          <div className="tl-dream__head">
            {dream.origin === 'simulated' ? (
              <span className="tl-dream__badge" data-testid="tl-dream-simulated">
                模拟梦景
              </span>
            ) : null}
            <span className="tl-dream__meta">记录存在（状态 {dream.status}）</span>
          </div>
          <p className="tl-dream__restricted" data-testid="tl-dream-restricted">
            梦是角色私有内容，你看不到正文。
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
            <span className="tl-dream__meta">状态 {dream.status}</span>
          </div>
          {dream.status === 'no_dream' ? (
            <p className="tl-dream__none">这一晚的报告写着：没有梦。</p>
          ) : null}
          {dream.title ? <p className="tl-dream__heading">{dream.title}</p> : null}
          {dream.narrative ? (
            <p className="tl-dream__text">{dream.narrative}</p>
          ) : dream.status !== 'no_dream' ? (
            <p className="tl-dream__none">正文是空的——记录有过，但没留下内容。</p>
          ) : null}
        </>
      ) : null}
    </section>
  );
}

export interface LifeTimelineProps {
  timeline: LifeTimelineOut;
  now?: Date;
  defaultCollapsed?: readonly string[];
  onRetry?: () => void;
}

export function LifeTimeline({ timeline, now, defaultCollapsed, onRetry }: LifeTimelineProps) {
  const at = now ?? new Date();
  const timeZone = timeline.display_timezone;
  const merged = mergeDayTimeline(timeline);
  return (
    <section className="tl" data-testid="life-timeline" data-state={timeline.state}>
      <TimelineHeader timeline={timeline} onRetry={onRetry} />
      {timeline.state === 'unavailable' ? (
        <p className="tl-unavailable" data-testid="tl-unavailable">
          这一次读取出错，时间轴内容拿不到。这不代表她今天没有安排——请稍后重试。
        </p>
      ) : (
        <>
          <div className="tl-plans">
            <h3 className="tl-plans__title">今日计划</h3>
            <p className="tl-plans__hint">时段表示预计安排；挨着的活动只是按时间排在一起，不代表计划被执行。</p>
            {timeline.segments.length === 0 ? (
              <p className="tl-plans__empty">{segmentEmptyText(timeline)}</p>
            ) : (
              <TimelineTrack
                segments={timeline.segments}
                bySegment={merged.bySegment}
                timeZone={timeZone}
                timeline={timeline}
                now={at}
                defaultCollapsed={defaultCollapsed ?? []}
              />
            )}
            {merged.loose.length > 0 ? (
              <section className="tl-loose" data-testid="tl-loose">
                <h4 className="tl-loose__title">不属于任何时段</h4>
                <ul className="tl-loose__list">
                  {merged.loose.map((record) => (
                    <RecordRow
                      key={record.fact.activity_id}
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
          <TimelineChecks
            checks={merged.checks}
            hiddenCount={timeline.hidden_fact_count}
            timeZone={timeZone}
          />
          <IntentSection
            intents={timeline.intents}
            horizonUnplanned={timeline.horizon_unplanned}
            hiddenCount={timeline.hidden_intent_count}
          />
          <DreamCardView dream={timeline.dream} />
        </>
      )}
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
}

export function GenerateScheduleButton({
  planDay,
  action,
  busy,
  status,
  statusTone,
  onGenerate,
  forcePrompt,
}: GenerateScheduleButtonProps) {
  const [confirming, setConfirming] = useState(false);

  useEffect(() => {
    if (busy) setConfirming(false);
  }, [busy]);

  const needsConfirm = action === 'regenerate' && !busy;

  return (
    <div className="tl-gen" data-testid="tl-generate">
      <div className="tl-gen__row">
        <button
          type="button"
          className="button button--small tl-gen__button"
          data-testid="tl-generate-button"
          data-action={action}
          data-target-day={planDay}
          disabled={busy}
          aria-busy={busy}
          onClick={() => {
            if (needsConfirm) {
              setConfirming(true);
              return;
            }
            onGenerate();
          }}
        >
          {busy ? <span className="spinner" aria-hidden="true" /> : <RefreshIcon />}
          {outlineButtonLabel(action, busy)}
        </button>
        <span className="tl-gen__day" data-testid="tl-generate-day">
          {action === 'regenerate' ? '按现在的情况重排' : '目标日（她的计划日）'}：
          <strong>{planDay}</strong>
        </span>
      </div>

      {confirming && !busy ? (
        <div className="tl-gen__confirm" data-testid="tl-generate-confirm" role="group" aria-label="确认重新生成">
          <p className="tl-gen__confirm-text">{forcePrompt}</p>
          <div className="tl-gen__confirm-actions">
            <button
              type="button"
              className="button button--small"
              data-testid="tl-generate-cancel"
              onClick={() => setConfirming(false)}
            >
              取消
            </button>
            <button
              type="button"
              className="button button--small button--primary"
              data-testid="tl-generate-confirm-ok"
              onClick={() => {
                setConfirming(false);
                onGenerate();
              }}
            >
              确认重新生成
            </button>
          </div>
        </div>
      ) : null}

      {status ? (
        <p
          className={`tl-gen__status tl-gen__status--${statusTone}`}
          data-testid="tl-generate-status"
          data-tone={statusTone}
          role="status"
          aria-live="polite"
        >
          {status}
        </p>
      ) : null}
    </div>
  );
}

export interface TimelinePanelApi extends OutlineJobApi {
  lifeTimeline(): Promise<LifeTimelineOut>;
}

export interface LifeTimelinePanelProps {
  title?: string;
  client?: TimelinePanelApi;
  timeline?: LifeTimelineOut | null;
  onTimelineChange?: (timeline: LifeTimelineOut) => void;
  pollMs?: number;
  maxMs?: number;
  sleep?: (ms: number) => Promise<void>;
  makeRequestId?: () => string;
}

export function LifeTimelinePanel({
  title = '今天的时间轴',
  client = api,
  timeline: initialTimeline = null,
  onTimelineChange,
  pollMs,
  maxMs,
  sleep,
  makeRequestId,
}: LifeTimelinePanelProps) {
  const [timeline, setTimeline] = useState<LifeTimelineOut | null>(initialTimeline);
  const [loading, setLoading] = useState(initialTimeline === null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [view, setView] = useState<OutlineJobView>(OUTLINE_IDLE_VIEW);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const next = await client.lifeTimeline();
      setTimeline(next);
      onTimelineChange?.(next);
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setLoading(false);
    }
  }, [client, onTimelineChange]);

  useEffect(() => {
    if (initialTimeline === null) void load();
  }, [initialTimeline, load]);

  useEffect(() => {
    if (initialTimeline !== null) {
      setTimeline(initialTimeline);
      setLoading(false);
    }
  }, [initialTimeline]);

  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const loadRef = useRef(load);
  loadRef.current = load;

  const scheduler = useMemo(
    () =>
      createOutlineScheduler({
        api: client,
        onChange: (next) => {
          if (mounted.current) setView(next);
        },
        onSettled: () => {
          if (mounted.current) void loadRef.current();
        },
        ...(pollMs === undefined ? {} : { pollMs }),
        ...(maxMs === undefined ? {} : { maxMs }),
        ...(sleep === undefined ? {} : { sleep }),
        ...(makeRequestId === undefined ? {} : { makeRequestId }),
      }),
    [client, pollMs, maxMs, sleep, makeRequestId],
  );

  const action = scheduleActionFor(timeline?.plan_state, timeline?.state);
  const idleHint =
    action === 'none'
      ? '这一次读不到时间轴，暂时不能生成；读取成功后再试。'
      : outlineIdleHint(action);
  const busy = timeline !== null && (view.phase === 'submitting' || view.phase === 'polling');

  const start = (force: boolean) => {
    if (!timeline) return;
    setView({ phase: 'submitting', note: OUTLINE_SUBMITTING_NOTE, jobId: null });
    void scheduler.submit(timeline.plan_day, force);
  };

  const status = view.phase === 'idle' ? idleHint : view.note;
  const statusTone: 'info' | 'error' =
    view.phase === 'error' || view.phase === 'failed' || view.phase === 'timeout'
      ? 'error'
      : 'info';

  return (
    <div className="tl-panel" data-testid="life-timeline-panel">
      <h2 className="life-section tl-panel__title">{title}</h2>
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

      {timeline && action !== 'none' ? (
        <GenerateScheduleButton
          planDay={timeline.plan_day}
          action={action}
          busy={busy}
          status={status}
          statusTone={statusTone}
          forcePrompt={OUTLINE_FORCE_PROMPT}
          onGenerate={() => start(action === 'regenerate')}
        />
      ) : null}

      {timeline ? (
        <LifeTimeline timeline={timeline} onRetry={() => void load()} />
      ) : null}
    </div>
  );
}
