import { useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import { newClientTurnId } from '../../format';
import type { SessionRecord } from '../../types';
import type { UiMessage } from '../../useChat';

const outcome = {
  sent: '目标平台已确认发送。',
  queued: '链接已进入发言队列，尚未确认送达。',
  draft: '已保留私有草稿，没有发到目标会话。',
  uncertain: '平台没有确认，不能确定是否送达。不会自动重发。',
  failed: '目标平台未能发送。',
};

export function ShareMessageDialog({ source, message, close }: {
  source: SessionRecord; message: UiMessage; close: () => void;
}) {
  const [targets, setTargets] = useState<SessionRecord[]>([]);
  const [target, setTarget] = useState('');
  const [choice, setChoice] = useState('draft');
  const [status, setStatus] = useState('');
  const [busy, setBusy] = useState(false);
  const [finished, setFinished] = useState(false);
  const requestKey = useRef('');
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current;
    if (node?.showModal) node.showModal();
    else node?.setAttribute('open', '');
    let open = true;
    api.listSessions().then(items => {
      if (open) setTargets(items.filter(w => w.session_id !== source.session_id && !w.archived && !w.receive_only));
    }).catch(() => { if (open) setStatus('目标会话暂时无法读取。'); });
    return () => { open = false; node?.close?.(); };
  }, [source.session_id]);
  const links = [...new Set(message.text.match(/https?:\/\/[^\s<>"'《》「」【】（），。；！、：？]+/gi) ?? [])];
  const images = (source.channel ?? 'web') === 'web' && message.role === 'user'
    ? message.attachments?.filter(a => a.kind === 'image' && a.evidence_id) ?? [] : [];
  const selected = targets.find(w => w.session_id === target);
  const clear = () => { requestKey.current = ''; setStatus(''); };
  return <dialog className="share-message" ref={dialog} aria-label="分享到会话" onCancel={close}>
    <form className="form" onSubmit={async event => {
      event.preventDefault();
      if (busy || finished || !target || !message.messageId) return;
      setBusy(true);
      if (!requestKey.current) requestKey.current = newClientTurnId();
      try {
        const reply = await api.shareMessage(target, {
          client_message_id: requestKey.current, source_window_id: source.session_id,
          source_message_id: message.messageId, format: choice.startsWith('link:') ? 'public_link' : 'original',
          ...(choice.startsWith('link:') ? { public_url: choice.slice(5) } : {}),
          ...(choice.startsWith('image:') ? { attachment_evidence_id: choice.slice(6) } : {}),
        });
        setStatus(outcome[reply.state]); setFinished(true);
      } catch { setStatus('尚未取得处理结果。再次确认会使用同一个请求，不会重复发送。'); }
      finally { setBusy(false); }
    }}>
      <h3 className="card__title">分享到会话</h3>
      <label className="field">目标会话 <select className="field__input" required value={target} disabled={busy || finished}
        onChange={e => { setTarget(e.target.value); setChoice('draft'); clear(); }}>
        <option value="">选择会话</option>
        {targets.map(w => <option key={w.session_id} value={w.session_id}>
          {w.display_name || w.title} · {w.channel ?? 'web'}{w.sending_account ? ' / ' + w.sending_account : ''}
          {w.peer_id ? ' → ' + w.peer_id : ''}
        </option>)}
      </select></label>
      <label className="field">内容 <select className="field__input" value={choice} disabled={busy || finished || !target}
        onChange={e => { setChoice(e.target.value); clear(); }}>
        <option value="draft">只留草稿</option>
        {links.map(link => <option key={link} value={'link:' + link}>只分享链接：{link}</option>)}
        {selected && ['onebot', 'qqbot'].includes(selected.channel ?? '') && images.map((a, i) => <option key={a.evidence_id} value={'image:' + a.evidence_id}>
          第 {i + 1} 张图片原件，不含正文
        </option>)}
      </select></label>
      <p className="card__hint">未核实公开的链接、没有权限带出的附件，会保留为草稿。</p>
      {status && <div className="banner" role="status">{status}</div>}
      <div className="panel__actions">
        <button type="button" className="button" onClick={close}>{finished || busy ? '关闭' : '取消'}</button>
        {!finished && <button type="submit" className="button button--primary" disabled={!target || busy}>{busy ? '处理中…' : choice === 'draft' ? '保留草稿' : '确认分享'}</button>}
      </div>
    </form>
  </dialog>;
}
