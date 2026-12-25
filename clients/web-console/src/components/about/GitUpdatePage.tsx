import { useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { formatPublished, shortSha } from '../../about/source';
import { explainError } from '../../errors';
import type { GitSetting, GitSettingsRequest, GitUpdateRequest, GitUpdateState, GitUpdateView, ImageUpdateV2 } from '../../types';
import { ArrowLeftIcon, CheckIcon, RefreshIcon, SlidersIcon } from '../Icons';
import { Landscape } from './GitLandscape';
import { Mark } from './GitMark';
import { DEFAULT_REPOSITORY, GitUpdateSettings, SourceNotice } from './GitUpdateSettings';
import { deployments, GitUpdateHistory } from './GitUpdateHistory';
import '../../git-update.css';
import { InstallPlan, ReleaseHeader } from './ReleaseSurface';

const stages: Record<GitUpdateState, string> = {
  staged: '回退文件已准备', offline: '更新服务离线', idle: '尚未检查更新', checking: '正在检查分支…',
  current: '已是最新版本', available: '发现新提交', blocked: '暂时无法更新',
  upgrade_ready: '这次更新将升级日程', stopping: '正在暂停收发…', backing_up: '正在创建备份…',
  drilling: '正在验证备份能否恢复…', migrating: '正在升级日程数据…', starting: '正在检查启动条件…',
  maintenance: '升级结果待核对',
  preparing: '正在准备源码…', building: '正在构建网页…', switching: '正在切换服务…',
  verifying: '正在验证服务和网页…', reverting: '正在恢复原版本…',
  succeeded: '更新完成', rolled_back: '已回退到上一版', failed: '任务未完成', interrupted: '更新中断',
};

const daily = '0172_daily_planning';

function migrationKnown(view: GitUpdateView) {
  if (view.migration === daily) return true;
  const revision = /^[0-9]{4}_[a-z0-9_]{1,27}$/;
  return !!view.schema && !!view.migration && revision.test(view.schema) && revision.test(view.migration)
    && Number.isInteger(view.migration_count) && (view.migration_count ?? 0) > 0
    && Number(view.migration.slice(0, 4)) - Number(view.schema.slice(0, 4)) >= (view.migration_count ?? 0);
}

function impact(view: GitUpdateView) {
  return [
    view.target_version && view.target_version !== view.version ? '升级至 v' + view.target_version : '',
    view.runtime_changed ? '更换运行镜像' : '',
    view.builder_changed ? '更新网页构建环境' : '',
    view.cache_hit ? '已复用核验过的网页' : '',
  ].filter(Boolean).join(' · ');
}

const checkLabel = { passed: '主线检查通过', failed: '主线检查未通过', pending: '主线检查中',
  unknown: '未获取到主线结果', local: '宿主已核准专项检查' };


async function progress(task: string, signal: AbortSignal): Promise<GitUpdateState | null> {
  const response = await fetch('/v1/version/git-update-progress', {
    signal, credentials: 'omit', redirect: 'error', cache: 'no-store', headers: { 'X-Ling-Task': task },
  });
  if (!response.ok) return null;
  const { stage } = await response.json();
  return ['stopping', 'backing_up', 'drilling', 'migrating', 'starting', 'maintenance'].includes(stage) ? stage : null;
}

function conclusion(view: GitUpdateView) {
  if (!view.online) return stages.offline;
  if (view.queued) return '等待更新服务接收…';
  if (view.busy && view.action === 'catalog') return '正在查询其他发布…';
  if (view.busy && view.state === 'migrating' && view.migration !== daily) return '正在升级数据库…';
  if (view.busy && view.action === 'tools') return '正在交接更新服务…';
  if (view.busy && view.runtime_changed && ['building', 'preparing'].includes(view.state)) return '正在准备运行环境…';
  if (view.busy) return stages[view.state];
  if (view.state === 'maintenance') return stages.maintenance;
  if (!view.matches || (['succeeded', 'rolled_back'].includes(view.state) && view.target !== view.current)) {
    return '运行版本尚未核实';
  }
  if (view.source_changed) return view.source_url === DEFAULT_REPOSITORY ? '已恢复 GitHub 来源' : '更新来源已切换';
  if (view.state === 'rolled_back' && view.history) return '已切换到所选版本';
  if (view.state === 'current' && view.unchanged) return '运行内容没有变化';
  if (view.state === 'idle' && view.action === 'tools') return '更新服务已就绪';
  if (view.can_tools) return '先升级更新服务';
  if (view.state === 'upgrade_ready' && (!view.can_upgrade || !migrationKnown(view))) return '升级条件尚未核实';
  if (view.state === 'upgrade_ready' && view.migration !== daily) return '这次更新需要升级数据库';
  if (view.state === 'upgrade_ready' && view.schema === daily) return '日程数据已就绪';
  if (view.state === 'failed' && view.action === 'upgrade' && view.bridge && view.schema === daily) return '仍在运行过渡版';
  if (view.state === 'available') return view.prepared ? view.count + ' 个新提交已就绪' : '发现 ' + view.count + ' 个新提交';
  return stages[view.state];
}

interface Props {
  onBack: () => void;
  initial: ImageUpdateV2['current'];
  owner: boolean;
}

export function GitUpdatePage({ onBack, initial, owner }: Props) {
  const [view, setView] = useState<GitUpdateView | null>(null);
  const [plan, setPlan] = useState<GitUpdateRequest | null>(null);
  const [settings, setSettings] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [connection, setConnection] = useState('');
  const [sending, setSending] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const submitting = useRef(false);
  const task = useRef<string | null>(null);

  // One read at a time. Stop polling across a write and discard any older reply.
  useEffect(() => {
    if (!owner || sending) return;
    let alive = true;
    let timer: number;
    const controller = new AbortController();
    async function poll() {
      let delay = 2000;
      const timeout = window.setTimeout(() => controller.abort(), 8000);
      try {
        const next = await api.gitUpdate(controller.signal);
        if (!alive) return;
        if (!next.busy && next.state !== 'upgrade_ready') task.current = null;
        setConnection('');
        setView(next);
        setSettings(old => next.can_configure && old === next.generation ? old : null);
        setPlan(old => old && next.online && !next.busy && next.matches &&
          next.generation === old.generation && next.current === old.current &&
          (old.action === 'apply' ? next.can_apply && next.target === old.target :
            old.action === 'restore' ? next.can_restore && next.target === old.target :
            next.can_rollback && deployments(next).some(row => row.commit === old.target && !row.rollback_blocked)) ? old : null);
        delay = next.busy ? 1000 : 6000;
      } catch (err) {
        if (!alive) return;
        setPlan(null);
        setSettings(null);
        if (err instanceof ApiError && [401, 403, 409].includes(err.status)) {
          setView(null);
          task.current = null;
        } else if (task.current) {
          const stage = await progress(task.current, controller.signal).catch(() => null);
          if (!alive) return;
          if (stage) {
            setView(old => old && ({ ...old, state: stage, busy: stage !== 'maintenance', queued: false, online: true,
              message: stage === 'maintenance' ? '服务已暂停，请管理员核对原任务后继续。' : null,
              action: 'upgrade', can_upgrade: false, can_configure: false, can_check: false,
              can_rollback: false, can_catalog: false, can_apply: false }));
            setConnection('');
            delay = 1000;
            return;
          }
        }
        setConnection(err instanceof ApiError && [401, 403, 409].includes(err.status)
          ? explainError(err).reason : '正在重新连接，等待服务确认…');
      } finally {
        window.clearTimeout(timeout);
        if (alive) timer = window.setTimeout(() => setRefresh(n => n + 1), delay);
      }
    }
    void poll();
    return () => {
      alive = false;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [owner, sending, refresh]);

  async function submit(body: GitUpdateRequest | GitSettingsRequest) {
    if (!owner || submitting.current || connection || view?.generation !== body.generation || view.current !== body.current) return;
    submitting.current = true;
    task.current = body.action === 'upgrade' ? body.generation : null;
    setSending(true);
    setError('');
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 10000);
    try {
      if ('target' in body) await api.requestGitUpdate(body, controller.signal);
      else await api.configureGitUpdate(body, controller.signal);
    } catch (err) {
      setError(err instanceof ApiError ? explainError(err).reason : '未收到提交回执，请先核对任务状态。');
    } finally {
      window.clearTimeout(timeout);
      setPlan(null);
      setSettings(null);
      if (body.action !== 'upgrade') setView(null);
      else setView(old => old && ({ ...old, can_upgrade: false, queued: true, busy: true,
        can_configure: false, can_check: false, can_catalog: false, can_rollback: false }));
      setSending(false);
      setRefresh(n => n + 1);
      submitting.current = false;
    }
  }

  function begin(action: GitUpdateRequest['action'], selected?: string) {
    if (!view?.current || !view.generation || sending || connection) return;
    const target = action === 'check' ? null : action === 'apply' || action === 'upgrade' || action === 'tools' ? view.target : selected ?? null;
    if (action === 'tools') {
      if (target && view.can_tools && view.state === 'blocked') {
        void submit({ action, current: view.current, generation: view.generation, target });
      }
      return;
    }
    if (action === 'upgrade') {
      if (target && view.state === 'upgrade_ready' && view.can_upgrade && migrationKnown(view)) {
        void submit({ action, current: view.current, generation: view.generation, target });
      }
      return;
    }
    if (action === 'rollback' && (!view.can_rollback || !deployments(view).some(row => row.commit === target && !row.rollback_blocked))) return;
    if (action === 'catalog' && !view.can_catalog) return;
    if (action === 'stage' && (!view.can_stage || !view.releases?.some(r => r.eligible && r.commit === target))) return;
    if (action === 'restore' && (!view.can_restore || view.target !== target)) return;
    const body = { action, current: view.current, generation: view.generation, target };
    if (action === 'check' || action === 'catalog' || action === 'stage') void submit(body);
    else if (target) setPlan(body);
  }

  function configure(setting: GitSetting) {
    if (!view?.current || !view.generation || !view.can_configure || settings !== view.generation) return;
    void submit({ ...setting, current: view.current, generation: view.generation });
  }

  if (!owner) return (
    <section className="page release-page">
      <ReleaseHeader source onBack={onBack} version={initial.version} commit={initial.commit} />
    </section>
  );
  const rollback = plan?.action === 'rollback' || plan?.action === 'restore';
  const release = view?.releases?.find(row => row.commit === view.target);
  const local = view && plan?.action === 'rollback' ? deployments(view).find(row => row.commit === plan?.target) : null;
  const disabled = sending || Boolean(connection);
  const confirmed = view?.online && view.matches && !view.busy && view.current === view.target &&
    (view.state === 'succeeded' || view.state === 'rolled_back');
  const changed = confirmed && view.current !== initial.commit;
  const official = view?.source_url === DEFAULT_REPOSITORY;
  const current = view?.current ?? initial.commit;
  const busy = view?.busy;
  const checking = view?.state === 'checking';
  const live = view?.online && view.matches && !connection;
  const heading = connection || (sending ? '正在提交…' : view ? conclusion(view) : '正在读取更新状态…');
  const notes = live && !busy && ['available', 'blocked', 'upgrade_ready'].includes(view.state);
  const moving = view && ['switching', 'verifying', 'reverting', 'stopping', 'backing_up', 'drilling', 'migrating', 'starting', 'maintenance'].includes(view.state);
  const upgrade = live && !busy && view.state === 'upgrade_ready' && view.can_upgrade && migrationKnown(view);
  const source = local ? local?.source_url : view?.source_url;
  return (
    <section className="page release-page up-page" aria-label="Git 更新">
      <header className="release-head up-head">
        <div className="up-heading">
          <button type="button" className="back-link" aria-label="返回设置" onClick={onBack}>
            <ArrowLeftIcon size={18} />
          </button>
          <h1 className="page__title">版本与更新</h1>
        </div>
        {view && <div className="up-tools">
          {view.checked_at && <span className="up-checked">上次检查 {formatPublished(view.checked_at)}</span>}
          <button type="button" className="up-utility" disabled={disabled || !view.can_check}
            onClick={() => begin('check')}>
            <RefreshIcon size={16} className={checking ? 'up-spin' : ''} />{checking ? '检查中' : '检查更新'}
          </button>
          {view.source_supported && <button type="button" className="up-utility up-square" aria-label="更新设置"
            title="更新设置" onClick={() => setSettings(view.generation)} disabled={disabled || !view.can_configure}>
            <SlidersIcon size={18} />
          </button>}
        </div>}
      </header>
      <section className="panel up-top">
        <div className="up-hero">
          <Landscape />
          <div className="up-summary">
            <div className="up-kicker">
              <span className="up-status" data-pending={moving || !live}>
                {moving || connection ? '上次运行' : '当前运行'} <b>v{view?.version ?? initial.version}</b>
              </span>
              <code title={current ?? undefined}>{shortSha(current)}</code>
              {view?.bridge && <span>过渡版</span>}
              {busy && view.target && !view.queued ? <span className="up-target">
                <Mark name="arrow" size={15} /><code title={view.target}>{shortSha(view.target)}</code>
              </span> : view?.branch && <span className="up-source">
                {official && <span className="up-provider">GitHub</span>}<Mark name="branch" size={14} />{view.branch}
              </span>}
            </div>
            <h2 role="status" aria-live="polite">{heading}</h2>
            {live && !busy && view.can_tools && <p className="up-impact">
              宿主已核准此工具包。交接期间应用照常运行，完成后请重新检查更新。
            </p>}
            {notes && !view.can_tools && impact(view) && <p className="up-impact">{impact(view)}</p>}
            {upgrade && <p className="up-impact">
              {view.migration !== daily
                ? `数据库 ${view.schema?.slice(0, 4)} → ${view.migration?.slice(0, 4)}，共 ${view.migration_count} 步。先备份并在恢复副本上验证。`
                : view.schema === daily ? '已保留两个新字段。将直接切换程序，不重复迁移。' :
                '备份并验证后新增两个日程字段，保留原有日程。'}
              切换时会暂停收发，部分平台可能漏收消息。
              启用后不能直接回退到旧版。
            </p>}
            <div className="up-line">
              {changed && <button className="up-main" type="button"
                onClick={() => window.location.reload()}>刷新页面</button>}
              {live && !busy && view.can_tools && <button className="up-main" type="button" disabled={disabled}
                onClick={() => begin('tools')}>升级更新服务</button>}
              {upgrade && <button className="up-main" type="button" disabled={disabled} onClick={() => begin('upgrade')}>
                <Mark name="up" size={17} />{view.schema === daily && view.migration === daily ? '继续升级' : '备份并更新'}
              </button>}
              {upgrade && <span>目标 <code title={view.target ?? undefined}>{shortSha(view.target)}</code></span>}
              {live && view.can_apply && !view.migration && <button type="button" className="up-main"
                disabled={disabled} onClick={() => begin('apply')}>
                <Mark name="up" size={17} />更新至 {shortSha(view.target)}
              </button>}
              {view && !connection && <span className={view.message ? 'up-error' : undefined}>
                {!view.online ? '请检查宿主更新服务。' : view.queued ? '等待宿主确认请求。' :
                  view.can_tools ? '' :
                  view.message || (!view.matches && !busy ? '请核对运行提交和网页文件。' :
                    view.can_apply ? (view.prepared ? '服务将短暂重连' : '确认后准备文件并重启') :
                    view.can_restore && release ? release.tag + ' 已就绪，确认回退后才会重启。' :
                    view.source_changed ? '当前版本未变，请检查更新。' :
                    view.state === 'idle' ? '检查当前分支有无新提交。' :
                    view.state === 'current' && view.unchanged ? '仅有与运行无关的提交，无需重启。' :
                    view.state === 'current' ? '当前分支没有新提交。' :
                    confirmed ? '服务和网页已核验。' :
                    moving ? '请等待核验，页面将自动重连。' :
                    ['checking', 'building', 'preparing'].includes(view.state) ? '当前服务继续运行。' : '')}
              </span>}
            </div>
          </div>
        </div>
        {view?.source_url && !official && <SourceNotice url={view.source_url} />}
        {error && <p role="alert" className="update-card__notice update-card__notice--warn">{error}</p>}
        {!connection && view?.online && view.busy && !view.queued && <Progress view={view} />}
        {notes && view.checks && !view.message && <p className="up-note-meta">{checkLabel[view.checks]}</p>}
        {upgrade && view.migration === daily && <section className="up-notes up-daily" aria-label="本次变化">
          <h3>本次变化</h3>
          <ul>
            <li><Mark name="commit" size={16} /><span>可单独刷新今天和明天的安排，按项查看结果。</span></li>
            <li><Mark name="commit" size={16} /><span>跨夜休息可以延续到次日，预计时段与实际休息分开记录。</span></li>
          </ul>
          <details>
            <summary>查看更新详情 · {view.count} 次提交</summary>
            <p>{view.schema === daily ? '当前数据库已是 0172。' :
              '数据库 0171 → 0172。验证恢复点后再迁移。'}
              若新程序已开始收发，系统不会用旧备份覆盖新消息。</p>
            <ul>{view.subjects.map((subject, i) => <li key={i}><Mark name="commit" size={16} /><span>{subject}</span></li>)}</ul>
          </details>
        </section>}
        {notes && (!upgrade || view.migration !== daily) && view.subjects.length > 0 && <section className="up-notes" aria-label="本次变化">
          <header>
            <h3>{view.count > view.subjects.length ? '最近 ' + view.subjects.length + ' 个提交' : '本次变化'}</h3>
            {view.can_apply && <span className="up-note-meta">
              {view.prepared ? '文件已核验' : view.web_changed ? '重新构建网页' : '沿用当前网页'}
            </span>}
          </header>
          <ul>{view.subjects.map((subject, i) => <li key={i}>
            <Mark name="commit" size={16} /><span>{subject}</span>
          </li>)}</ul>
        </section>}
      </section>
      {view && <GitUpdateHistory view={view} disabled={disabled} begin={begin} />}
      {settings && view?.can_configure && settings === view.generation &&
        <GitUpdateSettings view={view} close={() => setSettings(null)} save={configure} />}
      {plan && view && <InstallPlan current={shortSha(plan.current)} target={shortSha(plan.target)}
        title={rollback ? '确认回退' : '确认更新'} onClose={() => setPlan(null)} submitting={sending}>
        <div className="update-confirm">
          <div className="release-plan__body"><div className="release-plan__impact">
            {source && <SourceNotice url={source} local={Boolean(local)} />}
            {!rollback && impact(view) && <p>{impact(view)}</p>}
            {local?.subject && <p>{local.subject}</p>}
            <p>{local ? '恢复所选的本机源码和网页，无需从仓库下载。' :
              rollback ? '将重新核对 ' + release?.tag + ' 的提交，再切换到已准备的文件。' : '仅安装本次确认的提交。'}
              切换时服务将短暂停用，页面会自动重连。</p>
            <p><strong>保留现有配置和数据。</strong>此次操作不备份、迁移或回滚数据库。</p>
          </div></div>
          <div className="panel__actions">
            <button type="button" className="button" disabled={disabled} onClick={() => setPlan(null)}>取消</button>
            <button type="button" className="button button--primary" disabled={disabled}
              onClick={() => void submit(plan)}>{rollback ? '确认回退并重启' : '确认更新并重启'}</button>
          </div>
        </div>
      </InstallPlan>}
    </section>
  );
}

function Progress({ view }: { view: GitUpdateView }) {
  if (view.state === 'reverting') return <p className="update-card__notice">正在核对恢复结果。</p>;
  if (view.action === 'stage' || view.action === 'catalog') return null;
  const full = view.action === 'upgrade' && !(view.schema === daily && view.migration === daily);
  const steps = full ? ['准备', '暂停', '备份', '验证', '迁移', '启动', '核对'] : view.action === 'check'
    ? ['检查分支', '准备文件']
    : ['准备文件', '切换服务', '核验运行版本'];
  const current = full ? ['stopping', 'backing_up', 'drilling', 'migrating', 'starting', 'verifying'].indexOf(view.state) + 1
    : view.action === 'check' ? (view.state === 'checking' ? 0 : 1)
    : ['switching', 'stopping', 'starting'].includes(view.state) ? 1 : view.state === 'verifying' ? 2 : 0;
  if (view.action === 'check' && !view.auto_prepare) return null;
  return (
    <ol aria-label="任务进度" className="up-track">
      {steps.map((label, i) => (
        <li key={label} data-step={i === current ? 'here' : i < current ? 'done' : 'after'}
          aria-current={i === current ? 'step' : undefined}>
          <i>{i < current && <CheckIcon size={13} />}</i><span>{label}</span>
        </li>
      ))}
    </ol>
  );
}
