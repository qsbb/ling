import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, request } from '../api';
import { formatDateTime } from '../format';
import { privateSourcesChanged } from '../privateWorks';
import './work-trial.css';

type Reply = { id: string; at: string; quote?: string; comment: string };
type Candidate = Reply & { expected: string };
type Change = [number, number, string];
type Decision = {
  id: string; state: string; created_at: string; finished_at?: string; expires_at: string;
  reply?: Reply; note?: string; changes?: Change[];
};
type View = { blocked?: string; model?: string; choices?: Candidate[]; trial?: Decision };

const states: Record<string, string> = {
  pending: '等她有空时再看',
  writing: '她正在考虑这一稿',
  keep: '她想保留原来的写法',
  skip: '她决定先放下',
  revise: '她试写了另一版',
  changed: '回复或许可有变，这次试改已失效',
  failed: '没有收到完整决定，这次不会自动重试',
  interrupted: '试改中断，未能确认结果',
  invalid: '无法核对试改结果，原定稿仍保留',
};

function Words({ reply }: { reply: Reply }) {
  return <span className="work-trial__words">
    <small>你的回复 · {formatDateTime(reply.at)}</small>
    {reply.quote && <q>{reply.quote}</q>}
    <span>{reply.comment}</span>
  </span>;
}

function Comparison({ body, changes }: { body: string; changes: Change[] }) {
  const letters = Array.from(body);
  let tail = 0;
  const parts = changes.map(([start, end, replacement]) => {
    const before = letters.slice(tail, start).join('');
    tail = end;
    return {before, old: letters.slice(start, end).join(''), replacement};
  });
  return <div className="work-trial__columns">{(['old', 'replacement'] as const).map(key =>
    <article key={key}>
      <h3>{key === 'old' ? '原定稿' : '试稿'}</h3>
      <pre>{parts.map((part, i) => <Fragment key={i}>{part.before}
        {part[key] && <mark>{part[key]}</mark>}</Fragment>)}{letters.slice(tail).join('')}</pre>
    </article>)}
  </div>;
}

export function WorkTrial({ url, cancelUrl, edition, body, back, unavailable }: {
  url: string; cancelUrl: (id: string) => string; body: string;
  edition: { revision: number; ref: number; expires_at?: string };
  back: () => void; unavailable: () => void;
}) {
  const [view, setView] = useState<View>();
  const [chosen, select] = useState<string>();
  const [discard, confirmDiscard] = useState<string>();
  const [message, warn] = useState('');
  const [busy, pending] = useState(false);
  const sequence = useRef(0);
  const loading = useRef(false);
  const writing = useRef(false);
  const invalidate = useRef(unavailable);
  invalidate.current = unavailable;
  const selected = view?.choices?.find(c => c.expected === chosen);
  const decision = view?.trial;
  const removing = !!decision && decision.id === discard;

  const refresh = useCallback(async (notice = '') => {
    const ticket = ++sequence.current;
    loading.current = true;
    try {
      const current = await request<View>(url, {cache: 'no-store'});
      if (ticket !== sequence.current) return;
      if (current.trial && Date.parse(current.trial.expires_at) <= Date.now()) {
        setView(undefined);
        warn('这次试改已到期。');
        return;
      }
      setView(current);
      select(old => current.choices?.some(c => c.expected === old) ? old : undefined);
      confirmDiscard(old => old === current.trial?.id ? old : undefined);
      warn(notice);
    } catch (cause) {
      if (ticket !== sequence.current) return;
      setView(undefined);
      select(undefined);
      confirmDiscard(undefined);
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) invalidate.current();
      else warn('暂时无法核对试改与回复，请刷新。');
    } finally {
      if (ticket === sequence.current) loading.current = false;
    }
  }, [url]);

  useEffect(() => {
    void refresh();
    const check = () => { if (!document.hidden && !writing.current && !loading.current) void refresh(); };
    const interval = window.setInterval(check, 5000);
    document.addEventListener('visibilitychange', check);
    return () => {
      ++sequence.current;
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', check);
    };
  }, [refresh]);

  useEffect(() => {
    if (!decision) return;
    const remaining = Date.parse(decision.expires_at) - Date.now();
    if (remaining > 2147483647) return;
    const end = window.setTimeout(() => {
      setView(undefined);
      warn('这次试改已到期。');
    }, Math.max(0, remaining));
    return () => window.clearTimeout(end);
  }, [decision]);

  async function change() {
    if (writing.current || (!removing && !selected)) return;
    const ticket = ++sequence.current;
    loading.current = false;
    writing.current = true;
    pending(true);
    warn('');
    try {
      if (removing) {
        await request(cancelUrl(decision!.id), {method:'DELETE'});
      } else {
        await request(url, {
          method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({
            confirm:'one_trial_of_this_edition', reply_id:selected!.id, expected:selected!.expected,
          }),
        });
      }
      if (ticket === sequence.current) {
        setView(undefined);
        select(undefined);
        confirmDiscard(undefined);
        await refresh();
      }
      privateSourcesChanged('access');
    } catch (cause) {
      if (ticket !== sequence.current) return;
      setView(undefined);
      select(undefined);
      confirmDiscard(undefined);
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) invalidate.current();
      else if (cause instanceof ApiError && cause.status === 409) await refresh('回复或试改已变化，请重新核对。');
      else warn('未能确认操作结果，请刷新核对。');
    } finally {
      writing.current = false;
      pending(false);
    }
  }

  return <>
    <section className="saved-results__page work-trial" aria-label="这一稿的试改" tabIndex={0}>
      <small>第 {edition.revision} 版 · 第 {edition.ref} 号定稿 · 最晚至 {formatDateTime(decision?.expires_at ?? edition.expires_at)}</small>
      {message && <p role="alert">{message}</p>}
      {!view && !message ? <p role="status">正在核对…</p> : decision ? <>
        <p role="status">{states[decision.state] ?? '暂时无法确认结果'}</p>
        <small>许可于 {formatDateTime(decision.created_at)}
          {decision.finished_at && <> · 结束于 {formatDateTime(decision.finished_at)}</>}
        </small>
        {decision.reply && <Words reply={decision.reply} />}
        {decision.note && <p className="work-trial__note">{decision.note}</p>}
        {decision.state === 'revise' && decision.changes?.length
          ? <Comparison body={body} changes={decision.changes} /> : null}
        <p className="work-trial__hint">原定稿不变，试改不会发进聊天。重新选择前请先撤销这次许可。</p>
      </> : view?.blocked ? <p>{view.blocked}</p>
        : view?.choices?.length ? <>
          <p>选一条她看过的回复。她可以试写、保留原样，也可以放下。</p>
          <div className="work-trial__options" role="radiogroup" aria-label="选一条回复">
            {view.choices.map(reply => <label key={reply.expected}>
              <input type="radio" name="trial-reply" disabled={busy} checked={selected === reply}
                onChange={() => select(reply.expected)} />
              <Words reply={reply} />
            </label>)}
          </div>
          <p className="work-trial__hint">确认后，创作模型 {view.model} 可以使用原定稿全文和所选回复一次。
            试稿只在这里可见，不会替换定稿或自动发出。你可以随时撤销。她决定前，如果你又回复了这次邀请，需要重新选择。</p>
        </> : view ? <p>还没有可用的文字回复。回到定稿，点「回复这次邀请」写下想法。她看过后就能在这里选。仅有引文或带附件的回复不能用于试改。</p> : null}
    </section>
    {removing && <p>撤销会停止本次试改并删除结果，原稿、聊天和书签都会保留。</p>}
    <footer>
      {removing ? <>
        <button type="button" className="ghost-button" disabled={busy} onClick={() => confirmDiscard(undefined)}>取消</button>
        <button type="button" className="button button--small" disabled={busy} onClick={() => void change()}>确认撤销试改</button>
      </> : <>
        <button type="button" className="ghost-button" disabled={busy} onClick={back}>返回定稿</button>
        {decision ? <button type="button" className="ghost-button" disabled={busy}
          onClick={() => confirmDiscard(decision.id)}>撤销这次试改</button>
          : view?.choices?.length ? <button type="button" className="button button--small"
            disabled={!selected || busy} onClick={() => void change()}>只允许这一次</button>
          : <button type="button" className="ghost-button" disabled={busy} onClick={() => void refresh()}>刷新</button>}
      </>}
    </footer>
  </>;
}
