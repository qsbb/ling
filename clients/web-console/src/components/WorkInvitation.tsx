import { useEffect, useState, type FormEvent, type RefObject } from 'react';
import { formatDateTime } from '../format';
import { navigate } from '../route';
import { work, type Detail } from '../work';

const status: Record<string, string> = {
  candidate: '已许可，等她决定',
  drafting: '正在考虑邀请',
  bound_candidate: '邀请已起草，尚未发送',
  dispatching: '正在核对发送结果',
  available: '邀请已发到私聊，可取阅',
  passed: '她决定这次不邀请',
  rejected: '本次邀请已取消',
  expired: '许可已到期',
  failed: '邀请未发出',
  interrupted: '未取得完整决定或邀请',
  uncertain: '发送结果待核实',
  unavailable: '当前无法取阅',
};

interface Props {
  detail: Detail;
  preview?: { ref: number; body: string; digest: string };
  manuscript: RefObject<HTMLPreElement | null>;
  change: (action: () => Promise<unknown>) => void;
}

function windowName(title: string | undefined, id: string) {
  return (title || '未命名私聊') + ' · ' + id.slice(-6);
}

export function WorkInvitation({ detail, preview, manuscript, change }: Props) {
  const { current, unavailable, choices } = detail.invitation ?? {};
  const [confirm, ask] = useState(false);
  if (current) {
    const name = current.window_id && windowName(current.title, current.window_id);
    const later = current.not_before && Date.parse(current.not_before) > Date.now();
    return <section className="work-invitation" aria-label="邀请许可">
      <strong role="status">{status[current.state] ?? '等待核对邀请状态'}</strong>
      {name && <span>{name}</span>}
      {current.state === 'candidate' && later && <small>下次可考虑的时间 · {formatDateTime(current.not_before)}</small>}
      {current.expires_at && <small>邀请与取阅截止 · {formatDateTime(current.expires_at)}</small>}
      {confirm && <p>撤回后停止邀请和取阅。她在考虑其他邀请时也不会再回看这次邀请的回复。已发消息会留在原私聊。</p>}
      <div className="work-actions">
        {current.state === 'available' && current.window_id &&
          <button type="button" className="button button--small"
            onClick={() => navigate('/chat/' + encodeURIComponent(current.window_id!))}>打开原私聊</button>}
        {confirm ? <>
          <button type="button" className="ghost-button" onClick={() => change(
            () => work.revokeInvitation(detail.id, current.event),
          )}>确认撤回许可</button>
          <button type="button" className="ghost-button" onClick={() => ask(false)}>取消</button>
        </> : <button type="button" className="ghost-button" onClick={() => ask(true)}>撤回邀请许可</button>}
      </div>
    </section>;
  }
  if (!preview || preview.ref !== detail.latest) return null;
  if (unavailable) return <small>暂不能邀请 · {unavailable}</small>;
  if (!choices?.length || !preview.digest) return null;
  return <ApprovalForm detail={detail} preview={preview} manuscript={manuscript} change={change} />;
}

function ApprovalForm({ detail, preview, manuscript, change }: Props & { preview: NonNullable<Props['preview']> }) {
  const [windowId, choose] = useState('');
  const [expires, until] = useState('');
  const [excerpt, edit] = useState('');
  const [selected, select] = useState('');
  const [error, warn] = useState('');
  const choices = detail.invitation?.choices ?? [];
  const validTarget = choices.some(w => w.window_id === windowId);
  const length = Array.from(excerpt).length;
  const validText = !excerpt || (excerpt.trim().length > 0 && length <= 220 && preview.body.includes(excerpt));
  useEffect(() => {
    function rememberSelection() {
      const selection = window.getSelection();
      if (selection?.rangeCount && !selection.isCollapsed &&
          manuscript.current?.contains(selection.getRangeAt(0).commonAncestorContainer)) {
        select(selection.toString());
      }
    }
    document.addEventListener('selectionchange', rememberSelection);
    return () => document.removeEventListener('selectionchange', rememberSelection);
  }, [manuscript]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!validTarget || !validText || !expires) return;
    const end = new Date(expires);
    if (!(end.getTime() > Date.now())) {
      warn('请设置将来的截止时间。');
      return;
    }
    change(() => work.allowInvitation(detail, {
      ref: preview.ref, digest: preview.digest, window_id: windowId, expires_at: end.toISOString(), excerpt,
    }));
  }

  return <details className="work-invitation">
    <summary>允许她邀请我读这一稿</summary>
    <form onSubmit={submit}>
      <p>她可以参考这个私聊里的近况和你对以往邀请的回复，自己决定是否开口。收到邀请后，只有你能在这里点「读这一稿」打开定稿。</p>
      <div className="work-pair">
        <label>本人 Web 私聊
          <select required value={validTarget ? windowId : ''} onChange={e => choose(e.target.value)}>
            <option value="">请选择私聊</option>
            {choices.map(w => <option key={w.window_id} value={w.window_id}>{windowName(w.title, w.window_id)}</option>)}
          </select>
        </label>
        <label>邀请与取阅截止（本机时间）
          <input type="datetime-local" required value={expires} onChange={e => { until(e.target.value); warn(''); }} />
        </label>
      </div>
      <label>邀请里可提的原文（可选）
        <textarea rows={2} value={excerpt} aria-invalid={!validText} onChange={e => edit(e.target.value)}
          placeholder="留空只邀请阅读。也可在上方选中或粘贴一段原文。" />
      </label>
      <div className="work-excerpt">
        {selected && selected !== excerpt && <button type="button" className="ghost-button"
          onClick={() => edit(selected)}>填入选中原文</button>}
        <small>{length} / 220 字</small>
      </div>
      {!validText && <p role="alert">{length > 220 ? '摘录最多 220 字。' : '请使用本稿中的连续原文，或留空。'}</p>}
      {error && <p role="alert">{error}</p>}
      <small>摘录会交给负责邀请的模型，可能出现在聊天记录里。到期或撤回后，已发消息会保留。</small>
      <button type="submit" className="button button--small" disabled={!validTarget || !validText || !expires}>
        允许她自行决定
      </button>
    </form>
  </details>;
}
