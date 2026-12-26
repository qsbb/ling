import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import type { LifeTimelineSegment } from '../types';
import { ApiError, request } from '../api';
import { explainError } from '../errors';
import { formatFullDayTimeInZone } from '../life/timelineModel';
import { practiceLocalMinute as parseLocalMinute } from '../privatePractice';
import { memoryTabHref } from '../memory/memoryHelpers';
import { privateSourcesChanged } from '../privateWorks';

type Entry = { id: string; start: string; end: string; source: string };
type Opportunity = Entry & {
  state: 'consider' | 'unknown' | 'sent' | 'delivered' | 'failed' | 'closed';
  label: string;
  editable: boolean;
  fixed_window?: boolean;
};
type Segment = Entry & { title: string; revision: number; parent_id?: string | null; parent_title?: string | null };
export type SegmentAction = (segment: LifeTimelineSegment) => ReactNode;
type Controls = { opportunities: Opportunity[]; editable_segments: Segment[] };
type Edit = { group: 'opportunities' | 'segments'; entry: Opportunity | Segment; mode: 'move' | 'correct' };

type ObservationValue = string | number | boolean | null;
type Observation = {
  key: string; revision: number; label: string; text: string; value: ObservationValue;
  unit: string; explanation: string; status: 'known' | 'unknown' | 'missing';
  enabled: boolean; valid_from: string | null; valid_until: string | null;
};
type Observations = {
  items: Observation[]; contact_paused: boolean; revision: number;
  autonomous_life_enabled?: boolean; autonomous_paused?: boolean;
};
type Reflection = {
  activity_id: string; kind: string; text: string;
  updated_at?: string | null; source_types?: string[];
};
type ReflectionDraft = { activityId: string; text: string };
type Motive = {
  id: string; revision: number; state: string;
  text?: string | null; tension?: string | null;
  updated_at?: string | null; source_types?: string[];
};
type CreationOptions = {
  autonomous_life: boolean; motives: boolean; automatic_memory: boolean; records_on_request?: boolean;
  reflection: boolean; action: boolean; ongoing: boolean; workshop: boolean;
};
type Motives = { enabled: boolean; items: Motive[]; creation?: CreationOptions };
const MOTIVES = '/v1/life/motives';
const REFLECTION = '/v1/life/reflection';

function accessDenied(cause: unknown) {
  return cause instanceof ApiError && [401, 403, 404].includes(cause.status);
}

function CreationStatus({ options, paused }: { options: CreationOptions; paused?: boolean }) {
  if (!options.autonomous_life || !options.motives || !options.automatic_memory) {
    return <details className="tl-private-reflection">
      <summary>如何从独处时的想法开始创作</summary>
      {(!options.autonomous_life || !options.motives) && <p>部署者可将{' '}
        {!options.autonomous_life && <code>LING_AUTONOMOUS_LIFE_ENABLED</code>}
        {!options.autonomous_life && !options.motives && ' 和 '}
        {!options.motives && <code>LING_LIFE_MOTIVES_ENABLED</code>}
        {' '}设为 1，让 API 和工作进程加载新配置。</p>}
      {!options.automatic_memory && <p>
        {options.records_on_request
          ? '当前的经历记忆只允许按需查阅原记录，无法自动取用旧想法创作。'
          : options.records_on_request === false
            ? '「每轮最多带入的旧记忆」已设为 0，自动召回已关闭。'
            : '当前记忆设置不允许自动保留或回想经历。'}
        {' '}<a className="link-button" href={memoryTabHref('settings')}>查看学习设置</a>
      </p>}
      <p>创作不需要开启日程主动联系。</p>
    </details>;
  }
  if (paused) return <p>自主生活已暂停。恢复后，她可以再考虑自己的创作。</p>;
  const destinations = [
    options.ongoing && '发起持续事项',
    options.workshop && '试写一份私稿',
  ].filter(Boolean);
  return <>
    {!options.reflection && <p>自主反思模型未启用或不可用，暂时无法在空档留下新想法。</p>}
    {!options.action ? <p>自主行为模型未启用或不可用，暂时无法开始创作。</p>
      : !destinations.length ? <p>开启持续事项或配置可写的服务器私有作品区后，她就能动笔。</p>
      : <p>{options.reflection && '她可以在空档留下想法。'}日程开始时，她可以选择{destinations.join('或')}，也可以略过。</p>}
    {options.workshop && <p>保存的私稿可在「日记与创作」中查看。</p>}
  </>;
}

function MotiveControls({ timezone, paused }: { timezone: string; paused?: boolean }) {
  const [data, setData] = useState<Motives | null>(null);
  const [draft, setDraft] = useState<{ id: string; revision: number; text: string; tension: string; tensionEdited: boolean } | null>(null);
  const [remove, setRemove] = useState<Motive | null>(null);
  const [pending, setPending] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refresh, bump] = useState(0);
  const [refreshing, setRefreshing] = useState(false);

  function eraseEditor() {
    setDraft(null); setRemove(null); setConflict(false);
  }
  useEffect(() => {
    let active = true;
    const abort = new AbortController();
    void request<Motives>(MOTIVES, { signal: abort.signal, cache: 'no-store' }).then(current => {
      if (!active) return;
      setRefreshing(false);
      if (typeof current?.enabled !== 'boolean' || !Array.isArray(current.items)) {
        setData(null); eraseEditor(); setError(null);
        return;
      }
      const items = current.enabled ? current.items.filter(item => item
        && (item.state === 'active' || item.state === 'shelved')
        && typeof item.text === 'string' && Boolean(item.text.trim())
        && typeof item.id === 'string' && Number.isInteger(item.revision)) : [];
      setData({ enabled: current.enabled, items, creation: current.creation });
      setDraft(old => old && items.some(item => item.id === old.id) ? old : null);
    }).catch(cause => {
      if (!active) return;
      setRefreshing(false);
      setData(null);
      if (accessDenied(cause)) {
        eraseEditor(); setError(null);
      } else {
        setError('暂时无法读取动机。');
      }
    });
    return () => { active = false; abort.abort(); };
  }, [refresh]);

  async function write(id: string, revision: number, content?: { text: string; tension?: string | null }) {
    if (pending || refreshing || !data || conflict || !data.items.some(item => item.id === id && item.revision === revision)) return;
    setPending(true); setError(null);
    const path = `${MOTIVES}/${encodeURIComponent(id)}`;
    try {
      if (content !== undefined) {
        await request(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ expected_revision: revision, ...content }) });
      } else {
        await request(`${path}?expected_revision=${revision}`, { method: 'DELETE' });
      }
      eraseEditor(); setRefreshing(true); bump(old => old + 1);
    } catch (cause) {
      setRemove(null);
      if (cause instanceof ApiError && [404, 409].includes(cause.status)) {
        setData(null); setConflict(content !== undefined);
        setError(content === undefined ? '这次没有清除动机。请核对最新状态后再决定。'
          : '动机已更新或不再可见。若仍可见，请核对后再保存。');
        bump(old => old + 1);
      } else if (accessDenied(cause)) {
        setData(null); eraseEditor();
      } else {
        setError(content === undefined ? '未能清除这条动机。' : '未能保存这条动机。');
      }
    } finally {
      privateSourcesChanged();
      setPending(false);
    }
  }

  const status = data?.creation && <CreationStatus options={data.creation} paused={paused} />;
  if (data?.enabled === false && !error) return status ?? null;
  if (!data?.enabled && !error) return null;
  const editing = data?.items.find(item => item.id === draft?.id);
  const date = new Intl.DateTimeFormat('zh-CN', { timeZone: timezone, dateStyle: 'short', timeStyle: 'short' });
  return <details className="tl-private-reflection" data-testid="private-motives">
    <summary>保留的动机（仅你可见）</summary>
    {status}
    {error ? <p role="alert">{error}
      {!data && error === '暂时无法读取动机。' ? <> <button type="button" onClick={() => {
        setError(null); bump(old => old + 1);
      }}>重试读取动机</button></> : null}
    </p> : null}
    {refreshing ? <p>正在读取最新动机。</p> : null}
    {!refreshing && data?.enabled && !data.items.length ? <p>没有可查看的动机。</p> : null}
    {!refreshing && data?.items.length ? <ul>{data.items.map(item => <li key={item.id}>
      <strong>{item.state === 'shelved' ? '暂放' : '仍在意'}</strong>：{item.text}
      {typeof item.tension === 'string' && item.tension.trim() ? <p>牵挂：{item.tension}</p> : null}
      {item.updated_at && Number.isFinite(Date.parse(item.updated_at)) ? <p>
        更新时间：<time dateTime={item.updated_at}>{date.format(new Date(item.updated_at))}</time>
      </p> : null}
      {Array.isArray(item.source_types) && item.source_types.length ? <p>来源类型：{item.source_types.join('、')}</p> : null}
      {!draft && !remove ? <div className="tl-reflection-actions">
        <button type="button" disabled={pending} onClick={() => {
          setError(null); setConflict(false); setDraft({
            id: item.id, revision: item.revision, text: item.text ?? '',
            tension: typeof item.tension === 'string' ? item.tension : '', tensionEdited: false,
          });
        }}>纠正动机</button>
        <button type="button" disabled={pending} onClick={() => {
          setError(null); setConflict(false); setRemove(item);
        }}>清除动机</button>
      </div> : null}
      {remove?.id === item.id ? <div>
        <p>确定清除这条动机？依赖它的私人作品将停止展示和续写。</p>
        <div className="tl-reflection-actions">
          <button type="button" disabled={pending || remove.revision !== item.revision}
            onClick={() => void write(remove.id, remove.revision)}>确认清除动机</button>
          <button type="button" disabled={pending} onClick={() => setRemove(null)}>取消清除动机</button>
        </div>
      </div> : null}
    </li>)}</ul> : null}
    {draft && editing ? <form onSubmit={event => {
      event.preventDefault();
      if (draft.text.trim()) void write(draft.id, draft.revision, {
        text: draft.text.trim(),
        ...(draft.tensionEdited ? { tension: draft.tension.trim() || null } : {}),
      });
    }}>
      <label>修正动机内容 <input required maxLength={320} value={draft.text} onChange={event => {
        const value = event.target.value;
        setDraft(old => old ? { ...old, text: value } : old);
      }} /></label>
      <label>牵挂说明（可留空） <input maxLength={180} value={draft.tension} onChange={event => {
        const value = event.target.value;
        setDraft(old => old ? { ...old, tension: value, tensionEdited: true } : old);
      }} /></label>
      {conflict ? <button type="button" onClick={() => {
        setDraft({
          ...draft, revision: editing.revision,
          tension: draft.tensionEdited ? draft.tension : typeof editing.tension === 'string' ? editing.tension : '',
        });
        setConflict(false); setError(null);
      }}>已核对最新动机，保留我的输入</button> : null}
      <button type="submit" disabled={pending || conflict || editing.revision !== draft.revision || !draft.text.trim()}>
        保存动机
      </button>
      <button type="button" disabled={pending} onClick={() => {
        eraseEditor(); setError(null);
      }}>取消纠正动机</button>
    </form> : null}
  </details>;
}

function ReflectionControls({ timezone }: { timezone: string }) {
  const [note, setNote] = useState<Reflection | null>(null);
  const [available, setAvailable] = useState(false);
  const [draft, setDraft] = useState<ReflectionDraft | null>(null);
  const [clearId, setClearId] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [needsRead, setNeedsRead] = useState(false);
  const [refresh, bump] = useState(0);

  useEffect(() => {
    let active = true;
    const abort = new AbortController();
    void request<Reflection | null>(REFLECTION, { signal: abort.signal, cache: 'no-store' }).then(current => {
      if (!active) return;
      setNote(current); setAvailable(true); setNeedsRead(false);
      if (!current || ['deferred', 'dropped'].includes(current.kind)) {
        setDraft(null); setConflict(false);
      }
    }).catch(cause => {
      if (!active) return;
      setNote(null); setAvailable(false);
      setClearId(null);
      if (accessDenied(cause)) {
        setError(null); setDraft(null); setConflict(false);
      } else {
        setError('暂时无法读取个人理解。');
      }
    });
    return () => { active = false; abort.abort(); };
  }, [refresh]);

  async function change(mode: 'edit' | 'clear', expectedId: string, draftText?: string) {
    if (pending || needsRead || conflict || note?.activity_id !== expectedId) return;
    setPending(true); setError(null);
    try {
      const current = await request<Reflection | null>(mode === 'edit' ? REFLECTION : REFLECTION + '/clear', {
        method: mode === 'edit' ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_activity_id: expectedId, ...(mode === 'edit' ? { text: draftText } : {}) }),
      });
      setNote(mode === 'edit' ? current : null); setDraft(null); setClearId(null);
    } catch (cause) {
      setClearId(null);
      if (accessDenied(cause)) {
        setNote(null); setAvailable(false); setDraft(null); setConflict(false);
      } else if (cause instanceof ApiError && cause.status === 409) {
        setError(mode === 'edit'
          ? '个人理解有新版本。请核对最新内容后再保存，你的输入仍在。'
          : '个人理解有新版本，没有清除任何内容。请核对后再决定。');
        setConflict(mode === 'edit');
        setNote(null); setNeedsRead(true); bump(old => old + 1);
      } else {
        setError(mode === 'edit' ? '未能保存个人理解。' : '未能清除个人理解。');
      }
    } finally {
      privateSourcesChanged();
      setPending(false);
    }
  }

  if (!available && !error) return null;
  const unavailableNote = note && ['deferred', 'dropped'].includes(note.kind);
  const timestamp = note?.updated_at && Number.isFinite(Date.parse(note.updated_at))
    ? new Intl.DateTimeFormat('zh-CN', {
      timeZone: timezone, dateStyle: 'short', timeStyle: 'short',
    }).format(new Date(note.updated_at)) : null;
  const sourceTypes = note?.source_types;
  return <details className="tl-private-reflection" data-testid="private-reflection">
    <summary>个人理解（仅你可见）</summary>
    {error ? <p role="alert">{error}{!available ? <> <button type="button" onClick={() => {
      setError(null); bump(old => old + 1);
    }}>重试读取个人理解</button></> : null}</p> : null}
    {available && !needsRead && !note ? <p>没有可查看的个人理解。</p> : null}
    {note && unavailableNote ? <p>{note.kind === 'deferred'
      ? '这次暂缓形成个人理解。' : '这次没有保留个人理解。'}</p> : null}
    {note && !unavailableNote ? <>
      <p>{note.kind === 'question' ? '保留的问题' : '保留的个人理解'}：{note.text}</p>
      {timestamp ? <p>更新时间：<time dateTime={note.updated_at ?? undefined}>{timestamp}</time></p> : null}
      {sourceTypes?.length ? <p>来源类型：{sourceTypes.join('、')}</p> : null}
      {!draft && !clearId ? <div className="tl-reflection-actions">
        <button type="button" disabled={pending || needsRead} onClick={() => {
          setError(null); setDraft({ activityId: note.activity_id, text: note.text });
        }}>纠正个人理解</button>
        <button type="button" disabled={pending || needsRead} onClick={() => {
          setError(null); setClearId(note.activity_id);
        }}>清除个人理解</button>
      </div> : null}
      {clearId ? <div>
        <p>确定清除这条个人理解？依赖它的私人作品将停止展示和续写。</p>
        <div className="tl-reflection-actions">
          <button type="button" disabled={pending || clearId !== note.activity_id}
            onClick={() => void change('clear', clearId)}>确认清除</button>
          <button type="button" disabled={pending} onClick={() => setClearId(null)}>取消清除</button>
        </div>
      </div> : null}
    </> : null}
    {draft && available ? <form onSubmit={event => {
      event.preventDefault();
      if (draft.text.trim()) void change('edit', draft.activityId, draft.text.trim());
    }}>
      <label>修正内容 <textarea value={draft.text} maxLength={320} required onChange={event => {
        const text = event.target.value;
        setDraft(old => old ? { ...old, text } : old);
      }} /></label>
      {conflict && note && !unavailableNote && !needsRead ? <button type="button" onClick={() => {
        setDraft({ ...draft, activityId: note.activity_id }); setConflict(false); setError(null);
      }}>已核对最新内容，保留我的输入</button> : null}
      <button type="submit" disabled={pending || conflict || needsRead || !draft.text.trim()
        || draft.activityId !== note?.activity_id}>保存个人理解</button>
      <button type="button" disabled={pending} onClick={() => {
        setDraft(null); setConflict(false); setError(null);
      }}>取消纠正</button>
    </form> : null}
  </details>;
}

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
      privateSourcesChanged();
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

export function AgendaControls({ day, timezone, dayOnly, onChange, children }: {
  day: string; timezone: string; dayOnly: boolean; onChange: () => void;
  children?: (segmentAction?: SegmentAction) => ReactNode;
}) {
  const future = useRef<HTMLDetailsElement>(null);
  const contacts = useRef<HTMLDivElement>(null);
  const editForm = useRef<HTMLFormElement>(null);
  const [controls, setControls] = useState<{ day: string; data: Controls } | null>(null);
  const [loadedObservations, setObservations] = useState<Observations | null>(null);
  const observations = dayOnly ? null : loadedObservations;
  const [observationsError, setObservationsError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [edit, setEdit] = useState<Edit | null>(null);
  const [busy, setBusy] = useState(false);
  const [refresh, bump] = useState(0);
  useEffect(() => {
    let active = true;
    void request<Controls>(`/v1/life/agenda-controls?date=${encodeURIComponent(day)}`, { cache: 'no-store' })
      .then(async (data) => {
        if (!active) return;
        // A stale proxy can return HTTP 200 with an unrelated body. It is not an owner grant.
        if (!Array.isArray(data?.opportunities) || !Array.isArray(data?.editable_segments)) {
          setControls(null);
          setObservations(null);
          setObservationsError(null);
          return;
        }
        setControls({ day, data });
        if (dayOnly) return;
        try {
          const state = await request<Observations>(OBSERVATIONS, { cache: 'no-store' });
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
  }, [day, refresh, dayOnly]);
  const data = controls?.day === day ? controls.data : null;
  useEffect(() => {
    if (!edit) return;
    editForm.current?.scrollIntoView?.({block: 'center'});
    editForm.current?.querySelector('input')?.focus({preventScroll: true});
  }, [edit]);
  const date = new Intl.DateTimeFormat('zh-CN', {
    timeZone: timezone, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
  const range = (entry: Entry) => `${date.format(new Date(entry.start))} 至 ${date.format(new Date(entry.end))}`;
  async function mutate(path: string, method: 'PATCH' | 'PUT', body: object, refreshOnConflict = false) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await request(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      setEdit(null);
      bump((old) => old + 1);
      onChange();
    } catch (cause) {
      if (refreshOnConflict && cause instanceof ApiError && cause.status === 409) {
        setObservations(null);
        setError('设置已在别处更新，正在刷新。请核对后再操作。');
        bump(old => old + 1);
      } else {
        setError(explainError(cause).reason);
      }
    } finally {
      setBusy(false);
    }
  }
  function change(group: Edit['group'], entry: Edit['entry'], body: object) {
    const expected = 'revision' in entry ? { revision: entry.revision }
      : { previous_start: entry.start, previous_end: entry.end };
    void mutate(`/v1/life/agenda-controls/${group}/${encodeURIComponent(entry.id)}`, 'PATCH', { ...body, ...expected });
  }
  const local = (iso: string) => formatFullDayTimeInZone(iso, timezone).replace(' ', 'T');
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!edit) return;
    const fields = new FormData(event.currentTarget);
    if (edit.mode === 'correct') {
      change(edit.group, edit.entry, { operation: 'correct', title: fields.get('title') });
      return;
    }
    // 未改动的一端保留原精度和夏令时偏移。
    const read = (key: 'start' | 'end') => {
      const value = String(fields.get(key));
      return value === local(edit.entry[key]) ? edit.entry[key] : parseLocalMinute(value, timezone).iso;
    };
    try {
      const start = read('start'), end = read('end');
      if (Date.parse(start) >= Date.parse(end)) return setError('结束时间须晚于开始时间。');
      change(edit.group, edit.entry, { operation: 'move', start, end });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '请核对开始和结束时间。');
    }
  }
  function reveal(element?: HTMLElement | null) {
    element?.scrollIntoView?.({ block: 'center' });
    element?.focus({preventScroll: true});
  }
  const segmentAction: SegmentAction = segment => {
    if (!data) return null;
    if (segment.managed_by === 'contact') {
      return data.opportunities.length ? <button type="button" className="link-button tl-manage"
        onClick={() => reveal(contacts.current)}>查看联系机会</button> : null;
    }
    const direct = data.editable_segments.find(item => item.id === segment.segment_id);
    const item = direct ?? data.editable_segments.find(item => item.parent_id === segment.segment_id);
    if (!item) return null;
    return <button type="button" className="link-button tl-manage" onClick={() => {
      if (!future.current) return;
      future.current.open = true;
      const entries = future.current.querySelectorAll<HTMLElement>('[data-edit-id]');
      reveal(Array.from(entries).find(element => element.dataset.editId === item.id));
    }}>{direct ? item.parent_id ? '调整这一步' : '调整这项安排' : '调整后续步骤'}</button>;
  };
  return <>
    {children?.(data ? segmentAction : undefined)}
    {!data ? error && <p role="alert">{error}</p> :
    <section data-testid="agenda-controls" aria-label="日程管理" className="tl-agenda-controls">
      {observations ? (
        <button type="button" disabled={busy} className="button button--small" onClick={() =>
          void mutate(`${OBSERVATIONS}/contact-pause`, 'PUT', {
            paused: !observations.contact_paused, expected_revision: observations.revision,
          })}>
          {observations.contact_paused ? '恢复日程主动联系' : '暂停日程主动联系'}
        </button>
      ) : null}
      {observations?.autonomous_life_enabled === true && typeof observations.autonomous_paused === 'boolean' ? (
        <button type="button" disabled={busy} className="button button--small" onClick={() =>
          void mutate(`${OBSERVATIONS}/autonomous-pause`, 'PUT', {
            paused: !observations.autonomous_paused, expected_revision: observations.revision,
          }, true)}>
          {observations.autonomous_paused ? '恢复自主生活' : '暂停自主生活'}
        </button>
      ) : observations?.autonomous_life_enabled === false ? <p>自主生活当前未启用。</p> : null}
      {!edit && error ? <p role="alert">{error}</p> : null}
      {!dayOnly && <>
        <ReflectionControls timezone={timezone} />
        <MotiveControls timezone={timezone} paused={observations?.autonomous_paused} />
        <ObservationControls state={observations} loadError={observationsError} busy={busy}
          changed={() => bump(old => old + 1)} />
      </>}
      {data.opportunities.length > 0 && <div ref={contacts} tabIndex={-1}>
      {(['consider', 'unknown', 'sent', 'delivered', 'failed', 'closed'] as const).map((state) => {
        const items = data.opportunities.filter((item) => item.state === state);
        return items.length ? (
          <section data-testid={`agenda-${state}`} key={state}>
            <h3>{label[state]}</h3>
            <ul>{items.map((item) => (
              <li key={item.id}>
                <span>{item.label} · {range(item)} · 来源：{item.source}</span>
                {item.editable ? <span>
                  {!item.fixed_window && <button type="button" disabled={busy}
                    onClick={() => setEdit({ group: 'opportunities', entry: item, mode: 'move' })}>改期</button>}
                  <button type="button" disabled={busy} onClick={() => change('opportunities', item, { operation: 'cancel' })}>取消机会</button>
                </span> : null}
              </li>
            ))}</ul>
          </section>
        ) : null;
      })}
      </div>}
      {data.editable_segments.length ? (
        <details ref={future}>
          <summary>管理未来安排</summary>
          <ul>{data.editable_segments.map((item) => (
            <li key={item.id} data-edit-id={item.id} tabIndex={-1}>
              <span>{item.parent_title && <small>{item.parent_title} · 仅调整尚未开始的步骤</small>}
                {item.title} · {range(item)} · {item.source}</span>
              <span>
                <button type="button" disabled={busy} onClick={() => setEdit({ group: 'segments', entry: item, mode: 'correct' })}>纠正标题</button>
                <button type="button" disabled={busy} onClick={() => setEdit({ group: 'segments', entry: item, mode: 'move' })}>改期</button>
                <button type="button" disabled={busy} onClick={() => change('segments', item, { operation: 'cancel' })}>{item.parent_id ? '取消这一步' : '取消安排'}</button>
              </span>
            </li>
          ))}</ul>
        </details>
      ) : null}
      {edit ? (
        <form ref={editForm} onInput={() => setError(null)} onSubmit={submit} key={`${edit.mode}:${edit.entry.id}`}>
          <strong>{'title' in edit.entry ? edit.entry.title : edit.entry.label}</strong>
          {'parent_id' in edit.entry && edit.entry.parent_id && <p>
            这一步只能在「{edit.entry.parent_title || '原安排'}」内调整，已开始的部分会保留。
          </p>}
          {edit.mode === 'correct' && 'title' in edit.entry
            ? <label>正确标题 <input name="title" className="field__input" defaultValue={edit.entry.title} maxLength={120} required /></label>
            : <>
              <label>开始（{timezone}）<input name="start" className="field__input" type="datetime-local" defaultValue={local(edit.entry.start)} required /></label>
              <label>结束（{timezone}）<input name="end" className="field__input" type="datetime-local" defaultValue={local(edit.entry.end)} required /></label>
            </>}
          {error && <p role="alert">{error}</p>}
          <button type="submit" disabled={busy}>保存修改</button>
          <button type="button" onClick={() => setEdit(null)}>关闭编辑</button>
        </form>
      ) : null}
    </section>}
  </>;
}
