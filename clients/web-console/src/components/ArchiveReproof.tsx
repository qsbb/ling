import { useEffect, useState } from 'react';
import { explainError } from '../errors';
import { identityApi, type CheckedArchive, type Destination, type LoginAccount, type ReviewInventory } from '../qqIdentity';

function endpoint(dest: Destination) {
  return dest.channel === 'onebot' ? 'QQ · ' + dest.receiver + '（' + dest.instance + '）' : dest.title;
}

function Review({ account, close }: { account: LoginAccount; close: () => void }) {
  const [data, setData] = useState<ReviewInventory>();
  const [version, reload] = useState(0);
  const [proof, setProof] = useState('');
  const [target, setTarget] = useState('');
  const [batch, setBatch] = useState('');
  const [preview, show] = useState<CheckedArchive>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, notify] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    identityApi.archive(account.id, controller.signal).then(next => {
      if (controller.signal.aborted) return;
      if (next.account !== account.account) { setError('原账号有变动，请刷新关联账号。'); return; }
      setData(next);
    }).catch(e => { if (!controller.signal.aborted) setError(explainError(e).reason); });
    return () => controller.abort();
  }, [account, version]);

  function reset() {
    setBatch(''); setTarget(''); setProof(''); show(undefined); setData(undefined); setError('');
    reload(n => n + 1);
  }
  const source = data?.batches.find(item => item.id === batch);
  const targets = data?.targets.filter(d => d.persona === source?.persona) ?? [];
  const dest = targets.find(d => d.id === target);
  const selection = { batch, proof, target: target || null };

  async function run(withdraw?: string) {
    if (busy) return;
    setBusy(true); setError(''); notify('');
    try {
      if (withdraw) {
        await identityApi.withdraw(account.id, withdraw);
        notify('已撤回复核，依赖这份证明的旧档停止使用。');
        reset();
      } else if (preview) {
        const saved = await identityApi.approve(account.id, selection, preview.preview);
        notify('已复核 ' + saved.originals + ' 条导入原件。' +
          (saved.target ? '已为所选窗口核准 ' + saved.segments + ' 段经历。' : '原来的使用范围不变。'));
        reset();
      } else {
        const view = await identityApi.preview(account.id, selection);
        if (view.batch !== batch || view.proof !== proof || view.target !== selection.target) {
          setError('复核内容与选择不一致，请重新核对。'); return;
        }
        show(view);
      }
    } catch (e) {
      show(undefined); setError(explainError(e).reason);
    } finally { setBusy(false); }
  }

  return <section aria-label="复核旧导入" className="qq-identity__notice">
    <div className="qq-identity__line">
      <strong>核对旧导入 · 本人 {account.account}</strong>
      <button type="button" className="ghost-button" disabled={busy} onClick={close}>收起</button>
    </div>
    <p className="card__hint">只核对来源完整的私聊档案。群档、旧账号的聊天、附件与收发权限不随复核转移。</p>
    {notice && <p role="status" className="field__ok">{notice}</p>}
    {error && <div className="qq-identity__line">
      <span className="field__error" role="alert">{error}</span>
      <button className="ghost-button" type="button" disabled={busy} onClick={reset}>刷新范围</button>
    </div>}
    {data?.reviews.map(r => <div key={r.id} className="qq-identity__line">
      <span>批次 {r.batch.slice(0, 8)} · {r.originals} 条 · {r.valid
        ? r.sharing ? '已接续到 ' + (data.targets.find(w => w.id === r.target)?.receiver || '所选窗口')
          : r.target ? '依据有效，接续已停止' : '已复核出处'
        : '证明已失效'}</span>
      <button type="button" className="ghost-button" disabled={busy} onClick={() => void run(r.id)}>撤回复核</button>
    </div>)}
    {data && !data.batches.length && <p>暂无需要补充证明且能核对的批次。原证明仍有效的资料可以在权限与隐私中接续。</p>}
    {data && data.batches.length > 0 && (data.proofs.length === 0 ?
      <p>请先用本人 QQ {account.account} 在当前接入完成私聊验证。</p> : <>
        <label className="field"><span className="field__label">导入批次</span>
          <select className="input" disabled={busy} value={batch} onChange={e => {
            setBatch(e.target.value); show(undefined); setTarget('');
          }}>
            <option value="">选择原件范围</option>
            {data.batches.map(b => <option key={b.id} value={b.id}>
              {b.exporter} · {b.originals} 条 · {b.id.slice(0, 8)}
            </option>)}
          </select>
        </label>
        {source && <p className="card__hint">
          原记录时间 {new Date(source.first_at).toLocaleDateString('zh-CN')} 至 {new Date(source.last_at).toLocaleDateString('zh-CN')}，
          其中 {source.statements} 条明确陈述。已遗忘或禁止继续使用的原件已排除。</p>}
        <label className="field"><span className="field__label">新的本人证明</span>
          <select className="input" value={proof} disabled={busy} onChange={e => {
            setProof(e.target.value); show(undefined);
          }}>
            <option value="">选择经过验证的接入</option>
            {data.proofs.map(p => <option key={p.id} value={p.id}>接收 {p.receiver} · {p.instance}</option>)}
          </select>
        </label>
        <label className="field"><span className="field__label">这批资料的用途</span>
          <select className="input" value={target} disabled={!source || busy} onChange={e => {
            setTarget(e.target.value); show(undefined);
          }}>
            <option value="">只核准出处，保留原范围</option>
            {targets.map(d => <option key={d.id} value={d.id}>接续到 {endpoint(d)}</option>)}
          </select>
        </label>
        {source && !targets.length && <p className="card__hint">要更换目标，请核对本人连续模式、跨设备记忆授权和同人设的私聊窗口。</p>}
        {preview && <div className="qq-identity__notice">
          <p>使用接收号 {preview.receiver} 的本人证明，复核机器人 {preview.exporter} 导出的 {preview.originals} 条原件，
            含 {preview.statements} 条明确陈述。</p>
          {dest ? <p>允许 {endpoint(dest)} 使用上述资料。可重建 {preview.segments} 段经历，
            另有 {preview.pending} 条待整理，{preview.protected} 条保留原决定或缺少完整依据。</p>
            : <p>只核准这批档案的出处，不新增接续窗口。</p>}
          {data.reviews.some(r => r.batch === batch) && <p>确认后会取代这批资料先前的复核结果。</p>}
        </div>}
        <button className="button button--small" type="button" disabled={busy || !source || !proof}
          onClick={() => void run()}>{busy ? '核对中…' : !preview ? '预览复核范围' : dest ? '确认复核并接续' : '只确认出处'}</button>
      </>)}
  </section>;
}

export function ArchiveReproof({ account }: {account: LoginAccount}) {
  const [open, setOpen] = useState(false);
  if (!account.archive) return null;
  return open ? <Review account={account} close={() => setOpen(false)} />
    : <button type="button" className="ghost-button" onClick={() => setOpen(true)}>核对旧导入</button>;
}
