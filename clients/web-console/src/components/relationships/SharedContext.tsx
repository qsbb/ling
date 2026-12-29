import { useEffect, useRef, useState } from 'react';
import { ApiError, type RelationshipGroup } from '../../api';
import { explainError } from '../../errors';
import { groupSessions, type AuthorContext, type GroupField, type GroupFields } from '../../groupSessions';
import { BinaryChoice } from '../EditorControls';

const fields = ['relationship', 'impression', 'advice'] as const;
const labels: Record<GroupField, string> = { relationship: '关系背景', impression: '最初的印象', advice: '群聊背景' };

function Compare({ context, close, save }: {
  context: AuthorContext; close: () => void; save: (result: AuthorContext) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [current, update] = useState(context);
  const [draft, edit] = useState<GroupFields>(context.shared);
  const [error, fail] = useState('');
  const [busy, pending] = useState(false);
  const [stale, expired] = useState(false);
  const [preview, confirm] = useState(false);
  const changed = fields.filter(key => draft[key] !== current.shared[key]);
  const cancel = () => {
    if (!busy && (!changed.length || window.confirm('关闭会丢弃还没保存的共享设定，继续关闭？'))) close();
  };
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);
  async function submit() {
    if (busy) return;
    if (!preview && !stale) {
      confirm(true);
      return;
    }
    fail('');
    pending(true);
    try {
      if (stale) {
        const result = await groupSessions.context(current.group, current.window, new AbortController().signal);
        update(result);
        edit(result.shared);
        expired(false);
        confirm(false);
      } else save(await groupSessions.saveContext(current, draft));
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        expired(true);
        fail('接入、人设或设定已变化。请先复制需要保留的草稿，再重新核对。');
      } else fail(explainError(e).reason);
    } finally { pending(false); }
  }
  return <dialog className="group-compare" aria-labelledby="group-compare-heading" ref={dialog}
    onCancel={e => { e.preventDefault(); cancel(); }}>
    <header><h2 id="group-compare-heading">{preview ? '核对共享设定' : '对照各号设定'}</h2>
      <button className="btn btn--ghost" type="button" onClick={cancel} disabled={busy}>关闭</button></header>
    <div className="group-compare__body" key={preview ? 'preview' : 'edit'}>
      <p>在「{current.persona}」人设下，本群现在和以后接入的账号都会使用共享内容。保留每个账号的原值，可随时恢复。</p>
      {fields.map(key => <section key={key} aria-label={labels[key]}>
        <div className="group-compare__row">
          <strong>{labels[key]}</strong>
          {!preview && <BinaryChoice label={labels[key] + '适用范围'} options={['各号独立', '全群共享']}
            value={draft[key] !== null} disabled={busy} onChange={share => edit({
              ...draft, [key]: share ? (current.shared[key] ?? '') : null,
            })} />}
        </div>
        {preview ? <p>{draft[key] === null ? '按各号原值' : draft[key]?.trim() || '全部清空，保留各号原值'}
          {!changed.includes(key) && '（未改动）'}</p> : <>
          {current.accounts.map(row => <div className="group-compare__original" key={row.window}>
            <div><small>{row.receiver} · {row.instance}</small><p>{row[key] || '未填写'}</p></div>
            {row[key] && <button type="button" className="btn btn--ghost"
              aria-label={'采用 ' + row.receiver + ' 的' + labels[key]}
              disabled={busy || draft[key] === row[key]} onClick={() => edit({ ...draft, [key]: row[key] })}>采用</button>}
          </div>)}
          {draft[key] !== null && <label className="field">
            <span>共享{labels[key]}</span>
            <textarea aria-label={'共享' + labels[key]} className="field__input field__textarea" rows={2} value={draft[key] ?? ''}
              maxLength={key === 'advice' ? 400 : 280} placeholder="留空会清空本项的实际内容"
              onChange={e => edit({ ...draft, [key]: e.target.value })} disabled={busy} />
          </label>}
        </>}
      </section>)}
    </div>
    <footer className="relationship-save">
      {error && <p role="alert">{error}</p>}
      {preview && <button className="btn" type="button" disabled={busy} onClick={() => confirm(false)}>返回修改</button>}
      <button className="btn btn--primary" type="button" disabled={busy || (!changed.length && !stale)} onClick={() => void submit()}>
        {stale ? '丢弃草稿并重新读取' : preview ? '保存共享设定' : '核对改动'}
      </button>
    </footer>
  </dialog>;
}

export function SharedContext({ groupId, current, sources, select }: {
  groupId: string; current: RelationshipGroup; sources: RelationshipGroup[]; select: (id: string) => void;
}) {
  const [context, setContext] = useState<AuthorContext | null>(null);
  const [modal, open] = useState<AuthorContext | null>(null);
  const [error, fail] = useState('');
  const [busy, loading] = useState(false);
  const [saved, done] = useState(false);
  const [request, read] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    loading(true); fail('');
    void groupSessions.context(groupId, current.id, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setContext(result);
      if (request > 0) open(result);
    }).catch(e => { if (!controller.signal.aborted) fail(explainError(e).reason); })
      .finally(() => { if (!controller.signal.aborted) loading(false); });
    return () => controller.abort();
  }, [groupId, current.id, request]);
  const shared = fields.filter(key => context && context.shared[key] !== null);
  return <section className="group-author" aria-label="本群接收账号">
    <div className="group-compare__row">
      <label>接收账号
        <select aria-label="编辑接收账号" className="input" value={current.id} onChange={e => select(e.target.value)}>
          {sources.map(g => <option key={g.id} value={g.id}>{g.account} · {g.receiver || g.instance}</option>)}
        </select>
      </label>
      <button className="btn" type="button" disabled={busy} onClick={() => { done(false); read(n => n + 1); }}>
        {error ? '重新核对' : '对照各号设定'}
      </button>
    </div>
    {error ? <p role="alert">{error}</p> : context && <p role="status">
      {saved && '已保存。'}{shared.length ? shared.map(key => labels[key]).join('、') + '已共享。下方只改本号原值。'
        : '各号设定独立。下方只改本号。'}
    </p>}
    {modal && <Compare context={modal} close={() => open(null)} save={result => {
      setContext(result); open(null); done(true);
    }} />}
  </section>;
}
