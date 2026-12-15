/**
 * 运行日志页（`/logs`）：展示 API 进程内环形缓冲的最近日志与筛选视图。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { copyPlainText } from '../clipboard';
import { api } from '../api';
import type { LogEntry } from '../types';
import {
  DEFAULT_LOG_KIND,
  DEFAULT_LOG_SETTINGS,
  KIND_LABELS,
  LOG_LIMIT,
  LOG_POLL_MS,
  LOG_SEARCH_DEBOUNCE_MS,
  describeCounts,
  describeDenials,
  describeKindFilter,
  formatEntryForCopy,
  formatLogTimestampFull,
  isDefaultLogSettings,
  isNearBottom,
  levelTone,
  lightInteractionsByTurn,
  logLineParts,
  logsErrorCopy,
  logsRequestParams,
  formatLightInteractions,
  rowLightInteractions,
  settingsDismissAction,
  shouldAutoScroll,
  startLogPolling,
  toggleLogSetting,
  type LogKindFilter,
  type LogLevelFilter,
  type LogSettingKey,
  type LogSettings,
  type LogsView,
} from '../logs/model';
import { AlertIcon, RefreshIcon, SettingsIcon } from './Icons';
import { TurnTelemetryPanel } from './TurnTelemetryPanel';
import { InboundMessageStatus } from './InboundMessageStatus';
import { GroupDecisionBadges } from './GroupDecisionBadges';
import { crossGroupCountFromLogEntry, decisionFromLogEntry } from '../groupCulture';
import '../logs.css';

export * from '../logs/model';

function eventInside(root: HTMLElement | null, target: EventTarget | null): boolean {
  if (!root || !target) return false;
  return typeof Node !== 'undefined' && target instanceof Node && root.contains(target);
}

export interface LogsHeaderProps {
  counts: string;
  kindHint: string;
  subtitle?: string;
  /** 右上角的操作（日志设置按钮 + 面板）。不传就不渲染——单独测页头时不必造控件。 */
  settings?: ReactNode;
}

/**
 * 页头：标题、渲染规则说明、当前分类说明、条数说明、右上角的设置按钮。
 *
 * 条数说明放在这里而不是工具栏或列表上方：它是"这一页能看到多少"的说明，
 * 不是一项筛选控件。放在列表正上方会横成一整条窄带（工具栏换行后尤其明显），
 * 把列表往下挤，所以它归页头。
 *
 * 布局用 `grid` 而不是沿用 `page__head` 的 flex：窄屏时 `page__head` 会转成
 * 纵向排列，设置按钮就会掉到标题下面去；这里要的是**任何宽度都在右上角**。
 */
export function LogsHeader({ counts, kindHint, settings, subtitle }: LogsHeaderProps) {
  return (
    <div className="page__head logs__head" data-testid="logs-head">
      <h1 className="page__title logs__title">日志</h1>
      <div className="logs__head-main">
        <p className="page__subtitle">
          {subtitle ?? `每次最多 ${LOG_LIMIT} 条，按时间正序排列，最新的在最下面，每 ${LOG_POLL_MS / 1000} 秒自动刷新。`}
        </p>
        <p className="logs__kind-hint" data-testid="logs-kind-hint">
          {kindHint}
        </p>
      </div>
      <p className="logs__count" data-testid="logs-count">
        {counts}
      </p>
      {settings ? (
        <div className="logs__head-actions" data-testid="logs-head-actions">
          {settings}
        </div>
      ) : null}
    </div>
  );
}

export interface LogsToolbarProps {
  kind: LogKindFilter;
  level: LogLevelFilter;
  search: string;
  paused: boolean;
  onKind: (kind: LogKindFilter) => void;
  onLevel: (level: LogLevelFilter) => void;
  onSearch: (value: string) => void;
  onTogglePause: () => void;
  onRefresh: () => void;
}

export function LogsToolbar({
  kind,
  level,
  search,
  paused,
  onKind,
  onLevel,
  onSearch,
  onTogglePause,
  onRefresh,
}: LogsToolbarProps) {
  return (
    <div className="logs__toolbar" data-testid="logs-toolbar">
      <label className="logs__control">
        <span className="logs__control-label">分类</span>
        <select
          className="logs__select"
          data-testid="logs-kind"
          value={kind}
          onChange={(event) => onKind(event.target.value as LogKindFilter)}
        >
          {(Object.keys(KIND_LABELS) as LogKindFilter[]).map((value) => (
            <option key={value} value={value}>
              {KIND_LABELS[value]}
            </option>
          ))}
        </select>
      </label>

      <label className="logs__control">
        <span className="logs__control-label">级别</span>
        <select
          className="logs__select"
          data-testid="logs-level"
          value={level}
          onChange={(event) => onLevel(event.target.value as LogLevelFilter)}
        >
          <option value="all">全部</option>
          <option value="debug">debug</option>
          <option value="info">info</option>
          <option value="warning">warning</option>
          <option value="error">error</option>
        </select>
      </label>

      <label className="logs__control logs__control--grow">
        <span className="logs__control-label">搜索</span>
        <input
          className="logs__input"
          data-testid="logs-search"
          type="search"
          value={search}
          placeholder="消息里的词（不区分大小写）"
          onChange={(event) => onSearch(event.target.value)}
        />
      </label>

      <button
        type="button"
        className={`button button--small${paused ? '' : ' button--ghost'}`}
        data-testid="logs-pause"
        aria-pressed={paused}
        onClick={onTogglePause}
      >
        {paused ? '继续' : '暂停'}
      </button>

      <button
        type="button"
        className="button button--small button--ghost"
        data-testid="logs-refresh"
        onClick={onRefresh}
      >
        <RefreshIcon /> 刷新
      </button>
    </div>
  );
}

export interface LogsSettingsProps {
  open: boolean;
  settings: LogSettings;
  onOpenChange: (open: boolean) => void;
  onToggle: (key: LogSettingKey) => void;
  onReset: () => void;
}

export const LOGS_SETTINGS_PANEL_ID = 'logs-settings-panel';

export function LogsSettings({ open, settings, onOpenChange, onToggle, onReset }: LogsSettingsProps) {
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;

    const handle = (event: Event) => {
      const key =
        typeof KeyboardEvent !== 'undefined' && event instanceof KeyboardEvent ? event.key : undefined;
      const dismiss = settingsDismissAction({
        type: event.type,
        key,
        inside: eventInside(rootRef.current, event.target),
      });
      if (!dismiss) return;
      if (event.type === 'keydown') {
        event.stopPropagation();
        rootRef.current
          ?.querySelector<HTMLButtonElement>('[data-testid="logs-settings-toggle"]')
          ?.focus();
      }
      onOpenChange(false);
    };

    document.addEventListener('keydown', handle, true);
    document.addEventListener('mousedown', handle);
    document.addEventListener('touchstart', handle, { passive: true });
    return () => {
      document.removeEventListener('keydown', handle, true);
      document.removeEventListener('mousedown', handle);
      document.removeEventListener('touchstart', handle);
    };
  }, [open, onOpenChange]);

  return (
    <div className="logs__settings" ref={rootRef}>
      <button
        type="button"
        className={`button button--small${open ? '' : ' button--ghost'}`}
        data-testid="logs-settings-toggle"
        aria-expanded={open}
        aria-controls={LOGS_SETTINGS_PANEL_ID}
        aria-haspopup="dialog"
        onClick={() => onOpenChange(!open)}
      >
        <SettingsIcon size={15} /> 设置
      </button>

      {open ? (
        <div
          className="logs__settings-panel"
          id={LOGS_SETTINGS_PANEL_ID}
          role="dialog"
          aria-label="日志设置"
          data-testid="logs-settings-panel"
        >
          <p className="logs__settings-title">显示</p>

          <label className="logs__setting">
            <input
              type="checkbox"
              data-testid="logs-show-logger"
              checked={settings.showLogger}
              onChange={() => onToggle('showLogger')}
            />
            <span className="logs__setting-text">
              显示方法名
              <small className="logs__setting-hint">每行左侧的 logger 名，窄屏上会挤掉消息</small>
            </span>
          </label>

          <label className="logs__setting">
            <input
              type="checkbox"
              data-testid="logs-follow-latest"
              checked={settings.followLatest}
              onChange={() => onToggle('followLatest')}
            />
            <span className="logs__setting-text">
              自动跟到最新
              <small className="logs__setting-hint">
                新日志到来时贴到底部；自己往上翻时不会被拽回去
              </small>
            </span>
          </label>

          <label className="logs__setting">
            <input
              type="checkbox"
              data-testid="logs-show-millis"
              checked={settings.showMillis}
              onChange={() => onToggle('showMillis')}
            />
            <span className="logs__setting-text">
              时间显示毫秒
              <small className="logs__setting-hint">关掉只显示 HH:mm:ss（悬停仍有完整时间）</small>
            </span>
          </label>

          <div className="logs__settings-foot">
            <button
              type="button"
              className="button button--small button--ghost"
              data-testid="logs-settings-reset"
              disabled={isDefaultLogSettings(settings)}
              onClick={onReset}
            >
              恢复默认
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

export interface LogsListProps {
  items: LogEntry[];
  level: LogLevelFilter;
  showLogger: boolean;
  showMillis?: boolean;
  kind?: LogKindFilter;
  onFilterTrace?: (traceId: string) => void;
  onOpenOperation?: (id: string) => void;
  onOpenInbound?: (entryId: string) => void;
}

export function LogsList({
  items,
  level,
  showLogger,
  showMillis = true,
  kind,
  onFilterTrace,
  onOpenOperation,
  onOpenInbound,
}: LogsListProps) {
  const [copyResult, setCopyResult] = useState<{ key: string; ok: boolean } | null>(null);
  const copyAttempt = useRef(0);
  const occurrences = new Map<string, number>();
  const lightByTurn = useMemo(() => lightInteractionsByTurn(items), [items]);

  useEffect(() => {
    if (!copyResult?.ok) return;
    const timer = window.setTimeout(() => setCopyResult(null), 1600);
    return () => window.clearTimeout(timer);
  }, [copyResult]);

  const copyEntry = async (key: string, entry: LogEntry) => {
    const attempt = ++copyAttempt.current;
    const ok = await copyPlainText(formatEntryForCopy(entry));
    if (attempt === copyAttempt.current) setCopyResult({ key, ok });
  };

  return (
    <ol
      className={`logs__list${showLogger ? '' : ' logs__list--no-logger'}`}
      data-testid="logs-list"
    >
      {items.map((entry) => {
        const parts = logLineParts(entry, showMillis);
        const tone = levelTone(entry.level);
        const identity = JSON.stringify([entry.timestamp, entry.logger, entry.event_name, entry.message, entry.trace_id, entry.attributes]);
        const occurrence = (occurrences.get(identity) ?? 0) + 1;
        occurrences.set(identity, occurrence);
        const rowKey = 'cursor' in entry && typeof entry.cursor === 'number' ? `cursor:${entry.cursor}` : `${identity}:${occurrence}`;
        const attrs = entry.attributes;
        const inbound = entry.event_name === 'inbound_received' ? attrs?.attributes as Record<string, unknown> | undefined : undefined;
        const inboundId = entry.entry_id ?? inbound?.inbound_diagnostic_id;
        const light = rowLightInteractions(entry, lightByTurn);
        const lightText = light.length > 0 ? formatLightInteractions(light) : null;
        const blankMessage = !parts.message.trim();
        return (
          <li
            className={`logs__row logs__row--${tone}`}
            data-testid="logs-row"
            data-level={entry.level}
            key={rowKey}
            title={entry.trace_id ? `trace_id ${entry.trace_id}` : undefined}
          >
            <details className="logs__entry">
              <summary className="logs__summary">
                <time className="logs__time" dateTime={entry.timestamp} title={formatLogTimestampFull(entry.timestamp)}>
                  {parts.time}
                </time>
                <span className={`logs__level logs__level--${tone}`}>{parts.level}</span>
                {showLogger ? <span className="logs__logger">{parts.logger}</span> : null}
                <span className="logs__message" title={parts.message !== entry.message ? entry.message : undefined}>
                  {blankMessage ? (
                    lightText ? null : <span className="logs__message-empty">（无正文）</span>
                  ) : (
                    parts.message
                  )}
                  {lightText ? (
                    <span
                      className={`logs__light${blankMessage ? ' logs__light--solo' : ''}`}
                      data-testid="logs-light-tag"
                      data-kinds={light.map((tag) => tag.kind).join(' ')}
                    >
                      {lightText}
                    </span>
                  ) : null}
                </span>
                <GroupDecisionBadges
                  decision={decisionFromLogEntry(entry)}
                  crossGroupCount={crossGroupCountFromLogEntry(entry)}
                  testid="logs-group-decision"
                />
              </summary>
              <div className="logs__details">
                <div className="logs__details-actions">
                  <button
                    type="button"
                    className="button button--small button--ghost"
                    onClick={() => void copyEntry(rowKey, entry)}
                  >
                    复制本条
                  </button>
                  <span role="status">
                    {copyResult?.key === rowKey && (copyResult.ok ? '已复制' : '复制失败，请手动复制下方摘要。')}
                  </span>
                  {entry.trace_id && onFilterTrace ? (
                    <button
                      type="button"
                      className="button button--small button--ghost"
                      data-testid="logs-filter-trace"
                      onClick={() => onFilterTrace(entry.trace_id!)}
                    >
                      按此 trace 筛选
                    </button>
                  ) : null}
                  {entry.operation_id && onOpenOperation && (
                    <button type="button" className="button button--small"
                      onClick={() => onOpenOperation(entry.operation_id!)}>查看本次操作</button>
                  )}
                  {onOpenInbound && typeof inboundId === 'string' && /^in_[a-f0-9]{40}$/.test(inboundId) ? (
                    <button
                      type="button"
                      className="button button--small button--ghost"
                      onClick={() => onOpenInbound(inboundId)}
                    >
                      这条消息的处理状态
                    </button>
                  ) : null}
                </div>
                {copyResult?.key === rowKey && !copyResult.ok && (
                  <textarea className="field__input field__textarea" aria-label="本条日志摘要" readOnly value={formatEntryForCopy(entry)} />
                )}
                <dl>
                  <dt>时间</dt><dd>{formatLogTimestampFull(entry.timestamp)}</dd>
                  <dt>来源</dt><dd>{entry.logger}</dd>
                  {'process' in entry && typeof entry.process === 'string' && <><dt>进程</dt><dd>{entry.process}</dd></>}
                  {entry.event_name ? <><dt>事件</dt><dd>{entry.event_name}</dd></> : null}
                  {typeof inbound?.reason === 'string' && inbound.reason ? <><dt>原因</dt><dd>{inbound.reason}</dd></> : null}
                  {lightText ? <><dt>轻互动</dt><dd>{light.map((tag) => tag.text).join(' · ')}</dd></> : null}
                  {entry.trace_id ? <><dt>追踪</dt><dd>{entry.trace_id}</dd></> : null}
                  {entry.turn_id ? <><dt>轮次</dt><dd>{entry.turn_id}</dd></> : null}
                  {entry.session_id ? <><dt>会话</dt><dd>{entry.session_id}</dd></> : null}
                </dl>
                {parts.message !== entry.message ? <p>{entry.message}</p> : null}
                {attrs && Object.keys(attrs).length ? <pre>{JSON.stringify(attrs, null, 2)}</pre> : null}
              </div>
            </details>
          </li>
        );
      })}
      {items.length === 0 ? (
        <li className="logs__empty-row">
          <p className="logs__empty" data-testid="logs-empty">
            后端暂无日志。
          </p>
          <p className="logs__empty-hint">
            {kind && kind !== 'all'
              ? `当前有分类筛选（${KIND_LABELS[kind]}）；把「分类」切回「全部」再确认一次。`
              : level === 'all'
                ? '这一页读的是本进程的内存缓冲：服务刚启动、或还没有任何请求时它确实是空的。'
                : '当前有级别筛选；把级别切回「全部」再确认一次。'}
          </p>
        </li>
      ) : null}
    </ol>
  );
}

export function LogsPage() {
  const [kind, setKind] = useState<LogKindFilter>(DEFAULT_LOG_KIND);
  const [level, setLevel] = useState<LogLevelFilter>('all');
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [paused, setPaused] = useState(false);
  const [settings, setSettings] = useState<LogSettings>(DEFAULT_LOG_SETTINGS);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [showInbound, setShowInbound] = useState(false);
  const [inboundEntryId, setInboundEntryId] = useState<string>();
  const [awayFromBottom, setAwayFromBottom] = useState(false);
  const [view, setView] = useState<LogsView>({ status: 'loading' });
  const [refreshNonce, setRefreshNonce] = useState(0);

  const pausedRef = useRef(paused);
  pausedRef.current = paused;

  const viewportRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);
  const followRef = useRef(settings.followLatest);
  followRef.current = settings.followLatest;

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedSearch(search), LOG_SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [search]);

  const fetchOnce = useCallback(
    (signal: AbortSignal) => api.getLogs(logsRequestParams(kind, level, debouncedSearch), signal),
    [kind, level, debouncedSearch],
  );

  useEffect(() => {
    if (paused || showInbound) return;
    const stop = startLogPolling({
      fetchOnce,
      isPaused: () => pausedRef.current,
      onResult: (data) => setView({ status: 'ready', data }),
      onError: (error) => setView({ status: 'error', error: logsErrorCopy(error) }),
    });
    return stop;
  }, [fetchOnce, paused, refreshNonce, showInbound]);

  useEffect(() => {
    if (pausedRef.current) return;
    setView({ status: 'loading' });
  }, [kind, level, debouncedSearch, refreshNonce]);

  const items = view.status === 'ready' ? view.data.items : [];
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    if (!shouldAutoScroll(followRef.current, stickRef.current)) return;
    viewport.scrollTop = viewport.scrollHeight;
  }, [items]);

  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport || !settings.followLatest) return;
    stickRef.current = true;
    viewport.scrollTop = viewport.scrollHeight;
  }, [settings.followLatest]);

  const onScroll = () => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const near = isNearBottom(viewport);
    stickRef.current = near;
    setAwayFromBottom(!near);
  };

  const jumpToLatest = () => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    stickRef.current = true;
    setAwayFromBottom(false);
    viewport.scrollTop = viewport.scrollHeight;
  };

  const filterByTrace = (traceId: string) => {
    setKind('all');
    setLevel('all');
    setSearch(traceId);
  };

  const errorCount = items.filter((item) => levelTone(item.level) === 'error').length;
  const warnCount = items.filter((item) => levelTone(item.level) === 'warning').length;

  const counts = paused
    ? '已暂停 · 继续后按当前条件重新加载'
    : view.status === 'ready'
      ? describeCounts(view.data.items.length, view.data.buffered, view.data.capacity)
      : view.status === 'loading'
        ? '正在读取…'
        : '读取失败';

  return (
    <div className="page logs-page" data-testid="logs-page">
      <LogsHeader
        counts={showInbound ? '' : counts}
        kindHint={showInbound ? '展开消息查看原因、回执和先前阶段。' : describeKindFilter(kind)}
        subtitle={showInbound
          ? inboundEntryId ? '正在查看关联的那条消息。' : '每条消息只显示一个当前状态，最新更新的排在最上面。'
          : undefined}
        settings={showInbound ? undefined : (
          <div className="logs__head-controls">
            <span
              className={`logs__live-pill${paused ? ' logs__live-pill--paused' : ''}`}
              data-testid="logs-live-indicator"
            >
              <span className="logs__live-dot" aria-hidden="true" />
              {paused ? '已暂停' : '实时监听'}
            </span>
            <button
              type="button"
              className={`button button--small${telemetryOpen ? '' : ' button--ghost'}`}
              data-testid="logs-telemetry-toggle"
              aria-expanded={telemetryOpen}
              onClick={() => setTelemetryOpen((open) => !open)}
            >
              轮次遥测{telemetryOpen ? ' ▾' : ' ▸'}
            </button>
            <LogsSettings
              open={settingsOpen}
              settings={settings}
              onOpenChange={setSettingsOpen}
              onToggle={(key) => setSettings((current) => toggleLogSetting(current, key))}
              onReset={() => setSettings(DEFAULT_LOG_SETTINGS)}
            />
          </div>
        )}
      />

      <div className="logs__trace-views" role="group" aria-label="日志视图">
        <button type="button" className="button button--small button--ghost" aria-pressed={!showInbound} onClick={() => setShowInbound(false)}>
          运行日志
        </button>
        <button type="button" className="button button--small button--ghost" aria-pressed={showInbound} onClick={() => {
          setInboundEntryId(undefined);
          setShowInbound(true);
        }}>
          消息处理状态
        </button>
      </div>

      {showInbound ? (
        <InboundMessageStatus
          key={inboundEntryId ?? 'recent'}
          entryId={inboundEntryId}
          onClearSelection={() => setInboundEntryId(undefined)}
        />
      ) : <>
      {telemetryOpen ? (
        <div className="logs__telemetry-drawer" data-testid="logs-telemetry-drawer">
          <TurnTelemetryPanel />
        </div>
      ) : null}

      <LogsToolbar
        level={level}
        search={search}
        paused={paused}
        kind={kind}
        onKind={setKind}
        onLevel={setLevel}
        onSearch={setSearch}
        onTogglePause={() => setPaused((value) => !value)}
        onRefresh={() => setRefreshNonce((value) => value + 1)}
      />

      <div className="logs__triage" data-testid="logs-triage-bar">
        <div className="logs__triage-pills" role="group" aria-label="快捷排障筛选">
          <button
            type="button"
            className={`logs__chip${level === 'error' ? ' logs__chip--active logs__chip--danger' : errorCount > 0 ? ' logs__chip--danger' : ''}`}
            data-testid="logs-quick-errors"
            onClick={() => setLevel((cur) => (cur === 'error' ? 'all' : 'error'))}
          >
            仅看错误{errorCount > 0 ? ` (${errorCount})` : ''}
          </button>
          <button
            type="button"
            className={`logs__chip${level === 'warning' ? ' logs__chip--active logs__chip--warn' : warnCount > 0 ? ' logs__chip--warn' : ''}`}
            data-testid="logs-quick-warnings"
            onClick={() => setLevel((cur) => (cur === 'warning' ? 'all' : 'warning'))}
          >
            警告及以上{warnCount > 0 ? ` (${warnCount})` : ''}
          </button>
          {(['behavior', 'runtime', 'security', 'all'] as const).map((k) => (
            <button
              key={k}
              type="button"
              className={`logs__chip${kind === k ? ' logs__chip--active' : ''}`}
              onClick={() => setKind(k)}
            >
              {KIND_LABELS[k]}
            </button>
          ))}
          {search.trim() ? (
            <button
              type="button"
              className="logs__chip logs__chip--clear"
              onClick={() => setSearch('')}
            >
              清除搜索 ×
            </button>
          ) : null}
        </div>
        {view.status === 'ready' ? (
          <p className="logs__denied-pill" data-testid="logs-denied-total">
            {describeDenials(view.data.denied_total)}
          </p>
        ) : null}
      </div>

      {view.status === 'error' ? (
        <div className="banner banner--error" role="alert" data-testid="logs-error">
          <AlertIcon />
          <div>
            <strong>{view.error.reason}</strong>
            {view.error.hint ? <div className="banner__detail">{view.error.hint}</div> : null}
            {view.error.detail ? <div className="banner__detail">{view.error.detail}</div> : null}
          </div>
          <button
            type="button"
            className="button button--small"
            onClick={() => setRefreshNonce((value) => value + 1)}
          >
            重试
          </button>
        </div>
      ) : null}

      <div className="logs__viewport-wrap">
        <div className="logs__viewport" data-testid="logs-viewport" ref={viewportRef} onScroll={onScroll}>
          {view.status === 'loading' && items.length === 0 ? (
            <div className="logs__loading">
              <span className="spinner" aria-hidden="true" /> 正在读取日志…
            </div>
          ) : (
            <LogsList
              items={items}
              level={level}
              kind={kind}
              showLogger={settings.showLogger}
              showMillis={settings.showMillis}
              onFilterTrace={filterByTrace}
              onOpenInbound={(id) => {
                setInboundEntryId(id);
                setShowInbound(true);
              }}
            />
          )}
        </div>
        {awayFromBottom ? (
          <button
            type="button"
            className="logs__jump-bottom"
            data-testid="logs-jump-bottom"
            onClick={jumpToLatest}
          >
            ↓ 回到最新
          </button>
        ) : null}
      </div>

      <p className="logs__boundary logs__boundary--footer" data-testid="logs-boundary">
        仅本进程内存环形缓冲（写满覆盖，长历史请看容器日志采集）· 凭据类内容已在服务端脱敏为 [REDACTED]，界面不做还原。
      </p>
      </>}
    </div>
  );
}
