import { useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { RelationshipPreference, RelationshipPreferences } from '../types';
import { BinaryChoice } from './EditorControls';

const TOPIC_SCOPE = ['始终避开', '不主动提起'] as const;

function PreferenceRow({
  item,
  busy,
  onSave,
}: {
  item: RelationshipPreference;
  busy: boolean;
  onSave: (state: 'active' | 'disabled', text?: string, proactiveOnly?: boolean) => Promise<boolean>;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(item.text);
  const [proactiveOnly, setProactiveOnly] = useState(!!item.proactive_only);
  return (
    <li className="life-list__row">
      <div className="life-list__main">
        <span>{item.text}</span>
        <small> · {item.kind === 'expression' ? '表达习惯' : item.proactive_only ? '不主动提起' : '始终避开'}</small>
        <small> · {item.scope === 'private' ? '私聊' : '来源群聊'}</small>
        {editing ? (
          <form className="life-controls__edit-form" onSubmit={async (event) => {
            event.preventDefault();
            if (busy || text.trim().length < 2) return;
            const scope = item.kind === 'boundary' ? proactiveOnly : undefined;
            if (await onSave(item.state === 'disabled' ? 'disabled' : 'active', text.trim(), scope)) setEditing(false);
          }}>
            <input className="life-controls__input" aria-label="修改内容" value={text} maxLength={160} required disabled={busy}
              onChange={(event) => setText(event.target.value)} />
            {item.kind === 'boundary' ? (
              <BinaryChoice label="修改话题范围" options={TOPIC_SCOPE} value={proactiveOnly}
                onChange={setProactiveOnly} disabled={busy} />
            ) : null}
            <div className="life-controls__actions">
              <button type="button" className="button button--small" disabled={busy} onClick={() => setEditing(false)}>取消</button>
              <button className="button button--small button--primary" type="submit" disabled={busy || text.trim().length < 2}>保存</button>
            </div>
          </form>
        ) : null}
      </div>
      {!editing ? (
        <div className="life-list__meta life-controls__actions">
          {item.state === 'pending' ? <span>待审核</span> : null}
          <button type="button" className="button button--small" disabled={busy}
            onClick={() => {
              setText(item.text);
              setProactiveOnly(!!item.proactive_only);
              setEditing(true);
            }}>修改</button>
          <button type="button" className="button button--small" disabled={busy}
            onClick={() => void onSave(item.state === 'active' ? 'disabled' : 'active')}>
            {item.state === 'active' ? '停用' : item.state === 'pending' ? '审核通过' : '启用'}
          </button>
          {item.state === 'pending' ? (
            <button type="button" className="button button--small" disabled={busy}
              onClick={() => void onSave('disabled')}>停用</button>
          ) : null}
        </div>
      ) : null}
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
  const [proactiveOnly, setProactiveOnly] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const run = async (write: () => Promise<unknown>) => {
    setBusy(true);
    setError('');
    try {
      await write();
      await onChanged();
      return true;
    } catch (cause) {
      setError(explainError(cause).reason);
      return false;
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
          <form className="life-controls__form" onSubmit={async (event) => {
            event.preventDefault();
            const value = text.trim();
            if (busy || value.length < 2) return;
            if (await run(() => api.addTopicBoundary(value, proactiveOnly))) {
              setText('');
              setProactiveOnly(true);
            }
          }}>
            <label className="life-controls__field">
              <span>不希望提起的话题 · 私聊</span>
              <input className="life-controls__input" value={text} maxLength={160} placeholder="例如  考试成绩" disabled={busy}
                onChange={(event) => setText(event.target.value)} />
            </label>
            <BinaryChoice label="新增私聊话题范围" options={TOPIC_SCOPE} value={proactiveOnly}
              onChange={setProactiveOnly} disabled={busy} />
            <button type="submit" className="button button--small" disabled={busy || text.trim().length < 2}>添加边界</button>
          </form>
          {(data.preferences ?? []).length ? (
            <ul className="life-list">
              {(data.preferences ?? []).map((item) => (
                <PreferenceRow key={item.id} item={item} busy={busy}
                  onSave={(state, value, scope) => run(() => api.editRelationshipPreference(item.id, state, value, scope))} />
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
