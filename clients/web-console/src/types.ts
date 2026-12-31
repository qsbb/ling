/** ling Web API v1 的类型定义（与 docs/API-WEB-V1.md 对齐）。 */

export type TurnState = 'pending' | 'streaming' | 'stopping' | 'completed' | 'stopped' | 'failed';

export interface SessionRecord {
  schema_version: string;
  session_id: string;
  actor_id: string;
  subject_id: string;
  window_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  message_count: number;
  archived: boolean;
  receive_only?: boolean;
  send_unavailable_reason?: string | null;
  sending_account?: string | null;
  historical_session_ids?: string[];
  group_id?: string | null;
  group_source_count?: number;
  group_revision?: number | null;
  group_paused?: boolean;
  current_session_id?: string | null;
  /**
   * 群名 / 对方昵称。**读不到就是 null**：渠道窗口的 `title` 是
   * `onebot-default:group:100200400` 这类机器键，拿它当标题等于什么都没说。
   * 界面按 `channel` + `peer_id` 回退成「群 100200400」「私聊 100200301」，
   * 不编名字。旧服务端没有这个字段。
   */
  display_name?: string | null;
  /**
   * 渠道名：`web` 或连接器 id（如 `onebot-default`）。
   * 只在 `title` 解析不出窗口键时用于判断这条会话是群聊还是私聊。
   */
  channel?: string;
  /** 群号 / QQ 号。没有具体对端（网页会话）时为 null。 */
  peer_id?: string | null;
  avatar_url?: string | null;
  actor_avatar_url?: string | null;
  group_reply_max_parts?: number | null;
  /**
   * 是否置顶。后端早在 `contracts/v1.py` 返回这个字段，前端一直没消费——
   * 于是"能按好感度排"（后端已修）但"不能置顶"。这里补上。
   *
   * 旧服务端没有这个字段，所以可选：缺失按"未置顶"处理，不报错。
   */
  pinned?: boolean;
  /**
   * 平台侧这个联系还在不在；`null`/缺失 = 还在或未知。
   *
   * 三种原因都要区分，因为它们对用户说的话不一样：「我自己退的」
   * 和「被踢出来」在排障时是两件事。前端据此整行置灰但**保留可点**
   * ——旧记录还要能翻，只是不该让人以为还能收到新消息。
   *
   * 旧服务端没有这个字段，所以可选。
   */
  contact_unavailable?: 'left' | 'kicked' | 'friend_deleted' | null;
  /** 服务端会话摘要。 */
  last_message_preview?: string | null;
  last_message_at?: string | null;
  last_message_role?: 'user' | 'actor' | 'system' | null;
  latest_sequence?: number;
  /** 网页对话中用户的已读游标。 */
  last_read_sequence?: number | null;
  /** 平台会话为 Ling 还没读的入站消息数，网页对话为用户未读数。 */
  unread_count?: number;
}

export interface ReplyPreview {
  message_id: string;
  sender_name?: string | null;
  role: 'user' | 'actor' | 'system';
  excerpt: string;
  recalled?: boolean;
}

export interface MessageAttachment {
  attachment_id?: string | null;
  preview_version?: string | null;
  preview_status?: 'expired' | 'missing' | 'evidence_lost' | null;
  preview_expires_at?: string | null;
  kind: 'image' | 'sticker' | 'voice' | 'video' | 'file' | 'face';
  face_id?: string | null;
  segment_type?: string | null;
  evidence_id?: string | null;
  sticker_id?: string | null;
  preview_url?: string | null;
  label?: string | null;
  mime?: string | null;
  description?: string | null;
}

export interface MessageReactionSummary {
  emoji: string;
  count: number;
  reacted_by_me: boolean;
}

export type PlatformSendState = 'sent' | 'failed' | 'uncertain';

export interface SendTurnOptions {
  videoObservationId?: string;
  replyToMessageId?: string | null;
  attachmentEvidenceIds?: string[];
  stickerId?: string | null;
  voiceCall?: boolean;
}

export interface SearchMessagesResponse {
  messages: ChatMessage[];
  has_more: boolean;
}

export interface ToggleReactionResponse {
  message_id: string;
  reactions: MessageReactionSummary[];
}

export interface MarkReadResponse {
  session_id: string;
  last_read_sequence: number;
  unread_count: number;
}

export interface ChatMessage {
  schema_version: string;
  message_id: string;
  turn_id: string | null;
  client_turn_id?: string | null;
  role: 'user' | 'actor' | 'system';
  text: string;
  output_modality?: 'text' | 'voice';
  speech_state?: 'none' | 'pending' | 'synthesizing' | 'ready' | 'failed' | 'cancelled' | 'expired';
  speech_delivery_state?: string | null;
  state: TurnState;
  created_at: string;
  sequence: number;
  origin: string;
  error_code: string | null;
  model_label: string | null;
  // 她怎么处置这条消息。replied / ignored / missed。
  // 沉默时 handled_reason 说明为什么——不能让消息看起来凭空消失。
  handled_as?: string | null;
  handled_reason?: string | null;
  /**
   * 发言人显示名：群名片优先、其次昵称。
   * 缺失时**不要编名字**——界面只把 `sender_id` 当标签（`成员 100200300`）。
   */
  sender_name?: string | null;
  /** 发言人的平台号码（QQ 号）或 subject id；和名字分两行显示，不要挤一起。 */
  sender_id?: string | null;
  sender_avatar_url?: string | null;
  /**
   * 这条被**对方**撤回了（入站撤回，迁移 0055）。非空 = 撤回时刻。
   * 与下面的 `recalled_at` 分开：那个是"她自己收回了"。
   */
  retracted_at?: string | null;
  /**
   * **她自己**把这条收回来了（出站撤回，迁移 0057）。非空 = 撤回时刻。
   * 两者都非空时以它为准（她自己撤的优先级更高，说明这条是她的发言）。
   */
  recalled_at?: string | null;
  /**
   * 最后一次撤回尝试的结果：`recalled` / `uncertain` / `expired` /
   * `not_found` / `unsupported`。**只有 `recalled` 等于"撤回了"**——
   * `uncertain` 是"没拿到回执"，界面不能说成功。
   */
  recall_state?: string | null;
  /** Phase 2 结构化引用、附件与表情回应（旧服务端缺失时默认为空）。 */
  reply_to_message_id?: string | null;
  reply_preview?: ReplyPreview | null;
  attachments?: MessageAttachment[];
  reactions?: MessageReactionSummary[];
}

export interface TurnView {
  turn_id: string;
  state: TurnState;
  attempt: number;
  model_label: string | null;
  error_code: string | null;
  retriable: boolean;
}

export type RecallMark = Pick<ChatMessage, 'message_id' | 'retracted_at' | 'recalled_at'>;

export interface MessagesResponse {
  messages: ChatMessage[];
  recalls?: RecallMark[];
  active_turn: TurnView | null;
}

/* ---------------------------------------------------------------- 提示词快照 */

/**
 * 「她这次看到了什么」快照的三态。
 *
 * `expired` / `unavailable` **不是**空内容：它们各自有一句人话，界面必须把
 * 那句话显示出来。把三态都渲染成"没有条目"会让人以为提示词真的是空的。
 */
export type PromptSnapshotState = 'available' | 'expired' | 'unavailable';

/** 快照里的一段注入内容。`key` 是机器键（system/memory/…），`label` 是人话标题。 */
export interface PromptSection {
  key: string;
  label: string;
  role?: string | null;
  tokens?: number | null;
  /** 后端建议默认折叠（例如很长的历史）。前端仍会自己按长度兜底。 */
  collapsed?: boolean;
  items: PromptItem[];
}

/** 一条注入项。有 `sender` 时界面显示发言人，否则回退到 `role`。 */
export interface PromptItem {
  role?: string | null;
  sender?: string | null;
  content: string;
  at?: string | null;
}

/** 这一轮真正使用的模型与职责（拿不到时整块为 null）。 */
export interface PromptModelInfo {
  provider_id: string | null;
  model_id: string | null;
  profile: string | null;
}

/**
 * `GET /v1/messages/{message_id}/prompt` 的响应。
 *
 * 契约里 `items` 与 `model` 是内联结构；这里给它们起了名字（字段名一字未改），
 * 只是为了让组件与测试不必重复写匿名类型。
 */
export interface PromptSnapshotOut {
  state: PromptSnapshotState;
  message_id: string;
  turn_id: string | null;
  created_at: string | null;
  expires_at: string | null;
  model: PromptModelInfo | null;
  token_total: number | null;
  truncated: boolean;
  sections: PromptSection[];
  tool_transcript?: Array<{
    step: number;
    provider_call_id: string;
    tool_id: string;
    outcome: string;
    content: string;
    tokens: number;
  }>;
  tool_transcript_truncated?: boolean;
  tool_evidence?: { gate?: string; eligible?: string[]; truncated?: boolean;
    requests?: Array<{provider: string; model: string; tool_count: number; state: string; model_selection?: string; names?: string[]; schema_sha256: string}>;
    executed?: Array<{tool_id: string; outcome: string}>; rejected?: Array<{tool_id: string; code: string}>;
  } | null;
  note?: string | null;
  memory_recall?: {
    state: 'not_extracted' | 'not_visible' | 'no_match' | 'not_injected' | 'injected' | 'used_source';
    source_message_ids: string[];
    expression: 'quoted' | 'no_literal_match' | null;
  } | null;
}

export interface UserInfo {
  id: string;
  username: string;
  role: string;
  subject_id: string;
  display_name: string;
  /** 首次安装的随机口令还没改过；为 true 时后端除 /v1/auth/* 外全部 403 */
  must_change_password?: boolean;
}

export interface AuthResponse {
  schema_version: string;
  user: UserInfo;
  config_revision: number;
  test_mode: boolean;
  csrf_token: string;
}

export interface ErrorPayload {
  code: string;
  message: string;
  retriable: boolean;
  detail?: string | null;
  trace_id?: string | null;
}

export interface StopResponse {
  turn_id: string;
  state: TurnState;
  was_running?: boolean;
}

/* ---------------------------------------------------------------- 设置 */

/** 供应商内的型号。停用保留原分配，窗口和输出上限只作用于这一个型号。 */
export interface ProviderModel {
  model_id: string;
  note: string;
  enabled: boolean;
  context_window_tokens?: number | null;
  max_output_tokens?: number | null;
}

export interface ModelRequestPolicy {
  first_response_seconds: number;
  timeout_seconds: number;
  max_output_tokens: number | null;
  daily_token_limit: number | null;
}

export type RequestMode = 'inherit' | 'custom';

export interface ProviderView {
  request_mode?: RequestMode;
  first_response_seconds?: number;
  effective_max_output_tokens?: number | null;
  provider_id: string;
  kind: string;
  /**
   * 这家**能服务哪些能力**（chat / embed / rerank …）。
   * 默认槽位只收 chat：把嵌入供应商填进「快速」，发布能成功、调用必失败。
   */
  capabilities?: string[];
  base_url: string | null;
  enabled: boolean;
  has_secret: boolean;
  secret_last4: string;
  secret_fingerprint: string;
  extra: Record<string, unknown>;
  models: ProviderModel[];
  /** 时限为解析后的值。供应商日限额独立于共享额度。 */
  timeout_seconds: number;
  max_output_tokens: number | null;
  daily_token_limit: number | null;
}

/**
 * 一个职责绑定：只回答"交给哪家供应商的哪个模型"。
 *
 * 超时 / 输出上限 / 日额度**不在这里**——它们在 `ProviderView` 上。
 * 原来这四项挂在这里，同一家供应商下的五个职责各有各的一份，
 * 改一次要改五处，而且默认值会悄悄盖掉供应商的设置。
 */
export interface ProfileView {
  profile: string;
  provider_id: string;
  model_id: string;
  fallback_provider_id: string | null;
  fallback_model_id: string | null;
  enabled: boolean;
  /**
   * `explicit` = 用户单独指定了这个模型；`slot` = 跟随默认槽位或上游职责
   * （此时 provider_id / model_id 一定是空的）。
   */
  mode: BindingMode;
}

export type BindingMode = 'explicit' | 'slot' | 'fixed' | 'default' | 'action';

export type ModelRef = { provider_id: string; model_id: string };
export type Scene = 'message' | 'realtime' | 'live';
export type ModelChoice = ModelRef & {
  fallback_provider_id?: string | null;
  fallback_model_id?: string | null;
};
export type SpeechChoice = Required<ModelChoice>;
export type SpeechGroup = SpeechChoice & { endpoints: string[] };
export interface ModelRouting {
  default_model: ModelChoice | null;
  paused: boolean;
  reflection_daily_limit?: number;
  scenes: Partial<Record<Scene, SpeechChoice>>;
  groups: SpeechGroup[];
}
export interface SpeechEndpoint {
  state?: 'available' | 'unconnected' | 'disabled' | 'deleted';
  key: string;
  label: string;
  scene: Scene;
  available: boolean;
  source: 'group' | 'scene' | 'speech';
  effective: ModelRef | null;
  reason: string;
}
export interface ModelPatch {
  request_policy?: ModelRequestPolicy;
  providers?: ProviderDraftInput[];
  profiles?: ProfileDraftInput[];
  model_routing?: ModelRouting;
  test_mode?: boolean;
  log_access_denials?: boolean;
}

export type ResolutionSource = 'explicit' | 'slot' | 'inherited' | 'legacy_fallback' | 'unavailable';

/** 旧服务端没有缓存统计。只有明确报告缓存读取量的输入才进入分母。 */
interface DailyUsage {
  estimated: boolean;
  cache_input_tokens?: number;
  cached_tokens?: number;
  cache_hit_ratio?: number | null;
}

export interface ProviderUsage extends DailyUsage {
  day: string;
  used_tokens: number;
  calls?: number | null;
}

/** 今日有成功调用记录的模型路由。未覆盖的协议不能按零用量处理。 */
export interface ProfileUsage extends DailyUsage {
  profile: string;
  calls: number;
  tokens: number;
}

/**
 * 一个职责**最后会跑哪个模型**——由服务端算好，前端只显示。
 *
 * 前端**不要**自己根据 `profiles` / `slots` 再判一次：回退规则实现两遍，
 * 两边迟早不一致，症状是"界面写着 A、实际跑 B"，用户永远查不出来。
 */
export interface ProfileResolution {
  profile: string;
  /** 该职责所属的槽位（嵌入/重排没有槽位 → null）。 */
  slot: string | null;
  /** 该职责默认跟随的上游职责。旧版服务端不返回此字段。 */
  follows?: string | null;
  source: ResolutionSource;
  effective: { provider_id: string; model_id: string } | null;
  /** 用户单独指定过什么。只有"指定了但没用上"时才非空（界面标「已回退」）。 */
  requested: { provider_id: string; model_id: string } | null;
  fell_back: boolean;
  enabled: boolean;
  /** `unavailable` 的具体原因，中文，可直接显示。 */
  reason: string;
}

/** 一个默认槽位（快速 / 创作 / 识图 / 视频 / 日常）。 */
export interface SlotView {
  slot: string;
  label: string;
  hint: string;
  provider_id: string;
  model_id: string;
  configured: boolean;
  /** 供应商 enabled **且** 模型 enabled。没配 ≠ 坏了，所以两个字段分开。 */
  usable: boolean;
  /** 哪些职责跟着它（服务端算的，别在前端抄一份映射表）。 */
  roles: string[];
}

export interface SlotDraftInput {
  slot: string;
  provider_id: string;
  model_id: string;
}

/** 快速配置二次确认里的一行。 */
export interface QuickConfigRow {
  profile: string;
  slot: string | null;
  follows?: string;
  slot_label: string;
  provider_id: string | null;
  model_id: string | null;
  change: string;
  change_kind: 'override' | 'same' | 'repair' | 'unavailable';
}

export interface QuickConfigPreview {
  schema_version: string;
  rows: QuickConfigRow[];
  /** 本身不被重置、但会随上游改变的职责。 */
  inherited_changes?: Array<{
    profile: string;
    follows: string;
    before: ProfileResolution['effective'];
    after: ProfileResolution['effective'];
  }>;
  /** 点确认后应当写入的那份草稿，原样发回 `saveDraft` 即可。 */
  profiles: ProfileDraftInput[];
  summary: {
    total: number;
    overrides: number;
    unchanged: number;
    repairs: number;
    still_unavailable: number;
  };
}

export interface ResolveResponse {
  request_policy?: ModelRequestPolicy;
  providers?: (Pick<ProviderView, 'provider_id' | 'max_output_tokens' | 'models'> &
    Partial<Pick<ProviderView, 'request_mode' | 'effective_max_output_tokens' |
      'first_response_seconds' | 'timeout_seconds' | 'daily_token_limit'>>)[];
  revision?: number;
  model_routing?: ModelRouting;
  speech_endpoints?: SpeechEndpoint[];
  schema_version: string;
  slots: SlotView[];
  profile_resolutions: ProfileResolution[];
  /** 草稿生效后实际提供检索能力的来源。旧服务端可能不返回。 */
  memory_sources?: Record<string, MemorySource>;
}

export interface RevisionView {
  revision: number;
  state: string;
  created_at: string | null;
  published_at: string | null;
  note: string | null;
  validation_errors: ValidationIssue[];
}

export interface ValidationIssue {
  field: string;
  message: string;
  /** error 阻断发布；warning 只提示（例如某个供应商还没存密钥）。 */
  severity?: 'error' | 'warning';
}

export type GistMode = 'off' | 'shadow' | 'active' | 'records';

export interface ArchiveWindow {
  id: string;
  instance?: string | null;
  receiver?: string | null;
  title: string;
  channel: string;
}

export interface ArchiveModel {
  model_id: string;
  destination: string;
  model_ref: string;
}

export interface ArchiveInspection {
  gist_mode: GistMode;
  state: 'disabled' | 'unavailable' | 'paused' | 'queued' | 'pending' | 'processed' | 'choose' | 'ready' | 'needs_model';
  windows: ArchiveWindow[];
  window_id: string | null;
  items: GistLink[];
  scope_ref?: string;
  model?: ArchiveModel | null;
  characters?: number;
  cursor?: number;
  section_length?: number;
}

export interface HistorySelection {
  scope?: 'all' | 'messages' | 'imports';
  window_id?: string;
  model_ref?: string;
  scope_ref?: string;
  allow_model_transfer?: boolean;
}

export interface GistHistory {
  excluded?: Partial<Record<'indirect' | 'forward' | 'length' | 'no_index', number>>;
  state: 'idle' | 'running' | 'paused' | 'complete' | 'cancelled';
  eligible?: number;
  run?: string;
  queued: number;
  skipped: number;
  projected?: number;
  scope?: HistorySelection['scope'];
  messages?: number;
  imports?: {
    eligible: number;
    needs_window: number;
    needs_model: number;
    covered: number;
    windows: ArchiveWindow[];
    window_id: string | null;
    model: ArchiveModel | null;
    model_characters: number;
    scope_ref: string | null;
    section_length: number;
  };
}

export interface GistLink {
  id: string;
  revision: number;
  title: string;
  kind?: 'live' | 'history' | 'period' | 'confirmed' | 'archive';
  mentioned_at?: string;
  muted?: boolean;
  via?: 'object' | 'topic' | 'followup' | 'impression';
  label?: string;
}

export interface GistDetail {
  archive_positions?: number[];
  can_review?: boolean;
  can_unmerge?: boolean;
  time_source?: number;
  related?: GistLink[];
  kind?: GistLink['kind'];
  mentioned_at?: string;
  since?: string | null;
  relation?: 'merge' | 'impression' | 'update' | 'followup' | null;
  id: string;
  revision: number;
  title: string;
  gist: string;
  detail: string | null;
  muted: boolean;
  edited: boolean;
  source_count: number;
}

export interface GistSource {
  role: 'user' | 'actor' | 'archive';
  at: string;
  text: string;
  memory_id?: string;
  source?: string;
  corrected?: boolean;
  span?: [number, number] | null;
}

export interface MemoryPolicy {
  gist_mode?: GistMode;
  gist_processing?: boolean;
  relative_score_floor: number;
  rerank_top_n: number;
  recency_half_life_days: number;
  max_retention_days: number;
  max_injected_memories: number;
}

/* ------------------------------------------------------------ 记忆内容页 */

/** 契约里 `kind` 是 episode / assertion / procedure 三选一（`contracts/v1`）。 */
export type MemoryKind = 'episode' | 'assertion' | 'procedure';
export type MemoryLibraryKind = MemoryKind | 'knowledge' | 'plan' | 'impression' | 'material';
export type MemoryPlanState = 'pending' | 'overdue' | 'reminder_delivered' | 'missed'
  | 'undeliverable' | 'cancelled' | 'unconfirmed';

/** `GET /v1/memory` 的 include 取值；不传（null）= 只看现行记忆。 */
export type MemoryInclude = 'retracted' | 'archived' | 'all';

/**
 * 一条长期记忆（docs/API-WEB-V1.md §10.1 的完整形状）。
 *
 * **没有单条详情端点**：详情只能从列表里这一份数据渲染，别再造一个
 * `GET /v1/memory/{id}` 的假设。
 */
export interface MemoryActivitySource {
  activity_id: string;
  evidence: string;
  evidence_kind: 'observed' | 'user_confirmed';
  completed_at: string | null;
  observations: { message_id: string; observed_at: string }[];
  desktop_receipt_id?: string;
}

export interface MemoryRecord {
  memory_id: string;
  kind: string;
  text: string;
  origin: string;
  visibility: string;
  confidence: number | null;
  retracted: boolean;
  retract_reason: string | null;
  supersedes: string | null;
  superseded_by: string | null;
  source_event_ids: string[];
  source_message_id?: string;
  source_window_id?: string;
  source_account?: string | null;
  source_visibility?: string;
  source_role?: 'self_report' | 'user_correction' | 'conversation' | 'actor_impression'
    | 'actor_commitment' | 'media_description';
  source_url?: string | null;
  observed_at?: string | null;
  occurred_at?: string | null;
  valid_from?: string | null;
  valid_until: string | null;
  created_at: string | null;
  archived_at: string | null;
  can_edit?: boolean;
  can_correct?: boolean;
  pinned?: boolean;
  due_at?: string | null;
  plan_state?: MemoryPlanState;
  record_type?: 'memory' | 'experience' | 'self_experience' | 'knowledge' | 'commitment' | 'material';
  /** 从 AstrBot 导入的条目才有；字段见 docs/ASTRBOT-MEMORY-IMPORT.md。 */
  import_source?: MemoryImportSource;
  archive_speakers?: { entity_id: string; name: string; source_event_id: string }[];
}

export interface MemorySourceEvidence {
  message_id?: string;
  window_id?: string;
  commitment_id?: string;
  role: 'user' | 'actor' | 'commitment';
  text: string;
  created_at: string;
  state?: string;
}

export interface ConversationMemorySource {
  text: string;
  created_at: string;
  message_id?: string;
  window_id?: string;
  role?: 'user' | 'actor';
  context?: MemorySourceEvidence[];
}

/**
 * 导入条目的原始来源（`import_source`）。
 *
 * 时间字段**可能为空**（原记录没有发生时间、没有有效期），页面上不许拿
 * `created_at` 去顶替 `occurred_at`——那是两条不同的时间。
 */
export interface MemoryImportSource {
  source: string;
  source_plugin?: string;
  library?: string;
  persona_id?: string;
  export_format?: string;
  sayability?: string;
  record_id: string;
  memory_type: string;
  platform: string;
  session_id: string;
  /** 原始会话范围：private / group。旧导入文件没有这个字段。 */
  scope?: string;
  /** 群聊导入才有。 */
  group_id?: string;
  group_name?: string;
  /** 原始可见范围；群聊应为 group_scope，私聊为 private_pair/subject_private。 */
  visibility?: string;
  bot_qq: string;
  owner_qq: string;
  occurred_at: string | null;
  created_at: string;
  updated_at: string;
  valid_from: string | null;
  valid_to: string | null;
}

/**
 * `GET /v1/memory?view=library&source=...` 的来源筛选取值（闭集）。
 *
 * 不叫 `MemorySource`：那个名字已经是「嵌入/重排由什么提供」（binding/env），
 * 两者含义无关，同名会让调用方以为可以互换。
 */
export type MemoryImportSourceFilter = 'astrbot' | 'astrbot_memory_companion' | 'astrbot_livingmemory';

export type MemoryObjectKind = 'person' | 'group' | 'place' | 'item' | 'work' | 'pet' | 'topic' | 'project' | 'org';

export interface MemoryObjectAnnotation {
  kind: MemoryObjectKind;
  name: string;
  object_id?: string;
}

export interface MemoryObject {
  entity_id: string;
  name: string;
  kind: string;
  aliases: string[];
  count: number;
  last_recorded_at?: string;
}

export interface MemoryObjectList {
  objects: MemoryObject[];
}

export interface MemoryListResponse {
  gist_mode?: GistMode;
  memories: MemoryRecord[];
  /** 单次返回上限（1..200，默认 50）。 */
  limit: number;
  /** 当前 include 口径下的总行数（不受 limit 截断）。 */
  total: number;
  /** `total > offset + memories.length`：还有更早的页。 */
  has_more: boolean;
  /** 回显请求里的原始值；默认不传时为 null。 */
  include: string | null;
  /** 只在按来源筛选时回显（`view=library&source=...`）。 */
  source?: string;
  /**
   * 只在有搜索词或来源筛选时回显；翻页时加上 `limit`。
   * 注意服务端**不回显 `q`**（`read_library` 只写 `offset`），前端要靠自己
   * 记下"这批数据对应哪个查询"，不能读这个字段判断。
   */
  offset?: number;
  note?: string;
  extraction?: { state: string; at: string | null } | null;
}

/* ------------------------------------------------------------ 记忆星图（/v1/memory/graph） */

export type MemoryGraphState = 'ready' | 'purging' | 'empty' | (string & {});

export interface MemoryGraphQuery {
  snapshot?: string;
  from_at?: string | null;
  to_at?: string | null;
  limit?: number;
  offset?: number;
}

export interface MemoryGraphEvent {
  id: string;
  node_type?: 'event';
  summary: string;
  summary_origin: string;
  visibility?: string;
  source_visibility: string;
  source_window_id: string | null;
  occurred_start: string;
  occurred_end: string;
  source_event_ids: string[];
  confidence: number | null;
  source_count: number;
  source_ids: string[];
}

export interface MemoryGraphTheme {
  id: string;
  node_type?: 'theme';
  summary: string;
  summary_origin: string;
  visibility?: string;
  source_visibility: string;
  source_window_id: string | null;
  period_start: string;
  period_end: string;
  topic_terms: string[];
  confidence: number | null;
  event_ids: string[];
}

export type MemoryGraphPoint = [id: string, occurredStart: string, title: string];

export interface MemoryGraphResponse {
  points?: MemoryGraphPoint[];
  snapshot?: string;
  pending?: number;
  oldest_pending_seconds?: number | null;
  retryable?: number;
  gist_mode?: GistMode;
  gist_processing?: boolean;
  graph_version: string;
  generated_at: string | null;
  state: MemoryGraphState;
  events: MemoryGraphEvent[];
  themes: MemoryGraphTheme[];
  unclustered_event_ids: string[];
  total_events: number;
  total_themes: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export type MemoryGraphEvents = Omit<MemoryGraphResponse, 'themes' | 'total_themes' | 'unclustered_event_ids'> & {
  part: 'events';
};

export type MemoryGraphThemes = Pick<MemoryGraphResponse, 'state' | 'themes' | 'total_themes' | 'points'> & {
  part: 'themes';
};

export interface MemoryGraphSource {
  source_id: string;
  source_kind: 'memory' | 'episode' | (string & {});
  text: string;
  occurred_at: string;
  origin: string;
  visibility: string;
  source_visibility: string;
  source_window_id: string | null;
  source_message_id: string | null;
  source_event_ids: string[];
  can_open_original: boolean;
}

export interface MemoryGraphEventDetail extends MemoryGraphEvent {
  experience?: GistDetail;
  sources: MemoryGraphSource[];
}

export interface MemoryGraphThemeDetail extends MemoryGraphTheme {
  experience?: GistDetail;
  events: MemoryGraphEventDetail[];
}

export interface MemoryGraphRebuildRequest {
  max_sources?: number;
}

export interface MemoryGraphRebuildResponse {
  graph_version: string;
  state: MemoryGraphState;
  events: number;
  themes: number;
  sources: number;
  skipped_sources: number;
  built_at: string;
}

/* ------------------------------------------------ 从 AstrBot 导入（契约见同名文档） */

export interface MemoryImportSourcePair {
  owner_qq: string;
  bot_qq: string;
  persona_id?: string;
}

export interface MemoryImportSourceChoices {
  sources: MemoryImportSourcePair[];
}

export interface MemoryBindingChoices {
  bindings: Array<{id: string; namespace: string; receiver: string; account: string}>;
}

/** 服务端确定的目标：`qq` 是本人，`bot_qq` 是导出的旧 Bot。 */
export interface MemoryImportDestination {
  subject_id: string;
  display_name: string;
  qq: string;
  bot_qq: string;
}

/** 预览里的真实样本（最多 12 条，文本最多 400 字）。 */
export interface MemoryImportSample {
  source_id: string;
  plugin?: string;
  kind: 'episode' | 'assertion';
  text: string;
  occurred_at: string | null;
  created_at: string;
  valid_until: string | null;
  /** 群聊导入预览才有。 */
  scope?: 'private' | 'group';
}

/** 跳过原因（闭集，页面文案见 SKIP_REASON_TEXT）。 */
export type MemoryImportSkipReason =
  | 'invalid_record'
  | 'outside_private_pair'
  | 'unsupported_memory'
  | 'inactive'
  | 'not_reviewed'
  | 'restricted'
  | 'not_yet_valid'
  | 'expired'
  | 'retention_expired'
  | 'group_not_selected'
  | 'forgotten';

export interface MemoryImportCounts {
  total: number;
  accepted?: number;
  imported?: number;
  duplicates: number;
  skipped: number;
  speaker_links?: number;
  formats?: Record<string, number>;
  incomplete?: string[];
  source_persona?: string;
  library?: string;
  changed?: number;
  linked_sources?: number;
  inherited_forgets?: number;
  withdrawn?: number;
  experiences?: number;
  needs_model?: number;
  skip_reasons: Partial<Record<MemoryImportSkipReason, number>>;
  /** 按私聊/群聊分项；旧后端没有这个字段。 */
  scope_counts?: Partial<Record<'private' | 'group', number>>;
  scope_skip_reasons?: Partial<Record<'private' | 'group' | 'unknown', Partial<Record<MemoryImportSkipReason, number>>>>;
}

export interface MemoryImportPreview extends MemoryImportCounts {
  binding_id?: string;
  binding_namespace?: string;
  destination: MemoryImportDestination;
  windows?: ArchiveWindow[];
  window_id?: string | null;
  gist_mode?: GistMode;
  can_consolidate?: boolean;
  accepted: number;
  sample: MemoryImportSample[];
  /** 没有可导入条目或可补人物关联时为 null。 */
  confirmation_token: string | null;
  /** 没有确认令牌时为 null。 */
  expires_at: string | null;
}

export interface MemoryImportCommit extends MemoryImportCounts {
  destination: MemoryImportDestination;
  imported: number;
  queued?: number;
}

export interface CoreMemoryItem {
  source_memory_id?: string;
  core_id: string;
  label: string;
  text: string;
  priority: number;
  scope: string;
  origin_kind: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface CoreMemoryListResponse {
  items: CoreMemoryItem[];
  char_budget?: number | null;
  /** 旧服务端可返回条数上限，新建条目默认不限。 */
  limit: number | null;
  note?: string;
}

export interface CoreMemoryInput {
  label: string;
  text: string;
  priority: number;
  scope: 'private' | 'group' | 'global';
}

export interface LifePolicy {
  scene_ttl_minutes: number;
  social_load_per_turn: number;
  social_load_decay_per_hour: number;
  max_live_plans: number;
}

export type GroupLimit = number | 'unlimited' | { minutes: number; turns: number };

export interface DialoguePolicy {
  call_voices?: Record<string, string>;
  direct_inbound_debug?: boolean;
  group_turn_budget: GroupLimit;
  group_attention_deferred?: boolean;
  proactive_delivery_enabled?: number | boolean;
  proactive_daily_limit: number;
  quiet_start_minute: number;
  quiet_end_minute: number;
  private_reply_preference?: string;
  private_may_stay_silent: number | boolean;
  rest_may_skip: number | boolean;
  /** QQ 等异步渠道私聊的连发合并（后端默认开）。 */
  inbound_merge_enabled?: boolean;
  /** QQ 等异步渠道私聊的「有空才回」（后端默认开）。 */
  reply_when_available?: boolean;
  group_reply_delivery_enabled: number | boolean;
  tools_enabled?: boolean;
  browser_search_enabled?: boolean;
  bilibili_search_enabled?: boolean;
  /**
   * 她**愿不愿意开口说话**的倾向档位。设置页「⑤ 对话与主动性」。
   * 对应后端 `ports/config.py::VoiceWillingness`（§17.4）。
   *
   * **这是倾向，不是概率**：三档之间没有 0.3/0.7 的映射，不抽随机数。
   * 每档只转成一段提示词倾向，由她自己决定这一条说还是打。
   * 服务端默认 `natural`；非法值也退回 `natural`。
   */
  voice_preference?: string;
  voice_willingness?: VoiceWillingness;
  /**
   * 她要用的**音色**。对应后端 `ports/config.py::VoiceSetting`。
   *
   * 缺省（`undefined`）与 `{kind: null}` 都表示"还没配"——那时运行时降级发文字。
   * 页面**不得**把它显示成"可用"。
   */
  voice?: VoiceSetting;
}

/**
 * 可以配音色的三家。取值与后端 `VoiceKind` / `ports/model.ProviderKind` 逐字一致。
 *
 * **没有统一的 `voice_key`**（§17.2 撤销了跨厂商映射表）：同一个"温柔"在三家
 * 是三个完全不同的值。所以 `kind` 只回答"这套参数是给谁的"，不承担翻译。
 */
export type VoiceKind = 'minimax_tts' | 'fishaudio_tts' | 'mimo_tts';

/**
 * 一套音色参数。与后端 `ports/config.py::VoiceSetting` 一一对应。
 *
 * ## 字段按家归属，**不是并集都能填**
 *
 * - `minimax_tts`：`voice_id` + speed / vol / pitch / emotion
 * - `fishaudio_tts`：**只有** `voice_id`（那边叫 reference_id）——没有 speed/vol/pitch
 * - `mimo_tts`：**只有** `reference_asset_id`（走 voiceclone，由上传接口拿到）
 *
 * 后端对"多填了别家的"不报错（它只判"缺该有的"），所以**清理残留字段是界面的
 * 责任**：`speed` 留在 mimo 配置里不会生效，但会让人以为它生效。
 */
export interface VoiceSetting {
  kind: VoiceKind | null;
  /** MiniMax 的 `voice_id`，**也是** FishAudio 的 `reference_id`（由 kind 决定是哪种）。 */
  voice_id: string | null;
  /** MiMo 的参考素材 id（`media_assets.digest`，64 位十六进制）。**不是字节**。 */
  reference_asset_id: string | null;
  speed: number;
  vol: number;
  pitch: number;
  /** 默认 `null` = 不发。猜一个 emotion 会让语音听起来莫名其妙。 */
  emotion: string | null;
}

/**
 * 参考音频上传的成功返回（`POST /v1/settings/speech/voice-reference`）。
 *
 * `asset_id` 直接填进 `voice.reference_asset_id`；`format` / `size_bytes` 用于
 * 在页面上说清"传进来的是什么"，免得用户以为扩展名对了就行（后端按字节头判定）。
 */
export interface VoiceReferenceUpload {
  schema_version: string;
  asset_id: string;
  format: string;
  mime_type: string;
  size_bytes: number;
  duration_ms: number | null;
  retention_days: number;
}

/**
 * 语音意愿档位。与后端 `ports/config.py::VoiceWillingness` 一一对应（§17.4）。
 *
 * - `reserved` 少用语音
 * - `natural` 自然选择（默认）
 * - `expressive` 多用语音
 *
 * 任何档位都允许她选择任一种表达；对方明确的「请文字／不方便听」优先。
 */
export type VoiceWillingness = 'reserved' | 'natural' | 'expressive';

/**
 * 出站附件的类型。**必须显式给出**，不由引用内容猜。
 *
 * 为什么重要：一个 `asset:abc` 既可能是图片也可能是语音。猜错的后果是
 * "语音被当图片发出去"——用户只会看到一张图，不会有任何报错。
 */
export type AttachmentKind = 'image' | 'audio' | 'video' | 'file';

/**
 * 一个**类型化**的出站附件。与后端 `contracts/v1.py::OutboundAttachment` 对应。
 *
 * 语音消息的**平台侧**形态是：`text=""` + 一条 `kind: 'audio'` 附件，
 * **无 caption、无正文**（§17.5）。后台能看到的「语音标签 + 文字」是
 * 另一个**投影**，由后台接口从 Message.text 取，不是从附件或 wire 消息取。
 * 正文绝不复制进附件——复制一份必然出现"两份不一致该信哪个"。
 */
export interface OutboundAttachment {
  kind: AttachmentKind;
  /** 平台侧引用：URL、不透明 id，或 `asset:<id>`。 */
  ref: string;
  mime_type?: string | null;
  caption?: string | null;
}

export interface SettingsConfig {
  request_policy?: ModelRequestPolicy;
  model_routing?: ModelRouting;
  speech_endpoints?: SpeechEndpoint[];
  schema_version: string;
  revision: number;
  test_mode: boolean;
  /**
   * 入站白名单拒绝是否逐条写日志。**只影响日志量，不影响拒绝本身**。
   * 它存在配置修订里（与 `test_mode` 同层），所以开关走草稿→发布流程。
   */
  log_access_denials: boolean;
  memory: MemoryPolicy;
  life: LifePolicy;
  dialogue: DialoguePolicy;
  providers: ProviderView[];
  profiles: ProfileView[];
  revisions: RevisionView[];
  known_kinds: string[];
  /** 服务端按协议声明的能力。用于尚未发布的新供应商或协议改动。 */
  kind_capabilities?: Record<string, string[]>;
  known_profiles: string[];
  /** 默认槽位（快速 / 创作 / 识图 / 视频 / 日常）。 */
  slots: SlotView[];
  /**
   * 每个职责最后会跑哪个模型。**服务端算的**，界面「实际生效」那一列直接用它。
   * 改草稿时用 `POST /settings/resolve` 拿同一份结论，不要在浏览器里重算。
   */
  profile_resolutions: ProfileResolution[];
  /**
   * 每个职责**需要哪种能力**（chat / embed / rerank …）。
   * 绑定下拉据此过滤：`profile_capabilities[role]` 必须出现在供应商的
   * `capabilities` 里。**服务端是唯一真源**，前端不自己维护 kind → 能力表。
   */
  profile_capabilities?: Record<string, string | null>;
  /**
   * 嵌入/重排当前的能力来源：`binding`（网页绑定）/ `env`（环境变量）/
   * `null`（都没有 = 该能力实际关闭）。
   *
   * 为什么不能只看"有没有绑定"：老部署用的是 `LING_EMBEDDING_*` /
   * `LING_RERANK_*`，把 env 配好的部署报成"没配"，用户会去乱改。
   */
  memory_sources?: Record<string, MemorySource>;
  reserved_profiles?: Record<string, string>;
  /** 未绑定职责 → 具体会失去什么。系统不报错，只会静默降级。 */
  unbound_degradations?: Record<string, string>;
}

/** 记忆类能力（嵌入/重排）当前由什么提供。`null` = 两处都没配。 */
export type MemorySource = 'binding' | 'env' | null;

export interface DraftResponse {
  revision: number;
  base_revision?: number;
  state: string;
  validation_errors: ValidationIssue[];
}

/**
 * 接入器（`GET /v1/settings/connectors`）的视图。
 *
 * `disabled` 表示账号或渠道已停用。`http_received` 表示观测到 OneBot HTTP 上报。
 *
 * 契约见 `src/ling/contracts/v1.py` 的 `ConnectorsOut`；字段注册表见
 * `src/ling/settings/connector_fields.py`。
 */
export type ConnectorStatus =
  | 'not_configured'
  | 'disabled'
  | 'configured_disconnected'
  | 'connected'
  | 'http_received';

/**
 * 字段四档（`ling/settings/connector_fields.py:23-29`）。
 *
 * `list` 是名单：GET 回字符串数组，PUT 接受数组或逗号拼接的字符串，
 * 后端 `normalize_list` 会 trim/去空/去重，**但绝不转成数字**
 * （QQ 号可能有前导零）。
 */
export type ConnectorFieldKind = 'secret' | 'text' | 'switch' | 'list';

/** 有效值从哪来：DB 覆盖 > 进程启动时的 env 快照 > 代码默认值。 */
export type ConnectorFieldSource = 'db' | 'env' | 'default';

/**
 * 一项配置。
 *
 * **密钥只有 `configured` / `set` / `preview`**（`kind==='secret'` 时 `value`
 * 恒为 null）：后端连值都不放进视图对象，页面不存在"显示/隐藏密钥"这条路径。
 * `preview` 是 owner 才拿到的前 7 字符 + `••••`，**只在要点开编辑时才显示**，
 * 不作为输入框的回显值（那等于把一个可用的凭据明文画在屏幕上）。
 */
export interface ConnectorField {
  /** 注册表里的固定键名，同时也是 PUT 的 `set` / `clear` 里的键 */
  key: string;
  /** 与 `key` 相同的兼容别名（旧后端/旧前端读它） */
  name: string;
  scope: string;
  kind: ConnectorFieldKind;
  label: string;
  /** 控件提示：text / password / switch / list / select（纯展示，不是校验依据） */
  control: string;
  /** 这一项是否允许在网页上改（注册表里的 `editable`） */
  editable: boolean;
  source: ConnectorFieldSource | string;
  /** 有效值非空（**不等于"DB 里有覆盖"**） */
  configured: boolean;
  /** `configured` 的兼容别名 */
  set: boolean;
  /** 非密钥的规范化值；密钥恒 null。switch 给布尔，list 给数组 */
  value: string | boolean | string[] | null;
  /** 密钥预览（前 7 字符 + ••••）；非密钥或非 owner 为 null */
  preview: string | null;
}

export interface ConnectorRuntime {
  /** 当前长连接数，HTTP 上报时可为 null */
  connections: number | null;
  /** 本次运行收到的帧和事件总数。 */
  received: number | null;
  /** OneBot 收到的 HTTP 上报数，已计入 received。 */
  http_received?: number;
}

/**
 * 一个 scope 的**生效**状态（`ConnectorActivationOut`）。
 *
 * `activating` 只是"候选落库、正在切换"，只有 `active` 才算生效；
 * `rolled_back` 是失败且已恢复旧配置；`degraded` 要么本地生效但远端没连上，
 * 要么回退本身也失败——两者都**不是成功**。
 */
export interface ConnectorActivation {
  scope: string;
  state: string;
  generation: number;
  active_generation: number;
  candidate_generation: number | null;
  active_revision_id: string | null;
  candidate_revision_id: string | null;
  last_revision_id: string | null;
  last_state: string | null;
  started_at: string | null;
  activated_at: string | null;
  error_code: string | null;
  /** 可以展示给人看的一句话（不含异常原文） */
  error_safe: string | null;
  ack_count: number;
  expected_count: number;
}

export interface ConnectorView {
  id: string;
  label: string;
  /** 凭据齐不齐（与总览 connectivity 同源，不另判一套） */
  configured: boolean;
  enabled: boolean;
  status: ConnectorStatus | string;
  status_reason: string;
  status_message: string;
  /** 一句"怎么改"，点名真实环境变量 */
  guidance: string;
  /** owner 为 true；非 owner 只读（PUT 会 403） */
  editable: boolean;
  /** 值落在 DB 覆盖层（容器根目录只读，写不了 .env） */
  storage: string;
  /** 并发代际：PUT 的 `If-Match` 用它 */
  generation: number;
  activation: ConnectorActivation;
  fields: ConnectorField[];
  runtime: ConnectorRuntime;
}

/**
 * 出入许可（白名单）组：参与同一套 generation，但不重建长连接。
 * 它**不是**一个"渠道"，所以单独一段而不是混进 `connectors`。
 */
export interface ConnectorAccessGroup {
  id: string;
  generation: number;
  activation: ConnectorActivation;
  editable: boolean;
  fields: ConnectorField[];
}

export type IntakeAction = 'pause' | 'resume' | 'archive' | 'participate';

export interface GroupIntake {
  wants_live?: boolean;
  group_reply_enabled?: boolean;
  state: 'paused' | 'locked' | 'syncing' | 'reconnect' | 'unverified' | 'waiting' | 'received' | 'archived';
  requested: boolean;
  managed: boolean;
  revision: number;
  api_applied: boolean;
  worker_applied: boolean;
  issue: 'locked' | 'deployment_mismatch' | 'service_unavailable' | null;
  can_change: boolean;
  live: boolean;
  verified: boolean;
  received_at: string | null;
  paused_count: number;
  paused_at: string | null;
}

export interface ConnectorsResponse {
  /** 各平台实际读取的账号。旧版缺此字段，不能推断其他账号的设置。 */
  instances?: Record<string, string>;
  schema_version: string;
  as_of: string;
  /** 当前登录者是不是 owner（非 owner 页面不给编辑入口） */
  can_edit: boolean;
  connectors: ConnectorView[];
  access: ConnectorAccessGroup;
  /**
   * 这次读的是哪个实例——**只在带 `?instance_id=` 读取时才有**。
   *
   * 有它，客户端才能自证"这份字段视图属于这个实例"；页面级读（不带实例）
   * 没有它，那份视图只代表默认实例。可选而非必有，正是因为老服务端/默认读
   * 不会给：客户端必须按**实际收到的响应**判断，不能假设它一定在。
   */
  instance_id?: string;
}

/**
 * 一个接入器实例（同属一个 scope 的"一条线"）。
 *
 * 契约：`src/ling/settings/connector_instances.py` 的 `instance_view()`，
 * 端点在 `/v1/settings/connectors/{scope}/instances`。
 *
 * 身份是 `(scope, instance_id)`：`instance_id` **建后不可变**，改名只改
 * `display_name`。配置保存（`PUT /v1/settings/connectors/{scope}?instance_id=`）
 * 认的是 `instance_id`，不是显示名——两者在列表里看起来很像，别混用。
 */
export interface ConnectorInstance {
  scope: string;
  /** 身份。派生自显示名，派生不出时是 `i-<8 位 hex>`。最长 16 字符。 */
  instance_id: string;
  display_name: string;
  /** 停用**不动**已保存的配置与修订链，只表示"这个实例现在不参与运行"。 */
  enabled: boolean;
  /**
   * 默认实例（`instance_id === 'default'`）为 false。
   *
   * **后端算好给的**，不是前端按字面量猜的：默认实例是存量配置的属主，
   * 删掉它会让读取路径静默读到"已删除"的状态。前端据此把删除按钮置灰，
   * 而不是让用户点了才收 409 `default_instance_protected`。
   */
  deletable: boolean;
  created_at: string | null;
  created_by: string | null;
  deleted_at: string | null;
}

/** `GET /v1/settings/connectors/{scope}/instances` 的返回。 */
export interface ConnectorInstancesResponse {
  schema_version: string;
  scope: string;
  /** 后端已按「默认实例最前、其余按创建时间」排好序，前端不再重排。 */
  items: ConnectorInstance[];
  include_deleted: boolean;
}

/** `POST` / `PUT` / `DELETE .../instances/...` 的返回：单个实例的最新状态。 */
export interface ConnectorInstanceResponse {
  schema_version: string;
  item: ConnectorInstance;
}

/**
 * `PUT /v1/settings/connectors/{scope}` 的请求体（`ConnectorChangeBody`）。
 *
 * - `set` 里**没出现的键 = 不改**；
 * - 密钥给空串 = **不改**（密码框总是空的，不能因此变成一次删除，
 *   见 `ling/settings/connector_service.py:198-205`）；
 * - `clear` = 删掉该键的覆盖、回退到 env/默认（**不是写空串**）；
 * - 同一个键同时出现在两边 → 422。
 */
export interface ConnectorChangeRequest {
  set: Record<string, string | boolean | string[]>;
  clear: string[];
  transport_check_id?: string;
}

export type OneBotMode = 'legacy' | 'reverse_ws' | 'forward_ws' | 'http';
export type OneBotListener = 'shared' | 'dedicated';

export interface OneBotTransport {
  instance_id: string;
  http_received?: number;
  generation: number;
  mode: OneBotMode;
  listener: OneBotListener | null;
  phase: 'disabled' | 'listening' | 'dialing' | 'verifying' | 'awaiting_owner' | 'ready' | 'disconnected' | 'blocked';
  identity: 'matched' | 'pending' | 'mismatch' | 'unverified';
  account_id: string | null;
  inbound: { last_private_at: string | null; last_group_at: string | null };
  actions: { read_probe: 'ok' | 'unknown' | 'failed'; last_confirmed_send_at: string | null };
  worker: 'ready' | 'unconfirmed' | 'disconnected' | 'incompatible';
  reason: string | null;
}

export interface OneBotCheck {
  instance_id: string;
  generation: number;
  expires_in?: number;
  ok: boolean;
  reason: string | null;
  transport_check_id: string | null;
  account_id: string | null;
}

/**
 * `PUT` 的返回。
 *
 * **202 不等于"已生效"**：终态看 `state`（`active` / `unchanged` /
 * `rolled_back` / `degraded`）。成功生效时 `generation +1`；回滚时
 * generation **不增**（旧配置仍在）。
 */
export interface ConnectorChangeResult {
  schema_version: string;
  operation_id: string;
  scope: string;
  generation: number;
  status: string;
  state: string;
  changed: boolean;
  revision_id: string | null;
  active_revision_id: string | null;
  ack_count: number;
  expected_count: number;
  started_at: string;
  finished_at: string;
  error_code: string | null;
  error_safe: string | null;
  timings: Record<string, number>;
}

/** `POST /v1/settings/connectors/reset` 里一个 scope 的结果。 */
export interface ConnectorResetResult {
  scope: string;
  /** unchanged / active / rolled_back / degraded / failed */
  state: string;
  /** 被清掉的键（回退到 env / 默认） */
  cleared: string[];
  operation_id?: string;
  generation?: number;
  error_code?: string;
  error_safe?: string;
}

/**
 * `POST /v1/settings/connectors/reset` 的返回：三个 scope 一个操作，
 * **全部成功才算成功**（`ok`）。任一 scope 重建失败会保留原 active，
 * 绝不把"部分恢复默认"报成成功。
 */
export interface ConnectorResetResponse {
  schema_version: string;
  ok: boolean;
  results: ConnectorResetResult[];
}

export interface SecretStatus {
  provider_id: string;
  has_secret: boolean;
  last4: string;
  fingerprint: string;
}

export interface ProbeResult {
  /** 单模型探测时后端会回填被测模型；目录探测没有这一项。 */
  model_id?: string;
  /** 单模型探测；旧服务端和目录探测没有 status。ok 仅表示已证实可用。 */
  status?: 'available' | 'inconclusive' | 'unavailable';
  provider_id: string;
  ok: boolean;
  detail: string;
  latency_ms: number;
  models: string[];
  /** 探测是只读的；这个时间戳只用于界面标注"检查发生在什么时候"。 */
  checked_at?: string;
}

/**
 * 供应商/模型的最近调用健康度（`GET /v1/settings/health`）。
 *
 * `health` 的键是 `provider_id/model_id`。服务端刻意不返回 `last_error`
 * 原文（可能带上游地址、请求 id），设置页只该说"正常/失败/熔断"。
 */
export interface ModelHealthEntry {
  consecutive_failures: number;
  open: boolean;
  last_latency_ms: number | null;
}

export interface ModelHealthResponse {
  revision: number;
  test_mode: boolean;
  health: Record<string, ModelHealthEntry>;
  profiles: Record<string, { provider_id: string; model_id: string; enabled: boolean }>;
}

export interface ProviderDraftInput {
  request_mode?: RequestMode;
  first_response_seconds?: number;
  provider_id: string;
  kind: string;
  base_url: string | null;
  enabled: boolean;
  extra?: Record<string, unknown>;
  /**
   * 这家**能服务哪些能力**。只读，来自 `/settings/config`。
   *
   * 新供应商或改协议时取 kind_capabilities，旧服务端未声明时保持未知。
   */
  capabilities?: string[];
  /** 不传 = 不改动服务端已有清单；新建供应商时传 []。 */
  models?: ProviderModel[];
  timeout_seconds: number;
  /** `-1` = 不限制（输入框留空时提交 -1）。 */
  max_output_tokens: number | null;
  /** `-1` = 不限制。 */
  daily_token_limit: number | null;
}

export interface ProfileDraftInput {
  profile: string;
  provider_id: string;
  model_id: string;
  fallback_provider_id: string | null;
  fallback_model_id: string | null;
  enabled: boolean;
  /** unbound 仅用于请求删除无默认来源的绑定，服务端不持久化该模式。 */
  mode: BindingMode | 'unbound';
}

/* ---------------------------------------------------------------- 角色 */

/**
 * 一个场景在人设下的样子。
 *
 * `text` 是生效值，`default_text` 是内置默认——两个都给是刻意的：界面上
 * 空着的输入框用默认值当占位提示，"恢复默认"也只需要清空，不用前端自己
 * 存一份默认（那份迟早和服务端走散）。
 */
export interface PersonaScenario {
  key: string;
  label: string;
  when: string;
  text: string;
  default_text: string;
  custom: boolean;
}

export interface Persona {
  persona_id: string;
  revision: number;
  name: string;
  display_name: string;
  system_prompt: string;
  traits: Record<string, unknown>;
  boundaries: string[];
  /** 只含覆盖，不含默认。 */
  scenario_prompts: Record<string, string>;
  scenarios: PersonaScenario[];
  anti_prompt_injection?: boolean;
  anti_prompt_leak?: boolean;
  deny_ai_assistant?: boolean;
  typing_chars_per_second?: number;
}

export interface PersonaUpdate {
  expected_revision?: number;
  display_name?: string;
  system_prompt?: string;
  traits?: Record<string, unknown>;
  boundaries?: string[];
  /** 整组替换：空串 = 恢复默认，缺键 = 没有覆盖。 */
  scenario_prompts?: Record<string, string>;
  anti_prompt_injection?: boolean;
  anti_prompt_leak?: boolean;
  deny_ai_assistant?: boolean;
  typing_chars_per_second?: number;
}

/**
 * 多人设列表里的一项（`GET /v1/personas`，契约见 `PersonaInput` / `PersonaOut`）。
 *
 * 与 `Persona`（当前激活的那一套，`GET /v1/persona`）是**同一份数据**，这里
 * 只是给列表端点一个明确的形状，并把两个"能缺就缺"的字段标成可选：
 *
 * - `id` 可能不单独给（旧实现只有 `persona_id`），读取一律走
 *   {@link personaId}，组件里不直接碰这两个键名；
 * - `created_at` 可能在旧后端里没有——卡片上的创建时间就会整行不出现，
 *   而不是画一个 `1970/01/01`。
 *
 * `is_active` 是"这一套正在生效"。后端若不在每个对象上带它，前端就退回
 * `GET /v1/persona` 的 `persona_id` 来判——两条路都给，界面上"当前使用"
 * 就不会因为后端少一个字段而消失。
 */
export type PersonaSummary = Persona & {
  /** 新契约的 id。缺失时回退 `persona_id`。 */
  id?: string;
  /** 列表端点上的激活标记；缺失时按 `active_persona_id` / `GET /v1/persona` 判。 */
  is_active?: boolean;
  /** ISO8601；**后端目前不给**（`PersonaListItem` 没有这一列）→ 卡片不显示时间行。 */
  created_at?: string | null;
  updated_at?: string | null;
  /**
   * `system_prompt` 的字数（`PersonaListItem.system_prompt_chars`）。
   *
   * 列表接口**刻意不带正文**（上限 20 万字符，带上会变成几百 KB），所以卡片上
   * 没有摘要时靠它说明"写了 N 字，点开看"。为 0 = 真的没写。
   */
  system_prompt_chars?: number;
  /** 列表可确认的设定，含场景补充。某一轮的可用内容另按受众和用途选择。 */
  has_content?: boolean;
  trait_count?: number;
  boundary_count?: number;
  scenario_count?: number;
  /** "4 个技能"徽章。缺失时不出徽章，不编数字。 */
  skill_count?: number | null;
  /** "使用 N 个工具"徽章。 */
  tool_count?: number | null;
  /** 发布态；缺失时按"未发布"处理。 */
  published?: boolean;
};

/**
 * 新建人格的请求体（`POST /v1/personas`，后端 `routes/persona.py::PersonaCreate`）。
 *
 * **没有 `name`**：库里那一列由服务端从 `display_name` 生成（`persona_<slug>-<6 位随机>`），
 * id 也由服务端生成。所以表单里只需要"她叫什么"。
 *
 * **空值不发送**：`system_prompt: ''` 和"没有这个键"在后端是两种意思
 * （前者可能被当成显式清空）。新建时两件事本来就等价，所以统一不发，
 * 让"空就是空"只由后端一处定义。
 */
export interface PersonaCreate {
  display_name?: string;
  system_prompt?: string;
  traits?: Record<string, unknown>;
  boundaries?: string[];
  scenario_prompts?: Record<string, string>;
  anti_prompt_injection?: boolean;
  anti_prompt_leak?: boolean;
  deny_ai_assistant?: boolean;
  typing_chars_per_second?: number;
}

/**
 * 人格列表的一次响应（`GET /v1/personas`）。
 *
 * 契约写的是"直接回 `Persona[]`"，但 REST 列表端点回包一层 `{personas: [...]}`
 * 也很常见。**两种形状都接受**（见 `api.listPersonas`）：读错形状的代价是
 * 整页"暂无人设"——一个非常容易被误当成"用户真的还没建人设"的失败。
 */
export interface PersonaListResponse {
  /** 后端实际字段名是 `items`（`PersonaListOut`）；`personas` 是接受别的写法。 */
  items?: PersonaSummary[];
  personas?: PersonaSummary[];
  /** 当前激活的人格 id（`PersonaListOut.active_persona_id`）。 */
  active_persona_id?: string | null;
  active_id?: string | null;
  total?: number;
}

/* ---------------------------------------------------------------- SSE */

export interface SseEvent {
  event: string;
  data: Record<string, unknown>;
}

export interface TurnStartedData {
  typing_chars_per_second?: number;
  turn_id: string;
  state: TurnState;
  user_message?: ChatMessage;
  test_mode?: boolean;
  config_revision?: number;
  retried?: boolean;
  replayed?: boolean;
}

export interface DeltaData {
  text: string;
  turn_id?: string;
}

/**
 * `turn.deferred`：她**选择**过一会儿再回（不是失败、也不是沉默）。
 *
 * 服务端在原轮 `_finalize` **之前**发这个事件，所以它一定先于 `turn.completed`。
 * 前端靠这个顺序决定"显示她说等会儿"还是"显示一条空回复"——后者是 bug 的样子。
 *
 * ## 三个时长字段必须一起看
 *
 * `requested_seconds` 是她**真正要求**的，`applied_seconds` 是代码实际用的
 * （≤300），`clamped` 说明两者不等。只显示 `applied_seconds` 等于把系统的
 * 上限说成她的选择——用户会以为她只想等 5 分钟，而她想等 16 分钟。
 * 钳过时必须让用户看得出来。
 */
export interface TurnDeferredData {
  turn_id: string;
  delay_id?: string;
  requested_seconds?: number;
  applied_seconds?: number;
  clamped?: boolean;
  due_at?: string;
  hard_deadline_at?: string;
  note?: string;
}

export interface TurnFinalData {
  turn_id: string;
  state: TurnState;
  text?: string;
  model_label?: string | null;
  message?: ChatMessage | null;
  error?: ErrorPayload;
  retried?: boolean;
  replayed?: boolean;
  /**
   * `silence` 表示她**选择**不回（不是失败、也不是没收到）。
   * 服务端此时给 `message: null`，前端不能就此画一个空气泡。
   */
  decision?: string;
  decision_reason?: string;
  decision_hard?: boolean;
  model_status?: string;
  silent_ack?: boolean;
  /** 自主撤回的执行结果。仅凭 decision 不能推断成功。 */
  recall_result?: {
    state: string;
    message_id: string | null;
    recalled_at: string | null;
    note: string;
  } | null;
  /** 兼容旧版服务端下发的待确认项。 */
  recall_proposals?: RecallProposalRef[];
}

/* ---------------------------------------------------------------- 撤回提议 */

/** 提议状态。`expired` 后端目前没有人写入，但契约里有，前端照实渲染。 */
export type RecallProposalState = 'proposed' | 'confirmed' | 'declined' | 'expired';

/**
 * 流里下发的一条撤回提议（`turn.completed` 的 `recall_proposals[]`）。
 *
 * 与 `RecallProposalOut`（列表接口）的区别：流里没有 `created_at`/`window_id`
 * ——那是落库之后才有的。所以前端合并时以列表接口的记录为准，流里这条只用来
 * "立刻把卡片挂上去"，不参与过期判断。
 */
export interface RecallProposalRef {
  proposal_id: string;
  message_id: string;
  note?: string;
}

/** `GET /v1/sessions/{cid}/recall-proposals` 的一项（`RecallProposalOut`）。 */
export interface RecallProposal {
  schema_version: string;
  proposal_id: string;
  /** 她想撤的那条本地消息 id。 */
  message_id: string;
  window_id: string;
  /** 人话："她要撤回这条，确认吗？"。 */
  note: string;
  created_at: string;
}

/**
 * 撤回**执行结果**（`RecallMessageOut`）。
 *
 * `state` 是平台的结论，`note` 是给人看的那句话；`reason_code` 只给日志与
 * 测试，**界面不许显示它**（本项目的通例：人话给用户，原因码给排查）。
 */
export interface RecallResult {
  schema_version: string;
  message_id: string;
  state: 'recalled' | 'not_found' | 'expired' | 'unsupported' | 'uncertain';
  note: string;
  recalled_at?: string | null;
  receipt_id?: string | null;
  attempts?: number;
  reason_code?: string | null;
}

/* ---------------------------------------------------------------- 设置分类法 */

export type StorageKind = 'config_revision' | 'env' | 'business_table' | 'secret_store';

export interface TaxonomyGroup {
  key: string;
  label: string;
  defaults_to: StorageKind;
}

export interface TaxonomyCategory {
  index: number;
  key: string;
  label: string;
  /** 一句话：改这一类是在改什么 */
  verb: string;
  /** 硬边界问题，末尾带问号 */
  boundary: string;
  available: boolean;
  /** GET 可达的入口；null 表示尚无设置面，前端不得渲染入口 */
  editable_route: string | null;
  status_route: string | null;
  groups: TaxonomyGroup[];
}

export interface TaxonomyResponse {
  categories: TaxonomyCategory[];
  summary: { total: number; editable: number; pending: number };
}

/* ---------------------------------------------------------------- 用户偏好 */

/** 时区从哪一层来：你自己设的 / 环境变量 / 默认值。 */
export type TimezoneSource = 'preference' | 'env' | 'default';

/**
 * `GET|PUT /v1/settings/preferences` 的响应。
 *
 * `timezone` 是**生效值**，`stored` 是库里存的原值（null = 没设过）。
 * 两个都要：只给生效值，用户会把默认值当成自己设过的；只给 stored，
 * 界面无法回答"那现在到底按哪个时区算"。
 */
export interface UserPreferencesResponse {
  schema_version: string;
  timezone: string;
  source: TimezoneSource;
  stored: string | null;
  /** `LING_USER_TIMEZONE` 的值（null = 没配）。 */
  env: string | null;
  default: string;
  /** 常用时区的建议列表；**不是白名单**，任何合法 IANA 名都能填。 */
  common: string[];
  /** 视频读取模式（生效值）：`frames` 抽帧 / `native` 原生视频输入。 */
  video_mode: VideoMode;
  /** 可选值（顺序即展示顺序）。 */
  video_modes: VideoMode[];
  video_mode_default: VideoMode;
}

/**
 * 视频读取模式。
 *
 * - `frames`：抽帧——任何供应商都能用，按固定间隔抽几帧交给视频模型；
 * - `native`：原生视频输入——把视频原样交给模型，只有部分供应商支持，
 *   不支持时后端自动退回抽帧并在日志里记原因。
 *
 * 两种模式都只在**她主动想看**（回复里写了标记）时才读。
 */
export type VideoMode = 'frames' | 'native';

/* ---------------------------------------------------------------- 授权 */

export interface ConsentRecord {
  needs_reconfirmation?: boolean;
  scope: string;
  granted: boolean;
  revision: number;
  valid_until: string | null;
  note: string | null;
}

export interface ConsentsResponse {
  consents: ConsentRecord[];
  known_scopes: string[];
  defaults: Record<string, boolean>;
}

export interface ConsentUpdate {
  renew_revision?: number;
  scope: string;
  granted: boolean;
  valid_until?: string | null;
  note?: string | null;
}

/* ---------------------------------------------------------------- 生活 */

export interface PublicActivityReceipt {
  source: 'browser' | 'brave' | 'bilibili';
  status: string;
  receipt_ref: string;
  count?: number;
  reading?: {
    kind: 'text' | 'frames'; hit: string; url?: string; reason?: string;
    start?: number; end?: number; seen_ms?: number[];
    note?: string; quote?: string; truncated?: boolean; more?: boolean;
  };
}

export interface VideoActivityLink {
  item_id: string;
  platform: 'bilibili' | 'douyin';
  title: string;
  page: number | null;
  batches: number;
}

export interface ActivityRecord {
  video_items?: VideoActivityLink[];
  schedule_outcome?: LifeTimelineFact['schedule_outcome'];
  simulation_name?: LifeTimelineFact['simulation_name'];
  checkpoint?: { goal?: string; outcome?: string; not_before?: string; public_searches?: PublicActivityReceipt[] };
  activity_id: string;
  kind: string;
  state: string;
  origin: string;
  /**
   * 后端 `_activity_dict()` 目前**不返回** note（`ActivityView` 也没有这个字段），
   * 所以标成可选：前端一律按「可能没有」渲染，不能假定它存在。
   */
  note?: string | null;
  started_at: string | null;
  ended_at: string | null;
  completion_evidence: string | null;
}

export interface ActivityNotice {
  notice_id: string;
  window_id: string;
  message_id: string;
  not_before: string | null;
  cancelled_at: string | null;
}

export interface ActivityResponse {
  can_manage?: boolean;
  current: ActivityRecord | null;
  history: ActivityRecord[];
  note: string;
}

export interface GoalRecord {
  goal_id: string;
  revision: string;
  title: string;
  horizon: string;
  state: string;
  progress: number;
  note: string | null;
}

/** 仅当前登录人的约定，消息回执与实际履约分别判断。 */
export interface PersonalCommitment {
  commitment_id: string;
  window_id?: string | null;
  text: string;
  due_at: string;
  timezone: string;
  duration_minutes?: number | null;
  state: string;
  delivery_state: string | null;
  delivery_operation_id: string | null;
}

export interface GoalsResponse {
  goals: GoalRecord[];
}

export interface ProactiveOpportunity {
  opportunity_id: string;
  kind: string;
  /** 她自己选的最早再次考虑时间。到时可以不联系。 */
  reconsider_at?: string | null;
  /** 内部推理：她为什么会想找你。不是要发出去的话。 */
  reason: string;
  /** 生成好的开场白。null = 还没生成。 */
  draft_text: string | null;
  /** 语音正文被隐藏时仍可区分已生成与尚未生成。 */
  draft_available?: boolean;
  draft_state?: string | null;
  draft_origin?: 'bound' | 'unknown' | null;
  output_modality?: string;
  expires_at: string;
}

export interface ProactiveRecord {
  opportunity_id: string;
  /** 这个候选在本次读取时未能核实，仍按原始记录保留投递证据。 */
  preview_unavailable?: boolean;
  kind: string;
  reason: string;
  reason_code: string | null;
  has_source: boolean;
  state: string;
  draft_state?: string | null;
  draft_origin?: 'bound' | 'unknown' | null;
  created_at: string;
  sent_at: string | null;
  gate: { allowed: boolean | null; reasons: string[]; checked_at: string | null };
  delivery_state: string | null;
  web_saved: boolean;
  terminal_reason: string | null;
  receipt: { state: string; channel: string; observed_at: string } | null;
  activity_id?: string | null;
  related_memory_id?: string | null;
  target_window_id?: string | null;
  acknowledgement?: 'received' | 'misunderstood' | 'agreed' | null;
}

export interface SharePause {
  paused: boolean;
  until: string | null;
}

export interface ReflectionScope {
  scope_id: string;
  subject_id: string | null;
  subject_name: string;
  kind: 'person' | 'group';
  window_id: string;
  window_title: string;
  channel: string;
}

export interface ReflectionNode {
  name: string;
  text: string;
  meaning?: string;
  view?: string;
  uncertainty?: string;
  children: ReflectionNode[];
}

export interface ReflectionRevision {
  revision: string;
  created_at: string;
  reason: 'exchange' | 'reread' | 'clear';
  change?: string;
  nodes: ReflectionNode[];
  starting_point?: {
    relationship: string;
    impression: string;
    nodes: ReflectionNode[];
    change?: string;
    message_ids: string[];
  };
  evidence: Array<{
    message_id: string;
    window_id: string;
    speaker: string;
    text: string;
    can_forget: boolean;
  }>;
}

export interface RelationshipReflection {
  scope_id: string;
  current: ReflectionRevision | null;
  history: ReflectionRevision[];
  can_clear: boolean;
}

export interface RelationshipPreference {
  id: string;
  kind: 'boundary' | 'expression';
  proactive_only?: boolean;
  scope: string;
  text: string;
  state: 'pending' | 'active' | 'disabled';
  source_message_id: string | null;
}

export interface RelationshipPreferences {
  share_pause: SharePause;
  preferences: RelationshipPreference[];
}

export interface ProactiveResponse {
  pending: ProactiveOpportunity[];
  /** 旧版本服务端可能没有此字段。 */
  recent?: ProactiveRecord[];
  gate: boolean;
  gate_reasons: string[];
  share_pause?: SharePause;
  /** 主动发送是否真的实现了。false 时候选只会过期，不会变成消息。 */
  delivery_implemented?: boolean;
  /** 开场白生成是否实现。 */
  draft_implemented?: boolean;
  /** 主动发送是否**开启**（与"是否实现"是两件事）。 */
  delivery_enabled?: boolean;
  note?: string;
}

/* ------------------------------------------------------ 生活时间轴（只读） */

/**
 * 只读生活时间轴的对外状态（后端 `TimelineState`，六个值**必须互相区分**）。
 *
 * - `empty`：这一天没有计划行——真的没有，不是故障；
 * - `pending`：行已建、大纲还没生成；
 * - `ready`：模型或规则大纲已提交；
 * - `degraded`：有行，但内容是规则兜底（模型不可用/输出被拒收）；
 * - `failed`：最近一次生成失败，原因在 `last_error_code`；
 * - `unavailable`：这一次读取出错，投影拿不到（**不是**"没安排"）。
 */
export type TimelineState =
  | 'ready'
  | 'degraded'
  | 'failed'
  | 'pending'
  | 'empty'
  | 'unavailable';

/** 仪表盘一条今日摘要与"此刻"的关系（后端 `OutlineRelation`）。 */
export type OutlineRelation = 'now' | 'next' | 'anchor';

/** 时间轴上的一个计划段（`layer` 的闭集；未知值原样显示，不猜）。 */
export type TimelineLayer = 'block' | 'hour' | 'minute';

/** 经授权的实际休息。有效期限只用于判断当前状态，不是实际结束时刻。 */
export interface RestPeriod {
  kind: 'sleep' | 'rest';
  activity_id?: string | null;
  started_at: string;
  ended_at: string | null;
  valid_until: string | null;
  interrupted: boolean;
}

/**
 * `GET /v1/life/timeline` 的 `segments[]`：**计划层**。
 *
 * `start_at` / `end_at` 是原始区间；`display_*` 是裁剪到展示日窗口后的区间。
 * 跨午夜的段在两天各自被裁剪，靠 `continues_*` 说明还有另一半——**不要**把
 * 裁剪后的值当成段的真实起止，也不要用 `start_at` 反推归属日（用 `plan_day`）。
 */
export interface LifeTimelineSegment {
  rest_periods?: RestPeriod[];
  managed_by?: 'calendar' | 'contact' | null;
  detail?: string | null;
  schema_version: string;
  segment_id: string;
  plan_id: string;
  /** 这个段属于哪一天的**角色计划日**（可能不等于顶层 `plan_day`）。 */
  plan_day: string;
  parent_id: string | null;
  layer: string;
  is_leaf: boolean;
  /** current / superseded / cancelled（已替代段不会出现在响应里）。 */
  status: string;
  revision: number;
  /** model / rule / baseline / user。 */
  source: string;
  /** '' 可变段；sleep / commitment 是不可移动锚点。 */
  anchor_kind: string;
  /** tentative / confirmed。 */
  commitment_level: string;
  place_id: string | null;
  title: string;
  start_at: string;
  end_at: string;
  display_start_at: string;
  display_end_at: string;
  continues_from_previous_day: boolean;
  continues_next_day: boolean;
}

/**
 * `facts[]`：**事实层**（已发生的活动进程），与计划段分开。
 *
 * `evidence_kind=clock_only` 只证明"时间到了"，不能当成"她做过"；
 * `observed` / `user_confirmed` 才是事实。`scene_valid_until=null` 表示
 * 此刻情景状态 unknown（过期或未提交），不要读成"她还在做"。
 */
export interface LifeTimelineFact {
  video_items?: VideoActivityLink[];
  /** 已绑定的模拟活动类别。身体动作仅在主人的实际记录里展开。 */
  simulation_name?: string | null;
  body_actions?: {occurred_at:string; description:string}[];
  /** 只在双方都可见时关联，时间重叠不代表执行了计划。 */
  schedule_segment_id?: string | null;
  schedule_outcome?: 'pending' | 'elapsed' | 'skipped' | 'delegated' | 'simulating' | 'simulated' | 'unverified' | null;
  schema_version: string;
  activity_id: string;
  /**
   * 活动自身的类型（写作/读书/…）。
   *
   * 旧后端缺这个字段，也可能给 null 或给一个映射表里没有的值——三种情况都按
   * 「说不出她做了什么」处理，界面显示「活动记录」，**不要**拿 `/v1/life/activity`
   * 的最近 10 条 history 去补名字：那份按 `updated_at` 倒序、与窗口无关。
   */
  kind?: string | null;
  /** running / paused / completed / failed。 */
  state: string;
  origin: string;
  evidence_kind: string;
  scene_valid_until: string | null;
  started_at: string | null;
  ended_at: string | null;
  place_id: string | null;
}

/** 未来 7 天展望里的一条长程意向（**不是**那一天的日计划）。 */
export interface DayIntentSummary {
  schema_version: string;
  intention_id: string;
  target_start_day: string;
  target_end_day: string;
  /** proposed / planned / confirmed（confirmed 也不等于"某个时段约好"）。 */
  state: string;
  /** model / user / actor / recurrence。 */
  source_kind: string;
  visibility: string;
  priority: number;
}

/**
 * 一晚的梦（模拟叙事）。**不是事实**，且受众受限。
 *
 * `dream=null` = 没有记录；`restricted=true` = 有记录但你看不到正文。
 * 两者不能合并。
 */
export interface DreamCard {
  schema_version: string;
  /** ready / failed / missed / no_dream。 */
  status: string;
  origin: string;
  visibility: string;
  title: string | null;
  narrative: string | null;
  restricted: boolean;
}

/** `GET /v1/life/timeline` 的完整响应（字段名严格对齐后端契约）。 */
export interface LifeTimelineOut {
  /** 读取时间轴时的模拟身体版本，仅主人可见。 */
  body_generation?: number | null;
  /** 该日大纲中仍有效、可向主人展示的一句话。 */
  day_focus?: string | null;
  revisit_note?: string | null;
  /** Server-authorized actor day. Display windows can span multiple plan days. */
  action?: {
    position: 'today' | 'tomorrow';
    intent: 'generate' | 'review';
    plan_day: string;
    revision: number;
    job_id?: string | null;
  } | null;
  schema_version: string;
  state: TimelineState;
  /** 库里 `day_plans.state` 原值：pending / ready / degraded；无行为 null。 */
  plan_state: string | null;
  revision: number;
  /** 最近一次失败/降级/待复核的**原因码**（如 `degraded_late`），不是文案。 */
  last_error_code: string | null;
  /** 由服务端根据实际原因码生成；旧版本服务端可能未提供。 */
  reason_explanation?: string | null;
  display_date: string;
  display_timezone: string;
  display_timezone_source: TimezoneSource;
  display_window_start_at: string;
  display_window_end_at: string;
  actor_timezone: string;
  actor_timezone_source: TimezoneSource;
  plan_day: string;
  plan_window_start_at: string;
  plan_window_end_at: string;
  /** 生成到期时刻（D−1 角色本地 21:00），与 `generated_at` 不是一回事。 */
  outline_due_at: string;
  timezone_source: string;
  /** 计划行最后修改时间，失败标记等操作也可能修改它。 */
  generated_at: string | null;
  /** 最近成功提交模型大纲的时间，缺失时未知。 */
  last_model_outline_at?: string | null;
  segments: LifeTimelineSegment[];
  /** 计划窗口内未被当前计划覆盖的区间；null 表示无法判断。 */
  unplanned?: {
    scope_start_at: string;
    scope_end_at: string;
    periods: Array<{ start_at: string; end_at: string }>;
  } | null;
  facts: LifeTimelineFact[];
  intents: DayIntentSummary[];
  /** 兼容字段，仅描述意向列表，不能据此判断未来日的生成状态。 */
  horizon_unplanned: boolean;
  dream: DreamCard | null;
  superseded_segment_count: number;
  hidden_segment_count: number;
  hidden_fact_count: number;
  hidden_intent_count: number;
  /** 有内容因受众裁决被隐藏（空数组 ≠ 没有内容）。 */
  has_private_content: boolean;
  note: string | null;
}

/**
 * `POST /v1/life/outline-jobs` 与 `GET /v1/life/outline-jobs/{job_id}` 的响应。
 *
 * `state` 是**作业**状态：`queued` / `running` / `ready` / `degraded` /
 * `failed` / `unchanged`（这次点击什么都没做）/ `blocked`（兼容旧任务）。
 * 202 只表示**已提交**，不表示生成成功——还要按 `job_id` 轮询到终态。
 *
 * `note` 是**人话**，直接进界面；`reason_code` 只给日志与测试，
 * 界面上一个字符都不许出现（设计 §0：界面不出现原因码）。
 */
export interface OutlineJobOut {
  schema_version: string;
  /** `unchanged` 且没有对应的作业事件时可以是 null。 */
  job_id: string | null;
  /** 目标日 = **角色计划日**（不是浏览器时区的今天）。 */
  plan_day: string;
  state: string;
  note: string;
  revision: number;
  plan_state: string | null;
  reason_code: string | null;
  /** 这次调用是否真的新入队（false = 复用了已有作业，或什么都没做）。 */
  enqueued: boolean;
}

/** `GET /v1/dashboard` 的 `sections.today_outline.data` 里的一条。 */
export interface TodayOutlineItem {
  source?: string | null;
  anchor_kind?: string;
  rest_periods?: RestPeriod[];
  schema_version: string;
  segment_id: string | null;
  relation: OutlineRelation;
  title: string;
  start_at: string;
  end_at: string;
}

/** `GET /v1/dashboard` 的 `sections.today_outline.data`。 */
export interface TodayOutlineOut {
  schema_version: string;
  state: TimelineState;
  display_date: string;
  display_timezone: string;
  plan_day: string;
  actor_timezone: string;
  items: TodayOutlineItem[];
  note: string | null;
}

/** `GET /v1/dashboard` 的 `sections.intent_teaser.data` 里的一条。 */
export interface IntentTeaserItem {
  schema_version: string;
  intention_id: string;
  title: string;
  target_start_day: string;
  target_end_day: string;
  state: string;
  source_kind: string;
}

/** `GET /v1/dashboard` 的 `sections.intent_teaser.data`。 */
export interface IntentTeaserOut {
  schema_version: string;
  /** 兼容字段。意向与按日生成的计划分别读取。 */
  horizon_unplanned: boolean;
  items: IntentTeaserItem[];
  note: string | null;
}

export interface MediaUploadResponse {
  evidence_id: string;
  kind: string;
  mime: string;
  bytes: number;
  note: string;
  preview_url?: string | null;
}


/* ------------------------------------------------------------ 多用户与账号 */

export interface AccountRow {
  account_id: string;
  connector_instance: string;
  external_account_id: string;
  proof: string;
  revoked: boolean;
}

export interface SubjectRow {
  subject_id: string;
  display_name: string;
  trust_level: string;
  /** 非空表示这个 subject 已被合并到别人名下（值就是那个人）。 */
  merged_into: string | null;
  can_rename?: boolean;
  accounts: AccountRow[];
  /**
   * 有多少身份**并入**了这一行。
   *
   * 列表只显示这个数（「已并入 3 个号」），不展开成员：成员记录在列表里是
   * 别的行、可能在别的页，为了这一句把它全取回来会让首屏重新变重。
   * 成员明细由详情接口按整组返回。
   */
  merged_member_count?: number;
  /**
   * 那些身份一共挂了多少个**账号**。
   *
   * 与 `merged_member_count` 不是一回事：一个被并入的身份可能挂好几个号。
   * 只有身份数时，界面写「已并入 1 个号」会和详情里的账号数打架。
   */
  merged_member_account_count?: number;
}

/**
 * `GET /v1/accounts/subjects` 的一页（`docs/API-WEB-V1.md` §13，契约 `SubjectsPage`）。
 *
 * **分页是契约的一部分**：`subjects` 默认只有 50 条，看到 `has_more=true` 就必须
 * 继续 `offset`，不能假设"一次就是全部"——那正是关系页卡死的成因（2000 条 =
 * 561 KB，前端再按 n² 渲染候选）。
 *
 * `total` 是**筛选后**的总行数；`limit` / `offset` / `q` 是服务端回显的实际生效值，
 * 前端不自己猜默认值。
 */
export interface SubjectsResponse {
  subjects: SubjectRow[];
  limit: number;
  offset: number;
  total: number;
  has_more: boolean;
  q: string | null;
}

/** 取关系列表的参数。全部可选：不带参数时服务端给第一页（50 条）。 */
export interface SubjectsQuery {
  limit?: number;
  offset?: number;
  /** 服务端筛选词（昵称 / subject_id / 账号外部 id），空串等于不筛选。 */
  q?: string;
}

export interface SubjectChangeImpact {
  source_accounts: [string, string, boolean][];
  target_accounts: [string, string, boolean][];
  action: 'merge' | 'split';
  source_id: string;
  target_id: string;
  source_name: string;
  target_name: string;
  people: number;
  accounts: number;
  pending: number;
  directions: number;
  windows: number;
  logins: number;
  revoked_paths: number;
  restored_memories: number;
  revision: string;
}

export interface MergeResult {
  source_id: string;
  target_id: string;
  /** 恒为 0：合并只写指针，不搬数据。非零说明实现被改坏了。 */
  moved: number;
}

export interface UnmergeResult {
  source_id: string;
  was_merged_into?: string;
  restored_memories: number;
}

export type DashboardStatus = 'ok' | 'empty' | 'unavailable';

/**
 * 回退标记里「上游当时是什么状态」。取值与后端
 * `contracts/v1.py::FallbackState` 完全一致——**不是** `TimelineState`
 * （这里多一个 `unknown`），也不是 `DashboardStatus`（三态 vs 七态）。
 */
export type FallbackState =
  | 'ready'
  | 'degraded'
  | 'empty'
  | 'pending'
  | 'failed'
  | 'unavailable'
  | 'unknown';

/** 这个值是上游给的，还是本领域自己的默认参数。**只有这两种**。 */
export type FallbackSource = 'upstream' | 'domain_default';

/**
 * 一个消费点上"这次的值从哪来"的紧凑标记（后端 `contracts/v1.py::FallbackNotice`）。
 *
 * **它不是事实**：`used=true` 只说明"上游没给出可用的值，我们用了自己的
 * 默认参数"，不代表上游坏了、更不代表她做了什么。界面上必须把这件事说出来，
 * 否则兜底值会被读成她的真实状态（本项目明令禁止的那类伪造）。
 *
 * 没有回退时后端也会给这个标记（`used=false` / `source=upstream`），所以
 * 「没有字段」与「没用回退」是两件事，不能混成一种。
 */
export interface FallbackNotice {
  /** 上游是谁，如 `schedule`（日程）/ `scene`（场景）。 */
  upstream: string;
  /** 这次是否用了领域默认参数。 */
  used: boolean;
  /** 上游当时的状态。 */
  state: FallbackState;
  /** 值的来源。 */
  source: FallbackSource;
  /** 用默认值的人话原因（后端直接写成中文，界面原样显示）；没回退时为 null。 */
  reason: string | null;
}

type TimedPlan = { plan_id: string; title: string; start_at: string; end_at: string };
type Gate = { delivery_enabled: boolean; gate_reason: string };
type DashboardChannel = { channel: string; configured: boolean; reason: string; proactive_ready: boolean; proactive_reason: string; degraded?: boolean };

// The server sends all fields on successful reads. Older v1 responses may lack
// display metadata, and empty phone and candidate panels retain only parameters.
export interface DashboardData {
  activity: { activity_id: string; kind: string; state: string; origin: string; place_id: string | null; started_at: string | null };
  affect: { emotion: string; intensity: number; cause: string | null; tone_hint: string; updated_at: string | null };
  presence: {
    availability: 'available' | 'low' | 'resting'; social_load: number;
    sleep_summary?: string | null;
    scene: { state: string; origin: string; expired: boolean; note: string;
      simulation_name?: string | null; valid_until?: string | null };
    fallback: FallbackNotice; describe: string; describe_note: string;
  };
  proactive: Gate & {
    pending_count: number;
    top: { opportunity_id: string; kind: string; reason: string; state: string; draft_text: string | null; output_modality: string; expires_at: string };
  };
  timeline: { items: { experience_id: string; kind?: string; summary: string; origin: string; occurred_at: string }[] };
  media: { kind: string; started_at: string | null } & (
    { in_my_session: true; activity_id: string | null } | { in_my_session: false }
  );
  today_outline: TodayOutlineOut;
  intent_teaser: IntentTeaserOut;
  agenda: {
    appointments: TimedPlan[];
    plans: (TimedPlan & { commitment_level: string; state: string })[];
    commitments: Pick<PersonalCommitment, 'commitment_id' | 'text' | 'due_at' | 'duration_minutes' | 'state'>[];
    goals: { goal_id: string; title: string; state: string }[];
  };
  phone: {
    state: string; fallback: FallbackNotice; watching_app: string | null;
    last_device?: 'phone' | 'computer' | null;
    expected_devices?: Partial<Record<'phone' | 'computer', {
      available: boolean | null; in_use: boolean | null; notices: boolean | null;
    }>> | null;
    watching_since: string | null; last_looked_at: string | null; next_look_at: string | null; last_result: string | null;
  };
  relationship: { familiarity: number; trust: number; boundaries: string[]; last_interaction_at: string | null };
  memories: { items: { memory_id: string; kind: string; text: string; origin: string; confidence: number }[] };
  connectivity: { channels: DashboardChannel[]; bound_model_roles: string[]; degraded?: boolean };
}

export interface DashboardSection {
  status: DashboardStatus;
  reason?: 'forbidden';
  as_of: string;
  /** 只读，不做原地修改：`sections` 里的分段可能是可选的（见 `today_outline`）。 */
  data?: Readonly<Record<string, unknown>> | null;
}

export interface DashboardResponse {
  schema_version: string;
  generated_at: string;
  timezone: string;
  sections: {
    activity: DashboardSection;
    affect: DashboardSection;
    presence: DashboardSection;
    proactive: DashboardSection;
    agenda: DashboardSection;
    memories: DashboardSection;
    timeline: DashboardSection;
    relationship: DashboardSection;
    connectivity: DashboardSection;
    /** 查看记录与本段手机、电脑的使用预期。 */
    phone: DashboardSection;
    /**
     * 「今天她可能做什么」：时间轴上的 2–3 条摘要（当前段 / 接下来 / 已约定）。
     *
     * 与旧的 `agenda` **并列、互不改义**：`agenda` 是"最多几件小事"，这块回答
     * 的是"她这一天的时间轴现在到哪儿了"。运行期按可选处理——旧后端不返回它，
     * 那时整块退化成 `unavailable`，而不是让整页炸掉。
     */
    today_outline?: DashboardSection;
    /** 未来意向预告（1–2 条）。 */
    intent_teaser?: DashboardSection;
    /**
     * 她此刻是不是正在看/刷媒体（全局唯一槽位）。
     *
     * 与 `phone` **分开**：看视频 ≠ 看手机，合成一句会把具体事实说糊。
     * 没有有效占用时是 `empty`，界面不渲染这一块。
     *
     * 受众：`in_my_session === false` 表示观看发生在别人的会话里——那时
     * 后端只给 `kind` 与 `started_at`，不给 `activity_id`，界面也只能说
     * "她正忙着"。
     */
    media?: DashboardSection;
  };
}

/** Only an explicitly requested scope may omit the other section group. */
export type DashboardScope = 'core' | 'details';
export type DashboardPayload = Omit<DashboardResponse, 'sections'> & {
  scope?: DashboardScope;
  layout?: 'overview';
  timezone_source?: string;
  sections: {
    [K in keyof DashboardData]?: DashboardSection & {
      data?: Readonly<Partial<DashboardData[K]> & Record<string, unknown>> | null;
    };
  };
};


/* ------------------------------------------------------------ 运行日志 */

/**
 * 日志级别（**过滤**下拉的取值）。
 *
 * 只列四档：后端 `LEVEL_ORDER` 就是这四档。条目自己的 `level` 字段是
 * `string`——CRITICAL 之类的记录也会进缓冲，按原样显示，不硬塞进这四档里
 * （把它悄悄显示成 "error" 会让人以为是 error 而不是更严重的那一级）。
 */
export type LogLevel = 'debug' | 'info' | 'warning' | 'error';

/** `GET /v1/logs` 的一条。 */
export interface LogEntry {
  operation_id?: string;
  entry_id?: string;
  /** ISO8601 UTC（带 `+00:00` 偏移），可直接 `new Date()`。 */
  timestamp: string;
  level: string;
  logger: string;
  /** 已在服务端脱敏；界面按纯文本渲染，不做任何还原。 */
  message: string;
  event_name?: string;
  attributes?: Record<string, unknown>;
  /**
   * 日志分类：`runtime`（运行）/ `behavior`（处理）/ `audit` / `security`。
   *
   * 由**后端**算好下发，前端不再从 `attributes.log_kind` 里猜一遍——
   * 两处各判一次早晚会不一致。
   */
  kind?: LogKind;
  trace_id?: string;
  turn_id?: string;
  session_id?: string;
}

/** 与后端 `LOG_KINDS` 同一份取值。 */
export type LogKind = 'runtime' | 'behavior' | 'audit' | 'security';

export interface LogsResponse {
  /** **时间正序**：最新的在最后。 */
  items: LogEntry[];
  /** 缓冲当前条数（过滤前），界面据此说明"你看到的是全部还是最近一段"。 */
  buffered: number;
  /** 缓冲容量（进程启动时的 `LING_LOG_BUFFER_SIZE`）。 */
  capacity: number;
  /**
   * **本进程**启动以来被白名单拒掉的入站条数。
   *
   * 与"是否逐条写日志"的开关无关：关掉逐条 WARNING 之后，这个数字仍然
   * 要能回答"最近有没有人在扫我的机器人"。多副本时各进程各算各的。
   */
  denied_total: number;
}

export interface LogQuery {
  limit?: number;
  level?: LogLevel | null;
  logger?: string | null;
  q?: string | null;
  /** 空值表示不筛选（不要传空串，那是语义不同的请求）。 */
  kind?: LogKind | null;
}

/** 独立的近期消息诊断；缺失字段表示服务端没有这项证据。 */
export interface InboundTracePhase {
  at: string;
  status:
    | 'waiting' | 'processing' | 'model_silence' | 'rule_skip'
    | 'processing_failed' | 'provider_failed' | 'generation_failed' | 'send_failed'
    | 'delivery_unknown' | 'delivered' | 'unknown';
  reason: string;
  reason_label: string;
  next_check_at?: string;
  settings?: { key: string; source: string; value: boolean | GroupLimit }[];
  parts_sent?: number;
  parts_total?: number;
  hard_rule?: boolean;
  platform_has_at?: boolean;
  platform_at_self?: boolean;
  mentions_actor?: boolean;
  directed?: boolean;
  turn_id?: string;
}

export interface InboundTraceEntry {
  emoji_likes?: { status: 'accepted' | 'rejected' | 'uncertain' | 'failed'; code?: number }[];
  tools?: {
    gate?: string | null;
    offered: string[];
    executed: Array<{
      tool_id: string; outcome: string; source?: string; search_state?: string; send?: string; recall?: string;
    }>;
    rejected: boolean;
    truncated: boolean;
  };
  previous_id?: string | null;
  next_id?: string | null;
  id: string;
  channel: string;
  is_group: boolean | null;
  current: InboundTracePhase;
  /** 仅较早阶段；按时间正序，不含 current。 */
  history: InboundTracePhase[];
}

export interface InboundTraceResponse {
  /** 最近更新者在前。 */
  items: InboundTraceEntry[];
  capacity: number;
  history_limit: number;
}

/* ------------------------------------------------------------ 关于与版本 */

export interface VersionInfo {
  schema_version: string;
  current: string;
  /** 构建时由 LING_COMMIT 注入；源码运行时为 null。 */
  commit: string | null;
  /** 部署清单的 SHA-256；开发模式没有清单时为 null。 */
  web_manifest_sha256: string | null;
}

export type ReleaseStatus = 'ok' | 'no_release' | 'unavailable';

export interface ReleaseCheck {
  schema_version: string;
  status: ReleaseStatus;
  current: string;
  latest: string | null;
  published_at: string | null;
  html_url: string | null;
  /** null 表示版本号无法按 semver 比较，不等于“已是最新”。 */
  is_newer: boolean | null;
  /**
   * 更新通道新增字段。旧服务端不返回时按“不可安装”处理，
   * 绝不用缺失字段拼出一个安装目标。
   */
  release_id?: number | null;
  target_commit?: string | null;
  update_eligible?: boolean;
  update_reason?: string | null;
}

/* ------------------------------------------------------------ 更新通道 */

export type UpdateReason =
  | 'disabled'
  | 'not_owner'
  | 'executor_offline'
  | 'channel_unavailable'
  | 'installed_commit_unknown'
  | 'version_drift'
  | 'update_in_progress'
  | 'release_unverifiable'
  | 'not_newer';

export type UpdateJobState = 'queued' | 'running' | 'succeeded' | 'failed' | 'needs_manual';

export type UpdateStage =
  | 'queued'
  | 'preflight'
  | 'backup'
  | 'fetch'
  | 'verify_source'
  | 'build'
  | 'deploy'
  | 'verify'
  | 'complete';

export interface UpdateJob {
  request_id: string;
  state: UpdateJobState;
  stage: UpdateStage;
  target_tag: string;
  target_commit: string;
  created_at: string;
  updated_at: string;
  error_code: string | null;
  message: string | null;
  /**
   * 备份告警（可选，协议仍是 v1）：执行器把 `verify-warnings.txt` 里的告警同时
   * 写进任务视图。旧执行器不写这个键，前端必须按“没有告警”处理。
   */
  backup_warnings?: string[];
}

export interface UpdateExecutor {
  online: boolean;
  last_seen_at: string | null;
}

/** GET /v1/version/update 的只读状态；不发起任何更新。 */
export interface UpdateStatus {
  schema_version: string;
  enabled: boolean;
  reason: string | null;
  executor: UpdateExecutor;
  current_job: UpdateJob | null;
}

/** POST /v1/version/update-requests 的乐观并发校验字段。 */
export interface UpdateExpected {
  release_id: number;
  tag: string;
  commit: string;
  current_version: string;
  current_commit: string;
}

export interface UpdateRequest {
  confirm_tag: string;
  expected: UpdateExpected;
}

/* ---------------------------------------- 镜像更新卡片（四态契约，docs/UPDATE-UX-DESIGN.md）
 *
 * `GET /v1/version/image-update` 的白名单投影 + `POST /v1/version/image-update-checks`
 * 的回执。前端只按字段渲染：路径、日志、原始异常、密钥都进不来；原因码只出现在
 * 默认折叠的「详情/诊断」里，并且必须配一句人话。
 */

/** 卡片结论只有四类（判定优先级由后端算，前端不加自己的版本比较）。 */
export type ImageUpdateStateV2 = 'latest' | 'available' | 'newer_unavailable' | 'unknown';

/** 当前运行版本、构建提交与镜像摘要；读不到就是 null，不用 `pyproject` 猜。 */
export interface ImageUpdateCurrentV2 {
  version: string | null;
  commit: string | null;
  digest: string | null;
}

/** 目录里比当前版本高的每一条（`compatible=false` 的也保留，带不可用原因）。 */
export interface ImageUpdateNewerReleaseV2 {
  version: string;
  /**
   * 目标版本的构建提交。更新器改成直接查 GHCR 之后，registry 的 tag 元数据里
   * 通常拿不到它，所以是 null；只用于展示/核对，不参与「能不能装」的判断。
   */
  commit: string | null;
  /**
   * **已废弃**：发布目录（`deploy/releases.json`）已删除，`has_migration` 失去事实源，
   * 当前后端恒给 null。不要据此推断「包含迁移」或「不需要迁移」——迁移是否需要
   * 由迁移器在实际执行时判断。
   */
  has_migration: boolean | null;
  /**
   * 发布方写的原话；前端不改写、不总结。空数组 = 这一版没有提供更新说明。
   *
   * 注意：当前后端把 `update-notes.json` 的 `summary` 与 `items` **摊平**进这个
   * 数组（summary 在前）；契约正文里没有单独的 `summary` 字段，所以前端不猜
   * 「第一行是不是摘要」——有 `summary` 才渲染摘要行，否则按原样逐条显示。
   */
  notes: string[];
  notes_url: string | null;
  compatible: boolean;
  /** 不可用原因码（`digest_unresolved` 等）；只进详情，且必须配一句人话。 */
  incompatible_reason: string | null;
  /** 后端码表给的人话（已脱敏）；有就用它，缺省用前端码表兜底。 */
  incompatible_reason_message?: string | null;
  digest: string | null;
  /**
   * 契约正文只给了 `notes` / `notes_url`；设计文档 §附 的 `update-notes.json` 里
   * `summary` 是独立字段。后端加法投影时用它；缺失时就**不显示摘要**——不拿第一条
   * `notes` 冒充摘要，也不自己编一句。
   */
  summary?: string | null;
}

/** 唯一可提交的目标：只能来自「兼容 + 摘要已解析」的目录条目。 */
export interface ImageUpdateTargetV2 {
  version: string;
  digest: string;
  /**
   * 目标版本的构建提交。registry 发现拿不到时为 null（这是常态，不是错误）；
   * 只用于展示，不参与安装校验。
   */
  commit: string | null;
}

/** 更新器支持的镜像下载方式。 */
export type ImageDownloadSource =
  | 'direct'
  | 'gh_proxy'
  | 'gh_proxy_hk'
  | 'gh_proxy_edgeone'
  | 'mirror';

/**
 * 最近一次安装任务（只给卡片与详情用；不参与发现结论的判定）。
 *
 * 后端把旧的完整任务视图**原样保留**（一个版本）并加 `version` / `failed_code`：
 * 首屏只用 state/stage/version，详情用 request_id、失败码、目标摘要与迁移 head
 * 做三项核验。这里全部按可选处理——缺字段时只显示「未知/未提供」，不当成事实。
 */
export interface ImageUpdateTaskV2 {
  /** 任务状态码：`running` / `succeeded` / `failed_not_started` / `needs_manual` / `resolved`。 */
  state: string;
  /** 阶段码：`prepare` / `backup` / `migrate` / `switch` / `verify`；未知/缺失为 null。 */
  stage: string | null;
  version: string | null;
  failed_code: string | null;
  /** 旧任务可能没有记录下载方式。 */
  download_source?: ImageDownloadSource | null;
  /** 当前请求 ID（设计文档详情区要求）。 */
  request_id?: string | null;
  /** 后端码表文案（中文）；缺失时前端按 `state` 翻译。 */
  state_message?: string | null;
  stage_message?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  target?: { digest: string | null; commit: string | null } | null;
  migration?: {
    attempted?: boolean;
    current_before?: string | null;
    current_after?: string | null;
    target_head?: string | null;
  } | null;
  failure?: { code?: string | null; stage?: string | null; message?: string | null } | null;
  rollback?: { attempted: boolean; verified: boolean; kind?: 'after_migration' };
  still_on_old_version?: boolean | null;
  progress?: ImageUpdateProgressV2 | null;
  /**
   * 服务端给的下一步动作码（后端已翻成中文）。
   *
   * `request_expired` 时后端**额外**追加一条「回网页重新检查并确认更新」：
   * 过期不是失败到需要人工维护，而是「这次确认没用上，重来一遍」。
   */
  next_actions?: string[];
}

export interface ImageUpdateProgressV2 {
  step: string;
  started_at?: string | null;
  last_progress_at?: string | null;
  download?: {
    observed_layers: number;
    completed_layers: number;
    cached_layers: number;
    active_layer?: {
      number: number;
      state: string;
      current_bytes?: number | null;
      total_bytes?: number | null;
    } | null;
  } | null;
}

/** 排队中的安装请求（旧字段保留一个版本；四态契约正文没有它，但排队要能显示）。 */
export interface ImageUpdatePendingRequestV2 {
  request_id: string;
  created_at?: string | null;
  target_digest?: string | null;
  download_source?: ImageDownloadSource | null;
}

/** 按需检查的终态元数据（更新器写 `catalog_check`，API 白名单投影）。 */
export interface ImageUpdateCatalogCheckDetailsV2 {
  check_id?: string | null;
  /** running / succeeded / degraded / failed */
  state?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  /** remote / local / none */
  source?: string | null;
  reason?: string | null;
}

/** 目录诊断（设计文档详情区：来源、检查时间、状态与原因）。 */
export interface ImageUpdateCatalogDetailsV2 {
  state?: string | null;
  state_message?: string | null;
  /** 固定码（`catalog_missing` 等），只进详情。 */
  reason?: string | null;
  reason_message?: string | null;
  /** `remote` = 远程发布目录，`local` = 本机回退目录，`none` = 都没有读到。 */
  source?: string | null;
  checked_at?: string | null;
  entries?: number | null;
  /** 本次/上次按需检查的元数据；旧更新器没有这个键。 */
  check?: ImageUpdateCatalogCheckDetailsV2 | null;
}

/** 更新器诊断（在线/状态/协议）。 */
export interface ImageUpdateUpdaterDetailsV2 {
  online?: boolean | null;
  state?: string | null;
  protocol?: number | null;
  version?: string | null;
  updated_at?: string | null;
  /** null 表示未报告，true 表示自定义仓库配置格式有效。 */
  mirror_available?: boolean | null;
  /** null 表示未报告；列出支持的方式不代表已经测试连通性。 */
  download_sources?: ImageDownloadSource[] | null;
}

/** 恢复点诊断。 */
export interface ImageUpdateBackupGateDetailsV2 {
  restore_point?: boolean | null;
  complete?: boolean | null;
  reason?: string | null;
  reason_message?: string | null;
  checked_at?: string | null;
}

export interface ImageUpdateDetailsV2 {
  catalog: ImageUpdateCatalogDetailsV2;
  updater: ImageUpdateUpdaterDetailsV2;
  backup_gate: ImageUpdateBackupGateDetailsV2 | null;
}

/** `GET /v1/version/image-update` 的响应体（四态卡片）。 */
export interface ImageUpdateV2 {
  git_mode?: boolean;
  schema_version: 'v1';
  state: ImageUpdateStateV2;
  /** 服务端算好的一句话结论，前端**直接显示**，不自己拼。 */
  message: string;
  /** ISO；null = 从来没有成功检查过。 */
  checked_at: string | null;
  current: ImageUpdateCurrentV2;
  newer: ImageUpdateNewerReleaseV2[];
  target: ImageUpdateTargetV2 | null;
  task: ImageUpdateTaskV2 | null;
  /** 排队中的请求；非空 = 已提交、还没开始。旧字段，后端保留一个版本。 */
  request?: ImageUpdatePendingRequestV2 | null;
  details: ImageUpdateDetailsV2;
  /** 服务端按权限与安装门禁优先级给出的首要阻塞；旧服务端可能不提供。 */
  reason?: string | null;
  /**
   * 契约正文未列：`AboutPage` 靠它二选一（镜像卡片 / 源码模式页）。缺省按镜像
   * 模式处理；只有显式 `false` 才走源码模式。
   */
  image_mode?: boolean;
}

export type GitUpdateState =
  | 'offline' | 'idle' | 'checking' | 'current' | 'available' | 'blocked'
  | 'upgrade_ready' | 'stopping' | 'backing_up' | 'drilling' | 'migrating' | 'starting' | 'maintenance'
  | 'preparing' | 'building' | 'switching' | 'verifying' | 'reverting'
  | 'succeeded' | 'rolled_back' | 'failed' | 'interrupted' | 'staged';

export interface GitDeployment {
  version?: string;
  rollback_blocked?: boolean;
  commit: string;
  activated_at: string | null;
  subject: string;
  source_url: string | null;
}

export interface GitUpdateJob {
  task_id?: string | null;
  current: string;
  target: string | null;
  action: 'check' | 'apply' | 'upgrade' | 'rollback' | 'stage' | 'restore';
  state: 'available' | 'upgrade_ready' | 'staged' | 'failed' | 'interrupted' | 'maintenance' | 'succeeded' | 'rolled_back';
  message: string | null;
  at: string;
  duration_ms: number;
  timings_ms?: Partial<Record<GitUpdateState, number>>;
  source_url: string | null;
}

export type GitSetting =
  | { action: 'source'; url: string | null; trusted: boolean }
  | { action: 'preparation'; enabled: boolean };

export type GitSettingsRequest = GitSetting & { generation: string; current: string };

export interface GitUpdateView {
  instance?: string | null;
  plan_id?: string | null;
  task_id?: string | null;
  release_tag?: string | null;
  newer_available?: boolean;
  release_summary?: string | null;
  migration_steps?: string[] | null;
  effects?: string[];
  blockers?: string[];
  unchanged?: boolean;
  cache_hit?: boolean;
  runtime_changed?: boolean;
  builder_changed?: boolean;
  target_version?: string | null;
  migration_count?: number;
  can_tools?: boolean;
  checks?: 'passed' | 'pending' | 'failed' | 'unknown' | 'local'
    | 'regression_failed' | 'regression_pending' | null;
  can_upgrade?: boolean;
  bridge?: boolean;
  schema?: string | null;
  migration?: string | null;
  // Older executors do not advertise settings or verified deployment history.
  source_supported?: boolean;
  source_url?: string | null;
  source_changed?: boolean;
  can_configure?: boolean;
  auto_prepare?: boolean;
  prepared?: boolean;
  action?: GitUpdateRequest['action'] | GitSetting['action'] | null;
  history?: GitDeployment[];
  catalog_supported?: boolean;
  releases?: { tag: string; commit: string; eligible: boolean; forward?: boolean }[] | null;
  can_catalog?: boolean;
  can_stage?: boolean;
  can_restore?: boolean;
  jobs?: GitUpdateJob[];
  state: GitUpdateState;
  version: string;
  generation: string | null;
  current: string | null;
  deployed: string | null;
  target: string | null;
  previous: string | null;
  checked_at: string | null;
  branch: string;
  message: string | null;
  subjects: string[];
  count: number;
  web_changed: boolean;
  online: boolean;
  busy: boolean;
  queued: boolean;
  matches: boolean;
  can_check: boolean;
  can_apply: boolean;
  can_rollback: boolean;
}

export interface GitUpdateRequest {
  action: GitUpdateJob['action'] | 'catalog' | 'tools';
  current: string;
  target: string | null;
  generation: string;
}

/** `POST /v1/version/image-update-checks` 的固定请求体（多余字段会被拒绝）。 */
export interface ImageUpdateCheckRequest {
  request_id: string;
}

/** 检查请求回执（200 复用同一 ID / 201 / 202 排队）：只表示已写入，不表示已完成。 */
export interface ImageUpdateCheckAck {
  schema_version?: string;
  request_id: string;
  state?: string;
  state_message?: string;
  created_at?: string;
}

/** 直连请求有五个字段，加速请求另带下载方式。 */
export interface ImageUpdateSubmission {
  request_id: string;
  target_digest: string;
  expected_current_digest: string;
  expected_current_commit: string;
  operator_confirmed: true;
  download_source?: Exclude<ImageDownloadSource, 'direct'>;
}

/** 提交回执（201）：请求已写入，等待更新器接手。 */
export interface ImageUpdateSubmissionAck {
  schema_version: string;
  request_id: string;
  state: string;
  state_message: string;
  target_digest: string;
  expected_current_digest: string;
  expected_current_commit: string;
  created_at: string;
}

/* ------------------------------------------------ 夜间回顾（契约 SleepReviewsOut.schema.json） */

/**
 * 一条原话。服务端读取时**重新验过来源**，所以这里拿到的都是此刻仍然成立的证据。
 * `truncated` 为真表示原话被服务端截断，界面上必须说清"这不是全文"。
 */
export interface SleepReviewSource {
  speaker: string;
  text: string;
  truncated: boolean;
}

/** 一条可回顾的记忆：`text` 是记忆本身，`original` 是它当时的原话。 */
export interface SleepReviewItem {
  memory_id: string;
  text: string;
  window_id: string;
  turn_id: string;
  original: SleepReviewSource[];
}

/**
 * 整理结果（`consolidation_state`）。**与回顾是否可读无关**：
 * `skipped` 是"这晚没有达到合并条件的记忆"，不是失败。
 */
export type ConsolidationState = 'ok' | 'skipped' | 'failed';

/**
 * 回顾范围（`review_status`）。
 * - `ready`：有可阅读条目；
 * - `empty`：整理出了回顾范围，但此刻没有可阅读条目（来源已撤回/纠正/过期/失权）；
 * - `unavailable`：旧版本记录，或这一次没有生成来源索引。
 */
export type SleepReviewStatus = 'ready' | 'empty' | 'unavailable';

export interface SleepReviewNight {
  sleep_date: string;
  consolidation_state: ConsolidationState;
  reason: string;
  groups_merged: number;
  rows_archived: number;
  review_status: SleepReviewStatus;
  items: SleepReviewItem[];
  life?: Array<{
    kind: 'activity' | 'dream' | 'plan' | 'impression' | 'clarification' | 'intention';
    source_id: string;
    text: string;
    status: string;
    at: string | null;
    window_id: string | null;
  }>;
}

export interface SleepReviewsResponse {
  schema_version: string;
  nights: SleepReviewNight[];
}

/* ------------------------------------------------------------------ 外部插件
 *
 * 契约来自 `src/ling/api/routes/external_plugins.py` 与
 * `src/ling/capabilities/external_plugins_service.py:to_public()`。
 * 全部来自真实运行观测（scripts/probe_external_plugins_api.py），不是猜测：
 * 端点 `endpoint` **不出现在任何响应里**，服务端刻意不回流。
 */

/** 服务端已就绪的能力白名单（`GET /v1/settings/tool-status.external_capabilities`）。 */
export type ExternalCapability = 'tools' | 'commands' | 'events' | 'host.state';

/**
 * 登记状态的**真实取值**（`ExternalPluginRow.status`）。
 *
 * - `ready`：可用；`enabled=false` 时是"已登记但关着"；
 * - `registered`：`allows()` 也接受它，但当前写入路径只会产生 `ready`；
 * - `unavailable`：最近一次启用探测或调用失败（`last_error` 有原因）；
 * - `incompatible`：插件版本区间不含当前 Ling 版本；
 * - `identity_mismatch`：端点声明的 id 变了，服务端已自动停用。
 *
 * 后端是自由字符串列，这里保留 `string` 兜底，避免新状态让整页白屏。
 */
export type ExternalPluginStatus =
  | 'ready'
  | 'registered'
  | 'unavailable'
  | 'incompatible'
  | 'identity_mismatch'
  | (string & {});

/** 一条登记记录（`to_public()` 的完整形状）。 */
export interface ExternalPlugin {
  id: string;
  name: string;
  version: string;
  api_version: string;
  min_host_version: string;
  max_host_version: string;
  /** manifest 声明的能力。 */
  capabilities: ExternalCapability[];
  events: string[];
  /** 工具**名字**（不是完整声明），服务端只回流名字。 */
  tools: string[];
  /** 命令**名字**。 */
  commands: string[];
  /** 管理员实际授予的能力——只有它与 `capabilities` 的交集才会被调用。 */
  granted_capabilities: ExternalCapability[];
  enabled: boolean;
  status: ExternalPluginStatus;
  /** 最近一次失败的原因（`TypeError: ...` 形式）；成功清空。 */
  last_error: string | null;
  /** ISO；null = 登记后从未检查过。 */
  last_checked_at: string | null;
}

/** `GET /v1/plugins`：新登记 + 旧 `tool-plugins.json` 摘要（只读）。 */
export interface ExternalPluginsResponse {
  plugins: ExternalPlugin[];
  legacy: LegacyToolPlugin[];
}

export interface LegacyToolPlugin {
  id: string;
  name: string;
  enabled: boolean;
  endpoint: null;
  source: string;
}

/** `GET /v1/plugins/{id}/status`：列表字段 + 一次真实健康探测。 */
export interface ExternalPluginStatusResponse extends ExternalPlugin {
  /** 端点能连上**且**声明的 id 与登记一致。 */
  reachable: boolean;
  /** 本次探测的安全错误说明。旧服务可能没有这个字段。 */
  health_error?: string | null;
  /** ISO；null = 这次探测没有拿到时间。 */
  health_checked_at: string | null;
}

/** 登记请求体（`RegisterBody`，`extra=forbid`，多一个字段就 422）。 */
export interface ExternalPluginRegisterBody {
  endpoint: string;
  expected_id?: string;
  granted_capabilities?: ExternalCapability[];
  enabled?: boolean;
}

/* -------------------------------------------------- 记忆召回与思考透视（Phase 1） */

export type MemoryRecallDebugScope = 'private' | 'group';

export interface MemoryRecallDebugRequest {
  query: string;
  window_id?: string;
  scope?: MemoryRecallDebugScope;
  include_history?: boolean;
  limit?: number;
}

export interface RecallPathCounts {
  recent: number;
  hot: number;
  keyword: number;
  entity: number;
  union_total: number;
}

export interface RecallDiagnostics {
  assertion_paths: RecallPathCounts;
  episode_fetched: number;
  episode_deduped: number;
  gist_candidates?: number;
  recent_candidates?: number;
  filtered_out: number;
  absolute_gate_rejected: number;
  relative_floor_rejected: number;
  budget_truncated: number;
}

export interface RecallRawSignals {
  bm25: number | null;
  cosine: number | null;
  rerank: number | null;
  entity_hit: boolean;
}

export interface RecallDebugHit {
  memory_id: string;
  kind: string;
  usage: string;
  has_archive?: boolean;
  text: string;
  origin: string;
  visibility: string;
  confidence: number;
  score: number;
  raw_signals: RecallRawSignals | null;
  valid_until: string | null;
  source_event_ids: string[];
}

export type MemoryRecallAccess =
  | { state: 'isolated' | 'clearing' }
  | { state: 'group'; history: string | null; originals: number; other_routes: number; other_originals: number }
  | {
    state: 'private'; mode: string; cross_device: boolean; directions: number | null;
    imports: { total: number; proof_missing: number; not_shared: number; in_scope: number; statements: number };
  };

export interface MemoryRecallDebugResponse {
  query: string;
  access?: MemoryRecallAccess;
  scope: MemoryRecallDebugScope;
  strategy: string;
  skipped_reason: string | null;
  history_mode: boolean;
  diagnostics: RecallDiagnostics;
  hits: RecallDebugHit[];
  rendered_evidence: string;
}

/* -------------------------------------------------- 记忆冲突待确认收件箱（Phase 2） */

export type MemoryConflictKind = 'single_value_slot' | 'opposite_preference';

export interface MemoryConflictItem {
  memory_id: string;
  text: string;
  value: string | null;
  origin: string;
  confidence: number;
  created_at: string | null;
  source_event_ids: string[];
}

export interface MemoryConflictCluster {
  conflict_id: string;
  kind: MemoryConflictKind;
  slot: string;
  visibility: string;
  reason: string;
  items: MemoryConflictItem[];
}

export interface MemoryConflictsResponse {
  conflicts: MemoryConflictCluster[];
}

export type MemoryConflictResolveAction = 'keep_one' | 'mark_historical' | 'retract_all';

export interface MemoryConflictResolveRequest {
  action: MemoryConflictResolveAction;
  target_memory_ids: string[];
  keep_memory_id?: string | null;
  reason?: string;
}

export interface MemoryConflictResolveResponse {
  action: MemoryConflictResolveAction;
  updated_count: number;
  kept_memory_id: string | null;
}

/* -------------------------------------------------- 知识库与世界书（P0-1） */

export type KnowledgeSourceKind = 'user_statement' | 'verified_source' | 'external_observation';

export interface KnowledgeItemRecord {
  visibility?: 'subject_private' | 'public';
  allow_work?: boolean;
  editable?: boolean;
  updated_at?: string;
  item_id: string;
  topic: string;
  claim: string;
  source_url: string | null;
  source_kind: KnowledgeSourceKind;
  observed_at: string;
  valid_until: string | null;
  confidence: number;
  expired: boolean;
}

export interface KnowledgeListResponse {
  items: KnowledgeItemRecord[];
}

export interface KnowledgeCreateRequest {
  topic: string;
  claim: string;
  source_url?: string | null;
  source_kind?: KnowledgeSourceKind;
  ttl_hours?: number | null;
  visibility?: 'subject_private' | 'public';
  allow_work?: boolean;
}

export interface KnowledgeImportRequest {
  filename: string;
  content: string;
  ttl_hours?: number | null;
  visibility?: 'subject_private' | 'public';
  allow_work?: boolean;
}

export interface KnowledgeImportResponse {
  imported: number;
  items: KnowledgeItemRecord[];
}

export interface KnowledgeUpdateRequest {
  expected_updated_at?: string;
  topic?: string;
  claim?: string;
  ttl_hours?: number | null;
  visibility?: 'subject_private' | 'public';
  allow_work?: boolean;
}

/* -------------------------------------------------- 标准 MCP 客户端（P0-2） */

export interface McpToolGrant {
  name: string;
  input_schema?: Record<string, unknown> | null;
  description: string;
  enabled: boolean;
  requires_confirmation: boolean;
}

export interface McpServerRecord {
  id: string;
  name: string;
  endpoint: string;
  enabled: boolean;
  auth_header_name: string | null;
  has_auth_token: boolean;
  tools: McpToolGrant[];
  last_probed_at: string | null;
  last_error: string | null;
}

export interface McpProbeToolSpec {
  name: string;
  description: string;
  input_schema?: Record<string, unknown>;
}

export interface McpProbeResponse {
  server_name: string;
  server_version: string | null;
  tools: McpProbeToolSpec[];
}

export interface McpServersResponse {
  servers: McpServerRecord[];
}

/* -------------------------------------------------- 平台能力矩阵 & 情绪表情包（P1-1） */

export interface PlatformCapability {
  channel: string;
  label: string;
  supports_stickers: boolean;
  supports_voice_messages: boolean;
  supports_realtime_voice_call: boolean;
  supports_voice_barge_in: boolean;
  supports_interactive_confirmation: boolean;
  supports_proactive_push: boolean;
  sticker_degradation_note: string;
  voice_call_degradation_note: string;
}

export type StickerFrequency = 'never' | 'occasional' | 'active';

export interface StickerRecord {
  sticker_id: string;
  label: string;
  /** 空串 = 还没分类。后端允许新增时留空，等批量自动打标补上。 */
  emotion: string;
  image_url: string;
  mime_type: string;
  created_at: string;
  /**
   * 用户手改过标签。自动打标**不会**覆盖它——所以界面上这批永远是
   * 「保留」，这也是批量结果里 `skipped_manual` 的来源。
   * 旧记录可能没有这个字段，按「有 emotion 就算手工」的旧默认理解。
   */
  manual_edited?: boolean;
  /** 收录自群聊候选时由 VLM 给出的多情绪标签（`emotion` 是其中命中预设的第一个）。 */
  emotion_tags?: string[];
  scene_hint?: string;
  /** 梗文案。候选收录时 `label` 也优先取它。 */
  caption?: string;
  sha256?: string | null;
  /** `true` = 自动入库（未经人工审核），超过上限时按最近使用时间淘汰。 */
  auto_collected?: boolean;
  last_used_at?: string | null;
}

/**
 * 群表情候选的状态（`ling/domains/media/stickers.py` 的 `CandidateStatus`）。
 *
 * `pending_tag` = 已登记、等出现次数够了交给 VLM；`pending_review` = 识别完等人审。
 * 拉黑（`blocked`）的候选预览图端点直接 404，列表里不再展示。
 */
export type StickerCandidateStatus =
  | 'pending_tag'
  | 'pending_review'
  | 'approved'
  | 'rejected'
  | 'blocked';

/** `GET /v1/stickers/candidates` 的一项：后端 `StickerCandidate.to_dict()` 的全部列。 */
export interface StickerCandidate {
  id: string;
  sha256: string;
  storage_key: string;
  mime_type: string;
  source_group_id: string;
  seen_count: number;
  status: StickerCandidateStatus | string;
  emotion_tags: string[];
  scene_hint: string;
  caption: string;
  /** VLM 置信度 0–1；还没识别时为 null。 */
  confidence: number | null;
  created_at: string;
  updated_at: string;
}

export interface StickerCandidateQuery {
  status?: StickerCandidateStatus | null;
  group_id?: string | null;
  /** 1–100，后端默认 50。 */
  limit?: number;
  offset?: number;
}

/**
 * `POST /v1/stickers/candidates/{id}/approve` 的可选请求体（`StickerTagOverrides`）。
 * 缺省的键 = 沿用 VLM 结果；`emotion_tags` 最多 16 个，文案最长 400 字。
 */
export interface StickerTagOverrides {
  emotion_tags?: string[];
  scene_hint?: string;
  caption?: string;
}

export type StickerCandidateBatchAction = 'approve' | 'reject' | 'block';

export interface StickerCandidateBatchError {
  id: string;
  status_code: number;
  message: string;
}

/** 批量操作逐条独立：成功的进 `items`，失败的进 `errors`，不是全有或全无。 */
export interface StickerCandidateBatchResult {
  items: StickerCandidate[];
  errors: StickerCandidateBatchError[];
}

/** OneBot `LING_ONEBOT_STICKER_COLLECT_MODE` 的三个合法取值。 */
export type OneBotStickerCollectMode = 'off' | 'review' | 'auto';

/** QQ Phase 1/2 新增的 OneBot 配置键（`ling/settings/connector_fields.py`）。 */
export type OneBotQqFeatureFieldKey =
  | 'LING_ONEBOT_FORWARD_PARSE_ENABLED'
  | 'LING_ONEBOT_FORWARD_MAX_NODES'
  | 'LING_ONEBOT_EMOJI_LIKE_ENABLED'
  | 'LING_ONEBOT_POKE_BYSTANDER_ENABLED'
  | 'LING_ONEBOT_STICKER_COLLECT_MODE'
  | 'LING_ONEBOT_STICKER_MIN_SEEN'
  | 'LING_ONEBOT_STICKER_DAILY_QUOTA'
  | 'LING_ONEBOT_STICKER_GROUP_WHITELIST';

/** `POST /v1/stickers/auto-tag` 的计数：四类互不重叠，加起来等于存量张数。 */
export interface StickerAutoTagResult {
  total: number;
  tagged: number;
  skipped_manual: number;
  skipped_invalid: number;
}

export interface StickersStateResponse {
  frequency: StickerFrequency;
  items: StickerRecord[];
  emotion_tags: string[];
  platforms: PlatformCapability[];
}

/* -------------------------------------------------- 世界：位置天气、日记、创作与轮次观测 */

export interface LocationConfig {
  city: string;
  latitude: number | null;
  longitude: number | null;
  enabled: boolean;
}

export interface WeatherSnapshot {
  city: string;
  condition: string;
  temperature_c: number | null;
  is_day: boolean | null;
  observed_at: string | null;
  status: 'ready' | 'unconfigured' | 'unavailable';
  note: string;
}

export interface WorldRealityResponse {
  config: LocationConfig;
  weather: WeatherSnapshot;
}

export interface DiaryEntryRecord {
  entry_id: string;
  date: string;
  title: string;
  content: string;
  mood: string;
  weather_note: string | null;
  origin: string;
  fact_eligible: boolean;
  source_activity_ids: string[];
  created_at: string;
}

export interface DiaryListResponse {
  entries: DiaryEntryRecord[];
}

/**
 * 一张创作草稿的生图进度。
 *
 * `running` 是**服务端已认领**的那一刻写下的，所以刷新后仍然看得到——
 * 这正是「处理中刷新」要能显示的东西，不能只靠前端本地状态。
 * `uncertain` 表示上游可能已经出了图（超时、连接断开、返回体解析不了），
 * 后端刻意不重试也不放行再次生成，界面据此提示去上游核对。
 */
export type CreativeGenerationState = 'none' | 'running' | 'ready' | 'rejected' | 'uncertain';

export interface CreativeDraftRecord {
  origin?: { activity_id: string; segment_id: string; title: string; start_at: string; revision: number };
  draft_id: string;
  kind: 'photo_share' | 'creative_sketch';
  caption: string;
  image_prompt: string;
  image_url: string | null;
  state: 'draft' | 'shared' | 'text_only_shared' | 'skipped';
  target_channel: string | null;
  note: string;
  created_at: string;
  /** 旧草稿没有这两项时按 `none` / null 处理。 */
  generation_state?: CreativeGenerationState;
  generation_error?: string | null;
  recipe_metadata?: Record<string, unknown>;
}

export interface CreativeListResponse {
  drafts: CreativeDraftRecord[];
}

/** 一次生图调用的目标：主模型在前，可选备用模型在后。 */
export interface CreativeImageTarget {
  provider_id: string;
  model_id: string;
}

/* -------------------------------------------------- 衣橱 */

export type OutfitWeather = 'sunny' | 'rainy' | 'cold' | 'hot' | 'indoor' | 'any';
export type OutfitFormality = 'home' | 'casual' | 'outing';

export interface WardrobeItem {
  outfit_id: string;
  name: string;
  description_zh: string;
  prompt_tags_en: string;
  weather_suitability: OutfitWeather[];
  formality: OutfitFormality;
}

export interface PersonaAppearance {
  revision: number;
  character_prompt: string;
  reference_image: string | null;
}

export interface ImageSelection {
  signature: string;
  config_revision?: number;
  use_reference?: boolean;
  use_prompt?: boolean;
  use_outfit?: boolean;
}

export interface WardrobeListResponse {
  date?: string;
  persona_id?: string;
  name?: string;
  signature?: string;
  has_prompt?: boolean;
  has_reference?: boolean;
  today?: Pick<WardrobeItem, 'outfit_id' | 'name' | 'description_zh' | 'prompt_tags_en'> | null;
  items: WardrobeItem[];
}

export interface WardrobeItemInput {
  name: string;
  description_zh: string;
  prompt_tags_en: string;
  weather_suitability: OutfitWeather[];
  formality: OutfitFormality;
}

export interface TurnTelemetrySummary {
  total_turns: number;
  avg_total_ms: number;
  avg_recall_ms: number | null;
  avg_llm_ms: number | null;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_cached_tokens: number;
  avg_cache_hit_ratio: number;
}

export interface TurnTelemetryItem {
  turn_id: string;
  channel: string;
  model_id: string;
  recall_ms: number | null;
  compile_ms: number | null;
  llm_ms: number | null;
  delivery_ms: number | null;
  total_ms: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_hit_ratio: number;
  memory_hits: number;
  proactive_blocked_reason: string | null;
  created_at: string;
}

/* -------------------------------------------------- 群聊性格 / 群黑话 / 兴趣度门控（QQ Phase 3） */
/*
 * 与后端 `src/ling/api/routes/group_culture.py` + `domains/memory/group_jargon.py` 同形。
 * 性格（活跃度 / 复读 / 戳一戳）是**按群**存的，和黑话开关同在一份群设置里。
 */

/** 被戳一戳时的反应偏好。`auto` = 交给她当下的心情决定。 */
export type GroupPokePreference = 'auto' | 'poke_back' | 'banter' | 'ignore';

/** 词条可见性：只在本群用，或允许在共同群友互动时带到别的群。 */
export type GroupJargonVisibility = 'group_only' | 'cross_group_ok';

/** 词条来源：自动学习，或管理员手动录入 / 改过（改过的自动词条会变成 `manual`）。 */
export type GroupJargonSource = 'auto' | 'manual';

/** `GET /v1/group-culture/{group_id}/jargon` 的一项（后端 `JargonOut`）。 */
export interface GroupJargonItem {
  id: string;
  group_id: string;
  /** 服务端已做 NFKC + casefold + 空白归一化。 */
  term: string;
  meaning: string;
  usage_example: string;
  tone: string;
  weight: number;
  source: GroupJargonSource | string;
  visibility: GroupJargonVisibility;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  /** 自动词条按 30 天半衰期衰减后的权重；手动词条等于 `weight`。 */
  effective_weight: number;
}

/**
 * `POST /v1/group-culture/{group_id}/jargon` 的请求体（后端 `JargonInput`，`extra=forbid`）。
 *
 * 按 `(group_id, 归一化后的 term)` upsert：没有 `id` 字段；同名即覆盖。
 * `meaning` 必填，所以切可见性 / 启停也要带上整条。
 */
export interface GroupJargonInput {
  term: string;
  meaning: string;
  usage_example?: string;
  tone?: string;
  weight?: number;
  visibility?: GroupJargonVisibility;
  enabled?: boolean;
}

/** `GET /v1/group-culture/groups` 的一项 / `PATCH .../settings` 的响应（后端 `CultureOut`）。 */
export interface GroupAdviceValue {
  text: string;
  revision: string | null;
  instance_id: string;
}

export interface GroupCultureSettings {
  group_id: string;
  accounts?: { session_id: string; instance_id: string }[];
  /** 自动从群聊里学黑话（后端默认关）。 */
  jargon_learning_enabled: boolean;
  /**
   * 总开关：允许把本群标成「可跨群」的词条带到与共同群友的互动里（后端默认开）。
   * 关掉时本群词条的 `cross_group_ok` 一律不生效（标记保留）。
   */
  allow_cross_group_export: boolean;
  /** 群聊活跃度 0–1：0 = 潜水型，1 = 话痨型（默认 0.5）。 */
  activity_level: number;
  /** 复读意愿 0–1（默认 0.2）。 */
  repeat_willingness: number;
  poke_preference: GroupPokePreference;
  /** 从没保存过设置的群为 null。 */
  updated_at?: string | null;
}

/** `PATCH /v1/group-culture/{group_id}/settings` 的请求体：只发改了的键（`exclude_unset`）。 */
export type GroupCultureSettingsPatch = Partial<Omit<GroupCultureSettings, 'group_id' | 'updated_at'>>;

/** 兴趣度门控动作（`kernel/cadence.py::GroupInterestAction`）；认不出来的值原样显示。 */
export type GroupInterestAction = 'ignore' | 'light_react' | 'defer_and_watch' | 'reply';

/** `group_interest_decided` 日志事件里的决策（`GroupInterestPlan.telemetry()`）。 */
export interface GroupInterestDecision {
  decision: GroupInterestAction | string;
  /** 兴趣度得分 0–1。 */
  score: number;
  /** 原因码，如 `directly_addressed` / `repeat_chain` / `low_interest`。 */
  reason_code: string;
  /** `defer_and_watch` 的观望秒数。 */
  defer_seconds?: number | null;
  /** 这轮有可跟的复读。 */
  repeat_candidate?: boolean;
}

export interface TurnTelemetryResponse {
  summary: TurnTelemetrySummary;
  recent: TurnTelemetryItem[];
}

/* -------------------------------------------------- 活人演化运维观测（Living Soul） */

export interface OpenLoopRecord {
  loop_id: string;
  owner: 'user' | 'actor';
  subject_id: string | null;
  visibility: string;
  title: string;
  context_note: string;
  expected_at: string | null;
  expires_at: string;
  state: 'open' | 'mentioned' | 'resolved' | 'expired' | 'retracted';
  progress_steps: string[];
  mention_count: number;
  created_at: string;
}

export interface SharedSymbolRecord {
  symbol_id: string;
  phrase: string;
  meaning: string;
  hit_count: number;
  last_used_at: string | null;
}

export interface RelationshipMilestoneRecord {
  milestone_id: string;
  date: string;
  title: string;
  summary: string;
}

export interface LivingStrataResponse {
  stance: 'new' | 'familiar' | 'close' | 'deep_trust';
  shared_symbols: SharedSymbolRecord[];
  milestones: RelationshipMilestoneRecord[];
}

export interface CurrentObsessionRecord {
  topic: string;
  started_at: string;
  expires_at: string;
  enthusiasm: number;
}

export type LivingValueSource = 'unknown' | 'default' | 'estimated' | 'owner' | 'self_assessment';

export interface LivingStateResponse {
  actor_id: string;
  valence: number;
  arousal: number;
  mood_label: string;
  mood_source?: LivingValueSource;
  social_battery: number;
  battery_source?: Exclude<LivingValueSource, 'self_assessment'>;
  current_obsessions: CurrentObsessionRecord[];
  soft_catchphrases: string[];
  updated_at: string;
}

/** `GET /v1/living/self-canon`：她说过的关于自己的话（与提示词同一份台账）。 */
export interface SelfCanonRecord {
  entry_id: string;
  basis?: 'said' | 'note';
  quote?: string | null;
  persona_revision?: number | null;
  progress?: string | null;
  category: 'meal' | 'activity' | 'preference' | 'plan' | 'experience';
  statement: string;
  source: 'reply' | 'agenda' | 'diary';
  /** `actor_public` 在群里也会提到；`subject_private` 只在和你的私聊里用。 */
  visibility: 'actor_public' | 'subject_private';
  created_at: string;
  expires_at: string | null;
}

export interface SelfAccount {
  entries: SelfCanonRecord[];
  scope?: 'private' | 'group' | 'sealed' | 'restricted' | 'clearing';
  experiences?: { summary: string; occurred_at: string; origin: string }[];
  simulation?: string | null;
  drafts?: UnsentDraftRecord[];
  state?: LivingStateResponse | null;
}

export interface UnsentDraftRecord {
  draft_id: string;
  text: string;
  reason_unsent: string;
  selected_for_prompt?: boolean;
  created_at: string;
  expires_at: string;
  mentioned: boolean;
}

/* -------------------------------------------------- 全局工具急停（/v1/tools/emergency-stop） */

export interface EmergencyStopStatusResponse {
  global_active: boolean;
  global_activated_at: string | null;
  windows: Record<string, string>;
  state_unavailable: boolean;
}
