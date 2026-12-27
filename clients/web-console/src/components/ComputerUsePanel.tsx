import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '../api';
import { navigate } from '../route';
import {
  actionNames, checks, computer, computerError, computerTaskPath, formats, grantName, modes, purposes,
  reasonFor, resultOf, scopeKinds,
  type ChangeRun, type ComputerStatus, type PointerPreview, type SaveGrant, type StartRun, type UseCheck, type UseCommand,
  type UseGrant, type UseMode, type UsePurpose, type UseRun,
} from '../computerUse';
import { isoToLocalInput, localInputToIso, sinceText } from '../desktop';
import { newRequestId } from '../desktop-polling';
import { refreshDesktopAttention } from '../useDesktopAttention';
import { ComputerArtifact } from './ComputerArtifact';
import { ComputerReadings } from './ComputerReadings';
import { ComputerTaskChange, PreviousAction } from './ComputerTaskChange';
import './computerUse.css';

export function useComputerStatus(focus?: string) {
  const [data, setData] = useState<ComputerStatus | null>(null);
  const [error, setError] = useState('');
  const ticket = useRef(0);
  const clear = useCallback(() => {
    ticket.current++;
    setData(null);
    setError('');
  }, []);
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const id = ++ticket.current;
    try {
      const status = await computer.status(signal, focus);
      if (id !== ticket.current || signal?.aborted) return;
      setData(status);
      setError('');
    } catch (err) {
      if (id !== ticket.current || signal?.aborted) return;
      // A stale decision may contain a manuscript or target no longer available.
      setData(prev => {
        if (!prev || (err instanceof ApiError && [401,403,404].includes(err.status))) return null;
        // Preserve local form state and its idempotency key through a transient outage.
        return { ...prev, ready: false, paused: true, runs: [],
          grants: prev.grants.map(g => ({ ...g, available: false, reason: 'offline' })) };
      });
      setError(computerError(err));
    }
  }, [focus]);
  return { data, error, refresh, clear };
}

function GrantEditor({ status, initial, busy, onSave, close }: {
  status: ComputerStatus;
  initial?: UseGrant;
  busy: boolean;
  onSave: (id: string, data: SaveGrant) => void;
  close: () => void;
}) {
  const { scope, action_model: action, vision_model: vision } = status;
  const fixed = scope?.kind === 'field';
  const [mode, setMode] = useState<UseMode>(initial?.mode || (fixed ? 'field' : 'read'));
  const [sources, setSources] = useState<UsePurpose[]>(initial?.purposes || ['manual']);
  const [ask, setAsk] = useState(initial?.confirm_input ?? !fixed);
  const [images, setImages] = useState(initial?.pixels ?? false);
  const [expires, setExpires] = useState(initial?.expires_at ? isoToLocalInput(initial.expires_at) : '');
  const [remember, setRemember] = useState(initial?.remember_until ? isoToLocalInput(initial.remember_until) : '');
  const key = useRef(initial?.id);
  if (!scope || !action) return null;
  const until = localInputToIso(expires);
  const badDate = !!expires && (!until || Date.parse(until) <= Date.now());
  const showImages = scope.pixels && images;
  const showReading = !fixed && sources.includes('life') && status.reading_days != null;
  const reading = showReading && status.reading_days ? localInputToIso(remember) : null;
  const badReading = !!(showReading && status.reading_days && remember && (!reading ||
    Date.parse(reading) <= Date.now() || Date.parse(reading) > Date.now() + status.reading_days * 86400000 ||
    (until && Date.parse(reading) > Date.parse(until))));
  const canCommission = !fixed || mode === 'field';
  const allowed = sources.filter(s => s !== 'work' || canCommission);
  const update = (kind: UsePurpose) =>
    setSources(old => old.includes(kind) ? old.filter(s => s !== kind) : [...old, kind]);
  return <form className="desktop-form cu-editor" onSubmit={e => {
    e.preventDefault();
    if (badDate || badReading || !allowed.length || (showImages && !vision)) return;
    key.current ??= newRequestId();
    onSave(key.current, {
      expected_revision: initial?.revision ?? 0, scope_ref: scope.scope_ref, mode, purposes: allowed,
      action_model: action.key, vision_model: showImages && vision ? vision.key : null,
      confirm_input: mode !== 'read' && ask, expires_at: until, remember_until: reading || undefined,
    });
  }}>
    <div className="cu-fields">
      <label className="desktop-field"><span className="desktop-field__label">允许的操作</span>
        <select className="desktop-field__input" value={mode} onChange={e => setMode(e.target.value as UseMode)}>
          <option value="read">{modes.read}</option>
          {scope.actions.length > 0 && (fixed ? <option value="field">{modes.field}</option>
            : <option value="operate">{modes.operate}</option>)}
        </select>
      </label>
      <label className="desktop-field"><span className="desktop-field__label">截止时间 · 留空持续到撤回或共享失效</span>
        <input className="desktop-field__input" type="datetime-local" value={expires}
          onChange={e => setExpires(e.target.value)} aria-invalid={badDate} />
      </label>
    </div>
    <fieldset className="cu-options"><legend>谁可以发起</legend>
      {(['manual','life','work'] as const).filter(s => s !== 'work' || canCommission).map(s =>
        <label key={s}><input type="checkbox" checked={allowed.includes(s)} onChange={() => update(s)} />{purposes[s]}</label>)}
    </fieldset>
    <div className="cu-options">
      {mode !== 'read' && <label><input type="checkbox" checked={ask} onChange={e => setAsk(e.target.checked)} />每次输入前由我确认</label>}
      {scope.pixels && <label><input type="checkbox" checked={images} onChange={e => setImages(e.target.checked)} />允许按需查看窗口图像</label>}
    </div>
    {showReading && (status.reading_days ? <label className="desktop-field">
      <span className="desktop-field__label">自用观察保留至 · 留空不留存</span>
      <input className="desktop-field__input" type="datetime-local" value={remember}
        max={expires || undefined} aria-invalid={badReading} onChange={e => setRemember(e.target.value)} />
      <span className="desktop-card__note">每次可为原活动选留一段控件文字。要写想法时会再调用一次 {action.label}，只给它本次和上次选留的原文及时间。带着这段内容续做时只看原范围的控件，不传给视觉模型。上限 {status.reading_days} 天。</span>
      {badReading && <span className="cu-error">请选不晚于授权截止和记忆期限的未来时间。</span>}
    </label> : <span className="desktop-card__note">记忆设置已关闭自动召回或原文使用，电脑观察不留存。</span>)}
    <div className="cu-disclosure">
      <span>{fixed ? '目标、共享名称和回读结果发给' : '目标与可见控件文字发给'} <strong>{action.label}</strong></span>
      {showImages && <span>{vision ? <>窗口图像、目标和控件也会发给 <strong>{vision.label}</strong></>
        : '尚未配置视觉模型。请先关闭图像或在模型分配中配置识图。'}</span>}
      {mode === 'operate' && <span>允许更改窗口及所属对话框中的内容。{scope.kind === 'desktop' ? '可切换本机选定的窗口。' : ''}
        {scope.actions.includes('launch') ? '可启动本机指定的应用。' : ''}请移走无关账号和材料。</span>}
      {scope.artifact && mode === 'operate' && <span>成果任务在电脑上读取原件和指定的 {formats[scope.artifact]} 输出，回传核对结果与版本标识。请只打开独立工作副本。</span>}
      {scope.project && mode === 'operate' && <span>本机版本库以 v{scope.project.base} 为起点，明文保留原件和你验收的版本。收回授权不会删除本机文件。</span>}
      {mode === 'field' && <span>仅替换本机选中的编辑区。原文留在电脑上，稿件由设备逐字核对。</span>}
      {allowed.includes('life') && <span>即使没有新消息，角色也能在自己的活动中选择这个范围。</span>}
      {allowed.includes('work') && <span>{fixed
        ? '每件事项仍需单独选定这个范围并核准稿件。'
        : '每件事项需先选定此范围，由你批准交给电脑模型的目标。完成后请在本机验收。'}</span>}
      {initial && <span>更新将使旧授权下的进行中任务停止，需为新版本重新发起。</span>}
    </div>
    {badDate && <p className="cu-error">请选择未来的截止时间。</p>}
    <div className="desktop-form__actions">
      <button className="button button--small button--primary" disabled={busy || badDate || badReading || !allowed.length || (showImages && !vision)}>
        {initial ? '更新授权' : '确认授权'}
      </button>
      <button className="ghost-button" type="button" disabled={busy} onClick={close}>取消</button>
    </div>
  </form>;
}

function StartForm({ grants, busy, start }: {
  grants: UseGrant[];
  busy: boolean;
  start: (data: StartRun) => Promise<boolean>;
}) {
  const [selection, setSelection] = useState(() => {
    const first = grants.find(g => g.available) || grants[0];
    return first ? first.id + ':' + first.revision : '';
  });
  const [check, setCheck] = useState<UseCheck>();
  const [reviewSources, setReviewSources] = useState(false);
  const [goal, setGoal] = useState('');
  const [value, setValue] = useState('');
  const retry = useRef<StartRun | null>(null);
  const grant = grants.find(g => g.id + ':' + g.revision === selection);
  const methods: UseCheck[] = ['review', 'explore'];
  if (grant?.mode === 'field') methods.unshift('value');
  if (grant?.mode === 'operate' && grant.scope.verify_copy) methods.unshift('copy');
  if (grant?.mode === 'operate' && grant.scope.artifact) methods.unshift('artifact');
  if (grant?.mode === 'read') methods.reverse();
  const chosen = check && methods.includes(check) ? check : methods[0]!;
  const canQuote = chosen === 'review' && grant && grant.scope.kind !== 'field';
  const blocked = busy || !grant?.available || !goal.trim() || (chosen === 'value' && !value.length);
  const submit = async () => {
    if (blocked || !grant) return;
    const request: StartRun = {
      request_id: retry.current?.request_id ?? newRequestId(), goal: goal.trim(),
      grant_id: grant.id, grant_revision: grant.revision, check: chosen,
      value: chosen === 'value' ? value : null,
      ...(canQuote && reviewSources ? { review_sources: true } : {}),
    };
    if (retry.current && JSON.stringify(request) !== JSON.stringify(retry.current)) request.request_id = newRequestId();
    retry.current = request;
    if (await start(request)) {
      retry.current = null;
      setReviewSources(false);
      setGoal('');
      setValue('');
    }
  };
  return <form className="desktop-card" onSubmit={event => { event.preventDefault(); void submit(); }}>
    <h2 className="desktop-card__title">交给 Ling 的任务</h2>
    <div className="cu-fields">
      <label className="desktop-field"><span className="desktop-field__label">使用范围</span>
        <select className="desktop-field__input" value={grant ? selection : ''} disabled={busy}
          onChange={event => { setSelection(event.target.value); setCheck(undefined); setReviewSources(false); }}>
          {!grant && <option value="">请重新选择授权</option>}
          {grants.map(g => <option key={g.id} value={g.id + ':' + g.revision}>{grantName(g)}</option>)}
        </select>
      </label>
      <label className="desktop-field"><span className="desktop-field__label">如何核实</span>
        <select className="desktop-field__input" value={chosen} disabled={busy}
          onChange={e => { setCheck(e.target.value as UseCheck); setReviewSources(false); }}>
          {methods.map(m => <option key={m} value={m}>{checks[m]}</option>)}
        </select>
      </label>
    </div>
    {canQuote && <div className="cu-options">
      <label><input type="checkbox" disabled={busy} checked={reviewSources}
        onChange={e => setReviewSources(e.target.checked)} />验收时附上界面原文和判断</label>
      {reviewSources && <span className="desktop-card__note">
        翻页时，行动模型可以对照上一步的控件名称和只读文档正文。选中的原文只在任务详情中显示，暂停、结束或收回授权后清除。
      </span>}
    </div>}
    <label className="desktop-field"><span className="desktop-field__label">目标</span>
      <textarea className="desktop-textarea desktop-textarea--short" value={goal} disabled={busy} maxLength={1024}
        placeholder={chosen === 'value' ? '把下面的稿件填进选定的编辑区'
          : canQuote && reviewSources ? '例如，比较两岸今天的首班船，哪边更早？' : '例如，给东岸渡口加一个标记，再另存副本'}
        onChange={e => setGoal(e.target.value)} />
    </label>
    {chosen === 'value' && <label className="desktop-field"><span className="desktop-field__label">指定稿件</span>
      <textarea className="desktop-textarea" maxLength={12000} value={value} disabled={busy}
        onChange={e => setValue(e.target.value)} />
    </label>}
    <div className="desktop-form__actions">
      <button className="button button--small button--primary" disabled={blocked}>开始任务</button>
      <span className="desktop-card__note">{grant && !grant.available ? reasonFor(grant.reason)
        : { artifact: `核对原件是否变化和新导出的 ${grant?.scope.artifact ? formats[grant.scope.artifact] : '文件'} 能否读取。由你在本机查看内容，确认后再复核同一版本。`
            + (grant?.scope.project ? `通过后存入本机版本库，起点 v${grant.scope.project.base}。` : ''),
          value: '原样替换并回读，不会自动保存。', copy: '只核对指定位置新出现非空文件，内容需另行检查。',
          review: 'Ling 结束操作后，等你在本机验收。', explore: '只记录探索经历，不认定交付。' }[chosen]}</span>
    </div>
  </form>;
}

function WindowPosition({ preview }: { preview: PointerPreview }) {
  const { width, height, points } = preview;
  const start = points[0];
  const end = points[points.length - 1];
  if (!start || !end || width <= 0 || height <= 0) return null;
  const unit = Math.max(width / 236, height / 126);
  const route = points.map(p => (p.x + 0.5) + ',' + (p.y + 0.5)).join(' ');
  return <figure className="cu-window-position">
    <svg role="img" aria-label={points.length > 1 ? '窗口内拖动路径' : '窗口内落点'}
      width={width / unit} height={height / unit} viewBox={`0 0 ${width} ${height}`}>
      <rect width={width} height={height} fill="var(--paper-raised)" stroke="var(--line)" strokeWidth={unit} />
      <g transform="translate(0.5 0.5)" stroke="currentColor" strokeWidth={unit} strokeDasharray={3 * unit}>
        <line x1={end.x} x2={end.x} y1={0} y2={height} />
        <line x1={0} x2={width} y1={end.y} y2={end.y} />
      </g>
      {points.length > 1 && <>
        <polyline points={route} stroke="currentColor" strokeWidth={2 * unit} strokeLinejoin="round" fill="none" />
        <circle cx={start.x + 0.5} cy={start.y + 0.5} r={4 * unit} fill="var(--paper)" stroke="currentColor" strokeWidth={2 * unit} />
      </>}
      <circle cx={end.x + 0.5} cy={end.y + 0.5} r={5 * unit} fill="currentColor" />
    </svg>
    <figcaption>位置示意 · 坐标从窗口左上角起算{points.length > 1 && ' · 空心为起点'}</figcaption>
  </figure>;
}

function RunCard({ run, selected, available, editable, busy, onCommand, onChange }: {
  run: UseRun;
  selected: boolean;
  available: boolean;
  editable: boolean;
  busy: boolean;
  onCommand: (kind: UseCommand) => Promise<boolean>;
  onChange: (data: ChangeRun) => Promise<boolean>;
}) {
  const card = useRef<HTMLElement>(null);
  useEffect(() => {
    if (selected) {
      card.current?.focus({ preventScroll: true });
      card.current?.scrollIntoView({ block: 'center' });
    }
  }, [selected, run.id]);
  const [editGoal, setEditGoal] = useState<number | null>(null);
  const privateTask = run.review_sources || (run.source === 'work' && run.check !== 'value');
  const reviewing = run.review_sources && run.state === 'waiting' && run.reason === 'review';
  const preview = privateTask && !selected ? null : run.decision;
  const waiting = preview?.kind === 'question' || (reviewing && !preview?.report) ? null : preview;
  const changing = editable && editGoal === run.goal_rev && run.state === 'paused';
  useEffect(() => {
    if (!editable || run.state !== 'paused') setEditGoal(null);
  }, [editable, run.state]);
  const revise = async () => {
    if (!run.goal_rev) return;
    if (run.state === 'paused' || await onCommand('pause')) setEditGoal(run.goal_rev);
  };
  const live = run.state !== 'ended' && run.state !== 'stopping';
  const decision = {
    input: ['请在本机核对目标后再允许操作。', '允许这一步'],
    review: run.artifact ? ['请核对本机导出的内容。', '验收这一版'] : ['请在电脑上确认目标是否已经完成。', '我已验收'],
    uncertain: ['上一次输入可能已生效。请先在本机查证，继续后可能再次写入。', '已查证，允许继续'],
  };
  return <article ref={card} tabIndex={-1} className="cu-run" data-state={run.state}
    aria-current={selected ? 'true' : undefined}>
    <div className="desktop-card__head">
      <strong>{run.goal}</strong><span className="cu-status" data-alert={!!waiting || !!run.release || run.outcome === 'unresolved'}>{resultOf(run)}</span>
    </div>
    <span className="desktop-card__meta">{purposes[run.source]} · {!!run.goal_rev && run.goal_rev > 1 && `目标第 ${run.goal_rev} 版 · `}{run.scope} · {checks[run.check]} · {run.seq > 0 && waiting?.kind !== 'input' ? '第 ' + run.seq + ' 步 · ' : ''}{sinceText(run.updated_at)}</span>
    <div>{run.summary}</div>
    {run.release === 'pending'
      ? <div role="status" className="desktop-card__note">已停止派发这次操作。尚未收到电脑退出的确认，已经发出的输入可能生效。</div>
      : !run.release && reasonFor(run.reason) && <div className="desktop-card__note">{reasonFor(run.reason)}</div>}
    {run.release === 'unconfirmed' && <div role="status" className="desktop-card__note">
      断线前未收到电脑退出上次操作的确认。请在原电脑核对现场和输入结果。
    </div>}
    {run.artifact && <ComputerArtifact result={run.artifact} />}
    {run.previous_action && <PreviousAction previous={run.previous_action} />}
    {live && changing && <ComputerTaskChange key={run.goal_rev} run={run} busy={busy}
      dismiss={() => setEditGoal(null)} submit={onChange} />}
    {editable && run.state === 'waiting' && preview?.kind === 'question' &&
      <ComputerTaskChange key={preview.id} run={run} busy={busy} submit={onChange} />}
    {waiting && waiting.kind !== 'question' && <div className="cu-disclosure">
      {!reviewing && <strong>{waiting.kind === 'input'
        ? '第 ' + (run.seq + 1) + ' 步 · ' + (actionNames[waiting.action] || '操作电脑')
        : decision[waiting.kind][0]}</strong>}
      {(!reviewing || waiting.target !== run.scope) && <span>{waiting.target}</span>}
      {waiting.kind !== 'input' && actionNames[waiting.action] && <span>{actionNames[waiting.action]}</span>}
      {waiting.detail && <span>{waiting.detail}</span>}
      {waiting.pointer && <WindowPosition preview={waiting.pointer} />}
      {reviewing && waiting.report && <section className="cu-report" aria-label="验收依据">
        <h3>Ling 的判断</h3>
        <p dir="auto">{waiting.report.conclusion}</p>
        <h3>界面原文</h3>
        <dl>{waiting.report.sources.map((source, index) => <div key={index}>
          <dt>
            <span>{source.step === 'previous' ? '上一步操作前' : '本次读到'} · {source.field === 'value' ? '控件值' : '控件名称'}</span>
            <time dateTime={source.received_at}>收到于 {new Date(source.received_at).toLocaleString('zh-CN')}</time>
          </dt>
          <dd dir="auto">{source.text}</dd>
        </div>)}</dl>
        {waiting.report.sources.some(s => s.truncated) &&
          <p className="cu-error">至少一次未读全控件或文字，请在原窗口核实完整内容。</p>}
        <p className="desktop-card__note">时间以服务收到界面文字为准。请在本机核对原文和判断，验收后这里不再保留。</p>
      </section>}
      {waiting.text != null && <pre>{waiting.text}</pre>}
      {run.source === 'work' && run.check === 'value' ? <span>待交付的稿件请在原事项中核对。</span>
        : waiting.kind === 'input' && <span className="desktop-card__note">{decision.input[0]}</span>}
    </div>}
    {live && <div className="desktop-form__actions">
      {!selected && run.state === 'waiting' && privateTask &&
        <button type="button" className="button button--small" onClick={() => navigate(computerTaskPath(run.id))}>
          {reviewing ? '查看验收依据' : run.source === 'work' ? '查看本次委托' : '查看本次任务'}
        </button>}
      {waiting && waiting.kind !== 'question' && <>
        <button type="button" className="button button--small button--primary" disabled={busy || !available}
          onClick={() => onCommand('approve')}>{decision[waiting.kind][1]}</button>
        <button type="button" className="ghost-button" disabled={busy} onClick={() => onCommand('reject')}>拒绝并结束</button>
      </>}
      {!changing && editable && <button type="button" className="ghost-button" disabled={busy}
        onClick={() => void revise()}>更正目标</button>}
      {!changing && (run.state === 'paused'
        ? <button type="button" className="button button--small" disabled={busy || !available} onClick={() => onCommand('resume')}>继续任务</button>
        : <button type="button" className="ghost-button" disabled={busy} onClick={() => onCommand('pause')}>暂停任务</button>)}
      {!waiting && <button type="button" className="ghost-button cu-stop" disabled={busy} onClick={() => onCommand('stop')}>停止任务</button>}
    </div>}
  </article>;
}

export function ComputerUsePanel({ status, error, refresh, setup, devicePaused, focus }: {
  focus?: string;
  status: ComputerStatus | null;
  error: string;
  refresh: () => Promise<void>;
  setup: React.ReactNode;
  devicePaused: boolean;
}) {
  const [editing, setEditing] = useState<UseGrant | 'new' | null>(null);
  const [busy, setBusy] = useState('');
  const [issue, setIssue] = useState('');
  const active = useRef(new Set<string>());
  const send = async (id: string, action: () => Promise<unknown>) => {
    if (active.current.has(id)) return false;
    active.current.add(id);
    setBusy(id);
    setIssue('');
    try {
      await action();
      return true;
    } catch (err) {
      setIssue(computerError(err));
      return false;
    } finally {
      refreshDesktopAttention();
      await refresh();
      active.current.delete(id);
      setBusy(last => last === id ? '' : last);
    }
  };
  if (!status) return <section className="desktop-card">{error
    ? <p role="alert" className="cu-error">{error}</p> : '正在读取共享范围…'}</section>;
  const { scope, grants, runs } = status;
  const pending = runs.filter(run => run.state !== 'ended' || run.release === 'pending');
  const history = runs.filter(run => run.state === 'ended' && run.release !== 'pending');
  const manual = grants.filter(g => g.purposes.includes('manual'));
  const canEdit = !error && !!scope && !!status.action_model;
  const editor = editing === 'new' || !editing ? undefined : editing;
  const open = editing && canEdit && (!editor || grants.some(g => g.id === editor.id && g.revision === editor.revision
    && g.scope.scope_ref === scope.scope_ref));
  const state = !scope ? '等待共享' : !status.ready ? '桌面不可用' : status.taken ? '本机接管中'
    : devicePaused || status.paused ? '已暂停接收' : '已连接';
  const row = (run: UseRun) => {
    const grant = grants.find(g => g.id === run.grant_id);
    const available = !!grant?.available && !devicePaused && !status.paused && !status.taken && status.ready;
    const paused = run.state === 'paused' && grant && status.connected
      && (grant.available || ['taken', 'paused', 'unavailable'].includes(grant.reason));
    return <RunCard key={run.id} run={run} selected={focus === run.id} available={available}
      editable={run.source === 'manual' && !!run.goal_rev && (available || !!paused)}
      busy={busy === run.id} onCommand={kind => send(run.id, () => computer.command(run, kind))}
      onChange={data => send(run.id, () => computer.change(run.id, data))} />;
  };
  return <div className="cu-stack" data-testid="computer-use">
    {error && <div className="banner banner--error" role="alert">{error}</div>}
    {issue && <div className="banner banner--error" role="alert">{issue}</div>}
    {focus && !error && !runs.some(run => run.id === focus) &&
      <p role="status" className="desktop-card__note">当前无法查看指定的电脑任务。</p>}
    {pending.length > 0 && <section className="desktop-card" aria-label="当前电脑任务">
      <h2 className="desktop-card__title">当前任务</h2>
      {pending.map(row)}
    </section>}
    <section className="desktop-card">
      <header className="desktop-card__head">
        <h2 className="desktop-card__title">{scope ? scopeKinds[scope.kind] + ' · ' + scope.label : '本机共享'}</h2>
        <span className="cu-status">{state}</span>
      </header>
      {scope && <p className="desktop-card__note">在电脑上按 F8 接管，F9 交还。交还后可单独继续已暂停的任务。</p>}
      {scope?.check_region && <p className="desktop-card__note">导出核对会比较原图尺寸和本机指定的改动区域。请另行验收具体内容。</p>}
      {scope?.guarded_copy && <p className="desktop-card__note">已在本机准备独立副本。原件受到写入保护，退出伴生端后解除。请确认窗口打开的是副本。</p>}
      {!scope && (setup ? <>
        <p className="desktop-card__note">在已配对的 Windows 上打开终端，在 Ling 源码目录运行下方命令。</p>
        {setup}
      </> : <p className="desktop-card__note">请先在上方配对区选择启动方式，在电脑上完成共享。</p>)}
      {scope && !status.action_model && <p className="cu-error">请先在模型分配中配置可用的生活动作模型。</p>}
      {grants.map(g => <div className="cu-grant" key={g.id}>
        <div>
          <strong>{grantName(g)}</strong>
          <p className="desktop-card__note">{g.purposes.map(p => purposes[p]).join(' · ')} · 第 {g.revision} 版
            {!g.expires_at && ' · 未设截止时间'}
            {g.remember_until && ` · 自用观察保留至 ${new Date(g.remember_until).toLocaleString('zh-CN')}`}
            {!g.available && ' · ' + (reasonFor(g.reason) || '不可用')}</p>
        </div>
        <div className="desktop-form__actions">
          {canEdit && g.scope.scope_ref === scope.scope_ref &&
            <button type="button" className="ghost-button" onClick={() => setEditing(g)}>修改</button>}
          <button type="button" className="ghost-button cu-stop" disabled={busy === g.id}
            onClick={() => void send(g.id, () => computer.revoke(g.id))}>收回授权</button>
        </div>
        {g.remember_until && <ComputerReadings key={g.revision} grant={g.id} refresh={refresh} />}
      </div>)}
      {open && <GrantEditor key={[scope?.scope_ref, editor?.id, editor?.revision, status.action_model?.key, status.vision_model?.key].join(':')}
        status={status} initial={editor} busy={busy === 'grant'} close={() => setEditing(null)}
        onSave={(id, data) => void send('grant', () => computer.save(id, data)).then(ok => { if (ok) setEditing(null); })} />}
      {!open && canEdit && <div className="desktop-form__actions">
        <button type="button" className={grants.length ? 'ghost-button' : 'button button--small'} onClick={() => setEditing('new')}>
          {grants.length ? '新增授权' : '设置授权'}
        </button>
      </div>}
    </section>
    {manual.length > 0 && <StartForm grants={manual} busy={busy === 'start' || devicePaused || status.paused}
      start={data => send('start', () => computer.start(data))} />}
    {history.length > 0 && <section className="desktop-card" aria-label="电脑使用历史">
      <h2 className="desktop-card__title">最近的电脑任务</h2>
      {history.map(row)}
    </section>}
  </div>;
}
