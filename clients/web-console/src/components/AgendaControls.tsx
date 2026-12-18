import { useEffect, useState, type FormEvent } from 'react';
import { ApiError, request } from '../api';
import { explainError } from '../errors';

type Entry = { id: string; start: string; end: string; source: string };
type Opportunity = Entry & {
  state: 'consider' | 'unknown' | 'sent' | 'delivered' | 'failed' | 'closed';
  label: string;
  editable: boolean;
};
type Segment = Entry & { title: string; revision: number };
type Controls = { opportunities: Opportunity[]; editable_segments: Segment[] };
type Edit = { group: 'opportunities' | 'segments'; entry: Opportunity | Segment; mode: 'move' | 'correct' };

type ObservationValue = string | number | boolean | null;
type Observation = {
  key: string; revision: number; label: string; text: string; value: ObservationValue;
  unit: string; explanation: string; status: 'known' | 'unknown' | 'missing';
  enabled: boolean; valid_from: string | null; valid_until: string | null;
};
type Observations = { items: Observation[]; contact_paused: boolean; revision: number };
type FactDraft = { key?: string; revision?: number; label: string; text: string; raw: string;
  valueType: 'none' | 'number' | 'boolean' | 'string'; unit: string; explanation: string;
  status: Observation['status']; enabled: boolean; from: string; until: string };
const NO_FACT: FactDraft = { label: '', text: '', raw: '', valueType: 'none', unit: '', explanation: '',
  status: 'known', enabled: true, from: '', until: '' };
const OBSERVATIONS = '/v1/life/observations';

function asDraft(item: Observation): FactDraft {
  return { key: item.key, revision: item.revision, label: item.label, text: item.text,
    raw: item.value === null ? '' : String(item.value),
    valueType: item.value === null ? 'none' : typeof item.value as FactDraft['valueType'],
    unit: item.unit, explanation: item.explanation, status: item.status, enabled: item.enabled,
    from: item.valid_from ?? '', until: item.valid_until ?? '' };
}
function valueLabel(value: ObservationValue) {
  return value === true ? '是' : value === false ? '否' : value === null ? '' : String(value);
}
function factState(item: Observation, now: number) {
  if (!item.enabled) return '已停用';
  if (item.valid_until && Date.parse(item.valid_until) <= now) return '已过期';
  if (item.valid_from && Date.parse(item.valid_from) > now) return '尚未生效';
  return item.status === 'unknown' ? '未知' : item.status === 'missing' ? '未提供' : '已知';
}

function ObservationControls({ state, loadError, busy, changed }: {
  state: Observations | null; loadError: string | null; busy: boolean; changed: () => void;
}) {
  const [draft, setDraft] = useState<FactDraft | null>(null);
  const [forget, setForget] = useState<Observation | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const ticker = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(ticker);
  }, []);
  const locked = busy || pending;
  const current = state?.items.find(item => item.key === draft?.key);
  function field<K extends keyof FactDraft>(name: K, value: FactDraft[K]) {
    setDraft(old => old ? { ...old, [name]: value } : old);
  }
  function open(value: FactDraft) {
    setError(null); setConflict(false); setForget(null); setDraft(value);
  }
  async function write(path: string, method: 'PUT' | 'DELETE', body?: object, close = false) {
    if (locked) return;
    setPending(true); setError(null); setConflict(false);
    try {
      await request(path, { method, ...(body ? {
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      } : {}) });
      if (close) setDraft(null);
      setForget(null);
      changed();
    } catch (cause) {
      const collision = cause instanceof ApiError && cause.status === 409;
      setError(collision ? '已有新版本。已刷新列表，你的输入没有丢。' : explainError(cause).reason);
      setConflict(collision);
      if (collision) changed();
    } finally {
      setPending(false);
    }
  }
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft || locked || conflict) return;
    let value: ObservationValue = null;
    if (draft.status === 'known') {
      if (draft.valueType === 'boolean') value = draft.raw === 'true';
      else if (draft.valueType === 'number') {
        if (!draft.raw.trim() || !Number.isFinite(Number(draft.raw))) {
          setError('请输入有限数，或把状态改为未知。'); return;
        }
        value = Number(draft.raw);
      } else if (draft.valueType === 'string') value = draft.raw.trim() || null;
    }
    const { key, revision, label, text, status, enabled, unit, explanation, from, until } = draft;
    void write(OBSERVATIONS, 'PUT', { ...(key ? { key, expected_revision: revision } : {}),
      label, text, status, enabled, unit, explanation, value, valid_from: from.trim() || null,
      valid_until: until.trim() || null }, true);
  }
  if (!state && !loadError) return null;
  return <details className="tl-observations">
    <summary>管理作者观察</summary>
    <p>仅使用你明确保存的条目，不会扫描聊天或其他资料。停用会保留条目；忘掉会删除条目。</p>
    {loadError ? <p role="alert">{loadError} <button type="button" onClick={changed}>重试读取</button></p> : null}
    {error ? <p role="alert">{error}</p> : null}
    {state ? <>
      <button type="button" disabled={locked} onClick={() => open(NO_FACT)}>新增观察</button>
      {state.items.length ? <ul>{state.items.map(item => (
        <li key={item.key}>
          <span><strong>{item.label || item.text}</strong> · {factState(item, now)}
            {item.value !== null ? ` · ${valueLabel(item.value)}${item.unit ? ' ' + item.unit : ''}` : ''}
            {item.label && item.text ? ` · ${item.text}` : ''}
            {item.explanation ? ` · ${item.explanation}` : ''}
          </span>
          <span>
            <button type="button" disabled={locked} onClick={() => open(asDraft(item))}>纠正观察</button>
            <button type="button" disabled={locked} onClick={() => {
              setForget(null);
              const { key, revision, label, text, value, unit, explanation, status, valid_from, valid_until } = item;
              void write(OBSERVATIONS, 'PUT', { key, expected_revision: revision, label, text, value, unit,
                explanation, status, enabled: !item.enabled, valid_from, valid_until });
            }}>{item.enabled ? '停用观察' : '重新启用观察'}</button>
            <button type="button" disabled={locked} onClick={() => {
              setError(null); setConflict(false); setDraft(null); setForget(item);
            }}>忘掉观察</button>
          </span>
        </li>
      ))}</ul> : <p>还没有明确保存的观察。</p>}
      {forget ? <div>
        <p>确定忘掉「{forget.label || forget.text}」？这个条目会被删除。</p>
        <button type="button" disabled={locked || conflict} onClick={() => void write(
          `${OBSERVATIONS}/${encodeURIComponent(forget.key)}?expected_revision=${forget.revision}`, 'DELETE',
        )}>确认忘掉</button>
        <button type="button" disabled={locked} onClick={() => setForget(null)}>保留观察</button>
      </div> : null}
      {draft ? <form onSubmit={save}>
        <label>观察名称 <input maxLength={80} value={draft.label} onChange={e => field('label', e.target.value)} /></label>
        <label>一句话说明 <textarea maxLength={300} value={draft.text} onChange={e => field('text', e.target.value)} /></label>
        <label>已知程度 <select value={draft.status} onChange={e => field('status', e.target.value as FactDraft['status'])}>
          <option value="known">已知</option><option value="unknown">未知</option><option value="missing">未提供</option>
        </select></label>
        {draft.status === 'known' ? <>
          <label>值的类型 <select value={draft.valueType} onChange={e => {
            const valueType = e.target.value as FactDraft['valueType'];
            setDraft(old => old ? { ...old, valueType, raw: '' } : old);
          }}>
            <option value="none">只写一句话</option><option value="number">数字</option>
            <option value="boolean">是或否</option><option value="string">文字</option>
          </select></label>
          {draft.valueType === 'boolean' ? <label>观察值 <select required value={draft.raw} onChange={e => field('raw', e.target.value)}>
            <option value="">请选择</option><option value="false">否</option><option value="true">是</option>
          </select></label> : draft.valueType === 'none' ? null
            : <label>观察值 <input maxLength={300} value={draft.raw} onChange={e => field('raw', e.target.value)} /></label>}
          {draft.valueType !== 'none' ? <label>单位 <input maxLength={24} value={draft.unit}
            onChange={e => field('unit', e.target.value)} /></label> : null}
        </> : null}
        <label>含义 <input maxLength={160} value={draft.explanation} onChange={e => field('explanation', e.target.value)} /></label>
        <label>有效期开始（含时区，可留空） <input value={draft.from} placeholder="2026-12-25T08:00:00+08:00"
          onChange={e => field('from', e.target.value)} /></label>
        <label>有效期结束（含时区，可留空） <input value={draft.until} placeholder="2026-12-25T20:00:00+08:00"
          onChange={e => field('until', e.target.value)} /></label>
        {conflict && current && current.revision !== draft.revision ? <button type="button" onClick={() => {
          field('revision', current.revision); setError(null); setConflict(false);
        }}>已核对上方最新内容，用当前输入继续</button> : null}
        {conflict && !current && draft.key ? <button type="button" onClick={() => open({
          ...draft, key: undefined, revision: undefined,
        })}>保留输入为新观察</button> : null}
        <button type="submit" disabled={locked || conflict}>保存观察</button>
        <button type="button" disabled={locked} onClick={() => setDraft(null)}>关闭观察编辑</button>
      </form> : null}
    </> : null}
  </details>;
}

const label: Record<Opportunity['state'], string> = {
  consider: '待考虑', unknown: '待核实投递结果', sent: '平台已接受',
  delivered: '平台已送达', failed: '机会处理失败', closed: '机会已关闭',
};

export function AgendaControls({ day, timezone, onChange }: {
  day: string; timezone: string; onChange: () => void;
}) {
  const [controls, setControls] = useState<{ day: string; data: Controls } | null>(null);
  const [observations, setObservations] = useState<Observations | null>(null);
  const [observationsError, setObservationsError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [edit, setEdit] = useState<Edit | null>(null);
  const [busy, setBusy] = useState(false);
  const [refresh, bump] = useState(0);
  useEffect(() => {
    let active = true;
    void request<Controls>(`/v1/life/agenda-controls?date=${encodeURIComponent(day)}`)
      .then(async (data) => {
        if (!active) return;
        setControls({ day, data });
        try {
          const state = await request<Observations>(OBSERVATIONS);
          if (active) {
            setObservations({ ...state, items: state.items ?? [] });
            setObservationsError(null);
          }
        } catch (cause) {
          if (!active) return;
          if (cause instanceof ApiError && [403, 404].includes(cause.status)) {
            setObservations(null);
            setObservationsError(null);
          } else {
            setObservationsError(explainError(cause).reason);
          }
        }
      })
      .catch((cause) => {
        if (!active) return;
        setControls(null);
        setObservations(null);
        setObservationsError(null);
        if (!(cause instanceof ApiError && [403, 404].includes(cause.status))) {
          setError(explainError(cause).reason);
        }
      });
    return () => { active = false; };
  }, [day, refresh]);
  const data = controls?.day === day ? controls.data : null;
  const date = new Intl.DateTimeFormat('zh-CN', {
    timeZone: timezone, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
  const range = (entry: Entry) => `${date.format(new Date(entry.start))} 至 ${date.format(new Date(entry.end))}`;
  async function mutate(path: string, method: 'PATCH' | 'PUT', body: object) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await request(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      setEdit(null);
      bump((old) => old + 1);
      onChange();
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  }
  function change(group: Edit['group'], entry: Edit['entry'], body: object) {
    const expected = 'revision' in entry ? { revision: entry.revision }
      : { previous_start: entry.start, previous_end: entry.end };
    void mutate(`/v1/life/agenda-controls/${group}/${encodeURIComponent(entry.id)}`, 'PATCH', { ...body, ...expected });
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!edit) return;
    const fields = new FormData(event.currentTarget);
    change(edit.group, edit.entry, edit.mode === 'correct'
      ? { operation: 'correct', title: fields.get('title') }
      : { operation: 'move', start: fields.get('start'), end: fields.get('end') });
  }
  if (!data) return error ? <p role="alert">{error}</p> : null;
  return (
    <section data-testid="agenda-controls" aria-label="日程管理" className="tl-agenda-controls">
      {observations ? (
        <button type="button" disabled={busy} className="button button--small" onClick={() =>
          void mutate(`${OBSERVATIONS}/contact-pause`, 'PUT', {
            paused: !observations.contact_paused, expected_revision: observations.revision,
          })}>
          {observations.contact_paused ? '恢复日程主动联系' : '暂停日程主动联系'}
        </button>
      ) : null}
      {error ? <p role="alert">{error}</p> : null}
      <ObservationControls state={observations} loadError={observationsError} busy={busy}
        changed={() => bump(old => old + 1)} />
      {(['consider', 'unknown', 'sent', 'delivered', 'failed', 'closed'] as const).map((state) => {
        const items = data.opportunities.filter((item) => item.state === state);
        return items.length ? (
          <section data-testid={`agenda-${state}`} key={state}>
            <h3>{label[state]}</h3>
            <ul>{items.map((item) => (
              <li key={item.id}>
                <span>{item.label} · {range(item)} · 来源：{item.source}</span>
                {item.editable ? <span>
                  <button type="button" disabled={busy} onClick={() => setEdit({ group: 'opportunities', entry: item, mode: 'move' })}>改期</button>
                  <button type="button" disabled={busy} onClick={() => change('opportunities', item, { operation: 'cancel' })}>取消机会</button>
                </span> : null}
              </li>
            ))}</ul>
          </section>
        ) : null;
      })}
      {data.editable_segments.length ? (
        <details>
          <summary>管理未来安排</summary>
          <ul>{data.editable_segments.map((item) => (
            <li key={item.id}>
              <span>{item.title} · {range(item)} · 来源：{item.source}</span>
              <span>
                <button type="button" disabled={busy} onClick={() => setEdit({ group: 'segments', entry: item, mode: 'correct' })}>纠正标题</button>
                <button type="button" disabled={busy} onClick={() => setEdit({ group: 'segments', entry: item, mode: 'move' })}>改期</button>
                <button type="button" disabled={busy} onClick={() => change('segments', item, { operation: 'cancel' })}>取消安排</button>
              </span>
            </li>
          ))}</ul>
        </details>
      ) : null}
      {edit ? (
        <form onSubmit={submit} key={`${edit.mode}:${edit.entry.id}`}>
          {edit.mode === 'correct' && 'title' in edit.entry
            ? <label>正确标题 <input name="title" defaultValue={edit.entry.title} maxLength={120} required /></label>
            : <>
              <label>开始（含时区偏移） <input name="start" defaultValue={edit.entry.start} required /></label>
              <label>结束（含时区偏移） <input name="end" defaultValue={edit.entry.end} required /></label>
            </>}
          <button type="submit" disabled={busy}>保存修改</button>
          <button type="button" onClick={() => setEdit(null)}>关闭编辑</button>
        </form>
      ) : null}
    </section>
  );
}
