import { ApiError, request } from './api';
import { newRequestId } from './desktop-polling';

export type UsePurpose = 'manual' | 'life' | 'work';
export type UseMode = 'read' | 'field' | 'operate';
export type UseCheck = 'value' | 'explore' | 'copy' | 'review' | 'artifact';
export type FileFormat = 'png' | 'json' | 'text';
export interface ArtifactView {
  format: FileFormat;
  original: 'pending' | 'same' | 'changed' | 'unavailable';
  output: 'pending' | 'missing' | 'occupied' | 'unavailable' | 'incomplete' | 'limit' | 'removed' | 'ready';
  version: number;
  review: 'pending' | 'waiting' | 'rechecking' | 'accepted';
  region?: 'matches' | 'unchanged' | 'outside' | 'resized' | 'unsupported' | null;
  saved?: { project_ref: string; base: number; number: number; separate: boolean } | null;
}
export type UseCommand = 'pause' | 'resume' | 'stop' | 'approve' | 'reject';
export interface UseScope {
  scope_ref: string;
  kind: 'field' | 'window' | 'desktop';
  label: string;
  actions: string[];
  pixels: boolean;
  verify_copy: boolean;
  artifact?: FileFormat | null;
  guarded_copy?: true | null;
  check_region?: true | null;
  project?: { project_ref: string; base: number } | null;
}
export interface UseGrant {
  id: string;
  revision: number;
  scope: UseScope;
  purposes: UsePurpose[];
  mode: UseMode;
  pixels: boolean;
  confirm_input: boolean;
  expires_at: string | null;
  remember_until?: string | null;
  available: boolean;
  reason: string;
}
export interface PointerPreview {
  width: number;
  height: number;
  points: { x: number; y: number }[];
}
export interface UseRun {
  id: string;
  grant_id: string;
  revision: number;
  goal_rev?: number;
  review_sources?: boolean;
  release?: 'pending' | 'unconfirmed' | null;
  artifact?: ArtifactView | null;
  previous_action?: {
    goal_rev: number;
    seq: number;
    action: string;
    dispatch: 'not_called' | 'returned' | 'partial' | 'unknown';
    effect: string;
    pending: boolean;
  } | null;
  goal: string;
  summary: string;
  seq: number;
  state: 'queued' | 'running' | 'waiting' | 'paused' | 'stopping' | 'ended';
  reason: string;
  outcome: string;
  source: UsePurpose;
  scope: string;
  check: UseCheck;
  created_at: string;
  updated_at: string;
  decision: {
    id: string;
    kind: 'input' | 'review' | 'uncertain' | 'question';
    target: string;
    action: string;
    text: string | null;
    detail?: string;
    pointer?: PointerPreview | null;
    report?: {
      conclusion: string;
      sources: {
        step: 'previous' | 'current'; field: 'name' | 'value'; text: string;
        received_at: string; truncated: boolean;
      }[];
    } | null;
  } | null;
}
interface Destination { key: string; label: string }
export interface ComputerStatus {
  reading_days?: number | null;
  connected: boolean;
  ready: boolean;
  paused: boolean;
  taken: boolean;
  scope: UseScope | null;
  action_model: Destination | null;
  vision_model: Destination | null;
  grants: UseGrant[];
  runs: UseRun[];
}
export interface SaveGrant {
  expected_revision: number;
  scope_ref: string;
  purposes: UsePurpose[];
  mode: UseMode;
  action_model: string;
  vision_model: string | null;
  confirm_input: boolean;
  expires_at: string | null;
  remember_until?: string;
}
export interface StartRun {
  request_id: string;
  grant_id: string;
  grant_revision: number;
  check: UseCheck;
  goal: string;
  value: string | null;
  review_sources?: boolean;
}
export type ChangeRun = {
  command_id: string;
  expected_revision: number;
  expected_goal_rev: number;
} & ({ goal: string; value?: string } | { decision_id: string; answer: string });

export type ReadingView = { id: string; recorded_at: string; expires_at: string };
type ReadingRemoval = { removed: number; stopped: number; awaiting_receipt: boolean };

const root = '/v1/desktop/computer';
const Accept = 'application/vnd.ling.computer.v2+json';
function body(method: string, data: object) {
  return { method, headers: { Accept, 'Content-Type': 'application/json' }, body: JSON.stringify(data) };
}
export const computerTaskPath = (id: string) => '/desktop?tab=computer&run=' + encodeURIComponent(id);
export const computer = {
  attention: (signal: AbortSignal) =>
    request<boolean>(root + '/attention', { signal, cache: 'no-store' }),
  status: (signal?: AbortSignal, focus?: string) =>
    request<ComputerStatus>(focus ? root + '?focus=' + encodeURIComponent(focus) : root, { headers: { Accept }, signal, cache: 'no-store' }),
  readings: (id: string, signal: AbortSignal) =>
    request<ReadingView[]>(`${root}/grants/${encodeURIComponent(id)}/readings`, { headers: { Accept }, signal, cache: 'no-store' }),
  forget: (id: string, item: string) =>
    request<ReadingRemoval>(`${root}/grants/${encodeURIComponent(id)}/readings/${encodeURIComponent(item)}`, { method: 'DELETE', headers: { Accept } }),
  save: (id: string, data: SaveGrant) =>
    request<UseGrant>(`${root}/grants/${encodeURIComponent(id)}`, body('PUT', data)),
  revoke: (id: string) =>
    request<void>(`${root}/grants/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  start: (data: StartRun) => request<UseRun>(root + '/runs', body('POST', data)),
  change: (id: string, data: ChangeRun) => request<UseRun>(
    `${root}/runs/${encodeURIComponent(id)}/${'answer' in data ? 'answers' : 'revisions'}`,
    body('POST', data)),
  command: (run: UseRun, kind: UseCommand) =>
    request<UseRun>(`${root}/runs/${encodeURIComponent(run.id)}/commands`, body('POST', {
      kind, command_id: newRequestId(), expected_revision: run.revision,
      decision_id: kind === 'approve' || kind === 'reject' ? run.decision?.id : undefined,
    })),
};

export const purposes = { manual: '手动任务', life: '角色自主使用', work: '持续事项' };
export const modes = { field: '替换选定编辑区', operate: '读取并操作', read: '只读观察' };
export const scopeKinds = { field: '固定编辑区', window: '窗口', desktop: '专用桌面' };
export const formats = { png: 'PNG', json: 'JSON', text: 'UTF-8 文本' };
export const checks = { artifact: '核对原件、导出格式并验收内容', value: '逐字回读稿件', copy: '核对新副本出现', review: '由我验收', explore: '自由探索' };
export const actionNames: Record<string, string> = {
  invoke: '激活控件', set_value: '替换文字', type_text: '输入文字', key: '按键',
  click: '点击', scroll: '滚动', drag: '拖动', switch: '切换窗口', launch: '打开应用',
};
const reasons: Record<string, string> = {
  reading_disabled: '当前记忆设置不支持留存，请留空观察期限。', reading_deadline: '观察期限需在记忆保留期内。',
  reading_unavailable: '选中的观察已不可用，请重新查看。',
  needs_v2: '请更新电脑任务页面后重试。',
  original_changed: '原件版本已变化。请保留现场，重新选择原件与工作副本。',
  original_unavailable: '无法确认原件，请核对文件位置和占用情况。',
  output_incomplete: '导出文件为空或格式不完整。请等待保存完成或在本机检查文件，再继续核对。',
  output_occupied: '导出位置已有文件或已留给另一项任务。请在电脑上另选新位置。', output_removed: '原有输出已移走，已停止操作。',
  output_limit: '文件超过设备可核对的大小。请在本机检查。',
  region_outside: '指定区域外也有像素变化。请在本机修正导出文件，再继续核对。',
  region_unchanged: '指定区域内未检测到可见像素变化。请检查是否已保存，再继续核对。',
  region_resized: '图片尺寸与原图不同。请按原尺寸重新导出，再继续核对。',
  region_unsupported: '请重新导出未旋转的 8 位或更低位深 PNG，再继续核对。',
  version_unavailable: '导出可读，但本机版本库未确认保存。请检查目录与剩余空间，再继续核对。',
  output_unavailable: '文件正在写入或无法读取，待本机保存完成后可继续核对。',
  prior_effect: '已停止派发旧步骤，正在查证上一版要求的最后一次输入。',
  offline: '伴生端离线，请在电脑上重新连接。', paused: '设备已暂停接收。', owner_paused: '设备已暂停，恢复接收后可单独继续。',
  unavailable: '请解锁电脑并将共享窗口切到前台。', taken: '控制权已交给本机。按 F9 交还后可继续。',
  expired: '已过截止时间。', private: '检测到受保护内容，请在本机处理。', capture_failed: '未能取得有效的窗口图像。',
  task_paused: '继续任务时会重新检查当前界面。',
  composing: '输入法正在组字。请先在本机完成选词或取消组字，再继续任务。',
  target_changed: '原目标已变化，请检查当前文档和窗口。', invalid_target: '所选控件或位置已不可用。',
  no_controls: '没有可读控件。自绘窗口需要在本机启用画面，并授权视觉模型。',
  scope_changed: '本机已选择其他范围。', revoked: '授权已收回。', grant_changed: '授权已更新，请重新选择。',
  model_changed: '模型去向已变化，请核对后重新授权。', tools_disabled: '工具已关闭，请检查对话设置。',
  model_failed: '未得到有效的下一步操作。', emergency_stop: '工具已急停，旧许可已失效。',
  backup_restored: '从备份恢复后，原授权已失效。请先在本机核实上次结果。',
  pairing_changed: '电脑已重新配对。', owner_changed: '原所有者权限已失效。', wrong_source: '授权未开放给此用途。',
  source_changed: '原活动或事项版本已失效。', source_paused: '原活动或事项已暂停。', needs_help: '需要你在本机处理。',
  copy_exists: '副本位置已占用或留给另一项任务，请在电脑上另选新位置。', timeout: '操作已超时，请检查应用。',
  missing_evidence: '还未取得目标要求的回读证据。', connection_lost: '连接中断，待查原操作结果。',
  not_called: '本次输入没有发出。', input_busy: '等待其他桌面操作交还输入。', stopped: '已停止。',
  rejected: '已拒绝本次操作。', yielded: '角色已放下这次任务。', run_changed: '任务状态已变化，请核对后重试。',
  decision_changed: '这次确认已失效。', not_released: '请先在本机交还控制，等待上一步结果。',
  request_id_conflict: '本次编号已用于其他内容，请刷新核对任务。', cannot_constrain_effect: '共享范围不支持这个用途。',
};
export function reasonFor(code: string) {
  return reasons[code] || '';
}
export function computerError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 404) return '服务未提供电脑操作接口，请核对版本。';
    return reasonFor(error.detail || '') || error.message;
  }
  return '未能读取最新结果，请刷新后核对。';
}
export function resultOf(run: UseRun): string {
  if (run.release === 'pending') return '等电脑退出本次操作';
  if (run.release === 'unconfirmed' && run.state === 'ended' && ['incomplete', 'unresolved'].includes(run.outcome)) return '本机退出情况未确认';
  if (run.state === 'running' && run.reason === 'scene_wait') return '等界面变化';
  if (run.artifact?.review === 'rechecking') return '正在复核验收版本';
  if (run.state === 'waiting' && run.decision?.kind === 'question') return '等你回答';
  if (run.state === 'waiting' && run.reason === 'prior_effect') return '正在查证旧操作';
  if (run.state === 'waiting' && run.decision) return run.decision.kind === 'input' ? '等你确认' : '等你核实';
  if (run.state !== 'ended') {
    return { queued: '待开始', running: '进行中', waiting: '等待中', paused: '已暂停', stopping: '停止中，正在查证' }[run.state];
  }
  if (run.outcome === 'already_satisfied') return '已满足，无需重做';
  if (run.outcome === 'achieved') return run.check === 'copy' ? '已发现副本' : '已核实';
  if (run.outcome === 'explored') return '探索结束';
  if (run.outcome === 'unresolved') return '结果待核实';
  return '未完成';
}
export function grantName(grant: UseGrant) {
  return [grant.scope.label, modes[grant.mode], grant.pixels ? '可看图' : '仅控件',
    grant.confirm_input ? '逐步确认' : '', grant.expires_at ? new Date(grant.expires_at).toLocaleString('zh-CN') : '',
  ].filter(Boolean).join(' · ');
}
