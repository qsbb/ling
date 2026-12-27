import type { ForgetResponse, PurgeStatusResponse } from '../api';
import type { ExplainedError } from '../errors';
import { navigate } from '../route';
import { CONVERSATION_SCOPE_LABELS } from '../shared/labels';
import type {
  ConversationMemorySource,
  CoreMemoryInput,
  CoreMemoryItem,
  MemoryActivitySource,
  MemoryImportSourceFilter,
  MemoryInclude,
  MemoryLibraryKind,
  MemoryObjectAnnotation,
  MemoryObjectKind,
  MemoryPlanState,
  MemoryRecord,
} from '../types';

export const BROWSE_KINDS = [
  { value: 'all', label: '全部' },
  { value: 'assertion', label: '事实与线索' },
  { value: 'episode', label: '经历' },
  { value: 'knowledge', label: '知识' },
  { value: 'procedure', label: '做法' },
  { value: 'plan', label: '计划' },
  { value: 'impression', label: '感受' },
  { value: 'material', label: '素材' },
] as const;

export const PLAN_STATE_TEXT: Record<MemoryPlanState, string> = {
  pending: '待履行',
  overdue: '已到期，履行待核实',
  reminder_delivered: '提醒已送达，履行待核实',
  missed: '提醒未送达',
  undeliverable: '提醒无法送达',
  cancelled: '已取消',
  unconfirmed: '履行待核实',
};

export const SOURCE_ROLE_TEXT: Record<NonNullable<MemoryRecord['source_role']>, string> = {
  self_report: '本人自述',
  user_correction: '本人纠正',
  conversation: '对话记录',
  actor_impression: '她当时的表达',
  actor_commitment: '她的承诺原话',
  media_description: '有授权的素材描述',
};

export const OBJECT_KIND_LABELS: Record<MemoryObjectKind, string> = {
  person: '人物',
  group: '群体',
  place: '地点',
  item: '物件',
  work: '作品',
  pet: '宠物',
  topic: '话题',
  project: '项目',
  org: '组织',
};

export const OBJECT_KINDS = Object.keys(OBJECT_KIND_LABELS) as MemoryObjectKind[];

export function kindLabel(kind: string): string {
  return BROWSE_KINDS.find((item) => item.value === kind)?.label ?? (kind || '未分类');
}

const ORIGIN_LABEL: Record<string, string> = {
  simulated: '模拟',
  user_statement: '你说的',
  external_observation: '观察到的',
  verified_source: '查到的',
  tool_receipt: '有回执',
  model_inference: '模型推测',
};

export function originLabel(origin: string): string {
  return ORIGIN_LABEL[origin] ?? (origin || '来源未知');
}

export const VISIBILITY_LABEL: Record<string, string> = {
  actor_private: '角色私有',
  subject_private: '仅本人',
  window_private: '仅本窗口',
  group_scope: '群内可见',
  public: '公开',
  admin_only: '仅管理员',
};

export const MEMORY_SCOPE_VISIBILITY: Record<string, string> = {
  subject_private: '仅私聊',
  group_scope: '群内可见',
  public: '公开',
};

export function visibilityLabel(visibility: string): string {
  return VISIBILITY_LABEL[visibility] ?? (visibility || '未知');
}

const SCOPE_LABEL: Record<string, string> = {
  ...CONVERSATION_SCOPE_LABELS,
  global: '全局',
};

export function scopeLabel(scope: string): string {
  return SCOPE_LABEL[scope] ?? (scope || '未知');
}

export function coreOriginLabel(originKind: string): string {
  if (originKind === 'manual') return '手动写入';
  return originKind;
}

export const SOURCE_OPTIONS: Array<{ value: MemoryImportSourceFilter | null; label: string }> = [
  { value: null, label: '全部来源' },
  { value: 'astrbot', label: '全部 AstrBot 记忆' },
  { value: 'astrbot_memory_companion', label: '我会牢牢记住你' },
  { value: 'astrbot_livingmemory', label: 'LivingMemory' },
];

export function sourceLabel(source: string | null | undefined): string {
  if (!source) return '';
  return SOURCE_OPTIONS.find((option) => option.value === source)?.label ?? source;
}

export const LIMIT_OPTIONS = [50, 100, 200] as const;
export const SEARCH_DEBOUNCE_MS = 250;
export const SEARCH_MAX_LENGTH = 200;

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

function parseIso(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** Format ISO timestamp as local `YYYY-MM-DD HH:mm`, returning null when missing or invalid. */
export function formatYmdHm(iso: string | null | undefined): string | null {
  const date = parseIso(iso);
  if (!date) return null;
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(
    date.getHours(),
  )}:${pad2(date.getMinutes())}`;
}

export function formatAbsoluteTime(iso: string | null | undefined): string {
  return formatYmdHm(iso) ?? '时间未知';
}

export function formatRelativeTime(iso: string | null | undefined, now: Date = new Date()): string {
  const date = parseIso(iso);
  if (!date) return '';
  const diff = now.getTime() - date.getTime();
  if (diff < 0) return '未来时间';
  const minutes = Math.floor(diff / 60_000);
  if (minutes < 1) return '刚刚';
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days} 天前`;
  const months = Math.floor(days / 30);
  if (months < 12) return `${months} 个月前`;
  return `${Math.floor(days / 365)} 年前`;
}

export function confidenceLabel(confidence: unknown): string {
  const value = Number(confidence);
  if (!Number.isFinite(value)) return '置信度未知';
  return `置信度 ${Math.round(Math.max(0, Math.min(1, value)) * 100)}%`;
}

export interface TombstoneFlags {
  retracted: boolean;
  archived: boolean;
}

export function includeMode(flags: TombstoneFlags): MemoryInclude | null {
  if (flags.retracted && flags.archived) return 'all';
  if (flags.retracted) return 'retracted';
  if (flags.archived) return 'archived';
  return null;
}

export interface MemoryFilters {
  kind: 'all' | MemoryLibraryKind;
  range: 'all' | '7d' | '30d';
  originScope?: 'all' | 'private' | 'group';
}

export const DEFAULT_FILTERS: MemoryFilters = { kind: 'all', range: 'all', originScope: 'all' };

export function filterMemories(
  rows: MemoryRecord[],
  filters: MemoryFilters,
  now: Date = new Date(),
): MemoryRecord[] {
  const days = filters.range === 'all' ? null : filters.range === '7d' ? 7 : 30;
  const cutoff = days === null ? null : now.getTime() - days * 86_400_000;
  return rows.filter((row) => {
    if (filters.kind !== 'all' && row.kind !== filters.kind) return false;
    const originScope = filters.originScope ?? 'all';
    if (originScope !== 'all') {
      if (row.record_type === 'self_experience' || row.record_type === 'knowledge') return false;
      const session = row.import_source?.session_id ?? '';
      const isGroup =
        row.source_visibility === 'group_scope' ||
        row.visibility === 'group_scope' ||
        /groupmessage/i.test(session);
      if (originScope === 'group' && !isGroup) return false;
      if (originScope === 'private' && isGroup) return false;
    }
    if (cutoff === null) return true;
    const created = parseIso(row.created_at);
    return created !== null && created.getTime() >= cutoff;
  });
}

export function sortByCreatedDesc(rows: MemoryRecord[]): MemoryRecord[] {
  return [...rows].sort((a, b) => {
    const left = parseIso(a.created_at)?.getTime() ?? Number.NEGATIVE_INFINITY;
    const right = parseIso(b.created_at)?.getTime() ?? Number.NEGATIVE_INFINITY;
    return right - left;
  });
}

export function searchLoadedMemories(rows: MemoryRecord[], query: string): MemoryRecord[] {
  const normalize = (value: string) => value.normalize('NFKC').toLowerCase();
  const terms = normalize(query).trim().split(/\s+/u).filter(Boolean);
  return terms.length === 0
    ? rows
    : rows.filter((row) => {
        const text = normalize(row.text);
        return terms.every((term) => text.includes(term));
      });
}

export type SectionStatus = 'loading' | 'ok' | 'error';

export interface SectionState<T> {
  status: SectionStatus;
  data: T | null;
  error: ExplainedError | null;
}

export function loadingSection<T>(): SectionState<T> {
  return { status: 'loading', data: null, error: null };
}

export const AWARENESS_TERM = '意识条目';
export type MemoryResource = 'core' | 'list';

export interface MemoryErrorCopy {
  reason: string;
  hint: string;
  retryable: boolean;
}

export const ACCOUNT_SETTINGS_HREF = '/settings/account';

export const ACCOUNT_GATE_COPY = {
  prefix: '首次登录还没改初始口令，请到 ',
  link: '设置 → 账号',
  suffix: ' 改完密码后，重新进入本页。',
} as const;

export function memoryErrorCopy(resource: MemoryResource, error: ExplainedError | null): MemoryErrorCopy {
  if (!error) {
    return { reason: '请求失败', hint: '', retryable: true };
  }
  if (error.code === 'forbidden') {
    const scope =
      resource === 'core'
        ? '核心记忆是账号级资源：按当前账号存取，不按会话分。'
        : '记忆列表是账号级资源：按当前账号查询，不按会话分。';
    const cause =
      error.detail === 'must_change_password'
        ? `${ACCOUNT_GATE_COPY.prefix}${ACCOUNT_GATE_COPY.link}${ACCOUNT_GATE_COPY.suffix}`
        : '当前账号没有这项权限，换会话或刷新页面都不会改变结果。';
    return {
      reason: '当前账号没有访问权限',
      hint: `${scope}${cause}`,
      retryable: false,
    };
  }
  if (error.code === 'internal') {
    return {
      reason: '服务端内部错误',
      hint: '这是服务端临时故障，不是权限问题，也不是你的数据有误：可以直接重试；若连续失败，请把下方的请求编号反馈给管理员排查。',
      retryable: true,
    };
  }
  if (error.code === 'network_error') {
    return {
      reason: '无法连接服务端',
      hint: '请求没有到达后端，请确认网络可用或服务运行正常后重试。',
      retryable: true,
    };
  }
  return { reason: error.reason || '请求失败', hint: error.hint, retryable: error.retriable };
}

export interface MemoryHandlers {
  forgetSource(memoryId: string): Promise<void>;
  readSource(memoryId: string): Promise<ConversationMemorySource>;
  readActivitySource?(memoryId: string): Promise<MemoryActivitySource>;
  annotateObject(memoryId: string, input: MemoryObjectAnnotation): Promise<void>;
  setPin?(memoryId: string, pinned: boolean): Promise<void>;
  retract(memoryId: string, reason: string): Promise<void>;
  supersede(memoryId: string, text: string, reason: string): Promise<string | void>;
  saveCore(input: CoreMemoryInput, meta: { overwrote: boolean }): Promise<void>;
  deleteCore(item: CoreMemoryItem): Promise<void>;
  forget(): Promise<ForgetResponse>;
  purgeStatus(signal?: AbortSignal): Promise<PurgeStatusResponse>;
  reloadCore(): void;
  reloadList(): void;
}

export interface Notice {
  tone: 'ok' | 'warn';
  text: string;
}

export type MemoryTab = 'graph' | 'content' | 'review' | 'conflicts' | 'debug' | 'core' | 'settings' | 'privacy';
export type MemoryPrimarySection = 'library' | 'review' | 'conflicts' | 'debug' | 'manage';

export const MEMORY_PRIMARY_TABS: Array<{ id: MemoryPrimarySection; label: string; defaultTab: MemoryTab }> = [
  { id: 'library', label: '记忆库', defaultTab: 'graph' },
  { id: 'review', label: '夜间回顾', defaultTab: 'review' },
  { id: 'conflicts', label: '冲突确认', defaultTab: 'conflicts' },
  { id: 'debug', label: '召回透视', defaultTab: 'debug' },
  { id: 'manage', label: '设置与隐私', defaultTab: 'settings' },
];

export const LIBRARY_SUBVIEWS: Array<{ id: MemoryTab; label: string }> = [
  { id: 'graph', label: '星图' },
  { id: 'content', label: '列表' },
  { id: 'core', label: '核心记忆' },
];

export const MANAGE_SUBVIEWS: Array<{ id: MemoryTab; label: string }> = [
  { id: 'settings', label: '学习设置' },
  { id: 'privacy', label: '隐私与清理' },
];

export function memoryPrimarySectionOf(tab: MemoryTab): MemoryPrimarySection {
  if (tab === 'graph' || tab === 'content' || tab === 'core') return 'library';
  if (tab === 'settings' || tab === 'privacy') return 'manage';
  return tab;
}

export function memoryParams(href: string): URLSearchParams {
  const start = href.indexOf('?');
  return new URLSearchParams(start < 0 ? '' : href.slice(start + 1));
}

export function memoryTabFromHref(href: string): MemoryTab {
  const [rawPath = ''] = href.split('?', 1);
  const path = rawPath.replace(/\/+$/, '') || '/';
  if (path === '/memory/graph') return 'graph';
  const params = memoryParams(href);
  const tab = params.get('tab');
  if (tab === 'list') return 'content';
  if (
    tab === 'content' ||
    tab === 'graph' ||
    tab === 'core' ||
    tab === 'settings' ||
    tab === 'privacy' ||
    tab === 'review' ||
    tab === 'debug' ||
    tab === 'conflicts'
  ) {
    return tab;
  }
  if (path === '/settings/memory') return 'settings';
  return 'graph';
}

export function memoryQueryFromHref(href: string): string {
  return (memoryParams(href).get('q') ?? '').trim().slice(0, SEARCH_MAX_LENGTH);
}

export function memoryTabHref(tab: MemoryTab): string {
  return tab === 'graph' ? '/memory' : `/memory?tab=${tab}`;
}

export function relationshipHref(personName: string): string {
  return `/relationships?q=${encodeURIComponent(personName)}`;
}

export function openRelationship(event: React.MouseEvent<HTMLAnchorElement>, personName: string): void {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  navigate(relationshipHref(personName));
}
