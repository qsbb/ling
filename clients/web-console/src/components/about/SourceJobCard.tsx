import type { UpdateJob } from '../../types';
import {
  describeBackupWarnings,
  stageProgress,
  type JobView,
} from '../../about/source';
import { AlertIcon, RefreshIcon } from '../Icons';

export function SourceJobCard({
  job,
  jobView,
  onRetryVerify,
}: {
  job: UpdateJob;
  jobView: JobView;
  onRetryVerify: () => void;
}) {
  const backupWarning = describeBackupWarnings(job);
  return (
    <div
      className={`update-job update-job--${jobView.kind}`}
      data-testid="update-job"
      data-job-state={job.state}
      data-request-id={job.request_id}
    >
      <div className="update-job__head">
        <strong>{jobView.title}</strong>
        <code>{job.target_tag}</code>
      </div>
      {backupWarning ? (
        <div
          className="banner banner--warn update-backup-warnings"
          role="status"
          data-testid="backup-warnings"
        >
          <AlertIcon />
          <div>
            <strong data-testid="backup-warnings-title">{backupWarning.title}</strong>
            <div className="banner__detail" data-testid="backup-warnings-detail">
              {backupWarning.detail}
            </div>
            <ul className="banner__list">
              {backupWarning.items.map((note, index) => (
                <li key={`${index}-${note}`}>{note}</li>
              ))}
            </ul>
          </div>
        </div>
      ) : null}
      {job.state === 'queued' || job.state === 'running' ? (
        <div
          className="update-progress--bar"
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={stageProgress(job.stage)}
        >
          <span style={{ width: `${stageProgress(job.stage)}%` }} />
        </div>
      ) : null}
      <p className="update-job__detail">{jobView.detail}</p>
      {job.message ? <p className="update-job__detail">{job.message}</p> : null}
      {job.error_code ? (
        <p className="update-job__detail">
          错误码 <code>{job.error_code}</code>
        </p>
      ) : null}
      {jobView.kind === 'succeeded' ? (
        <div className="panel__actions">
          <button
            type="button"
            className="button button--small"
            data-testid="update-reload"
            onClick={() => window.location.reload()}
          >
            <RefreshIcon /> 重新加载页面
          </button>
        </div>
      ) : null}
      {jobView.kind === 'verifying' || jobView.kind === 'unverifiable' ? (
        <div className="panel__actions">
          <button
            type="button"
            className="button button--small"
            data-testid="update-reverify"
            onClick={onRetryVerify}
          >
            <RefreshIcon /> 重新验证
          </button>
        </div>
      ) : null}
    </div>
  );
}
