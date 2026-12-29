import { useState } from 'react';
import { formatAsOf } from '../connectors/model';
import { explainError } from '../errors';
import { handover, type Gap, type Ledger, type Period } from '../onebotHandover';

const coverage: Record<string, string> = {
  unavailable: '原账号暂时无法读取历史', unsupported: '平台不支持历史读取', empty: '平台没有返回原件',
  partial: '只取到部分历史，剩余情况不明', reached_start: '已查到起点附近，仍以逐条核实为准',
};
const labels: Record<string, string> = {
  unverified: '证据不足或冲突', unsupported: '无法还原', self: '机器人消息', restricted: '不在准入范围',
  forgotten: '已遗忘', withdrawn: '已撤回或隐藏', handled: '已处理', live_range: '接管后或边界待核',
  received: '已接收', late: '已迟到入库', archived: '已补档', missing: '可补档',
};

function period(start: string, end: string, count: string): Period | null {
  const first = new Date(start), last = new Date(end);
  const n = count === '' ? null : Number(count);
  if (!(first < last) || last.getTime() > Date.now() || (n !== null && (!Number.isSafeInteger(n) || n < 0))) return null;
  return { start: first.toISOString(), end: last.toISOString(), candidates: n };
}

function GapSummary({ data }: {data: Gap}) {
  return <div className="handover__summary">
    <strong>群 {data.number} · 机器人 {data.receiver}</strong>
    <p>{formatAsOf(data.period[0])} 至 {formatAsOf(data.period[1])}</p>
    <p>日志候选 {data.period[2] ?? '未知'} · 可核实原件 {data.native} · 本地已存 {data.local.stored}
      （迟到 {data.local.late}，补档 {data.local.archived}）</p>
    <p>{coverage[data.coverage] ?? '历史覆盖范围不明'}</p>
    {data.state === 'archived' ? <strong>已补入 {data.added} 条，跳过 {data.skipped ?? 0} 条</strong> :
      data.state === 'recorded' ? <strong>已记录缺口，未补入消息</strong> : <>
        <p>{data.cutoff ? '只考虑 ' + formatAsOf(data.cutoff) + ' 之前的原件' : '没有可信收件边界，仅供核对'}</p>
        <p>{Object.entries(data.counts).map(([key, n]) => (labels[key] ?? '其他') + ' ' + n).join(' · ')}</p>
        {data.expires && <p className="card__hint">核对结果有效至 {formatAsOf(data.expires)}</p>}
      </>}
  </div>;
}

export function HandoverHistory({ data, busy, setBusy, refresh }: {
  data: Ledger; busy: boolean; setBusy: (busy: boolean) => void; refresh: () => void;
}) {
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [count, setCount] = useState('');
  const [preview, setPreview] = useState<Gap | null>(null);
  const [error, setError] = useState('');
  const range = period(start, end, count);
  const reset = () => { setPreview(null); setError(''); };
  const submit = async (action: 'preview' | 'record' | 'archive') => {
    if (busy || !range || (action !== 'preview' && !preview?.token)) return;
    setBusy(true);
    setError('');
    try {
      const next = await handover.history(data, range, action, action === 'preview' ? undefined : preview?.token);
      if (next.group !== data.group || next.number !== data.number || next.instance !== data.instance ||
        next.receiver !== data.receiver || Date.parse(next.period[0]) !== Date.parse(range.start) ||
        Date.parse(next.period[1]) !== Date.parse(range.end) || next.period[2] !== range.candidates) {
        setPreview(null);
        setError('来源或时段已变化，请关闭后重新核对。');
        return;
      }
      setPreview(next);
      if (action !== 'preview') refresh();
    } catch (e) { setPreview(null); setError(explainError(e).reason); }
    finally { setBusy(false); }
  };
  const recorded = data.transition;
  return <section className="qq-identity" aria-label="历史缺口">
    <p>使用原接收号 {data.receiver} 核对群 {data.number}。按本地时间填写，结束时刻不计入。候选数只供对照。</p>
    {data.partial ? <p>来源已分段，请回到原群逐段核对。</p> : <>
      {recorded?.gap_start && recorded.gap_end && <button className="ghost-button" type="button" disabled={busy}
        onClick={() => {
          reset(); setStart(formatAsOf(recorded.gap_start!).replace(' ', 'T'));
          setEnd(formatAsOf(recorded.gap_end!).replace(' ', 'T'));
        }}>填入上次空档</button>}
      <div className="handover__pair">
        <label className="field"><span className="field__label">开始时间</span>
          <input className="input" type="datetime-local" step={1} value={start} disabled={busy}
            onChange={e => { reset(); setStart(e.target.value); }}/></label>
        <label className="field"><span className="field__label">结束时间</span>
          <input className="input" type="datetime-local" step={1} value={end} disabled={busy}
            onChange={e => { reset(); setEnd(e.target.value); }}/></label>
      </div>
      <label className="field"><span className="field__label">日志候选数（可选）</span>
        <input className="input" inputMode="numeric" type="number" step={1} min={0} value={count} disabled={busy}
          onChange={e => { reset(); setCount(e.target.value); }}/></label>
      {start && end && !range && <p role="alert">请填写已结束的时间段和非负整数候选数。</p>}
      <button type="button" className="ghost-button" onClick={() => void submit('preview')} disabled={!range || busy}>核对原件</button>
      {error && <p role="alert">{error}</p>}
      {preview && <div className="qq-identity" role="status">
        <GapSummary data={preview}/>
        {!preview.state && <>
          <p>{preview.eligible ? '补档只供查阅。不会标记已读、学习或回复，已处理的原件会跳过。'
            : '没有可补入的原件。可以保留这次核对结果。'}</p>
          <div className="qq-identity__line">
            {preview.eligible > 0 && <button type="button" disabled={busy || !preview.token} className="button"
              onClick={() => void submit('archive')}>确认补档 {preview.eligible} 条</button>}
            <button type="button" disabled={busy || !preview.token} className="ghost-button"
              onClick={() => void submit('record')}>只记录缺口</button>
          </div>
        </>}
      </div>}
    </>}
    {data.records.length > 0 && <details><summary>最近核对记录（{data.records.length}）</summary>
      {data.records.map(row => <div className="qq-identity__account" key={row.receipt}>
        <span>{formatAsOf(row.at)}</span><GapSummary data={row}/>
      </div>)}
    </details>}
  </section>;
}
