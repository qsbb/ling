import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../api';
import type {
  ActivityResponse,
  LifeTimelineOut,
  ProactiveOpportunity,
  ProactiveResponse,
  RelationshipPreferences,
} from '../types';
import { explainError, type ExplainedError } from '../errors';
import { formatSessionTime } from '../format';
import { navigate, useLocationHref } from '../route';
import { worldTabFromHref, worldTabHref, type WorldTab } from '../tabs';
import { KnowledgeWorkspace } from './KnowledgeWorkspace';
import { WorldExtrasPanel } from './WorldExtrasPanel';
import { LifePage } from './LifePage';
import { LifeTimelinePanel } from './LifeTimeline';
import type { CalendarDay } from '../life/calendarModel';
import { scheduleOutcomeLabel, simulatedName } from '../life/timelineModel';
import { useTimelineRead } from '../life/useTimelineClock';
import { LifeCalendarDisclosure } from './LifeCalendar';
import { activityKind, LifeDay } from './LifeDay';
import { AlertIcon, RefreshIcon } from './Icons';
import { PageTabPanel, PageTabs, SectionHeader, type PageTabSpec } from './PageTabs';
import { ProactiveDraft, reconsiderTime } from './ProactiveDraft';
import {
  classifyProactiveOutcome,
  ProactiveHistory,
  proactiveOutcomeText,
  proactiveSourceLabel,
} from './ProactiveHistory';
import { ContinuityControls } from './ContinuityControls';
import { ActivitySchedule } from './ActivitySchedule';
import { VideoActivityLinks } from './VideoActivityLinks';
import '../life-day.css';
import { BodyPanel, useBody } from './BodyPanel';
import { WorkDisclosure } from './WorkPanel';
import { GoalDirections } from './GoalDirections';

export const WORLD_TABS: readonly PageTabSpec<WorldTab>[] = [
  { key: 'now', label: '此刻与日程', testid: 'world-tab-now' },
  { key: 'lorebook', label: '世界书', testid: 'world-tab-lorebook' },
  { key: 'diary', label: '日记与创作', testid: 'world-tab-diary' },
  { key: 'rhythm', label: '生活节奏', testid: 'world-tab-rhythm' },
];

const ACTIVITY_STATES: Record<string, string> = {
  proposed: '待开始',
  running: '在做',
  paused: '暂停',
  completed: '已结束',
  failed: '未完成',
  cancelled: '已取消',
};

function ProactivePendingList({
  items,
  recent,
  cancelling,
  onCancel,
}: {
  items: readonly ProactiveOpportunity[];
  recent?: ProactiveResponse['recent'];
  cancelling?: string | null;
  onCancel?: (opportunityId: string) => void;
}) {
  return (
    <ul className="life-list">
      {items.map((item) => {
        const canCancel =
          Boolean(onCancel) &&
          Boolean(recent?.some((record) => record.opportunity_id === item.opportunity_id && record.activity_id));
        return (
          <li key={item.opportunity_id} className="life-list__row">
            <span className="life-list__main"><ProactiveDraft item={item} /></span>
            <span className="life-list__meta">
              {item.reason ? <>{item.reason}<br /></> : null}
              {item.kind === 'reach_out' ? '私聊联系' : item.kind} · 有效期至 {formatSessionTime(item.expires_at)}
              {canCancel && onCancel ? (
                <button
                  type="button"
                  className="button button--small"
                  disabled={cancelling !== null}
                  onClick={() => onCancel(item.opportunity_id)}
                >
                  撤销分享
                </button>
              ) : null}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

function LifeRecords({
  activity,
  proactive,
  preferences,
  prefsError,
  readError,
  syncVersion,
  onDirectionChanged,
  onSyncProactive,
}: {
  activity: ActivityResponse | null;
  proactive: ProactiveResponse | null;
  preferences: RelationshipPreferences | null;
  prefsError: string;
  readError: string;
  syncVersion: number;
  onDirectionChanged?: () => void;
  onSyncProactive: () => Promise<void>;
}) {
  const [error, setError] = useState<ExplainedError | null>(null);
  const [cancelling, setCancelling] = useState<string | null>(null);

  const handleChanged = useCallback(async () => {
    setError(null);
    await onSyncProactive();
  }, [onSyncProactive]);

  const handleCancelShare = async (opportunityId: string) => {
    setCancelling(opportunityId);
    setError(null);
    try {
      await api.cancelProactiveShare(opportunityId);
      await handleChanged();
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setCancelling(null);
    }
  };

  const history = activity?.history ?? [];
  const now = new Date();

  return (
    <div className="life-full-schedule__body life-records">
      {error ? (
        <div className="banner banner--error" role="alert">
          <span>{error.reason}</span>
          <button type="button" className="button button--small" onClick={() => void handleChanged()}>
            重试
          </button>
        </div>
      ) : null}
      {onDirectionChanged && <GoalDirections syncVersion={syncVersion} onSaved={onDirectionChanged} />}

      <h2 className="life-section">活动记录</h2>
      {history.length > 0 ? (
        <ul className="life-list">
          {history.map((item) => (
            <li key={item.activity_id} className="life-list__row">
              <span className="life-list__main">
                {simulatedName(item) ?? activityKind(item.kind)}{item.note ? ` · ${item.note}` : ''}
              </span>
              <span className="life-list__meta">
                {scheduleOutcomeLabel(item, now) ?? ACTIVITY_STATES[item.state] ?? item.state}
                {item.origin === 'simulated' && (!item.schedule_outcome || item.schedule_outcome === 'simulating') ? ' · 模拟' : ''}
                {item.started_at ? ` · ${formatSessionTime(item.started_at)}` : ''}
              </span>
              {activity?.can_manage && item.kind === 'independent' ? (
                <ActivitySchedule item={item} refresh={handleChanged} />
              ) : null}
              {activity?.can_manage && <VideoActivityLinks area="records" item={item} />}
            </li>
          ))}
        </ul>
      ) : (
        <p className="page__hint">{activity ? '还没有活动记录。' : '暂时读不到活动记录。'}</p>
      )}

      <h2 className="life-section" id="life-contact-records" tabIndex={-1}>主动联系</h2>
      <ContinuityControls data={preferences} loadError={prefsError} onChanged={handleChanged} />
      {proactive ? (
        <>
          {!proactive.gate && proactive.gate_reasons.length > 0 ? (
            <p className="page__hint">{proactive.gate_reasons.join('；')}</p>
          ) : null}
          {proactive.pending.length ? (
            <>
              {proactive.delivery_enabled === false ? (
                <p className="page__hint">{proactive.note || '主动发送关闭，以下内容仅供查看。'}</p>
              ) : null}
              <ProactivePendingList
                items={proactive.pending}
                recent={proactive.recent}
                cancelling={cancelling}
                onCancel={(id) => void handleCancelShare(id)}
              />
            </>
          ) : (
            <p className="page__hint">目前没有可以预览的主动联系。</p>
          )}
          <ProactiveHistory records={proactive.recent ?? []} defaultOpen />
        </>
      ) : readError ? (
        <p className="life-controls__error" role="alert">
          {readError} <button type="button" className="button button--small" onClick={() => void handleChanged()}>重试</button>
        </p>
      ) : <p className="page__hint">正在核对联系记录…</p>}
    </div>
  );
}

function ProactiveSummarySection({
  proactiveSummary,
  sharePrefs,
  pauseBusy,
  pauseError,
  onTogglePause,
  onOpenRecords,
}: {
  proactiveSummary: ProactiveResponse | null;
  sharePrefs: RelationshipPreferences | null;
  pauseBusy: boolean;
  pauseError: string | null;
  onTogglePause: () => void;
  onOpenRecords: () => void;
}) {
  const pendingItems = proactiveSummary?.pending ?? [];
  const pendingIds = new Set(pendingItems.map(item => item.opportunity_id));
  const recentRecords = (proactiveSummary?.recent ?? []).filter(record =>
    record.state !== 'candidate' || record.receipt || record.web_saved || !pendingIds.has(record.opportunity_id),
  );
  const sharePause = sharePrefs?.share_pause ?? proactiveSummary?.share_pause;
  if (!sharePause && pendingItems.length === 0 && recentRecords.length === 0) {
    return null;
  }

  const paused = sharePause?.paused;
  const shareTone = paused === undefined ? 'other' : paused ? 'uncertain' : 'delivered';
  const shareStatus =
    paused === undefined ? '分享状态暂不可用' : paused ? '主动分享已暂停' : '主动分享未暂停';

  return (
    <section className="life-proactive-card" aria-label="主动分享状态" data-testid="life-proactive-summary">
      <div className="life-proactive-card__head">
        <div className="life-proactive-card__title-group">
          <h2>主动分享与动态</h2>
          <span
            className={`proactive-badge proactive-badge--${shareTone}`}
            data-testid="life-share-status"
          >
            {shareStatus}
          </span>
        </div>
        {sharePrefs ? (
          <button
            type="button"
            className={`button button--small${paused ? ' button--primary' : ''}`}
            data-testid="life-share-toggle"
            disabled={pauseBusy}
            onClick={onTogglePause}
          >
            {pauseBusy ? '更新中…' : paused ? '恢复主动分享' : '暂停主动分享'}
          </button>
        ) : null}
      </div>
      <p className="life-proactive-card__rule">
        {paused && sharePause?.until ? `已暂停至 ${formatSessionTime(sharePause.until)}。` : ''}
        暂停分享不影响定时提醒。
      </p>
      {pauseError ? <p className="life-controls__error" role="alert">{pauseError}</p> : null}
      {proactiveSummary && !proactiveSummary.gate && proactiveSummary.gate_reasons.length > 0 ? (
        <p className="life-proactive-card__gate">发送限制 · {proactiveSummary.gate_reasons.join('；')}</p>
      ) : null}
      {pendingItems.length > 0 ? (
        <div className="life-proactive-card__block">
          <h3>待处理（{pendingItems.length}）</h3>
          <ul className="life-proactive-preview">
            {pendingItems.slice(0, 2).map((item) => (
              <li key={item.opportunity_id} className="life-proactive-preview__item" data-outcome="pending">
                <div className="life-proactive-preview__top">
                  <span className="proactive-badge proactive-badge--pending">
                    {reconsiderTime(item) ? '稍后再想' : '待处理'}
                  </span>
                  {item.reason ? <span className="life-proactive-preview__reason">{item.reason}</span> : null}
                  <time dateTime={item.expires_at}>有效期至 {formatSessionTime(item.expires_at)}</time>
                </div>
                <div className="life-proactive-preview__draft">
                  <ProactiveDraft item={item} />
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {recentRecords.length > 0 ? (
        <div className="life-proactive-card__block">
          <h3>最近的联系记录</h3>
          <ul className="life-proactive-preview" data-testid="life-delivery-outcomes">
            {recentRecords.slice(0, 5).map((record) => {
              const classified = classifyProactiveOutcome(record);
              const outcome = proactiveOutcomeText(record);
              return (
                <li
                  key={record.opportunity_id}
                  className={`life-proactive-preview__item life-proactive-preview__item--${classified.tone}`}
                  data-outcome={classified.tone}
                >
                  <div className="life-proactive-preview__top">
                    <span className={`proactive-badge proactive-badge--${classified.tone}`}>
                      {classified.badge}
                    </span>
                    {outcome !== classified.badge ? <strong>{outcome}</strong> : null}
                    <time dateTime={record.created_at}>{formatSessionTime(record.created_at)}</time>
                  </div>
                  <p className="life-proactive-preview__meta">
                    <span>{proactiveSourceLabel(record)}</span>
                    {record.reason ? <span> · {record.reason}</span> : null}
                    {record.terminal_reason ? <span> · {record.terminal_reason}</span> : null}
                  </p>
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}
      <div className="life-proactive-card__foot">
        <button
          type="button"
          className="ghost-button life-proactive-card__more"
          onClick={onOpenRecords}
        >
          管理话题边界与查看全部记录
        </button>
      </div>
    </section>
  );
}

export function LifeNowPage({ onBack, liveActivity, practiceOwner = false }: {
  onBack: () => void;
  liveActivity?: string;
  practiceOwner?: boolean;
}) {
  const href = useLocationHref();
  const tab = worldTabFromHref(href);
  const [rhythmDirty, setRhythmDirty] = useState(false);
  const [activity, setActivity] = useState<ActivityResponse | null>(null);
  const [timeline, setTimeline] = useState<LifeTimelineOut | null>(null);
  const [readStarted, setReadStarted] = useState<number>();
  const fullSchedule = useRef<HTMLDetailsElement>(null);
  const inspectSleep = useRef<(id: string) => void>(null);
  const [dayNotes, setDayNotes] = useState<CalendarDay>();
  const [calendarTarget, setCalendarTarget] = useState<{day: string}>();
  const inspectCalendar = practiceOwner && timeline ? () => setCalendarTarget({day: timeline.display_date}) : undefined;
  const [inspected, setInspected] = useState<{ segmentId: string }>();
  const [proactiveSummary, setProactiveSummary] = useState<ProactiveResponse | null>(null);
  const [sharePrefs, setSharePrefs] = useState<RelationshipPreferences | null>(null);
  const [prefsError, setPrefsError] = useState('');
  const [contactError, setContactError] = useState('');
  const latestContactRead = useRef(0);
  const [pauseBusy, setPauseBusy] = useState(false);
  const [pauseError, setPauseError] = useState<string | null>(null);
  const [syncVersion, setSyncVersion] = useState(0);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [timelineFailed, setTimelineFailed] = useState(false);
  const [checkingBody, setCheckingBody] = useState(false);
  const [showRecords, setShowRecords] = useState(() =>
    typeof window !== 'undefined' && window.history.state?.videoArea === 'records');
  const body = useBody(practiceOwner && tab === 'now');
  const bodyGeneration = body.view?.generation;
  const timelineGeneration = timeline?.body_generation;
  const comparable = bodyGeneration != null && timelineGeneration != null;
  const olderBody = comparable && bodyGeneration < timelineGeneration;
  const olderTimeline = comparable && bodyGeneration > timelineGeneration;
  const recordsHidden = checkingBody || timelineFailed || olderTimeline;

  const latestLifeRead = useRef(0);
  const retryLife = useRef(false);
  const failTimeline = useCallback((cause: unknown) => {
    retryLife.current = true;
    if (cause instanceof ApiError && [401, 403].includes(cause.status)) setTimeline(null);
    setCheckingBody(false);
    setTimelineFailed(true);
    setError(explainError(cause));
  }, []);
  const acceptTimeline = useCallback((next: LifeTimelineOut, started = Date.now()) => {
    ++latestLifeRead.current;
    if (next.state === 'unavailable') {
      // 服务端仍会给出日期。此时没有可用的新版本，收起旧结果，保留打开的编辑器。
      failTimeline({code:'unavailable', message:'暂时无法读取日程', retriable:true});
      return;
    }
    retryLife.current = false;
    setReadStarted(started);
    setTimeline(next);
    setCheckingBody(false);
    setTimelineFailed(false);
    setError(null);
  }, [failTimeline]);
  const readLife = useCallback(async () => {
    const request = ++latestLifeRead.current;
    retryLife.current = false;
    const started = Date.now();
    const [activityResult, timelineResult] = await Promise.allSettled([api.activity(), api.lifeTimeline()]);
    if (request !== latestLifeRead.current) return;
    setActivity(activityResult.status === 'fulfilled' ? activityResult.value : null);
    if (timelineResult.status === 'fulfilled') {
      acceptTimeline(timelineResult.value, started);
      return;
    }
    failTimeline(timelineResult.reason);
  }, [acceptTimeline, failTimeline]);
  const checkBoundary = useCallback(() => {
    // 进入新的一天后，等待当日快照期间不能继续用「今天」展示昨天。
    if (timeline && Date.parse(timeline.display_window_end_at) <= Date.now()) {
      setTimeline(null);
      setActivity(null);
      setDayNotes(undefined);
    }
    void readLife();
  }, [readLife, timeline]);
  useTimelineRead(tab === 'now' && !recordsHidden ? timeline : null, checkBoundary, readStarted);

  // 撤回任一身体动作都可能撤销活动依据。读回之前不再沿用旧记录。
  // 写请求丢失回执时也需重读，避免把网络错误理解成动作没有发生。
  const bodyVersion = body.view
    ? [body.view.generation, body.view.mode, ...body.view.events.map(e => e.id)].join('|')
    : body.error ? 'unavailable' : null;
  // 两个请求可能跨过另一端的唤醒或撤回。按版本核对较早的一份，不按响应顺序猜。
  const refreshBody = body.update;
  useEffect(() => {
    if (olderBody) void refreshBody();
  }, [olderBody, refreshBody, timelineGeneration, bodyGeneration]);
  const lastBody = useRef<{version: string; generation?: number} | null>(null);
  useEffect(() => {
    if (tab !== 'now' || !practiceOwner || !bodyVersion) return;
    const previous = lastBody.current;
    lastBody.current = {version:bodyVersion, generation:bodyGeneration};
    if (olderBody) return;
    const caughtUp = comparable && timelineGeneration === bodyGeneration && previous?.generation !== bodyGeneration;
    const changed = previous !== null && previous.version !== bodyVersion && !caughtUp;
    if (changed || olderTimeline) {
      setActivity(null);
      setCheckingBody(true);
    }
    if (changed || olderTimeline || retryLife.current) void readLife();
  }, [body.view, bodyVersion, bodyGeneration, timelineGeneration, comparable, olderBody, olderTimeline,
    practiceOwner, readLife, tab]);

  const openTab = (next: WorldTab) => {
    navigate(worldTabHref(next, href));
  };

  const openContacts = () => {
    setShowRecords(true);
    requestAnimationFrame(() => {
      const heading = document.getElementById('life-contact-records');
      heading?.scrollIntoView({ block: 'center' });
      heading?.focus({ preventScroll: true });
    });
  };

  const loadProactiveSummary = useCallback(async () => {
    const request = ++latestContactRead.current;
    const [proactiveResult, prefsResult] = await Promise.allSettled([
      api.proactive(),
      api.relationshipPreferences(),
    ]);
    if (latestContactRead.current !== request || document.visibilityState === 'hidden') return;
    setProactiveSummary(proactiveResult.status === 'fulfilled' ? proactiveResult.value : null);
    setContactError(proactiveResult.status === 'rejected' ? explainError(proactiveResult.reason).reason : '');
    setSharePrefs(prefsResult.status === 'fulfilled' ? prefsResult.value : null);
    setPrefsError(prefsResult.status === 'rejected' ? explainError(prefsResult.reason).reason : '');
  }, []);

  const load = useCallback(async () => {
    await Promise.all([readLife(), loadProactiveSummary()]);
  }, [readLife, loadProactiveSummary]);

  useEffect(() => {
    if (tab !== 'now') {
      // 离开时清除旧安排。保留身体版本供返回时核对期间结算的变动。
      retryLife.current = false;
      setActivity(null);
      setTimeline(null);
      setDayNotes(undefined);
      setError(null);
      setCheckingBody(false);
      setTimelineFailed(false);
      return;
    }
    let disposed = false;
    queueMicrotask(() => { if (!disposed) void load(); });
    const clearPreviews = () => {
      ++latestContactRead.current;
      setProactiveSummary(null);
    };
    const visibilityChanged = () => {
      if (document.visibilityState === 'hidden') clearPreviews();
      else void load();
    };
    document.addEventListener('visibilitychange', visibilityChanged);
    return () => {
      disposed = true;
      ++latestLifeRead.current;
      document.removeEventListener('visibilitychange', visibilityChanged);
      clearPreviews();
    };
  }, [load, tab]);

  useEffect(() => {
    if (tab !== 'now' || !proactiveSummary?.pending.length) return;
    // Only pending contacts need the same periodic check as the dashboard.
    // Check sooner at a known deadline. The server decides what has changed.
    const now = Date.now();
    let delay = 60_000;
    for (const item of proactiveSummary.pending) {
      for (const time of [item.expires_at, item.reconsider_at]) {
        const remaining = time ? Date.parse(time) - now : 0;
        if (remaining > 0) delay = Math.min(delay, remaining);
      }
    }
    const timer = window.setTimeout(() => {
      if (document.visibilityState === 'visible') void loadProactiveSummary();
    }, delay);
    return () => window.clearTimeout(timer);
  }, [loadProactiveSummary, proactiveSummary, tab]);

  const toggleSharePause = async () => {
    if (!sharePrefs || pauseBusy) return;
    setPauseBusy(true);
    setPauseError(null);
    try {
      await api.setSharePause(!sharePrefs.share_pause.paused);
      await loadProactiveSummary();
      setSyncVersion((v) => v + 1);
    } catch (cause) {
      setPauseError(explainError(cause).reason);
    } finally {
      setPauseBusy(false);
    }
  };

  return (
    <section className="page life-page">
      <SectionHeader title="世界" onBack={onBack}>
        <PageTabs label="世界分区" current={tab} onSelect={openTab}
          tabs={WORLD_TABS.map(item => ({ ...item, pending: item.key === 'rhythm' && rhythmDirty }))} />
      </SectionHeader>

      <PageTabPanel tab="now" current={tab}>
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

        <LifeDay
          owner={practiceOwner}
          timeline={recordsHidden ? null : timeline}
          timelineFailed={timelineFailed}
          onScheduleChange={acceptTimeline}
          onCalendar={inspectCalendar}
          calendar={practiceOwner && dayNotes?.day === timeline?.display_date ? dayNotes : undefined}
          onInspect={segmentId => {
            if (fullSchedule.current) fullSchedule.current.open = true;
            setInspected({segmentId});
          }}
          rest={olderBody ? null : body.view}
          onInspectSleep={id => inspectSleep.current?.(id)}
          fallbackCurrent={activity?.current ?? null}
          fallbackValidUntil={timeline?.facts.find(f => f.activity_id === activity?.current?.activity_id)?.scene_valid_until}
        />

        {liveActivity ? (
          <button
            type="button"
            className="button button--small"
            data-testid="life-live"
            onClick={() => navigate('/live')}
          >
            {liveActivity} <span aria-hidden="true">›</span>
          </button>
        ) : null}

        <ProactiveSummarySection
          proactiveSummary={proactiveSummary}
          sharePrefs={sharePrefs}
          pauseBusy={pauseBusy}
          pauseError={pauseError}
          onTogglePause={() => void toggleSharePause()}
          onOpenRecords={openContacts}
        />

        {timeline ? (
          <details ref={fullSchedule} className="life-full-schedule" data-testid="life-full-schedule">
            <summary>看看完整安排</summary>
            <div className="life-full-schedule__body">
              <LifeTimelinePanel embedded ownerControls={practiceOwner ? 'full' : undefined}
                inspected={inspected} onCalendar={inspectCalendar} title="今天的安排"
                timeline={timeline} onTimelineChange={acceptTimeline} recordsHidden={recordsHidden} />
            </div>
          </details>
        ) : null}
        {practiceOwner && <BodyPanel {...body} sleepRef={inspectSleep} view={olderBody ? null : body.view} />}
        {practiceOwner && <LifeCalendarDisclosure today={timeline} target={calendarTarget} onNotes={setDayNotes}
          bodyVersion={bodyVersion}
          onRefreshToday={readLife}
          onOpenToday={() => {
            const panel = fullSchedule.current;
            if (!panel) return;
            panel.open = true;
            const heading = panel.querySelector('summary');
            heading?.scrollIntoView({block: 'center'});
            heading?.focus({preventScroll: true});
          }} />}
        {practiceOwner && <WorkDisclosure syncVersion={syncVersion} />}
        <details
          className="life-full-schedule life-records-disclosure"
          open={showRecords}
          onToggle={(event) => setShowRecords(event.currentTarget.open)}
        >
          <summary>更多生活记录</summary>
          {showRecords ? (
            <LifeRecords
              activity={activity}
              proactive={proactiveSummary}
              preferences={sharePrefs}
              prefsError={prefsError}
              readError={contactError}
              syncVersion={syncVersion}
              onDirectionChanged={practiceOwner ? () => setSyncVersion(v => v + 1) : undefined}
              onSyncProactive={load}
            />
          ) : null}
        </details>
      </PageTabPanel>

      <PageTabPanel tab="lorebook" current={tab}>
        <KnowledgeWorkspace />
      </PageTabPanel>

      <PageTabPanel tab="diary" current={tab}>
        <WorldExtrasPanel practiceOwner={practiceOwner} />
      </PageTabPanel>

      <PageTabPanel tab="rhythm" current={tab} keepMounted={rhythmDirty}>
        <LifePage embedded onDirtyChange={setRhythmDirty} onBack={() => openTab('now')} backLabel="返回世界" />
      </PageTabPanel>
    </section>
  );
}
