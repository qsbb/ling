import { useEffect, useReducer, useState, type ReactNode } from 'react';
import { ApiError } from '../../api';
import { explainError } from '../../errors';
import { navigate } from '../../route';

export const tasksPath = '/settings/maintenance?view=tasks';
export const messagesPath = '/logs?view=messages';
export const performancePath = '/logs?view=performance';
export const eventsPath = '/logs?view=events';
export const historyPath = eventsPath + '&mode=history';
export const incidentsPath = eventsPath + '&mode=incidents';
export const requestsPath = '/logs?view=calls';
export const jobsPath = '/logs?view=jobs';

export function Link({ to, children }: { to: string; children: ReactNode }) {
  return <a className="sys-link" href={to} onClick={(e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    navigate(to);
  }}>{children}</a>;
}

type RecordView = 'calls' | 'models' | 'stream' | 'events' | 'incidents';

export function RecordTabs({ current, turn = '' }: { current: RecordView; turn?: string }) {
  const tabs: [RecordView, string, string][] = current === 'calls' || current === 'models'
    ? [['calls', '请求明细', requestsPath], ['models', '模型选择', messagesPath + '&models=1']]
    : [['stream', '实时事件', eventsPath], ['events', '历史查询', historyPath + turn], ['incidents', '异常汇总', incidentsPath]];
  return <div className="sys-filters sys-tabs" role="group" aria-label="查看记录">
    {tabs.map(([id, label, path]) => <button key={id} aria-pressed={id === current}
      onClick={() => { if (id !== current) navigate(path); }}>{label}</button>)}
  </div>;
}

export function shortId(id: string) {
  return id.length > 14 ? id.slice(0, 7) + '…' + id.slice(-5) : id;
}

export function dateText(value: string | number) {
  const date = new Date(value);
  return isNaN(date.getTime()) ? '时间未记录' : date.toLocaleString('zh-CN', { hour12: false });
}

export function channelText(channel: string) {
  const channels: Record<string, string> = { onebot: 'QQ · OneBot', qqbot: 'QQ 官方机器人', web: 'Web 对话' };
  return channels[channel] ?? (channel || '渠道未记录');
}

export function denied(error: unknown) {
  return error instanceof ApiError && [401, 403].includes(error.status);
}

export function failure(error: unknown) {
  return explainError(error).reason;
}

interface Snapshot<T> {
  value?: T;
  error?: unknown;
  time?: number;
  loading: boolean;
}

/** Mount per identity and resource. Keep the last known snapshot on transport failure only. */
export function useRead<T>(read: (signal: AbortSignal) => Promise<T>, interval = 0, paused = false) {
  const [result, setResult] = useState<Snapshot<T>>({ loading: true });
  const [revision, refresh] = useReducer((n: number) => n + 1, 0);
  useEffect(() => {
    if (paused) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const value = await read(controller.signal);
        if (!controller.signal.aborted) setResult({ value, time: Date.now(), loading: false });
      } catch (error) {
        if (controller.signal.aborted) return;
        setResult((prev) => ({ ...(denied(error) ? {} : prev), error, loading: false }));
        if (denied(error)) return;
      }
      if (interval && !controller.signal.aborted) timer = setTimeout(poll, interval);
    };
    setResult((prev) => ({ ...prev, loading: true }));
    void poll();
    return () => { clearTimeout(timer); controller.abort(); };
  }, [read, revision, interval, paused]);
  return { ...result, refresh };
}

export function Notice({ error, time, loading }: { error?: unknown; time?: number; loading?: boolean }) {
  if (error) return (
    <p role="alert" className="sys-alert">
      {failure(error)}{time != null && ' 上次读取于 ' + dateText(time) + '，下方数据已过期。'}
    </p>
  );
  return !time && loading ? <p role="status">正在读取…</p> : null;
}

/** 装配和窗口诊断只显示状态，不带出服务端返回的窗口或组件信息。 */
export function DiagnosticNotice({ error, loading }: { error?: unknown; loading?: boolean }) {
  if (!error) return <Notice loading={loading} />;
  const reason = denied(error) ? '登录已失效或权限不足。'
    : error instanceof ApiError && error.status === 404 ? '当前服务没有提供这项诊断。'
    : '未能取得有效的诊断结果，请稍后重试。';
  return <p role="alert" className="sys-alert">{reason}</p>;
}

export function Header({ title, source, children }: {
  title: string; source?: { loading: boolean; refresh: () => void }; children?: ReactNode;
}) {
  return <header className="sys-header">
    <h1 className="page__title">{title}</h1>
    <div className="sys-actions">
      {children}
      {source && <button className="button button--small" disabled={source.loading} onClick={source.refresh}>
        {source.loading ? '读取中…' : '刷新'}
      </button>}
    </div>
  </header>;
}

export function Filters<T extends string>({ choices, value, set, label }: {
  label: string; choices: Record<T, string>; value: T; set: (choice: T) => void;
}) {
  return <div className="sys-filters" role="group" aria-label={label}>
    {(Object.keys(choices) as T[]).map((key) => <button key={key} aria-pressed={value === key}
      onClick={() => set(key)}>{choices[key]}</button>)}
  </div>;
}

export function Split({ list, detail, focused, back }: {
  list: ReactNode; detail: ReactNode; focused: boolean; back: () => void;
}) {
  return <div className="sys-split" data-focus={focused && !!detail}>
    <section className="panel sys-list">{list}</section>
    {detail && <section className="panel sys-detail">
      <button className="ghost-button sys-back" onClick={back}>← 返回列表</button>
      {detail}
    </section>}
  </div>;
}
