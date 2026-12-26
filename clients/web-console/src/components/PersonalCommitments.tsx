
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError } from '../api';
import { explainError } from '../errors';
import type { PersonalCommitment } from '../types';
import { formatFullDayTimeInZone } from '../life/timelineModel';
import {
  canCancelCommitment, commitmentKind, commitmentStatus, commitmentZone, newCommitmentTime,
} from '../life/commitments';

type Action = 'move' | 'cancel';
type Edit = {item: PersonalCommitment; action: Action};

function CommitmentEditor({edit, busy, save, close, local}: {
  local: string | null; edit: Edit; busy: boolean; save: (edit: Edit, dueAt?: string) => void; close: () => void;
}) {
  const {item, action} = edit;
  const [error, setError] = useState('');
  const [preview, setPreview] = useState('');
  const move = action === 'move';
  const reserved = (item.duration_minutes ?? 0) > 0;
  function previewLocal(wall: string) {
    if (!local || local === item.timezone) return;
    try { setPreview(formatFullDayTimeInZone(newCommitmentTime(item, wall), local)); }
    catch { setPreview(''); }
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    try {
      const value = String(new FormData(event.currentTarget).get('due') ?? '');
      save(edit, move ? newCommitmentTime(item, value) : undefined);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '请核对新的日期和时间。');
    }
  }
  return <form className="personal-due__edit" onSubmit={submit} onInput={() => setError('')}>
    {move ? <label className="field">
      <span className="field__label">新时间（{item.timezone}）</span>
      <input type="datetime-local" className="field__input" name="due" required disabled={busy} autoFocus
        onChange={event => previewLocal(event.target.value)}
        defaultValue={formatFullDayTimeInZone(item.due_at, item.timezone).replace(' ', 'T')} />
      {preview && <span className="field__label">对应 {preview} · {local}</span>}
    </label> : <p>{reserved ? '将取消剩余预留时间，已经发出的提醒会保留。'
      : '取消后不能再改期。'}</p>}
    {error && <p role="alert">{error}</p>}
    <div className="personal-due__actions">
      <button type="submit" className="button button--primary button--small" disabled={busy}>
        {busy ? '保存中…' : move ? '保存改期' : '确认取消'}
      </button>
      <button type="button" className="button button--small" disabled={busy} onClick={close}>返回</button>
    </div>
  </form>;
}

function CommitmentList({timezone}: {timezone?: string}) {
  const [items, setItems] = useState<PersonalCommitment[]>();
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<Edit>();
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const sequence = useRef(0);
  const read = useCallback(async (notice = '') => {
    const current = ++sequence.current;
    setBusy(true);
    setItems(undefined);
    setEditing(undefined);
    setMessage(notice);
    setError('');
    try {
      const result = await api.personalCommitments();
      if (!Array.isArray(result?.commitments)) throw new Error('提醒记录读取失败。');
      if (current === sequence.current) setItems(result.commitments);
    } catch (cause) {
      if (current === sequence.current) setError(explainError(cause).reason);
    } finally {
      if (current === sequence.current) setBusy(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    queueMicrotask(() => { if (active) void read(); });
    return () => { active = false; ++sequence.current; };
  }, [read]);

  async function save({item, action}: Edit, dueAt = '') {
    if (busy || (action === 'move' && !dueAt)) return;
    const current = ++sequence.current;
    setBusy(true);
    setError('');
    try {
      if (action === 'move') {
        const result = await api.rescheduleCommitment(item, dueAt);
        if (result.commitment_id !== item.commitment_id || Date.parse(result.due_at) !== Date.parse(dueAt)) {
          throw new Error('改期结果待核对');
        }
      } else {
        if (!canCancelCommitment(item, Date.now())) return void read('预留时间已结束，请核对记录。');
        const result = await api.cancelCommitment(item);
        if (result.commitment_id !== item.commitment_id || result.state !== 'cancelled') {
          throw new Error('取消结果待核对');
        }
      }
      if (current === sequence.current) await read(action === 'move' ? '已保存改期。' : '已取消这项安排。');
    } catch (cause) {
      if (current !== sequence.current) return;
      if (cause instanceof ApiError && [409, 403, 404].includes(cause.status)) {
        await read(cause.status === 409 ? '记录已变更，请核对最新时间和状态。' : '这项安排已不可用。');
      } else if (cause instanceof ApiError && cause.status === 422) {
        setError(explainError(cause).reason);
        setBusy(false);
      } else {
        await read('未收到保存结果，请核对最新记录后再决定是否重试。');
      }
    }
  }

  function edit(value?: Edit) {
    if (value?.action === 'cancel' && !canCancelCommitment(value.item, Date.now())) {
      void read('预留时间已结束，请核对记录。');
      return;
    }
    setEditing(value);
    setError('');
    setMessage('');
  }
  const now = Date.now();
  const local = commitmentZone(timezone);
  const pending: PersonalCommitment[] = [];
  const history: PersonalCommitment[] = [];
  for (const item of items ?? []) {
    const finished = ['cancelled', 'delivered', 'missed', 'undeliverable'].includes(item.state)
      && !canCancelCommitment(item, now) && item !== editing?.item;
    (finished ? history : pending).push(item);
  }

  function row(item: PersonalCommitment) {
    const zone = commitmentZone(item.timezone);
    const primary = zone || 'UTC';
    const due = formatFullDayTimeInZone(item.due_at, primary);
    const canMove = !!due && !!zone && item.state === 'active';
    const canCancel = canCancelCommitment(item, now);
    return <li key={item.commitment_id}>
      <div className="personal-due__line">
        <div className="personal-due__copy">
          <strong>{item.text}</strong>
          <time dateTime={item.due_at}>{due ? due + ' · ' + primary : '时间待核实'}</time>
          {local && local !== primary && due && <span>你的时区 · {formatFullDayTimeInZone(item.due_at, local)} · {local}</span>}
          {!zone && <span>原时区无法识别，暂不能改期。</span>}
          <span>{commitmentKind(item.duration_minutes)} · {commitmentStatus(item)}</span>
        </div>
        {canCancel && !editing && <div className="personal-due__actions">
          {canMove && <button type="button" className="button button--small" disabled={busy}
            onClick={() => edit({item, action:'move'})}>改期</button>}
          <button type="button" className="button button--small" disabled={busy}
            onClick={() => edit({item, action:'cancel'})}>{item.duration_minutes === 0 ? '取消提醒' : '取消约定'}</button>
        </div>}
      </div>
      {editing?.item === item && <>
        <CommitmentEditor edit={editing} local={local} save={save} close={() => edit()} busy={busy} />
        {error && <p role="alert">{error}</p>}
      </>}
    </li>;
  }

  return <div className="personal-due__body">
    <div className="personal-due__line">
      <p>在网页私聊里写明日期和时间即可新增提醒，如「2035-04-03 19:30 提醒我带伞」。</p>
      {!editing && <button type="button" className="button button--small" disabled={busy}
        onClick={() => void read()}>{busy ? '读取中…' : error ? '重试' : '刷新'}</button>}
    </div>
    {message && <p role="status">{message}</p>}
    {error && !editing && <p role="alert">{error}</p>}
    {items && (pending.length ? <ul aria-label="当前记录">{pending.map(row)}</ul>
      : <p>目前没有待处理的提醒或约定。</p>)}
    {!!history.length && <details>
      <summary>过往记录（{history.length}）</summary>
      <ul>{history.reverse().map(row)}</ul>
    </details>}
  </div>;
}

export function PersonalCommitments({timezone}: {timezone?: string}) {
  const [open, setOpen] = useState(false);
  return <details className="personal-due" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{open ? '收起记录' : '查看、改期或取消'}</summary>
    {open && <CommitmentList timezone={timezone} />}
  </details>;
}
