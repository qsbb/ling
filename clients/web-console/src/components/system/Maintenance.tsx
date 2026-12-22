import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { imageUpdateStageLabel, imageUpdateTaskStateText, imageUpdateVerification, imageVerificationResult } from '../../about/image';
import { describeJob, describeStage } from '../../about/source';
import { navigate } from '../../route';
import { system, type Check, type Preview, type Task } from './client';
import { Assembly } from './Assembly';
import { WindowDiagnostics } from './WindowDiagnostics';
import { RecentIncidents } from './Diagnostics';
import { dateText, incidentsPath, failure, Filters, Header, Link, Notice, shortId, Split, tasksPath, useRead } from './common';

const severity = { critical: '需处理', warning: '需关注', unknown: '待确认', ok: '正常' };
const priority = { critical: 0, warning: 1, unknown: 2, ok: 3 };
const taskStates = { pending: '待核验', verified: '已核验', failed: '失败' };
const groups = ['消息与记忆', '服务与队列', '恢复与通知'];
const issuePath = (id: string) => '/logs?issue=' + encodeURIComponent(id);
const taskPath = (id: string) => tasksPath + '&task=' + encodeURIComponent(id);

function section(id: string) {
  if (id === 'stuck_turns' || id === 'cursor' || id.startsWith('cursor_') || id.startsWith('onebot_paused_')) return groups[0];
  if (id === 'backup_age_hours') return groups[2];
  return groups[1];
}

function CheckRow({ item, active, onClick }: { item: Check; active?: boolean; onClick?: () => void }) {
  const row = <>
    <span><strong>{item.title}</strong><span className="sys-tag" data-state={item.status}>{severity[item.status]}</span></span>
    <span>{item.detail}</span>
  </>;
  return onClick ? <button className="sys-row" aria-pressed={active} onClick={onClick}>{row}</button> :
    <div className="sys-row">{row}</div>;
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
        setProblem('执行结果尚未确认。先查看维护任务，重试会沿用原预检编号。');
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
  return <div className="sys-plan">
    {problem && <p role="alert">{problem} <Link to={tasksPath}>维护任务 →</Link></p>}
    {preview && <>
      <h3>{preview.title}</h3>
      <p>{preview.impact}</p>
      <small>{expired ? '预检已过期，请重新预检。' : '有效期至 ' + dateText(preview.expires_at)}</small>
    </>}
    <div className="sys-actions">
      {preview && <button className="ghost-button" disabled={working} onClick={() => {
        setPreview(undefined); setProblem('');
      }}>取消</button>}
      <button className="button button--primary" disabled={working}
        onClick={() => void submit(expired ? undefined : preview)}>
        {working ? '处理中…' : !preview ? '预检影响' : expired ? '重新预检' : '确认执行'}
      </button>
    </div>
  </div>;
}

function Issue({ item, disabled }: { item: Check; disabled: boolean }) {
  const links: Record<string, string> = {
    '/settings/about': '版本与更新', '/settings/backup-restore': '备份与恢复',
    '/logs?view=events': '事件日志', '/logs?view=messages': '消息排查',
    '/settings/maintenance?view=tasks': '维护任务',
    '/extensions': '渠道与设备',
  };
  return <>
    <h2>{item.title}</h2>
    <p>{item.detail}</p>
    <h3>处理建议</h3><p>{item.advice}</p>
    {item.target && <dl className="sys-facts"><dt>目标</dt><dd><code>{item.target}</code></dd></dl>}
    {item.href && Object.hasOwn(links, item.href) && <Link to={item.href}>{links[item.href]} →</Link>}
    {item.href && /^\/settings\/connectors\?intake=[a-z0-9_-]{1,16}$/.test(item.href) &&
      <Link to={item.href}>检查群消息接收 →</Link>}
    {item.status !== 'ok' && item.action && item.target && !disabled &&
      <Operation key={JSON.stringify([item.id, item.target, item.action, item.detail])}
        action={item.action} target={item.target} />}
  </>;
}

const checkViews = { general: '常规检查', assembly: '装配清单', window: '窗口诊断' };

export function Checks() {
  const [view, setView] = useState<keyof typeof checkViews>('general');
  const source = useRead(system.overview, 0, view !== 'general');
  return <>
    <Header title="系统检查" source={view === 'general' ? source : undefined}>
      <Link to="/settings/maintenance?view=tests">功能测试</Link>
      <Link to="/logs">待处理</Link><Link to={tasksPath}>维护任务</Link>
    </Header>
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

export function Overview({ issue }: { issue: string }) {
  const [mode, setMode] = useState<'open' | 'closed'>('open');
  const [picked, pick] = useState(issue);
  const source = useRead(system.overview);
  const checks = source.value?.checks ?? [];
  const issues = checks.filter((item) => item.status !== 'ok').sort((a, b) => priority[a.status] - priority[b.status]);
  const selected = picked ? checks.find((item) => item.id === picked) : issues[0];
  return <>
    <Header title="待处理" source={mode === 'open' ? source : undefined}>
      <Link to={incidentsPath}>异常汇总</Link>
      <Link to="/settings/maintenance">系统检查</Link><Link to={tasksPath}>维护任务</Link>
    </Header>
    {mode === 'open' && !picked && !source.error && source.value?.diagnostics &&
      <RecentIncidents key={source.time} />}
    <Filters label="问题状态" choices={{ open: '未解决', closed: '已解决' }} value={mode} set={setMode} />
    {mode === 'closed' ? <TaskList id="" resolved /> : <>
      <Notice {...source} />
      {source.value && <Split focused={!!picked} back={() => pick('')}
        list={<>
          <small>{issues.length} 项需关注 · 共 {checks.length} 项检查</small>
          {issues.map((item) => <CheckRow key={item.id} item={item} active={item === selected}
            onClick={() => pick(item.id)} />)}
          {!issues.length && <p>{!checks.length ? '当前服务没有提供检查结果。' :
            source.error ? '上次检查没有发现问题。' : '本轮未发现问题。'}</p>}
          {!!picked && !selected && <p>本轮未返回该检查项，无法确定处理结果。</p>}
        </>}
        detail={selected && <Issue item={selected} disabled={!!source.error || source.loading} />} />}
    </>}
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

function TaskList({ id, resolved }: { id: string; resolved?: boolean }) {
  const source = useRead(system.tasks);
  const [mode, setMode] = useState<'all' | Task['status']>(resolved ? 'verified' : 'all');
  const [picked, pick] = useState(id);
  const visible = (source.value?.items ?? []).filter((item) => mode === 'all' || item.status === mode);
  const selected = picked ? visible.find((item) => item.id === picked) : visible[0];
  return <>
    {resolved ? <div className="sys-header">
      <small>已核验的历史任务，当前状态请以系统检查为准。</small>
      <button className="ghost-button" disabled={source.loading} onClick={source.refresh}>刷新</button>
    </div> : <>
      <Header title="维护任务" source={source}>
        <Link to="/settings/backup-restore">备份与恢复</Link><Link to="/settings/about">版本与更新</Link>
      </Header>
      <Filters label="任务状态" choices={{ all: '全部任务', ...taskStates }} value={mode}
        set={(next) => { setMode(next); pick(''); }} />
    </>}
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
