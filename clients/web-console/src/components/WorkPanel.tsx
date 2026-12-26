import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { directionState, useDirections } from './GoalDirections';
import { WorkInvitation } from './WorkInvitation';
import { explainError } from '../errors';
import { computerTaskPath } from '../computerUse';
import { CommissionNote, CommissionPreview, fieldTitle } from './WorkComputer';
import { navigate } from '../route';
import { formatSessionTime } from '../format';
import { privateSourcesChanged, watchPrivateSources, type PrivateWorkChange } from '../privateWorks';
import type { GoalRecord } from '../types';
import { requestKey, work, type Assignment, type Detail, type TextCheck, type Item, type WorkEvent, type LinkedJob, type WorkWindow } from '../work';
import '../work.css';

const labels: Record<string, string> = {
  tool: '等待工具', tool_registered: '登记工具调用', tool_started: '领取工具调用', tool_blocked: '工具未执行',
  read_tool: '重读工具回执', approve_tool: '允许本次调用', approve_rewrite: '已批准再次调用', tool_dispatch: '开始外部调用',
  tool_result: '记录工具结果', tool_late: '工具结果已过时', stop_tool: '停止调用', denied: '未获许可',
  plan_recovered: '找回保留稿', timeout: '调用超时',
  waiting_job: '等待作业回执', job_queued: '作业已排队',
  wait_job: '等待原作业', job_receipt: '取得作业结果', restore_review: '备份恢复后待核对', succeeded: '已成功', running: '进行中',
  already_satisfied: '已有符合条件的内容', computer_reviewed: '已验收本机结果',
  ready: '待继续', thinking: '正在考虑', completed: '已完成', paused: '已暂停', cancelled: '已停止',
  receipt: '等待交付核实', negotiation: '需要协商', review: '需要复核', expired: '已过期', children: '等待助手',
  knowledge_changed: '等待资料更新', knowledge_updated: '资料有变化', wait_elapsed: '等候时间已到',
  goal_changed: '等待方向更新', goal_updated: '方向已更新', input: '等待补充', budget: '额度用完', delivering: '待交付',
  permission: '待本人授权', pending: '尚未发送', delivered: '已送达', queued: '等待发送', sending: '正在发送', sent: '已发出，送达待确认',
  unknown: '结果未知', failed: '未成功', blocked: '受限', unsupported: '渠道不支持', stop_unconfirmed: '停止未确认',
  active: '执行中', accepted: '已核对', approval: '等待授权', returned: '待核对', question: '有疑问',
  prepared: '待执行', stopping: '正在停止', discarded: '未采纳', rejected: '已退回',
  draft_requested: '决定动笔', draft_unchanged: '原稿未变', draft_unavailable: '未取得完整正文',
  artifact: '保存并读回', check: '检查引文', read: '打开作品', verified: '核对成品', next_cycle: '已安排下次',
  invitation_allowed: '允许考虑邀请', invitation_withdrawn: '已撤回邀请许可',
  created: '已登记', plan: '调整步骤', delegate: '委派', ask: '提出问题', wait: '稍后继续', answer: '已补充',
  notice_promised: '已答应完成后告知', notice_fulfilled: '本次送达也履行了完成通知', read_withdrawn: '已关闭取阅',
  withdraw: '撤回外送', delivery: '交付状态更新', native: '外部回执', child: '助手进度', invalid: '动作未通过',
  search: '检索资料', decision_unavailable: '暂时无法判断', sources_changed: '资料变动', missed: '错过时段',
  refresh: '重新核对资料', change_delivery: '更改交付约定', cancel_notice: '取消发送',
  revoke_delivery: '撤销发送许可', allow_delivery: '授权发送', reconcile: '核对回执', extend: '增加额度', stop_child: '停止助手',
  decline: '拒绝委派', dismiss: '结束委派', reply: '回复助手', follow_up: '追问助手', read_report: '重读助手报告', switch: '切换事项',
  priority: '选为下一件事', priority_expired: '条件已变，取消优先顺序',
  revise: '更改要求', pause: '暂停', resume: '继续', reschedule: '改期', cancel: '停止', approve: '授权',
};
const label = (state: string) => labels[state] ?? state;
const button = 'button button--small';
const instant = (raw: string) => raw ? new Date(raw).toISOString() : null;

function readChecks(form: FormData): TextCheck[] {
  return ['include', 'exclude'].flatMap(key => String(form.get(key) || '').split('\n')
    .map(line => line.trim()).filter(Boolean).map(text => ({ text, present: key === 'include' })));
}

function JobRequirement({ kind, required = false, review = false }: { kind: string; required?: boolean; review?: boolean }) {
  return <label>
    <input name="require_job" type="checkbox" defaultChecked={required} />
    {review ? '本机结果经我验收后才能完成'
      : kind === 'notepad' || kind === 'computer' ? '最新稿写入并核验后才能完成'
      : kind === 'desktop' ? '原作业写入并核验后才能完成' : '取得有效视频描述后才能完成'}
  </label>;
}

function RevisionJob({ item }: { item: Detail }) {
  const job = item.job_check;
  const choose = (!job || job.kind === 'computer') && !item.interval_days && !item.external_blocked
    && (item.source === 'owner' || item.source === 'chat');
  const [fields, setFields] = useState<LinkedJob[]>([]);
  const [selected, select] = useState('');
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!choose) return;
    let live = true;
    work.sources().then(rows => {
      if (live) setFields(rows.filter(j => j.ref.startsWith('computer:') && j.revision));
    }).catch(() => { if (live) setFailed(true); });
    return () => { live = false; };
  }, [choose]);
  const field = choose && fields.find(j => j.ref === selected);
  return <>
    {choose && fields.length > 0 && <label>{fields.some(f => f.check) ? '关联电脑范围' : '关联电脑编辑区'}
      <select value={selected} onChange={event => select(event.target.value)}>
        <option value="">{job ? '保留原授权版本' : '不关联'}</option>
        {fields.map(j => <option key={j.ref} value={j.ref}>{fieldTitle(j)}</option>)}
      </select>
    </label>}
    {choose && failed && <small>暂时无法读取电脑授权，可重新打开改约面板重试。</small>}
    {field && <>
      <input type="hidden" name="computer_id" value={field.ref.slice('computer:'.length)} />
      <input type="hidden" name="computer_revision" value={field.revision} />
      {field.check ? <CommissionNote target={field} /> : <small>更新后将重新起稿。替换编辑区前还要核对原文并确认。</small>}
    </>}
    {field ? <JobRequirement key={field.ref} kind="computer" review={!!field.check} required={job?.required ?? true} />
      : job && <JobRequirement key="original" {...job} review={!!item.computer_field?.check} />}
  </>;
}

function CheckFields({ checks = [] }: { checks?: TextCheck[] }) {
  const lines = (present: boolean) => checks.filter(c => c.present === present).map(c => c.text).join('\n');
  return <details>
    <summary>逐字验收</summary>
    <div className="work-pair">
      <label>必须包含<textarea rows={2} name="include" defaultValue={lines(true)} /></label>
      <label>不得出现<textarea rows={2} name="exclude" defaultValue={lines(false)} /></label>
    </div>
    <small>每行一项，每项最多 180 字，共 12 项。只核对成品中的原文。</small>
  </details>;
}

function windowTitle(w: WorkWindow) {
  return [w.title, w.channel === 'web' ? 'Web' : w.channel, w.window_id.slice(-6)].join(' · ');
}

function NewWork({ done, syncVersion }: { done: () => void; syncVersion: number }) {
  const [sessions, setSessions] = useState<WorkWindow[]>([]);
  const [failedWindows, setFailedWindows] = useState(false);
  const { goals, refresh, error: goalError } = useDirections(syncVersion);
  const [goal, selectGoal] = useState<GoalRecord>();
  const available = goals?.filter(g => g.state === 'active') ?? [];
  const staleGoal = goal && !available.some(g => g.goal_id === goal.goal_id && g.revision === goal.revision);
  const [jobs, setJobs] = useState<LinkedJob[]>([]);
  const [source, setSource] = useState('');
  const linked = jobs.find(j => j.ref === source);
  const original = sessions.find(s => s.window_id === linked?.window_id);
  const [delivery, setDelivery] = useState('none');
  const [repeat, setRepeat] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const previous = useRef({ fingerprint: '', key: '' });
  useEffect(() => {
    work.windows().then(rows => {
      if (Array.isArray(rows)) setSessions(rows);
      else setFailedWindows(true);
    }).catch(() => setFailedWindows(true));
    work.sources().then(rows => setJobs(rows)).catch(() => setJobs([]));
  }, []);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (staleGoal) return;
    const form = new FormData(event.currentTarget);
    const field = (key: string) => String(form.get(key) ?? '').trim();
    const data = { checks: readChecks(form), objective: field('objective'), requirements: field('requirements'), material: field('material'),
      delivery, job: source || null, ...(linked ? { require_job: form.has('require_job') } : {}),
      ...(linked?.ref.startsWith('computer:') ? { job_revision: linked.revision } : {}),
      window_id: linked?.window_id || field('window') || null, goal_id: goal?.goal_id ?? null, goal_revision: goal?.revision,
      interval_days: repeat ? Number(repeat) : null, missed: field('missed') || 'once',
      due: instant(field('due')), deadline: instant(field('deadline')) };
    const fingerprint = JSON.stringify(data);
    if (previous.current.fingerprint !== fingerprint) previous.current = { fingerprint, key: requestKey() };
    setBusy(true);
    setError('');
    try { await work.create(data, previous.current.key); done(); }
    catch (e) { setError(explainError(e).reason); if (goal) void refresh(); }
    finally { setBusy(false); }
  };
  return <form onSubmit={submit} className="work-fields">
    <label>想交给她的事<input name="objective" maxLength={800} required /></label>
    <label>完成要求<textarea name="requirements" maxLength={3000} rows={2} /></label>
    <CheckFields />
    <label>可用资料<textarea name="material" maxLength={16000} rows={3} /></label>
    {jobs.length > 0 && <label>关联作业<select value={source} onChange={e => { setSource(e.target.value); setRepeat(''); }}>
      <option value="">不关联</option>
      {jobs.map(j => j.ref.startsWith('computer:')
        ? <option key={j.ref} value={j.ref}>{fieldTitle(j)}</option>
        : j.ref === 'notepad:paired'
        ? <option key={j.ref} value={j.ref}>写入记事本 · {j.name}</option>
        : j.ref.startsWith('video:')
          ? <option key={j.ref} value={j.ref}>读取原视频 · {formatSessionTime(j.at)} · {j.ref.slice(-6)}</option>
          : <option key={j.ref} value={j.ref}>{j.window_id ? '视频读取' : '桌面写入'} · {formatSessionTime(j.at)} · {label(j.state)} · {j.ref.slice(-6)}</option>)}
    </select></label>}
    {linked?.ref.startsWith('computer:')
      ? linked.check ? <CommissionNote target={linked} />
        : <small>确认稿件后才会替换本机编辑区的原文，最多 12000 字符。发送给联系人仍按交付约定执行。</small>
      : linked?.ref === 'notepad:paired'
      ? <small>每次写入前都要核对电脑和最新稿件。记事本最多写入 2000 字符。</small>
      : linked?.ref.startsWith('video:')
        ? <small>{original ? windowTitle(original) : '原私聊'} · 读取前需核对本次视频和模型。</small>
        : linked && <small>等原作业结束后继续。{linked.window_id ? '视频描述仅用于原私聊。' : '仅读取桌面执行状态。'}</small>}
    {linked && <JobRequirement key={linked.ref} review={!!linked.check} kind={linked.ref.slice(0, linked.ref.indexOf(':'))} required={linked.ref.startsWith('computer:')} />}
    {(available.length > 0 || goal) && <label>关联方向<select name="goal"
      value={staleGoal ? 'stale' : goal?.goal_id ?? ''}
      onChange={e => selectGoal(available.find(g => g.goal_id === e.target.value))}>
      {staleGoal && <option disabled value="stale">请重新选择</option>}
      <option value="">不关联</option>
      {available.map(g => <option key={g.goal_id} value={g.goal_id}>{g.title}</option>)}
    </select></label>}
    {goalError && <p role="alert">暂时读不到方向。<button type="button" className={button} onClick={() => void refresh()}>重试</button></p>}
    {staleGoal ? <p role="alert">所选方向已变化，请重新选择。</p> : goal?.note && <small>{goal.note}</small>}
    <div className="work-pair">
      <label>开始时间<input name="due" type="datetime-local" required={!!repeat} /></label>
      <label>截止时间<input name="deadline" type="datetime-local" /></label>
      <label>周期<select value={repeat} disabled={!!linked} onChange={e => setRepeat(e.target.value)}>
        <option value="">只做一次</option><option value="1">每天</option><option value="7">每周</option>
      </select></label>
      {repeat && <label>错过一个周期<select name="missed"><option value="once">合并补做一次</option>
        <option value="skip">跳过</option></select></label>}
      <label>交付<select value={delivery} onChange={e => setDelivery(e.target.value)}>
        <option value="none">只保存作品</option><option value="notify">完成后通知</option>
        <option value="deliver">送达才算完成</option>
      </select></label>
    </div>
    {repeat && delivery !== 'none' && <small>将授权按此周期发送到原私聊。可单独取消本期通知，或更改整个系列的约定。</small>}
    {delivery !== 'none' && linked?.window_id && <p>授权发送到视频所在的原私聊 · {original ? windowTitle(original) : linked.window_id.slice(-6)}</p>}
    {!linked?.window_id && <label>{delivery === 'none' ? '关联私聊' : '授权发送到'}
      <select key={delivery === 'none' ? 'origin' : 'destination'} name="window" required={delivery !== 'none'} defaultValue="">
        <option value="">{delivery === 'none' ? '不关联' : '选择本人私聊'}</option>
        {sessions.map(s => <option key={s.window_id} value={s.window_id}>{windowTitle(s)}</option>)}
      </select>
    </label>}
    {!linked?.window_id && failedWindows && <small role="alert">未能读取可用私聊，请重新打开表单。</small>}
    {error && <p role="alert">{error}</p>}
    <button className={button} disabled={busy || !!staleGoal}>登记事项</button>
  </form>;
}

type Command = (action: string, data?: object) => void;

const toolNames: Record<string, string> = { 'media.watch_video': '读取视频', 'desktop.write': '写入记事本', 'computer.write': '替换选定编辑区', 'computer.perform': '电脑委托', 'work.inspect': '核对稿件', 'clock.now': '查阅时间' };

function ToolCall({ a, act }: { a: Assignment; act: Command }) {
  const proposal = a.tool_proposal;
  const desktop = a.tool === 'desktop.write';
  const field = a.tool === 'computer.write';
  const perform = a.tool === 'computer.perform';
  const rewrite = (desktop || field || perform) && proposal?.rewrite === true;
  const video = a.tool === 'media.watch_video';
  const name = proposal?.name ?? (a.tool ? toolNames[a.tool] ?? a.tool : '工具调用');
  return <div className="work-branch">
    <strong>{name} · {label(a.state)}</strong>
    {a.state === 'approval' && <>
      {proposal ? <>
        <p>{perform ? '本机范围' : field ? '本机编辑区' : desktop ? '配对电脑' : video ? '视频模型' : proposal.kind.toUpperCase()} · {proposal.destination}</p>
        {field && <p>稿件 #{String(proposal.args.ref)} · 授权第 {String(proposal.args.revision)} 版</p>}
        {perform ? <CommissionPreview args={proposal.args} repeat={rewrite} />
          : video ? <p>原私聊视频 · {String(proposal.args.evidence_id)}</p>
          : <pre>{desktop || field ? String(proposal.args.text) : JSON.stringify(proposal.args, null, 2)}</pre>}
        <small>{perform ? '此次批准不包含发送文件。' : field ? (rewrite ? '相同文字已经写入过。确认后会再次替换当前内容。' : '将用上方原文替换编辑区全部内容并回读。')
          : rewrite ? '相同文字此前已写入。确认后会再次打开记事本并写入上方原文。'
          : desktop ? '将在电脑上打开记事本并写入上方原文。'
          : video ? '优先使用已有描述。否则将视频抽帧发送给上方模型，可能计费。'
          : '仅允许将这些参数发送一次，外部服务可能计费。'}有效至 {formatSessionTime(a.expires_at)}</small>
      </> : <p>调用条件已变化，请拒绝后重新核对。</p>}
      <div className="work-actions">
        {proposal && <button className={button}
          onClick={() => act(rewrite ? 'approve_rewrite' : 'approve_tool', { target: a.id })}>
          {perform ? (rewrite ? '确认再次委托' : '批准本次委托') : rewrite ? '确认再次写入' : field ? '确认替换并回读' : desktop ? '允许本次写入' : video ? '允许本次读取' : '允许本次调用'}
        </button>}
        <button className={button} onClick={() => act('stop_tool', { target: a.id })}>拒绝调用</button>
      </div>
    </>}
    {a.state === 'unknown' && <p>未能核实这次调用，系统不会自动重发。</p>}
    {field && a.state === 'already_satisfied' && <p>未重复写入。请核对现状，必要时修订验收要求。</p>}
    {(desktop || field) && a.receipt.verified && <small>已核验写入</small>}
    {field && a.state === 'succeeded' && !a.receipt.verified && <small>当前无法复核原稿或授权。</small>}
    {perform && a.receipt.verified && <small>{a.receipt.version
      ? `本机第 ${a.receipt.version} 个导出版本已验收` : '本机结果已验收'}
      {a.receipt.local_version && ` · 版本库 v${a.receipt.local_version}`}</small>}
    {perform && a.state === 'succeeded' && !a.receipt.verified && <small>当前无法复核原委托或授权。</small>}
    {(field || perform) && a.computer_run && <button type="button" className={button}
      onClick={() => navigate(computerTaskPath(a.computer_run!))}>查看电脑任务</button>}
    {a.receipt.data && <details>
      <summary>查看工具结果</summary>
      {a.receipt.truncated && <small>仅显示部分结果</small>}
      <pre>{a.receipt.data}</pre>
      {a.receipt.observed_at && <small>{formatSessionTime(a.receipt.observed_at)}</small>}
    </details>}
    {['prepared', 'active', 'waiting_job'].includes(a.state) &&
      <button className={button} onClick={() => act('stop_tool', { target: a.id })}>停止调用</button>}
  </div>;
}

type ReadDraft = (ref: number, button: HTMLButtonElement) => Promise<void>;

function Steps({ detail, read }: { detail: Detail; read: ReadDraft }) {
  const titles = new Map(detail.plan.map(step => [step.name, step.task]));
  const joined = (names: string[]) => names.map(name => titles.get(name) ?? name).join('、');
  return <ol aria-label="当前步骤" className="work-steps">
    {detail.plan.map(step => {
      const proof = detail.step_results?.find(record => record.name === step.name);
      const ref = proof?.ref;
      const helpers = detail.attempts.filter(a => a.step === step.name && !a.superseded);
      const pending = ['returned', 'question', 'approval', 'active', 'prepared']
        .find(state => helpers.some(a => a.state === state));
      const status = proof?.state === 'accepted' ? '已采纳报告'
        : proof?.state === 'draft' ? '已保存'
        : proof?.state === 'waiting' ? '等待前置'
        : pending ? label(pending)
        : proof && !['cancelled', 'completed'].includes(detail.state) ? '可继续' : '';
      return <li key={step.name}>
        <div>
          <span>{step.task}{step.required === false && <small> · 可选</small>}</span>
          {status && <strong>{status}</strong>}
          {typeof ref === 'number' && proof?.state === 'draft' &&
            <button type="button" className={button} onClick={event => void read(ref, event.currentTarget)}>查看稿件 #{ref}</button>}
        </div>
        {!!step.requires?.length && <small>前置 · {joined(step.requires)}</small>}
        {!!step.any_of?.length && <small>任选其一 · {joined(step.any_of)}</small>}
        {!!step.optional?.length && <small>参考 · {joined(step.optional)}</small>}
      </li>;
    })}
  </ol>;
}

function Branch({ a, act, step }: { a: Assignment; act: Command; step?: string }) {
  const p = a.proposal;
  const runner = a.runner === 'internal' ? '内部助手' : a.runner;
  const stopNotice = <>
    {a.input_withheld && <small>任务和材料未交出。</small>}
    {a.local_stopped === true
      ? <small>本机实例已退出，不会自动重发。</small>
      : a.local_stopped === false ? <small>本机停止待核对，不会自动重发。</small> : null}
  </>;
  if (a.superseded || (a.state === 'approval' && !p)) {
    const canEnd = ['approval', 'prepared', 'active', 'returned', 'question'].includes(a.state);
    return <div className="work-branch">
      <strong>{runner} · {canEnd ? '已失效' : label(a.state)}</strong>
      {stopNotice}
      {canEnd && <div className="work-actions">
        <button className={button} onClick={() => act('stop_child', { target: a.id })}>结束失效委派</button>
      </div>}
    </div>;
  }
  return <div className="work-branch">
    <strong>{runner} · {label(a.state)}</strong>
    {stopNotice}
    {step && <small> · {step}</small>}
    {a.task && !p && a.task !== step && <p>{a.task}</p>}
    {a.calls != null && <div><small>调用 {a.calls} 次{!!a.follow_ups && ` · 追问 ${a.follow_ups} 次`}
      {a.input_ref && ` · 使用稿件 #${a.input_ref}`}</small></div>}
    {a.receipt.usage && <small>{a.receipt.tokens == null ? '用量未知' : '执行器报告 ' + a.receipt.tokens + ' tokens'}</small>}
    {p && <>
      <p>{p.ticket.destination} / {p.ticket.model} · 网络 {p.ticket.network} · 授权期限 {formatSessionTime(a.expires_at)}</p>
      <p>{p.ticket.probe
        ? <>工作进程 {p.ticket.probe.version} · {p.ticket.probe.handshake ? '握手成功' : '仅版本'}</>
        : '尚未取得工作进程的探测回执'}</p>
      <small>任务说明</small>
      <pre>{p.task}</pre>
      {p.input && <>
        <small>外送材料{a.input_ref && ` · 稿件 #${a.input_ref}`}</small>
        <pre>{p.input}</pre>
      </>}
      <p>仅授权这次任务及上方资料。外部服务可能计费，撤回后仍可能保留已接收的内容。</p>
      <div className="work-actions"><button className={button} onClick={() => act('approve', { target: a.id })}>允许本次外送</button>
        <button className={button} onClick={() => act('decline', { target: a.id })}>拒绝</button></div>
    </>}
    {a.receipt.report && <>
      <details>
        <summary>{a.state === 'question' ? '助手提问' : a.receipt.output_kind === 'file' ? '交回文件' : '助手报告'}</summary>
        <pre>{a.receipt.report}</pre>
        {a.receipt.review && <p>核对意见 · {a.receipt.review}</p>}
      </details>
      {a.receipt.output_kind === 'file' && a.receipt.assistant_reply && <details>
        <summary>助手说明</summary>
        <pre>{a.receipt.assistant_reply}</pre>
      </details>}
    </>}
    {['active', 'prepared', 'question'].includes(a.state) &&
      <button className={button} onClick={() => act('stop_child', { target: a.id })}>停止此助手</button>}
  </div>;
}

const deliveryNames: Record<string, string> = {
  none: '只保存作品', notify: '完成后通知', deliver: '送达才算完成',
};

function Delivery({ item, act }: { item: Item; act: Command }) {
  const { mode, state } = item.delivery;
  const [next, choose] = useState(mode);
  const series = !!item.interval_days;
  const proof = item.delivery_authorization;
  const pending = state === 'pending' || state === 'queued';
  const revocable = item.series_authorized || pending;
  const editable = !item.sources_changed && item.state !== 'cancelled' && item.state !== 'expired';
  const change = editable && item.can_deliver && !['sending', 'sent', 'unknown', 'delivered'].includes(state);
  const grant = editable && ['permission', 'blocked', 'failed', 'cancelled', 'unsupported'].includes(state);
  if (state === 'none' && !change) return null;
  return <div className="work-branch">
    <strong>{deliveryNames[mode]}{state !== 'none' && ' · ' + label(state)}</strong>
    {item.audience && <div><small>原私聊 · {windowTitle(item.audience)}</small></div>}
    {proof && <small>第 {proof.revision} 版授权{series && (proof.series ? ' · 整个系列' : ' · 仅本期')} · {formatSessionTime(proof.at)}</small>}
    {!proof && series && item.series_authorized && <small>系列已授权</small>}
    {pending && proof === null && <small>无法核实发送许可。请撤销后重新授权。</small>}
    <div className="work-actions">
      {grant && <>
        <button className={button} onClick={() => act('allow_delivery', { text: mode })}>
          {series ? '仅授权本期' : mode === 'deliver' ? '授权交付原私聊' : '授权通知原私聊'}</button>
        {series && <button className={button} onClick={() => act('allow_delivery', { text: mode, series: true })}>
          授权整个系列</button>}
      </>}
      {['pending', 'queued', 'permission'].includes(state) && <button className={button} onClick={() => act('cancel_notice')}>
        {series && mode === 'notify' ? '取消本期通知' : '取消发送'}</button>}
      {revocable && <button className={button} onClick={() => act('revoke_delivery')}>
        {item.series_authorized ? '撤销系列发送许可' : '撤销发送许可'}</button>}
      {['unknown', 'sent'].includes(state) && <button className={button} onClick={() => act('reconcile')}>核对回执</button>}
    </div>
    {revocable && <small>{item.series_authorized
      ? '撤销会停止本期及后续的未发消息，保留交付约定。'
      : '撤销后保留交付约定。'}{['sending', 'sent', 'unknown'].includes(state) && '已发出的消息仍需核对回执。'}</small>}
    {change && <details>
      <summary>更改交付约定</summary>
      <div className="work-fields">
        <label>新的交付方式<select value={next} onChange={e => choose(e.target.value)}>
          {Object.entries(deliveryNames).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select></label>
        {next !== mode && <small>{next === 'none'
          ? '取消原来的发送约定，保留作品。'
          : '旧的发送授权同时取消。更改后需单独授权才能发送。'}</small>}
        <button className={button} disabled={next === mode} onClick={() => act('change_delivery', { delivery: next })}>
          {series ? '确认从本期起更改' : '确认更改'}</button>
      </div>
    </details>}
  </div>;
}

const EVENT_PAGE = 50;

function History({ item, read }: { item: Item; read: ReadDraft }) {
  const [events, setEvents] = useState<WorkEvent[]>([]);
  const [end, setEnd] = useState(0);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const after = Math.max(0, end - EVENT_PAGE);
  useEffect(() => {
    if (!end) return;
    let live = true;
    setLoading(true);
    setFailed(false);
    work.events(item.id, after).then(rows => {
      if (!live) return;
      // A page can overlap the preceding one, or include a later revision.
      const page = rows.filter(e => e.seq > after && e.seq <= end).reverse();
      setEvents(current => page.length ? [...current, ...page] : []);
    }).catch(() => {
      if (live) { setEvents([]); setFailed(true); }
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [item.id, end, after, retry]);
  return <details onToggle={e => {
    if (e.currentTarget.open) setEnd(item.version);
    else { setEnd(0); setEvents([]); setFailed(false); }
  }}>
    <summary>执行记录</summary>
    {events.map(e => <div key={e.seq} className="work-event">
      <time>{formatSessionTime(e.at)}</time>{label(e.kind)} {e.reason} {e.explanation}
      {e.terms && <span>{deliveryNames[e.terms.from]} → {deliveryNames[e.terms.to]}</span>}
      {e.kind === 'artifact' && e.readable && <button className={button}
        onClick={event => void read(e.seq, event.currentTarget)}>打开 #{e.seq}</button>}
    </div>)}
    {loading ? <small>正在读取记录…</small> : failed ?
      <button className={button} onClick={() => { setEnd(item.version); setRetry(r => r + 1); }}>重试读取记录</button>
      : !events.length ? <small>暂无可读记录</small>
        : after > 0 && <button className={button} onClick={() => setEnd(after)}>更早记录</button>}
  </details>;
}

function Progress({ item, reload }: { item: Item; reload: () => void }) {
  const [detail, setDetail] = useState<Detail>();
  const [preview, setPreview] = useState<{ version: number; ref: number; body: string; digest: string; previous: boolean }>();
  const previewArea = useRef<HTMLElement>(null);
  const manuscript = useRef<HTMLPreElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    if (preview) {
      previewArea.current?.focus({ preventScroll: true });
      previewArea.current?.scrollIntoView({ block: 'nearest' });
    }
  }, [preview]);
  const [text, setText] = useState('');
  const [revisionText, revise] = useState('');
  const [date, setDate] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState('');
  const [more, setMore] = useState(false);
  const reading = useRef(0);
  // Last cycle can lose its source without a change to the current revision.
  useEffect(() => {
    setPreview(value => value?.previous && value.ref !== item.last_cycle ? undefined : value);
    return () => { reading.current++; };
  }, [item.id, item.version, item.sources_changed, item.last_cycle]);
  useEffect(() => {
    let live = true;
    work.detail(item.id).then(data => {
      if (!live) return;
      if (data.version !== item.version || !!data.sources_changed !== !!item.sources_changed
        || (data.last_cycle ?? null) !== (item.last_cycle ?? null)) {
        reading.current++;
        setDetail(undefined);
        setPreview(undefined);
        return;
      }
      setDetail(data);
    }).catch(e => { if (live) { setDetail(undefined); setPreview(undefined); setError(explainError(e).reason); } });
    return () => { live = false; };
  }, [item]);
  async function change(action: () => Promise<unknown>, notify?: PrivateWorkChange) {
    setBusy(true); setError(''); setConfirm('');
    try {
      await action();
      reading.current++;
      setText(''); revise(''); setPreview(undefined);
      if (notify) privateSourcesChanged(notify);
    }
    catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); reload(); }
  }
  const act: Command = (action, data = {}) =>
    change(() => work.command(detail ?? item, action, data), item.private_creation && action === 'forget' ? 'source' : undefined);
  const read: ReadDraft = async (ref, origin) => {
    const ticket = ++reading.current;
    try {
      const result = await work.artifact(item.id, ref);
      if (ticket === reading.current) {
        opener.current = origin;
        setPreview({ version: item.version, ref, body: result.body, digest: result.digest, previous: ref === item.last_cycle });
      }
    } catch (e) {
      if (ticket === reading.current) { setPreview(undefined); setError(explainError(e).reason); }
    }
  };
  const terminal = ['completed','cancelled'].includes(item.state);
  const showingLatest = item.private_creation && preview?.version === item.version
    && !item.sources_changed && preview.ref === item.latest;
  function closePreview() {
    reading.current++;
    setPreview(undefined);
    opener.current?.focus();
  }
  const waitingReceipt = ['sending', 'sent', 'unknown'].includes(item.delivery.state);
  const canEdit = !terminal && !item.sources_changed && !waitingReceipt;
  return <fieldset className="work-detail" disabled={busy}>
    {error && <p role="alert">{error}</p>}
    {detail && detail.version === item.version && <>
      {item.private_creation && <p>{!detail.invitation?.current && '这份作品只保存在本地。'}更正或清除相关来源后，将停止展示和续写。</p>}
      {detail.requirements && <p>{detail.requirements}</p>}
      {detail.direction && !item.sources_changed && <div className="work-branch">
        <p>关联方向 · {detail.direction.title} · {directionState(detail.direction.state)}</p>
        {detail.direction.note && <small>{detail.direction.note}</small>}
      </div>}
      {detail.waiting && !item.sources_changed && <div className="work-branch">
        {item.state === 'paused' && <p>继续后仍等{detail.waiting.condition === 'knowledge_changed' ? '资料' : '方向'}更新</p>}
        {detail.waiting.query && <p>查找「{detail.waiting.query}」</p>}
        {detail.waiting.until && <small>最晚等到 {formatSessionTime(detail.waiting.until)}</small>}
      </div>}
      {detail.job_check && <p className="work-branch">
        {detail.job_check.kind === 'computer'
          ? detail.computer_field
            ? fieldTitle(detail.computer_field) + (detail.computer_field.ready ? '' : ' · 暂不可用')
            : '原电脑授权已失效'
          : detail.job_check.kind === 'notepad' ? '最新稿写入' : detail.job_check.kind === 'desktop' ? '原作业写入' : '视频描述'}
        {' · '}{detail.job_check.required ? '必须核验' : '可选'}{' · '}{detail.job_check.passed ? '已通过' : '待核验'}
      </p>}
      {detail.job_result?.description && <details className="work-branch">
        <summary>视频描述 · {detail.job_result.origin === 'human' ? '人工描述' : '模型推断'}</summary>
        <p>{detail.job_result.description}</p>
      </details>}
      {!!detail.checks?.length && <div className="work-branch">
        {detail.check_results?.length ? detail.check_results.map((c, i) =>
          <p key={i}>{c.passed ? '已通过' : c.present ? '缺少' : '需移除'}「{c.text}」</p>)
          : detail.checks.map((c, i) => <p key={i}>{c.present ? '须含' : '排除'}「{c.text}」</p>)}
      </div>}
      {detail.discrepancies?.map((x, i) => <p key={i}>待核对 · 稿件 #{x.ref}{ x.expected === 'present' ? '未找到' : '包含' }「{x.text}」</p>)}
      <small>{!item.private_creation && `第 ${item.revision} 版 · `}已用 {item.spent} / {item.budget} 次调用
        {item.deadline && ' · 截止 ' + formatSessionTime(item.deadline)}</small>
      {detail.plan_required && <p>步骤依据有变化，等待重新安排。</p>}
      {detail.plan.length > 0 && <Steps detail={detail} read={read} />}
      <div className="work-actions">
        {item.latest && <button className={button} aria-expanded={showingLatest}
          onClick={event => showingLatest ? closePreview() : void read(item.latest!, event.currentTarget)}>
          {showingLatest ? '收起作品' : '查看作品'}
        </button>}
        {item.last_cycle && <button className={button} onClick={event => void read(item.last_cycle!, event.currentTarget)}>上期作品</button>}
        {item.sources_changed && !terminal && !waitingReceipt &&
          <button className={button} onClick={() => act('refresh')}>重新核对资料</button>}
        {canEdit && <button className={button} onClick={() => act(item.state === 'paused' ? 'resume' : 'pause')}>
          {item.state === 'paused' ? '继续工作' : '暂停工作'}</button>}
        {canEdit && ['review','blocked'].includes(item.state) && <button className={button} onClick={() => act('resume')}>重新核对</button>}
        {canEdit && item.state === 'budget' && <button className={button} onClick={() => act('extend')}>追加一份额度</button>}
        {canEdit && <button className={button} onClick={() => setMore(!more)}>改约与控制</button>}
      </div>
      {preview?.version === item.version && !item.sources_changed && (!preview.previous || preview.ref === item.last_cycle) &&
        <section aria-label={`稿件 #${preview.ref}`} tabIndex={-1} ref={previewArea}>
          <strong>稿件 #{preview.ref}</strong>
          <pre ref={manuscript}>{preview.body}</pre>
          {!showingLatest && <button className={button} onClick={closePreview}>收起作品</button>}
        </section>}
      {detail.invitation && <WorkInvitation key={'invitation-' + item.version} detail={detail}
        preview={showingLatest ? preview : undefined} manuscript={manuscript}
        change={action => void change(action, detail.invitation?.current ? 'access' : undefined)} />}
      {item.state === 'input' && item.question_id && <label>{item.question || '需要补充资料'}<textarea value={text} onChange={e => setText(e.target.value)} /></label>}
      {item.state === 'input' && item.question_id && <button className={button} disabled={!text.trim()}
        onClick={() => act('answer', { text, target: item.question_id })}>提交回答</button>}
      {more && canEdit && <form className="work-fields" onSubmit={event => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        act('revise', { text: revisionText, due: instant(date), checks: readChecks(form),
          ...(form.has('computer_id') ? { computer: { grant_id: form.get('computer_id'),
            revision: Number(form.get('computer_revision')) } } : {}),
          ...(detail.job_check || form.has('computer_id') ? { require_job: form.has('require_job') } : {}) });
      }}>
        <label>调整时间<input type="datetime-local" value={date} onChange={e => setDate(e.target.value)} /></label>
        <button type="button" className={button} disabled={!date} onClick={() => act('reschedule',{ due: instant(date) })}>改为此时开始</button>
        <label>修订要求和材料<textarea value={revisionText} onChange={e => revise(e.target.value)} required /></label>
        <CheckFields checks={detail.checks} />
        <RevisionJob key={item.version} item={detail} />
        {item.delivery.mode !== 'none' && <small>更新要求会撤销当前和后续的发送许可。</small>}
        <button className={button} disabled={!revisionText.trim()}>更新要求{date && '及截止时间'}</button>
      </form>}
      <Delivery key={item.delivery.mode} item={detail} act={act} />
      {detail.attempts.filter(a => !['self','delivery'].includes(a.runner)).map(a => a.runner === 'tool'
        ? <ToolCall key={a.id} a={a} act={act} />
        : <Branch key={a.id} a={a} act={act} step={detail.plan.find(node => node.name === a.step)?.task} />)}
      {!item.sources_changed && <History key={item.version} item={item} read={read} />}
      <div className="work-actions">
        {!item.private_creation && (item.external_blocked ? <small>已撤回外送</small> : !terminal && <button className={button} onClick={() => act('withdraw')}>撤回外送</button>)}
        {(!terminal || (item.interval_days && item.state === 'completed')) &&
          <button className={button} onClick={() => setConfirm('cancel')}>{item.interval_days ? '停止整个系列' : '停止工作'}</button>}
        <button className={button} onClick={() => setConfirm('forget')}>遗忘事项</button>
      </div>
      {confirm && <div className="work-branch">
        <p>{confirm === 'forget' ? '删除本地工作资料、便笺和作品。已发送的内容和远端副本不会随之删除。' : '停止后不再执行。先前完成的活动与作品会保留。'}</p>
        <div className="work-actions"><button className={button} onClick={() => act(confirm)}>确认{confirm === 'forget' ? '遗忘' : '停止'}</button>
          <button className={button} onClick={() => setConfirm('')}>返回</button></div>
      </div>}
    </>}
  </fieldset>;
}

export function WorkPanel({ syncVersion = 0 }: { syncVersion?: number }) {
  const [items, setItems] = useState<Item[]>([]);
  const [selected, select] = useState('');
  const [creating, create] = useState(false);
  const [error, setError] = useState('');
  const generation = useRef(0);
  const load = useCallback(async () => {
    const id = ++generation.current;
    try {
      const data = await work.list();
      if (id === generation.current) { setItems(data); setError(''); }
    } catch (e) {
      if (id === generation.current) { setItems([]); setError(explainError(e).reason); }
    }
  }, []);
  useEffect(() => {
    void load();
    const unsubscribe = watchPrivateSources(change => {
      if (change === 'source') setItems(current => current.filter(item => !item.private_creation));
      void load();
    });
    const timer = setInterval(() => { if (!document.hidden) void load(); }, 5000);
    return () => { ++generation.current; clearInterval(timer); unsubscribe(); };
  }, [load]);
  return <div className="work-panel">
    <div className="work-actions">
      <button className={button} onClick={() => create(!creating)}>{creating ? '收起表单' : '新建事项'}</button>
      <button className={button} onClick={() => void load()}>刷新</button>
    </div>
    {creating && <NewWork syncVersion={syncVersion} done={() => { create(false); void load(); }} />}
    {error && <p role="alert">{error}</p>}
    {!error && !items.length && !creating && <p className="page__hint">还没有持续事项。</p>}
    {items.map(item => <article key={item.id}>
      <button className="work-summary" aria-expanded={selected === item.id}
        onClick={() => select(selected === item.id ? '' : item.id)}>
        <span>{item.objective}</span><strong>{label(item.state)}</strong>
        {(item.note || (item.state === 'ready' && item.wake_at)) && <small>{item.note}
          {item.state === 'ready' && item.wake_at && (item.note ? ' · ' : '') + formatSessionTime(item.wake_at)}</small>}
      </button>
      {selected === item.id && <Progress key={item.revision + (item.sources_changed ? '-changed' : '-current')} item={item} reload={load} />}
    </article>)}
  </div>;
}

export function WorkDisclosure({ syncVersion = 0 }: { syncVersion?: number }) {
  const [open, setOpen] = useState(false);
  return <details className="life-full-schedule" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>持续事项</summary>
    {open && <WorkPanel syncVersion={syncVersion} />}
  </details>;
}
