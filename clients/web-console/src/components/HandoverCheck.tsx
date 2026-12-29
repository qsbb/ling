import { useState } from 'react';
import { formatAsOf } from '../connectors/model';
import { explainError } from '../errors';
import { handover, type Activity, type Check, type Choices, type Ledger, type RouteCheck,
  type SwitchAction, type SwitchResult, type Transition } from '../onebotHandover';
import { BinaryChoice } from './EditorControls';

export const steps: Record<Transition['state'], string> = {
  preparing: '原号工作，新号只留档', offline: '已停止两端参与，等待新号', paused: '两端暂时只留档',
  active: '已由新号接管', restored: '已恢复原号', released: '已允许另一号参与',
};
const pending = (state?: string) => ['offline', 'paused', 'preparing'].includes(state ?? '');
const reasons: Record<string, string> = {
  event_queue_full: '队列已满', frame_too_large: '消息帧过大', connection_lost: '连接中断', stopped: '已停止',
};
const issue: Record<string, string> = {
  offline: '未接入', dedicated: '专用接收，请到群接收核对', disabled: '已停用', changed: '配置已变化',
  unverified: '登录未核实', waiting: '等待本群首条入站', unavailable: '群来源不可用',
  worker_unconfirmed: '后台通路待核实',
};
const transport: Record<string, string> = {
  reverse_ws: '反向 WS', forward_ws: '正向 WS', http: 'HTTP', legacy: '兼容接入',
};
const labels: Record<SwitchAction, [string, string]> = {
  prepare: ['开始并行准备', '原号继续处理，新号在本群只收件留档。等新号收到本群消息后再核对。'],
  disconnect: ['先断再接', '立刻停止两端在本群的参与并记录空档。外部接入需另行切换，期间可能收不到消息。'],
  activate: ['交给新号', '新号将接手本群的新消息，原号只留档。原号已提交的操作仍在原号对账。'],
  restore: ['恢复原号', '重新核实后由原号接收。原号不可用时两端都会暂停参与。'],
  release: ['允许另一号参与', '允许之前停用的接收号在被明确点名等情况下参与，普通接收入口保持不变。'],
};

export function ActivityDetails({ data }: {data: Activity}) {
  const delay = data.lag_seconds;
  return <details>
    <summary>收发与连接记录</summary>
    <p>首条收件 {data.first_received ? formatAsOf(data.first_received) : '待核实'}</p>
    <p>末条收件 {data.last_received ? formatAsOf(data.last_received) : '待核实'}</p>
    {data.last_occurred && <p>原生时间 {formatAsOf(data.last_occurred)}
      {delay != null && (delay >= 0 ? ' · 延迟约 ' + Math.round(delay) + ' 秒' : ' · 平台时间偏快 ' + Math.ceil(-delay) + ' 秒')}</p>}
    <p>角色读到 {data.read_through ?? '未知'} · 未读 {data.unread} · 未决操作 {data.pending.length}</p>
    {data.last_send && <p>最近确认发出 {formatAsOf(data.last_send)}</p>}
    {data.connections.map((row, i) => <div key={i} className="handover__line">
      <span>版本 {row.generation} · {formatAsOf(row.opened_at)} 至 {row.closed_at ? formatAsOf(row.closed_at) : '未记录断开'}</span>
      <span>{row.verified_at ? '已核号' : '核号待确认'}{row.reason ? ' · ' + (reasons[row.reason] ?? '连接断开') : ''}
        {row.unprocessed > 0 && ' · 未处理帧 ' + row.unprocessed + '（缺收条数未知）'}</span>
    </div>)}
  </details>;
}

function Route({ data, name }: {data: RouteCheck; name: string}) {
  return <section className="handover__route" aria-label={name}>
    <strong>{name} {data.receiver}</strong>
    <p>{data.instance} · {data.namespace} · {transport[data.mode] ?? '接入方式待核实'} · 版本 {data.generation}</p>
    <p>{data.login ? '登录已核实' : '登录待核实'} · {data.worker === 'ready' ? '后台就绪' : '后台待核实'}</p>
    <p>{data.issue ? issue[data.issue] ?? '待核实' : data.ready ? '收件已核实' : '等待收件'}
      {data.held && ' · 仅留档'}</p>
    <p>{data.last_send ? '发件有回执' : '尚无发件回执'} · 未决 {data.pending.length}</p>
    <p>本人私聊{data.private_verified ? '已验证' : '待验证'}</p>
    <p>配置生效 {formatAsOf(data.enabled_at)}</p>
    {data.opened_at && <p>连接建立 {formatAsOf(data.opened_at)}</p>}
    <p>排队 {data.queue ?? '未知'} · 旧版本拒收 {data.stale_inputs}</p>
    {data.dedicated && <p>接收代次 {data.epoch} · 版本 {data.intake_revision}
      {data.intake_since && ' · ' + formatAsOf(data.intake_since)}</p>}
    <ActivityDetails data={data}/>
  </section>;
}

function Actions({ data, busy, submit }: { data: Check; busy: boolean; submit: (action: SwitchAction) => void }) {
  const [disconnect, setDisconnect] = useState(!data.source.login);
  const [action, setAction] = useState<SwitchAction | null>(null);
  const phase = data.transition?.state;
  if (data.source.dedicated || data.target.dedicated) return <p>专用群接收请到群接收页核对绑定。</p>;
  if (data.paused && !pending(phase)) return <p>本群已暂停，请先检查群来源。</p>;
  if (action) return <div className="handover__summary">
    <strong>群 {data.number} · 原号 {data.source.receiver} · 新号 {data.target.receiver}</strong>
    <p>{labels[action][1]} 私聊和其他群保持原状。</p>
    <div className="qq-identity__line">
      <button type="button" className="ghost-button" disabled={busy} onClick={() => setAction(null)}>返回核对</button>
      <button type="button" className="button" disabled={busy} onClick={() => submit(action)}>确认{labels[action][0]}</button>
    </div>
  </div>;
  const button = (key: SwitchAction, disabled = false) =>
    <button type="button" className={key === 'restore' ? 'ghost-button' : 'button'}
      disabled={busy || disabled} onClick={() => setAction(key)}>{labels[key][0]}</button>;
  if (pending(phase)) return <div className="qq-identity__line">
    {button('restore')}{button('activate', !data.target.ready || data.paused)}
  </div>;
  if (phase === 'active' || phase === 'restored') {
    return button('release', !(phase === 'active' ? data.source.ready : data.target.ready));
  }
  if (data.source.held) return <p>原号当前只留档，请从本群正在工作的接入发起换接。</p>;
  return <>
    <BinaryChoice label="选择换接方式" options={['并行准备', '先断再接']}
      value={disconnect} onChange={setDisconnect} disabled={busy}/>
    <p>{labels[disconnect ? 'disconnect' : 'prepare'][1]}</p>
    {disconnect ? button('disconnect') : button('prepare', !data.source.login)}
  </>;
}

export function HandoverCheck({ data, choices, busy, setBusy, refresh }: {
  data: Ledger; choices: Choices; busy: boolean; setBusy: (busy: boolean) => void; refresh: (saved: Transition) => void;
}) {
  const candidates = choices.instances.filter(i => i.instance !== data.instance);
  const [target, setTarget] = useState(data.transition?.to.instance ??
    (candidates.length === 1 ? candidates[0]!.instance : ''));
  const [check, setCheck] = useState<Check | null>(null);
  const [result, setResult] = useState<SwitchResult | null>(null);
  const [error, setError] = useState('');
  const run = async (action?: SwitchAction) => {
    if (busy || !target) return;
    setBusy(true);
    setError('');
    setResult(null);
    setCheck(null);
    try {
      if (action && check) {
        const saved = await handover.save(check, action);
        if (saved.group !== data.group || saved.number !== data.number ||
          saved.transition.from.instance !== data.instance || saved.transition.from.receiver !== data.receiver ||
          saved.transition.to.receiver !== check.target.receiver || saved.transition.to.instance !== target) {
          setError('结果与所选账号不同，请重新打开核对。');
          return;
        }
        setResult(saved);
        refresh(saved.transition);
        return;
      }
      const response = await handover.inspect(data.instance, data.group, target);
      if (response.group !== data.group || response.number !== data.number ||
        response.source.receiver !== data.receiver || response.source.instance !== data.instance ||
        response.target.instance !== target) {
        setError('接入或群来源已变化，请关闭后重新核对。');
        return;
      }
      setCheck(response);
      if (response.transition && response.transition.state !== data.transition?.state) refresh(response.transition);
    } catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); }
  };
  if (!candidates.length) return <p>换接需要先在渠道中添加另一个 OneBot 实例。历史缺口可以单独核对。</p>;
  return <>
    <label className="field"><span className="field__label">新接入</span>
      <select className="input" value={target} disabled={busy || pending(data.transition?.state)}
        onChange={e => { setTarget(e.target.value); setCheck(null); setResult(null); setError(''); }}>
        <option value="" disabled>请选择接入</option>
        {candidates.map(i => <option key={i.instance} value={i.instance}>
          {i.name} · {i.instance}{i.enabled ? '' : '（已停用）'}
        </option>)}
      </select>
    </label>
    <button type="button" className="ghost-button" disabled={busy || !target}
      onClick={() => void run()}>检查两端</button>
    {error && <p role="alert">{error}</p>}
    {result && <div className="handover__summary" role="status">
      <strong>{steps[result.transition.state]} · {formatAsOf(result.at)}</strong>
      {result.boundaries.map(row => <p key={row.instance}>{row.instance} · 版本 {row.generation}
        {' · 未读 ' + row.unread + ' · 未决 ' + row.pending.length}
        {row.received && ' · 末次收件 ' + formatAsOf(row.received)}</p>)}
      {pending(result.transition.state) && <p>连接完成并收到本群新消息后，请再检查两端。</p>}
    </div>}
    {check && <>
      <div className="handover__pair">
        <Route name="原号" data={check.source}/><Route name="新号" data={check.target}/>
      </div>
      <p>{check.paused ? '群已暂停参与' : check.policy === 'listed_only' ? '本群只接收获准成员的消息' :
        '沿用当前群准入设置'}。预检不发送测试消息。</p>
      <Actions data={check} busy={busy} submit={action => void run(action)}/>
    </>}
  </>;
}
