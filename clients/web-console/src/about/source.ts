/** Pure state, formatting, and gate logic for source-mode updates. */
import { ApiError } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { ReleaseCheck, UpdateJob, UpdateRequest, UpdateStatus, VersionInfo } from '../types';

export const POLL_INTERVAL_MS = 3000;
export const RECOVERY_DELAYS_MS = [1500, 2500, 4000, 8000];
export const MAX_VERIFY_POLLS = 20;
export const SUBMIT_RECOVERY_ATTEMPTS = 12;

export type CheckState =
  | { status: 'idle' }
  | { status: 'checking' }
  | { status: 'done'; result: ReleaseCheck; stale?: boolean }
  | { status: 'error'; error: ExplainedError };

export type Connection = 'ok' | 'waiting';

export type PollMode = 'job' | 'recover';

export type StatusResult =
  | { kind: 'ok'; status: UpdateStatus }
  | { kind: 'waiting' }
  | { kind: 'stale' }
  | { kind: 'fatal' }
  | { kind: 'aborted' };

export type VersionResult = 'ok' | 'waiting' | 'error' | 'stale' | 'aborted';

export interface PendingSubmission {
  startedAt: string;
  baselineRequestId: string | null;
  attempts: number;
  targetTag: string;
  targetCommit: string;
}

export type ResubmitState =
  | { status: 'idle' }
  | { status: 'checking' }
  | { status: 'confirm'; release: ReleaseCheck; target: InstallTarget; version: VersionInfo }
  | { status: 'blocked'; message: string }
  | { status: 'error'; message: string };

export interface ReleasePresentation {
  tone: 'ok' | 'info' | 'warn';
  title: string;
  detail: string;
}

export interface InstallTarget {
  releaseId: number;
  tag: string;
  commit: string;
}

export type JobViewKind =
  | 'progress'
  | 'waiting'
  | 'succeeded'
  | 'verifying'
  | 'unverifiable'
  | 'failed'
  | 'manual';

export interface JobView {
  kind: JobViewKind;
  title: string;
  detail: string;
}

export interface UpdateErrorInfo {
  reason: string;
  hint: string;
  needsRecheck: boolean;
  connectionLost: boolean;
}

const GATE_REASON_TEXT: Record<string, string> = {
  manual_required: '更新执行器要求人工核验：需在宿主机处理（adopt-current）后才会解除',
  protocol_unsupported: '更新协议不兼容：API 与执行器需要同批升级，重试不会生效',
};

const REASON_TEXT: Record<string, string> = {
  disabled: '更新通道未启用',
  not_owner: '只有所有者可以发起更新',
  executor_offline: '更新执行器不在线',
  channel_unavailable: '更新通道不可用',
  installed_commit_unknown: '当前构建提交未知，无法校验更新结果',
  version_drift: '运行版本与安装记录不一致',
  update_in_progress: '已有更新正在进行',
  ...GATE_REASON_TEXT,
  release_unverifiable: '无法校验该 Release 的目标提交',
  not_newer: '该 Release 不比当前版本更新',
};

const STAGE_TEXT: Record<string, string> = {
  queued: '排队',
  preflight: '预检',
  backup: '备份',
  fetch: '拉取',
  verify_source: '校验源码',
  build: '构建',
  deploy: '部署',
  verify: '验证',
  complete: '完成',
};

const STAGE_ORDER = [
  'queued',
  'preflight',
  'backup',
  'fetch',
  'verify_source',
  'build',
  'deploy',
  'verify',
  'complete',
];

const UPDATE_DETAIL_TEXT: Record<string, string> = {
  release_changed: 'Release 在你确认之后发生了变化',
  installed_version_changed: '当前运行的版本在确认之后发生了变化',
  update_in_progress: '已有更新正在进行',
  disabled: '更新通道未启用',
  executor_offline: '更新执行器不在线',
  not_owner: '只有所有者可以发起更新',
  version_drift: '运行版本与安装记录不一致',
  installed_commit_unknown: '当前构建提交未知',
  channel_unavailable: '更新通道不可用',
  release_unverifiable: '无法校验该 Release 的目标提交',
  not_newer: '该 Release 不比当前版本更新',
  invalid_request_body: '确认信息不完整或已失效',
  invalid_request: '确认信息不完整或已失效',
  ...GATE_REASON_TEXT,
};

export const MANUAL_BLOCK_TEXT = '上一次更新需要人工处理，完成后才能再次安装';

export function describeUpdateReason(reason: string | null | undefined): string {
  if (!reason) return '更新通道未启用';
  return REASON_TEXT[reason] ?? `当前不可更新（${reason}）`;
}

export function describeStage(stage: string): string {
  return STAGE_TEXT[stage] ?? stage;
}

export function stageProgress(stage: string): number {
  const index = STAGE_ORDER.indexOf(stage);
  if (index < 0) return 0;
  return Math.round(((index + 1) / STAGE_ORDER.length) * 100);
}

export function sameCommit(
  left: string | null | undefined,
  right: string | null | undefined,
): boolean {
  if (!left || !right) return false;
  return left.trim().toLowerCase() === right.trim().toLowerCase();
}

export function isJobRunning(job: UpdateJob | null | undefined): boolean {
  return job?.state === 'queued' || job?.state === 'running';
}

export function jobBlocksNewUpdate(job: UpdateJob | null | undefined): boolean {
  if (!job) return false;
  return isJobRunning(job) || job.state === 'needs_manual';
}

export function isSubmittedJob(
  candidate: UpdateJob | null | undefined,
  baselineRequestId: string | null,
  target?: { tag: string; commit: string } | null,
): boolean {
  if (!candidate) return false;
  if (candidate.request_id === baselineRequestId) return false;
  if (target) {
    if (candidate.target_tag !== target.tag) return false;
    if (!sameCommit(candidate.target_commit, target.commit)) return false;
  }
  return true;
}

export function terminalJobIdentity(job: UpdateJob | null | undefined): string | null {
  if (!job) return null;
  if (job.state !== 'succeeded' && job.state !== 'failed' && job.state !== 'needs_manual') {
    return null;
  }
  return `${job.request_id}:${job.state}`;
}

export function describeStatusNote(
  status: UpdateStatus | null,
  job: UpdateJob | null,
): string | null {
  if (!status || !status.enabled || !status.reason) return null;
  const activeJob = jobBlocksNewUpdate(status.current_job)
    ? status.current_job
    : jobBlocksNewUpdate(job)
      ? job
      : null;
  if (activeJob) {
    return activeJob.state === 'needs_manual'
      ? MANUAL_BLOCK_TEXT
      : describeUpdateReason('update_in_progress');
  }
  if (status.reason === 'update_in_progress') {
    return '服务端上次报告有更新进行中，但当前没有可核实的任务；安装门禁按最新任务状态判断。';
  }
  return describeUpdateReason(status.reason);
}

export function pollDelayMs(failures: number, mode: PollMode): number {
  if (mode === 'job') return POLL_INTERVAL_MS;
  const index = Math.min(Math.max(failures, 0), RECOVERY_DELAYS_MS.length - 1);
  return RECOVERY_DELAYS_MS[index] ?? 8000;
}

const MAX_BACKUP_WARNINGS = 8;

export function backupWarnings(job: UpdateJob | null | undefined): string[] {
  const raw: unknown = job?.backup_warnings;
  if (!Array.isArray(raw)) return [];
  const notes: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const text = item.trim();
    if (!text) continue;
    notes.push(text);
    if (notes.length >= MAX_BACKUP_WARNINGS) break;
  }
  return notes;
}

export interface BackupWarningNote {
  title: string;
  detail: string;
  items: string[];
}

export function describeBackupWarnings(
  job: UpdateJob | null | undefined,
): BackupWarningNote | null {
  const items = backupWarnings(job);
  if (items.length === 0) return null;
  const succeeded = job?.state === 'succeeded';
  return {
    title: succeeded ? '升级成功，但备份不完整，需要人工核对' : '备份不完整，需要人工核对',
    detail:
      '数据库与环境文件的备份完整，但媒体归档可能漏文件（备份时有文件正在上传）；' +
      '恢复时需人工核对，详见宿主备份目录里的 verify-warnings.txt。',
    items,
  };
}

export function installTarget(result: ReleaseCheck | null): InstallTarget | null {
  if (!result || result.status !== 'ok' || result.update_eligible !== true) return null;
  const releaseId = result.release_id;
  if (typeof releaseId !== 'number' || !Number.isInteger(releaseId) || releaseId <= 0) return null;
  const tag = typeof result.latest === 'string' ? result.latest.trim() : '';
  const commit = typeof result.target_commit === 'string' ? result.target_commit.trim() : '';
  if (!tag || !commit) return null;
  return { releaseId, tag, commit };
}

export interface InstallBlockerInput {
  target: InstallTarget | null;
  version: VersionInfo | null;
  status: UpdateStatus | null;
  job: UpdateJob | null;
  recheckRequired: boolean;
  connection: Connection;
}

export function installBlocker({
  target,
  version,
  status,
  job,
  recheckRequired,
  connection,
}: InstallBlockerInput): string | null {
  if (connection === 'waiting') return '正在等待服务恢复';
  if (recheckRequired) return 'Release 结果已过期，请重新检查';
  if (!status) return '正在读取更新状态';
  if (!status.enabled) return describeUpdateReason(status.reason ?? 'disabled');
  const serverJob = status.current_job;
  const blockingJob = jobBlocksNewUpdate(serverJob)
    ? serverJob
    : jobBlocksNewUpdate(job)
      ? job
      : null;
  if (blockingJob) {
    return blockingJob.state === 'needs_manual'
      ? MANUAL_BLOCK_TEXT
      : describeUpdateReason('update_in_progress');
  }
  if (status.reason && status.reason !== 'update_in_progress') {
    return describeUpdateReason(status.reason);
  }
  if (!status.executor?.online) return describeUpdateReason('executor_offline');
  if (!target) return '还没有可安装的目标';
  if (!version) return '尚未读取当前版本';
  if (!version.current) return '当前版本未知';
  if (!version.commit) return describeUpdateReason('installed_commit_unknown');
  return null;
}

export function buildUpdateRequest(
  result: ReleaseCheck | null,
  version: VersionInfo | null,
  confirmTag: string,
): UpdateRequest | null {
  const target = installTarget(result);
  const currentVersion = version?.current?.trim() ?? '';
  const currentCommit = version?.commit?.trim() ?? '';
  if (!target || !currentVersion || !currentCommit) return null;
  return {
    confirm_tag: confirmTag.trim(),
    expected: {
      release_id: target.releaseId,
      tag: target.tag,
      commit: target.commit,
      current_version: currentVersion,
      current_commit: currentCommit,
    },
  };
}

export function explainUpdateError(error: unknown): UpdateErrorInfo {
  if (error instanceof ApiError && (error.status === 0 || error.code === 'network_error')) {
    return {
      reason: '与服务端的连接已断开',
      hint: '请求可能已经送达；页面会继续查询更新状态，不要重复提交。',
      needsRecheck: false,
      connectionLost: true,
    };
  }
  const base = explainError(error);
  const detail = error instanceof ApiError ? error.detail : null;
  const code = error instanceof ApiError ? error.code : '';
  const status = error instanceof ApiError ? error.status : 0;
  const detailText = detail ? UPDATE_DETAIL_TEXT[detail] : undefined;
  // 更新通道的 503 复用 `provider_unavailable` 错误码，必须按门禁文案显示。
  if (status === 503 && code === 'provider_unavailable') {
    return {
      reason: detailText ?? '当前不满足更新条件',
      hint: '更新门禁在提交前发生了变化：先刷新更新状态确认当前原因，按提示处理后再重新检查；不要重复提交。',
      needsRecheck: false,
      connectionLost: false,
    };
  }
  const reason = detailText ?? base.reason;
  const needsRecheck =
    detail === 'release_changed' || detail === 'installed_version_changed' || status === 409;
  if (needsRecheck) {
    return {
      reason,
      hint: '重新检查 Release 与当前版本，确认目标没有变化后再决定是否安装；不要直接重发。',
      needsRecheck: true,
      connectionLost: false,
    };
  }
  return { reason, hint: base.hint, needsRecheck: false, connectionLost: false };
}

export function describeRelease(result: ReleaseCheck): ReleasePresentation {
  if (result.status === 'no_release') {
    return {
      tone: 'info',
      title: '当前没有 Release',
      detail: '仓库还没有发布 Release，因此没有可安装的目标；这不影响当前运行的版本。',
    };
  }
  if (result.status === 'unavailable') {
    return {
      tone: 'warn',
      title: '暂时无法检查 Release',
      detail: 'GitHub 暂时不可达、请求超时或返回了无法识别的响应；不影响当前运行。',
    };
  }
  if (result.is_newer === true) {
    const installable = installTarget(result) !== null;
    return {
      tone: 'ok',
      title: '有新版本可用',
      detail: installable
        ? `最新发布是 ${result.latest ?? '未知版本'}，当前运行 ${result.current}；可以在下方确认安装。`
        : `最新发布是 ${result.latest ?? '未知版本'}，当前运行 ${result.current}；这里没有完整的目标信息，升级请走部署流程。`,
    };
  }
  if (result.is_newer === false) {
    return {
      tone: 'ok',
      title: '已是最新',
      detail: `最新发布 ${result.latest ?? '未知版本'} 不高于当前运行 ${result.current}。`,
    };
  }
  return {
    tone: 'warn',
    title: '发现发布，但版本号无法比较',
    detail: `最新标签是 ${result.latest ?? '未知版本'}，它或当前版本不是可识别的 semver。`,
  };
}

export function describeJob(
  job: UpdateJob,
  currentCommit: string | null,
  connection: Connection,
): JobView {
  if (job.state === 'queued' || job.state === 'running') {
    if (connection === 'waiting') {
      return {
        kind: 'waiting',
        title: '与服务端的连接已断开，正在等待恢复',
        detail: '这不等于更新完成或失败；恢复后继续查询当前任务，不会重复提交。',
      };
    }
    return {
      kind: 'progress',
      title: job.state === 'queued' ? '更新已排队' : '正在更新',
      detail: `阶段：${describeStage(job.stage)}（${job.stage}），目标 ${job.target_tag}。安装期间服务会短暂停机。`,
    };
  }
  if (job.state === 'succeeded') {
    if (sameCommit(currentCommit, job.target_commit)) {
      return {
        kind: 'succeeded',
        title: '更新完成',
        detail: `当前进程已报告目标提交 ${shortSha(job.target_commit)}。重新加载页面即可使用新版本。`,
      };
    }
    if (!currentCommit) {
      return {
        kind: 'unverifiable',
        title: '更新已执行，但无法校验结果',
        detail:
          '当前进程没有报告构建提交（LING_COMMIT 未注入），无法确认已加载目标提交；请查看宿主日志确认。',
      };
    }
    return {
      kind: 'verifying',
      title: '更新已执行，等待新版本生效',
      detail: `服务端仍报告提交 ${shortSha(currentCommit)}，目标是 ${shortSha(job.target_commit)}。确认宿主服务已重启后重新验证；页面不会自动刷新。`,
    };
  }
  if (job.state === 'failed') {
    return {
      kind: 'failed',
      title: '更新失败',
      detail: `在「${describeStage(job.stage)}」阶段停止。更新没有完成，服务可能仍在旧版本；请查看宿主更新日志后再决定下一步，系统不会自动回滚。`,
    };
  }
  return {
    kind: 'manual',
    title: '需要人工处理',
    detail:
      '更新没有走到可自动继续的状态。请在宿主机查看更新日志与服务状态并手动处理；让执行器 adopt-current 之后这里才会刷新。系统不会自动回滚，数据库也不会自动恢复，本页没有忽略或取消接口。',
  };
}

export function shortSha(value: string | null): string {
  if (!value) return '未知';
  return value.length > 7 ? value.slice(0, 7) : value;
}

export function shortDigest(value: string): string {
  return value.length > 16 ? `${value.slice(0, 16)}…` : value;
}

export function formatPublished(value: string | null): string | null {
  if (!value) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString('zh-CN');
}

export function isAbortError(error: unknown): boolean {
  return (
    (error instanceof DOMException && error.name === 'AbortError') ||
    (error instanceof Error && error.name === 'AbortError')
  );
}

export function withAbort<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(new DOMException('aborted', 'AbortError'));
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(new DOMException('aborted', 'AbortError'));
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener('abort', onAbort);
        reject(error);
      },
    );
  });
}

export function isTerminalJob(job: UpdateJob | null): boolean {
  return job?.state === 'succeeded' || job?.state === 'failed' || job?.state === 'needs_manual';
}
