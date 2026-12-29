import { useEffect, useState } from 'react';
import { explainError } from '../errors';
import { identityApi, type Destination, type SharedSource, type Sharing } from '../qqIdentity';
import { ChoiceRow } from './EditorControls';
import '../qq-identity.css';

function name(endpoint: Destination) {
  if (endpoint.channel === 'onebot') return 'QQ · ' + (endpoint.receiver || endpoint.title) +
    (endpoint.instance ? '（' + endpoint.instance + '）' : '');
  return (endpoint.channel === 'web' ? '网页' : endpoint.channel) + ' · ' + endpoint.title;
}

function date(text: string) {
  return new Date(text).toLocaleDateString('zh-CN');
}

function Direction({ target, source, scope, onSave }: {
  target: Destination; source: SharedSource; scope: Sharing; onSave: (text: string) => void;
}) {
  const [enabled, setEnabled] = useState(source.enabled);
  const [batches, setBatches] = useState(source.original ? source.batches.map(b => b.id) : source.selected);
  const [until, setUntil] = useState(() => {
    if (!source.until) return '';
    const date = new Date(source.until);
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  });
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function save() {
    if (busy) return;
    setBusy(true); setError('');
    try {
      const response = await identityApi.save(target.id, source, enabled, batches,
        enabled && until ? new Date(until).toISOString() : null);
      onSave(response.enabled ? '已保存这个方向。反向接续仍按原设置。' : '已停止这个方向，原件和账号证明都保留。');
    } catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); }
  }
  return <section className="qq-identity__notice">
    <ChoiceRow label={name(source)} value={enabled} onChange={setEnabled} disabled={busy || !scope.active}
      options={['暂不接续', '接续到这里']}
      hint={source.original ? '原有本人资料 · 升级时保留的授权范围'
        : (source.enabled ? '已接续' : '未接续') + ' · 来源共 ' + source.experiences + ' 段可核对的经历'} />
    {enabled && <>
      {source.batches.length > 0 && <fieldset className="qq-identity__batches">
        <legend>同时接续这些导入资料</legend>
        {source.batches.map(b => <label key={b.id}>
          <input type="checkbox" checked={batches.includes(b.id)} disabled={busy}
            onChange={e => setBatches(e.target.checked ? [...batches, b.id] : batches.filter(id => id !== b.id))} />
          <span>{b.exporter ? '导出机器人 ' + b.exporter : '旧导入'} · {b.originals} 条原件
            {b.statements ? '，含 ' + b.statements + ' 条明确陈述' : ''}
            <small>{date(b.first_at)} 至 {date(b.last_at)} · {b.id.slice(0, 8)}</small></span>
        </label>)}
      </fieldset>}
      <label className="field">
        <span className="field__label">有效至（可选，最晚随总授权到期）</span>
        <input className="input" type="datetime-local" value={until} disabled={busy}
          onChange={e => setUntil(e.target.value)} />
      </label>
      <p className="card__hint">{name(source)} → {name(target)}。允许使用可核实的经历和本人事实。
        不开放聊天全文、附件或代操作，也不会开启主动联系。</p>
    </>}
    {error && <span role="alert" className="field__error">{error}</span>}
    {(enabled || source.enabled) && <button className="button button--small" type="button"
      disabled={busy || !scope.active} onClick={() => void save()}>
      {busy ? '保存中…' : enabled ? '确认这个方向' : '停止这个方向'}
    </button>}
  </section>;
}

const modes = { sealed: '完全隔离', per_window: '按窗隔离', continuous: '连续' };

export function PrivateContinuity() {
  const [overview, setOverview] = useState<Sharing>();
  const [target, setTarget] = useState('');
  const [scope, setScope] = useState<Sharing>();
  const [mode, setMode] = useState('');
  const [attempt, retry] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  useEffect(() => {
    const c = new AbortController();
    setScope(undefined); setError('');
    identityApi.review(c.signal, target || undefined).then(v => {
      if (c.signal.aborted) return;
      setOverview(v); setMode(v.mode ?? '');
      if (target) setScope(v);
    }).catch(e => { if (!c.signal.aborted) setError(explainError(e).reason); });
    return () => c.abort();
  }, [target, attempt]);
  function saved(text: string) {
    setScope(undefined); setMessage(text); retry(v => v + 1);
  }
  const current = scope?.targets?.find(t => t.id === target);
  if (!error && !overview?.mode) return null;
  return <section className="card qq-identity" aria-label="私聊记忆接续">
    <div className="qq-identity__line">
      <h2 className="card__title">私聊记忆接续</h2>
      <button type="button" className="ghost-button" onClick={() => {
        setTarget(''); saved('');
      }}>刷新范围</button>
    </div>
    <p className="card__hint">先选接收资料的窗口，再确认每个来源。本人验证和接续相互独立。</p>
    {error && <p className="field__error" role="alert">{error}</p>}
    {message && <p role="status" className="field__ok">{message}</p>}
    {overview?.mode && <>
      <div className="qq-identity__line">
        <label className="field"><span className="field__label">本人会话模式</span>
          <select className="input" disabled={busy} value={mode} onChange={e => setMode(e.target.value)}>
            {Object.entries(modes).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
          </select>
        </label>
        {mode !== overview.mode && <button className="button" type="button" disabled={busy} onClick={async () => {
          setBusy(true);
          try { await identityApi.mode(mode); saved('已更改会话模式，跨端来源需重新核对。'); }
          catch (e) { setError(explainError(e).reason); }
          finally { setBusy(false); }
        }}>保存会话模式</button>}
      </div>
      {mode !== overview.mode && <p className="card__hint">这会更改本人的所有会话。改为完全隔离会停止读取长期记忆，切换模式后原接续失效。</p>}
      {!overview.grant && <p className="card__hint">跨设备记忆召回未授权，可在下方开启总授权。新端仍需逐项确认。</p>}
      {overview.mode !== 'continuous' && <p className="card__hint">仅在连续模式下允许接续。</p>}
      {overview.targets.length < 2 ? <p className="card__hint">等待首次私聊。需要两个可核实的私聊窗口。</p> :
        <label className="field">
          <span className="field__label">接续到哪里</span>
          <select className="input" value={target} disabled={busy} onChange={e => {
            setScope(undefined); setMessage(''); setTarget(e.target.value);
          }}>
            <option value="">选择接收窗口</option>
            {overview.targets.map(w => <option key={w.id} value={w.id}>{name(w)}</option>)}
          </select>
        </label>}
      {scope && current && mode === overview.mode && <>
        {!scope.sources.length && <p className="card__hint">当前角色与人设下没有其他已核实的来源。</p>}
        {scope.sources.map(s => <Direction key={s.preview} target={current} source={s} scope={scope} onSave={saved} />)}
      </>}
    </>}
  </section>;
}
