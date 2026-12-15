import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ApiError } from '../../api';
import { navigate } from '../../route';
import {
  DEFAULT_LOG_SETTINGS, isNearBottom, LOG_POLL_MS, LOG_SEARCH_DEBOUNCE_MS,
  LogsList, LogsSettings, LogsToolbar, toggleLogSetting,
  type LogKindFilter, type LogLevelFilter, type LogSettings,
} from '../LogsPage';
import { system, type Event } from './client';
import { dateText, denied, Header, historyPath, incidentsPath, Link, messagesPath, Notice } from './common';

const MAX_ROWS = 500;
const fields = { trace_id: '追踪编号', turn_id: '轮次编号', session_id: '会话编号' };

interface Stream {
  shown: Event[];
  queued: Event[];
  count: number;
  cursor?: number;
  gap?: boolean;
  time?: number;
  error?: unknown;
}

function empty(): Stream { return { shown: [], queued: [], count: 0 }; }

function flush(previous: Stream): Stream {
  if (!previous.count) return previous;
  return {
    ...previous, shown: [...previous.shown, ...previous.queued].slice(-MAX_ROWS), queued: [], count: 0,
  };
}

/** Freeze the rendered rows while paused or reading older entries. Keep polling by cursor. */
function EventStream({ filters, paused, revision, settings, trace }: {
  filters: string; paused: boolean; revision: number; settings: LogSettings; trace: (id: string) => void;
}) {
  const [stream, setStream] = useState<Stream>(empty);
  const [atEnd, setAtEnd] = useState(true);
  const viewport = useRef<HTMLDivElement>(null);
  const cursor = useRef<number | undefined>(undefined);
  const following = !paused && settings.followLatest && atEnd;
  const query = Object.fromEntries(new URLSearchParams(filters));

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    let failures = 0;
    async function poll() {
      let delay = LOG_POLL_MS;
      try {
        const last = cursor.current;
        const batch = await system.events(signal, Object.fromEntries(new URLSearchParams(filters)), last);
        if (signal.aborted) return;
        failures = 0;
        const reset = last != null && batch.cursor < last;
        const fresh = batch.items.filter((item) => last == null || reset || item.cursor > last);
        cursor.current = batch.cursor;
        setStream((prev) => {
          const initial = last == null || reset;
          return {
            shown: initial ? fresh : prev.shown,
            queued: initial ? [] : [...prev.queued, ...fresh].slice(-MAX_ROWS),
            count: initial ? 0 : prev.count + fresh.length,
            cursor: batch.cursor, time: Date.now(), gap: prev.gap || batch.gap || reset,
          };
        });
        if (batch.has_more && batch.cursor !== last) delay = 100;
      } catch (error) {
        if (signal.aborted) return;
        if (denied(error)) {
          cursor.current = undefined;
          setStream({ ...empty(), error });
          return;
        }
        setStream((prev) => ({ ...prev, error }));
        if (error instanceof ApiError && [400, 404, 422].includes(error.status)) return;
        delay = Math.min(30000, LOG_POLL_MS * 2 ** (++failures));
      }
      if (!signal.aborted) timer = setTimeout(poll, delay);
    }
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [filters, revision]);

  useLayoutEffect(() => {
    if (!following) return;
    if (stream.count) setStream(flush);
    if (viewport.current) viewport.current.scrollTop = viewport.current.scrollHeight;
  }, [following, stream.shown, stream.count]);

  return <>
    <div className="sys-actions">
      <small>{paused ? '已暂停' : following ? '跟随最新' : '停留在当前位置'} · 当前 {stream.shown.length} 条
        {stream.time != null && ' · ' + dateText(stream.time)}</small>
      {stream.count > 0 && <strong>{stream.count} 条新事件</strong>}
      {!paused && (!atEnd || stream.count > 0) &&
        <button className="button button--small" onClick={() => {
          setStream(flush);
          setAtEnd(true);
          requestAnimationFrame(() => {
            if (viewport.current) viewport.current.scrollTop = viewport.current.scrollHeight;
          });
        }}>跳到最新</button>}
    </div>
    <Notice error={stream.error} time={stream.time} loading={!stream.time} />
    {stream.error instanceof ApiError && stream.error.status === 404 &&
      <Link to="/logs?view=legacy">改看本进程日志 →</Link>}
    {(stream.gap || stream.count > MAX_ROWS) && <p role="alert" className="sys-alert">
      {stream.gap && '事件已超出留存范围或游标已重置，部分记录缺失。'}
      {stream.count > MAX_ROWS && '待显示的事件超过窗口容量，继续后只保留最近 ' + MAX_ROWS + ' 条。'}
    </p>}
    {stream.time != null && <div className="logs__viewport" ref={viewport} data-testid="logs-viewport"
      onScroll={(e) => setAtEnd(isNearBottom(e.currentTarget))}>
      <LogsList items={stream.shown} level={(query.level || 'all') as LogLevelFilter}
        kind={(query.kind || 'all') as LogKindFilter} showLogger={settings.showLogger}
        showMillis={settings.showMillis} onFilterTrace={trace}
        onOpenOperation={(id) => navigate(historyPath + '&operation_id=' + encodeURIComponent(id))}
        onOpenInbound={(id) => navigate(messagesPath + '&entry=' + encodeURIComponent(id))} />
    </div>}
  </>;
}

export function Events({ params }: { params: URLSearchParams }) {
  const initial = (Object.keys(fields) as (keyof typeof fields)[]).find((key) => params.has(key)) ?? 'trace_id';
  const [field, setField] = useState<keyof typeof fields>(initial);
  const [id, setId] = useState(params.get(initial) ?? '');
  const [kind, setKind] = useState<LogKindFilter>('all');
  const [level, setLevel] = useState<LogLevelFilter>('all');
  const [logger, setLogger] = useState('');
  const [search, setSearch] = useState('');
  const [paused, pause] = useState(false);
  const [settingsOpen, open] = useState(false);
  const [settings, configure] = useState(DEFAULT_LOG_SETTINGS);
  const [revision, refresh] = useState(0);
  const query = new URLSearchParams();
  if (id.trim()) query.set(field, id.trim());
  if (logger.trim()) query.set('logger', logger.trim());
  if (search.trim()) query.set('q', search.trim());
  if (kind !== 'all') query.set('kind', kind);
  if (level !== 'all') query.set('level', level);
  const proposed = query.toString();
  const [filters, setFilters] = useState(proposed);
  useEffect(() => {
    const timer = setTimeout(() => setFilters(proposed), LOG_SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [proposed]);

  return <>
    <Header title="事件日志">
      <Link to={historyPath + (id.trim() && field !== 'session_id' ? '&' + field + '=' + encodeURIComponent(id.trim()) : '')}>历史查询</Link>
      <Link to={incidentsPath}>异常汇总</Link>
      <Link to="/logs?view=legacy">本进程日志</Link>
      <LogsSettings open={settingsOpen} settings={settings} onOpenChange={open}
        onToggle={(key) => configure(toggleLogSetting(settings, key))}
        onReset={() => configure(DEFAULT_LOG_SETTINGS)} />
    </Header>
    <div className="sys-controls">
      <div className="sys-filters">
        <button aria-pressed={level === 'warning'} onClick={() => { setLevel('warning'); setKind('all'); }}>异常</button>
        <button aria-pressed={kind === 'audit'} onClick={() => { setKind('audit'); setLevel('all'); }}>审计</button>
        <button onClick={() => { setKind('all'); setLevel('all'); setLogger(''); setId(''); setSearch(''); }}>全部</button>
      </div>
      <input type="search" aria-label="日志来源" value={logger} placeholder="来源，例如 ling.api"
        onChange={(e) => setLogger(e.target.value)} />
      <div className="sys-pair">
        <select value={field} aria-label="关联字段" onChange={(e) => setField(e.target.value as keyof typeof fields)}>
          {Object.entries(fields).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
        <input type="search" value={id} aria-label="精确关联编号" placeholder="精确匹配"
          onChange={(e) => setId(e.target.value)} />
      </div>
    </div>
    <LogsToolbar kind={kind} level={level} search={search} paused={paused} onKind={setKind}
      onLevel={setLevel} onSearch={setSearch} onTogglePause={() => pause(!paused)}
      onRefresh={() => refresh((v) => v + 1)} />
    {filters !== proposed ? <small>正在应用筛选…</small> :
      <EventStream key={filters} filters={filters} paused={paused} revision={revision} settings={settings}
        trace={(next) => { setField('trace_id'); setId(next); }} />}
    <small>当前窗口最多保留 {MAX_ROWS} 条。展开单条记录可查看进程、关联编号和脱敏摘要。</small>
  </>;
}
