import {
  createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode,
} from 'react';
import { api, ApiError, type RelationshipKind, type RelationshipSetting } from '../../api';
import { explainError } from '../../errors';
import { onNavigationAttempt } from '../../route';

type TextFields = Pick<RelationshipSetting, 'relationship' | 'impression'>;
type Draft = TextFields & { revision: string };
type Question = 'copy' | 'clear' | 'replace';

function draftStore(setDirty: (dirty: boolean) => void) {
  return {
    edits: new Map<string, Draft>(),
    remember(key: string, value: Draft | null) {
      if (value) this.edits.set(key, value);
      else this.edits.delete(key);
      setDirty(this.edits.size > 0);
    },
    forgetAll() {
      this.edits.clear();
      setDirty(false);
    },
    saving: new Map<string, Promise<RelationshipSetting>>(),
  };
}

const Drafts = createContext<ReturnType<typeof draftStore> | null>(null);

export function RelationshipDrafts({ children }: { children: ReactNode }) {
  const [dirty, setDirty] = useState(false);
  const [store] = useState(() => draftStore(setDirty));
  useLayoutEffect(() => {
    if (!dirty) return;
    const leave = (event: BeforeUnloadEvent) => {
      if (!store.edits.size) return;
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener('beforeunload', leave);
    const release = onNavigationAttempt(proceed => {
      if (!store.edits.size || window.confirm('离开关系页会丢弃未保存的关系设定，继续离开？')) {
        release();
        proceed();
      }
    }, true);
    return () => {
      release();
      window.removeEventListener('beforeunload', leave);
    };
  }, [store, dirty]);
  return <Drafts.Provider value={store}>{children}</Drafts.Provider>;
}

function hasText(fields: TextFields) {
  return Boolean(fields.relationship.trim() || fields.impression.trim());
}

function same(a: TextFields, b: TextFields) {
  return a.relationship === b.relationship && a.impression === b.impression;
}

export function NotesEditor({ kind, id, name }: { kind: RelationshipKind; id: string; name: string }) {
  const store = useContext(Drafts)!;
  const key = kind + ':' + id;
  const [record, setRecord] = useState<RelationshipSetting | null>(null);
  const [fields, edit] = useState<TextFields>({ relationship: '', impression: '' });
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const [attempt, reload] = useState(0);
  const [question, ask] = useState<Question | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { if (question) dialog.current?.showModal(); }, [question]);
  useEffect(() => {
    if (!saved) return;
    const timer = window.setTimeout(() => setSaved(false), 1800);
    return () => window.clearTimeout(timer);
  }, [saved]);

  function unavailable(cause: unknown) {
    if (!(cause instanceof ApiError) || ![401, 403, 404].includes(cause.status)) return false;
    if (cause.status === 404) store.remember(key, null);
    else store.forgetAll();
    setRecord(null);
    setError('这个对象已不可用，或当前账号无权编辑。');
    return true;
  }

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setError('');
    setRecord(null);
    async function load() {
      await store.saving.get(key)?.catch(() => undefined);
      if (signal.aborted) return;
      const current = await api.relationshipSetting(kind, id, signal);
      if (signal.aborted) return;
      const draft = store.edits.get(key);
      setRecord(current);
      edit(draft ?? current);
      setConflict(Boolean(draft && !same(current, draft) && draft.revision !== current.revision));
      if (draft && same(draft, current)) store.remember(key, null);
    }
    void load().catch(cause => {
      if (!signal.aborted && !unavailable(cause)) setError(explainError(cause).reason);
    });
    return () => controller.abort();
  }, [store, key, kind, id, attempt]);

  function change(next: TextFields) {
    if (!record) return;
    setSaved(false);
    setError('');
    if (same(next, record) || (!hasText(next) && !hasText(record))) {
      store.remember(key, null);
      setConflict(false);
    } else {
      store.remember(key, {
        relationship: next.relationship, impression: next.impression,
        revision: store.edits.get(key)?.revision ?? record.revision,
      });
    }
    edit(next);
  }

  async function commit() {
    if (!record || saving || conflict || store.saving.has(key)) return;
    setSaving(true);
    setError('');
    const request = api.saveRelationshipSetting(kind, id, {
      revision: record.revision, relationship: fields.relationship.trim(), impression: fields.impression.trim(),
    });
    store.saving.set(key, request);
    try {
      const result = await request;
      store.remember(key, null);
      setRecord(result);
      edit(result);
      setSaved(true);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) reload(value => value + 1);
      else if (!unavailable(cause)) setError(explainError(cause).reason);
    } finally {
      store.saving.delete(key);
      setSaving(false);
    }
  }

  if (!record) return error ? (
    <div role="alert" className="banner banner--error">{error}
      <button type="button" className="btn" onClick={() => reload(value => value + 1)}>重新读取</button>
    </div>
  ) : <p role="status">正在读取设定…</p>;

  const group = kind === 'group';
  const previous = record.legacy;
  const dirty = !same(record, fields) && (hasText(record) || hasText(fields));
  function copy() {
    change({ relationship: previous?.relationship ?? '', impression: previous?.impression ?? '' });
  }
  return (
    <form className="relationship-form" aria-label={name + '的关系设定'} onSubmit={event => {
      event.preventDefault();
      if (!dirty || conflict || saving) return;
      if (hasText(record) && !hasText(fields)) ask('clear');
      else if (previous) ask('replace');
      else void commit();
    }}>
      {previous && <details className="relationship-previous">
        <summary>旧版备注</summary>
        <p>{[previous.relationship, previous.impression].filter(Boolean).join(' · ')}</p>
        {previous.affinity != null && <p>旧好感值 {previous.affinity}</p>}
        {(previous.relationship || previous.impression) &&
          <button type="button" className="btn" disabled={saving}
            onClick={() => hasText(fields) ? ask('copy') : copy()}>复制到草稿</button>}
      </details>}
      {conflict && <div role="alert" className="relationship-conflict">
        <strong>设定已变更。下方保留了你的草稿。</strong>
        <p>最新关系　{record.relationship || '未填写'}</p>
        <p>最新印象　{record.impression || '未填写'}</p>
        <button type="button" className="btn" onClick={() => {
          store.remember(key, null);
          setConflict(false);
          change(fields);
        }}>保留草稿继续编辑</button>
      </div>}
      <label className="field"><span>关系</span>
        <textarea className="field__input field__textarea" aria-label="关系" rows={2} maxLength={280} disabled={saving}
          placeholder={group ? '例如，这是我刚加入的画画小组。' : '例如，我们是从小一起长大的朋友。'}
          value={fields.relationship} onChange={e => change({ ...fields, relationship: e.target.value })} />
      </label>
      <label className="field"><span>印象</span>
        <textarea className="field__input field__textarea" aria-label="印象" rows={3} maxLength={280} disabled={saving}
          placeholder={group ? '例如，大家很愿意听没想完的点子。' : '例如，他说话很直接，心思却很细。'}
          value={fields.impression} onChange={e => change({ ...fields, impression: e.target.value })} />
      </label>
      {error && <p role="alert">{error}</p>}
      <div className="relationship-save">
        <span role="status">{saved && '已保存'}</span>
        {dirty && <button type="button" className="btn btn--ghost" disabled={saving}
          onClick={() => change(record)}>撤销修改</button>}
        <button type="submit" className="btn btn--primary" disabled={!dirty || saving || conflict}>
          {saving ? '保存中…' : '保存'}
        </button>
      </div>
      {question && <dialog ref={dialog} className="rename-dialog" aria-labelledby="note-question"
        onCancel={() => ask(null)}>
        <h3 className="rename-dialog__title" id="note-question">
          {question === 'clear' ? '清空「' + name + '」的关系设定？' :
            question === 'copy' ? '替换现有草稿？' : '保存「' + name + '」的新设定？'}
        </h3>
        <p>{question === 'clear' ? '保留 Ling 的看法和聊天记录。' :
          question === 'copy' ? '当前输入将被旧版备注替换。' : '新设定会用于对话，挑选联系对象时将不再参考旧版备注。'}</p>
        <div className="rename-dialog__actions">
          <button type="button" className="btn" onClick={() => ask(null)}>取消</button>
          <button type="button" className="btn btn--primary" onClick={() => {
            if (question === 'copy') copy();
            else void commit();
            ask(null);
          }}>{question === 'clear' ? '清空设定' : question === 'copy' ? '替换' : '保存'}</button>
        </div>
      </dialog>}
    </form>
  );
}
