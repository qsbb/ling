import type { GroupLimit } from './types';
import type { NaturalPersonProfile, NaturalPersonUpdate } from "./person-profile";
import type { PracticeProposal, PracticeRecord } from "./privatePractice";
import type { OrdinaryWorldbook, WorldbookChange } from "./worldbook-chat";
import type { CalendarEntry, CalendarWrite, LifeCalendar, ScheduleCommand, SchedulePreview, ScheduleReceipt } from "./life-calendar-types";
import type {
  FeedSelection, RoleDraft, RoleDraftSummary, RolePreview, RoleProfile, RolePublication, RoleVersion,
  RoleAudience, RolePurpose,
} from './personaProfiles';
/**
 * ling API v1 客户端。
 *
 * 只调用 docs/API-WEB-V1.md 冻结的端点；不缓存权威历史。
 * 401 统一交给应用层处理（显示登录表单并记住当前会话）。
 */
import type {
  AuthResponse,
  MarkReadResponse,
  MediaUploadResponse,
  DraftResponse,
  MessagesResponse,
  SearchMessagesResponse,
  SendTurnOptions,
  ToggleReactionResponse,
  Persona,
  PersonaCreate,
  PersonaSummary,
  PersonaUpdate,
  ProbeResult,
  PromptSnapshotOut,
  DialoguePolicy,
  LifePolicy,
  MemoryPolicy,
  ProfileDraftInput,
  ProviderDraftInput,
  QuickConfigPreview,
  ProfileUsage,
  ProviderUsage,
  ResolveResponse,
  ModelPatch,
  SlotDraftInput,
  SecretStatus,
  SessionRecord,
  SettingsConfig,
  ModelHealthResponse,
  ConsentsResponse,
  ConsentUpdate,
  ConnectorChangeRequest,
  ConnectorChangeResult,
  ConnectorResetResponse,
  ConnectorsResponse,
  ConnectorInstanceResponse,
  ConnectorInstancesResponse,
  OneBotCheck,
  OneBotListener,
  OneBotTransport,
  StopResponse,
  TaxonomyResponse,
  UserPreferencesResponse,
  VideoMode,
  ActivityResponse,
  GoalsResponse,
  PersonalCommitment,
  ProactiveResponse,
  LifeTimelineOut,
  OutlineJobOut,
  SubjectsResponse,
  SubjectsQuery,
  MergeResult,
  SubjectChangeImpact,
  UnmergeResult,
  UserInfo,
  DashboardScope,
  DashboardPayload,
  VersionInfo,
  ReleaseCheck,
  GitSettingsRequest,
  GitUpdateRequest,
  GitUpdateView,
  ImageUpdateV2,
  ImageUpdateCheckAck,
  ImageUpdateSubmission,
  ImageUpdateSubmissionAck,
  UpdateJob,
  UpdateStatus,
  UpdateRequest,
  CoreMemoryInput,
  CoreMemoryListResponse,
  MemoryActivitySource,
  ConversationMemorySource,
  MemoryInclude,
  MemoryLibraryKind,
  MemoryImportCommit,
  MemoryBindingChoices,
  MemoryImportPreview,
  MemoryImportSourceChoices,
  MemoryImportSourcePair,
  MemoryListResponse,
  ArchiveWindow,
  ArchiveInspection,
  ArchiveModel,
  GistDetail,
  GistLink,
  GistMode,
  HistorySelection,
  GistHistory,
  GistSource,
  MemoryImportSourceFilter,
  MemoryObjectList,
  MemoryObjectAnnotation,
  MemoryGraphEventDetail,
  MemoryGraphEvents,
  MemoryGraphThemes,
  MemoryGraphQuery,
  MemoryGraphRebuildRequest,
  MemoryGraphRebuildResponse,
  MemoryGraphResponse,
  MemoryGraphThemeDetail,
  MemoryRecallDebugRequest,
  MemoryRecallDebugResponse,
  MemoryConflictsResponse,
  MemoryConflictResolveRequest,
  MemoryConflictResolveResponse,
  KnowledgeListResponse,
  KnowledgeItemRecord,
  KnowledgeCreateRequest,
  KnowledgeImportRequest,
  KnowledgeImportResponse,
  KnowledgeUpdateRequest,
  McpProbeResponse,
  McpServerRecord,
  McpServersResponse,
  McpToolGrant,
  StickerFrequency,
  StickerRecord,
  StickerAutoTagResult,
  StickersStateResponse,
  StickerCandidate,
  StickerCandidateBatchAction,
  StickerCandidateBatchResult,
  StickerCandidateQuery,
  StickerTagOverrides,
  WorldRealityResponse,
  LocationConfig,
  DiaryListResponse,
  DiaryEntryRecord,
  CreativeListResponse,
  CreativeDraftRecord,
  CreativeImageTarget,
  WardrobeListResponse,
  PersonaAppearance,
  ImageSelection,
  WardrobeItem,
  WardrobeItemInput,
  TurnTelemetryResponse,
  GroupCultureSettings,
  GroupAdviceValue,
  GroupCultureSettingsPatch,
  GroupJargonInput,
  GroupJargonItem,
  OpenLoopRecord,
  LivingStrataResponse,
  LivingStateResponse,
  SelfAccount,
  UnsentDraftRecord,
  LogQuery,
  LogsResponse,
  InboundTraceResponse,
  RecallProposal,
  RecallResult,
  ReflectionScope,
  RelationshipReflection,
  RelationshipPreference,
  RelationshipPreferences,
  SharePause,
  SleepReviewsResponse,
  VoiceReferenceUpload,
  ExternalPlugin,
  ExternalPluginRegisterBody,
  ExternalPluginsResponse,
  ExternalPluginStatusResponse,
  EmergencyStopStatusResponse,
} from './types';
import { readDashboard } from './dashboardPanels';
import type { SubjectDetailItems, SubjectDetailPage, SubjectDetailSection } from './relationshipDetail';
import type { CurrentLive, LiveConnector, LiveConnectorInput, LivePlan, LiveSession, LiveViewer } from './live';
import type { DesktopActivityStatus, DesktopStatus, DesktopTask } from './desktop';

/** 两个导入端点的请求格式：文件原始字节，NDJSON。 */
export const IMPORT_CONTENT_TYPE = 'application/x-ndjson';

interface MemoryImportOptions {
  bindingId?: string;
  signal?: AbortSignal;
  source?: MemoryImportSourcePair;
  includeGroup?: boolean;
  library?: string;
  windowId?: string;
}

function memoryImportHeaders(source?: MemoryImportSourcePair, library?: string): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': IMPORT_CONTENT_TYPE };
  if (source) {
    headers['X-Ling-Import-Owner-QQ'] = source.owner_qq;
    headers['X-Ling-Import-Bot-QQ'] = source.bot_qq;
    if (source.persona_id !== undefined) headers['X-Ling-Import-Persona'] = encodeURIComponent(source.persona_id);
  }
  if (library) headers['X-Ling-Import-Library'] = encodeURIComponent(library);
  return headers;
}

function importQuery(includeGroup?: boolean, windowId?: string, bindingId?: string): string {
  const params = new URLSearchParams();
  if (includeGroup) params.set('include_group', 'true');
  if (windowId) params.set('window_id', windowId);
  if (bindingId) params.set('binding_id', bindingId);
  return params.size ? '?' + params.toString() : '';
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retriable: boolean;
  readonly detail: string | null;
  readonly traceId: string | null;

  constructor(
    status: number,
    code: string,
    message: string,
    retriable = false,
    detail: string | null = null,
    traceId: string | null = null,
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.retriable = retriable;
    this.detail = detail;
    this.traceId = traceId;
  }
}

/** `POST /v1/memory/forget` 的两段式返回（请求阶段）。 */
export interface ForgetAcceptedResponse {
  tombstone_id: string;
  generation: number;
  events_cancelled: number;
  state: string;
}

/**
 * 旧后端（两段式之前）的返回：只做了软清除，`retracted` 是四类受影响行数之和。
 * 保留这个分支不是为了兼容，而是为了让页面能**如实指出**"这个后端还没真删"。
 */
export interface ForgetLegacyResponse {
  retracted: number;
}

export type ForgetResponse = ForgetAcceptedResponse | ForgetLegacyResponse;

/** `GET /v1/memory/purge/status` 的返回：最近的清理记录。 */
export interface PurgeStatusItem {
  tombstone_id: string;
  state: string;
  requested_at: string | null;
  completed_at: string | null;
  memories_deleted: number;
  episodes_deleted: number;
  core_deleted: number;
  awareness_deleted: number;
  embeddings_deleted: number;
  entities_deleted: number;
  /** 后端墓碑表里有这一列；老后端不返回时按 0 处理。 */
  retrieval_logs_deleted?: number | null;
  events_cancelled: number;
  events_scrubbed?: number | null;
  error_code: string | null;
}

export interface PurgeStatusResponse {
  items: PurgeStatusItem[];
}

let unauthorizedHandler: (() => void) | null = null;

/** 应用层注册：任何请求 401 时回到登录表单（保留当前路由）。 */
export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function notifyUnauthorized(): void {
  unauthorizedHandler?.();
}

const HTTP_ERROR_CODES: Partial<Record<number, string>> = {
  401: 'unauthorized',
  403: 'forbidden',
  404: 'not_found',
  409: 'conflict',
  429: 'rate_limited',
};

export async function parseErrorResponse(response: Response): Promise<ApiError> {
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    // A proxy or an older backend may return a different response shape.
  }
  const fallback = `请求失败（HTTP ${response.status}）`;
  const traceId = response.headers.get('X-Trace-Id');
  const error = (payload as { error?: Record<string, unknown> } | null)?.error;
  if (error && typeof error.code === 'string' && error.code) {
    return new ApiError(
      response.status,
      error.code,
      typeof error.message === 'string' && error.message ? error.message : fallback,
      error.retriable === true,
      typeof error.detail === 'string' ? error.detail : null,
      typeof error.trace_id === 'string' ? error.trace_id : traceId,
    );
  }
  const clientError = response.status >= 400 && response.status < 500;
  return new ApiError(
    response.status,
    HTTP_ERROR_CODES[response.status] ?? (clientError ? 'invalid_request' : 'internal'),
    fallback,
    response.status >= 500 || response.status === 429,
    null,
    traceId,
  );
}

async function requestResponse(path: string, init: RequestInit = {}): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(path, { credentials: 'same-origin', ...init });
  } catch (cause) {
    // 主动取消（unmount/轮询换挡）不是网络故障，交给调用方识别并忽略。
    if (cause instanceof DOMException && cause.name === 'AbortError') throw cause;
    throw new ApiError(
      0,
      'network_error',
      '无法连接服务端，请确认后端已启动或网络可用',
      true,
      cause instanceof Error ? cause.message : null,
    );
  }
  if (response.status === 401) {
    const error = await parseErrorResponse(response);
    unauthorizedHandler?.();
    throw error;
  }
  if (!response.ok) {
    throw await parseErrorResponse(response);
  }
  return response;
}

export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await requestResponse(path, init);
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

/**
 * 响应里的服务端时刻（HTTP `Date` 头，毫秒时间戳）。
 *
 * 为什么需要它：撤回窗口是 120 秒，而**浏览器时钟不可信**（时区设错、机器
 * 休眠后漂移、手动改过时间）。拿 `Date.now()` 减服务端给的 `created_at`，
 * 时钟一歪就会把"还来得及"判成"来不及"，或者反过来让用户点一个注定失败的
 * 按钮。`Date` 头是服务端自己盖的时间，与 `created_at` 同源，差值才是真的。
 *
 * 拿不到（代理剥掉、CORS 未暴露）时返回 null，调用方退回保守策略。
 */
export function serverNowMsFromResponse(response: Response): number | null {
  const header = response.headers.get('date');
  if (!header) return null;
  const parsed = Date.parse(header);
  return Number.isNaN(parsed) ? null : parsed;
}

export function jsonInit(method: string, body: unknown): RequestInit {
  return {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  };
}

const profileRoot = '/v1/persona-profiles';
const roleDraftUrl = (id: string) => profileRoot + '/drafts/' + encodeURIComponent(id);
const roleVersionsUrl = (id: string) => profileRoot + '/' + encodeURIComponent(id) + '/versions';

export const personaProfilesApi = {
  drafts: () => request<RoleDraftSummary[]>(profileRoot + '/drafts'),
  draft: (id: string) => request<RoleDraft>(roleDraftUrl(id)),
  create: (personaId: string | null, displayName: string) => request<RoleDraft>(
    profileRoot + '/drafts', jsonInit('POST', { persona_id: personaId, display_name: displayName }),
  ),
  save: (id: string, revision: number, displayName: string, profile: RoleProfile) => request<RoleDraft>(
    roleDraftUrl(id), jsonInit('PUT', { expected_revision: revision, display_name: displayName, profile }),
  ),
  import: (id: string, form: FormData) =>
    request<RoleDraft>(roleDraftUrl(id) + '/import', { method: 'POST', body: form }),
  preview: (id: string, body: {
    expected_revision: number; purpose: RolePurpose; audience: RoleAudience;
    message?: string; situation?: string; model_ref?: string; allow_model_transfer?: boolean;
    candidate_topics?: string[];
  }) => request<RolePreview>(roleDraftUrl(id) + '/preview', jsonInit('POST', body)),
  publish: (id: string, revision: number) => request<RolePublication>(
    roleDraftUrl(id) + '/publish', jsonInit('POST', { expected_revision: revision }),
  ),
  withdraw: (id: string) => request<void>(roleDraftUrl(id), { method: 'DELETE' }),
  versions: (id: string) => request<RoleVersion[]>(roleVersionsUrl(id)),
  restore: (id: string, version: number, expectedRevision: number) => request<RolePublication>(
    roleVersionsUrl(id) + '/' + version + '/restore', jsonInit('POST', { expected_revision: expectedRevision }),
  ),
  feed: (videos: string[], blockedTopics: string[], preview: boolean) => request<FeedSelection>(
    '/v1/media/feed/select', jsonInit('POST', { videos, blocked_topics: blockedTopics, preview }),
  ),
};

/**
 * 读响应体里**未被 schema 声明**的 `error.field`（哪个键错了）。
 *
 * `parseErrorResponse` 只抬 `code/message/detail/trace_id`，会丢掉 `field`；
 * 而"逐字段指出哪个错了"必须靠它。这里读的是**另一份** body 文本，所以由
 * `connectorWriteError` 统一读一次再同时交给两边，不重复消费流。
 */
function fieldFromPayload(payload: unknown): string | null {
  const field = (payload as { error?: { field?: unknown } } | null)?.error?.field;
  return typeof field === 'string' && field !== '' ? field : null;
}

/**
 * 保存接入器失败时的错误：与原 `ApiError` **同一个对象**，只补一个 `field`。
 *
 * 为什么不是包一层新类：`explainError` 按 `instanceof ApiError` 分支、
 * 测试按 message/code 判等，包一层会让"同一个 422"在两处的身份不同。
 * 直接挂在原实例上，`connectorErrorField()` 读得到，其余行为一字不变。
 */
async function connectorWriteError(response: Response): Promise<ApiError> {
  const raw = await response.clone().text();
  let payload: unknown = null;
  if (raw) {
    try {
      payload = JSON.parse(raw);
    } catch {
      payload = null;
    }
  }
  const error = await parseErrorResponse(response);
  const field = fieldFromPayload(payload);
  if (field !== null) {
    Object.defineProperty(error, 'field', { value: field, enumerable: false });
  }
  return error;
}

/** 保存结果里被抬出来的字段名（只有 `api.saveConnectorConfig` 会带）。 */
export function connectorErrorField(error: unknown): string | null {
  if (!error || typeof error !== 'object') return null;
  const field = (error as { field?: unknown }).field;
  return typeof field === 'string' && field !== '' ? field : null;
}

/**
 * 实例子资源的路径。`instance_id` 直接进路径段，所以**必须编码**：
 * 它由后端派生（`i-<hex>` 或 slug），但客户端不该假设其中没有 `/` 或空格。
 */
function connectorInstancePath(scope: string, instanceId: string): string {
  return `/v1/settings/connectors/${encodeURIComponent(scope)}/instances/${encodeURIComponent(
    instanceId,
  )}`;
}

/** 发送/重试返回原始 SSE 响应，由 sse.ts 解析。 */
async function postStream(path: string, body: unknown | null, signal: AbortSignal): Promise<Response> {
  return openStream(path, {
    ...(body === null ? { method: 'POST' } : jsonInit('POST', body)),
    headers: { Accept: 'text/event-stream', ...(body === null ? {} : { 'Content-Type': 'application/json' }) },
    signal,
  });
}

/** 续传是 GET；错误与 401 的处理必须和发送一模一样，所以共用一个出口。 */
async function openStream(path: string, init: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, credentials: 'same-origin' });
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === 'AbortError') {
      throw cause;
    }
    throw new ApiError(
      0,
      'network_error',
      '无法建立流式连接，请确认服务端可用',
      true,
      cause instanceof Error ? cause.message : null,
    );
  }
  if (response.status === 401) {
    const error = await parseErrorResponse(response);
    unauthorizedHandler?.();
    throw error;
  }
  if (!response.ok) {
    throw await parseErrorResponse(response);
  }
  return response;
}

/**
 * 人格的 id（新契约 `id`，旧实现 `persona_id`）。
 *
 * 只在这里读这两个键：两个都有时以 `id` 为准，只有一个时用那个，都没有时
 * 给空串——空串的 id 任何写操作都会 404，比拿 `undefined` 拼出
 * `/v1/personas/undefined` 更容易在日志里看出来。
 */
export function personaId(persona: { id?: string; persona_id?: string }): string {
  const id = persona.id ?? persona.persona_id ?? '';
  return typeof id === 'string' ? id : '';
}

/**
 * 收下一个"人格列表"响应体。
 *
 * 后端实际回的是 `PersonaListOut`：`{items, active_persona_id, total}`
 * （`routes/persona.py`）。契约文档原本写"直接回 `Persona[]`"，所以裸数组
 * 与 `{personas: [...]}` 也一并接受。**其余形状一律抛错**，不默默返回空数组：
 * 返回空数组会让页面显示「暂无人设」，而那是一个会误导用户去重建人设的结论。
 */
export function personaListFrom(payload: unknown): {
  items: PersonaSummary[];
  activePersonaId: string | null;
  /** 后端 `total`；没给时取 `items.length`（裸数组形状只能这样）。 */
  total: number;
} {
  let value: unknown = payload;
  let activePersonaId: string | null = null;
  let reportedTotal: number | null = null;
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const obj = value as Record<string, unknown>;
    const active = obj.active_persona_id ?? obj.active_id;
    if (typeof active === 'string' && active !== '') activePersonaId = active;
    if (typeof obj.total === 'number' && Number.isFinite(obj.total)) reportedTotal = obj.total;
    value = obj.items ?? obj.personas ?? obj.data;
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      const nested = value as Record<string, unknown>;
      value = nested.items ?? nested.personas;
    }
  }
  if (!Array.isArray(value)) {
    throw new ApiError(
      200,
      'invalid_request',
      '服务端返回的人格列表格式无法识别（期望 {items: [...]} 或数组）',
    );
  }
  const items = value.filter(
    (item): item is PersonaSummary => !!item && typeof item === 'object',
  );
  return { items, activePersonaId, total: reportedTotal ?? items.length };
}

export interface TranscriptionJob {
  job_id: string;
  state: string;
  submission: string;
  mode: 'send' | 'draft';
  revision: number;
  text: string;
  message_id: string | null;
  error: {code: string; message: string} | null;
}

export interface WindowDialoguePolicy {
  field: 'private_may_stay_silent';
  global_value: boolean;
  override: boolean | null;
  effective: boolean;
  source: WindowDialoguePolicySource;
  fields: WindowDialoguePolicyFields;
  origin_status: WindowDialoguePolicyOriginStatus;
  instance_scope: ConversationPolicyScope | null;
  instance_id: string | null;
  global_revision: number;
  instance_revision: number;
  session_revision: number;
}

export type WindowDialoguePolicyField =
  | 'persona_id'
  | 'private_may_stay_silent'
  | 'group_attention_deferred'
  | 'group_turn_budget'
  | 'rest_may_skip';

export type WindowDialoguePolicySource = 'global' | 'instance' | 'session';
export type WindowDialoguePolicyOriginStatus = 'known' | 'unknown' | 'not_applicable';
export type ConversationPolicyScope = 'onebot' | 'qqbot';

export interface WindowDialoguePolicyPersonaField {
  global_value: string | null;
  instance_override: string | null;
  has_instance_override: boolean;
  session_override: string | null;
  has_session_override: boolean;
  effective: string | null;
  source: WindowDialoguePolicySource;
}

export interface WindowDialoguePolicyBooleanField {
  global_value: boolean;
  instance_override: boolean | null;
  has_instance_override: boolean;
  session_override: boolean | null;
  has_session_override: boolean;
  effective: boolean;
  source: WindowDialoguePolicySource;
}

export interface WindowDialoguePolicyIntegerField {
  global_value: GroupLimit;
  instance_override: GroupLimit | null;
  has_instance_override: boolean;
  session_override: GroupLimit | null;
  has_session_override: boolean;
  effective: GroupLimit;
  source: WindowDialoguePolicySource;
}

export interface WindowDialoguePolicyFields {
  persona_id: WindowDialoguePolicyPersonaField;
  private_may_stay_silent: WindowDialoguePolicyBooleanField;
  group_attention_deferred: WindowDialoguePolicyBooleanField;
  group_turn_budget: WindowDialoguePolicyIntegerField;
  rest_may_skip: WindowDialoguePolicyBooleanField;
}

export type WindowDialoguePolicyValue = boolean | GroupLimit | string | null;

export interface WindowDialoguePolicySet {
  persona_id?: string | null;
  private_may_stay_silent?: boolean;
  group_attention_deferred?: boolean;
  group_turn_budget?: GroupLimit;
  rest_may_skip?: boolean;
}

export interface WindowPolicyChange {
  set: WindowDialoguePolicySet;
  clear: WindowDialoguePolicyField[];
}

export interface WindowDialoguePolicyProposed {
  override: boolean | null;
  effective: boolean;
  source: WindowDialoguePolicySource;
  fields: WindowDialoguePolicyFields;
}

export interface WindowPolicyPreview {
  current: WindowDialoguePolicy;
  proposed: WindowDialoguePolicyProposed;
  preview_token: string;
  expires_at: number;
}

/**
 * OneBot 私聊的「允许晚点回」开关。
 *
 * 服务端只对**未归档的 OneBot 私聊**给出这个设置；群聊、网页和官方 QQ 机器人
 * 会话拿到的是 422，这里按「不展示」处理，不做本地猜测。
 */
export interface OneBotDeferredSetting {
  enabled: boolean;
}

export interface WindowOriginBindingCandidate {
  scope: ConversationPolicyScope;
  instance_id: string;
  display_name: string;
  enabled: boolean;
}

export interface WindowOriginBindingOptions {
  scope: ConversationPolicyScope;
  candidates: WindowOriginBindingCandidate[];
  manually_bound: boolean;
}

export interface WindowOriginBindingChange {
  scope: ConversationPolicyScope | null;
  instance_id: string | null;
}

export interface WindowOriginBindingPreview {
  current: WindowDialoguePolicy;
  proposed: WindowDialoguePolicy;
  target: WindowOriginBindingCandidate | null;
  preview_token: string;
  expires_at: number;
}

export interface InstanceDialoguePolicy {
  schema_version: 'v1';
  scope: ConversationPolicyScope;
  instance_id: string;
  fields: WindowDialoguePolicyFields;
  global_revision: number;
  instance_revision: number;
  impact_epoch: number;
  affected_active_windows: number;
  affected_archived_windows: number;
  session_shadowed_windows: number;
}

export interface InstanceDialoguePolicyProposed {
  fields: WindowDialoguePolicyFields;
  affected_active_windows: number;
  affected_archived_windows: number;
  session_shadowed_windows: number;
}

export interface InstanceDialoguePolicyPreview {
  current: InstanceDialoguePolicy;
  proposed: InstanceDialoguePolicyProposed;
  preview_token: string;
  expires_at: number;
}

export interface BackupArchive {
  name: string;
  archive_id?: string;
  format?: string;
  data_cutoff_at?: string | null;
  source?: 'git' | 'image' | 'source' | null;
  layout?: 'split' | 'combined';
  verified_at?: string;
  version: string;
  commit: string;
  migration: string;
  created_at: string;
  bytes: number;
}

/** 每日定时备份：`enabled` 与**整点 UTC 小时**（0–23）。默认关闭、默认 03:00 UTC。 */
export interface BackupSchedule {
  enabled: boolean;
  hour_utc: number;
}

export interface BackupStatus {
  available: boolean;
  protocol?: number;
  maintenance?: {id: string; action: string; phase: string; updated_at: string};
  archives: BackupArchive[];
  jobs: {
    id: string;
    action: 'create' | 'restore';
    status: 'queued' | 'running' | 'succeeded' | 'failed' | 'unknown';
    error?: string;
  }[];
  /**
   * 宿主上保存的日程。旧服务端没有这一项（宿主程序版本不一），
   * 缺省时按「关闭 + 03:00 UTC」显示，保存前不假装知道现状。
   */
  schedule?: BackupSchedule;
}

export function backupDownloadPath(name: string): string {
  return '/v1/backup-restore/archives/' + encodeURIComponent(name);
}

function readGraph<T>(query: MemoryGraphQuery, signal?: AbortSignal, part?: 'events' | 'themes'): Promise<T> {
  const params = new URLSearchParams();
  if (query.from_at) params.set('from_at', query.from_at);
  if (query.to_at) params.set('to_at', query.to_at);
  if (query.limit !== undefined) params.set('limit', String(query.limit));
  if (query.offset !== undefined) params.set('offset', String(query.offset));
  if (query.snapshot) params.set('snapshot', query.snapshot);
  if (part) params.set('part', part);
  if (part === 'themes') params.set('atlas', 'true');
  const suffix = params.toString();
  return request<T>(`/v1/memory/graph${suffix ? `?${suffix}` : ''}`, {
    cache: 'no-store',
    ...(signal ? { signal } : {}),
  });
}

export type RelationshipKind = 'person' | 'group';
export interface RelationshipGroup {
  id: string;
  group_id?: string | null;
  receiver?: string | null;
  name: string;
  channel: string;
  number: string;
  account: string;
  instance: string;
}
export interface RelationshipSetting {
  revision: string;
  relationship: string;
  impression: string;
  legacy: import('./person-profile').ActorPerspective | null;
}

export const api = {
  backupStatus(signal?: AbortSignal): Promise<BackupStatus> {
    return request('/v1/backup-restore/status', { cache: 'no-store', ...(signal ? { signal } : {}) });
  },

  /** `PUT /v1/backup-restore/schedule`：宿主不可用时返回 503，界面必须如实显示。 */
  saveBackupSchedule(body: BackupSchedule): Promise<{ schedule: BackupSchedule }> {
    return request<{ schedule: BackupSchedule }>(
      '/v1/backup-restore/schedule',
      jsonInit('PUT', body),
    );
  },

  importBackup(file: File): Promise<BackupArchive> {
    return request('/v1/backup-restore/upload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: file,
    });
  },

  queueBackup(action: 'create' | 'restore', name?: string, request_id?: string, archive_id?: string): Promise<{ id: string }> {
    return request('/v1/backup-restore/jobs', jsonInit('POST', { action, name, request_id, archive_id }));
  },
  customConnectors(signal?: AbortSignal): Promise<{ connectors: LiveConnector[] }> {
    return request('/v1/settings/custom-connectors', { signal });
  },
  saveCustomConnector(id: string, body: LiveConnectorInput, feature: 'bilibili' | null): Promise<LiveConnector> {
    const base = feature ? '/v1/settings/live-features/bilibili' : '/v1/settings/custom-connectors';
    return request(`${base}/${encodeURIComponent(id)}`, jsonInit('PUT', body));
  },
  currentLiveSession(signal?: AbortSignal): Promise<CurrentLive> {
    return request('/v1/live/sessions/current', { signal });
  },
  saveLivePlan(id: string, body: LivePlan): Promise<LiveConnector> {
    return request(`/v1/live/plans/${encodeURIComponent(id)}`, jsonInit('PUT', body));
  },
  clearLivePlan(id: string): Promise<LiveConnector> {
    return request(`/v1/live/plans/${encodeURIComponent(id)}`, { method: 'DELETE' });
  },
  startLiveSession(id: string, mode: LiveSession['mode']): Promise<LiveSession> {
    return request('/v1/live/sessions', jsonInit('POST', { connector_id: id, mode }));
  },
  stopLiveSession(id: string): Promise<LiveSession> {
    return request(`/v1/live/sessions/${encodeURIComponent(id)}/stop`, { method: 'POST' });
  },
  cueLiveSession(id: string, text: string): Promise<{ accepted: boolean }> {
    return request(`/v1/live/sessions/${encodeURIComponent(id)}/cue`, jsonInit('POST', { text }));
  },
  rememberLiveViewer(id: string, accountRef: string, note: string): Promise<LiveViewer> {
    return request(`/v1/live/sessions/${encodeURIComponent(id)}/viewers`,
      jsonInit('PUT', { account_ref: accountRef, note }));
  },
  liveViewers(id: string): Promise<{ viewers: Array<LiveViewer & { note: string }> }> {
    return request(`/v1/live/viewers/${encodeURIComponent(id)}`);
  },
  forgetLiveViewer(id: string, account: string): Promise<{ deleted: boolean }> {
    const query = new URLSearchParams({ account_ref: account });
    return request(`/v1/live/viewers/${encodeURIComponent(id)}?${query}`, { method: 'DELETE' });
  },
  windowDialoguePolicy(sessionId: string): Promise<WindowDialoguePolicy> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/dialogue-policy`);
  },
  previewWindowPolicy(sessionId: string, change: WindowPolicyChange): Promise<WindowPolicyPreview> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/dialogue-policy/preview`, jsonInit('POST', change));
  },
  saveWindowPolicy(sessionId: string, change: WindowPolicyChange, token: string): Promise<WindowDialoguePolicy> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/dialogue-policy`,
      jsonInit('PUT', { ...change, preview_token: token }));
  },
  onebotDeferred(sessionId: string): Promise<OneBotDeferredSetting> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/onebot-deferred`);
  },
  setOnebotDeferred(sessionId: string, enabled: boolean): Promise<OneBotDeferredSetting> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/onebot-deferred`,
      jsonInit('PUT', { enabled }));
  },
  ordinaryWorldbook(sessionId: string, signal?: AbortSignal): Promise<OrdinaryWorldbook> {
    return request<OrdinaryWorldbook>(`/v1/sessions/${encodeURIComponent(sessionId)}/worldbook`,
      { signal, cache: 'no-store' });
  },
  changeOrdinaryWorldbook(sessionId: string, body: WorldbookChange): Promise<{ revision: number }> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/worldbook`, jsonInit('PUT', body));
  },
  windowOriginBinding(sessionId: string): Promise<WindowOriginBindingOptions> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/origin-binding`);
  },
  previewWindowOriginBinding(
    sessionId: string,
    change: WindowOriginBindingChange,
  ): Promise<WindowOriginBindingPreview> {
    return request(
      `/v1/sessions/${encodeURIComponent(sessionId)}/origin-binding/preview`,
      jsonInit('POST', change),
    );
  },
  saveWindowOriginBinding(
    sessionId: string,
    change: WindowOriginBindingChange,
    token: string,
  ): Promise<WindowDialoguePolicy> {
    return request(
      `/v1/sessions/${encodeURIComponent(sessionId)}/origin-binding`,
      jsonInit('PUT', { ...change, preview_token: token }),
    );
  },
  instanceDialoguePolicy(
    scope: ConversationPolicyScope,
    instanceId: string,
  ): Promise<InstanceDialoguePolicy> {
    return request<InstanceDialoguePolicy>(
      `${connectorInstancePath(scope, instanceId)}/dialogue-policy`,
    );
  },
  previewInstanceDialoguePolicy(
    scope: ConversationPolicyScope,
    instanceId: string,
    change: WindowPolicyChange,
  ): Promise<InstanceDialoguePolicyPreview> {
    return request<InstanceDialoguePolicyPreview>(
      `${connectorInstancePath(scope, instanceId)}/dialogue-policy/preview`,
      jsonInit('POST', change),
    );
  },
  saveInstanceDialoguePolicy(
    scope: ConversationPolicyScope,
    instanceId: string,
    change: WindowPolicyChange,
    token: string,
  ): Promise<InstanceDialoguePolicy> {
    return request<InstanceDialoguePolicy>(
      `${connectorInstancePath(scope, instanceId)}/dialogue-policy`,
      jsonInit('PUT', { ...change, preview_token: token }),
    );
  },

  uploadAudio(sessionId: string, file: File): Promise<{asset_id: string; duration_seconds: number}> {
    const form = new FormData();
    form.append('file', file);
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/audio-inputs`, {method: 'POST', body: form});
  },
  createTranscription(sessionId: string, assetId: string, key: string, mode: 'send' | 'draft') {
    return request<TranscriptionJob>(`/v1/sessions/${encodeURIComponent(sessionId)}/transcriptions`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({asset_id: assetId, client_request_id: key, mode}),
    });
  },
  transcription(sessionId: string, jobId: string, signal?: AbortSignal) {
    return request<TranscriptionJob>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/transcriptions/${encodeURIComponent(jobId)}`,
      { signal },
    );
  },
  commitTranscription(sessionId: string, job: TranscriptionJob, text: string) {
    return request<TranscriptionJob>(`/v1/sessions/${encodeURIComponent(sessionId)}/transcriptions/${encodeURIComponent(job.job_id)}/commit`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({result_revision: job.revision, text}),
    });
  },
  cancelTranscription(sessionId: string, jobId: string) {
    return request<TranscriptionJob>(`/v1/sessions/${encodeURIComponent(sessionId)}/transcriptions/${encodeURIComponent(jobId)}`, {method: 'DELETE'});
  },
  retryTranscription(sessionId: string, jobId: string) {
    return request<TranscriptionJob>(`/v1/sessions/${encodeURIComponent(sessionId)}/transcriptions/${encodeURIComponent(jobId)}/retry`, {method: 'POST'});
  },

  /* ------------------------------------------------------------ 认证 */
  me(): Promise<AuthResponse> {
    return request<AuthResponse>('/v1/auth/me');
  },
  async dashboard(signal?: AbortSignal, scope?: DashboardScope, layout?: 'overview'): Promise<DashboardPayload> {
    const query = scope ? '?scope=' + scope + (layout ? '&layout=' + layout : '') : '';
    return readDashboard(await request<unknown>('/v1/dashboard' + query, { signal }));
  },
  changeAccount(current: string, username: string): Promise<{ username: string }> {
    return request<{ username: string }>(
      '/v1/auth/account',
      jsonInit('PATCH', { current, username }),
    );
  },

  changePassword(current: string, next: string): Promise<void> {
    return request<void>('/v1/auth/password', jsonInit('POST', { current, new: next }));
  },
  login(username: string, password: string): Promise<AuthResponse> {
    return request<AuthResponse>('/v1/auth/login', jsonInit('POST', { username, password }));
  },
  logout(): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>('/v1/auth/logout', { method: 'POST' });
  },

  /* ------------------------------------------------------------ 会话 */
  async listSessions({ ensureDefault = true, signal }: { ensureDefault?: boolean; signal?: AbortSignal } = {}): Promise<SessionRecord[]> {
    const path = ensureDefault ? '/v1/sessions' : '/v1/sessions?ensure_default=false';
    const data = await request<{ sessions: SessionRecord[] }>(path, { signal });
    return data.sessions;
  },
  createSession(title?: string): Promise<SessionRecord> {
    return request<SessionRecord>('/v1/sessions', jsonInit('POST', title ? { title } : {}));
  },
  /**
   * 置顶 / 取消置顶。后端**幂等**：重复置顶只刷新 `pinned_at`（于是"刚置顶
   * 的那个"排到置顶组第一位），重复取消写回 NULL 也不报错。
   *
   * 返回更新后的记录。列表顺序由 GET /sessions 提供。
   */
  pinSession(sessionId: string, pinned: boolean): Promise<SessionRecord> {
    return request<SessionRecord>(`/v1/sessions/${encodeURIComponent(sessionId)}/pin`, {
      ...jsonInit('POST', { pinned }),
    });
  },
  renameSession(sessionId: string, title: string): Promise<SessionRecord> {
    return request<SessionRecord>(`/v1/sessions/${encodeURIComponent(sessionId)}`, {
      ...jsonInit('PATCH', { title }),
    });
  },
  archiveSession(sessionId: string): Promise<SessionRecord> {
    return request<SessionRecord>(`/v1/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'DELETE',
    });
  },
  unarchiveSession(sessionId: string): Promise<SessionRecord> {
    return request<SessionRecord>(`/v1/sessions/${encodeURIComponent(sessionId)}`, {
      ...jsonInit('PATCH', { archived: false }),
    });
  },
  markSessionRead(sessionId: string, sequence: number): Promise<MarkReadResponse> {
    return request<MarkReadResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/read`,
      jsonInit('POST', { sequence: Math.max(0, Math.trunc(sequence)) }),
    );
  },
  searchSessionMessages(
    sessionId: string,
    query: string,
    opts?: { limit?: number; beforeSequence?: number; signal?: AbortSignal },
  ): Promise<SearchMessagesResponse> {
    const params = new URLSearchParams({ q: query });
    if (opts?.limit !== undefined) params.set('limit', String(opts.limit));
    if (opts?.beforeSequence !== undefined) params.set('before_sequence', String(opts.beforeSequence));
    return request<SearchMessagesResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/messages/search?${params.toString()}`,
      opts?.signal ? { signal: opts.signal } : {},
    );
  },
  toggleMessageReaction(
    sessionId: string,
    messageId: string,
    emoji: string,
  ): Promise<ToggleReactionResponse> {
    return request<ToggleReactionResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/reactions`,
      jsonInit('POST', { emoji }),
    );
  },
  mediaPreviewUrl(sessionId: string, evidenceId: string): string {
    return `/v1/sessions/${encodeURIComponent(sessionId)}/media/${encodeURIComponent(evidenceId)}/preview`;
  },
  setGroupReplyLimit(sessionId: string, maxParts: number | null): Promise<{ max_parts: number | null }> {
    return request(`/v1/sessions/${encodeURIComponent(sessionId)}/group-reply-limit`, {
      ...jsonInit('PUT', { max_parts: maxParts }),
    });
  },
  moveSession(sessionId: string, anchorId: string, before: boolean): Promise<void> {
    return request<void>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/move`,
      jsonInit('POST', { anchor_id: anchorId, before }),
    );
  },
  /**
   * 一段会话历史（`before_sequence` = 严格早于该 `sequence`）。
   *
   * 后端 `list_messages` 早就支持这个游标，前端一直只取固定 200 条——
   * 于是"往上翻旧消息"根本没有第二页可翻。游标而不是 offset：消息是**追加**
   * 的，offset 会随新消息漂移，游标不会（同一页永远同一批 `sequence`）。
   */
  messages(
    sessionId: string,
    limit = 200,
    beforeSequence?: number | null,
    afterSequence?: number,
    recallFromSequence?: number,
  ): Promise<MessagesResponse> {
    const query = new URLSearchParams({ limit: String(limit) });
    if (beforeSequence != null) query.set('before_sequence', String(beforeSequence));
    if (afterSequence != null) query.set('after_sequence', String(afterSequence));
    if (recallFromSequence != null) query.set('recall_from_sequence', String(recallFromSequence));
    return request<MessagesResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/messages?${query.toString()}`,
    );
  },
  /**
   * 她这次回复时**完整看到的东西**（系统提示词、记忆、历史、用户输入…）。
   *
   * 只有消息所有者能读；不是自己的消息、消息不存在、快照已过保留期都由
   * 服务端决定，前端不按本地字段猜。404 在界面上的落点是「这次没有记录」，
   * 不是空白内容——见 `PromptDrawer.tsx` 的三态映射。
   */
  messagePrompt(messageId: string): Promise<PromptSnapshotOut> {
    return request<PromptSnapshotOut>(
      `/v1/messages/${encodeURIComponent(messageId)}/prompt`,
    );
  },

  /* ------------------------------------------------------- 她提议的撤回 */
  /**
   * 她提议撤回、还没被处理的那些（后端只回 `state='proposed'`）。
   *
   * 用途是"刷新页面后把没处理完的提议找回来"：流式事件只在一轮结束时给一次，
   * 关掉标签页就再也看不到了，而提议本身还挂在库里等着人确认。
   *
   * 失败**不该影响聊天**：调用方自己 catch 成"这块暂时读不到"。
   */
  async recallProposals(sessionId: string): Promise<{
    items: RecallProposal[];
    /** 服务端"现在"（HTTP Date 头）；null = 拿不到，调用方自己决定保守程度。 */
    serverNowMs: number | null;
  }> {
    const response = await requestResponse(
      `/v1/sessions/${encodeURIComponent(sessionId)}/recall-proposals`,
    );
    const items = (await response.json()) as RecallProposal[];
    return { items, serverNowMs: serverNowMsFromResponse(response) };
  },
  /**
   * 用户点「撤回」→ 这时才真的执行（后端用 `confirmed=True` 调同一个工具）。
   *
   * 返回的是**执行结果**而不是"提议状态"：`state` 可能是 `expired`
   * （超过平台窗口）、`unsupported`（这个渠道不支持）、`uncertain`
   * （没拿到回执）——三者的界面文案不同，不能一律说"已撤回"。
   */
  confirmRecall(sessionId: string, proposalId: string): Promise<RecallResult> {
    return request<RecallResult>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/recall-proposals/${encodeURIComponent(proposalId)}/confirm`,
      { method: 'POST' },
    );
  },
  /** 用户点「算了」：只把提议标成 declined，不发任何平台动作（204）。 */
  declineRecall(sessionId: string, proposalId: string): Promise<void> {
    return request<void>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/recall-proposals/${encodeURIComponent(proposalId)}/decline`,
      { method: 'POST' },
    );
  },

  getSession(sessionId: string): Promise<SessionRecord> {
    return request<SessionRecord>(`/v1/sessions/${encodeURIComponent(sessionId)}`);
  },

  shareMessage(target: string, selection: {
    client_message_id: string; source_window_id: string; source_message_id: string;
    format: 'original' | 'public_link'; attachment_evidence_id?: string; public_url?: string;
  }) {
    return request<{ state: 'sent' | 'draft' | 'queued' | 'uncertain' | 'failed' }>(
      `/v1/sessions/${encodeURIComponent(target)}/share`, jsonInit('POST', selection),
    );
  },

  sendPlatformMessage(sessionId: string, clientMessageId: string, text: string, options?: SendTurnOptions) {
    return request<{ state: 'sent' | 'failed' | 'uncertain'; message_id: string | null; detail: string | null }>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/send`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          client_message_id: clientMessageId, text,
          reply_to_message_id: options?.replyToMessageId || null,
          attachment_evidence_ids: options?.attachmentEvidenceIds ?? [],
          sticker_id: options?.stickerId || null,
        }),
      },
    );
  },

  /* ------------------------------------------------------------ 轮次 */
  sendTurn(
    sessionId: string,
    clientTurnId: string,
    text: string,
    signal: AbortSignal,
    options?: SendTurnOptions,
  ) {
    const body: Record<string, unknown> = { client_turn_id: clientTurnId, text };
    if (options?.videoObservationId) body.video_observation_id = options.videoObservationId;
    if (options?.replyToMessageId) body.reply_to_message_id = options.replyToMessageId;
    if (options?.attachmentEvidenceIds && options.attachmentEvidenceIds.length > 0) {
      body.attachment_evidence_ids = options.attachmentEvidenceIds;
    }
    if (options?.voiceCall) body.voice_call = true;
    if (options?.stickerId) body.sticker_id = options.stickerId;
    return postStream(
      `/v1/sessions/${encodeURIComponent(sessionId)}/turns`,
      body,
      signal,
    );
  },
  retryTurn(turnId: string, signal: AbortSignal, attempt: number | null = null) {
    const query = attempt === null ? '' : `?attempt=${attempt}`;
    return postStream(`/v1/turns/${encodeURIComponent(turnId)}/retry${query}`, null, signal);
  },
  /**
   * `GET /v1/turns/{id}/resume`：断线续传（SSE，一次性回放到此刻为止）。
   *
   * `since` 是已拿到的最后一段续传序号（实时流的 delta 不带序号，第一次传 0）；
   * `attempt` 缺省时服务端用当前尝试，之后应固定为第一次续传报回的那个。
   */
  resumeTurn(turnId: string, since: number, attempt: number | null, signal: AbortSignal) {
    const query = new URLSearchParams({ since: String(Math.max(0, Math.trunc(since))) });
    if (attempt !== null) query.set('attempt', String(attempt));
    return openStream(`/v1/turns/${encodeURIComponent(turnId)}/resume?${query.toString()}`, {
      method: 'GET',
      headers: { Accept: 'text/event-stream' },
      signal,
    });
  },
  stopTurn(turnId: string, attempt: number | null = null): Promise<StopResponse & { attempt?: number }> {
    const query = attempt === null ? '' : `?attempt=${attempt}`;
    return request<StopResponse>(`/v1/turns/${encodeURIComponent(turnId)}/stop${query}`, {
      method: 'POST',
    });
  },

  /* ------------------------------------------------------------ 设置 */
  saveModels(payload: ModelPatch & { expected_revision: number }): Promise<{ published_revision: number }> {
    return request('/v1/settings/models', jsonInit('PUT', payload));
  },
  settingsConfig(): Promise<SettingsConfig> {
    return request<SettingsConfig>('/v1/settings/config');
  },
  /**
   * 上传一段**参考音频**，返回可以填进 `dialogue.voice.reference_asset_id` 的 id。
   *
   * `POST /v1/settings/speech/voice-reference`（`routes/settings.py:1947`）。
   *
   * 三件事**不要**改：
   *
   * 1. 表单字段名是 **`upload`**（后端签名 `upload: UploadFile = File(...)`）。
   *    换个名字后端收不到，报的是 422「字段缺失」，看起来像"文件不合法"。
   * 2. **不设 `Content-Type`**：`multipart/form-data` 的 boundary 必须由浏览器
   *    生成。手写这个头会让 boundary 对不上，服务端解析出 0 字节 → 422
   *    `voice_reference_empty`。
   * 3. 文件名只作提示：后端**一次都不用** `upload.filename`（它只可能是
   *    `../../etc/passwd` 这类东西），容器按字节头嗅探。
   *
   * 失败形状（`error.detail` 是稳定原因码，界面按它给人话）：413
   * `voice_reference_too_large` / 422 `voice_reference_empty` /
   * 422 `voice_reference_invalid_audio` / 403 `not_owner` / 403 `bad_origin`。
   */
  uploadVoiceReference(file: File | Blob, filename = 'voice-reference'): Promise<VoiceReferenceUpload> {
    const form = new FormData();
    // 第三个参数是文件名：只影响后端日志之外的表象，判定全看字节。
    form.append('upload', file, file instanceof File ? file.name : filename);
    return request<VoiceReferenceUpload>('/v1/settings/speech/voice-reference', {
      method: 'POST',
      body: form,
    });
  },
  /**
   * 接入器（渠道）的配置 + 诊断（`GET /v1/settings/connectors`，v2）。
   *
   * 值落在 DB 覆盖层（容器根目录只读，写不了 `.env`）。这条读端点里**没有**
   * 密钥值：`kind==='secret'` 的字段连值都不进视图对象，只有 `configured`
   * 与（owner 才有的）`preview`。
   *
   * `instanceId` 走 **query 参数**：不给就是默认实例（升级前的行为）。给了
   * 就必须存在且未软删，否则 404 / 409——**不静默回退默认实例**。
   *
   * 注意这条端点的响应契约里目前**没有**回显实际读取的实例，所以调用方拿到
   * 一份 body 后**无法自证**它属于 `instanceId`。需要这个保证的地方必须自己
   * 标出来（见 `ConnectorInstances.tsx` 的 `viewMatches`），不要把"我传了参数"
   * 当成"我拿到了那一份"。
   */
  connectors(instanceId?: string | null): Promise<ConnectorsResponse> {
    const query =
      instanceId === undefined || instanceId === null || instanceId === ''
        ? ''
        : `?instance_id=${encodeURIComponent(instanceId)}`;
    return request<ConnectorsResponse>(`/v1/settings/connectors${query}`);
  },
  /**
   * 某个接入器下的实例（`GET /v1/settings/connectors/{scope}/instances`）。
   *
   * 默认**不含已软删的**（`include_deleted` 只给"查历史配置"那条路径用）。
   * **全新部署返回的是空列表**，而且默认实例也还不存在——后端只在
   * 保存配置（不带 `instance_id`）时才 `ensure_default` 补建它。
   * 所以空列表必须在页面上有一个"新建第一个实例"的入口，不能当作错误。
   */
  onebotRecovery(instanceId: string): Promise<{
    enabled: boolean; epoch: number; mode?: 'ordinary' | 'receive_only' | 'paused_bound';
    replies_enabled?: boolean | null; normal_live_group_ingress?: boolean;
    intake?: import('./types').GroupIntake | null;
    events?: Array<{ event_id: string; state: string; reason: string | null; received_at: string;
      epoch: number; message_id: string | null }>;
    reverse_ws?: {
      clients: number; normal_group_verified?: boolean;
      listener_history?: {last_private_frame_at?: string | null; last_group_frame_at?: string | null;
        last_recovery_rejection_at?: string | null; last_recovery_reason?: string | null};
      current_binding: { clients: number; last_group_frame_at?: string | null; last_private_frame_at?: string | null;
        last_recovery_rejection_at?: string | null; last_recovery_reason?: string | null };
    } | null;
  }> {
    return request(`/v1/onebot/instances/${encodeURIComponent(instanceId)}/recovery`);
  },
  changeOnebotIntake(instanceId: string, epoch: number, revision: number, action: import('./types').IntakeAction):
      Promise<{revision: number; epoch: number; requested: boolean}> {
    return request(`/v1/onebot/instances/${encodeURIComponent(instanceId)}/recovery/intake`,
      jsonInit('PUT', { expected_epoch: epoch, expected_revision: revision, action }));
  },
  bindOnebotRecovery(instanceId: string, epoch: number): Promise<{ epoch: number }> {
    return request(`/v1/onebot/instances/${encodeURIComponent(instanceId)}/recovery/binding`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_epoch: epoch }),
    });
  },
  connectorInstances(scope: string): Promise<ConnectorInstancesResponse> {
    return request<ConnectorInstancesResponse>(
      `/v1/settings/connectors/${encodeURIComponent(scope)}/instances`,
    );
  },
  /**
   * 新建实例（`POST .../instances`，201）。**真的建行**：返回的 `instance_id`
   * 随后就能拿去 `saveConnectorConfig`。
   *
   * 不传 `instance_id` 时由后端按显示名派生（中文名派生不出时用 `i-<hex>`），
   * **不在这里猜**：派生规则只有一份，猜错就会建出两个"同名"实例。
   * 同 scope 下显示名重复 → 409 `duplicate_display_name`。
   */
  createConnectorInstance(
    scope: string,
    body: { display_name: string; enabled?: boolean },
  ): Promise<ConnectorInstanceResponse> {
    return request<ConnectorInstanceResponse>(
      `/v1/settings/connectors/${encodeURIComponent(scope)}/instances`,
      jsonInit('POST', body),
    );
  },
  /** 改显示名（身份不变，`instance_id` 一个字都不动）。 */
  renameConnectorInstance(
    scope: string,
    instanceId: string,
    displayName: string,
  ): Promise<ConnectorInstanceResponse> {
    return request<ConnectorInstanceResponse>(
      `${connectorInstancePath(scope, instanceId)}`,
      jsonInit('PUT', { display_name: displayName }),
    );
  },
  /** 启用/停用。停用**不动**已保存的配置与修订链。 */
  setConnectorInstanceEnabled(
    scope: string,
    instanceId: string,
    enabled: boolean,
    generation?: number,
  ): Promise<ConnectorInstanceResponse> {
    const init = jsonInit('PUT', { enabled });
    if (generation !== undefined) init.headers = { ...init.headers, 'If-Match': String(generation) };
    return request<ConnectorInstanceResponse>(
      `${connectorInstancePath(scope, instanceId)}/enabled`,
      init,
    );
  },
  /**
   * **软删**（置 `deleted_at`）：修订链与审计留着可查，名字从选择器里消失。
   *
   * 默认实例删不得（后端 409 `default_instance_protected`）——前端用列表里的
   * `deletable` 先把按钮置灰，别让用户点了才看到错误。
   */
  deleteConnectorInstance(
    scope: string,
    instanceId: string,
    generation?: number,
  ): Promise<ConnectorInstanceResponse> {
    return request<ConnectorInstanceResponse>(connectorInstancePath(scope, instanceId), {
      method: 'DELETE',
      headers: generation === undefined ? undefined : { 'If-Match': String(generation) },
    });
  },
  onebotTransport(instanceId: string, signal: AbortSignal): Promise<OneBotTransport> {
    return request(`/v1/onebot/instances/${encodeURIComponent(instanceId)}/transport`, { signal, cache: 'no-store' });
  },
  checkOnebotMigration(
    instanceId: string,
    target: 'reverse_ws' | 'forward_ws',
    listener: OneBotListener,
    generation: number,
  ): Promise<OneBotCheck> {
    return request(`/v1/onebot/instances/${encodeURIComponent(instanceId)}/transport/check`,
      jsonInit('POST', { target_mode: target, listener, expected_generation: generation }));
  },
  /**
   * 保存某个接入器**某个实例**的配置并**立刻尝试生效**（`settings.py:830-1080`）。
   *
   * `ifMatch` 是卡片上的 `generation`：并发保存只有一个赢家，输了拿 409。
   * **202 不等于"已生效"**——终态看返回的 `state`，`rolled_back` 是失败。
   *
   * `instanceId` 是 **query 参数**（后端签名里 `instance_id: str | None = None`），
   * 不是 body 里的键：body 是 `ConnectorChangeBody`，多塞一个 `instance_id`
   * 只有被 pydantic 丢掉和被当成字段两种结局，两种都不是"指定了实例"。
   *
   * 不给 `instanceId` 时**必须**保持升级前那条路径（落到默认实例、默认实例
   * 不存在时后端补建）。给了就必须真的存在且未软删：后端**不会**静默退回默认
   * 实例——否则"保存到实例 B"会变成"覆盖了默认实例"，而写入方拿到的是一份
   * 正常的 202。404 `instance_not_found` / 409 `instance_deleted` 如实上抛。
   *
   * 422/409 的响应体里带 `error.field`（哪个键错了），用
   * `connectorErrorField()` 取；非写路径的错误永远返回 null。
   */
  async saveConnectorConfig(
    scope: string,
    change: ConnectorChangeRequest,
    ifMatch: number,
    instanceId?: string | null,
  ): Promise<ConnectorChangeResult> {
    const path = `/v1/settings/connectors/${encodeURIComponent(scope)}`;
    const query =
      instanceId === undefined || instanceId === null || instanceId === ''
        ? ''
        : `?instance_id=${encodeURIComponent(instanceId)}`;
    let response: Response;
    try {
      response = await fetch(`${path}${query}`, {
        method: 'PUT',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          // 后端接受不带引号的整数，也会 strip 掉引号（settings.py:878-889）。
          'If-Match': String(ifMatch),
        },
        body: JSON.stringify(change),
      });
    } catch (cause) {
      throw new ApiError(
        0,
        'network_error',
        '无法连接服务端，请确认后端已启动或网络可用',
        true,
        cause instanceof Error ? cause.message : null,
      );
    }
    if (response.status === 401) {
      unauthorizedHandler?.();
      throw await parseErrorResponse(response);
    }
    if (!response.ok) throw await connectorWriteError(response);
    return (await response.json()) as ConnectorChangeResult;
  },
  /**
   * 把三个 scope 的覆盖**全部清空**（回退到 env / 默认）。
   *
   * 一个操作跟踪三个 scope，全部成功才算成功；任一 scope 重建失败会保留原
   * active——所以 `ok:false` 必须如实展示，不能说成"已恢复默认"。
   */
  resetConnectorConfig(): Promise<ConnectorResetResponse> {
    return request<ConnectorResetResponse>('/v1/settings/connectors/reset', {
      method: 'POST',
    });
  },
  saveDraft(payload: {
    providers?: ProviderDraftInput[];
    profiles?: ProfileDraftInput[];
    slots?: SlotDraftInput[];
    test_mode?: boolean;
    log_access_denials?: boolean;
    memory?: Partial<MemoryPolicy>;
    life?: Partial<LifePolicy>;
    dialogue?: Partial<DialoguePolicy>;
    note?: string;
  }): Promise<DraftResponse> {
    return request<DraftResponse>('/v1/settings/draft', jsonInit('PUT', payload));
  },
  /**
   * 按**草稿**算每个职责的生效模型。**只算不写**。
   *
   * 界面上的「实际生效」列靠它：改了下拉还没保存，那一列要立刻跟着变。
   * 但回退规则**不在浏览器里实现**——服务端用与保存完全相同的合并 + 解析
   * 跑一遍，前端只显示结论。各算一次迟早不一致，而那种不一致查不出来。
   */
  settingsResolve(payload: ModelPatch & { slots?: SlotDraftInput[] }): Promise<ResolveResponse> {
    return request<ResolveResponse>('/v1/settings/resolve', jsonInit('POST', payload));
  },
  /**
   * 「快速配置」的二次确认：把每个职责指回它自己的槽位会发生什么。
   *
   * 返回的 `profiles` 就是点确认后要写入的那份草稿，**不要在浏览器里再拼一次**。
   */
  quickConfigPreview(payload: {
    providers?: ProviderDraftInput[];
    profiles?: ProfileDraftInput[];
    slots?: SlotDraftInput[];
    test_mode?: boolean;
  }): Promise<QuickConfigPreview> {
    return request<QuickConfigPreview>(
      '/v1/settings/quick-config/preview',
      jsonInit('POST', payload),
    );
  },
  publish(revision: number, expectedRevision?: number): Promise<{ published_revision: number }> {
    return request<{ published_revision: number }>(
      '/v1/settings/publish',
      jsonInit('POST', { revision, expected_revision: expectedRevision }),
    );
  },
  rollback(toRevision: number): Promise<{ published_revision: number }> {
    return request<{ published_revision: number }>(
      '/v1/settings/rollback',
      jsonInit('POST', { to_revision: toRevision }),
    );
  },
  async setSecret(providerId: string, secret: string): Promise<SecretStatus> {
    const status = await request<Omit<SecretStatus, 'has_secret'>>(
      `/v1/settings/providers/${encodeURIComponent(providerId)}/secret`,
      jsonInit('PUT', { secret }),
    );
    return { ...status, has_secret: true };
  },
  async deleteSecret(providerId: string): Promise<SecretStatus> {
    const status = await request<Pick<SecretStatus, 'provider_id' | 'has_secret'>>(
      `/v1/settings/providers/${encodeURIComponent(providerId)}/secret`,
      { method: 'DELETE' },
    );
    return { ...status, last4: '', fingerprint: '' };
  },
  probeProvider(providerId: string): Promise<ProbeResult> {
    return request<ProbeResult>(
      `/v1/settings/providers/${encodeURIComponent(providerId)}/probe`,
      { method: 'POST' },
    );
  },
  probeProviderModel(providerId: string, modelId: string): Promise<ProbeResult> {
    return request<ProbeResult>(
      `/v1/settings/providers/${encodeURIComponent(providerId)}/model-probe`,
      jsonInit('POST', { model_id: modelId }),
    );
  },
  /** 今日各供应商和职责的调用次数、token 用量与缓存命中率。 */
  settingsUsage(): Promise<{
    day: string | null;
    total_tokens?: number | null;
    shared_daily_limit?: number | null;
    total_estimated?: boolean | null;
    usage: Record<string, ProviderUsage>;
    profile_usage?: ProfileUsage[] | null;
    limits: Record<string, number | null>;
  }> {
    return request('/v1/settings/usage');
  },
  /** 最近调用健康度：键是 `provider_id/model_id`，不含错误原文。 */
  settingsHealth(): Promise<ModelHealthResponse> {
    return request<ModelHealthResponse>('/v1/settings/health');
  },

  /* ------------------------------------------------------------ 媒体 */
  /** 上传一张图片。返回的 evidence_id 挂在当前会话上，她下一轮就能看到。 */
  uploadMedia(sessionId: string, file: File): Promise<MediaUploadResponse> {
    const form = new FormData();
    form.append('upload', file);
    // **不要**手写 Content-Type：multipart 的 boundary 由浏览器生成，
    // 自己设会把 boundary 弄丢，服务端解析失败。
    return request<MediaUploadResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/media`,
      { method: 'POST', body: form },
    );
  },

  /* ------------------------------------------------------------ 生活 */
  activity(): Promise<ActivityResponse> {
    return request<ActivityResponse>('/v1/activity');
  },
  activityNotices(id: string): Promise<{ notices: import('./types').ActivityNotice[] }> {
    return request(`/v1/activity/${encodeURIComponent(id)}/notices`);
  },
  amendActivity(id: string, notice: string | null, change: {not_before: string} | {cancel: true} | {reassess: true}): Promise<unknown> {
    const path = notice === null ? 'schedule' : `notices/${encodeURIComponent(notice)}`;
    return request(`/v1/activity/${encodeURIComponent(id)}/${path}`, {
      method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(change),
    });
  },
  goals(): Promise<GoalsResponse> {
    return request<GoalsResponse>('/v1/goals');
  },
  proactive(): Promise<ProactiveResponse> {
    return request<ProactiveResponse>('/v1/proactive');
  },

  cancelProactiveShare(id: string): Promise<{ opportunity_id: string; state: string }> {
    return request(`/v1/proactive/${encodeURIComponent(id)}`, { method: 'DELETE' });
  },
  /**
   * 一天的**只读**生活时间轴（`GET /v1/life/timeline`）。
   *
   * 不传 `date` = 服务端按**登录者时区**的今天。前端不自己算"今天"：
   * 同一个请求在两台机器上会落到两个日期（见 docs/API-WEB-V1.md §11.1）。
   * 这个端点不生成、不重排、不调模型，读到的就是库里的投影。
   */
  lifeTimeline(date?: string): Promise<LifeTimelineOut> {
    const query = date ? `?date=${encodeURIComponent(date)}` : '';
    return request<LifeTimelineOut>(`/v1/life/timeline${query}`);
  },
  lifeCalendar(month?: string): Promise<LifeCalendar> {
    return request('/v1/life/calendar' + (month ? '?month=' + encodeURIComponent(month) : ''));
  },

  previewLifeSchedule(body: ScheduleCommand): Promise<SchedulePreview> {
    return request('/v1/life/calendar/schedules/preview', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
  },

  applyLifeSchedule(body: ScheduleCommand & { preview_token: string }): Promise<ScheduleReceipt> {
    return request('/v1/life/calendar/schedules/apply', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
  },

  writeLifeCalendar(body: CalendarWrite, id?: string): Promise<{ id: string }> {
    return request('/v1/life/calendar' + (id ? '/' + encodeURIComponent(id) : ''), {
      method: id ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  },

  removeLifeCalendar(entry: CalendarEntry): Promise<{ id: string }> {
    return request('/v1/life/calendar/' + entry.kind + '/' + encodeURIComponent(entry.id) +
      '?revision=' + entry.revision, { method: 'DELETE' });
  },

  lifeCalendarException(
    id: string,
    day: string,
    body: { action: 'skip' | 'override' | 'restore'; revision: number; start_minute?: number; end_minute?: number },
  ): Promise<{ id: string }> {
    return request('/v1/life/calendar/weekly/' + encodeURIComponent(id) + '/' + encodeURIComponent(day), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  },
  /**
   * 手动生成某一天的日程（owner only，`POST /v1/life/outline-jobs`）。
   *
   * **`plan_day` 必须来自时间轴的 `plan_day`**：那是角色计划日。按浏览器
   * 时区算"今天"在跨日附近会落到另一个日期，后端只会回 422。
   *
   * 202 = 已入队（不是已生成）：拿 `job_id` 去轮询；200 = 已经生成过、
   * 这次什么都没做（`state=unchanged`）。失败码由调用方翻译成人话。
   */
  createOutlineJob(body: {
    plan_day: string;
    intent?: 'generate' | 'review';
    expected_revision?: number;
    expected_timezone?: string;
    force: boolean;
    request_id: string;
  }): Promise<OutlineJobOut> {
    return request<OutlineJobOut>('/v1/life/outline-jobs', jsonInit('POST', body));
  },
  /** 按作业 id 读生成进度（终态后调用方重读时间轴）。 */
  outlineJob(jobId: string): Promise<OutlineJobOut> {
    return request<OutlineJobOut>(`/v1/life/outline-jobs/${encodeURIComponent(jobId)}`);
  },

  /** 接口按当前登录人过滤，管理员也只管理自己的记录。 */
  personalCommitments(): Promise<{commitments: PersonalCommitment[]}> {
    return request('/v1/commitments?state=all');
  },
  rescheduleCommitment(item: PersonalCommitment, dueAt: string): Promise<{commitment_id: string; due_at: string}> {
    return request('/v1/commitments/' + encodeURIComponent(item.commitment_id) + '/reschedule',
      jsonInit('POST', {expected_due_at: item.due_at, due_at: dueAt}));
  },
  cancelCommitment(item: PersonalCommitment): Promise<{commitment_id: string; state: string}> {
    return request('/v1/commitments/' + encodeURIComponent(item.commitment_id) + '/cancel',
      jsonInit('POST', {expected_due_at: item.due_at}));
  },

  /* ------------------------------------------------ 设置分类法与授权 */
  /** 分类法是导航的唯一来源；前端不自己抄类名。 */
  taxonomy(): Promise<TaxonomyResponse> {
    return request<TaxonomyResponse>('/v1/settings/taxonomy');
  },
  /**
   * 用户自己的偏好（当前只有时区）。
   *
   * **不进 `/settings/draft`**：时区是用户的事实，不是配置修订；跟发布/回滚
   * 绑定会让"改个时区"变成一次部署动作。
   */
  userPreferences(): Promise<UserPreferencesResponse> {
    return request<UserPreferencesResponse>('/v1/settings/preferences');
  },
  /**
   * 写时区。传空串 = 清掉偏好，回退到环境变量/默认值。
   *
   * 非法 IANA 名由服务端拒绝（400 `invalid_request`），前端**不自己维护
   * 时区清单**：那份清单一定会过期，而服务端有 tzdata。
   */
  setTimezone(timezone: string): Promise<UserPreferencesResponse> {
    return request<UserPreferencesResponse>(
      '/v1/settings/preferences',
      jsonInit('PUT', { timezone }),
    );
  },
  /**
   * 改"怎么看视频"（用户偏好，**不在模型页**）。
   *
   * 与 {@link setTimezone} 共用一条 PUT：两者都是 `user_preferences` 的一列，
   * 分开两个端点只会让"保存一半"变得可能。
   */
  setVideoMode(videoMode: VideoMode): Promise<UserPreferencesResponse> {
    return request<UserPreferencesResponse>(
      '/v1/settings/preferences',
      jsonInit('PUT', { video_mode: videoMode }),
    );
  },
  consents(): Promise<ConsentsResponse> {
    return request<ConsentsResponse>('/v1/consents');
  },
  setConsent(body: ConsentUpdate): Promise<{ scope: string; granted: boolean; revision: number }> {
    return request('/v1/consents', jsonInit('PUT', body));
  },

  /* ------------------------------------------------------------ 多用户与账号 */
  /**
   * 一页关系（默认 50 条）。**必须看 `has_more`**：这个列表天然无界
   * （群里见到的每个人都有一行），一次全取会让页面卡死。
   *
   * `q` 由**服务端**筛选（昵称 / subject_id / 账号外部 id）；前端不做本地过滤，
   * 否则"只搜当前页"会骗人。
   */
  subjects(query: SubjectsQuery = {}, signal?: AbortSignal): Promise<SubjectsResponse> {
    const params = new URLSearchParams();
    if (query.limit !== undefined) params.set('limit', String(query.limit));
    if (query.offset !== undefined) params.set('offset', String(query.offset));
    const q = query.q?.trim();
    if (q) params.set('q', q);
    const suffix = params.toString();
    return request<SubjectsResponse>(
      `/v1/accounts/subjects${suffix ? `?${suffix}` : ''}`,
      signal ? { signal } : {},
    );
  },
  subjectDetails<K extends SubjectDetailSection>(
    subjectId: string,
    section: K,
    cursor: string | null,
    signal?: AbortSignal,
  ): Promise<SubjectDetailPage<SubjectDetailItems[K]>> {
    const params = new URLSearchParams({ section });
    if (cursor) params.set('cursor', cursor);
    return request<SubjectDetailPage<SubjectDetailItems[K]>>(
      `/v1/accounts/subjects/${encodeURIComponent(subjectId)}/details?${params}`,
      { signal, cache: 'no-store' },
    );
  },
  subjectImpact(source: string, target: string | null, signal: AbortSignal): Promise<SubjectChangeImpact> {
    const query = target ? '?target_id=' + encodeURIComponent(target) : '';
    return request('/v1/accounts/subjects/' + encodeURIComponent(source) + '/impact' + query, {
      signal, cache: 'no-store',
    });
  },
  mergeSubjects(body: { source_id: string; target_id: string }, revision: string): Promise<MergeResult> {
    const init = jsonInit('POST', body);
    init.headers = { ...init.headers, 'If-Match': '"' + revision + '"' };
    return request<MergeResult>('/v1/accounts/subjects/merge', init);
  },
  async relationshipGroups(signal: AbortSignal): Promise<RelationshipGroup[]> {
    const groups: RelationshipGroup[] = [];
    let cursor = '';
    do {
      const page: { items: RelationshipGroup[]; next: string | null } = await request(
        '/v1/relationship/groups' + (cursor ? '?after=' + encodeURIComponent(cursor) : ''),
        { signal, cache: 'no-store' },
      );
      groups.push(...page.items);
      cursor = page.next ?? '';
    } while (cursor);
    return groups;
  },
  relationshipSetting(kind: RelationshipKind, id: string, signal: AbortSignal): Promise<RelationshipSetting> {
    return request(`/v1/relationship/settings/${kind}/${encodeURIComponent(id)}`, { signal, cache: 'no-store' });
  },
  saveRelationshipSetting(kind: RelationshipKind, id: string, body: Omit<RelationshipSetting, 'legacy'>): Promise<RelationshipSetting> {
    return request(`/v1/relationship/settings/${kind}/${encodeURIComponent(id)}`, jsonInit('PUT', body));
  },
  naturalPersonProfile(subjectId: string, signal?: AbortSignal): Promise<NaturalPersonProfile> {
    return request<NaturalPersonProfile>(`/v1/accounts/subjects/${encodeURIComponent(subjectId)}/profile`,
      { signal, cache: 'no-store' });
  },
  updateNaturalPersonProfile(subjectId: string, body: NaturalPersonUpdate): Promise<NaturalPersonProfile> {
    return request<NaturalPersonProfile>(`/v1/accounts/subjects/${encodeURIComponent(subjectId)}/profile`,
      jsonInit('PATCH', body));
  },
  renameSubject(subjectId: string, displayName: string): Promise<{ subject_id: string; display_name: string }> {
    return request<{ subject_id: string; display_name: string }>(
      `/v1/accounts/subjects/${encodeURIComponent(subjectId)}`,
      jsonInit('PATCH', { display_name: displayName }),
    );
  },
  unmergeSubject(sourceId: string, revision: string): Promise<UnmergeResult> {
    const init = jsonInit('POST', {});
    init.headers = { ...init.headers, 'If-Match': '"' + revision + '"' };
    return request<UnmergeResult>(`/v1/accounts/subjects/${encodeURIComponent(sourceId)}/unmerge`, init);
  },

  /* ------------------------------------------------------------ 关于与版本 */
  version(): Promise<VersionInfo> {
    return request<VersionInfo>('/v1/version');
  },
  /**
   * 镜像更新卡片（四态）：只读快照，`no-store`。
   *
   * 后端做白名单投影；前端不解析目录、不拼摘要、不比较版本。
   */
  imageUpdate(signal?: AbortSignal): Promise<ImageUpdateV2> {
    return request<ImageUpdateV2>('/v1/version/image-update', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },
  /**
   * 触发一次**真正的按需检查**：后端只把请求原子写进 requests 目录，更新器认领后
   * 重新取目录、解析摘要，结果落回 `status.json`。回执只表示已写入（200/201/202），
   * 是否检查完还要重读 {@link imageUpdate} 看 `checked_at`。
   */
  imageUpdateCheck(requestId: string): Promise<ImageUpdateCheckAck> {
    return request<ImageUpdateCheckAck>(
      '/v1/version/image-update-checks',
      jsonInit('POST', { request_id: requestId }),
    );
  },
  /**
   * 提交一次镜像更新请求。自定义头 X-Ling-Update 是后端的防误触标记；
   * 浏览器会自动带上 Origin，服务端据此做同源校验。
   */
  requestImageUpdate(body: ImageUpdateSubmission): Promise<ImageUpdateSubmissionAck> {
    return request<ImageUpdateSubmissionAck>('/v1/version/image-update-requests', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Ling-Update': '1' },
      body: JSON.stringify(body),
    });
  },
  gitUpdate(signal?: AbortSignal): Promise<GitUpdateView> {
    return request<GitUpdateView>('/v1/version/git-update', { cache: 'no-store', signal });
  },
  configureGitUpdate(body: GitSettingsRequest, signal?: AbortSignal): Promise<{ queued: true }> {
    return request<{ queued: true }>('/v1/version/git-update-settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Ling-Update': '1' },
      body: JSON.stringify(body),
      signal,
    });
  },
  requestGitUpdate(body: GitUpdateRequest, signal?: AbortSignal): Promise<{ queued: boolean; task_id?: string }> {
    return request<{ queued: boolean; task_id?: string }>('/v1/version/git-update-requests', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Ling-Update': '1' },
      body: JSON.stringify(body),
      signal,
    });
  },
  /** 手动触发的只读检查；不下载、不应用更新。 */
  checkRelease(): Promise<ReleaseCheck> {
    return request<ReleaseCheck>('/v1/version/check-release');
  },
  /** 只读的更新通道状态；不创建任务。 */
  updateStatus(signal?: AbortSignal): Promise<UpdateStatus> {
    return request<UpdateStatus>('/v1/version/update', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },
  /**
   * 创建一次更新请求。自定义头 X-Ling-Update 是后端的防误触标记；
   * 浏览器会自动带上 Origin，服务端据此做同源校验。
   */
  requestUpdate(body: UpdateRequest): Promise<UpdateJob> {
    return request<UpdateJob>('/v1/version/update-requests', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Ling-Update': '1' },
      body: JSON.stringify(body),
    });
  },

  /* ------------------------------------------------------------ 记忆
   *
   * 只调用 docs/API-WEB-V1.md §10 冻结的端点，外加
   * docs/ASTRBOT-MEMORY-IMPORT.md 定义的两个导入端点。刻意**没有**：
   * 单条详情（GET /v1/memory/{id} 不存在）、memory_episodes / 实体 / 向量 /
   * 检索日志的读取端点。
   */

  /**
   * 记忆列表（记忆库视图）。
   *
   * `include` 不传 = 只看现行记忆（未撤回且未归档）。
   *
   * `q` 是服务端搜索：记忆正文与经历摘要都查，多个词按空白分隔且都要出现。
   * `q` 只在 `view=library` 下合法，空白串按普通列表处理（这里不发，交给
   * 服务端把「没搜索」和「搜了空」当同一件事）。
   *
   * `source` 与 `offset` 都只在 `view=library` 下合法。服务端对 `offset`
   * 的规则是「单独出现且没有搜索词才 422」——有 `q` 或 `source` 任一即可。
   * 所以这里按「这个请求会不会翻页」决定发不发：有搜索词或来源时才发
   * `offset`（`0` 也照样发，让服务端回显页码口径）。
   */
  gistSource(item: GistDetail, position: number, signal: AbortSignal): Promise<GistSource> {
    return request(`/v1/memory/gists/${encodeURIComponent(item.id)}/source/${position}?revision=${item.revision}`,
      { cache: 'no-store', signal });
  },

  gistImpact(item: GistDetail, action: 'forget' | 'remove', position?: number):
      Promise<{ ticket: string; turns: number; events: number; shares: number }> {
    return request(`/v1/memory/gists/${encodeURIComponent(item.id)}/impact`,
      jsonInit('POST', { revision: item.revision, action, position }));
  },

  changeGist(item: GistDetail, change:
    | { action: 'correct'; title: string; gist: string }
    | { action: 'split'; pieces: Array<{ title: string; gist: string; sources: number[] }> }
    | { action: 'mute' | 'resume' | 'unmerge' }
    | { action: 'remove'; ticket: string }
    | { action: 'forget'; position: number; ticket: string },
  ): Promise<void> {
    return request(`/v1/memory/gists/${encodeURIComponent(item.id)}`,
      jsonInit('POST', { ...change, revision: item.revision }));
  },

  gistHistory(signal?: AbortSignal, windowId?: string): Promise<GistHistory> {
    return request('/v1/memory/gists/history' + importQuery(false, windowId), { cache: 'no-store', signal });
  },

  inspectImport(id: string, signal: AbortSignal, windowId?: string): Promise<ArchiveInspection> {
    return request('/v1/memory/gists/imports/' + encodeURIComponent(id) + importQuery(false, windowId),
      { cache: 'no-store', signal });
  },

  projectImport(id: string, windowId: string, scopeRef: string, modelRef?: string): Promise<ArchiveInspection> {
    return request('/v1/memory/gists/imports/' + encodeURIComponent(id), jsonInit('POST', {
      window_id: windowId, scope_ref: scopeRef,
      ...(modelRef ? { model_ref: modelRef, allow_model_transfer: true } : {}),
    }));
  },

  gistDetail(link: GistLink, signal: AbortSignal): Promise<GistDetail> {
    return request('/v1/memory/gists/' + encodeURIComponent(link.id) + '?revision=' + link.revision,
      { cache: 'no-store', signal });
  },

  controlHistory(action: 'start' | 'pause' | 'cancel' | 'resume', run?: string,
    selection: HistorySelection = {}): Promise<GistHistory> {
    return request('/v1/memory/gists/history', jsonInit('POST', { action, run, ...selection }));
  },

  comparableGists(item: GistDetail, q: string, signal: AbortSignal):
    Promise<{ items: (GistLink & {
      gist: string; review_state?: 'pending' | 'interrupted' | 'empty' | 'reviewed';
    })[]; model: ArchiveModel | null }> {
    const params = new URLSearchParams({ q, revision: String(item.revision), limit: '50' });
    return request(`/v1/memory/gists/${encodeURIComponent(item.id)}/review?${params}`, { cache: 'no-store', signal });
  },

  reviewGists(item: GistDetail, other: GistLink, modelRef: string): Promise<{ state: 'reviewed' | 'pending' }> {
    return request(`/v1/memory/gists/${encodeURIComponent(item.id)}/review`, jsonInit('POST', {
      revision: item.revision, other_id: other.id, other_revision: other.revision,
      model_ref: modelRef, allow_model_transfer: true,
    }));
  },

  retainGist(item: GistDetail, title: string, gist: string, ticket?: string):
      Promise<{ ticket?: string; turns?: number; events?: number; shares?: number; id?: string }> {
    return request(`/v1/memory/gists/${encodeURIComponent(item.id)}/retain`,
      jsonInit('POST', { revision: item.revision, title, gist, ticket }));
  },

  refreshGists(action: 'history' | 'retry'): Promise<{ queued: number }> {
    return request('/v1/memory/gists/refresh', jsonInit('POST', { action }));
  },

  listMemories(
    options: {
      limit?: number;
      include?: MemoryInclude | null;
      source?: MemoryImportSourceFilter | null;
      memoryId?: string;
      /** 按对象看：self 或实体 id；不传 = 全部对象。 */
      objectId?: string | null;
      conversationScope?: 'private' | 'group' | null;
      kind?: MemoryLibraryKind | null;
      /** 服务端搜索词；空白串与不传等价。 */
      q?: string | null;
      offset?: number;
      signal?: AbortSignal;
    } = {},
  ): Promise<MemoryListResponse> {
    const query = new URLSearchParams({ limit: String(options.limit ?? 50) });
    query.set('view', 'library');
    query.set('records', 'true');
    if (options.memoryId !== undefined) query.set('memory_id', options.memoryId);
    if (options.include) query.set('include', options.include);
    if (options.source) query.set('source', options.source);
    if (options.objectId) query.set('object_id', options.objectId);
    if (options.conversationScope) query.set('conversation_scope', options.conversationScope);
    if (options.kind) query.set('kind', options.kind);
    const search = (options.q ?? '').trim();
    if (search) query.set('q', search);
    if (search || options.source || options.objectId || options.conversationScope || options.kind) {
      query.set('offset', String(options.offset ?? 0));
    }
    return request<MemoryListResponse>(`/v1/memory?${query.toString()}`, {
      cache: 'no-store',
      ...(options.signal ? { signal: options.signal } : {}),
    });
  },

  /**
   * 记忆对象目录（按对象看）。
   *
   * 只返回至少一条现行记忆的对象；`self` 是本人视角的汇总项。
   */
  listMemoryObjects(signal?: AbortSignal): Promise<MemoryObjectList> {
    return request<MemoryObjectList>('/v1/memory/objects', { cache: 'no-store', ...(signal ? { signal } : {}) });
  },

  annotateMemoryObject(memoryId: string, input: MemoryObjectAnnotation): Promise<{ entity_id: string }> {
    return request(`/v1/memory/${encodeURIComponent(memoryId)}/objects`, jsonInit('POST', input));
  },

  /**
   * 预览一次 AstrBot 迁移文件（只读）。
   *
   * 请求体是**文件原始字节**：后端按这份字节算摘要，并用它签确认令牌。
   * 所以这里既不读成文本、也不做转码——`body: file` 就是原文；换成
   * `file.text()` 会让摘要对不上，确认时必然 `preview_invalid`。
   */
  previewMemoryImport(
    file: File, { signal, source, includeGroup, library, windowId, bindingId }: MemoryImportOptions = {},
  ): Promise<MemoryImportPreview | MemoryImportSourceChoices | MemoryBindingChoices> {
    const path = '/v1/memory/import/preview' + importQuery(includeGroup, windowId, bindingId);
    return request<MemoryImportPreview | MemoryImportSourceChoices | MemoryBindingChoices>(path, {
      method: 'POST',
      headers: memoryImportHeaders(source, library),
      body: file,
      ...(signal ? { signal } : {}),
    });
  },

  /**
   * 确认导入：带预览给的令牌，服务端重新核对同一份字节。
   *
   * 回包里 `imported` 可能与预览的 `accepted` 不同（确认时又到期的、并发
   * 已写入的都算重复），页面以这个值为准。
   */
  commitMemoryImport(file: File, token: string,
    { signal, source, includeGroup, library, windowId, bindingId }: MemoryImportOptions = {}): Promise<MemoryImportCommit> {
    const path = '/v1/memory/import/commit' + importQuery(includeGroup, windowId, bindingId);
    return request<MemoryImportCommit>(path, {
      method: 'POST',
      headers: { ...memoryImportHeaders(source, library), 'X-Ling-Import-Token': token },
      body: file,
      ...(signal ? { signal } : {}),
    });
  },

  pinMemoryMessage(windowId: string, messageId: string): Promise<{ memory_id: string; pinned: boolean }> {
    return request('/v1/memory/pin', jsonInit('POST', { window_id: windowId, message_id: messageId }));
  },

  readMemorySource(memoryId: string): Promise<ConversationMemorySource> {
    return request(`/v1/memory/${encodeURIComponent(memoryId)}/source`, { cache: 'no-store' });
  },

  readMemoryActivitySource(memoryId: string): Promise<MemoryActivitySource> {
    return request(`/v1/memory/${encodeURIComponent(memoryId)}/activity-source`);
  },

  setMemoryPin(memoryId: string, pinned: boolean): Promise<{ memory_id: string; pinned: boolean }> {
    return request(`/v1/memory/${encodeURIComponent(memoryId)}/pin`, jsonInit('PUT', { pinned }));
  },

  reflectionScopes(signal: AbortSignal): Promise<{ scopes: ReflectionScope[] }> {
    return request('/v1/relationship/reflections', { signal, cache: 'no-store' });
  },
  reflection(scopeId: string, signal: AbortSignal): Promise<RelationshipReflection> {
    return request(`/v1/relationship/reflections/${encodeURIComponent(scopeId)}`, { signal, cache: 'no-store' });
  },
  clearReflection(scopeId: string, revision: string): Promise<{ ok: boolean }> {
    return request(`/v1/relationship/reflections/${encodeURIComponent(scopeId)}?${new URLSearchParams({ revision })}`,
      { method: 'DELETE' });
  },
  forgetReflectionSource(scopeId: string, messageId: string, revision: string): Promise<{ ok: boolean }> {
    const path = `/v1/relationship/reflections/${encodeURIComponent(scopeId)}/sources/${encodeURIComponent(messageId)}`;
    return request(`${path}?${new URLSearchParams({ revision })}`, { method: 'DELETE' });
  },

  relationshipPreferences(): Promise<RelationshipPreferences> {
    return request('/v1/relationship/preferences');
  },

  setSharePause(paused: boolean): Promise<SharePause> {
    return request('/v1/relationship/preferences/pause', jsonInit('PUT', { paused }));
  },

  addTopicBoundary(text: string, proactiveOnly: boolean): Promise<RelationshipPreference> {
    return request('/v1/relationship/preferences/boundary', jsonInit('POST', { text, proactive_only: proactiveOnly }));
  },

  editRelationshipPreference(
    id: string, state: 'active' | 'disabled', text?: string, proactiveOnly?: boolean,
  ): Promise<RelationshipPreference> {
    return request(`/v1/relationship/preferences/${encodeURIComponent(id)}`,
      jsonInit('PATCH', { state, text, proactive_only: proactiveOnly }));
  },

  forgetMemorySource(memoryId: string): Promise<{ memory_id: string; forgotten: boolean }> {
    return request(`/v1/memory/${encodeURIComponent(memoryId)}/forget`, { method: 'POST' });
  },

  /** 撤回一条记忆：必填理由；重复撤回幂等。 */
  retractMemory(memoryId: string, reason: string): Promise<{ memory_id: string; retracted: boolean }> {
    return request(`/v1/memory/${encodeURIComponent(memoryId)}/retract`, jsonInit('POST', { reason }));
  },

  /** 纠正（supersede）：旧行被置撤回并指向新行，新行 `supersedes` 旧 id。 */
  supersedeMemory(
    memoryId: string,
    text: string,
    reason = '用户纠正',
  ): Promise<{ memory_id: string; supersedes: string }> {
    return request(
      `/v1/memory/${encodeURIComponent(memoryId)}/supersede`,
      jsonInit('POST', { text, reason }),
    );
  },

  /**
   * 遗忘全部（两段式的**请求阶段**）：真删当前 subject 的记忆与派生数据。
   *
   * 这个调用返回时物理删除**还没有做**——后台清理需要几秒到几分钟，进度走
   * `purgeStatus()`。返回里唯一能显示的是 `events_cancelled`（在途事件数），
   * 它**不是**"删掉了多少条记忆"，页面不许把它当计数用。
   *
   * 旧后端（两段式之前）只回 `{retracted}`（软清除的受影响行数）：这里如实
   * 透传，由页面识别并说明"这个后端还在软清除"，不假装已经真删。
   */
  forgetAllMemories(): Promise<ForgetResponse> {
    return request('/v1/memory/forget', { method: 'POST' });
  },

  /** 最近的清理记录：`{items: [...]}`，按时间倒序；没配信号 = 不取消。 */
  purgeStatus(signal?: AbortSignal): Promise<PurgeStatusResponse> {
    return request('/v1/memory/purge/status', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /**
   * 夜间回顾（`GET /v1/memory/sleep-review`）。
   *
   * 只返回**当前自然人**的回顾，身份由同源登录 Cookie 决定，所以这里不传
   * 任何 subject 参数——传了也只能是"我"，多一个参数只会让人以为可以看别人的。
   *
   * `cache: 'no-store'`：服务端每次重新验证来源，撤回/纠正/过期/失权的条目
   * 会消失。命中缓存等于把已经不该看的那句话继续展示出来。
   */
  sleepReviews(signal?: AbortSignal): Promise<SleepReviewsResponse> {
    return request<SleepReviewsResponse>('/v1/memory/sleep-review', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /* ------------------------------------------------------------ 记忆星图 */

  /**
   * 读取基于来源的记忆星图（`GET /v1/memory/graph`）。
   *
   * `cache: 'no-store'`：服务端在读取时复核来源可用性与 purging 状态，
   * 避免命中缓存而继续呈现已撤回或清理中的节点。
   */
  memoryGraph(query: MemoryGraphQuery = {}, signal?: AbortSignal): Promise<MemoryGraphResponse> {
    return readGraph<MemoryGraphResponse>(query, signal);
  },

  // Older servers ignore part and return the complete graph in the first response.
  memoryGraphEvents(query: MemoryGraphQuery, signal: AbortSignal) {
    return readGraph<MemoryGraphEvents | MemoryGraphResponse>(query, signal, 'events');
  },

  memoryGraphThemes(query: MemoryGraphQuery, signal: AbortSignal) {
    return readGraph<MemoryGraphThemes>(query, signal, 'themes');
  },

  /** 读取单个事件详情及来源列表（`GET /v1/memory/graph/events/{event_id}`）。 */
  memoryGraphEvent(eventId: string, signal?: AbortSignal): Promise<MemoryGraphEventDetail> {
    return request<MemoryGraphEventDetail>(
      `/v1/memory/graph/events/${encodeURIComponent(eventId)}`,
      {
        cache: 'no-store',
        ...(signal ? { signal } : {}),
      },
    );
  },

  /**
   * 读取单个主题详情、关联事件及来源（`GET /v1/memory/graph/themes/{theme_id}`）。
   * 主题的 `event_ids` 可能跨出当前分页，展开主题时应调用此接口取得完整内容。
   */
  memoryGraphTheme(
    themeId: string, signal?: AbortSignal, range: Pick<MemoryGraphQuery, 'from_at' | 'to_at'> & { include_sources?: boolean } = {},
  ): Promise<MemoryGraphThemeDetail> {
    const params = new URLSearchParams();
    if (range.from_at) params.set('from_at', range.from_at);
    if (range.to_at) params.set('to_at', range.to_at);
    if (range.include_sources === false) params.set('include_sources', 'false');
    return request<MemoryGraphThemeDetail>(
      `/v1/memory/graph/themes/${encodeURIComponent(themeId)}${params.size ? `?${params}` : ''}`,
      {
        cache: 'no-store',
        ...(signal ? { signal } : {}),
      },
    );
  },

  /** 手动重建记忆星图（`POST /v1/memory/graph/rebuild`，需要 owner 权限）。 */
  rebuildMemoryGraph(body: MemoryGraphRebuildRequest = {}): Promise<MemoryGraphRebuildResponse> {
    return request<MemoryGraphRebuildResponse>('/v1/memory/graph/rebuild', jsonInit('POST', body));
  },

  listCoreMemory(): Promise<CoreMemoryListResponse> {
    return request<CoreMemoryListResponse>('/v1/core-memory');
  },

  /** 同 label 覆盖（并重新激活），不是新增第二条。 */
  upsertCoreMemory(body: CoreMemoryInput): Promise<{ core_id: string; label: string; text: string }> {
    return request('/v1/core-memory', jsonInit('PUT', body));
  },

  /** 软删除：active=false，数据仍在库里。 */
  deleteCoreMemory(coreId: string): Promise<{ core_id: string; active: boolean }> {
    return request(`/v1/core-memory/${encodeURIComponent(coreId)}`, { method: 'DELETE' });
  },

  /* ------------------------------------------------------------ 角色
   *
   * 两套端点并存，**不是二选一**：
   *
   * - 旧：`GET|PUT /v1/persona` = 当前生效的那一套（单一人设时代留下的）。
   *   聊天页的称呼（`personaName.ts`）仍然只读它，所以这里保留不动。
   * - 新：`/v1/personas` 集合 + `/v1/personas/{id}/activate`。切换时是**整套**
   *   换掉（不是合并字段），所以"改哪套"必须由 id 指明，不能靠"当前那套"。
   *
   * 所有路径都带 `/v1`：本文件其余端点一律如此，漏掉前缀会得到 index.html
   * 和一条看不懂的 JSON 解析错误。
   */
  persona(): Promise<Persona> {
    return request<Persona>('/v1/persona');
  },
  /**
   * 旧端点：更新**当前生效**的那一套。人设页改版后不再用它写（改哪一套由
   * 卡片决定），保留是为了别的调用方与旧后端仍能用。
   */
  updatePersona(patch: PersonaUpdate): Promise<Persona> {
    return request<Persona>('/v1/persona', jsonInit('PUT', patch));
  },
  /**
   * 全部人格（`GET /v1/personas`）。
   *
   * 后端回 `{items, active_persona_id, total}`；裸数组与 `{personas}` 也接受
   * （见 `personaListFrom`）。`active_persona_id` 一起交出去：它是"哪套生效"
   * 的第二判据，页面在列表项没带 `is_active` 时用它。
   *
   * **列表项没有正文**（后端刻意不带，`PersonaListItem`）：卡片要摘要时页面
   * 自己按 id 调 `getPersona`。
   */
  async listPersonas(signal?: AbortSignal): Promise<{
    items: PersonaSummary[];
    activePersonaId: string | null;
    total: number;
  }> {
    const data = await request<unknown>('/v1/personas', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
    return personaListFrom(data);
  },
  createPersona(body: PersonaCreate): Promise<PersonaSummary> {
    return request<PersonaSummary>('/v1/personas', jsonInit('POST', body));
  },
  getPersona(personaId: string): Promise<PersonaSummary> {
    return request<PersonaSummary>(`/v1/personas/${encodeURIComponent(personaId)}`);
  },
  updatePersonaById(personaId: string, patch: PersonaUpdate): Promise<PersonaSummary> {
    return request<PersonaSummary>(
      `/v1/personas/${encodeURIComponent(personaId)}`,
      jsonInit('PUT', patch),
    );
  },
  /** 删除一套人格。**当前生效的那套后端可能拒绝**（409/422），由调用方翻译。 */
  deletePersona(personaId: string): Promise<void> {
    return request<void>(`/v1/personas/${encodeURIComponent(personaId)}`, {
      method: 'DELETE',
    });
  },
  /**
   * 把某一套设为生效（整套替换，不合并）。
   *
   * 返回 `{persona_id}` 是后端回执，不是完整对象——切换后列表要重读一次，
   * 别拿回执拼一个"已激活"的本地状态。
   */
  /* ---------------------------------------------------------------- 外部插件
   *
   * `/v1/plugins` 这组入口全部要求 owner/admin（成员会收到 403，不是空列表）。
   * 形状来自 `scripts/probe_external_plugins_api.py` 的真实运行：
   *
   * - **端点不会被回流**：任何响应里都没有 `endpoint` 字段。页面因此不可能
   *   "顺手把地址显示出来"——那是服务端刻意不提供的信息，不是前端遗漏。
   * - 登记请求体 `extra=forbid`：多一个字段就是 422，这里只发契约里的四个键。
   * - 失败时**不要只信错误文案**：`POST .../sync` 在 manifest 坏掉时只回一句
   *   "插件同步失败，请检查端点是否可达且符合 v1 契约"，真正的 `last_error`
   *   与 `status`（如 `identity_mismatch`）写在记录里。调用方必须重读列表。
   */

  /** 列表（含旧 `tool-plugins.json` 摘要）。 */
  externalPlugins(signal?: AbortSignal): Promise<ExternalPluginsResponse> {
    return request<ExternalPluginsResponse>('/v1/plugins', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** 登记并抓取 manifest；成功返回落库后的记录。 */
  registerExternalPlugin(body: ExternalPluginRegisterBody): Promise<ExternalPlugin> {
    return request<ExternalPlugin>('/v1/plugins/register', jsonInit('POST', body));
  },

  /**
   * 更新原登记的授权。服务端只在 `?force=true` 时允许覆盖同 id 的旧登记，
   * 且仍须保持端点声明的 id——这是"改授权"的唯一路径。
   */
  updateExternalPlugin(
    body: ExternalPluginRegisterBody,
  ): Promise<ExternalPlugin> {
    return request<ExternalPlugin>('/v1/plugins/register?force=true', jsonInit('POST', body));
  },

  /** 健康探测（会真实 GET 一次插件端点）。 */
  externalPluginStatus(pluginId: string): Promise<ExternalPluginStatusResponse> {
    return request<ExternalPluginStatusResponse>(
      `/v1/plugins/${encodeURIComponent(pluginId)}/status`,
      { cache: 'no-store' },
    );
  },

  /** 启用/停用；启用会先探测端点与版本区间。 */
  setExternalPluginEnabled(pluginId: string, enabled: boolean): Promise<ExternalPlugin> {
    return request<ExternalPlugin>(
      `/v1/plugins/${encodeURIComponent(pluginId)}/${enabled ? 'enable' : 'disable'}`,
      jsonInit('POST', { enabled }),
    );
  },

  /** 重新读取 manifest；授权项会被裁剪到新声明范围内。 */
  syncExternalPlugin(pluginId: string): Promise<ExternalPlugin> {
    return request<ExternalPlugin>(
      `/v1/plugins/${encodeURIComponent(pluginId)}/sync`,
      jsonInit('POST', {}),
    );
  },

  /** 取消登记（同时把插件状态键值置为过期）。 */
  unregisterExternalPlugin(pluginId: string): Promise<{ id: string; deleted: boolean }> {
    return request<{ id: string; deleted: boolean }>(
      `/v1/plugins/${encodeURIComponent(pluginId)}`,
      { method: 'DELETE' },
    );
  },

  activatePersona(personaId: string): Promise<{ persona_id: string }> {
    return request<{ persona_id: string }>(
      `/v1/personas/${encodeURIComponent(personaId)}/activate`,
      jsonInit('POST', {}),
    );
  },
  /* ------------------------------------------------------------ 运行日志
   *
   * 只读**本进程**的环形缓冲（`GET /v1/logs`）：没有分页、没有游标、
   * 没有持久化，缓冲被覆盖的旧日志再也取不回来。要更早的历史得看容器日志
   * 采集，此处不假装能翻页。
   *
   * 只有 owner/admin 能调；普通成员收到 403，不是空列表。
   */

  /**
   * 取最近日志。空参数**不出现在 query 里**：传 `level=` 会让后端收到
   * 空串而不是"不筛选"，那是一个语义不同的请求。
   *
   * `signal` 用于轮询换挡/卸载时真正取消在途请求——否则暂停后仍会有一条
   * 迟到的响应把状态写回去，界面看起来"暂停了还在动"。
   */
  getLogs(params: LogQuery = {}, signal?: AbortSignal): Promise<LogsResponse> {
    const query = new URLSearchParams();
    if (params.limit !== undefined) query.set('limit', String(params.limit));
    if (params.level) query.set('level', params.level);
    if (params.logger) query.set('logger', params.logger);
    if (params.q) query.set('q', params.q);
    if (params.kind) query.set('kind', params.kind);
    const suffix = query.toString();
    return request<LogsResponse>(`/v1/logs${suffix ? `?${suffix}` : ''}`, {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  getInboundTraces(signal: AbortSignal, entryId?: string): Promise<InboundTraceResponse> {
    const query = entryId ? `?${new URLSearchParams({ entry_id: entryId })}` : '';
    return request<InboundTraceResponse>(`/v1/logs/inbound${query}`, { cache: 'no-store', signal });
  },

  /* ------------------------------------------------------ Windows 桌面任务
   *
   * 只有所有者能调（普通成员收到 403）。写请求走同源 Cookie + JSON，
   * 与其它写接口一致；`PUT /pair` 的响应**唯一一次**带令牌，
   * `request()` 不缓存响应，也不把令牌写进任何日志。
   */

  /** `GET /v1/desktop`：设备、暂停开关、最近 20 条任务（新的在前）。 */
  desktopStatus(signal?: AbortSignal, deviceOnly = false): Promise<DesktopStatus> {
    return request<DesktopStatus>(deviceOnly ? '/v1/desktop?device_only=true' : '/v1/desktop', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /**
   * 生成配对令牌。**重新配对**会立刻替换旧令牌、终止在途任务并暂停接收——
   * 这些后果由界面在点之前讲清，接口本身不确认。
   */
  pairDesktop(name: string): Promise<{ token: string }> {
    return request<{ token: string }>('/v1/desktop/pair', jsonInit('PUT', { name }));
  },

  /** 解除配对：撤销令牌、保留任务历史。204 无响应体。 */
  unpairDesktop(): Promise<void> {
    return request<void>('/v1/desktop/pair', { method: 'DELETE' });
  },

  /** 暂停/恢复接收。恢复要求伴生端就绪，否则 409 `desktop_not_ready`。 */
  controlDesktop(paused: boolean, deviceOnly = false): Promise<DesktopStatus> {
    const path = '/v1/desktop/control' + (deviceOnly ? '?device_only=true' : '');
    return request<DesktopStatus>(path, jsonInit('PUT', { paused }));
  },

  /**
   * 提交一段测试文本。`request_id` 是 UUID v4，**重试必须沿用同一个**：
   * 同号同文返回同一条任务（幂等），同号异文 409 `request_id_conflict`。
   */
  createDesktopTask(requestId: string, text: string): Promise<DesktopTask> {
    return request<DesktopTask>('/v1/desktop/tasks', jsonInit('POST', { request_id: requestId, text }));
  },

  /** 取消单条任务。已结束的任务返回原结果，不会把成功的说成取消。 */
  cancelDesktopTask(taskId: string): Promise<DesktopTask> {
    return request<DesktopTask>(`/v1/desktop/tasks/${encodeURIComponent(taskId)}/cancel`, {
      method: 'POST',
    });
  },

  /** `GET /v1/desktop/autonomy`：当前限时授权，没有则 `grant: null`。 */
  desktopAutonomy(signal?: AbortSignal): Promise<DesktopActivityStatus> {
    return request<DesktopActivityStatus>('/v1/desktop/autonomy', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** 保存一份限时授权（新授权替换旧的）。`request_id` 规则同任务提交。 */
  authorizeDesktopActivity(
    body: { request_id: string; start_at: string; end_at: string; text: string },
  ): Promise<DesktopActivityStatus> {
    return request<DesktopActivityStatus>('/v1/desktop/autonomy', jsonInit('PUT', body));
  },

  /** 撤销授权，返回撤销后的那份（`decision: "revoked"`）。 */
  revokeDesktopActivity(): Promise<DesktopActivityStatus> {
    return request<DesktopActivityStatus>('/v1/desktop/autonomy', { method: 'DELETE' });
  },

  recallWindows(signal: AbortSignal): Promise<{
    windows: ArchiveWindow[]; groups?: ArchiveWindow[]; gist_mode: GistMode; budget: number;
  }> {
    return request('/v1/memory/recall-debug/windows', { signal, cache: 'no-store' });
  },

  /** `POST /v1/memory/recall-debug`：只读记忆召回透视（零副作用）。 */
  debugMemoryRecall(
    body: MemoryRecallDebugRequest,
    signal?: AbortSignal,
  ): Promise<MemoryRecallDebugResponse> {
    return request<MemoryRecallDebugResponse>('/v1/memory/recall-debug', {
      ...jsonInit('POST', body),
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `GET /v1/memory/conflicts`：列出待确认的现行记忆冲突簇。 */
  listMemoryConflicts(signal?: AbortSignal): Promise<MemoryConflictsResponse> {
    return request<MemoryConflictsResponse>('/v1/memory/conflicts', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `POST /v1/memory/conflicts/resolve`：一键裁决一组冲突记忆。 */
  resolveMemoryConflict(
    body: MemoryConflictResolveRequest,
  ): Promise<MemoryConflictResolveResponse> {
    return request<MemoryConflictResolveResponse>(
      '/v1/memory/conflicts/resolve',
      jsonInit('POST', body),
    );
  },

  /** `GET /v1/knowledge`：查询当前主体的知识库与世界书条目。 */
  listKnowledge(
    options: { q?: string; includeExpired?: boolean; limit?: number; signal?: AbortSignal } = {},
  ): Promise<KnowledgeListResponse> {
    const query = new URLSearchParams();
    if (options.q?.trim()) query.set('q', options.q.trim());
    if (options.includeExpired) query.set('include_expired', 'true');
    if (options.limit) query.set('limit', String(options.limit));
    const qs = query.toString();
    return request<KnowledgeListResponse>(qs ? `/v1/knowledge?${qs}` : '/v1/knowledge', {
      cache: 'no-store',
      ...(options.signal ? { signal: options.signal } : {}),
    });
  },

  /** `POST /v1/knowledge`：新建一条知识或世界书条目。 */
  createKnowledge(body: KnowledgeCreateRequest): Promise<KnowledgeItemRecord> {
    return request<KnowledgeItemRecord>('/v1/knowledge', jsonInit('POST', body));
  },

  /** `POST /v1/knowledge/import`：上传 .md/.txt 文档并切片导入。 */
  importKnowledge(body: KnowledgeImportRequest): Promise<KnowledgeImportResponse> {
    return request<KnowledgeImportResponse>('/v1/knowledge/import', jsonInit('POST', body));
  },

  /** `PATCH /v1/knowledge/{id}`：更新条目内容或有效期。 */
  updateKnowledge(itemId: string, body: KnowledgeUpdateRequest): Promise<KnowledgeItemRecord> {
    return request<KnowledgeItemRecord>(
      `/v1/knowledge/${encodeURIComponent(itemId)}`,
      jsonInit('PATCH', body),
    );
  },

  /** `DELETE /v1/knowledge/{id}`：删除一条知识条目。 */
  deleteKnowledge(itemId: string, expectedUpdatedAt?: string): Promise<{ item_id: string; deleted: boolean }> {
    const query = expectedUpdatedAt ? '?' + new URLSearchParams({ expected_updated_at: expectedUpdatedAt }) : '';
    return request<{ item_id: string; deleted: boolean }>(
      `/v1/knowledge/${encodeURIComponent(itemId)}${query}`,
      { method: 'DELETE' },
    );
  },

  /** `POST /v1/mcp/probe`：探测标准 MCP 服务端工具清单。 */
  probeMcpServer(body: {
    endpoint: string;
    auth_header_name?: string | null;
    auth_token?: string | null;
  }): Promise<McpProbeResponse> {
    return request<McpProbeResponse>('/v1/mcp/probe', jsonInit('POST', body));
  },

  /** `GET /v1/mcp/servers`：列出已登记的 MCP 服务（脱敏视图）。 */
  listMcpServers(signal?: AbortSignal): Promise<McpServersResponse> {
    return request<McpServersResponse>('/v1/mcp/servers', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `POST /v1/mcp/servers`：登记 MCP 服务并保存初始工具授权。 */
  registerMcpServer(body: {
    name: string;
    endpoint: string;
    auth_header_name?: string | null;
    auth_token?: string | null;
    tools: McpToolGrant[];
  }): Promise<McpServerRecord> {
    return request<McpServerRecord>('/v1/mcp/servers', jsonInit('POST', body));
  },

  /** `PATCH /v1/mcp/servers/{id}`：更新服务启停或逐项工具授权与确认闸。 */
  updateMcpServer(
    serverId: string,
    body: { name?: string; enabled?: boolean; tools?: McpToolGrant[] },
  ): Promise<McpServerRecord> {
    return request<McpServerRecord>(
      `/v1/mcp/servers/${encodeURIComponent(serverId)}`,
      jsonInit('PATCH', body),
    );
  },

  /** `DELETE /v1/mcp/servers/{id}`：删除已登记 MCP 服务。 */
  deleteMcpServer(serverId: string): Promise<{ id: string; deleted: boolean }> {
    return request<{ id: string; deleted: boolean }>(
      `/v1/mcp/servers/${encodeURIComponent(serverId)}`,
      { method: 'DELETE' },
    );
  },

  /** `GET /v1/stickers`：获取情绪表情包、发送频率策略及全平台能力差异矩阵。 */
  listStickers(signal?: AbortSignal): Promise<StickersStateResponse> {
    return request<StickersStateResponse>('/v1/stickers', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `POST /v1/stickers`：新增情绪表情包。 */
  async addSticker(body: {
    label: string;
    emotion: string;
    image_url: string;
    mime_type?: string;
  }): Promise<StickerRecord> {
    const raw = await request<StickerRecord | { item: StickerRecord }>(
      '/v1/stickers',
      jsonInit('POST', body),
    );
    return 'item' in raw && raw.item ? raw.item : (raw as StickerRecord);
  },

  /** `PATCH /v1/stickers/policy`：更新表情包发送频率。 */
  setStickerFrequency(frequency: StickerFrequency): Promise<{ frequency: StickerFrequency }> {
    return request<{ frequency: StickerFrequency }>(
      '/v1/stickers/policy',
      jsonInit('PATCH', { frequency }),
    );
  },

  /** `DELETE /v1/stickers/{id}`：删除单张表情包。 */
  deleteSticker(stickerId: string): Promise<{ sticker_id: string; deleted: boolean }> {
    return request<{ sticker_id: string; deleted: boolean }>(
      `/v1/stickers/${encodeURIComponent(stickerId)}`,
      { method: 'DELETE' },
    );
  },

  /**
   * `PATCH /v1/stickers/{id}/emotion`：手工指定情绪标签。
   *
   * 服务端会把这条记成 `manual_edited`，之后的批量自动打标不再覆盖它。
   */
  setStickerEmotion(stickerId: string, emotion: string): Promise<{ item: StickerRecord }> {
    return request<{ item: StickerRecord }>(
      `/v1/stickers/${encodeURIComponent(stickerId)}/emotion`,
      jsonInit('PATCH', { emotion }),
    );
  },

  /**
   * `POST /v1/stickers/auto-tag`：对未手工标注的表情批量打标。
   *
   * 只处理**已上传、可解码**的图片 Data URL：外链记录与坏图会进
   * `skipped_invalid`，手改过的进 `skipped_manual`，两者都不算失败。
   * 没配置视觉模型（或还在测试模式）时返回 409，界面据此引导去设置页。
   */
  autoTagStickers(): Promise<StickerAutoTagResult> {
    return request<StickerAutoTagResult>('/v1/stickers/auto-tag', { method: 'POST' });
  },

  /**
   * `GET /v1/stickers/candidates`：群聊偷图候选池。
   *
   * 响应是 `{ items: [...] }`，**没有总数**；这里解包成数组。分页靠
   * `limit`/`offset`，拿满 `limit` 条才可能还有下一页。
   */
  async listStickerCandidates(
    query: StickerCandidateQuery = {},
    signal?: AbortSignal,
  ): Promise<StickerCandidate[]> {
    const params = new URLSearchParams();
    if (query.status) params.set('status', query.status);
    if (query.group_id) params.set('group_id', query.group_id);
    if (query.limit !== undefined) params.set('limit', String(query.limit));
    if (query.offset !== undefined) params.set('offset', String(query.offset));
    const qs = params.toString();
    const raw = await request<{ items?: StickerCandidate[] }>(
      `/v1/stickers/candidates${qs ? `?${qs}` : ''}`,
      { cache: 'no-store', ...(signal ? { signal } : {}) },
    );
    return Array.isArray(raw?.items) ? raw.items : [];
  },

  /** 候选预览图地址（owner 鉴权走同源 cookie；拉黑的候选返回 404）。 */
  stickerCandidateImageUrl(candidateId: string): string {
    return `/v1/stickers/candidates/${encodeURIComponent(candidateId)}/image`;
  },

  /**
   * `POST /v1/stickers/candidates/{id}/approve`：收录进正式图库。
   *
   * `tags` 是就地编辑后的覆盖（缺省的键沿用 VLM 结果）；响应 `{ item }` 解包后返回。
   */
  async approveStickerCandidate(
    candidateId: string,
    tags?: StickerTagOverrides,
  ): Promise<StickerCandidate> {
    const path = `/v1/stickers/candidates/${encodeURIComponent(candidateId)}/approve`;
    const init: RequestInit =
      tags && Object.keys(tags).length > 0 ? jsonInit('POST', tags) : { method: 'POST' };
    const raw = await request<{ item: StickerCandidate }>(path, init);
    return raw.item;
  },

  /**
   * `POST /v1/stickers/candidates/{id}/reject`：忽略（`block=false`）或永久拉黑（`block=true`）。
   * 拉黑后同一张图再出现也不会进池。响应 `{ item }` 解包后返回。
   */
  async rejectStickerCandidate(candidateId: string, block = false): Promise<StickerCandidate> {
    const raw = await request<{ item: StickerCandidate }>(
      `/v1/stickers/candidates/${encodeURIComponent(candidateId)}/reject`,
      jsonInit('POST', { block }),
    );
    return raw.item;
  },

  /**
   * `POST /v1/stickers/candidates/batch`：批量收录 / 忽略 / 拉黑（单次 1–100 个 id）。
   *
   * 逐条独立提交：返回 `{ items, errors }`，部分失败**不是**整体失败。
   * 批量收录不带标签覆盖——改过标签的候选要走单条 approve。
   */
  async batchStickerCandidates(
    action: StickerCandidateBatchAction,
    candidateIds: string[],
  ): Promise<StickerCandidateBatchResult> {
    const raw = await request<Partial<StickerCandidateBatchResult>>(
      '/v1/stickers/candidates/batch',
      jsonInit('POST', { action, candidate_ids: candidateIds }),
    );
    return {
      items: Array.isArray(raw?.items) ? raw.items : [],
      errors: Array.isArray(raw?.errors) ? raw.errors : [],
    };
  },

  /* ---------------------------------------------- 群聊性格 / 群黑话（QQ Phase 3） */

  /**
   * `GET /v1/group-culture/groups`：她所在的 QQ 群及每群设置（性格 + 黑话开关）。
   *
   * 从没保存过设置的群也会出现，带后端默认值、`updated_at` 为 null。后端不给群名。
   */
  groupAdvice(sessionId: string, signal?: AbortSignal) {
    return request<GroupAdviceValue>('/v1/group-culture/windows/' + encodeURIComponent(sessionId) + '/advice', { signal });
  },
  saveGroupAdvice(sessionId: string, value: GroupAdviceValue) {
    return request<GroupAdviceValue>('/v1/group-culture/windows/' + encodeURIComponent(sessionId) + '/advice', jsonInit('PUT', value));
  },
  async listGroupCultures(signal?: AbortSignal): Promise<GroupCultureSettings[]> {
    const raw = await request<GroupCultureSettings[] | { items?: GroupCultureSettings[] }>(
      '/v1/group-culture/groups',
      { cache: 'no-store', ...(signal ? { signal } : {}) },
    );
    return Array.isArray(raw) ? raw : raw.items ?? [];
  },

  /** `PATCH /v1/group-culture/{group_id}/settings`：只发改了的键，返回整份最新设置。 */
  updateGroupCultureSettings(
    groupId: string,
    patch: GroupCultureSettingsPatch,
  ): Promise<GroupCultureSettings> {
    return request<GroupCultureSettings>(
      `/v1/group-culture/${encodeURIComponent(groupId)}/settings`,
      jsonInit('PATCH', patch),
    );
  },

  /** `GET /v1/group-culture/{group_id}/jargon`：该群全部词条（含停用的），按词条排序。 */
  async listGroupJargon(groupId: string, signal?: AbortSignal): Promise<GroupJargonItem[]> {
    const raw = await request<GroupJargonItem[] | { items?: GroupJargonItem[] }>(
      `/v1/group-culture/${encodeURIComponent(groupId)}/jargon`,
      { cache: 'no-store', ...(signal ? { signal } : {}) },
    );
    return Array.isArray(raw) ? raw : raw.items ?? [];
  },

  /**
   * `POST /v1/group-culture/{group_id}/jargon`：按「群 + 归一化词条」upsert。
   *
   * 请求体不能带 `id`（后端 `extra=forbid`）；同名即覆盖，并把来源记为 `manual`。
   */
  saveGroupJargon(groupId: string, body: GroupJargonInput): Promise<GroupJargonItem> {
    return request<GroupJargonItem>(
      `/v1/group-culture/${encodeURIComponent(groupId)}/jargon`,
      jsonInit('POST', body),
    );
  },

  /** `DELETE /v1/group-culture/{group_id}/jargon/{jargon_id}`：成功为 204，没有响应体。 */
  async deleteGroupJargon(groupId: string, jargonId: string): Promise<void> {
    await request<void>(
      `/v1/group-culture/${encodeURIComponent(groupId)}/jargon/${encodeURIComponent(jargonId)}`,
      { method: 'DELETE' },
    );
  },

  /** `GET /v1/world/reality`：获取位置配置与当前真实天气快照。 */
  async worldReality(signal?: AbortSignal): Promise<WorldRealityResponse> {
    const raw = await request<{
      config?: LocationConfig;
      location?: LocationConfig;
      weather: WorldRealityResponse['weather'];
    }>('/v1/world/reality', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
    return {
      config: (raw.config ?? raw.location) as LocationConfig,
      weather: raw.weather,
    };
  },

  /** `PUT /v1/world/reality`：更新位置与真实天气感知配置。 */
  async updateWorldReality(body: LocationConfig): Promise<WorldRealityResponse> {
    const raw = await request<{
      config?: LocationConfig;
      location?: LocationConfig;
      weather: WorldRealityResponse['weather'];
    }>('/v1/world/reality', jsonInit('PUT', body));
    return {
      config: (raw.config ?? raw.location) as LocationConfig,
      weather: raw.weather,
    };
  },

  /** `GET /v1/world/diary`：列出角色主观日记。 */
  listDiary(signal?: AbortSignal): Promise<DiaryListResponse> {
    return request<DiaryListResponse>('/v1/world/diary', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `POST /v1/world/diary`：写入一条角色主观日记（永不进用户事实库）。 */
  async createDiary(body: {
    title: string;
    content: string;
    mood?: string;
    weather_note?: string | null;
  }): Promise<DiaryEntryRecord> {
    const raw = await request<DiaryEntryRecord | { entry: DiaryEntryRecord }>(
      '/v1/world/diary',
      jsonInit('POST', body),
    );
    return 'entry' in raw && raw.entry ? raw.entry : (raw as DiaryEntryRecord);
  },

  /** `DELETE /v1/world/diary/{id}`：删除日记。 */
  deleteDiary(entryId: string): Promise<{ entry_id: string; deleted: boolean }> {
    return request<{ entry_id: string; deleted: boolean }>(
      `/v1/world/diary/${encodeURIComponent(entryId)}`,
      { method: 'DELETE' },
    );
  },

  listPrivatePractices(signal?: AbortSignal): Promise<PracticeRecord[]> {
    return request<PracticeRecord[]>('/v1/private-practice', { cache: 'no-store', ...(signal ? { signal } : {}) });
  },

  proposePrivatePractice(body: PracticeProposal): Promise<PracticeRecord> {
    return request<PracticeRecord>('/v1/private-practice', jsonInit('POST', body));
  },

  approvePrivatePractice(id: string, proposalSha256: string, study = false): Promise<PracticeRecord> {
    return request<PracticeRecord>(`/v1/private-practice/${encodeURIComponent(id)}/approve`, jsonInit('POST', {
      proposal_sha256: proposalSha256,
      allow_model_to_read_supplied_public_excerpts: true,
      ...(study ? { allow_private_study: true } : {}),
    }));
  },

  retryPrivateStudy(id: string, step: number): Promise<PracticeRecord> {
    return request<PracticeRecord>(`/v1/private-practice/${encodeURIComponent(id)}/retry`, jsonInit('POST', { step }));
  },

  revokePrivatePractice(id: string): Promise<PracticeRecord> {
    return request<PracticeRecord>(`/v1/private-practice/${encodeURIComponent(id)}/revoke`, { method: 'POST' });
  },

  /** `GET /v1/world/creative`：列出模拟拍照与随手创作草稿。 */
  qqDevice(): Promise<{grant:QQDeviceGrant|null; available:string[]}> {
    return request('/v1/desktop/qq/grant',{cache:'no-store'});
  },
  saveQQDevice(grant:QQDeviceGrant): Promise<{granted:boolean}> {
    return request('/v1/desktop/qq/grant', jsonInit('PUT', grant));
  },
  revokeQQDevice(): Promise<{granted:boolean}> {return request('/v1/desktop/qq/grant',{method:'DELETE'});},
  reconcileQQDevice(operation_id:string,group_number:string): Promise<{state:string;can_submit:boolean}> {
    return request('/v1/desktop/qq/reconcile', jsonInit('POST', { operation_id, group_number }));
  },
  qqCapabilities(): Promise<QQCapabilityOverview> {
    return request('/v1/settings/qq-capabilities', {cache:'no-store'});
  },
  qqGrant(id: string): Promise<QQGrant> {
    return request('/v1/settings/qq-capabilities/windows/' + encodeURIComponent(id), {cache:'no-store'});
  },
  setQQGrant(id: string, body: QQGrant): Promise<QQGrant> {
    return request('/v1/settings/qq-capabilities/windows/' + encodeURIComponent(id), jsonInit('PUT', body));
  },
  qqOperation(id: string): Promise<QQOperation> {
    return request('/v1/settings/qq-capabilities/operations/' + encodeURIComponent(id), {cache:'no-store'});
  },
  qqDecision(id: string, decision: 'confirm'|'cancel', digest: string): Promise<QQOperation> {
    return request('/v1/settings/qq-capabilities/operations/' + encodeURIComponent(id) + '/' + decision,
      jsonInit('POST', { digest }));
  },
  setNaturalGrant(id:string,revision:string,enabled:boolean):Promise<{revision:string;enabled:boolean}> {
    return request('/v1/settings/tool-plugins/'+encodeURIComponent(id)+'/natural', jsonInit('PUT', { revision, enabled }));
  },
  mcpReview(id: string): Promise<{server: string; name: string; arguments: Record<string, unknown>; digest: string}> {
    return request('/v1/settings/tool-activity/mcp/' + encodeURIComponent(id), { cache: 'no-store' });
  },
  mcpDecision(id: string, decision: 'confirm' | 'cancel', digest: string): Promise<{status: string}> {
    return request('/v1/settings/tool-activity/mcp/' + encodeURIComponent(id) + '/' + decision,
      jsonInit('POST', { digest }));
  },
  toolActivity(): Promise<import('./toolActivity').ToolActivity> {
    return request('/v1/settings/tool-activity', { cache: 'no-store' });
  },
  setToolLimit(id: string, revision: number, paused: boolean): Promise<import('./toolActivity').ToolScope> {
    return request('/v1/settings/tool-activity/windows/' + encodeURIComponent(id), jsonInit('PUT', { revision, paused }));
  },
  restoreTool(key: import('./toolActivity').LegacyLimit, revision: number): Promise<unknown> {
    return request('/v1/settings/tool-activity/restore', jsonInit('POST', { key, revision }));
  },
  toolStatus(): Promise<{
    tools_enabled: boolean;
    search_configured: boolean;
    browser_search_enabled?: boolean;
    bilibili_search_enabled?: boolean;
    profiles: Record<string, string>;
    manifest_valid: boolean;
    manifest_revision?: string;
    plugins: Array<{ id: string; name: string; enabled: boolean; model_callable?: boolean }>;
  }> {
    return request('/v1/settings/tool-status', { cache: 'no-store' });
  },

  listCreativeDrafts(signal?: AbortSignal): Promise<CreativeListResponse> {
    return request<CreativeListResponse>('/v1/world/creative', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `POST /v1/world/creative`：新建模拟拍照或创作草稿。 */
  async createCreativeDraft(body: {
    kind: 'photo_share' | 'creative_sketch';
    caption: string;
    image_prompt: string;
    image_url?: string | null;
  }): Promise<CreativeDraftRecord> {
    const raw = await request<CreativeDraftRecord | { draft: CreativeDraftRecord }>(
      '/v1/world/creative',
      jsonInit('POST', body),
    );
    return 'draft' in raw && raw.draft ? raw.draft : (raw as CreativeDraftRecord);
  },

  /** `POST /v1/world/creative/{id}/share`：按平台能力矩阵预览，不投递消息。 */
  async shareCreativeDraft(
    draftId: string,
    body: { channel: string; dnd_active?: boolean; daily_remaining?: number },
  ): Promise<{ decision: string; reason: string; simulated: boolean; delivered: boolean; draft: CreativeDraftRecord }> {
    const raw = await request<{
      decision?: string;
      reason?: string;
      plan?: { decision?: string; reason?: string; simulated?: boolean; delivered?: boolean };
      draft: CreativeDraftRecord;
    }>(
      `/v1/world/creative/${encodeURIComponent(draftId)}/share`,
      jsonInit('POST', body),
    );
    return {
      decision: raw.decision ?? raw.plan?.decision ?? '',
      reason: raw.reason ?? raw.plan?.reason ?? '',
      simulated: raw.plan?.simulated ?? true,
      delivered: raw.plan?.delivered ?? false,
      draft: raw.draft,
    };
  },

  /**
   * `POST /v1/world/creative/{id}/generate`：用已发布的兼容供应商生图。
   *
   * `targets` 的**顺序就是主备顺序**：第一个失败且可安全换家时才试第二个；
   * 超时不会换（上游可能已经计费）。草稿已被认领时返回 409，`detail`
   * 里是当时的状态码（`running` / `uncertain` / …），用它刷新界面。
   */
  generateCreativeDraft(
    draftId: string,
    body: { targets: CreativeImageTarget[]; appearance?: ImageSelection },
  ): Promise<{ draft: CreativeDraftRecord }> {
    return request<{ draft: CreativeDraftRecord }>(
      `/v1/world/creative/${encodeURIComponent(draftId)}/generate`,
      jsonInit('POST', body),
    );
  },

  getAppearance(id: string, signal?: AbortSignal): Promise<PersonaAppearance> {
    return request('/v1/personas/' + encodeURIComponent(id) + '/appearance', { signal, cache: 'no-store' });
  },

  saveAppearance(id: string, body: Omit<PersonaAppearance, 'reference_image'> & { reference_image?: string | null }): Promise<PersonaAppearance> {
    return request('/v1/personas/' + encodeURIComponent(id) + '/appearance', jsonInit('PUT', body));
  },

  changeToday(id: string, date: string, outfit_id: string | null): Promise<{ today: WardrobeListResponse['today'] }> {
    return request('/v1/personas/' + encodeURIComponent(id) + '/today-outfit', jsonInit('PUT', { date, outfit_id }));
  },

  /** `GET /v1/world/wardrobe`：衣橱清单。 */
  listWardrobe(signal?: AbortSignal, persona?: string): Promise<WardrobeListResponse> {
    return request<WardrobeListResponse>('/v1/world/wardrobe' + (persona ? '?persona_id=' + encodeURIComponent(persona) : ''), {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `PUT /v1/world/wardrobe/{outfit_id}`：新增或整条更新一套穿搭。 */
  saveWardrobeItem(
    outfitId: string,
    body: WardrobeItemInput,
    persona?: string,
  ): Promise<{ item: WardrobeItem }> {
    return request<{ item: WardrobeItem }>(
      `/v1/world/wardrobe/${encodeURIComponent(outfitId)}` + (persona ? '?persona_id=' + encodeURIComponent(persona) : ''),
      jsonInit('PUT', body),
    );
  },

  /** `DELETE /v1/world/wardrobe/{outfit_id}`：删除一套穿搭（不存在返回 404）。 */
  deleteWardrobeItem(outfitId: string, persona?: string): Promise<{ deleted: boolean }> {
    return request<{ deleted: boolean }>(
      `/v1/world/wardrobe/${encodeURIComponent(outfitId)}` + (persona ? '?persona_id=' + encodeURIComponent(persona) : ''),
      { method: 'DELETE' },
    );
  },

  /** `GET /v1/telemetry/turns`：全链路轮次耗时、Token 与 Prompt Cache 命中率观测。 */
  turnTelemetry(limit = 30, signal?: AbortSignal): Promise<TurnTelemetryResponse> {
    return request<TurnTelemetryResponse>(`/v1/telemetry/turns?limit=${limit}`, {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `GET /v1/living/open-loops`：查看未竟牵挂与角色多日生活弧线。 */
  livingOpenLoops(signal?: AbortSignal): Promise<{ loops: OpenLoopRecord[] }> {
    return request<{ loops: OpenLoopRecord[] }>('/v1/living/open-loops', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `POST /v1/living/open-loops/{id}/resolve`：手动闭合一条牵挂线头。 */
  resolveOpenLoop(loopId: string, outcomeNote = '已解决'): Promise<OpenLoopRecord> {
    return request<OpenLoopRecord>(
      `/v1/living/open-loops/${encodeURIComponent(loopId)}/resolve`,
      jsonInit('POST', { outcome_note: outcomeNote }),
    );
  },

  /** `GET /v1/living/strata`：查看关系地层、里程碑与专属暗梗。 */
  livingStrata(signal?: AbortSignal): Promise<LivingStrataResponse> {
    return request<LivingStrataResponse>('/v1/living/strata', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `GET /v1/living/state`：查看动态自我状态（情绪惯性、社交电量、近期沉迷）。 */
  livingState(signal?: AbortSignal): Promise<LivingStateResponse> {
    return request<LivingStateResponse>('/v1/living/state', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `GET /v1/living/self-canon`：只读查看她说过的关于自己的话。 */
  livingSelfCanon(signal?: AbortSignal, windowId?: string): Promise<SelfAccount> {
    const query = windowId === undefined ? '' : '?window_id=' + encodeURIComponent(windowId);
    return request<SelfAccount>('/v1/living/self-canon' + query, {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `GET /v1/living/unsent-drafts`：只读查看未发出草稿。 */
  livingUnsentDrafts(signal?: AbortSignal): Promise<{ drafts: UnsentDraftRecord[] }> {
    return request<{ drafts: UnsentDraftRecord[] }>('/v1/living/unsent-drafts', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `GET /v1/tools/emergency-stop`：读取全局与会话级工具急停状态（仅所有者）。 */
  emergencyStopStatus(signal?: AbortSignal): Promise<EmergencyStopStatusResponse> {
    return request<EmergencyStopStatusResponse>('/v1/tools/emergency-stop', {
      cache: 'no-store',
      ...(signal ? { signal } : {}),
    });
  },

  /** `PUT /v1/tools/emergency-stop`：触发工具急停（默认全局）。 */
  activateEmergencyStop(scope = 'global'): Promise<EmergencyStopStatusResponse> {
    return request<EmergencyStopStatusResponse>(
      '/v1/tools/emergency-stop',
      jsonInit('PUT', { scope }),
    );
  },

  /** `DELETE /v1/tools/emergency-stop?scope=...`：解除工具急停（默认全局）。 */
  clearEmergencyStop(scope = 'global'): Promise<EmergencyStopStatusResponse> {
    const query = new URLSearchParams({ scope });
    return request<EmergencyStopStatusResponse>(`/v1/tools/emergency-stop?${query}`, {
      method: 'DELETE',
    });
  },
};

export type { UserInfo };

export type QQDeviceGrant = {miniapp_names?:string[]; search_names?:string[]; client_kind?:"windows_uia"|"android_uiautomator2"; host_binding?:string; instance_id:string; receiver:string; window_id:string; subject_id:string; actions:string[]; targets:string[]};
export type QQWindow = {instance_id?:string; receiver?:string; id:string; title:string; channel:string; visibility:string; subject_id:string; bound:boolean; grant_revision:number};
export type QQCapability = {tool_id:string; capability_id:string; channel:string; grant_key:string; label:string; category:string;
  action:string|null; versions?:string[]; group_only_versions?:string[]; audience?:string; allowed_role?:string;
  model_callable:boolean; requires_confirmation:boolean; effect:string; route:string; evidence:string; live_verified?:boolean};
export type QQGrant = {independent_browse_label?:string; revision:number; tools:string[]; automatic?:string[]; target_window_id:string|null; last_projection?:{at:string;forwarded:string[];has_wire:boolean;names_complete:boolean;gate?:string}|null};
export type QQOperation = {id:string; state:string; digest:string; summary:string; tool_id:string; window_id:string; target_window_id?:string;
  evidence_type?:string; evidence_ref?:string; arguments?:Record<string, unknown>; objects?:Record<string,string>; can_confirm?:boolean; receipts?:Array<{state:string; observed_at:string; evidence_type?:string; evidence_ref?:string}>};
export type QQCapabilityOverview = {autonomous_life_enabled?:boolean; catalog:QQCapability[]; windows:QQWindow[]; operations:QQOperation[]};
