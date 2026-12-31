import { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ApiError } from '../api';
import { copyPlainText } from '../clipboard';
import { explainError } from '../errors';
import { identityApi, type Claim, type Identity, type Impact, type LoginAccount, type Receiver } from '../qqIdentity';
import { navigate } from '../route';
import { ArchiveReproof } from './ArchiveReproof';
import '../qq-identity.css';

function verified(row: LoginAccount) {
  return !row.revoked && (row.proof === 'admin' || row.proof === 'proven');
}

function Verification({ data, endpoint, close }: {
  data: Identity; endpoint: Receiver; close: (refresh: boolean) => void;
}) {
  const title = useId();
  const modal = useRef<HTMLDialogElement>(null);
  const suggested = [...new Set(data.accounts.filter(verified).map(a => a.account))];
  const [account, setAccount] = useState(endpoint.pending?.account ?? (suggested.length === 1 ? suggested[0] ?? '' : ''));
  const [claim, setClaim] = useState<Claim | null>(endpoint.pending);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copied, setCopied] = useState('');
  const [dirty, setDirty] = useState(false);
  const [checked, setChecked] = useState(false);
  useEffect(() => {
    const dialog = modal.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  const run = async (operation: () => Promise<Claim>) => {
    if (busy) return;
    setError('');
    setCopied('');
    setBusy(true);
    try {
      const row = await operation();
      if (row.subject_id !== data.subject_id || row.receiver !== endpoint.receiver ||
        row.instance_id !== endpoint.id || row.account !== account.trim()) {
        setClaim(null);
        setError('接收账号或登录已变化，请关闭后刷新重试。');
        return;
      }
      setDirty(true);
      if (row.status === 'cancelled') { setClaim(null); return; }
      setClaim(row.status === 'waiting' ? { ...row, command: row.command ?? claim?.command } : row);
    } catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); }
  };
  const issue = () => {
    setChecked(false);
    return run(() => identityApi.issue(endpoint.id, account.trim()));
  };
  const good = /^[1-9]\d{0,31}$/.test(account.trim()) && account.trim() !== endpoint.receiver;
  const active = claim && (claim.status === 'waiting' || claim.status === 'received');
  return createPortal(<dialog ref={modal} className="qq-proof" aria-labelledby={title}
    onCancel={e => { e.preventDefault(); if (!busy) close(dirty); }}>
    <div className="qq-identity">
      <div className="qq-identity__line">
        <h2 id={title} className="card__title">验证本人 QQ</h2>
        <button type="button" className="ghost-button" onClick={() => close(dirty)} disabled={busy}>关闭</button>
      </div>
      <p className="card__hint">关联到 {data.subject} · 由 {endpoint.name} 的机器人 {endpoint.receiver} 接收</p>
      {(!claim || claim.status === 'expired') && <form className="form" onSubmit={e => {
        e.preventDefault(); if (good) void issue();
      }}>
        {claim && <p role="status">上次指令已失效，请重新生成。</p>}
        <label className="field"><span className="field__label">本人 QQ</span>
          <input className="input" inputMode="numeric" autoComplete="off" value={account} maxLength={32}
            onChange={e => setAccount(e.target.value)} disabled={busy} />
        </label>
        <p className="card__hint">普通私聊默认无需验证。要关联当前登录身份，请填写你用来私聊机器人的 QQ。</p>
        <button className="button" disabled={!good || busy}>生成验证指令</button>
      </form>}
      {active && <p>本人 {claim.account} → 机器人 {claim.receiver}</p>}
      {claim?.status === 'waiting' && <>
        {claim.command ? <>
          <p>请用上面的本人账号单独私聊机器人，发送下方整条指令。不要引用、转发或发到群里。</p>
          <code className="qq-proof__command">{claim.command}</code>
          <div className="qq-identity__line"><button className="ghost-button" type="button"
            onClick={async () => setCopied(await copyPlainText(claim.command!) ? '已复制' : '请手动选择上方指令复制')}>
            复制指令</button><span role="status">{copied}</span></div>
        </> : <p>指令只在生成时显示。发过了可以直接检查，未发送请重新生成。</p>}
        <p className="card__hint">有效至 {new Date(claim.expires_at).toLocaleString('zh-CN')}。验证指令不会成为对话。</p>
        <div className="qq-identity__line">
          <button type="button" className="button" onClick={() => void run(async () => {
            const result = await identityApi.check(claim);
            setChecked(result.status === 'waiting');
            return result;
          })}
            disabled={busy}>已发送，检查收件</button>
          <button type="button" className="ghost-button" onClick={() => void issue()} disabled={busy}>重新生成</button>
        </div>
        {checked && <p role="status">还没收到匹配的私聊，请核对账号后再检查。</p>}
      </>}
      {claim?.status === 'received' && <>
        <strong>已核对发信账号，请确认关联到 {data.subject}</strong>
        <p>{claim.existing ? '会复用原账号记录，保留原来的群发言归属。' : '将为本人建立一条账号记录。'}
          这次只确认本人身份，旧档案接续需要另行授权。</p>
        <button type="button" className="button" onClick={() => void run(() => identityApi.confirm(claim))}
          disabled={busy}>确认关联</button>
      </>}
      {active && <button type="button" className="ghost-button" disabled={busy}
        onClick={() => void run(() => identityApi.cancel(claim))}>取消本次验证</button>}
      {claim?.status === 'confirmed' && <>
        <strong role="status">已确认本人 QQ {claim.account}</strong>
        <p>新私聊将使用已验证的身份。首次私聊后，可以在权限与隐私里选择旧资料。之前的消息不会重发。</p>
        <div className="qq-identity__line">
          <button type="button" className="button" onClick={() => close(true)}>暂不接续</button>
          <button type="button" className="ghost-button" onClick={() => {
            close(true); navigate('/settings/privacy');
          }}>管理接续</button>
        </div>
      </>}
      {busy && <span role="status">正在核对…</span>}
      {error && <p role="alert" className="field__error">{error}</p>}
    </div>
  </dialog>, document.body);
}

function RemoveAccount({ account, refresh }: { account: LoginAccount; refresh: () => void }) {
  const [impact, setImpact] = useState<Impact>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [review, setReview] = useState(false);
  const [direct, setDirect] = useState<'offer' | 'confirm'>();
  async function run(confirm: boolean) {
    if (busy) return;
    const revision = direct === 'confirm' ? account.binding_revision : impact?.revision;
    setBusy(true); setError(''); setReview(true); setDirect(undefined);
    try {
      if (confirm) {
        if (revision && (await identityApi.remove(account.id, revision)).revoked) refresh();
      } else {
        setImpact(undefined);
        const details = await identityApi.impact(account.id);
        if (details.revision) setImpact(details);
        else setError('未能取得当前绑定的版本，请刷新后重试。');
      }
    } catch (e) {
      setImpact(undefined);
      setError(explainError(e).reason);
      if (!confirm && account.binding_revision && e instanceof ApiError && (e.status === 0 || e.status >= 500)) {
        setDirect('offer');
      }
    }
    finally { setBusy(false); }
  }
  if (!review) return <button type="button" className="ghost-button" onClick={() => void run(false)}>查看解绑影响</button>;
  return <div className="qq-identity__notice">
    {impact && <p>关联 {impact.windows} 个私聊窗口、{impact.directions} 条接续设置。导入原件含 {impact.personal} 条私聊
      （其中 {impact.statements} 条明确陈述）、{impact.groups} 条群档，另有 {impact.segments} 段派生经历。</p>}
    <p>解除 {account.account} 在 {account.namespace} 的绑定会停止依赖这份证明的使用。只想停止收发时，可在渠道与设备里停用接入。</p>
    {error && <span role="alert">{error}</span>}
    {direct === 'confirm' && <p>无法统计受影响的旧档。解绑后，这个账号将失去登录身份和依赖该证明的记忆接续与旧导入权限。原件保留。普通私聊仍按出入许可处理。</p>}
    <div className="qq-identity__line">
      {direct === 'confirm' ? <button type="button" className="button" disabled={busy}
        onClick={() => void run(true)}>确认停止使用这份证明</button> : impact ? <button type="button" className="button" onClick={() => void run(true)} disabled={busy}>确认解绑</button>
        : <button type="button" className="button" onClick={() => void run(false)} disabled={busy}>
          {busy ? '正在核对…' : '重新核对解绑影响'}</button>}
      {direct === 'offer' && <button type="button" className="ghost-button" disabled={busy}
        onClick={() => setDirect('confirm')}>仍要解绑</button>}
      <button type="button" className="ghost-button" onClick={() => { setReview(false); setImpact(undefined); setDirect(undefined); }}
        disabled={busy}>保留绑定</button>
    </div>
  </div>;
}

export function QQIdentity({ instance, receiver, disabled }: {
  instance?: string; receiver?: string; disabled?: boolean;
}) {
  const [data, setData] = useState<Identity>();
  const [attempt, retry] = useState(0);
  const [error, setError] = useState('');
  const [selected, select] = useState<Receiver>();
  const refresh = () => retry(n => n + 1);
  useEffect(() => {
    const c = new AbortController();
    setError(''); setData(undefined);
    identityApi.overview(c.signal).then(v => {
      if (!c.signal.aborted) setData(v);
    }).catch(e => { if (!c.signal.aborted) setError(explainError(e).reason); });
    return () => c.abort();
  }, [attempt, instance, receiver]);
  const endpoints = data?.endpoints?.filter(v => !instance || (v.id === instance && v.receiver === receiver)) ?? [];
  return <section className={instance ? 'qq-identity qq-identity--inline' : 'card qq-identity'} aria-label="我的身份">
    {!instance && <h2 className="card__title">我的身份</h2>}
    {error && <div className="qq-identity__line"><span role="alert">{error}</span>
      <button type="button" className="ghost-button" onClick={refresh}>重试</button></div>}
    {data && endpoints.length === 0 && <p className="card__hint">请先启用 OneBot 接入并核对机器人 QQ。</p>}
    {endpoints.map(ep => {
      const bound = data?.accounts.find(a => verified(a) && a.instance === ep.id &&
        a.receiver === ep.receiver && a.namespace === ep.namespace);
      return <div className="qq-identity__line" key={ep.id}>
        <div><strong>{instance ? '本人 QQ' : ep.name + ' · 机器人 ' + ep.receiver}</strong>
          <p className="card__hint">{ep.pending ? '验证待完成' : bound
            ? '已验证 ' + bound.account + (bound.window ? ' · 已有私聊' : ' · 等待首次私聊') : '本人待验证'}</p></div>
        <button type="button" className="button button--small" disabled={disabled} onClick={() => select(ep)}>
          {ep.pending ? '继续验证' : bound ? '重新验证' : '验证本人 QQ'}</button>
      </div>;
    })}
    {!instance && data?.accounts?.map(a => <div key={a.id} className="qq-identity__account">
      <span>{a.account} · {a.namespace}{a.receiver ? ' · 接收 ' + a.receiver : ''} · {
        a.revoked ? '已解绑' : verified(a) ? a.receiver ? '本人已验证' : '请核对接收号' : '待验证'}</span>
      {!a.revoked && <RemoveAccount account={a} refresh={refresh} />}
      <ArchiveReproof account={a} />
    </div>)}
    {!instance && <button type="button" className="ghost-button" onClick={() => navigate('/settings/privacy')}>
      管理私聊记忆接续</button>}
    {selected && data && <Verification key={selected.id} endpoint={selected} data={data}
      close={reload => { select(undefined); if (reload) refresh(); }} />}
  </section>;
}
