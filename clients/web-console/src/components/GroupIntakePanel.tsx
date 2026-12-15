import { createContext, useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import { navigate } from '../route';
import type { GroupIntake, IntakeAction } from '../types';
import { AlertIcon, CheckIcon, RefreshIcon } from './Icons';
import { messagesPath } from './system/common';

const participation = {
  choice: '授权范围内自主参与', locked: '部署方已停收', offline: '账号未接入', muted: '全局已禁发群回复',
  no_scope: '尚未指定允许接入的群或成员', archive_transport: '当前连接仅能归档，参与需核对反向连接',
  archive: '仅归档', unsupported: '账号未开放群发言', unbound: '待绑定接收账号', paused: '已停收',
  syncing: '等待服务同步', unverified: '待核对账号', reconnect: '等待重新连接',
};
const outcomes: Record<string, string> = {
  delivered: '已送达', waiting: '稍后处理', processing: '处理中', model_silence: '选择不回复',
  rule_skip: '未参与', generation_failed: '生成失败', provider_failed: '模型调用失败',
  processing_failed: '处理失败', send_failed: '回复失败', delivery_unknown: '送达未确认',
};
type Snapshot = Awaited<ReturnType<typeof api.onebotRecovery>> & {
  participation?: {mode: keyof typeof participation; last: {status:string;reason:string} | null};
};
export function participationLabel(value: Snapshot) {
  return value.participation && participation[value.participation.mode];
}
type Action = IntakeAction | 'bind';
export const groupStage = {
  paused: '群消息接收已暂停', locked: '部署方已停用群消息接收', syncing: '等待接收服务同步',
  reconnect: '等待账号重新连接', unverified: '接收账号尚未核对', waiting: '等待第一条新群消息',
  archived: '已收到群消息 · 仅归档', received: '已收到新群消息',
};
export const connectionReason: Record<string, string> = {
  access_denied: '访问权限不允许接收', receiver_mismatch: '登录账号与绑定不符',
  receiver_not_bound: '接收账号未绑定', receiver_unverified: '无法核实接收账号',
  transport_unverified: '连接未通过验证', storage_unavailable: '暂时无法保存',
  bound_group_intake_paused: '群消息接收已暂停', before_intake: '旧消息或时间早于恢复',
};
const issues = {
  deployment_mismatch: '接收服务和后台的部署配置不一致，请先核对两边的实例名单。',
  service_unavailable: '尚未收到两个服务的确认。请检查 API 与 Worker 是否都已升级并在运行。',
  locked: '部署方限制了这条连接。请联系维护者核对群消息接收权限。',
};
const captions: Record<Action, string> = {
  resume: '恢复接收', pause: '暂停接收', participate: '允许参与群聊', archive: '改为仅归档', bind: '核对接收账号',
};
const consequence: Record<Action, string> = {
  resume: '只接收恢复后的新消息。暂停期间的消息不会补收，旧档案保持只读。',
  pause: '新群消息和群撤回将停止入档，也不会触发回复。私聊不受影响。',
  participate: '允许新消息按群访问和回复规则交给 Ling。是否回复由她决定，不会处理旧档案。',
  archive: '只保存允许接收的新群消息，不交给模型，也不发言。',
  bind: '使用当前连接核实登录账号。若账号已更换，将建立新绑定，旧档案不会转给新账号。',
};
function clock(iso?: string | null) {
  return iso ? new Date(iso).toLocaleString('zh-CN', { month:'numeric',day:'numeric', hour:'2-digit',minute:'2-digit', second:'2-digit' }) : '暂无记录';
}

// 连接面板只能请求同一账号重新读群权限，不能从连接状态推断权限。
export const RefreshGroupIntake = createContext<(() => void) | null>(null);

/** 每次只允许最新一次读取提交。写入超时也先回读相应账号，不自动重试写入。 */
export function useIntake(instance: string, enabled = true) {
  const [state, set] = useState<Snapshot>();
  const [error, fail] = useState('');
  const serial = useRef(0);
  const refresh = useCallback(async () => {
    if (!enabled) return;
    const id = ++serial.current;
    try {
      const result = await api.onebotRecovery(instance);
      if (serial.current === id) { set(result); fail(''); return result; }
    } catch (err) {
      if (serial.current === id) fail(explainError(err).reason);
    }
  }, [instance, enabled]);
  useEffect(() => {
    set(undefined); fail(''); void refresh();
    return () => { serial.current++; };
  }, [refresh]);
  return { state, error, refresh };
}

function stageOf(status: Snapshot) {
  return status.intake?.state ?? (status.mode === 'paused_bound' ? 'paused' : null);
}

export function useProgressRefresh(stage: GroupIntake['state'] | null | undefined, refresh: () => void) {
  useEffect(() => {
    if (!stage || !['syncing', 'reconnect', 'unverified', 'waiting'].includes(stage)) return;
    const timer = setInterval(() => { if (!document.hidden) void refresh(); }, 8000);
    return () => clearInterval(timer);
  }, [refresh, stage]);
}

export function GroupNotice({ instance, open }: { instance: string; open: () => void }) {
  const { state, error, refresh } = useIntake(instance);
  const stage = state && stageOf(state);
  const issue = state?.intake?.issue;
  useProgressRefresh(stage, refresh);
  if (error) return <div className="ch-note">无法核对群消息状态<button className="ch-text" onClick={() => void refresh()}>重新检查</button></div>;
  if (!state || (!stage && (!state.enabled || state.epoch > 0)) ||
      (stage && ['archived', 'received'].includes(stage) && !issue)) return null;
  const paused = stage === 'paused';
  return <div className={`ch-note${stage === 'waiting' && !issue ? ' is-quiet' : ''}`}>
    <AlertIcon size={17} /><div><strong>{stage ? groupStage[stage] : '需要核对群消息接收账号'}</strong>
      {issue ? <p>{issues[issue]}</p> : paused && <p>新群消息不会入档或回复。私聊不受影响。</p>}
    </div>
    <button className="ch-plain" onClick={open}>{issue ? '检查原因' : paused ? '检查并恢复' : '查看进度'}</button>
  </div>;
}

function Steps({ instance, managed }: { instance: string; managed?: boolean }) {
  return <details className="ch-steps"><summary>查看部署检查步骤</summary>
    <ol>
      <li>核对 API 与 Worker 的版本、服务状态和运维限制。实例为 <code>{instance}</code>。</li>
      {!managed && <li>旧版服务如需恢复，在双方的 <code>LING_ONEBOT_RECOVERY_INSTANCES</code> 中追加该实例，保留其他值并重建两个服务。</li>}
      <li>让 NapCat 重新连接，核对绑定和登录账号，再等一条允许接收的新消息。</li>
    </ol>
  </details>;
}

function Progress({ value }: { value: GroupIntake }) {
  const { state, issue, api_applied, worker_applied, received_at, live } = value;
  return <>
    {issue && <p role="status">{issues[issue]}</p>}
    {state === 'syncing' && <div className="ch-progress">
      <span>接收服务 · {api_applied ? '已同步' : '等待确认'}</span>
      <span>后台任务 · {worker_applied ? '已同步' : '等待确认'}</span>
    </div>}
    {state === 'reconnect' && <p>请让 NapCat 重新连接到 Ling。不会主动发送测试消息。</p>}
    {state === 'unverified' && <p>请核对反向连接、绑定账号与发送端登录账号，确认一致后再检查。</p>}
    {state === 'waiting' && <p>请等待允许接收的群消息。连接心跳和历史消息不计入本次结果。</p>}
    {received_at && <p>最近接收于 {clock(received_at)}。{live ? '实际回复与投递请查看消息排查。' : '没有交给模型或触发发言。'}</p>}
  </>;
}

export function GroupIntakePanel({ instance, back }: { instance: string; back: () => void }) {
  const {state, error, refresh} = useIntake(instance);
  const [pending, confirm] = useState<Action | null>(null);
  const [busy, setBusy] = useState(false);
  const submitted = useRef(false);
  const [note, inform] = useState('');
  const [uncertain, setUncertain] = useState(false);
  const intake = state?.intake;
  const stage = state && stageOf(state);
  const paused = stage === 'paused';
  const policy = state?.participation;
  const last = policy?.last;
  const ws = state?.reverse_ws;
  const listener = ws?.listener_history;
  const evidence = ws?.current_binding;
  const rejection = evidence?.last_recovery_reason;
  const waiting = stage && ['reconnect', 'syncing', 'unverified', 'waiting'].includes(stage);
  useEffect(() => {
    if (busy || pending || uncertain || error || !intake || (!waiting && !intake.issue && intake.can_change && !intake.managed)) return;
    const timer = setInterval(() => {
      if (!document.hidden) void refresh();
    }, waiting || !intake?.can_change ? 3000 : 12000);
    return () => clearInterval(timer);
  }, [busy, pending, waiting, uncertain, error, intake?.can_change, intake?.issue, intake?.managed, refresh]);
  const canBind = state?.enabled && !paused && (intake
    ? intake.can_change && !intake.verified
    : state.epoch === 0 && state.intake === null);
  async function change(action: Action) {
    if (submitted.current || busy || !state || error || uncertain || (action === 'bind' ? !canBind : !intake?.can_change)) return;
    submitted.current = true;
    setBusy(true); inform(''); confirm(null);
    try {
      if (action === 'bind') await api.bindOnebotRecovery(instance, state.epoch);
      else if (intake) await api.changeOnebotIntake(instance, state.epoch, intake.revision, action);
      const current = await refresh();
      if (!current) setUncertain(true);
      else if (action === 'bind') inform('已核对账号。如已换号，请让 NapCat 重新连接。');
    } catch (e) {
      const latest = await refresh();
      setUncertain(!latest);
      inform(!latest ? '提交结果未确认。先重新检查，避免重复操作。'
        : latest.epoch !== state.epoch || latest.intake?.revision !== intake?.revision
          ? '设置已变化，已重新读取当前状态。' : explainError(e).reason);
    } finally { submitted.current = false; setBusy(false); }
  }
  const checkAgain = async () => {
    confirm(null);
    if (await refresh()) { setUncertain(false); inform(''); }
  };
  if (uncertain || error) return <div className="ch-panel ch-intake">
    <div className="ch-head" role="alert"><span className="ch-icon is-warn"><AlertIcon/></span>
      <div><h3>{uncertain ? '提交结果未确认' : '无法核对群消息状态'}</h3>
        {error && <p>{error}</p>}
        {uncertain && <p>先重新检查，避免重复操作。</p>}
      </div>
      <button type="button" aria-label="重新检查" className="ch-plain" onClick={() => void checkAgain()}>重新检查</button>
    </div>
  </div>;
  const canAct = !busy;
  const done = stage === 'received' || stage === 'archived';
  return <div className="ch-panel ch-intake">
    <div className="ch-head" aria-live="polite"><span className={`ch-icon ${done ? 'is-green' : 'is-warn'}`}>{done ? <CheckIcon/> : <AlertIcon/>}</span>
      <div><h3>{(state && participationLabel(state)) || (stage ? groupStage[stage] : state ? state.epoch ? '检查群消息接收' : '核对群消息接收账号' : '正在读取群消息状态')}</h3>
        {last && <p>最近一条 · {outcomes[last.status] ?? '处理结果未知'} · {last.reason}</p>}
        {policy && !last && !intake && policy.mode === 'choice' && <p>暂无可核对的群消息，请检查平台是否上报群消息。</p>}
        {paused && <p>这个账号已绑定。接收暂停期间，群消息和群撤回不会入档，私聊保持原样。</p>}
        {intake && <Progress value={intake}/>}
        {(policy?.mode === 'muted' || (!policy && intake?.requested && (intake.live || intake.verified) && intake.group_reply_enabled === false)) &&
          <p>全局已暂停发送群聊回复。<button type="button" className="ch-text"
            onClick={() => navigate('/settings/dialogue?tab=groups')}>查看群聊设置</button></p>}
        {state && !intake && (!policy || canBind) && <p>{canBind ? '绑定前请确认当前账号正确。' : '当前服务未提供网页接收设置。'}</p>}
      </div>
      <button type="button" className="ch-icon-button" aria-label="重新检查" title="重新检查" disabled={busy}
        onClick={() => void checkAgain()}><RefreshIcon size={16}/></button>
    </div>
    {note && <p role="status">{note}</p>}
    {paused && <div className="ch-part"><strong>恢复后会发生什么</strong>
      <p>{consequence.resume}{(intake?.wants_live ?? intake?.live) ? '核验通过后按群访问和发言规则自主参与。' : '先仅归档，不启用模型读取和发言。'}</p>
    </div>}
    {(paused || intake?.issue || (state && !intake && !policy)) && <Steps instance={instance} managed={intake?.managed}/>}
    {state && <details className="ch-steps"><summary>查看收发记录</summary>
      <p>最近私聊上报　{clock(listener?.last_private_frame_at)}</p>
      <p>最近群聊上报　{clock(listener?.last_group_frame_at ?? intake?.paused_at)}</p>
      {!!intake?.paused_count && <p>暂停时拦下 {intake.paused_count} 次上报，最近一次在 {clock(intake.paused_at)}。</p>}
      {rejection && <p>最近一次未接收　{connectionReason[rejection] ?? '原因未确认'} · {clock(evidence?.last_recovery_rejection_at)}</p>}
      <button className="ch-text" onClick={() => navigate(messagesPath + '&onebot=' + encodeURIComponent(instance))}>排查这条连接的消息 →</button>
    </details>}
    {pending ? <div className="ch-part" role="alertdialog" aria-label={captions[pending]}>
      <p>{consequence[pending]}</p><div className="ch-actions">
        <button className="ch-text" onClick={() => confirm(null)}>取消</button>
        <button className="ch-button" disabled={!canAct} onClick={() => void change(pending)}>确认{captions[pending]}</button>
      </div></div> : state && <div className="ch-actions ch-part">
      {paused && <button className="ch-text" onClick={back} disabled={busy}>保持暂停</button>}
      {paused && intake?.can_change && <button className="ch-button" disabled={!canAct}
        onClick={() => void change('resume')}>恢复接收</button>}
      {intake?.requested && intake.can_change && <>
        <button className="ch-text" disabled={!canAct} onClick={() => confirm('pause')}>暂停接收</button>
        {intake.live ? <button className="ch-text" disabled={!canAct} onClick={() => confirm('archive')}>改为仅归档</button>
          : intake.verified && <button className="ch-button" disabled={!canAct} onClick={() => void change('participate')}>允许参与群聊</button>}
      </>}
      {canBind && <button className="ch-plain" disabled={!canAct}
        onClick={() => confirm('bind')}>核对接收账号</button>}
      {busy && <span role="status">正在确认设置…</span>}
    </div>}
  </div>;
}
