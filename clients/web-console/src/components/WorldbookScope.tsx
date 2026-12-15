import { useEffect, useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { OrdinaryWorldbook, WorldbookEntry, WorldbookRef } from '../worldbook-chat';

const REASON: Record<string, string> = {
  sealed: '密封会话不读取世界书。',
  text_only: '请先关闭此会话使用的语音和工具调用，以免授权资料被转发到其他服务。',
  model_unavailable: '当前回复模型不可用。',
  scope_unavailable: '请先选用已确认继承的人格。',
};

export function WorldbookScope({ sessionId, personaKey = '' }: { sessionId: string; personaKey?: string }) {
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<OrdinaryWorldbook | null>(null);
  const [selection, setSelection] = useState<WorldbookEntry | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [refresh, reload] = useState(0);

  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    setSelection(null); setView(null); setError('');
    void api.ordinaryWorldbook(sessionId, abort.signal).then((value) => {
      if (!abort.signal.aborted) setView(value);
    }).catch((cause: unknown) => {
      if (!abort.signal.aborted) setError(explainError(cause).reason);
    });
    return () => abort.abort();
  }, [sessionId, personaKey, open, refresh]);

  async function change(entry: WorldbookRef, enable?: WorldbookEntry) {
    if (busy || (enable && !view?.target)) return;
    setBusy(true); setError('');
    try {
      await api.changeOrdinaryWorldbook(sessionId, {
        batch_id: entry.batch_id, claim_id: entry.claim_id, expected_revision: entry.revision, enabled: Boolean(enable),
        ...(enable && view?.target ? { source_revision: enable.source_revision, model_ref: view.target.model_ref,
          expires_at: new Date(Date.now() + 60 * 60 * 1000).toISOString() } : {}),
      });
      reload((n) => n + 1);
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  }
  const key = (v: WorldbookRef) => v.batch_id + ':' + v.claim_id;
  return <section className="window-policy__group-limit" aria-label="本会话世界书">
    <button type="button" className="button button--small" aria-expanded={open}
      onClick={() => { setOpen((v) => !v); setSelection(null); }}>本会话世界书</button>
    {open && <>
      <p>默认不用。只给这个普通 Web 私聊授权，独立于隔离试聊。匹配关键词时才参考，不会自动发送消息。</p>
      {error && <p role="alert">{error} <button type="button" className="button button--small" onClick={() => reload((n) => n + 1)}>刷新</button></p>}
      {!view && !error && <p role="status">正在读取本窗口的授权…</p>}
      {view?.reason && <p>{REASON[view.reason] ?? '会话条件已变化，请刷新或更换会话人设。'}</p>}
      {view && !view.reason && !view.items.length && <p>当前会话人设没有可用条目。先在角色继承中共同确认人格和世界书。</p>}
      {view?.items.map((item) => <div key={key(item)}>
        <p>{item.text} · 关键词：{item.keys.join('、')}</p>
        {item.enabled
          ? <button type="button" className="button button--small" disabled={busy} onClick={() => void change(item)}>撤回此条</button>
          : <button type="button" className="button button--small" disabled={busy} onClick={() => setSelection(item)}>预览授权此条</button>}
      </div>)}
      {view?.grants.filter((g) => g.enabled && !view.items.some((v) => key(v) === key(g) && v.enabled)).map((g) =>
        <p key={key(g)}>有一条旧授权当前无效。 <button type="button" className="button button--small" disabled={busy}
          onClick={() => void change(g)}>清除旧授权</button></p>)}
      {selection && view?.target && <div role="status">
        <p>授权一小时：仅本会话的文字回复可把所选摘要交给 {view.target.provider} / {view.target.model}
          （{view.target.destination}），不会转给备用模型或工具。</p>
        <p>{selection.text}</p>
        <button type="button" className="button button--small button--primary" disabled={busy}
          onClick={() => void change(selection, selection)}>确认授权普通聊天一小时</button>
        <button type="button" className="button button--small" disabled={busy} onClick={() => setSelection(null)}>不授权</button>
      </div>}
    </>}
  </section>;
}
