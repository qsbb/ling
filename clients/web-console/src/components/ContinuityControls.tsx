import { useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { RelationshipPreference, RelationshipPreferences } from '../types';

function PreferenceRow({
  item,
  busy,
  onSave,
}: {
  item: RelationshipPreference;
  busy: boolean;
  onSave: (state: 'active' | 'disabled', text?: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(item.text);
  return (
    <li className="life-list__row">
      <div className="life-list__main">
        <span>{item.text}</span>
        <small> · {item.kind === 'expression' ? '表达习惯' : item.proactive_only ? '不主动提起' : '始终避开'}</small>
        <small> · {item.scope === 'private' ? '私聊' : '来源群聊'}</small>
        {editing ? (
          <form className="life-controls__edit-form" onSubmit={(event) => {
            event.preventDefault();
            onSave(item.state === 'disabled' ? 'disabled' : 'active', text.trim());
            setEditing(false);
          }}>
            <input className="life-controls__input" aria-label="修改内容" value={text} maxLength={160} required disabled={busy}
              onChange={(event) => setText(event.target.value)} />
            <button className="button button--small button--primary" type="submit" disabled={busy || text.trim().length < 2}>保存</button>
          </form>
        ) : null}
      </div>
      <div className="life-list__meta">
        {item.state === 'pending' ? <span>待审核 </span> : null}
        <button type="button" className="button button--small" disabled={busy}
          onClick={() => { setText(item.text); setEditing(!editing); }}>{editing ? '取消' : '修改'}</button>
        <button type="button" className="button button--small" disabled={busy}
          onClick={() => onSave(item.state === 'active' ? 'disabled' : 'active')}>
          {item.state === 'active' ? '停用' : item.state === 'pending' ? '审核通过' : '启用'}
        </button>
        {item.state === 'pending' ? (
          <button type="button" className="button button--small" disabled={busy}
            onClick={() => onSave('disabled')}>停用</button>
        ) : null}
      </div>
    </li>
  );
}

export function ContinuityControls({
  data,
  loadError,
  onChanged,
}: {
  data: RelationshipPreferences | null;
  loadError: string;
  onChanged: () => Promise<void>;
}) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const run = async (write: () => Promise<unknown>) => {
    setBusy(true);
    setError('');
    try {
      await write();
      await onChanged();
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="life-controls" aria-label="联系与表达设置">
      <div className="life-controls__head">
        <h3>话题边界与表达习惯</h3>
      </div>
      {error ? <p className="life-controls__error" role="alert">{error}</p> : null}
      {data ? (
        <>
          <form className="life-controls__form" onSubmit={(event) => {
            event.preventDefault();
            const value = text.trim();
            if (value.length < 2) return;
            void run(async () => { await api.addTopicBoundary(value); setText(''); });
          }}>
            <label className="life-controls__field">
              <span>不希望提起的话题</span>
              <input className="life-controls__input" value={text} maxLength={160} placeholder="例如  考试成绩" disabled={busy}
                onChange={(event) => setText(event.target.value)} />
            </label>
            <button type="submit" className="button button--small" disabled={busy || text.trim().length < 2}>添加边界</button>
          </form>
          {(data.preferences ?? []).length ? (
            <ul className="life-list">
              {(data.preferences ?? []).map((item) => (
                <PreferenceRow key={item.id} item={item} busy={busy}
                  onSave={(state, value) => void run(() => api.editRelationshipPreference(item.id, state, value))} />
              ))}
            </ul>
          ) : null}
        </>
      ) : loadError ? (
        <p className="life-controls__error" role="alert">
          {loadError} <button type="button" className="button button--small" disabled={busy} onClick={() => void onChanged()}>重试</button>
        </p>
      ) : <p className="page__hint">读取设置中…</p>}
    </section>
  );
}
