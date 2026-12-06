import { shortSha, type ResubmitState } from '../../about/source';
import { AlertIcon, RefreshIcon } from '../Icons';

export function SourceResubmitPanel({
  resubmit,
  resubmitTag,
  resubmitRisk,
  resubmitTagMatches,
  checking,
  submitting,
  onStartResubmit,
  onCancelResubmit,
  onSubmitResubmit,
  onResubmitTagChange,
  onResubmitRiskChange,
}: {
  resubmit: ResubmitState;
  resubmitTag: string;
  resubmitRisk: boolean;
  resubmitTagMatches: boolean;
  checking: boolean;
  submitting: boolean;
  onStartResubmit: () => void;
  onCancelResubmit: () => void;
  onSubmitResubmit: () => void;
  onResubmitTagChange: (tag: string) => void;
  onResubmitRiskChange: (risk: boolean) => void;
}) {
  return (
    <div className="update-resubmit" data-testid="update-resubmit-panel">
      <p className="update-confirm__lead">确实没有送达时的人工恢复</p>
      <p className="panel__note">
        只有在宿主机或服务端确认<strong>从未收到</strong>这次请求时才使用这里的流程。
        它会先重新读取更新状态、当前版本与 Release；如果仍然看不到新任务，还会要求你额外确认
        “先前的请求可能已经被接受”的风险。
      </p>
      {resubmit.status === 'idle' ? (
        <div className="panel__actions">
          <button
            type="button"
            className="button button--small"
            data-testid="update-resubmit"
            onClick={onStartResubmit}
            disabled={checking || submitting}
          >
            <RefreshIcon /> 核对状态后重新提交
          </button>
        </div>
      ) : null}
      {resubmit.status === 'checking' ? (
        <p className="panel__note" data-testid="update-resubmit-checking">
          正在刷新更新状态、当前版本与 Release…
        </p>
      ) : null}
      {resubmit.status === 'blocked' || resubmit.status === 'error' ? (
        <div className="banner banner--warn" data-testid="update-resubmit-blocked">
          <AlertIcon />
          <div>
            <strong>{resubmit.message}</strong>
            <div className="panel__actions">
              <button
                type="button"
                className="button button--small"
                onClick={onStartResubmit}
                disabled={submitting}
                data-testid="update-resubmit-retry"
              >
                <RefreshIcon /> 再核对一次
              </button>
            </div>
          </div>
        </div>
      ) : null}
      {resubmit.status === 'confirm' ? (
        <div className="update-confirm" data-testid="update-resubmit-confirm">
          <p className="update-confirm__lead">重新提交前必须确认风险</p>
          <dl className="about-facts">
            <dt>当前</dt>
            <dd>
              <code>{resubmit.version.current}</code>{' '}
              <span className="about-facts__muted">{shortSha(resubmit.version.commit)}</span>
            </dd>
            <dt>目标</dt>
            <dd>
              <code>{resubmit.target.tag}</code>{' '}
              <span className="about-facts__muted">{shortSha(resubmit.target.commit)}</span>
            </dd>
          </dl>
          <ul className="update-risk">
            <li>
              先前的请求<strong>可能已经被服务端接受</strong>；如果它已经送达，这次重新提交可能产生第二个更新任务。
            </li>
            <li>
              只有确认服务端始终没有收到上次请求时才应继续；否则请等待状态恢复或到宿主机核实。
            </li>
            <li>重新提交仍会短暂停机，失败可能需人工处理，系统不会自动回滚。</li>
          </ul>
          <label className="update-risk-ack">
            <input
              type="checkbox"
              data-testid="update-resubmit-risk"
              checked={resubmitRisk}
              onChange={(event) => onResubmitRiskChange(event.target.checked)}
              disabled={submitting}
            />
            <span>我明白先前的请求可能已被接受；我仍要重新提交更新请求。</span>
          </label>
          <label className="field">
            <span className="field__label">
              输入完整标签 <code>{resubmit.target.tag}</code> 以确认
            </span>
            <input
              className="field__input field__mono"
              type="text"
              value={resubmitTag}
              autoComplete="off"
              spellCheck={false}
              placeholder={resubmit.target.tag}
              data-testid="update-resubmit-input"
              aria-label={`输入完整标签 ${resubmit.target.tag} 以确认重新提交`}
              onChange={(event) => onResubmitTagChange(event.target.value)}
              disabled={submitting}
            />
          </label>
          {!resubmitTagMatches && resubmitTag.length > 0 ? (
            <p className="panel__hint" data-testid="update-resubmit-tag-mismatch">
              标签需要完全一致（区分大小写）。
            </p>
          ) : null}
          <div className="panel__actions">
            <button
              type="button"
              className="button button--small"
              onClick={onCancelResubmit}
              disabled={submitting}
            >
              取消
            </button>
            <button
              type="button"
              className="button button--small"
              data-testid="update-resubmit-submit"
              onClick={onSubmitResubmit}
              disabled={!resubmitRisk || !resubmitTagMatches || submitting}
            >
              {submitting ? '提交中…' : '仍然重新提交'}
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
