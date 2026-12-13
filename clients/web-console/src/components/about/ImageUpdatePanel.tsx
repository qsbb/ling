import { useState } from 'react';
import type { ImageDownloadSource, ImageUpdateTargetV2 } from '../../types';
import {
  describeImageCheckedAt,
  describeImageConnection,
  describeImageLastTaskLine,
  describeImageTaskLine,
  expiredRequestAction,
  formatImageCheckTime,
  IMAGE_DOWNLOAD_SOURCES,
  IMAGE_DOWNLOAD_SOURCE_LABELS,
  IMAGE_NOTES_COLLAPSE_LIMIT,
  IMAGE_SUBSTEP_LABELS,
  IMAGE_UPDATE_STAGES,
  imageBackupGateText,
  imageCatalogSourceText,
  imageCatalogStateText,
  imageDownloadSourceLabel,
  imageDownloadSourceSupported,
  imageTaskActivity,
  imageTaskElapsedText,
  imageUpdateFailureText,
  imageUpdateNotesView,
  imageUpdatePrimaryAction,
  imageUpdateProgressState,
  imageUpdateReasonText,
  imageUpdateStageIndex,
  imageUpdateStageLabel,
  imageUpdateTaskStateText,
  imageUpdateVerification,
  imageVerificationResult,
  imageUpdaterStateLabel,
  imageVersionLabel,
  shortDigestRef,
  shortRef,
  type ImageUpdatePanelState,
  type ImageUpdateSubmitError,
} from '../../about/image';
import { shortSha } from '../../about/source';
import { InstallPlan, ReleaseImpact, ReleaseRecord } from './ReleaseSurface';
import { AlertIcon, RefreshIcon } from '../Icons';
import { ImageTaskProgress } from './ImageTaskProgress';

export interface ImageUpdatePanelProps {
  state: ImageUpdatePanelState;
  canWrite: boolean;
  checking: boolean;
  checkNotice: string | null;
  confirming: boolean;
  confirmationTarget?: ImageUpdateTargetV2 | null;
  submitting: boolean;
  submitError: ImageUpdateSubmitError | null;
  downloadSource?: ImageDownloadSource;
  onDownloadSourceChange?: (source: ImageDownloadSource) => void;
  nowMs?: number;
  defaultDetailsOpen?: boolean;
  onCheck: () => void;
  onStartConfirm: () => void;
  onCancelConfirm: () => void;
  onConfirm: () => void;
}

export function ImageUpdatePanel(props: ImageUpdatePanelProps) {
  const { state, canWrite, checking, checkNotice, confirming, submitting, submitError } = props;
  const [detailsOpen, setDetailsOpen] = useState(props.defaultDetailsOpen === true);
  const [taskOpen, setTaskOpen] = useState(false);
  const [notesExpanded, setNotesExpanded] = useState(false);

  const view = state.view;
  const nowMs = props.nowMs ?? Date.now();
  const current = view?.current ?? { version: null, commit: null, digest: null };
  const task = view?.task ?? null;
  let taskStage = imageUpdateStageLabel(task?.stage);
  if (task?.state === 'running' && task.stage_message) taskStage = task.stage_message;
  if (task?.state === 'succeeded' && task.stage === 'verify') taskStage = imageVerificationResult(task, current);
  const progressKnown =
    task !== null &&
    (['succeeded', 'queued', 'pending'].includes(task.state) ||
      (['running', 'failed_not_started', 'needs_manual', 'resolved'].includes(task.state) &&
        imageUpdateStageIndex(task.stage) >= 0));
  const target = view?.target ?? null;
  const newer = view?.newer ?? [];
  const catalog = view?.details?.catalog ?? {};
  const updater = view?.details?.updater ?? {};
  const mirrorStatus = updater.mirror_available ?? null;
  const reportedSources = updater.download_sources;
  const updaterBusyUnconfirmed = updater.online === false && updater.state === 'busy';
  const updaterOnlineLabel =
    updater.online === true ? '在线' : updater.online === false ? '离线' : '未知';
  const backupGate = view?.details?.backup_gate ?? null;

  const activity = imageTaskActivity(view);
  const action = imageUpdatePrimaryAction(view, { canWrite, busy: checking });
  const connection = describeImageConnection(state);
  const taskLine = describeImageTaskLine(view);
  const lastTaskLine = describeImageLastTaskLine(view);
  const notes = imageUpdateNotesView(view);
  const newVersion = imageVersionLabel(notes?.version ?? null);
  const versionLabel = imageVersionLabel(current.version);
  const versionPath =
    activity === 'none' && view?.state === 'available' && versionLabel && newVersion
      ? `${versionLabel} → ${newVersion}`
      : null;
  const notesItems =
    notes === null
      ? []
      : notesExpanded
        ? notes.items
        : notes.items.slice(0, IMAGE_NOTES_COLLAPSE_LIMIT);
  const hiddenNotes = notes === null ? 0 : notes.items.length - notesItems.length;
  const message = typeof view?.message === 'string' ? view.message.trim() : '';
  const conclusion =
    taskLine ?? (view === null ? '正在读取更新状态…' : message || '服务端没有给出结论');

  const requestId = state.submittedRequestId ?? view?.request?.request_id ?? task?.request_id;
  const pending = Boolean(state.submittedRequestId);
  const active = activity !== 'none';
  const verify = !pending && task && (task.state === 'succeeded' || task.stage === 'verify' || task.state === 'needs_manual')
    ? imageUpdateVerification(task, current) : [];
  const onPrimary = () => {
    switch (action.kind) {
      case 'progress':
        setTaskOpen((open) => !open);
        return;
      case 'details':
        setDetailsOpen((open) => !open);
        return;
      case 'update':
        props.onStartConfirm();
        return;
      default:
        props.onCheck();
    }
  };

  return (
    <>
    <section className="panel update-card release-main" aria-label="更新" data-testid="image-update-panel">
      <div className="release-hero" data-warning={connection !== null || view?.state === 'unknown' || view?.state === 'newer_unavailable'}>
        <span className="release-icon"><RefreshIcon size={28} /></span>
        <div className="release-message">
          <h2 className="update-card__conclusion" role="status" data-testid="image-update-conclusion">
            {connection ? '等待重新连接' : versionPath ? '可更新至 ' + newVersion : conclusion}
          </h2>
          {connection && active ? <p>上次记录 · {conclusion}</p> : null}
          {versionPath && notes?.summary ? <p>{notes.summary}</p> : null}
          <p className="update-card__checked">
            <span data-testid="image-update-current">
              {versionPath ?? (versionLabel === null ? '当前版本未知' : `当前 ${versionLabel}`)}
            </span>
            {!active && <> · <span data-testid="image-update-checked">{describeImageCheckedAt(view?.checked_at ?? null, nowMs)}</span></>}
          </p>
        </div>
        <div className="update-card__actions">
          <button
            type="button"
            className="button button--primary update-card__primary"
            data-testid="image-update-primary"
            data-action={action.kind}
            aria-expanded={
              action.kind === 'progress'
                ? taskOpen
                : action.kind === 'details'
                  ? detailsOpen
                  : undefined
            }
            onClick={onPrimary}
            disabled={action.disabled || submitting || (action.kind === 'update' && (pending || connection !== null))}
          >
            {action.kind === 'progress' && taskOpen ? '收起进度详情' : action.label}
          </button>
          {action.kind === 'update' && (
            <button type="button" className="ghost-button" data-testid="image-update-recheck"
              onClick={props.onCheck} disabled={checking || submitting}>检查更新</button>
          )}
        </div>
      </div>
      {canWrite && view && <ReleaseImpact online={updater.online} />}
      <div className="release-more">
        {canWrite || activity !== 'none' ? (
          <button
            type="button"
            className="ghost-button"
            data-testid="image-update-details-toggle"
            aria-expanded={detailsOpen}
            onClick={() => setDetailsOpen((open) => !open)}
          >
            更新详情与诊断 {detailsOpen ? '▴' : '▾'}
          </button>
        ) : null}
      </div>
      {connection !== null ? (
        <div
          className="update-card__notice update-card__notice--warn"
          data-testid="image-update-reconnect"
        >
          <strong>{connection.title}</strong>
          <span>{connection.detail}</span>
        </div>
      ) : null}

      {checkNotice !== null ? (
        <p
          className="update-card__notice update-card__notice--warn"
          data-testid="image-update-check-notice"
        >
          {checkNotice}
        </p>
      ) : null}

      {notes !== null && activity === 'none' ? (
        <details className="update-notes" data-testid="image-update-notes">
          <summary className="update-notes__title">更新说明</summary>
          {notes.summary === null ? null : (
            <p className="update-notes__summary" data-testid="image-update-notes-summary">
              {notes.summary}
            </p>
          )}
          {notes.items.length === 0 && notes.summary === null ? (
            <p className="update-notes__empty" data-testid="image-update-notes-empty">
              {notes.url === null ? '这一版没有提供更新说明' : '此处暂无更新摘要。'}
            </p>
          ) : notes.items.length > 0 ? (
            <ul className="update-notes__list" data-testid="image-update-notes-items">
              {notesItems.map((item, index) => (
                <li key={`${index}-${item}`}>{item}</li>
              ))}
            </ul>
          ) : null}
          {hiddenNotes > 0 ? (
            <button
              type="button"
              className="ghost-button update-notes__more"
              data-testid="image-update-notes-more"
              onClick={() => setNotesExpanded(true)}
            >
              展开其余 {hiddenNotes} 条
            </button>
          ) : null}
          {notes.url === null ? null : (
            <a
              className="update-notes__link"
              data-testid="image-update-notes-url"
              href={notes.url}
              target="_blank"
              rel="noreferrer noopener"
            >
              完整更新日志
            </a>
          )}
        </details>
      ) : null}

      {task !== null && (activity === 'running' || (taskOpen && !active)) ? (
        <>
          {task.progress && IMAGE_SUBSTEP_LABELS[task.progress.step] ? (
            <ImageTaskProgress
              progress={task.progress}
              updater={updater}
              task={task}
              nowMs={nowMs}
              reconnecting={connection !== null}
            />
          ) : activity === 'running' && task.stage === 'prepare' ? (
            <p className="update-progress__note">镜像下载阶段暂不提供百分比。</p>
          ) : null}
        </>
      ) : null}

      {taskOpen && activity === 'queued' ? (
        <div className="update-task" data-testid="image-update-task-detail">
          <h3 className="update-details__title">任务进度</h3>
          <p>更新请求已提交，正在等待更新器开始。</p>
          <dl className="about-facts">
            <dt>下载方式</dt>
            <dd data-testid="image-update-task-source">
              {imageDownloadSourceLabel(
                view?.request != null
                  ? view.request.download_source
                  : task?.state === 'queued' || task?.state === 'pending'
                    ? task.download_source
                    : null,
              )}
            </dd>
          </dl>
        </div>
      ) : null}

      {taskOpen && task !== null && activity !== 'queued' ? (
        <div className="update-task" data-testid="image-update-task-detail">
          <h3 className="update-details__title">任务进度</h3>
          <p className="update-progress__elapsed" data-testid="image-update-elapsed">
            {imageTaskElapsedText(task.started_at, task.finished_at, task.state, nowMs) ??
              '耗时未知'}
          </p>
          {progressKnown ? (
            <ol className="update-progress" data-testid="image-update-progress">
              {IMAGE_UPDATE_STAGES.map((stage, index) => {
                const progressState = imageUpdateProgressState(task.state, task.stage, index);
                const progressLabel = {
                  done: '已完成',
                  current: '进行中',
                  stopped: '未完成',
                  pending: '待开始',
                }[progressState];
                return (
                  <li
                    className={`update-progress__step update-progress__step--${progressState}`}
                    data-progress-state={progressState}
                    key={stage}
                  >
                    <span className="update-progress__marker" aria-hidden="true" />
                    <span>{imageUpdateStageLabel(stage)}</span>
                    <span className="update-progress__state">{progressLabel}</span>
                  </li>
                );
              })}
            </ol>
          ) : (
            <p className="update-progress__note">阶段信息未知，无法显示具体进度。</p>
          )}
          <dl className="about-facts about-facts--tight">
            <dt>任务状态</dt>
            <dd>
              {task.state_message ?? imageUpdateTaskStateText(task.state)}
              {task.state ? <span className="about-facts__muted">（{task.state}）</span> : null}
            </dd>
            <dt>阶段</dt>
            <dd>{taskStage}</dd>
            <dt>下载方式</dt>
            <dd data-testid="image-update-task-source">
              {imageDownloadSourceLabel(task.download_source)}
            </dd>
            <dt>目标版本</dt>
            <dd>
              {imageVersionLabel(task.version) ?? (
                <span className="about-facts__muted">目标版本未记录</span>
              )}
            </dd>
            <dt>失败码</dt>
            <dd>
              {task.failed_code === null ? (
                <span className="about-facts__muted">没有失败码</span>
              ) : (
                <>
                  <code>{task.failed_code}</code>{' '}
                  {task.failure?.message ?? imageUpdateFailureText(task.failed_code)}
                </>
              )}
            </dd>
            {expiredRequestAction(task) !== null ? (
              <>
                <dt>下一步</dt>
                <dd data-testid="image-update-expired-action">
                  {(task.next_actions ?? []).length > 0
                    ? task.next_actions!.join('；')
                    : '回网页重新检查并确认更新'}
                  <button
                    type="button"
                    className="btn btn--primary update-card__expired-action"
                    disabled={props.checking === true}
                    onClick={() => props.onCheck()}
                  >
                    {props.checking === true ? '正在检查…' : '重新检查'}
                  </button>
                </dd>
              </>
            ) : null}
          </dl>
        </div>
      ) : null}

      {detailsOpen ? (
        <div className="update-details" data-testid="image-update-details">
          <h3 className="update-details__title">详情/诊断</h3>
          <dl className="about-facts about-facts--tight">
            <dt>当前版本</dt>
            <dd data-testid="image-update-detail-version">
              {current.version === null ? (
                <span className="about-facts__muted">未知</span>
              ) : (
                <code>{current.version}</code>
              )}
            </dd>
            <dt>当前 commit</dt>
            <dd data-testid="image-update-detail-commit">
              <code>{shortRef(current.commit)}</code>
            </dd>
            <dt>当前 digest</dt>
            <dd data-testid="image-update-detail-digest">
              <code title={current.digest ?? undefined}>{shortDigestRef(current.digest)}</code>
            </dd>
            <dt>目录来源</dt>
            <dd data-testid="image-update-detail-catalog-source">
              {imageCatalogSourceText(catalog.source)}
            </dd>
            <dt>目录检查时间</dt>
            <dd data-testid="image-update-detail-catalog-time">
              {formatImageCheckTime(catalog.checked_at) ?? '未知'}
            </dd>
            <dt>目录状态</dt>
            <dd data-testid="image-update-detail-catalog-state">
              {imageCatalogStateText(catalog.state)}
              {catalog.state_message ? (
                <span className="about-facts__muted">：{catalog.state_message}</span>
              ) : null}
            </dd>
            <dt>目录原因</dt>
            <dd data-testid="image-update-detail-catalog-reason">
              {catalog.reason ? (
                <>
                  <code>{catalog.reason}</code>{' '}
                  {catalog.reason_message ?? imageUpdateReasonText(catalog.reason)}
                </>
              ) : (
                <span className="about-facts__muted">没有原因码</span>
              )}
            </dd>
            <dt>更新器</dt>
            <dd data-testid="image-update-detail-updater">
              {updaterBusyUnconfirmed ? '在线状态未确认' : updaterOnlineLabel}
              {`（${updaterBusyUnconfirmed ? '最后记录：' : ''}${imageUpdaterStateLabel(updater.state ?? null)}）`}
              {updater.protocol === null || updater.protocol === undefined ? null : (
                <span className="about-facts__muted"> · 协议 v{updater.protocol}</span>
              )}
            </dd>
            <dt>历史备份</dt>
            <dd data-testid="image-update-detail-backup">
              {imageBackupGateText(backupGate)}
              {backupGate?.reason ? (
                <>
                  {' '}
                  <code>{backupGate.reason}</code>{' '}
                  {backupGate.reason_message ?? imageUpdateReasonText(backupGate.reason)}
                </>
              ) : null}
              <span className="about-facts__muted">
                {' '}
                · 检查于 {formatImageCheckTime(backupGate?.checked_at) ?? '未知'}
              </span>
            </dd>
            <dt>新版列表</dt>
            <dd data-testid="image-update-detail-newer">
              {newer.length === 0 ? (
                <span className="about-facts__muted">目录里没有更高的版本</span>
              ) : (
                <ul className="update-details__list">
                  {newer.map((entry) => (
                    <li
                      className="update-details__item"
                      key={`${entry.version}:${entry.commit ?? 'unknown'}`}
                    >
                      <code>{entry.version}</code>{' '}
                      {entry.commit ? (
                        <span className="about-facts__muted">（{shortSha(entry.commit)}）</span>
                      ) : null}
                      {entry.compatible ? (
                        <span className="about-facts__muted">可直接安装</span>
                      ) : entry.incompatible_reason === null ? (
                        <span className="about-facts__muted">原因未提供</span>
                      ) : (
                        <>
                          <code>{entry.incompatible_reason}</code>{' '}
                          <span className="about-facts__muted">
                            {entry.incompatible_reason_message ??
                              imageUpdateReasonText(entry.incompatible_reason)}
                          </span>
                        </>
                      )}
                      {entry.has_migration === null || entry.has_migration === undefined ? (
                        <>
                          {' '}
                          <span className="about-facts__muted">迁移由迁移器判断</span>
                        </>
                      ) : null}
                    </li>
                  ))}
                </ul>
              )}
            </dd>
            <dt>推荐目标</dt>
            <dd data-testid="image-update-detail-target">
              {target === null ? (
                <span className="about-facts__muted">没有可提交的目标</span>
              ) : (
                <>
                  <code>{imageVersionLabel(target.version) ?? target.version}</code>{' '}
                  <code title={target.digest}>{shortDigestRef(target.digest)}</code>
                  {target.commit ? (
                    <span className="about-facts__muted">提交 {shortRef(target.commit)}</span>
                  ) : null}
                </>
              )}
            </dd>
            <dt>当前请求 ID</dt>
            <dd data-testid="image-update-detail-request-id">
              {task?.request_id ? (
                <code>{task.request_id}</code>
              ) : view?.request?.request_id ? (
                <code>{view.request.request_id}</code>
              ) : (
                <span className="about-facts__muted">没有进行中的请求</span>
              )}
            </dd>
            <dt>最近任务</dt>
            <dd data-testid="image-update-detail-task">
              {task === null ? (
                <span className="about-facts__muted">没有任务记录</span>
              ) : (
                <>
                  {task.state_message ?? imageUpdateTaskStateText(task.state)}
                  {task.state ? <span className="about-facts__muted">（{task.state}）</span> : null}
                  {` · 阶段 ${taskStage}`}
                  {` · 下载方式 ${imageDownloadSourceLabel(task.download_source)}`}
                  {task.failed_code === null ? null : (
                    <>
                      {' · '}
                      <code>{task.failed_code}</code>{' '}
                      {task.failure?.message ?? imageUpdateFailureText(task.failed_code)}
                    </>
                  )}
                </>
              )}
            </dd>
            {task === null ? null : (
              <>
                <dt>三项核验</dt>
                <dd data-testid="image-update-detail-verification">
                  <ul className="update-details__list">
                    {imageUpdateVerification(task, current).map((check) => (
                      <li className="update-details__item" key={check.id}>
                        {check.label}：
                        <code title={check.expected ?? undefined}>{shortRef(check.expected)}</code>{' '}
                        对照 <code title={check.actual ?? undefined}>{shortRef(check.actual)}</code>{' '}
                        <span className="about-facts__muted">
                          {check.ok === null ? '缺失，无法确认' : check.ok ? '一致' : '不一致'}
                        </span>
                      </li>
                    ))}
                  </ul>
                </dd>
              </>
            )}
          </dl>
        </div>
      ) : null}

      {submitError !== null ? (
        <div className="banner banner--error" data-testid="image-update-submit-error">
          <AlertIcon />
          <div>
            <strong>{submitError.reason}</strong>
            {submitError.hint !== '' ? <div className="banner__detail">{submitError.hint}</div> : null}
          </div>
        </div>
      ) : null}

      {confirming && activity === 'none' ? (
        <InstallPlan submitting={submitting} onClose={props.onCancelConfirm}>
        <div className="update-confirm" data-testid="image-update-confirm">
          <p className="update-confirm__lead">
            确认更新到{' '}
            {imageVersionLabel((props.confirmationTarget ?? target)?.version ?? null) ?? '目标版本'}
          </p>
          <p>更新前会自动备份，服务将短暂停用。更新失败时，满足安全条件才会自动恢复旧版本，否则需要人工处理。</p>
          <p>如需迁移，将在切换服务前更新数据库结构。恢复旧程序不会回滚数据库。</p>
          <details className="update-download-options">
            <summary>下载方式：{imageDownloadSourceLabel(props.downloadSource ?? 'direct')}</summary>
            <fieldset className="update-download-source" aria-label="下载方式">
              {IMAGE_DOWNLOAD_SOURCES.map((source) => (
                <label key={source}>
                  <input
                    type="radio"
                    name="image-download-source"
                    value={source}
                    checked={(props.downloadSource ?? 'direct') === source}
                    onChange={() => props.onDownloadSourceChange?.(source)}
                    disabled={submitting || !imageDownloadSourceSupported(updater, source)}
                  />
                  {IMAGE_DOWNLOAD_SOURCE_LABELS[source]}
                </label>
              ))}
              <p>线路连通性尚未检测。加速线路先预取镜像层，仍需连接 GHCR 确认版本和镜像身份。</p>
              {updater.online !== true ? (
                <p>更新器当前离线，无法确认线路能力。</p>
              ) : !Array.isArray(reportedSources) ? (
                <p>当前更新器未声明内置线路能力。</p>
              ) : null}
              {updater.online === true && mirrorStatus === false ? (
                <p>自定义仓库未配置或配置格式有误。</p>
              ) : updater.online === true && mirrorStatus === null ? (
                <p>更新器未报告自定义仓库配置状态。</p>
              ) : null}
            </fieldset>
          </details>
          <div className="panel__actions">
            <button
              type="button"
              className="button button--small"
              data-testid="image-confirm-cancel"
              onClick={props.onCancelConfirm}
              disabled={submitting}
            >
              取消
            </button>
            <button
              type="button"
              className="button button--small"
              data-testid="image-update-submit"
              onClick={props.onConfirm}
              disabled={
                submitting || connection !== null ||
                !canWrite ||
                view?.state !== 'available' ||
                target === null ||
                !imageDownloadSourceSupported(updater, props.downloadSource ?? 'direct')
              }
            >
              {submitting ? '提交中…' : '确认更新并重启'}
            </button>
          </div>
        </div>
        </InstallPlan>
      ) : null}
    </section>
    {view && (
      <ReleaseRecord id={requestId} owner={canWrite}>
        {pending ? <p role="status">已提交，正在等待更新器报告此任务。</p> : active ? <p>{taskLine}</p> : (
          <>
      {lastTaskLine !== null ? (
        <p className="update-card__last-task" data-testid="image-update-last-task">
          {lastTaskLine}
        </p>
      ) : null}
        {task !== null && activity === 'none' ? (
          <button
            type="button"
            className="ghost-button"
            data-testid="image-update-last-progress"
            aria-expanded={taskOpen}
            onClick={() => setTaskOpen((open) => !open)}
          >
            {taskOpen ? '收起上次进度' : '查看上次进度'}
          </button>
        ) : null}
            {task === null && !requestId && <p>当前没有可显示的更新记录。</p>}
          </>
        )}
        {activity !== 'queued' && verify.length > 0 && (
          <ul aria-label="版本核验" className="release-verification">
            {verify.map((check, index) => (
              <li key={check.id}>
                {['容器镜像摘要', '应用构建提交', '数据库迁移版本'][index]}
                <strong data-ok={check.ok === true}>
                  {check.ok === true ? '已核对' : check.ok === false ? '与目标不符' : '待核验'}
                </strong>
              </li>
            ))}
          </ul>
        )}
      </ReleaseRecord>
    )}
    </>
  );
}
