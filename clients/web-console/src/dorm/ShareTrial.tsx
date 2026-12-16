import { useEffect, useRef, useState } from 'react';
import { api, request } from '../api';
import { explainError } from '../errors';
import type { SessionRecord } from '../types';

type Level = 'summary' | 'detail';
type Preview = {
  summary: string; detail: string; source_revision: number; grant_revision: number;
  level: Level | 'none'; expires_at: string | null;
};
type Model = { provider_id: string; model_id: string; destination: string; config_revision: number; model_ref: string };

function Trial({ source, windowId }: { source: string; windowId: string }) {
  const path = '/v1/disclosure/' + encodeURIComponent(windowId);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [model, setModel] = useState<Model | null>(null);
  const [level, setLevel] = useState<Level>('summary');
  const [message, setMessage] = useState('');
  const [reply, setReply] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const answer = useRef<HTMLQuoteElement>(null);
  useEffect(() => { if (reply) answer.current?.scrollIntoView({ block: 'nearest' }); }, [reply]);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const options = { signal, cache: 'no-store' as const };
    setPreview(null);
    setModel(null);
    setError('');
    setReply('');
    request<Preview>(path + '/preview?source_ref=' + encodeURIComponent(source), options)
      .then(data => {
        if (signal.aborted) return;
        setPreview(data);
        setLevel(data.level === 'detail' ? 'detail' : 'summary');
      }, () => { if (!signal.aborted) setError('这条来源或会话当前不适合试聊。'); });
    request<Model>('/v1/disclosure/model', options)
      .then(data => { if (!signal.aborted) setModel(data); }, () => {});
    return () => controller.abort();
  }, [path, source, reload]);

  async function act(kind: 'grant' | 'revoke' | 'trial') {
    if (!preview || busy) return;
    setBusy(true);
    setError('');
    setReply('');
    const options = { headers: { 'Content-Type': 'application/json' } };
    try {
      if (kind === 'trial') {
        const result = await request<{ reply: string }>(path + '/trial', {
          ...options, method: 'POST', body: JSON.stringify({
            approved_target: model, message: message.trim(),
            selected_grant: { source_ref: source, revision: preview.grant_revision },
          }),
        });
        setReply(result.reply || '模型未返回文字。');
      } else {
        await request(path + '/grant', {
          ...options, method: 'PUT', body: JSON.stringify({
            source_ref: source, source_revision: preview.source_revision, expected_revision: preview.grant_revision,
            level: kind === 'revoke' ? 'none' : level, expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
          }),
        });
        setReload(n => n + 1);
      }
    } catch (e) {
      setError(explainError(e).reason);
    } finally {
      setBusy(false);
    }
  }

  return <>
    {preview && <>
      <select aria-label="试聊可见内容" value={level} disabled={busy} onChange={e => {
        setReply('');
        setLevel(e.target.value as Level);
      }}>
        <option value="summary">只说概要</option>
        <option value="detail">{source.startsWith('creative_draft:') ? '包含配文' : '包含标题与时间'}</option>
      </select>
      <p>{preview[level]}</p>
      <div>
        {preview.level !== level && <button disabled={busy} onClick={() => void act('grant')}>授权试聊 15 分钟</button>}
        {preview.level !== 'none' && <>
          <span>{preview.level === 'summary' ? '概要' : '详情'}授权至 {new Date(preview.expires_at!).toLocaleTimeString('zh-CN')}</span>
          <button disabled={busy} onClick={() => void act('revoke')}>撤回授权</button>
        </>}
      </div>
      {preview.level === level && (model ? <>
        <textarea aria-label="试聊问题" maxLength={1500} value={message} disabled={busy}
          placeholder="想问她什么？" onChange={e => { setMessage(e.target.value); setReply(''); }} />
        <p>仅将上面这条资料和问题送至 {model.destination} · {model.model_id}。她可以不提。</p>
        <button disabled={busy || !message.trim()} onClick={() => void act('trial')}>调用模型试聊一次</button>
        {reply && <blockquote ref={answer} role="status">{reply}</blockquote>}
      </> : <p>暂无可用的试聊模型。</p>)}
    </>}
    {error && <p role="alert">{error} <button onClick={() => setReload(n => n + 1)}>重新检查</button></p>}
  </>;
}

export function ShareTrial({ sources }: { sources: { ref: string; title: string }[] }) {
  const [open, setOpen] = useState(false);
  const [source, setSource] = useState('');
  const [windowId, setWindowId] = useState('');
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const { signal } = controller;
    setSessions([]);
    setError('');
    api.listSessions({ ensureDefault: false, signal }).then(rows => {
      if (!signal.aborted) setSessions(rows.filter(s => s.channel === 'web' && !s.archived && s.window_id));
    }, err => { if (!signal.aborted) setError(explainError(err).reason); });
    return () => controller.abort();
  }, [open]);
  if (!sources.length) return null;
  return <details className="dorm-trial" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>检查分享范围</summary>
    <p>仅用于隔离试聊，不写入聊天记录，不向联系人发送。</p>
    <select aria-label="试聊来源" value={source} onChange={e => setSource(e.target.value)}>
      <option value="">选择一条记录</option>
      {sources.map(item => <option key={item.ref} value={item.ref}>{item.title}</option>)}
    </select>
    <select aria-label="试聊会话" value={windowId} onChange={e => setWindowId(e.target.value)}>
      <option value="">{sessions.length ? '选择网页会话' : '暂无可见网页会话'}</option>
      {sessions.map(s => <option key={s.window_id} value={s.window_id}>{s.title} · {s.window_id}</option>)}
    </select>
    {error && <p role="alert">{error}</p>}
    {open && source && windowId && sessions.some(s => s.window_id === windowId) &&
      <Trial key={source + '/' + windowId} source={source} windowId={windowId} />}
  </details>;
}
