import { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { formatAsOf } from '../connectors/model';
import { explainError } from '../errors';
import { handover, type Choices, type Ledger, type Transition } from '../onebotHandover';
import { BinaryChoice } from './EditorControls';
import { ActivityDetails, HandoverCheck, steps } from './HandoverCheck';
import { HandoverHistory } from './HandoverHistory';
import '../qq-identity.css';
import './onebot-handover.css';

type Props = { instance: string; receiver: string };

function Sheet({ instance, receiver, close }: Props & { close: () => void }) {
  const title = useId();
  const modal = useRef<HTMLDialogElement>(null);
  const [choices, setChoices] = useState<Choices | null>(null);
  const [group, setGroup] = useState('');
  const [data, setData] = useState<Ledger | null>(null);
  const [gaps, setGaps] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [tick, setTick] = useState(0);
  const number = choices?.groups.find(row => row.id === group)?.number;
  function syncStep(id: string, transition: Transition) {
    setChoices(old => old && ({ ...old, groups: old.groups.map(row =>
      row.id === id ? { ...row, state: transition.state } : row) }));
  }
  function refresh(saved?: Transition) {
    if (saved) {
      syncStep(group, saved);
      setData(old => old && old.group === group ? { ...old, transition: saved } : old);
    }
    setTick(n => n + 1);
  }
  useEffect(() => {
    const dialog = modal.current;
    dialog?.showModal();
    const abort = new AbortController();
    void handover.list(instance, abort.signal).then(found => {
      if (abort.signal.aborted) return;
      setChoices(found);
      if (found.groups.length === 1) setGroup(found.groups[0]!.id);
      setGaps(found.instances.length < 2);
    }).catch(e => { if (!abort.signal.aborted) setError(explainError(e).reason); });
    return () => { abort.abort(); dialog?.close(); };
  }, [instance]);
  useEffect(() => {
    if (!number) return;
    const abort = new AbortController();
    setError('');
    void handover.records(instance, group, abort.signal).then(result => {
      if (abort.signal.aborted) return;
      if (result.group !== group || result.number !== number ||
        result.instance !== instance || result.receiver !== receiver) {
        setData(null);
        setError('当前接收号或群已变化，请关闭后刷新。');
        return;
      }
      setData(result);
      if (result.transition) syncStep(group, result.transition);
    }).catch(e => { if (!abort.signal.aborted) { setData(null); setError(explainError(e).reason); } });
    return () => abort.abort();
  }, [number, group, instance, receiver, tick]);
  const transition = data?.transition;
  const actions = { busy, setBusy, refresh };
  return createPortal(<dialog className="qq-proof handover" ref={modal} aria-labelledby={title}
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <div className="qq-identity">
      <div className="qq-identity__line">
        <h2 className="card__title" id={title}>核对换接</h2>
        <button type="button" className="ghost-button" disabled={busy} onClick={close}>关闭</button>
      </div>
      <p>当前接入 {instance} · 机器人 {receiver}</p>
      {error && <p role="alert">{error}</p>}
      {!choices && !error && <p role="status">正在读取群来源…</p>}
      {choices && (choices.groups.length === 0 ? <p>此接入还没有可以核对的群收件记录。</p> :
        <label className="field"><span className="field__label">核对的群</span>
          <select className="input" disabled={busy} value={group}
            onChange={e => { setData(null); setGroup(e.target.value); }}>
            <option value="" disabled>请选择群</option>
            {choices.groups.map(row => <option key={row.id} value={row.id}>
              {row.number}{row.state ? ' · ' + steps[row.state] : ''}
            </option>)}
          </select>
        </label>)}
      {group && !data && !error && <p role="status">正在核对接收号…</p>}
      {data && choices && <div key={data.group} className="qq-identity">
        {transition && <div className="handover__summary">
          <strong>{steps[transition.state]} · {transition.from.receiver} → {transition.to.receiver}</strong>
          <p>开始 {formatAsOf(transition.began)}{transition.effective && ' · 生效 ' + formatAsOf(transition.effective)}</p>
          {transition.gap_start && <p>空档 {formatAsOf(transition.gap_start)} 至 {transition.gap_end ?
            formatAsOf(transition.gap_end) : '尚未恢复'}</p>}
        </div>}
        <ActivityDetails data={data.activity}/>
        {data.dedicated ? <p>这是专用接收，请从群接收页核对接收权限。</p> : <>
          <BinaryChoice label="核对内容" options={['参与换接', '历史缺口']}
            value={gaps} onChange={setGaps} disabled={busy}/>
          {gaps ? <HandoverHistory data={data} {...actions}/> :
            <HandoverCheck choices={choices} data={data} {...actions}/>}
        </>}
      </div>}
      {busy && <p role="status">正在核对，请稍候…</p>}
    </div>
  </dialog>, document.body);
}

export function OneBotHandover({ instance, receiver, disabled }: Props & {disabled: boolean}) {
  const [open, setOpen] = useState(false);
  return <div className="qq-identity__line qq-identity--inline">
    <span>群接收与历史缺口</span>
    <button type="button" className="ghost-button" disabled={disabled} onClick={() => setOpen(true)}>核对换接</button>
    {open && !disabled && <Sheet instance={instance} receiver={receiver} close={() => setOpen(false)}/>}
  </div>;
}
