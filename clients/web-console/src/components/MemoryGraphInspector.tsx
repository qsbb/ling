/**
 * 记忆星图侧边检视面板：
 * - 主题详情：消费 `GET /v1/memory/graph/themes/{theme_id}`，展示时期主题摘要、
 *   关键词与主题下全部事件（包含未落在当前主分页的事件），点击事件进入事件来源详情。
 * - 事件与来源详情：消费 `GET /v1/memory/graph/events/{event_id}`，展示事件字段与
 *   实时复核后的来源列表，并按 `can_open_original` 处理原对话定位。
 */
import { useRef, useState } from 'react';
import { GistEditor } from './memory/GistEditor';
import type { ExplainedError } from '../errors';
import {
  formatConfidencePct,
  formatGraphDateRange,
  formatGraphDateTime,
  formatThemePeriod,
  graphOriginLabel,
  graphSourceKindLabel,
  graphVisibilityLabel,
  originalSessionHref,
  resolveOriginalDialogue,
} from '../memoryGraph';
import { navigate } from '../route';
import type {
  MemoryGraphEvent,
  MemoryGraphEventDetail,
  MemoryGraphSource,
  MemoryGraphTheme,
  MemoryGraphThemeDetail,
} from '../types';
import { AlertIcon, ArrowLeftIcon, CloseIcon, RefreshIcon } from './Icons';

export interface DetailSectionState<T> {
  status: 'idle' | 'loading' | 'ok' | 'error';
  data: T | null;
  error: ExplainedError | null;
}

export interface MemoryGraphInspectorProps {
  context?: React.ReactNode;
  memberIds?: ReadonlySet<string>;
  visibleCount?: number;
  selection:
    | { kind: 'theme'; themeId: string }
    | { kind: 'event'; eventId: string; fromThemeId: string | null }
    | null;
  /** 主星图列表中已有的摘要对象，用于在详情请求返回前提供无闪烁预览。 */
  summaryTheme: MemoryGraphTheme | null;
  summaryEvent: MemoryGraphEvent | null;
  /** 当前主分页里的事件 id 集合，用于标出哪些事件是经主题详情跨页补载的。 */
  pageEventIds: Set<string>;
  themeDetail: DetailSectionState<MemoryGraphThemeDetail>;
  eventDetail: DetailSectionState<MemoryGraphEventDetail>;
  onClose: () => void;
  onSelectEvent: (eventId: string, fromThemeId: string | null) => void;
  onBackToTheme: (themeId: string) => void;
  onRetryTheme: (themeId: string) => void;
  onRetryEvent: (eventId: string) => void;
  onReloadGraph: () => void;
  onFindRecord?: (memoryId: string) => void;
  onOpenOriginal: (source: MemoryGraphSource, sessionId: string, messageId: string) => void;
}

function detailErrorInfo(
  kind: 'theme' | 'event',
  error: ExplainedError | null,
): { title: string; detail: string; isNotFound: boolean; retryable: boolean } {
  if (!error) {
    return { title: '读取详情失败', detail: '请稍后重试。', isNotFound: false, retryable: true };
  }
  if (error.code === 'not_found') {
    return {
      title: kind === 'theme' ? '这段时期概括暂时不可用' : '这件往事暂时不可用',
      detail:
        kind === 'theme'
          ? '该主题下的部分来源可能已被撤回、遗忘或过期，导致不再满足主题条件，建议刷新星图查看最新投影。'
          : '该事件关联的来源可能已被撤回、遗忘或超过保留期限，建议刷新星图查看最新投影。',
      isNotFound: true,
      retryable: false,
    };
  }
  if (error.code === 'forbidden') {
    return {
      title: '当前账号无权读取该详情',
      detail: '权限受限时重试不会改变结果。',
      isNotFound: false,
      retryable: false,
    };
  }
  return {
    title: kind === 'theme' ? '读取主题详情失败' : '读取事件详情失败',
    detail: error.reason || '请稍后重试。',
    isNotFound: false,
    retryable: error.retriable,
  };
}

function SourceCard({
  source,
  onFindRecord,
  onOpenOriginal,
}: {
  source: MemoryGraphSource;
  onFindRecord?: (memoryId: string) => void;
  onOpenOriginal: (source: MemoryGraphSource, sessionId: string, messageId: string) => void;
}): React.ReactElement {
  const original = resolveOriginalDialogue(source);
  const inferred = source.origin === 'model_inference';
  const showSourceVis =
    source.source_visibility && source.source_visibility !== source.visibility;

  return (
    <li
      className={`mg-source-card${inferred ? ' mg-source-card--inferred' : ''}`}
      data-testid="mg-source-card"
      data-source-id={source.source_id}
      data-source-kind={source.source_kind}
    >
      <div className="mg-source-card__top">
        <div className="mg-source-card__badges">
          <span className={`mg-pill mg-pill--kind-${source.source_kind}`}>
            {graphSourceKindLabel(source.source_kind)}
          </span>
          <span className={`mg-pill${inferred ? ' mg-pill--warn' : ''}`}>
            {graphOriginLabel(source.origin)}
            {inferred ? ' · 非事实' : ''}
          </span>
          <span className="mg-pill mg-pill--subtle">
            {graphVisibilityLabel(source.visibility)}
          </span>
          {showSourceVis ? (
            <span className="mg-pill mg-pill--subtle" title="来源原始可见范围">
              原范围：{graphVisibilityLabel(source.source_visibility)}
            </span>
          ) : null}
        </div>
        <time className="mg-source-card__time" dateTime={source.occurred_at}>
          {formatGraphDateTime(source.occurred_at)}
        </time>
      </div>

      <blockquote className="mg-source-card__text">{source.text}</blockquote>

      <div className="mg-source-card__foot">
        {original.status === 'openable' ? (
          <div className="mg-source-card__actions">
            <button
              type="button"
              className="button button--small button--primary"
              data-testid="mg-locate-original"
              data-window-id={original.sessionId}
              data-message-id={original.messageId}
              onClick={() => onOpenOriginal(source, original.sessionId, original.messageId)}
            >
              定位原对话
            </button>
            <a
              className="mg-text-link"
              href={originalSessionHref(original.sessionId, original.messageId)}
              data-testid="mg-jump-session"
              onClick={(event) => {
                if (
                  event.button !== 0 ||
                  event.metaKey ||
                  event.ctrlKey ||
                  event.shiftKey ||
                  event.altKey
                ) {
                  return;
                }
                event.preventDefault();
                navigate(originalSessionHref(original.sessionId, original.messageId));
              }}
            >
              前往会话 ↗
            </a>
          </div>
        ) : original.status === 'missing_session' ? (
          <span className="mg-source-card__hint" data-testid="mg-original-missing-window">
            缺少所属会话记录，无法直接定位原对话 · 消息{' '}
            <code>{original.messageId}</code>
          </span>
        ) : original.status === 'missing_message' ? (
          <span className="mg-source-card__hint" data-testid="mg-original-missing-message">
            缺少原消息编号，暂无法定位具体发言
          </span>
        ) : (
          <span className="mg-source-card__hint" data-testid="mg-original-unavailable">
            无对应原对话可定位
          </span>
        )}
      </div>

      {source.source_kind === 'memory' && onFindRecord && (
        <button className="mg-text-link mg-find-record" type="button"
          onClick={() => onFindRecord(source.source_id)}>
          在列表中查看记忆 →
        </button>
      )}

      <details className="mg-tech-details">
        <summary>来源技术标识</summary>
        <dl className="mg-tech-list">
          <div>
            <dt>来源编号</dt>
            <dd><code>{source.source_id}</code></dd>
          </div>
          {source.source_window_id ? (
            <div>
              <dt>所属会话</dt>
              <dd><code>{source.source_window_id}</code></dd>
            </div>
          ) : null}
          {source.source_message_id ? (
            <div>
              <dt>原消息编号</dt>
              <dd><code>{source.source_message_id}</code></dd>
            </div>
          ) : null}
          {source.source_event_ids.length > 0 ? (
            <div className="mg-tech-list__wide">
              <dt>关联事件</dt>
              <dd>{source.source_event_ids.map((id) => <code key={id}>{id}</code>)}</dd>
            </div>
          ) : null}
        </dl>
      </details>
    </li>
  );
}

// Only the header and summary own the gesture. A vertical scroll in a long
// source or theme member list must always reach the end of that content.
function useInspectorSheet() {
  const [expanded, setExpanded] = useState(false);
  const start = useRef<{ id: number; x: number; y: number } | null>(null);
  const swiped = useRef(false);
  const gesture = {
    onPointerDown(event: React.PointerEvent<HTMLElement>) {
      swiped.current = false;
      if (event.pointerType === 'mouse') return;
      const target = event.target as HTMLElement;
      target.setPointerCapture?.(event.pointerId);
      start.current = { id: event.pointerId, x: event.clientX, y: event.clientY };
    },
    onClickCapture(event: React.MouseEvent<HTMLElement>) {
      if (swiped.current && event.detail > 0) {
        event.preventDefault();
        event.stopPropagation();
      }
      swiped.current = false;
    },
    onPointerCancel() { start.current = null; },
    onPointerUp(event: React.PointerEvent<HTMLElement>) {
      const previous = start.current;
      if (!previous || previous.id !== event.pointerId) return;
      start.current = null;
      const dy = event.clientY - previous.y;
      if (Math.abs(dy) < 30 || Math.abs(dy) <= Math.abs(event.clientX - previous.x)) return;
      swiped.current = true;
      setExpanded(dy < 0);
    },
  };
  const toggle = (label: string) => (
    <button type="button" className="mg-sheet-toggle" data-testid="mg-sheet-toggle"
      aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
      {expanded ? '收起为摘要' : label}
      <svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true">
        <path d={expanded ? 'M3 6l5 5 5-5' : 'M3 10l5-5 5 5'} />
      </svg>
    </button>
  );
  return { expanded, gesture, toggle };
}

export function MemoryGraphInspector({
  selection,
  context,
  memberIds,
  visibleCount,
  summaryTheme,
  summaryEvent,
  pageEventIds,
  themeDetail,
  eventDetail,
  onClose,
  onSelectEvent,
  onBackToTheme,
  onRetryTheme,
  onRetryEvent,
  onReloadGraph,
  onFindRecord,
  onOpenOriginal,
}: MemoryGraphInspectorProps): React.ReactElement | null {
  const sheet = useInspectorSheet();
  if (!selection) return null;

  if (selection.kind === 'theme') {
    const theme = themeDetail.data ?? summaryTheme;
    const confidence = formatConfidencePct(theme?.confidence);
    const errInfo =
      themeDetail.status === 'error' ? detailErrorInfo('theme', themeDetail.error) : null;

    return (
      <aside
        className="mg-inspector" data-expanded={sheet.expanded}
        aria-label="主题详情"
        data-testid="mg-theme-inspector"
        data-theme-id={selection.themeId}
      >
        <header className="mg-inspector__head" {...sheet.gesture}>
          <div className="mg-inspector__eyebrow">
            <span className="mg-pill mg-pill--theme">
              {theme?.summary_origin?.startsWith('shared_') ? '相关经历' : theme?.summary_origin === 'followup' ? '后续' : '时期主题'}
            </span>
            {theme ? (
              <span className="mg-inspector__period">
                {formatThemePeriod(theme.period_start, theme.period_end)}
              </span>
            ) : null}
          </div>
          {sheet.toggle('查看成员')}
          <button
            type="button"
            className="icon-button"
            aria-label="收起详情面板"
            onClick={onClose}
          >
            <CloseIcon size={17} />
          </button>
        </header>

        {theme ? (
          <div className="mg-inspector__hero" {...sheet.gesture}>
            <h3 className="mg-inspector__title">{theme.summary}</h3>
            <div className="mg-inspector__meta">
              <span>{graphOriginLabel(theme.summary_origin)}</span>
              <span>{graphVisibilityLabel(theme.source_visibility)}</span>
              {confidence ? <span>置信度 {confidence}</span> : null}
              <span>共 {visibleCount ?? theme.event_ids.length} 件事件</span>
            </div>
            {theme.topic_terms.length > 0 ? (
              <div className="mg-term-list" aria-label="主题关键词">
                {theme.topic_terms.map((term) => (
                  <span key={term} className="mg-term-chip">
                    {term}
                  </span>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}

        <div className="mg-inspector__body">
          {themeDetail.status === 'ok' && themeDetail.data?.experience && (
            <GistEditor key={themeDetail.data.id} item={themeDetail.data.experience}
              onChanged={() => { onClose(); onReloadGraph(); }} />
          )}
          {context ?? <div className="mg-inspector__section-head">
            <h4>{theme?.summary_origin === 'period_gist' || theme?.summary_origin === 'followup' ? '相关经历' : '主题包含的事件'}</h4>
            {themeDetail.status === 'ok' && themeDetail.data ? (
              <span className="mg-muted">{themeDetail.data.events.length} 件</span>
            ) : null}
          </div>}

          {themeDetail.status === 'loading' ? (
            <div className="mg-inline-loading" role="status" data-testid="mg-theme-loading">
              <span className="spinner" aria-hidden="true" />
              <span>正在展开主题详情与跨页事件…</span>
            </div>
          ) : null}

          {themeDetail.status === 'error' && errInfo ? (
            <div className="mg-error-box" role="alert" data-testid="mg-theme-error">
              <AlertIcon size={15} />
              <div>
                <strong>{errInfo.title}</strong>
                <p>{errInfo.detail}</p>
                {themeDetail.error?.traceId ? (
                  <p className="mg-muted">trace：{themeDetail.error.traceId}</p>
                ) : null}
              </div>
              {errInfo.isNotFound ? (
                <button
                  type="button"
                  className="button button--small"
                  onClick={onReloadGraph}
                >
                  <RefreshIcon size={13} /> 刷新星图
                </button>
              ) : errInfo.retryable ? (
                <button
                  type="button"
                  className="button button--small"
                  onClick={() => onRetryTheme(selection.themeId)}
                >
                  <RefreshIcon size={13} /> 重试
                </button>
              ) : null}
            </div>
          ) : null}

          {themeDetail.status === 'ok' && themeDetail.data ? (
            <ul className="mg-theme-events" data-testid="mg-theme-events">
              {themeDetail.data.events.filter(ev => !memberIds || memberIds.has(ev.id)).map((ev) => {
                const crossPage = !memberIds && !pageEventIds.has(ev.id);
                const openableCount = ev.sources.filter(
                  (src) => resolveOriginalDialogue(src).status === 'openable',
                ).length;
                return (
                  <li key={ev.id}>
                    <button
                      type="button"
                      className="mg-theme-event-card"
                      data-testid="mg-theme-event-item"
                      data-event-id={ev.id}
                      onClick={() => onSelectEvent(ev.id, selection.themeId)}
                    >
                      <div className="mg-theme-event-card__top">
                        <time dateTime={ev.occurred_start}>
                          {formatGraphDateRange(ev.occurred_start, ev.occurred_end)}
                        </time>
                        {crossPage ? (
                          <span className="mg-pill mg-pill--accent" title="该事件不在当前星图分页中，由主题详情接口补载">
                            跨页补载
                          </span>
                        ) : null}
                      </div>
                      <p className="mg-theme-event-card__summary">{ev.summary}</p>
                      <div className="mg-theme-event-card__foot">
                        <span>{ev.sources.length || ev.source_count} 条来源</span>
                        {openableCount > 0 ? <span>含 {openableCount} 条可定位原对话</span> : null}
                        <span className="mg-theme-event-card__cta">{ev.summary_origin === 'gist' ? '看大意' : '查看来源'} →</span>
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : null}

          {theme ? (
            <details className="mg-tech-details mg-tech-details--block">
              <summary>主题字段与范围</summary>
              <dl className="mg-tech-list">
                <div>
                  <dt>主题编号</dt>
                  <dd><code>{theme.id}</code></dd>
                </div>
                <div>
                  <dt>时期范围</dt>
                  <dd>{formatGraphDateRange(theme.period_start, theme.period_end)}</dd>
                </div>
                {theme.source_window_id ? (
                  <div>
                    <dt>来源窗口</dt>
                    <dd><code>{theme.source_window_id}</code></dd>
                  </div>
                ) : null}
              </dl>
            </details>
          ) : null}
        </div>
      </aside>
    );
  }

  /* ================================================================ 事件详情 */
  const ev = eventDetail.data ?? summaryEvent;
  const confidence = formatConfidencePct(ev?.confidence);
  const errInfo =
    eventDetail.status === 'error' ? detailErrorInfo('event', eventDetail.error) : null;

  return (
    <aside
      className="mg-inspector" data-expanded={sheet.expanded}
      aria-label="事件与来源详情"
      data-testid="mg-event-inspector"
      data-event-id={selection.eventId}
    >
      <header className="mg-inspector__head" {...sheet.gesture}>
        <div className="mg-inspector__eyebrow">
          {selection.fromThemeId ? (
            <button
              type="button"
              className="ghost-button mg-inspector__back"
              data-testid="mg-back-to-theme"
              onClick={() => onBackToTheme(selection.fromThemeId!)}
            >
              <ArrowLeftIcon size={14} /> 返回主题
            </button>
          ) : (
            <span className="mg-pill mg-pill--event">事件</span>
          )}
        </div>
        {sheet.toggle('展开来源')}
        <button
          type="button"
          className="icon-button"
          aria-label="收起详情面板"
          onClick={onClose}
        >
          <CloseIcon size={17} />
        </button>
      </header>

      {ev ? (
        <div className="mg-inspector__hero" {...sheet.gesture}>
          <h3 className="mg-inspector__title">{ev.summary}</h3>
          <div className="mg-inspector__meta">
            <time dateTime={ev.occurred_start}>
              {formatGraphDateRange(ev.occurred_start, ev.occurred_end)}
            </time>
            <span>{graphOriginLabel(ev.summary_origin)}</span>
            <span>{graphVisibilityLabel(ev.source_visibility)}</span>
            {confidence ? <span>置信度 {confidence}</span> : null}
          </div>
        </div>
      ) : null}

      <div className="mg-inspector__body">
        {context}
        <div className="mg-inspector__section-head">
          <h4>{ev?.summary_origin === 'gist' ? '记得的大意' : '来源依据'}</h4>
          {eventDetail.status === 'ok' && eventDetail.data && !eventDetail.data.experience ? (
            <span className="mg-muted">{eventDetail.data.sources.length} 条</span>
          ) : ev ? (
            <span className="mg-muted">{ev.source_count} 条</span>
          ) : null}
        </div>

        {eventDetail.status === 'loading' ? (
          <div className="mg-inline-loading" role="status" data-testid="mg-event-loading">
            <span className="spinner" aria-hidden="true" />
            <span>{ev?.summary_origin === 'gist' ? '正在回想…' : '正在核验并读取事件来源…'}</span>
          </div>
        ) : null}

        {eventDetail.status === 'error' && errInfo ? (
          <div className="mg-error-box" role="alert" data-testid="mg-event-error">
            <AlertIcon size={15} />
            <div>
              <strong>{errInfo.title}</strong>
              <p>{errInfo.detail}</p>
              {eventDetail.error?.traceId ? (
                <p className="mg-muted">trace：{eventDetail.error.traceId}</p>
              ) : null}
            </div>
            {errInfo.isNotFound ? (
              <button
                type="button"
                className="button button--small"
                onClick={onReloadGraph}
              >
                <RefreshIcon size={13} /> 刷新星图
              </button>
            ) : errInfo.retryable ? (
              <button
                type="button"
                className="button button--small"
                onClick={() => onRetryEvent(selection.eventId)}
              >
                <RefreshIcon size={13} /> 重试
              </button>
            ) : null}
          </div>
        ) : null}

        {eventDetail.status === 'ok' && eventDetail.data ? (
          eventDetail.data.experience ? (
            <GistEditor key={eventDetail.data.id} item={eventDetail.data.experience}
              onChanged={() => { onClose(); onReloadGraph(); }} />
          ) : eventDetail.data.sources.length > 0 ? (
            <ul className="mg-sources" data-testid="mg-event-sources">
              {eventDetail.data.sources.map((src) => (
                <SourceCard
                  key={`${src.source_kind}:${src.source_id}`}
                  source={src}
                  onFindRecord={onFindRecord}
                  onOpenOriginal={onOpenOriginal}
                />
              ))}
            </ul>
          ) : (
            <p className="mg-muted">当前没有可展示的来源记录。</p>
          )
        ) : null}

        {ev ? (
          <details className="mg-tech-details mg-tech-details--block">
            <summary>事件技术字段</summary>
            <dl className="mg-tech-list">
              <div>
                <dt>事件编号</dt>
                <dd><code>{ev.id}</code></dd>
              </div>
              {ev.source_window_id ? (
                <div>
                  <dt>来源窗口</dt>
                  <dd><code>{ev.source_window_id}</code></dd>
                </div>
              ) : null}
              {ev.source_event_ids.length > 0 ? (
                <div className="mg-tech-list__wide">
                  <dt>关联事件</dt>
                  <dd>{ev.source_event_ids.map((id) => <code key={id}>{id}</code>)}</dd>
                </div>
              ) : null}
              {ev.source_ids.length > 0 ? (
                <div className="mg-tech-list__wide">
                  <dt>原始来源</dt>
                  <dd>{ev.source_ids.map((id) => <code key={id}>{id}</code>)}</dd>
                </div>
              ) : null}
            </dl>
          </details>
        ) : null}
      </div>
    </aside>
  );
}
