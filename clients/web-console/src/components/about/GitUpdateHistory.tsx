import { useState } from 'react';
import { shortSha } from '../../about/source';
import type { GitDeployment, GitUpdateView } from '../../types';
import { CheckIcon, ChevronIcon } from '../Icons';
import { Mark } from './GitMark';
import { SourceNotice } from './GitUpdateSettings';

const date = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});

function displayTime(time: string | null) {
  return time && Number.isFinite(Date.parse(time)) ? date.format(new Date(time)) : '';
}

export function deployments(view: GitUpdateView): GitDeployment[] {
  // An older executor exposes the previous commit only.
  return view.history ?? (view.previous ? [{
    commit: view.previous, subject: '', source_url: null, activated_at: null,
  }] : []);
}

export function GitUpdateHistory({ view, disabled, select }: {
  view: GitUpdateView; disabled: boolean; select: (commit: string) => void;
}) {
  const [records, setRecords] = useState(false);
  const rows = deployments(view).filter(row =>
    row.commit !== view.current && !(view.can_apply && row.commit === view.target)
  );
  const jobs = view.jobs ?? [];
  if (!view.history && !rows.length && !jobs.length) return null;
  return (
    <section className="up-library" aria-label="可选版本与操作记录">
      <div className="up-library-head">
        <div className="up-tabs" role="group" aria-label="选择列表">
          <button type="button" aria-pressed={!records} onClick={() => setRecords(false)}>历史版本</button>
          {view.jobs && <button type="button" aria-pressed={records} onClick={() => setRecords(true)}>更新记录</button>}
        </div>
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
                <strong>v{view.version}</strong>
                <code title={row.commit}>{shortSha(row.commit)}</code>
                {previous && <small>{again ? '回退前' : '上一版'}</small>}
              </div>
              <span className="up-build-summary">{row.subject || '本机保留的源码和网页'}</span>
              <span className="up-date">{displayTime(row.activated_at)}</span>
              <button type="button" className="up-action" aria-label={verb + '至 ' + shortSha(row.commit)}
                disabled={disabled || !view.can_rollback} onClick={() => select(row.commit)}>
                <Mark name={again ? 'arrow' : 'undo'} size={15} />{verb}
              </button>
            </li>
          );
        })}
        {!rows.length && <li className="up-empty">还没有其他已核验的本机版本</li>}
      </ul> : <section className="panel up-log" aria-label="更新记录">
        {jobs.map((job, i) => {
          const failed = job.state === 'failed' || job.state === 'interrupted';
          const action = job.action === 'rollback' ? '回退' : job.action === 'check' ? '检查与准备' : '更新';
          const result = job.state === 'interrupted' ? '中断' : failed ? '失败' : '完成';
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
              {job.source_url && <SourceNotice url={job.source_url} local={job.action === 'rollback'} />}
              <p>{job.message || (job.state === 'available' ? '已准备文件，未切换运行版本。' :
                failed ? '请核对当前运行版本。' : '服务和网页已通过核验。')}</p>
            </details>
          );
        })}
        {!jobs.length && <p className="up-empty">暂无更新记录</p>}
      </section>}
    </section>
  );
}
