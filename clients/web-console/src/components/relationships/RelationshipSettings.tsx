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

function ReflectionPath() {
  const [open, setOpen] = useState(false);
  const [hint, setHint] = useState('');
  useEffect(() => {
    if (!open) return;
    let active = true;
    const unknown = '暂时读不到自主反思设置。可到模型分配里核对。';
    void api.settingsConfig().then(config => {
      if (!active) return;
      const role = config.profile_resolutions?.find(item => item.profile === 'reflection');
      const limit = config.model_routing?.reflection_daily_limit;
      if (!role) setHint(unknown);
      else if (!role.enabled || !role.effective) {
        setHint('自主反思目前不可用。可让它跟随可用的记忆提炼模型，或单独指定模型。');
      } else if (limit == null) setHint(unknown);
      else setHint(limit === 0
        ? '聊天后不额外请求模型。独处时，她仍可选择重读有原话依据的看法，对照当时的起点。'
        : `独处时她可以重读旧对话，也可以在聊天后回看。事后反思每天共用 ${limit} 次额外请求额度。`);
    }).catch(() => { if (active) setHint(unknown); });
    return () => { active = false; };
  }, [open]);
  return <details onToggle={event => {
    setHint('正在读取自主反思设置…');
    setOpen(event.currentTarget.open);
  }}>
    <summary>她什么时候会回看？</summary>
    {open && <>
      <p role="status">{hint}</p>
      <p>在<a href="/settings/model" target="_blank" rel="noopener">模型与生成</a>的「反思记忆 → 自主反思」中调整。</p>
    </>}
  </details>;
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
      <div className="relationship-origin">
        <strong>{group ? '这个群的相处起点' : '相处起点'}</strong>
        <p>{group ? '只用于这个群，不套用到群成员身上。' : '可以留空，也可以写下双方过去如何相处。'}
          原文由你修改。在「Ling 的看法」里可对照有权查看的会话。</p>
        <ReflectionPath />
      </div>
      <label className="field"><span>关系背景</span>
        <textarea className="field__input field__textarea" aria-label="关系" rows={2} maxLength={280} disabled={saving}
          placeholder={group ? '例如，这是我刚加入的画画小组。' : '例如，我们是从小一起长大的朋友。'}
          value={fields.relationship} onChange={e => change({ ...fields, relationship: e.target.value })} />
      </label>
      <label className="field"><span>最初的印象</span>
        <textarea className="field__input field__textarea" aria-label="印象" rows={3} maxLength={280} disabled={saving}
          placeholder={group ? '例如，大家常聊还没想完的点子，正式评稿时会更认真。' : '例如，他赶稿时喜欢先独处，不知道现在是不是也这样。'}
          value={fields.impression} onChange={e => change({ ...fields, impression: e.target.value })} />
      </label>
      {error && <p role="alert">{error}</p>}
      {dirty && hasText(record) && hasText(fields) && !conflict &&
        <p className="page__hint">保存后，依赖旧设定的看法会停止使用。单凭相处形成的看法仍保留。</p>}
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
        <p>{question === 'clear' ? '依赖这份设定的看法会一并清除。仍保留单凭相处形成的看法和聊天记录。' :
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
