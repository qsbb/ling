import { useCallback, useEffect, useRef, useState } from 'react';
import { activeBodyRest } from '../life/restModel';
import { useTimelineClock } from '../life/useTimelineClock';
import { request } from '../api';
import { explainError } from '../errors';

interface Profile {
  traits: string;
  food: boolean;
  water: boolean;
  voice: boolean;
}

interface Episode {
  id: string;
  kind: string;
  at: string;
  until?: string;
  interrupted: boolean;
  outcome: string;
  movement: string;
  method: string;
  region: string;
  portion: number;
  remaining?: number;
  sensation?: string;
  interpretation?: string;
  valid_until?: string;
  activity?: string;
  segment: string;
}

export interface BodyView {
  generation: number;
  mode: 'sleep' | 'rest' | 'awake';
  since?: string;
  until?: string;
  bedtime: boolean;
  energy: number;
  satiety: number | null;
  water: number | null;
  profile: Profile;
  events: Episode[];
}

const path = '/v1/life/body';
const results: Record<string, string> = { done: '已做', partial: '做了一部分', unknown: '结果未明', blocked: '未作用于本人' };
const types: Record<string, string> = { sleep: '入睡', rest: '小休', prepare: '准备', eat: '进食', drink: '饮水', practice: '练习', voice: '用嗓', notice: '自述' };
const needs = [['food', '需要进食'], ['water', '需要饮水'], ['voice', '用嗓发声']] as const;
const time = (iso: string) => new Date(iso).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });

function episodeEnd(item: Episode, view: BodyView, now: Date) {
  if (!item.until) return '';
  if (Date.parse(item.until) > now.getTime()) return '计划至 ' + time(item.until);
  // 这份快照仍是进行中时，不能把计划截止直接换成真实结束。
  if (!item.interrupted && view.mode === item.kind && view.until && Date.parse(view.until) === Date.parse(item.until)) {
    return '结束时间未记录';
  }
  return '至 ' + time(item.until);
}

export function useBody(enabled: boolean) {
  const [view, set] = useState<BodyView | null>(null);
  const [error, report] = useState('');
  const sequence = useRef(0);
  const saving = useRef(false);
  const [recheck, setRecheck] = useState(0);
  const update = useCallback(async (data?: object) => {
    // 轮询不能用更早的快照覆盖正在提交的唤醒或撤回。
    if (saving.current) return false;
    saving.current = !!data;
    const id = ++sequence.current;
    try {
      const fresh = await request<BodyView>(path, data ? {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      } : { cache: 'no-store' });
      if (id !== sequence.current) return;
      if (!Array.isArray(fresh?.events) || !fresh.profile) throw new Error();
      set(fresh);
      report('');
      return true;
    } catch (err) {
      if (id === sequence.current) {
        set(null);
        report(explainError(err).reason);
      }
    } finally {
      if (data) {
        saving.current = false;
        // 切换分区后旧请求的回执不能复用。此时重新进入的首次读取也可能被写入挡住。
        if (id !== sequence.current) setRecheck(n => n + 1);
      }
    }
    return false;
  }, []);
  useEffect(() => {
    if (!enabled) {
      set(null);
      report('');
      return;
    }
    void update();
    const reload = () => { if (!document.hidden) void update(); };
    const timer = window.setInterval(reload, 60000);
    document.addEventListener('visibilitychange', reload);
    return () => {
      ++sequence.current;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', reload);
    };
  }, [enabled, update, recheck]);
  return { view: enabled ? view : null, error, update };
}

export function BodyPanel({ view, error, update }: ReturnType<typeof useBody>) {
  const [draft, edit] = useState<Profile | null>(null);
  const [busy, pending] = useState(false);
  const [withdraw, confirm] = useState('');
  const now = useTimelineClock(undefined, null, view?.since, view?.until);
  const resting = activeBodyRest(view, now);
  if (!view && !error) return null;
  const send = async (action: string, params: object = {}) => {
    pending(true);
    if (await update({ action, generation: view?.generation, ...params })) {
      edit(null);
      confirm('');
    }
    pending(false);
  };
  return (
    <details className="life-full-schedule body-panel">
      <summary>模拟身体与感受
        {view && <span>{resting ? resting.mode === 'sleep' ? '睡眠中' : '小休中' : view.bedtime ? '休息时段' : '查看近况'}</span>}
      </summary>
      {error && <p role="alert">{error} <button className="ghost-button" onClick={() => void update()}>重新读取</button></p>}
      {view && (
        <div className="life-full-schedule__body">
          <div className="body-panel__row">
            <span>精力 {view.energy}</span>
            {view.satiety !== null && <span>饱腹 {view.satiety}</span>}
            {view.water !== null && <span>水分 {view.water}</span>}
            <button className="ghost-button" disabled={busy} onClick={() => edit(draft ? null : view.profile)}>{draft ? '取消编辑' : '身体设定'}</button>
            {resting && (
              <button className="button button--small" disabled={busy} onClick={() => void send('interrupt')}>
                {view.mode === 'sleep' ? '唤醒' : '结束小休'}
              </button>
            )}
          </div>
          {draft && (
            <form onSubmit={e => { e.preventDefault(); void send('profile', { profile: draft }); }}>
              <label>长期特点和适用条件
                <textarea maxLength={600} value={draft.traits} onChange={e => edit({ ...draft, traits: e.target.value })} />
              </label>
              <div className="body-panel__row">
                {needs.map(([key, label]) => <label key={key}><input type="checkbox" checked={draft[key]} onChange={e => edit({ ...draft, [key]: e.target.checked })} /> {label}</label>)}
                <button className="button button--small" disabled={busy}>保存设定</button>
              </div>
            </form>
          )}
          {!view.events.length && <p>还没有模拟动作记录</p>}
          {view.events.map(item => (
            <details className="body-event" key={item.id}>
              <summary><time dateTime={item.at}>{time(item.at)}</time> {item.movement} · {item.interrupted ? '已中断' : results[item.outcome]}
                {item.portion > 0 && <span> · 本次 {item.portion}%</span>}
              </summary>
              <p>{[types[item.kind], item.region, item.method, episodeEnd(item, view, now)].filter(Boolean).join(' · ')}</p>
              {!!item.remaining && <p>该份剩余 {item.remaining}%</p>}
              {item.sensation && <p>{item.sensation} {item.valid_until && <small>观察有效至 {time(item.valid_until)}</small>}</p>}
              {item.interpretation && <p>当时的理解 · {item.interpretation}</p>}
              <small>{item.activity ? '来源活动 ' + item.activity : '来源时段 ' + item.segment}</small>
              <div className="body-panel__row">
                {item.interpretation && <button className="ghost-button" disabled={busy} onClick={() => void send('clear_interpretation', { event: item.id })}>只清除理解</button>}
                {withdraw === item.id ? <>
                  <button disabled={busy} className="button button--small" onClick={() => void send('withdraw', { event: item.id })}>确认撤回这次记录</button>
                  <button className="ghost-button" onClick={() => confirm('')}>取消</button>
                </> : <button className="ghost-button" onClick={() => confirm(item.id)}>撤回记录</button>}
              </div>
            </details>
          ))}
        </div>
      )}
    </details>
  );
}
