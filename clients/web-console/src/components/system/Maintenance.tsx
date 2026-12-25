import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { imageUpdateStageLabel, imageUpdateTaskStateText, imageUpdateVerification, imageVerificationResult } from '../../about/image';
import { describeJob, describeStage } from '../../about/source';
import { navigate } from '../../route';
import { system, type Check, type Preview, type Task } from './client';
import { Assembly } from './Assembly';
import { WindowDiagnostics } from './WindowDiagnostics';
import { AlertIcon, CheckIcon, ChevronIcon, ChatIcon, RelationshipsIcon } from '../Icons';
import { PerformanceBrief } from './PerformanceBrief';
import { RecentIncidents } from './Diagnostics';
import { dateText, messagesPath, failure, Filters, Header, Link, Notice, shortId, Split, tasksPath, useRead } from './common';

const severity = { critical: '需处理', warning: '需关注', unknown: '待确认', ok: '正常' };
const priority = { critical: 0, warning: 1, unknown: 2, ok: 3 };
const taskStates = { pending: '待核验', verified: '已核验', failed: '失败' };
const groups = ['消息与对话', '后台服务', '备份与存储'];
const labels: Record<string, string> = {
  worker_main: '后台主队列', worker_media: '多媒体队列', delivery_uncertain: '发送结果待确认',
  turn_checking: '对话处理结果待确认', backup_age_hours: '最近一次备份',
};
function title(item: Check) {
  return item.status === 'ok' && item.id === 'delivery_uncertain' ? '发送回执'
    : item.status === 'ok' && item.id === 'turn_checking' ? '对话处理进度' : labels[item.id] ?? item.title;
}
const issuePath = (id: string) => '/logs?issue=' + encodeURIComponent(id);
const taskPath = (id: string) => tasksPath + '&task=' + encodeURIComponent(id);

function section(id: string) {
  if (['stuck_turns', 'cursor', 'turn_checking', 'delivery_uncertain'].includes(id) || id.startsWith('cursor_') || id.startsWith('onebot_')) return groups[0];
  if (id === 'backup_age_hours' || id === 'disk_free_gb') return groups[2];
  return groups[1];
}

function CheckRow({ item, active, onClick }: { item: Check; active?: boolean; onClick?: () => void }) {
  const row = <>
    <strong>{title(item)}</strong><span>{item.detail}</span>
    <span className="sys-tag" data-state={item.status}>{severity[item.status]}</span>
  </>;
  return onClick ? <button className="sys-row check-line" aria-pressed={active} onClick={onClick}>{row}</button> :
    <div className="sys-row check-line">{row}</div>;
}

function Operation({ action, target }: { action: string; target: string }) {
  const lock = useRef(false);
  const alive = useRef(false);
  const [preview, setPreview] = useState<Preview>();
  const [working, setWorking] = useState(false);
  const [expired, setExpired] = useState(false);
  const [problem, setProblem] = useState('');
  const [task, setTask] = useState<Task>();
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  useEffect(() => {
    if (!preview) return;
    const timer = setTimeout(() => setExpired(true), Math.max(0, Date.parse(preview.expires_at) - Date.now()));
    return () => clearTimeout(timer);
  }, [preview]);

  const submit = async (plan?: Preview) => {
    if (lock.current || task) return;
    if (plan && !(Date.parse(plan.expires_at) > Date.now())) {
      setExpired(true);
      return;
    }
    lock.current = true;
    setWorking(true);
    setProblem('');
    try {
      if (plan) {
        const result = await system.run(plan.token);
        if (alive.current) setTask(result);
      } else {
        const next = await system.preview(action, target);
        if (!alive.current) return;
        setPreview(next);
        setExpired(!(Date.parse(next.expires_at) > Date.now()));
      }
    } catch (error) {
      if (!alive.current) return;
      const unknown = plan && (!(error instanceof ApiError) || !error.status || error.status >= 500);
      if (unknown) {
        setProblem('执行结果尚未确认。先查看维护记录，重试会沿用原预检编号。');
      } else {
        setPreview(undefined);
        setProblem(failure(error));
      }
    } finally {
      lock.current = false;
      if (alive.current) setWorking(false);
    }
  };

  if (task) return <div className="sys-plan">
    <h3>{taskStates[task.status]}</h3><p>{task.detail}</p>
    <Link to={taskPath(task.id)}>查看任务与核验 →</Link>
  </div>;
  return <div className={preview || problem ? 'sys-plan' : 'sys-precheck'}>
    {problem && <p role="alert">{problem} <Link to={tasksPath}>维护记录 →</Link></p>}
    {preview && <>
      <h3>{preview.title}</h3>
      <p>{preview.impact}</p>
      <small>{expired ? '预检已过期，请重新预检。' : '有效期至 ' + dateText(preview.expires_at)}</small>
    </>}
    <div className="sys-actions">
      {preview && <button className="ghost-button" disabled={working} onClick={() => {
        setPreview(undefined); setProblem('');
      }}>取消</button>}
      <button className={preview ? "button button--primary" : "btn"} disabled={working}
        onClick={() => void submit(expired ? undefined : preview)}>
        {working ? '处理中…' : !preview ? '预览影响' : expired ? '重新预检' : '确认执行'}
      </button>
    </div>
  </div>;
}

function Issue({ item, disabled, highlight }: { item: Check; disabled: boolean; highlight?: boolean }) {
  const links: Record<string, string> = {
    '/settings/about': '查看更新', '/settings/backup-restore': '核对备份',
    '/logs?view=events': '查看日志', '/logs?view=messages': '排查消息',
    '/settings/maintenance?view=tasks': '查看维护记录', '/extensions': '检查渠道',
  };
  const delivery = item.id === 'delivery_uncertain';
  const backup = item.id === 'backup_age_hours';
  const cursor = item.action === 'ensure_cursor' && !!item.target;
  const intake = item.href && /^\/settings\/connectors\?intake=[a-z0-9_-]{1,16}$/.test(item.href);
  const link = item.href && (intake || Object.hasOwn(links, item.href)) ? item.href : undefined;
  const amount = /^(\d+) 条$/.exec(item.detail)?.[1];
  const heading = delivery && amount ? amount + ' 次发送结果待确认' :
    cursor ? '有未读群消息，还没安排查看' :
    backup && item.status === 'unknown' ? '最近一次备份时间未知' :
    title(item) + (item.detail ? ' · ' + item.detail : '');
  const icon = delivery ? <ChatIcon size={21}/> : cursor ? <RelationshipsIcon size={21}/> : backup ?
    <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round">
      <ellipse cx="12" cy="5.8" rx="7.5" ry="3.2"/><path d="M4.5 5.8v12.4a7.5 3.2 0 0 0 15 0V5.8M4.5 12a7.5 3.2 0 0 0 15 0" />
    </svg> : <AlertIcon size={21}/>;
  const note = cursor ? '系统可以自动安排。手动补建后，Ling 可能会回复。' :
    delivery ? '先核对平台回执，避免重复发送。' :
    backup && item.status === 'unknown' ? '先查看备份服务和归档记录。' : item.advice;
  return <article className="sys-issue" data-state={item.status} data-highlight={highlight || undefined}>
    <span className="sys-issue__icon" aria-hidden="true">{icon}</span>
    <div className="sys-issue__text">
      <h3>{item.status === 'critical' && <span className="sys-tag" data-state="critical">需处理</span>}{heading}</h3>
      <p>{note}</p>
      {item.target && !cursor && <code>{item.target}</code>}
    </div>
    {delivery ? <Link to={messagesPath + '&symptom=uncertain'}>查近期消息<ChevronIcon size={14}/></Link> :
      link && <Link to={link}>{intake ? '检查群接收' : links[link]}<ChevronIcon size={14}/></Link>}
    {item.action && item.target && !disabled &&
      <Operation key={JSON.stringify([item.id, item.target, item.action, item.detail])}
        action={item.action} target={item.target} />}
  </article>;
}

function CursorIssues({ items, disabled, issue }: { items: Check[]; disabled: boolean; issue: string }) {
  const [picked, select] = useState(issue);
  const active = items.find(item => item.id === picked);
  return <details className="sys-cursors" open={!!active || undefined}>
    <summary><span className="sys-issue__icon"><RelationshipsIcon size={21}/></span>
      <div className="sys-issue__text"><h3>{items.length >= 20 ? '至少 ' : ''}{items.length} 个群聊还没安排查看</h3>
      <p>可以等后台自动安排，也可以选一个群聊预览补建影响。</p></div>
      <span className="sys-link">选择群聊 <ChevronIcon size={14}/></span>
    </summary>
    <div className="sys-cursors__list">{items.map(item => <div key={item.id}>
      <button className="sys-row" aria-pressed={active === item} onClick={() => select(item.id)}>
        <code>{item.target}</code><span>{active === item ? '已选中' : '选择'}</span>
      </button>
      {active === item && item.action && item.target && !disabled &&
        <Operation key={item.id} action={item.action} target={item.target} />}
    </div>)}</div>
  </details>;
}

const checkViews = { general: '常规检查', assembly: '组件与服务', window: '窗口诊断' };

export function Checks() {
  const [view, setView] = useState<keyof typeof checkViews>('general');
  const source = useRead(system.overview, 0, view !== 'general');
  return <>
    <Header title="系统检查" source={view === 'general' ? source : undefined} />
    <Filters label="检查范围" choices={checkViews} value={view} set={setView} />
    {view === 'general' && <GeneralChecks source={source} />}
    {view === 'assembly' && <Assembly />}
    {view === 'window' && <WindowDiagnostics />}
  </>;
}

function GeneralChecks({ source }: { source: ReturnType<typeof useRead<{ checks: Check[] }>> }) {
  const checks = source.value?.checks ?? [];
  return <>
    <Notice {...source} />
    {source.value && !checks.length && <p>当前服务没有提供检查结果。</p>}
    {groups.map((group) => {
      const subset = checks.filter((item) => section(item.id) === group);
      return !!subset.length && <section className="panel sys-group" key={group}>
        <h2>{group}</h2>
        {subset.map((item) => <CheckRow key={item.id} item={item}
          onClick={item.status === 'ok' ? undefined : () => navigate(issuePath(item.id))} />)}
      </section>;
    })}
  </>;
}

const symptoms = [
  ['missed', '没回复', '看消息处理过程', 'M20 11a8 8 0 0 1-8 8c-1 0-2-.15-3-.5L4 20l1.4-5A8 8 0 1 1 20 11ZM9 10h6m-6 3h3'],
  ['slow', '回复慢', '找出耗时阶段', 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v5l3 2'],
  ['next', '第二条才回', '对照相邻消息', 'M3 4h13v9H9l-4 3v-3H3zM19 9h2v10h-2v3l-4-3h-5'],
  ['tools', '工具异常', '查看调用结果', 'm7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16'],
];
export function Troubleshoot() {
  return <section className="sys-shortcuts" aria-label="按现象排查">
    <h2>按现象排查</h2>
    <div>{symptoms.map(([mode, label, hint, path]) =>
      <Link key={mode} to={messagesPath + '&symptom=' + mode}>
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"
          strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={path}/></svg>
        <span>{label}<small>{hint}</small></span><ChevronIcon size={14}/>
      </Link>)}</div>
  </section>;
}

export function Overview({ issue, expanded }: { issue: string; expanded: boolean }) {
  const source = useRead(system.overview);
  const performance = useRead(system.performance);
  const readiness = useRead(system.readiness);
  const reload = () => {
    source.refresh();
    performance.refresh();
    readiness.refresh();
  };
  const checks = source.value?.checks ?? [];
  const issues = checks.filter(item => item.status !== 'ok')
    .sort((a, b) => priority[a.status] - priority[b.status]);
  const focus = checks.find(item => item.id === issue);
  const cursors = issues.filter(item => item.action === 'ensure_cursor' && item.target);
  const disabled = !!source.error || source.loading;
  const checked = source.value?.checked_at;
  return <>
    <Header title="系统概览" source={{ loading: source.loading || performance.loading || readiness.loading, refresh: reload }}>
      {checked && !source.error && <time dateTime={checked} title={dateText(checked)}>
        {new Date(checked).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12:false })} 检查
      </time>}
    </Header>
    <Notice {...source} />
    {source.value && <>
      {issue && !focus && <p className="sys-alert">本轮没有返回该项，无法确认处理结果。</p>}
      {focus?.status === 'ok' && <p>{title(focus)} · 本次检查正常。</p>}
      <section className="panel sys-attention" aria-label="检查结果">
        <header className="sys-header">
          <h2>{issues.length ? (cursors.length > 1 ? (issues.length - cursors.length + 1) + ' 类需要关注' : issues.length + ' 项需要关注') :
            !checks.length ? '没有可用的检查结果' :
            <><CheckIcon size={20}/>{source.error ? '上次检查未发现问题' : '本次检查未发现问题'}</>}</h2>
          <Link to="/settings/maintenance">{checks.length ? '查看全部 ' + checks.length + ' 项检查' : '系统检查'}<ChevronIcon size={14}/></Link>
        </header>
        {issues.map(item => cursors.length > 1 && cursors.includes(item) ?
          item === cursors[0] && <CursorIssues key="group" issue={issue} items={cursors} disabled={disabled}/> :
          <Issue key={item.id} item={item} disabled={disabled} highlight={item === focus} />)}
      </section>
    </>}
    <PerformanceBrief data={performance} readiness={readiness} expanded={expanded}
      database={source.error ? undefined : source.value?.database_timing} checks={source.error ? [] : checks} />
    <Troubleshoot />
    {!source.error && source.value?.diagnostics && <RecentIncidents key={source.time} />}
  </>;
}

function TaskDetail({ item, refresh, disabled }: { item: Task; refresh: () => void; disabled: boolean }) {
  const [verifying, setVerifying] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<Task>();
  const lock = useRef(false);
  const current = item.status !== 'pending' ? item : result ?? item;
  const check = async () => {
    if (lock.current || disabled) return;
    lock.current = true;
    setVerifying(true);
    setError('');
    try {
      const response = await system.verify(item.id);
      if (response.id !== item.id) throw new Error();
      setResult(response);
      refresh();
    } catch (err) {
      setError(failure(err));
    } finally {
      lock.current = false;
      setVerifying(false);
    }
  };
  return <>
    <h2>{current.title}</h2>
    <dl className="sys-facts">
      <dt>任务号</dt><dd><code>{current.id}</code></dd>
      <dt>操作人</dt><dd>{current.operator || '未记录'}</dd>
      <dt>创建时间</dt><dd>{dateText(current.created_at)}</dd>
      <dt>原目标</dt><dd>{current.target}</dd>
      <dt>状态</dt><dd>{taskStates[current.status]}</dd>
    </dl>
    <p>{current.detail}</p>
    {error && <p role="alert">{error}</p>}
    {current.status === 'pending' && <button className="button button--primary" disabled={verifying || disabled}
      onClick={() => void check()}>{verifying ? '核验中…' : '核验结果'}</button>}
    <Link to="/settings/maintenance">回到系统检查 →</Link>
  </>;
}

function TaskList({ id }: { id: string }) {
  const source = useRead(system.tasks);
  const [mode, setMode] = useState<'all' | Task['status']>('all');
  const [picked, pick] = useState(id);
  const visible = (source.value?.items ?? []).filter((item) => mode === 'all' || item.status === mode);
  const selected = picked ? visible.find((item) => item.id === picked) : visible[0];
  return <>
    <Header title="维护记录" source={source} />
    <Filters label="任务状态" choices={{ all: '全部任务', ...taskStates }} value={mode}
      set={(next) => { setMode(next); pick(''); }} />
    <small>已核验只代表这次操作有了结果。当前状态请看系统检查。</small>
    <Notice {...source} />
    {source.value && <Split focused={!!picked} back={() => pick('')}
      list={<>
        {visible.map((item) => <button className="sys-row" key={item.id} aria-pressed={selected === item}
          onClick={() => pick(item.id)}>
          <span><strong>{item.title}</strong><span className="sys-tag" data-state={item.status}>{taskStates[item.status]}</span></span>
          <span><time>{dateText(item.created_at)}</time><code>{shortId(item.id)}</code></span>
        </button>)}
        {picked && !selected && <p>当前列表没有找到指定任务。</p>}
        {!visible.length && <p>没有匹配的维护任务。</p>}
      </>}
      detail={selected && <TaskDetail key={selected.id} item={selected} refresh={source.refresh}
        disabled={!!source.error || source.loading} />} />}
  </>;
}

function UpdateRecord({ id }: { id: string }) {
  const read = useCallback(async (signal: AbortSignal) => {
    const image = await api.imageUpdate(signal).catch((error) => {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    });
    if (image && image.image_mode !== false) {
      if (image.task?.request_id === id) {
        const task = image.task;
        return {
          title: task.state === 'succeeded'
            ? imageVerificationResult(task, image.current) : imageUpdateTaskStateText(task.state),
          description: imageUpdateStageLabel(task.stage),
          checks: task.state === 'succeeded' || task.stage === 'verify' || task.state === 'needs_manual'
            ? imageUpdateVerification(task, image.current) : [],
        };
      }
      return image.request?.request_id === id ? { title: '等待更新器接收', description: '已提交', checks: [] } : null;
    }
    const job = (await api.updateStatus(signal)).current_job;
    if (!job || job.request_id !== id) return null;
    const commit = job.state === 'succeeded' ? (await api.version()).commit : null;
    const view = describeJob(job, commit, 'ok');
    return { title: view.title, description: describeStage(job.stage) + ' · ' + view.detail, checks: [] };
  }, [id]);
  const source = useRead(read, 10000);
  return <section className="panel sys-detail">
    <Header title="更新任务" source={source}><Link to="/settings/about">版本与更新 →</Link></Header>
    <code>{id}</code>
    <Notice {...source} />
    {source.value === null && <p>更新器当前没有返回这个编号的任务，无法确认结果。</p>}
    {source.value && <>
      <h2>{source.value.title}</h2><p>{source.value.description}</p>
      {source.value.checks.map((check) => <p key={check.id}>{check.label} · {check.ok == null ? '待核验' :
        check.ok ? '已核对' : '与目标不符'}</p>)}
    </>}
  </section>;
}

export function Tasks({ id, update }: { id: string; update: string }) {
  return <>
    {update && <UpdateRecord id={update} />}
    <TaskList id={id} />
  </>;
}
