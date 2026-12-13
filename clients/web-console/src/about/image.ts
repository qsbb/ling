/** Pure state, formatting, verification, and submission helpers for image-mode updates. */
import { ApiError } from '../api';
import type {
  ImageDownloadSource,
  ImageUpdateCurrentV2,
  ImageUpdateNewerReleaseV2,
  ImageUpdateSubmission,
  ImageUpdateTaskV2,
  ImageUpdateV2,
} from '../types';
import { RECOVERY_DELAYS_MS } from './source';

const IMAGE_REQUEST_ID_RE = /^[0-9a-f]{32}$/;
const IMAGE_DIGEST_RE = /^ghcr\.io\/qsbb\/ling-api@sha256:[0-9a-f]{64}$/;

const IMAGE_POLL_ACTIVE_MS = 3000;
const IMAGE_POLL_IDLE_MS = 15000;

export const IMAGE_CHECK_POLL_MS = 2000;
export const IMAGE_CHECK_TIMEOUT_MS = 20000;
export const IMAGE_CHECK_DEBOUNCE_MS = 10000;

export const IMAGE_CHECK_FAILED_TEXT = '这次检查没成功';
export const IMAGE_CHECK_TIMEOUT_TEXT = '检查超时（更新器没有回应），你可以稍后重试';

export const IMAGE_NOTES_COLLAPSE_LIMIT = 8;

export const IMAGE_STAGE_UNKNOWN_LABEL = '处理中（阶段不可识别）';

export const IMAGE_UPDATE_STAGES = ['prepare', 'backup', 'migrate', 'switch', 'verify'] as const;

const IMAGE_STAGE_LABELS: Record<string, string> = {
  prepare: '下载并预检目标镜像',
  backup: '做一致备份（恢复点）',
  migrate: '执行数据库迁移',
  switch: '切换并启动新版本',
  verify: '验证新版本',
};

export const IMAGE_SUBSTEP_LABELS: Record<string, string> = {
  preflight: '检查当前部署与更新条件',
  pull_prefetch: '从加速仓库预取镜像',
  pull_official: '拉取 GHCR 正式镜像',
  image_check: '核验目标镜像',
  migration_preflight: '检查数据库迁移链',
  backup: '创建一致备份',
  migrate: '执行数据库迁移',
  switch: '切换并启动新版本',
  verify: '验证新版本',
};

export const IMAGE_LAYER_LABELS: Record<string, string> = {
  waiting: '等待下载',
  downloading: '下载中',
  downloaded: '等待解压',
  extracting: '正在解压',
  verifying: '正在校验',
  retrying: '等待重试',
};

export const IMAGE_PULL_QUIET_MS = 120_000;

export function imageProgressAge(timestamp: string | null | undefined, nowMs: number): number | null {
  if (!timestamp) return null;
  const age = nowMs - Date.parse(timestamp);
  return Number.isFinite(age) && age >= 0 ? age : null;
}

export function imageProgressAgeText(age: number | null): string | null {
  if (age === null) return null;
  if (age < 60_000) return `${Math.floor(age / 1000)} 秒前`;
  if (age < 3_600_000) return `${Math.floor(age / 60_000)} 分钟前`;
  return `${Math.floor(age / 3_600_000)} 小时前`;
}

export function formatImageBytes(bytes: number): string {
  const unit = bytes >= 1024 * 1024 ? 'MiB' : bytes >= 1024 ? 'KiB' : 'B';
  const scale = unit === 'MiB' ? 1024 * 1024 : unit === 'KiB' ? 1024 : 1;
  const display = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 }).format(bytes / scale);
  return `${display} ${unit}`;
}

export function imageUpdateStageLabel(stage: string | null | undefined): string {
  if (stage === null || stage === undefined || stage === '') return '尚未开始';
  return IMAGE_STAGE_LABELS[stage] ?? IMAGE_STAGE_UNKNOWN_LABEL;
}

export function imageUpdateStageIndex(stage: string | null | undefined): number {
  if (!stage) return -1;
  return IMAGE_UPDATE_STAGES.indexOf(stage as (typeof IMAGE_UPDATE_STAGES)[number]);
}

export function imageUpdateProgressState(
  state: string,
  stage: string | null | undefined,
  index: number,
): 'done' | 'current' | 'pending' | 'stopped' {
  const currentIndex = imageUpdateStageIndex(stage);
  if (state === 'queued' || state === 'pending') return 'pending';
  if (state === 'succeeded' || currentIndex > index) return 'done';
  if (state === 'running' && currentIndex === index) return 'current';
  if (
    ['failed_not_started', 'needs_manual', 'resolved'].includes(state) &&
    currentIndex === index
  ) return 'stopped';
  return 'pending';
}

export function imageTaskElapsedText(
  startedAt: string | null | undefined,
  finishedAt: string | null | undefined,
  state: string,
  now = Date.now(),
): string | null {
  if (!startedAt) return null;
  const started = Date.parse(startedAt);
  const running = state === 'running';
  const ended = running ? now : finishedAt ? Date.parse(finishedAt) : NaN;
  if (!Number.isFinite(started) || !Number.isFinite(ended) || started > ended) return null;
  const prefix = running ? '已运行' : '用时';
  const elapsedSeconds = Math.floor((ended - started) / 1000);
  if (elapsedSeconds < 60) return `${prefix} ${elapsedSeconds} 秒`;
  const elapsedMinutes = Math.floor(elapsedSeconds / 60);
  if (elapsedMinutes < 60) return `${prefix} ${elapsedMinutes} 分钟`;
  const elapsedHours = Math.floor(elapsedMinutes / 60);
  const remainingMinutes = elapsedMinutes % 60;
  return remainingMinutes === 0
    ? `${prefix} ${elapsedHours} 小时`
    : `${prefix} ${elapsedHours} 小时 ${remainingMinutes} 分钟`;
}

export function imageUpdaterStateLabel(state: string | null | undefined): string {
  switch (state) {
    case 'idle':
      return '空闲';
    case 'busy':
      return '正在执行任务';
    case 'needs_manual':
      return '需要人工处理';
    default:
      return '状态未知';
  }
}

export function imageUpdateTaskStateText(state: string | null | undefined): string {
  switch (state) {
    case 'running':
      return '进行中';
    case 'queued':
    case 'pending':
      return '等待开始';
    case 'succeeded':
      return '已完成';
    case 'failed_not_started':
      return '失败（未进入迁移）';
    case 'needs_manual':
      return '需要人工处理';
    case 'resolved':
      return '已人工确认';
    default:
      return state ? '状态未识别' : '没有任务记录';
  }
}

const IMAGE_FAILURE_TEXT: Record<string, string> = {
  request_rejected: '更新器拒绝了这次请求',
  already_on_target: '当前已经在目标版本上',
  duplicate_request: '重复的更新请求',
  expected_current_mismatch: '提交之后当前运行的版本变了',
  preflight_failed: '预检没有通过',
  maintenance_gate_failed: '维护门禁没有通过',
  pull_failed: '镜像下载或预检失败，未进入迁移',
  pull_command_failed: '下载目标镜像失败，未进入迁移',
  pull_timeout: '下载目标镜像超时，未进入迁移',
  image_verification_failed: '目标镜像复核未通过，未进入迁移',
  migration_preflight_failed: '目标镜像的数据库迁移预检未通过，未执行迁移',
  backup_failed: '备份没有完成',
  migration_failed: '数据库迁移失败',
  switch_failed: '切换新版本失败',
  old_service_unverified: '没能确认旧服务状态',
  reconcile_needs_manual: '需要人工对账',
  state_unreadable: '任务状态读不出来',
  previous_task_needs_manual: '上次更新还没有处理完',
  install_lock_busy: '已有更新在执行',
  env_write_failed: '写入部署配置失败',
  internal_error: '更新器内部错误',
  request_expired: '更新确认已过期，没有执行任何变更；重新检查后再确认一次即可',
};

export function isExpiredUpdateRequest(task: ImageUpdateTaskV2 | null | undefined): boolean {
  if (!task) return false;
  if (task.state !== 'failed_not_started') return false;
  const code = task.failure?.code ?? task.failed_code;
  return code === 'request_expired';
}

export function expiredRequestAction(task: ImageUpdateTaskV2 | null | undefined): string | null {
  return isExpiredUpdateRequest(task) ? '重新检查后再确认' : null;
}

export function imageUpdateFailureText(code: string | null | undefined): string {
  if (code === null || code === undefined || code === '') return '没有记录失败码';
  return IMAGE_FAILURE_TEXT[code] ?? '更新器没有给出可读的失败说明';
}

export const IMAGE_REASON_TEXT: Record<string, string> = {
  digest_unresolved: '新版已发布，但暂时取不到安装包；这不是你的操作问题，请稍后重新检查。',
  not_in_min_from: '这个版本不能直接跨级安装；请先更新到页面提示的过渡版本，再检查一次。',
  migration_unavailable: '这个版本需要的数据库迁移尚未备齐；这不是你的操作问题，请等待修复后再检查。',
  backup_gate_missing: '更新前需要一个可用备份；请先完成一次备份，再重新检查。',
  update_disabled: '本机尚未启用网页更新；请在部署配置中启用后再检查。',
  updater_offline: '更新服务暂时没有响应；请确认更新器容器在运行，然后重试。',
  manual_required: '上次更新尚未处理完；请先展开上次更新，按提示处理后再检查。',
  catalog_missing: '发布目录暂时不可用；请稍后重试，若持续如此请检查部署包。',
  catalog_unreadable: '发布目录暂时不可用；请稍后重试，若持续如此请检查部署包。',
  catalog_invalid: '发布目录暂时不可用；请稍后重试，若持续如此请检查部署包。',
  catalog_schema_unsupported: '发布目录的格式版本不受支持，请更新部署包后再检查。',
  catalog_tool_missing: '更新器缺少目录校验工具，请先升级更新器。',
  catalog_unavailable: '发布目录暂时不可用；请稍后重试，若持续如此请检查部署包。',
  not_owner: '只有所有者可以发起更新。',
  no_available_target: '发布目录里没有适用于当前版本的新版本。',
};

export function imageUpdateReasonText(code: string | null | undefined): string {
  if (code === null || code === undefined || code === '') {
    return '暂时无法确认更新条件，请重新检查。';
  }
  return IMAGE_REASON_TEXT[code] ?? '暂时无法确认更新条件，请重新检查。';
}

export function imageCatalogStateText(state: string | null | undefined): string {
  switch (state) {
    case 'ok':
      return '正常';
    case 'missing':
      return '缺失';
    case 'invalid':
      return '无效';
    default:
      return '未知';
  }
}

export function imageCatalogSourceText(source: string | null | undefined): string {
  switch (source) {
    case 'registry':
      return '镜像仓库（GHCR）';
    case 'remote':
      return '远程发布目录';
    case 'local':
      return '本机发布目录（远程读取失败时的回退）';
    case 'none':
      return '没有读到发布目录';
    default:
      return '未知';
  }
}

export function imageBackupGateText(
  gate: { restore_point?: boolean | null } | null | undefined,
): string {
  if (gate === null || gate === undefined) return '未知';
  if (gate.restore_point === true) return '可用';
  if (gate.restore_point === false) return '不可用';
  return '未知';
}

export function shortDigestRef(value: string | null): string {
  if (!value) return '未知';
  const marker = '@sha256:';
  const at = value.indexOf(marker);
  if (at >= 0) return `sha256:${value.slice(at + marker.length, at + marker.length + 12)}…`;
  return value.length > 20 ? `${value.slice(0, 20)}…` : value;
}

export function shortRef(value: string | null): string {
  if (!value) return '缺失';
  return value.length > 24 ? `${value.slice(0, 24)}…` : value;
}

export function newImageUpdateRequestId(): string {
  const cryptoApi = globalThis.crypto;
  if (!cryptoApi || typeof cryptoApi.getRandomValues !== 'function') {
    throw new Error('当前环境没有安全随机数，无法生成更新请求编号');
  }
  const bytes = new Uint8Array(16);
  cryptoApi.getRandomValues(bytes);
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

export function isValidImageRequestId(value: string): boolean {
  return IMAGE_REQUEST_ID_RE.test(value);
}

export function imageVersionLabel(version: string | null | undefined): string | null {
  if (version === null || version === undefined || version.trim() === '') return null;
  const trimmed = version.trim();
  return trimmed.startsWith('v') ? trimmed : `v${trimmed}`;
}

export function formatImageCheckTime(checkedAt: string | null | undefined): string | null {
  if (!checkedAt) return null;
  const ms = Date.parse(checkedAt);
  if (Number.isNaN(ms)) return null;
  const date = new Date(ms);
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${date.getMonth() + 1} 月 ${date.getDate()} 日 ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function formatImageCheckAge(checkedAt: string | null | undefined, nowMs: number): string | null {
  if (!checkedAt) return null;
  const ms = Date.parse(checkedAt);
  if (Number.isNaN(ms)) return null;
  const delta = nowMs - ms;
  if (delta < 60_000) return '刚刚';
  const minutes = Math.floor(delta / 60_000);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

export function describeImageCheckedAt(
  checkedAt: string | null | undefined,
  nowMs: number,
): string {
  const absolute = formatImageCheckTime(checkedAt);
  const age = formatImageCheckAge(checkedAt, nowMs);
  if (absolute === null) return '检查于 未知（还没有成功检查过）';
  return `检查于 ${absolute}${age === null ? '' : `（${age}）`}`;
}

export type ImageCheckStatus = 'idle' | 'checking' | 'done' | 'failed' | 'timed_out';

export interface ImageCheckAttempt {
  status: ImageCheckStatus;
  startedAtMs: number | null;
  finishedAtMs: number | null;
  notice: string | null;
}

export function initialImageCheckAttempt(): ImageCheckAttempt {
  return { status: 'idle', startedAtMs: null, finishedAtMs: null, notice: null };
}

export function canStartImageCheck(attempt: ImageCheckAttempt, nowMs: number): boolean {
  if (attempt.status === 'checking') return false;
  if (attempt.startedAtMs === null) return true;
  return nowMs - attempt.startedAtMs >= IMAGE_CHECK_DEBOUNCE_MS;
}

export function imageCheckNotice(attempt: ImageCheckAttempt): string | null {
  if (attempt.status === 'failed') return IMAGE_CHECK_FAILED_TEXT;
  if (attempt.status === 'timed_out') return `${IMAGE_CHECK_FAILED_TEXT}：${IMAGE_CHECK_TIMEOUT_TEXT}`;
  return null;
}

export function isNewCheckTime(
  next: string | null | undefined,
  baseline: string | null | undefined,
): boolean {
  if (!next) return false;
  if (!baseline) return true;
  if (next === baseline) return false;
  const nextMs = Date.parse(next);
  const baselineMs = Date.parse(baseline);
  if (Number.isNaN(nextMs) || Number.isNaN(baselineMs)) return true;
  return nextMs > baselineMs;
}

export interface ImageCheckResult {
  status: 'skipped' | 'ok' | 'failed' | 'timed_out';
  attempt: ImageCheckAttempt;
  view: ImageUpdateV2 | null;
  notice: string | null;
}

export interface ImageCheckDeps {
  postCheck: (checkId: string) => Promise<unknown>;
  readView: () => Promise<ImageUpdateV2>;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  newCheckId?: () => string;
  timeoutMs?: number;
  pollMs?: number;
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

export function readCheckIdFromAck(ack: unknown): string | null {
  if (ack === null || typeof ack !== 'object') return null;
  const value = (ack as { request_id?: unknown }).request_id;
  return typeof value === 'string' && IMAGE_REQUEST_ID_RE.test(value) ? value : null;
}

export interface ImageUpdateCatalogCheckState {
  checkId: string | null;
  state: string | null;
}

export function readCatalogCheck(view: ImageUpdateV2 | null): ImageUpdateCatalogCheckState | null {
  const check = view?.details?.catalog?.check;
  if (check === null || check === undefined) return null;
  return {
    checkId: typeof check.check_id === 'string' ? check.check_id : null,
    state: typeof check.state === 'string' ? check.state : null,
  };
}

export async function runImageUpdateCheck(
  attempt: ImageCheckAttempt,
  previous: ImageUpdateV2 | null,
  deps: ImageCheckDeps,
): Promise<ImageCheckResult> {
  const now = deps.now ?? (() => Date.now());
  const sleep = deps.sleep ?? defaultSleep;
  const newCheckId = deps.newCheckId ?? newImageUpdateRequestId;
  const timeoutMs = deps.timeoutMs ?? IMAGE_CHECK_TIMEOUT_MS;
  const pollMs = deps.pollMs ?? IMAGE_CHECK_POLL_MS;

  if (!canStartImageCheck(attempt, now())) {
    return {
      status: 'skipped',
      attempt,
      view: previous,
      notice: imageCheckNotice(attempt),
    };
  }

  const startedAtMs = now();
  const checking: ImageCheckAttempt = {
    status: 'checking',
    startedAtMs,
    finishedAtMs: null,
    notice: null,
  };
  let checkId: string;
  try {
    checkId = newCheckId();
  } catch {
    const failed: ImageCheckAttempt = {
      ...checking,
      status: 'failed',
      finishedAtMs: now(),
      notice: IMAGE_CHECK_FAILED_TEXT,
    };
    return { status: 'failed', attempt: failed, view: previous, notice: imageCheckNotice(failed) };
  }
  let ackCheckId: string | null = null;
  try {
    ackCheckId = readCheckIdFromAck(await deps.postCheck(checkId));
  } catch {
    const failed: ImageCheckAttempt = {
      ...checking,
      status: 'failed',
      finishedAtMs: now(),
      notice: IMAGE_CHECK_FAILED_TEXT,
    };
    return { status: 'failed', attempt: failed, view: previous, notice: imageCheckNotice(failed) };
  }

  const baseline = previous?.checked_at ?? null;
  const deadline = startedAtMs + timeoutMs;
  // Guard against mock sleep/now that does not advance the clock.
  const maxPolls = Math.max(1, Math.ceil(timeoutMs / Math.max(pollMs, 1)) + 2);
  for (let poll = 0; poll < maxPolls; poll += 1) {
    await sleep(pollMs);
    let view: ImageUpdateV2 | null = null;
    try {
      view = await deps.readView();
    } catch {
      view = null;
    }
    if (view !== null) {
      const catalogCheck = readCatalogCheck(view);
      const matchesCheck =
        ackCheckId !== null &&
        catalogCheck?.checkId === ackCheckId &&
        catalogCheck.state !== null &&
        catalogCheck.state !== 'running';
      const checkedFresh = isNewCheckTime(view.checked_at, baseline);
      if (matchesCheck || checkedFresh) {
        const checkFailed = matchesCheck && catalogCheck?.state === 'failed';
        const done: ImageCheckAttempt = {
          status: checkFailed ? 'failed' : 'done',
          startedAtMs,
          finishedAtMs: now(),
          notice: checkFailed ? IMAGE_CHECK_FAILED_TEXT : null,
        };
        return {
          status: checkFailed ? 'failed' : 'ok',
          attempt: done,
          view,
          notice: checkFailed ? imageCheckNotice(done) : null,
        };
      }
    }
    if (now() >= deadline) break;
  }

  const timedOut: ImageCheckAttempt = {
    status: 'timed_out',
    startedAtMs,
    finishedAtMs: now(),
    notice: IMAGE_CHECK_TIMEOUT_TEXT,
  };
  return {
    status: 'timed_out',
    attempt: timedOut,
    view: previous,
    notice: imageCheckNotice(timedOut),
  };
}

export type ImageTaskActivity = 'none' | 'running' | 'queued';

export function imageTaskActivity(view: ImageUpdateV2 | null): ImageTaskActivity {
  const task = view?.task ?? null;
  const state = (task?.state ?? '').toLowerCase();
  if (state === 'running') return 'running';
  if (state === 'queued' || state === 'pending') return 'queued';
  if (view?.request != null) return 'queued';
  return 'none';
}

export function describeImageTaskLine(view: ImageUpdateV2 | null): string | null {
  const activity = imageTaskActivity(view);
  if (activity === 'queued') return '更新请求已提交，等待开始';
  if (activity !== 'running') return null;
  const task = view?.task ?? null;
  const version = imageVersionLabel(task?.version ?? null);
  const step = task?.progress?.step;
  const substep = step ? IMAGE_SUBSTEP_LABELS[step] : null;
  const stage = substep || (task?.stage ? imageUpdateStageLabel(task.stage) : '准备中');
  if (substep && view?.details?.updater?.online === false) {
    return `更新状态已过期，上次记录：${substep}`;
  }
  return version === null ? `正在更新：${stage}` : `正在更新 ${version}：${stage}`;
}

export function describeImageLastTaskLine(view: ImageUpdateV2 | null): string | null {
  const task = view?.task ?? null;
  if (task === null || imageTaskActivity(view) !== 'none') return null;
  if (task.state === 'needs_manual') {
    const failure = task.failure?.message ?? imageUpdateFailureText(task.failed_code);
    const recovery = task.migration?.attempted === false && task.still_on_old_version !== true
      ? '；未能确认旧服务可用'
      : '';
    return `上次更新需要处理：${failure}${recovery}。`;
  }
  if (task.state === 'succeeded') {
    const allVerified = imageUpdateVerification(task, view?.current ?? null)
      .every((check) => check.ok === true);
    return allVerified ? '上次更新已完成。' : '上次更新已结束，核验结果请看诊断。';
  }
  if (
    task.state === 'failed_not_started' &&
    task.rollback?.kind === 'after_migration' &&
    task.rollback.attempted && task.rollback.verified && task.still_on_old_version === true
  ) return '上次更新失败，已自动回到旧版本。';
  if (task.state === 'failed_not_started' || task.failed_code !== null) {
    const failure = task.failure?.message ?? imageUpdateFailureText(task.failed_code);
    const recovery = task.still_on_old_version === true ? '；已确认旧版本可用' : '';
    if (isExpiredUpdateRequest(task)) return `上次更新的确认已过期，未做任何变更：${failure}${recovery}`;
    return `上次更新失败：${failure}${recovery}`;
  }
  return null;
}

export interface ImageUpdateCheckValue {
  id: 'container_digest' | 'app_commit' | 'migration_head';
  label: string;
  expected: string | null;
  actual: string | null;
  ok: boolean | null;
}

function verificationValue(
  id: ImageUpdateCheckValue['id'],
  label: string,
  expected: string | null,
  actual: string | null,
): ImageUpdateCheckValue {
  return {
    id,
    label,
    expected,
    actual,
    ok: !expected?.trim() || !actual?.trim() ? null : expected === actual,
  };
}

export function imageUpdateVerification(
  task: ImageUpdateTaskV2 | null,
  current: ImageUpdateCurrentV2 | null,
): ImageUpdateCheckValue[] {
  return [
    verificationValue(
      'container_digest',
      '运行容器 digest',
      task?.target?.digest ?? null,
      current?.digest ?? null,
    ),
    verificationValue(
      'app_commit',
      '应用提交',
      task?.target?.commit ?? null,
      current?.commit ?? null,
    ),
    verificationValue(
      'migration_head',
      '迁移 head',
      task?.migration?.target_head ?? null,
      task?.migration?.current_after ?? null,
    ),
  ];
}

export function imageVerificationResult(task: ImageUpdateTaskV2, current: ImageUpdateCurrentV2 | null): string {
  const values = imageUpdateVerification(task, current);
  if (values.some((check) => check.ok === false)) return '更新已执行，核验结果与目标不符';
  if (values.some((check) => check.ok === null)) return '更新已执行，版本待核验';
  return '已验证新版本';
}

export type ImageUpdateActionKind =
  | 'check'
  | 'update'
  | 'recheck'
  | 'retry'
  | 'details'
  | 'progress';

export interface ImageUpdateAction {
  kind: ImageUpdateActionKind;
  label: string;
  disabled: boolean;
}

export function imageUpdatePrimaryAction(
  view: ImageUpdateV2 | null,
  options: { canWrite: boolean; busy?: boolean },
): ImageUpdateAction {
  const busy = options.busy === true;
  if (imageTaskActivity(view) !== 'none') {
    return { kind: 'progress', label: '查看进度', disabled: false };
  }
  if (!options.canWrite) {
    return { kind: 'details', label: '查看详情', disabled: false };
  }
  const checkingLabel = busy ? '正在检查…' : null;
  if (expiredRequestAction(view?.task ?? null) !== null) {
    return { kind: 'recheck', label: checkingLabel ?? '重新检查后再确认', disabled: busy };
  }
  const state = view?.state ?? 'unknown';
  switch (state) {
    case 'available': {
      const version = imageVersionLabel(view?.target?.version ?? null);
      if (version === null) {
        return {
          kind: 'recheck',
          label: checkingLabel ?? '重新检查',
          disabled: busy,
        };
      }
      return {
        kind: 'update',
        label: checkingLabel ?? '查看安装计划',
        disabled: busy,
      };
    }
    case 'latest':
      return { kind: 'check', label: checkingLabel ?? '检查更新', disabled: busy };
    case 'newer_unavailable':
      return { kind: 'recheck', label: checkingLabel ?? '重新检查', disabled: busy };
    default:
      return { kind: 'retry', label: checkingLabel ?? '重试检查', disabled: busy };
  }
}

export function imageUpdateMatchesConfirmation(
  before: ImageUpdateV2 | null,
  after: ImageUpdateV2 | null,
): boolean {
  if (!before?.target || !after?.target || after.state !== 'available') return false;
  if (imageTaskActivity(after) !== 'none') return false;
  return after.target.version === before.target.version && after.target.digest === before.target.digest &&
    after.current.digest === before.current.digest && after.current.commit === before.current.commit;
}

export function isImageUpdateNotesVisible(view: ImageUpdateV2 | null): boolean {
  const state = view?.state;
  return state === 'available' || state === 'newer_unavailable';
}

function versionParts(version: string): number[] | null {
  const match = /^v?(\d+)\.(\d+)\.(\d+)$/.exec(version.trim());
  if (match === null) return null;
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

function compareImageVersion(left: string, right: string): number {
  const a = versionParts(left);
  const b = versionParts(right);
  if (a === null || b === null) return 0;
  for (let index = 0; index < 3; index += 1) {
    const x = a[index] ?? 0;
    const y = b[index] ?? 0;
    if (x !== y) return x - y;
  }
  return 0;
}

export function pickImageUpdateNotesRelease(
  view: ImageUpdateV2 | null,
): ImageUpdateNewerReleaseV2 | null {
  const newer = view?.newer ?? [];
  if (newer.length === 0) return null;
  const targetVersion = view?.target?.version ?? null;
  if (targetVersion !== null) {
    return newer.find((entry) => entry.version === targetVersion) ?? null;
  }
  const direct = newer.filter(
    (entry) => entry.incompatible_reason === null || entry.incompatible_reason === 'digest_unresolved',
  );
  const pool = direct.length > 0 ? direct : newer;
  let chosen: ImageUpdateNewerReleaseV2 | null = null;
  for (const entry of pool) {
    if (chosen === null) {
      chosen = entry;
      continue;
    }
    const comparison = compareImageVersion(entry.version, chosen.version);
    if (direct.length > 0 ? comparison < 0 : comparison > 0) chosen = entry;
  }
  return chosen;
}

export interface ImageUpdateNotesView {
  version: string | null;
  summary: string | null;
  items: string[];
  url: string | null;
}

export function isSafeImageUpdateUrl(url: string | null | undefined): url is string {
  if (typeof url !== 'string' || url.trim() === '') return false;
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:';
  } catch {
    return false;
  }
}

export function imageUpdateNotesView(view: ImageUpdateV2 | null): ImageUpdateNotesView | null {
  if (view === null || !isImageUpdateNotesVisible(view)) return null;
  const release = pickImageUpdateNotesRelease(view);
  const rawNotes = release?.notes ?? [];
  const items = Array.isArray(rawNotes)
    ? rawNotes.filter((note): note is string => typeof note === 'string' && note.trim() !== '')
    : [];
  const summary =
    typeof release?.summary === 'string' && release.summary.trim() !== ''
      ? release.summary.trim()
      : null;
  return {
    version: release?.version ?? view.target?.version ?? null,
    summary,
    items,
    url: isSafeImageUpdateUrl(release?.notes_url) ? release.notes_url : null,
  };
}

export type ImageUpdateConnection = 'ok' | 'waiting';

export interface ImageUpdatePanelState {
  view: ImageUpdateV2 | null;
  connection: ImageUpdateConnection;
  taskRequestId: string | null;
  submittedRequestId: string | null;
  failures: number;
}

export function initialImageUpdateState(): ImageUpdatePanelState {
  return { view: null, connection: 'ok', taskRequestId: null, submittedRequestId: null, failures: 0 };
}

export function applyImageUpdatePoll(
  current: ImageUpdatePanelState,
  incoming: ImageUpdateV2 | null,
): ImageUpdatePanelState {
  if (incoming === null) {
    return { ...current, connection: 'waiting', failures: current.failures + 1 };
  }
  return {
    view: incoming,
    connection: 'ok',
    taskRequestId: incoming.request?.request_id ?? incoming.task?.request_id ?? null,
    submittedRequestId: current.submittedRequestId === incoming.request?.request_id ||
      current.submittedRequestId === incoming.task?.request_id ? null : current.submittedRequestId,
    failures: 0,
  };
}

export function withSubmittedRequest(
  current: ImageUpdatePanelState,
  requestId: string,
): ImageUpdatePanelState {
  return { ...current, submittedRequestId: requestId };
}

export interface ImageConnectionNotice {
  title: string;
  detail: string;
}

export function describeImageConnection(state: ImageUpdatePanelState): ImageConnectionNotice | null {
  if (state.connection === 'ok') return null;
  const requestId = state.submittedRequestId ?? state.taskRequestId;
  const base =
    requestId === null
      ? '暂时读不到更新状态；重连后会继续读取同一个任务。断线不算失败，也不会新建任务。'
      : `暂时读不到更新状态；后台任务 ${requestId} 不受影响，重连后会继续显示同一个任务。断线不算失败，也不会新建任务。`;
  const hint =
    state.failures >= 3
      ? ' 连续多次读不到状态：确认后端进程与网络可用，或稍后重试。'
      : '';
  return { title: '正在重新连接…', detail: `${base}${hint}` };
}

export function imagePollDelayMs(state: ImageUpdatePanelState): number {
  if (state.connection === 'waiting') {
    const index = Math.min(Math.max(state.failures - 1, 0), RECOVERY_DELAYS_MS.length - 1);
    return RECOVERY_DELAYS_MS[index] ?? IMAGE_POLL_ACTIVE_MS;
  }
  if (state.view === null) return IMAGE_POLL_ACTIVE_MS;
  return imageTaskActivity(state.view) === 'none' ? IMAGE_POLL_IDLE_MS : IMAGE_POLL_ACTIVE_MS;
}

export const IMAGE_DOWNLOAD_SOURCE_LABELS = {
  direct: '直连 GHCR',
  gh_proxy: 'GH-Proxy 主站',
  gh_proxy_hk: 'GH-Proxy hk 线路',
  gh_proxy_edgeone: 'GH-Proxy EdgeOne 线路',
  mirror: '自定义加速仓库',
} satisfies Record<ImageDownloadSource, string>;

export const IMAGE_DOWNLOAD_SOURCES = Object.keys(
  IMAGE_DOWNLOAD_SOURCE_LABELS,
) as ImageDownloadSource[];

export function imageDownloadSourceSupported(
  updater: ImageUpdateV2['details']['updater'],
  source: ImageDownloadSource,
): boolean {
  if (source === 'direct') return true;
  if (updater.online !== true) return false;
  const mirrorConfigured = updater.mirror_available === true;
  const sources = updater.download_sources;
  if (Array.isArray(sources)) {
    return sources.includes(source) && (source !== 'mirror' || mirrorConfigured);
  }
  return source === 'mirror' && mirrorConfigured;
}

export function imageDownloadSourceLabel(value: unknown): string {
  if (
    typeof value !== 'string' ||
    !Object.prototype.hasOwnProperty.call(IMAGE_DOWNLOAD_SOURCE_LABELS, value)
  ) {
    return '未记录';
  }
  return IMAGE_DOWNLOAD_SOURCE_LABELS[value as ImageDownloadSource];
}

export function buildImageUpdateSubmission(
  view: ImageUpdateV2 | null,
  targetDigest: string | null,
  requestId: string,
  downloadSource: ImageDownloadSource = 'direct',
): ImageUpdateSubmission | null {
  if (view === null || targetDigest === null) return null;
  if (!isValidImageRequestId(requestId)) return null;
  if (!IMAGE_DIGEST_RE.test(targetDigest)) return null;
  if (view.current.digest === null || view.current.commit === null) return null;
  if (view.current.digest === targetDigest) return null;
  if (!imageDownloadSourceSupported(view.details.updater, downloadSource)) return null;
  return {
    request_id: requestId,
    target_digest: targetDigest,
    expected_current_digest: view.current.digest,
    expected_current_commit: view.current.commit,
    operator_confirmed: true,
    ...(downloadSource !== 'direct' ? { download_source: downloadSource } : {}),
  };
}

export interface ImageUpdateSubmitError {
  reason: string;
  hint: string;
  refresh: boolean;
}

export function explainImageSubmitError(error: unknown): ImageUpdateSubmitError {
  if (error instanceof ApiError) {
    if (error.code === 'network_error' || error.status === 0) {
      return {
        reason: '提交时连接中断，结果未知',
        hint: '不要重复提交：重新检查更新，看是否已经出现同一个 request_id；本页不会自动重发。',
        refresh: true,
      };
    }
    if (error.status === 401) {
      return { reason: '登录已过期，需要重新登录', hint: '重新登录后再发起更新。', refresh: false };
    }
    if (error.status === 429) {
      return { reason: error.message || '提交过于频繁', hint: '等待一分钟后重试。', refresh: false };
    }
    if (error.status === 422) {
      return {
        reason: error.message || '请求格式未被接受',
        hint: '刷新后重试。',
        refresh: true,
      };
    }
    return {
      reason: error.message || '提交被拒绝',
      hint: '已刷新当前状态；按页面给出的原因与下一步处理。',
      refresh: true,
    };
  }
  return { reason: '提交失败', hint: '刷新后按状态说明处理。', refresh: true };
}
