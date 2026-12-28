import { useState } from 'react';
import { shortSha } from '../../about/source';
import type { GitDeployment, GitUpdateJob, GitUpdateRequest, GitUpdateView } from '../../types';
import { CheckIcon, ChevronIcon } from '../Icons';
import { Mark } from './GitMark';
import { SourceNotice } from './GitUpdateSettings';

const date = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});

function displayTime(time: string | null) {
  return time && Number.isFinite(Date.parse(time)) ? date.format(new Date(time)) : '';
}

const phaseLabels = {
  checking: '检查', preparing: '准备', building: '构建', stopping: '暂停收发',
  backing_up: '备份', drilling: '恢复演练', migrating: '迁移', switching: '切换',
  starting: '启动', verifying: '核验', reverting: '恢复原版',
};

function breakdown(job: GitUpdateJob) {
  const parts: string[] = [];
  for (const phase of Object.keys(phaseLabels) as (keyof typeof phaseLabels)[]) {
    const ms = job.timings_ms?.[phase];
    if (ms !== undefined && ms > 0) {
      parts.push(phaseLabels[phase] + ' ' + (ms < 10 ? '<0.01' : Number((ms / 1000).toFixed(2))) + ' 秒');
    }
  }
  return parts.length ? <p>{parts.join(' · ')}</p> : null;
}

export function deployments(view: GitUpdateView): GitDeployment[] {
  // An older executor exposes the previous commit only.
  return view.history ?? (view.previous ? [{
    commit: view.previous, subject: '', source_url: null, activated_at: null,
  }] : []);
}

export function GitUpdateHistory({ view, disabled, begin }: {
  view: GitUpdateView; disabled: boolean; begin: (action: GitUpdateRequest['action'], commit?: string) => void;
}) {
  const [records, setRecords] = useState(false);
  const rows = deployments(view).filter(row =>
    row.commit !== view.current && !(view.can_apply && row.commit === view.target)
  );
  const jobs = view.jobs ?? [];
  if (!view.catalog_supported && !view.history && !rows.length && !jobs.length) return null;
  return (
    <section className="up-library" aria-label="可选版本与操作记录">
      <div className="up-library-head">
        <div className="up-tabs" role="group" aria-label="选择列表">
          <button type="button" aria-pressed={!records} onClick={() => setRecords(false)}>历史版本</button>
          {view.jobs && <button type="button" aria-pressed={records} onClick={() => setRecords(true)}>更新记录</button>}
        </div>
        {!records && view.catalog_supported && <button type="button" className="up-action"
          disabled={disabled || !view.can_catalog} onClick={() => begin('catalog')}>
          {view.releases ? '刷新发布' : view.state === 'blocked' ? '查看其他发布' : '其他发布'}
        </button>}
      </div>
      {!records ? <ul className="panel up-build-list" aria-label="历史版本">
        {rows.map(row => {
          const previous = row.commit === view.previous;
          const again = previous && view.state === 'rolled_back';
          const verb = again ? '切回' : '回退';
          return (
            <li key={row.commit} className="up-build">
              <div className="up-build-no">
                <span className="up-node"><Mark name="commit" size={18} /></span>
                {row.version && <strong>v{row.version}</strong>}
                <code title={row.commit}>{shortSha(row.commit)}</code>
                {previous && <small>{again ? '回退前' : '上一版'}</small>}
              </div>
              <span className="up-build-summary">{row.rollback_blocked
                ? '与当前数据库的兼容性未确认，已保留快照' : row.subject || '本机保留的源码和网页'}</span>
              <span className="up-date">{displayTime(row.activated_at)}</span>
              {row.rollback_blocked ? <span className="up-blocked">不可回退</span> :
              <button type="button" className="up-action" aria-label={verb + '至 ' + shortSha(row.commit)}
                disabled={disabled || !view.can_rollback} onClick={() => begin('rollback', row.commit)}>
                <Mark name={again ? 'arrow' : 'undo'} size={15} />{verb}
              </button>}
            </li>
          );
        })}
        {view.releases?.map(row => {
          const prepared = !row.forward && view.state === 'staged' && row.commit === view.target;
          const selected = row.forward && row.commit === view.target && row.tag === view.release_tag &&
            (view.can_apply || view.can_upgrade);
          const verb = row.forward ? selected ? '已选' : '选择' : prepared ? '回退' : '准备';
          return (
            <li key={row.commit} className={row.eligible ? 'up-build' : 'up-build unavailable'}>
              <div className="up-build-no">
                <span className="up-node"><Mark name="branch" size={18} /></span>
                <strong>{row.tag}</strong><code title={row.commit}>{shortSha(row.commit)}</code>
              </div>
              <span className="up-build-summary">{!row.eligible ? '需要完整部署' :
                row.forward ? selected ? '已就绪，在上方确认更新' : '核对升级条件，确认后安装' :
                prepared ? '发布文件已核验' : '先准备文件，确认后切换'}</span>
              <span className="up-date">仓库发布</span>
              {row.eligible ? <button type="button" className="up-action"
                aria-label={(prepared ? '回退至 ' : verb + ' ') + row.tag}
                disabled={disabled || selected || !(prepared ? view.can_restore : view.can_stage)}
                onClick={() => begin(prepared ? 'restore' : 'stage', row.commit)}>
                <Mark name={prepared ? 'undo' : 'arrow'} size={15} />{verb}
              </button> : <span className="up-blocked">不可切换</span>}
            </li>
          );
        })}
        {view.releases?.length === 0 ? <li className="up-empty">仓库中没有其他稳定发布</li> :
          !rows.length && !view.releases && <li className="up-empty">还没有其他已核验的本机版本</li>}
      </ul> : <section className="panel up-log" aria-label="更新记录">
        {jobs.map((job, i) => {
          const failed = job.state === 'failed' || job.state === 'interrupted' || job.state === 'maintenance';
          const action = { rollback: '回退', restore: '回退', stage: '准备', check: '检查与准备', apply: '更新', upgrade: '数据升级' }[job.action];
          const result = job.state === 'maintenance' ? '待核对' : job.state === 'interrupted' ? '中断' : failed ? '失败' : '完成';
          return (
            <details key={job.at + job.current + job.target + (jobs.length - i)}>
              <summary>
                <span className={failed ? 'up-result up-err' : 'up-result'}>
                  {failed ? <Mark name="warn" /> : <CheckIcon size={15} />}{action}{result}
                </span>
                <span className="up-from">
                  <code title={job.current}>{shortSha(job.current)}</code>
                  {job.target && <><Mark name="arrow" size={15} /><code title={job.target}>{shortSha(job.target)}</code></>}
                </span>
                <span className="up-time"><Mark name="time" size={14} />{Number((job.duration_ms / 1000).toFixed(2))} 秒</span>
                <span className="up-date">{displayTime(job.at)}</span><ChevronIcon size={16} />
              </summary>
              {job.task_id && <p>任务编号 <code>{job.task_id}</code></p>}
              {breakdown(job)}
              {job.source_url && <SourceNotice url={job.source_url} local={job.action === 'rollback'} />}
              <p>{job.message || (['available', 'upgrade_ready', 'staged'].includes(job.state) ? '已准备文件，未切换运行版本。' :
                failed ? '请核对当前运行版本。' : '服务和网页已通过核验。')}</p>
            </details>
          );
        })}
        {!jobs.length && <p className="up-empty">暂无更新记录</p>}
      </section>}
    </section>
  );
}
