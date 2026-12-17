import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, request } from '../api';
import { explainError } from '../errors';
import type { GoalRecord } from '../types';
import { requestKey } from '../work';
import '../work.css';

const button = 'button button--small';
export function directionState(state: string) {
  return state === 'dropped' ? '已放下' : state === 'done' ? '已完成' : '还想做';
}

export function useDirections(syncVersion: number) {
  const [goals, setGoals] = useState<GoalRecord[] | null>(null);
  const [error, setError] = useState('');
  const generation = useRef(0);
  const refresh = useCallback(async () => {
    const id = ++generation.current;
    try {
      const data = await api.goals();
      if (id !== generation.current) return;
      setGoals(data.goals);
      setError('');
    } catch (e) {
      if (id !== generation.current) return;
      setGoals(e instanceof ApiError && [401, 403].includes(e.status) ? [] : null);
      setError(explainError(e).reason);
    }
  }, []);
  useEffect(() => {
    void refresh();
    const visible = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', visible);
    return () => { ++generation.current; document.removeEventListener('visibilitychange', visible); };
  }, [refresh, syncVersion]);
  return { goals, error, refresh };
}

function Editor({ initial, current, cancel, saved, refresh }: {
  initial: GoalRecord | null;
  current?: GoalRecord;
  cancel: () => void;
  saved: () => void;
  refresh: () => Promise<void>;
}) {
  const [title, setTitle] = useState(initial?.title ?? '');
  const [note, setNote] = useState(initial?.note ?? '');
  const [state, setState] = useState(initial?.state ?? 'active');
  const [horizon, setHorizon] = useState('long');
  const [base, setBase] = useState(initial);
  const [conflict, setConflict] = useState(false);
  const [saving, setSaving] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [error, setError] = useState('');
  const key = useRef({ body: '', id: '' });
  const stale = base && (conflict || (!saving && base.revision !== current?.revision));
  const send = async (forget: boolean) => {
    if (stale || saving || (forget ? !base || !confirm : !title.trim())) return;
    setSaving(true);
    setError('');
    const body = JSON.stringify(forget && base ? { expected: base.revision } : base
      ? { title, state, expected: base.revision, ...(note === (base.note ?? '') ? {} : { note }) }
      : { title, note, horizon });
    if (key.current.body !== body) key.current = { body, id: requestKey() };
    try {
      const url = base ? '/v1/goals/' + encodeURIComponent(base.goal_id) : '/v1/goals';
      await request(forget ? url + '/forget' : url, {
        method: base && !forget ? 'PATCH' : 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key.current.id },
        body,
      });
      await refresh();
      saved();
    } catch (e) {
      if (base && e instanceof ApiError && [403, 404, 409].includes(e.status)) {
        setConfirm(false);
        setConflict(true);
        await refresh();
      } else setError(explainError(e).reason);
    } finally { setSaving(false); }
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!confirm) void send(false);
  };
  return <form onSubmit={submit}>
    <fieldset className="work-fields" disabled={saving}>
      <label>方向名称<input autoFocus value={title} required maxLength={200} onChange={e => setTitle(e.target.value)} /></label>
      <label>现在的想法<textarea value={note} rows={3} maxLength={800} onChange={e => setNote(e.target.value)} /></label>
      {base ? <label>当前打算<select value={state} onChange={e => setState(e.target.value)}>
        <option value="active">还想做</option><option value="dropped">放下</option><option value="done">完成</option>
      </select></label> : <label>时间范围<select value={horizon} onChange={e => setHorizon(e.target.value)}>
        <option value="long">长期方向</option><option value="short">短期打算</option>
      </select></label>}
      {base && state !== base.state && state !== 'active' && <small>已接下的事项和承诺仍需单独处理。</small>}
      {stale && <div role="alert">
        <p>方向有更新。你的输入还在，采用最新内容会替换它。</p>
        {current && current.revision !== base.revision ? <>
          <strong>{current.title} · {directionState(current.state)}</strong>
          {current.note && <p>{current.note}</p>}
          <button className={button} type="button" onClick={() => {
            setTitle(current.title);
            setNote(current.note ?? '');
            setState(current.state);
            setBase(current);
            setConfirm(false);
            setConflict(false);
            setError('');
          }}>使用最新内容</button>
        </> : <button className={button} type="button" onClick={() => void refresh()}>重新读取</button>}
      </div>}
      {error && <p role="alert">{error}</p>}
      {confirm && !stale ? <>
        <p>将清除这个方向和想法。关联事项、已有作品和承诺仍会保留。</p>
        <div className="work-actions">
          <button className={button} type="button" onClick={() => void send(true)}>确认遗忘方向</button>
          <button className={button} type="button" onClick={() => setConfirm(false)}>返回编辑</button>
        </div>
      </> : <div className="work-actions">
        <button className={button} disabled={!!stale || !title.trim()}>保存方向</button>
        <button className={button} type="button" onClick={cancel}>取消</button>
        {base && !stale && <button className={button} type="button" onClick={() => setConfirm(true)}>遗忘方向</button>}
      </div>}
    </fieldset>
  </form>;
}

export function GoalDirections({ syncVersion, onSaved }: { syncVersion: number; onSaved: () => void }) {
  const { goals, refresh, error } = useDirections(syncVersion);
  const [editing, setEditing] = useState<GoalRecord | 'new'>();
  const active = editing && editing !== 'new' ? editing : null;
  const current = goals?.find(g => g.goal_id === active?.goal_id);
  const unavailable = !!active && !!goals && !current;
  useEffect(() => { if (unavailable) setEditing(undefined); }, [unavailable]);
  const close = () => setEditing(undefined);
  const editor = editing && !unavailable && <Editor initial={active} current={current}
    refresh={refresh} cancel={close} saved={() => { close(); onSaved(); }} />;
  return <section aria-label="方向" className="work-panel goal-directions">
    <div className="work-actions">
      <h2 className="life-section">方向</h2>
      {!editing && <button type="button" className={button} onClick={() => setEditing('new')}>记一个方向</button>}
      <button type="button" className={button} onClick={() => void refresh()}>刷新方向</button>
    </div>
    {error ? <p role="alert">{error}</p> : !goals && <p className="page__hint">正在读取方向…</p>}
    {editor}
    {goals && goals.length > 0 && <ul className="life-list">
      {goals.filter(g => g.goal_id !== active?.goal_id).map(g => <li className="life-list__row" key={g.goal_id}>
        <div className="life-list__main">
          <strong>{g.title}</strong>
          {g.note && <p>{g.note}</p>}
          <small>{g.horizon === 'long' ? '长期方向' : '短期打算'} · {directionState(g.state)}</small>
        </div>
        {!editing && g.revision && <button className={button} type="button" aria-label={'调整' + g.title}
          onClick={() => setEditing(g)}>调整</button>}
      </li>)}
    </ul>}
  </section>;
}
