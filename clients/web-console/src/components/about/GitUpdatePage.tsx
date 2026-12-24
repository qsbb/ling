import { useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { formatPublished, shortSha } from '../../about/source';
import { explainError } from '../../errors';
import type { GitUpdateRequest, GitUpdateState, GitUpdateView, ImageUpdateV2 } from '../../types';
import { RefreshIcon } from '../Icons';
import { InstallPlan, ReleaseHeader } from './ReleaseSurface';

const stages: Record<GitUpdateState, string> = {
  offline: '更新服务离线', idle: '检查 Git 分支上的新提交', checking: '正在检查分支…',
  current: '当前已是最新提交', available: '发现新提交', blocked: '需要完整部署',
  preparing: '正在准备源码…', building: '正在构建网页…', switching: '正在切换服务…',
  verifying: '正在验证服务和网页…', reverting: '正在恢复原版本…',
  succeeded: '更新完成', rolled_back: '已回退到上一版', failed: '任务未完成', interrupted: '更新中断',
};

function conclusion(view: GitUpdateView) {
  if (!view.online) return stages.offline;
  if (view.queued) return '等待更新服务接收…';
  if (view.busy) return stages[view.state];
  if (!view.matches || (['succeeded', 'rolled_back'].includes(view.state) && view.target !== view.current)) {
    return '运行版本尚未核实';
  }
  if (view.state === 'available') return '发现 ' + view.count + ' 个新提交';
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
  const [error, setError] = useState('');
  const [connection, setConnection] = useState('');
  const [sending, setSending] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const submitting = useRef(false);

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
        setConnection('');
        setView(next);
        setPlan(old => old && next.online && !next.busy && next.matches &&
          next.generation === old.generation && next.current === old.current &&
          (old.action === 'apply' ? next.can_apply && next.target === old.target :
            next.can_rollback && next.previous === old.target) ? old : null);
        delay = next.busy ? 1000 : 6000;
      } catch (err) {
        if (!alive) return;
        setPlan(null);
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

  async function submit(body: GitUpdateRequest) {
    if (submitting.current || connection || view?.generation !== body.generation) return;
    submitting.current = true;
    setSending(true);
    setError('');
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 10000);
    try {
      await api.requestGitUpdate(body, controller.signal);
    } catch (err) {
      setError(err instanceof ApiError ? explainError(err).reason : '未收到提交回执，请先核对任务状态。');
    } finally {
      window.clearTimeout(timeout);
      setPlan(null);
      setView(null);
      setSending(false);
      setRefresh(n => n + 1);
      submitting.current = false;
    }
  }

  function begin(action: GitUpdateRequest['action']) {
    if (!view?.current || !view.generation || sending || connection) return;
    const target = action === 'check' ? null : action === 'apply' ? view.target : view.previous;
    const body = { action, current: view.current, generation: view.generation, target };
    if (action === 'check') void submit(body);
    else if (target) setPlan(body);
  }

  const rollback = plan?.action === 'rollback';
  const disabled = sending || Boolean(connection);
  const confirmed = view?.matches && view.current === view.target &&
    (view.state === 'succeeded' || view.state === 'rolled_back');
  const changed = confirmed && view.current !== initial.commit;
  return (
    <section className="page release-page">
      <ReleaseHeader source onBack={onBack} version={view?.version ?? initial.version}
        commit={view?.current ?? initial.commit} />
      {owner && <section className="panel update-card release-main" aria-label="Git 更新">
        <div className="release-hero" data-warning={Boolean(connection || view?.message || (view && !view.online))}>
          <span className="release-icon"><RefreshIcon size={28} /></span>
          <div className="release-message">
            <h2 className="update-card__conclusion" role="status">
              {connection || (sending ? '正在提交…' : view ? conclusion(view) : '正在读取更新状态…')}
            </h2>
            {view?.branch && <p className="update-card__checked" style={{ overflowWrap: 'anywhere' }}>
              Git · {view.branch}{view.checked_at && ' · 检查于 ' + formatPublished(view.checked_at)}
            </p>}
          </div>
          <div className="update-card__actions">
            {changed && <button className="button button--primary" type="button"
              onClick={() => window.location.reload()}>刷新页面</button>}
            {view?.can_apply && <button type="button" className="button button--primary"
              disabled={disabled} onClick={() => begin('apply')}>更新至 {shortSha(view.target)}</button>}
            {view?.can_check && <button type="button" disabled={disabled}
              className={view.can_apply || changed ? 'ghost-button' : 'button button--primary'}
              onClick={() => begin('check')}>{view.can_apply ? '重新检查' : '检查更新'}</button>}
          </div>
        </div>
        {view?.message && !connection && <p className="update-card__notice update-card__notice--warn">{view.message}</p>}
        {error && <p role="alert" className="update-card__notice update-card__notice--warn">{error}</p>}
        {view && (view.state === 'available' || view.state === 'blocked') && view.subjects.length > 0 &&
          <div className="update-notes" style={{ overflowWrap: 'anywhere' }}>
            <strong>{view.can_apply && (view.web_changed ? '重新构建网页' : '沿用当前网页')}
              {view.count > view.subjects.length && ' · 最近 ' + view.subjects.length + ' 个提交'}</strong>
            <ul className="update-notes__list">{view.subjects.map((subject, i) => <li key={i}>{subject}</li>)}</ul>
          </div>}
        {view?.can_rollback && <div className="release-more">
          <button type="button" className="ghost-button" disabled={disabled}
            onClick={() => begin('rollback')}>回退至 {shortSha(view.previous)}</button>
        </div>}
        {plan && <InstallPlan current={shortSha(plan.current)} target={shortSha(plan.target)}
          title={rollback ? '回退计划' : '安装计划'} onClose={() => setPlan(null)} submitting={sending}>
          <div className="update-confirm">
            <div className="release-plan__body"><div className="release-plan__impact">
              <p>{rollback ? '恢复上一份源码和网页。' : '仅安装本次确认的提交。'}切换时服务将短暂停用，页面会自动重连。</p>
              <p>保留现有配置和数据。此次操作不备份、迁移或回滚数据库。</p>
            </div></div>
            <div className="panel__actions">
              <button type="button" className="button button--small" disabled={disabled}
                onClick={() => setPlan(null)}>取消</button>
              <button type="button" className="button button--primary button--small" disabled={disabled}
                onClick={() => void submit(plan)}>{rollback ? '确认回退并重启' : '确认更新并重启'}</button>
            </div>
          </div>
        </InstallPlan>}
      </section>}
    </section>
  );
}
