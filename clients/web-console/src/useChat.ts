/**
 * 聊天状态机：会话、消息、SSE 流、停止、失败重试。
 *
 * 原则：
 * - 浏览器不存权威历史；刷新/切换会话一律从 `/v1/sessions/{id}/messages` 重建。
 * - 增量文本只做展示；终态以服务端 `turn.completed/stopped/failed` 或消息接口为准。
 * - 停止后不再追加文本（即使还有迟到的 delta）。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError, serverNowMsFromResponse } from './api';
import { bubbleText } from './displayText';
import { explainError, explainTurnError, type ExplainedError } from './errors';
import {
  fetchVoiceMessages,
  indexVoicesByMessage,
  refetchVoiceUrl,
  reportPlayback,
} from './voiceMessages';
import type { VoiceMessageView } from './components/VoicePlayer';
import { newClientTurnId } from './format';
import { navigate, routePath, sessionMode } from './route';
import { consumeSse, StreamAbortError } from './sse';
import { isResumeFrame, readStopReceipt } from './turnContract';
import {
  attemptOf, buildRecoveredFinal, followTurnResume, isTerminalState, matchesTurn,
  type TurnReceipt,
} from './turnResume';
import {
  mergeRecallProposals,
  proposalFromServer,
  proposalsFromFinal,
  recallExpired,
  type RecallProposalView,
} from './recall';
import type {
  ChatMessage,
  DeltaData,
  MessageAttachment,
  MessageReactionSummary,
  PlatformSendState,
  RecallMark,
  ReplyPreview,
  SendTurnOptions,
  SessionRecord,
  SseEvent,
  TurnDeferredData,
  TurnStartedData,
  TurnState,
  TurnView,
} from './types';

/** 无新数据多久算超时（服务端会先给 provider_timeout，这里只兜底网络静默）。 */
const STREAM_IDLE_MS = 45_000;
const POLL_MS = 2_000;
export const SESSION_LIST_POLL_MS = 5_000;
/** 一页历史条数。与后端 `list_messages` 的上限（500）留出余量。 */
const PAGE_SIZE = 100;
const STOP_FALLBACK_MS = 5_000;
const SEEN_COUNTS_STORAGE_KEY = 'ling.chat.seenCounts.v1';
const LAST_PREVIEW_STORAGE_KEY = 'ling.chat.lastPreviews.v1';
const MAX_STORED_SESSION_META = 200;
const QUOTE_PREFIX_RE = /^>\s*\[quote:[^\]\n]*\][^\n]*\n+/;

function readStoredNumberMap(key: string): Record<string, number> {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return {};
    const raw = window.localStorage.getItem(key);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const result: Record<string, number> = {};
    for (const [id, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === 'number' && Number.isFinite(value) && value >= 0) {
        result[id] = Math.trunc(value);
      }
    }
    return result;
  } catch {
    return {};
  }
}

function readStoredStringMap(key: string): Record<string, string> {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return {};
    const raw = window.localStorage.getItem(key);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const result: Record<string, string> = {};
    for (const [id, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === 'string' && value.trim()) {
        result[id] = value;
      }
    }
    return result;
  } catch {
    return {};
  }
}

function writeStoredMap(key: string, map: Record<string, number | string>): void {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return;
    const entries = Object.entries(map);
    const trimmed =
      entries.length > MAX_STORED_SESSION_META
        ? Object.fromEntries(entries.slice(entries.length - MAX_STORED_SESSION_META))
        : map;
    window.localStorage.setItem(key, JSON.stringify(trimmed));
  } catch {
    // 隐私模式或存储配额不足时静默降级，绝不影响聊天主流程。
  }
}

function summarizeMessagePreview(message: UiMessage): string {
  if (message.recalledAt) return '消息已撤回';
  const cleaned = bubbleText(message.text).replace(QUOTE_PREFIX_RE, '').replace(/\s+/g, ' ').trim();
  const attachmentFallback =
    message.attachments?.some((att) => att.kind === 'sticker')
      ? '[表情包]'
      : message.attachments?.some((att) => att.kind === 'image')
        ? '[图片]'
        : '';
  const base =
    cleaned ||
    attachmentFallback ||
    (message.outputModality === 'voice' ? '[语音]' : message.silenceReason ? '（沉默）' : '');
  if (!base) return '';
  const prefixed =
    message.role === 'user' && message.senderName ? `${message.senderName}: ${base}` : base;
  return prefixed.length > 60 ? `${prefixed.slice(0, 60)}…` : prefixed;
}

function lastPreviewFromMessages(list: UiMessage[]): string | null {
  for (let i = list.length - 1; i >= 0; i -= 1) {
    const item = list[i];
    if (!item || item.system) continue;
    const snippet = summarizeMessagePreview(item);
    if (snippet) return snippet;
  }
  return null;
}

function shallowEqualNumberMap(a: Record<string, number>, b: Record<string, number>): boolean {
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (a[key] !== b[key]) return false;
  }
  return true;
}

function applyOptimisticReaction(
  reactions: MessageReactionSummary[] | undefined,
  emoji: string,
): MessageReactionSummary[] {
  const list = reactions ? reactions.map((item) => ({ ...item })) : [];
  const index = list.findIndex((item) => item.emoji === emoji);
  if (index === -1) {
    list.push({ emoji, count: 1, reacted_by_me: true });
    return list;
  }
  const existing = list[index]!;
  if (existing.reacted_by_me) {
    if (existing.count <= 1) {
      list.splice(index, 1);
    } else {
      list[index] = { ...existing, count: existing.count - 1, reacted_by_me: false };
    }
  } else {
    list[index] = { ...existing, count: existing.count + 1, reacted_by_me: true };
  }
  return list;
}

function maxSequenceFromMessages(list: UiMessage[]): number {
  let maxSeq = 0;
  for (const item of list) {
    if (typeof item.sequence === 'number' && Number.isFinite(item.sequence) && item.sequence > maxSeq) {
      maxSeq = item.sequence;
    }
  }
  return maxSeq;
}

export interface UiMessage {
  key: string;
  proactive?: boolean;
  messageId: string | null;
  turnId: string | null;
  clientTurnId: string | null;
  role: 'user' | 'actor';
  system: boolean;
  text: string;
  outputModality?: 'text' | 'voice';
  speechState?: string;
  speechDeliveryState?: string | null;
  state: TurnState;
  createdAt: string;
  modelLabel: string | null;
  errorCode: string | null;
  errorMessage: string | null;
  errorDetail: string | null;
  errorTraceId: string | null;
  retriable: boolean;
  local: boolean;
  attempt: number | null;
  checking?: boolean;
  /** 消息历史通常只带终态，没有本次尝试能否重试的回执。 */
  retryNeedsCheck?: boolean;
  /** 她选择不回时的理由。非空才显示。 */
  silenceReason: string | null;
  generationNote?: string | null;
  /** 发言人显示名（群名片优先、其次昵称）。她自己的消息与网页自己发的话都是 null。 */
  senderName: string | null;
  /** 发言人的平台号码（QQ 号）。界面上和名字分两行，不挤成 `@号码 名字`。 */
  senderId: string | null;
  senderAvatarUrl?: string | null;
  /**
   * 这条消息已被撤回的时刻（`null` = 没撤）。
   *
   * 两个来源合并成一个字段：她自己收回了（`recalled_at`）优先，其次是对方
   * 撤回（`retracted_at`）。界面只需要"这条已经不在平台上了"这一个事实；
   * 谁撤的在措辞上区分（她撤的才可能出现在「她想撤回」的上下文里）。
   */
  recalledAt: string | null;
  /** 是她自己撤回的（区别于"对方撤回"）。 */
  recalledByActor: boolean;
  recallState?: string | null;
  /**
   * 服务端单调序号。历史分页的游标就是它——本地未落库的消息没有序号（`null`）。
   *
   * 可选：既有测试 fixture 按旧字段集构造，缺省按 `null` 处理（= 不可作游标）。
   */
  sequence?: number | null;
  /** Phase 2 结构化引用、附件与表情回应（旧服务端/fixture 缺省时安全兜底）。 */
  replyToMessageId?: string | null;
  replyPreview?: ReplyPreview | null;
  attachments?: MessageAttachment[];
  reactions?: MessageReactionSummary[];
  /** 本地失败重发时保留的原始发送选项（不落库）。 */
  sendOptions?: SendTurnOptions;
}

export interface LiveTurn {
  kind: 'send' | 'retry';
  sessionId: string;
  turnId: string | null;
  actorKey: string;
  attempt?: number | null;
  state: 'connecting' | 'streaming' | 'stopping' | 'checking';
  stopRequested: boolean;
  startedAt: number;
}

export interface Notice {
  kind: 'error' | 'info';
  text: string;
  detail?: string;
  awaitingInput?: string;
}

/**
 * 服务端把"没有"给成 null / undefined / 空串都算没有。
 * 空串会渲染出一行空白署名，比缺字段更难看，所以统一折成 null。
 */
function optionalText(value: string | null | undefined): string | null {
  const text = (value ?? '').trim();
  return text || null;
}

function stopError(error: unknown): string {
  if (!rejected(error)) return '未能确认停止结果。';
  return error.status === 409 ? '停止请求被拒绝，本次尝试已失效。' : '停止请求被拒绝。';
}

function rejected(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408;
}

export function buildServerMessage(message: ChatMessage): UiMessage {
  const failed = message.state === 'failed';
  const explained = failed
    ? explainTurnError({ code: message.error_code ?? 'internal' })
    : null;
  return {
    key: message.message_id,
    proactive: message.role === 'actor' && message.origin === 'simulated',
    messageId: message.message_id,
    turnId: message.turn_id,
    clientTurnId: message.role === 'user' && message.turn_id ? message.client_turn_id ?? null : null,
    role: message.role === 'user' ? 'user' : 'actor',
    system: message.role === 'system',
    text: message.text,
    outputModality: message.output_modality ?? 'text',
    speechState: message.speech_state ?? 'none',
    speechDeliveryState: message.speech_delivery_state ?? null,
    state: message.state,
    createdAt: message.created_at,
    modelLabel: message.model_label,
    errorCode: message.error_code,
    generationNote: message.handled_as === 'incomplete' ? message.handled_reason : null,
    errorMessage: explained?.reason ?? (message.handled_as === 'failed' ? message.handled_reason ?? null : null),
    errorDetail: explained?.hint ?? null,
    errorTraceId: null,
    retriable: (message.state === 'failed' || message.state === 'stopped')
      && !message.recalled_at && !message.retracted_at && !('retriable' in message && message.retriable === false),
    local: false,
    attempt: attemptOf(message),
    retryNeedsCheck: attemptOf(message) !== null && !('retriable' in message),
    silenceReason:
      message.handled_as === 'ignored' || message.handled_as === 'missed' || message.handled_as === 'deferred'
        ? (message.handled_reason ?? '')
        : null,
    senderName: optionalText(message.sender_name),
    senderId: optionalText(message.sender_id),
    senderAvatarUrl: optionalText(message.sender_avatar_url),
    // 她自己撤回优先：`recalled_at` 非空说明这条是她的发言被收回，
    // 此时 `retracted_at` 不该覆盖它（那是"对方撤回"，语义不同）。
    recalledAt: optionalText(message.recalled_at) ?? optionalText(message.retracted_at),
    recalledByActor: Boolean(optionalText(message.recalled_at)),
    recallState: optionalText(message.recall_state),
    sequence: typeof message.sequence === 'number' ? message.sequence : null,
    replyToMessageId: message.reply_to_message_id ?? null,
    replyPreview: message.reply_preview ?? null,
    attachments: Array.isArray(message.attachments) ? message.attachments : [],
    reactions: Array.isArray(message.reactions) ? message.reactions : [],
  };
}

function mapServerMessages(messages: ChatMessage[]): UiMessage[] {
  const latest = new Map<string, UiMessage>();
  const result = messages.map(buildServerMessage);
  const recalled = new Set(result.filter(item => item.role === 'user' && item.recalledAt)
    .map(item => item.turnId));
  for (const item of result) {
    if (!item.turnId || item.role !== 'actor' || item.system) continue;
    if (recalled.has(item.turnId)) item.retriable = false;
    const previous = latest.get(item.turnId);
    if (previous && (previous.attempt ?? 0) > (item.attempt ?? 0)) {
      item.retriable = false;
    } else {
      if (previous) previous.retriable = false;
      latest.set(item.turnId, item);
    }
  }
  return result;
}

function emptyActor(key: string, turnId: string | null): UiMessage {
  return {
    key,
    messageId: null,
    turnId,
    clientTurnId: null,
    role: 'actor',
    system: false,
    text: '',
    outputModality: 'text',
    speechState: 'none',
    speechDeliveryState: null,
    state: 'pending',
    createdAt: new Date().toISOString(),
    modelLabel: null,
    errorCode: null,
    errorMessage: null,
    errorDetail: null,
    errorTraceId: null,
    retriable: false,
    local: true,
    attempt: null,
    silenceReason: null,
    senderName: null,
    senderId: null,
    recalledAt: null,
    recalledByActor: false,
    sequence: null,
    replyToMessageId: null,
    replyPreview: null,
    attachments: [],
    reactions: [],
  };
}

interface PumpOptions {
  kind: 'send' | 'retry';
  sessionId: string;
  clientTurnId: string | null;
  retryAttempt?: number | null;
  checkRetryState?: TurnState;
  text: string | null;
  turnId: string | null;
  actorKey: string;
  userKey: string | null;
  sendOptions?: SendTurnOptions;
}

/** 一次实时回复的显示目标。历史页把本地 key 替换为消息 ID 后仍接着打字。 */
export interface TypingTarget {
  actorKey: string;
  messageId: string | null;
  charsPerSecond: number;
}

export interface ChatState {
  typing?: TypingTarget | null;
  sessions: SessionRecord[];
  currentId: string | null;
  messages: UiMessage[];
  activeTurn: TurnView | null;
  live: LiveTurn | null;
  notice: Notice | null;
  bootstrapping: boolean;
  loadingMessages: boolean;
  /** 正在往上取更早的一页（界面在列表顶部显示一行"正在读取"）。 */
  loadingOlder: boolean;
  /** 还有更早的历史可以取。 */
  hasMoreHistory: boolean;
  /** 取更早的一页，并把它拼在现有消息前面（失败只落 notice，不动现有视图）。 */
  loadOlder: () => void;
  loadError: ExplainedError | null;
  send: (text: string, options?: SendTurnOptions, onDelivery?: (state: PlatformSendState) => void) => void;
  resend: (message: UiMessage) => void;
  retry: (turnId: string, attempt?: number | null) => void;
  stop: () => void;
  toggleReaction: (messageId: string, emoji: string) => Promise<void>;
  reloadMessages: () => void;
  reloadSessions: () => void;
  createSession: () => void;
  platformSending?: boolean;
  renameSession: (sessionId: string, title: string) => Promise<boolean>;
  pinSession: (sessionId: string, pinned: boolean) => Promise<void>;
  moveSession: (sessionId: string, anchorId: string, before: boolean) => Promise<void>;
  archiveSession: (sessionId: string) => Promise<void>;
  unarchiveSession: (sessionId: string) => Promise<void>;
  markSessionRead: (sessionId: string, scope?: 'visible' | 'all') => void;
  unreadBySession: Record<string, number>;
  lastPreviewBySession: Record<string, string>;
  selectSession: (sessionId: string) => void;
  dismissNotice: () => void;
  recallProposals: RecallProposalView[];
  recallProposalsUnavailable: boolean;
  voices: Map<string, VoiceMessageView>;
  voicesUnavailable: boolean;
  noteVoicePlayed: (
    messageId: string,
    info: { positionMs?: number; completed?: boolean },
  ) => void;
  /** 签名地址过期时重取。 */
  refreshVoiceUrl: (messageId: string) => Promise<string | null>;
  /** 手动重拉撤回提议列表。 */
  reloadRecallProposals: () => void;
  /** 点「撤回」：真的执行，成功/失败都收敛到卡片状态上。 */
  confirmRecall: (proposal: RecallProposalView) => void;
  /** 点「算了」：只把提议标成 declined。 */
  declineRecall: (proposal: RecallProposalView) => void;
}

/**
 * 把 `turn.deferred` 载荷变成一句给用户看的话。
 *
 * **钳过必须说出来**：她要求 999 秒、代码钳到 300 秒时，只说"等 5 分钟"
 * 等于把系统的上限伪装成她的选择。这是本项目反复强调的一条底线（与"不许把
 * 槽位忙包装成人格动作"同源），所以这里的文案分两种。
 *
 * 导出它是为了让单测直接断言文案，而不是去点 DOM 猜。
 */
function formatDeferralDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '一会儿';
  if (seconds >= 60) {
    const minutes = seconds / 60;
    const rounded = Math.round(minutes * 10) / 10;
    return `${Number.isInteger(rounded) ? rounded : rounded.toFixed(1)} 分钟`;
  }
  return `${Math.round(seconds)} 秒`;
}

export function describeDeferral(info: TurnDeferredData): string {
  const applied = Math.round(Number(info.applied_seconds ?? 0));
  const requested = Math.round(Number(info.requested_seconds ?? applied));
  const human = formatDeferralDuration(applied);
  if (info.clamped && requested > applied) {
    return `她说等会儿再回（本来想等 ${formatDeferralDuration(requested)}，最长只能等 ${human}）`;
  }
  return `她说等会儿再回（大约 ${human} 后）`;
}

/**
 * 把「最新一批消息」并进已有视图，而不是替换它。
 *
 * 为什么必须合并：轮询与"停止后对齐"拿到的是**最新一页**（默认最近 200 条），
 * 而视图里可能已经往上加载了几页更早的历史。直接 `setMessages(latest)` 会让
 * 已经读到的第 1 条凭空消失，页顶却仍写着「这里是这段对话的开头」——
 * 用户看到的是"历史被删了"。这正是验收复现的那条（260 条、加载过两页、
 * 轮询一次后 oldest 从 1 变成 0）。
 *
 * 合并规则：
 * - 服务端条目按 `key` 覆盖同一条（状态/正文以服务端为准）；
 * - 服务端**没有**的条目：仍在本地新旧区间之内的保留（分页加载的更早历史、
 *   还在飞的本地消息），区间之外才丢（窗口已经翻过去了）；
 * - 顺序按 `sequence` 排；没有序号的本地消息排在末尾（它们是最新发出的）。
 *
 * `serverFloor` 是这一批里最小的 `sequence`：比它更早的条目来自分页，保留。
 */
export function mergeLatestPage(prev: UiMessage[], latest: UiMessage[], recalls?: RecallMark[]): UiMessage[] {
  if (latest.length === 0) return applyRecalls(prev, recalls);

  /*
   * 去重必须按**服务端身份**（`messageId`）先匹配，`key` 只是退路。
   *
   * 本地先画出来的那条（`local-user-<clientTurnId>` / `local-actor-<clientTurnId>`）
   * 在 `turn.started` / `turn.completed` 里被补上了服务端 `messageId`，但 `key`
   * 保持不变。之后刷新（语音提交后的 `reloadMessages`、轮询）带回来的服务端
   * 记录用的是 `messageId` 当 `key`——只按 `key` 去重会把同一条消息当成两条，
   * 正是验收看到的 `sent=2, reply=2`。
   */
  const byKey = new Map(latest.map((message) => [message.key, message]));
  const byId = new Map<string, UiMessage>();
  const byRequest = new Map<string, UiMessage>();
  for (const message of latest) {
    if (message.messageId) byId.set(message.messageId, message);
    if (message.role === 'user' && message.messageId && message.turnId && message.clientTurnId) {
      byRequest.set(message.clientTurnId, message);
    }
  }
  const sequences = latest
    .map((message) => message.sequence)
    .filter((value): value is number => typeof value === 'number');
  const serverFloor = sequences.length > 0 ? Math.min(...sequences) : null;
  /** 已经认领过的服务端记录，最后不再补一遍（否则又是一条重复）。 */
  const claimed = new Set<string>();

  const merged = new Map<string, UiMessage>();
  for (const message of prev) {
    const fresh =
      byKey.get(message.key)
      ?? (message.messageId ? byId.get(message.messageId) : undefined)
      // 首帧前连接中断时本地尚无服务端轮次号。同文可能是两次独立发送。
      ?? (message.local && message.checking && message.role === 'user' && !message.messageId
          && !message.turnId && message.clientTurnId ? byRequest.get(message.clientTurnId) : undefined)
      // 同请求重放可能不给 user_message，终态也可能只带正文。
      ?? (!message.messageId && message.turnId ? latest.find((item) =>
        item.turnId === message.turnId && item.role === message.role && !item.system
        && (item.role === 'user' || (item.attempt === message.attempt && isTerminalState(item.state))),
      ) : undefined);
    if (fresh) {
      /*
       * 服务端说了算。`key` 用服务端那条的：本地 key 只是"还没落库"时的临时
       * 身份，保留它会让下一条消息再走一遍同样的错配。旧服务端未带请求号时保留本地记录。
       */
      claimed.add(fresh.key);
      merged.set(fresh.key, {
        ...fresh,
        attempt: fresh.attempt ?? message.attempt,
        // 消息页不一定有重试许可，不能抹掉同次终态的明确拒绝。
        retriable: fresh.retriable && (!isTerminalState(message.state) || message.retriable),
        retryNeedsCheck: isTerminalState(message.state) ? message.retryNeedsCheck : fresh.retryNeedsCheck,
        recalledAt: fresh.recalledAt ?? message.recalledAt,
        recalledByActor: fresh.recalledByActor || message.recalledByActor,
        replyPreview: message.replyPreview?.recalled
          && message.replyPreview.message_id === fresh.replyPreview?.message_id ? message.replyPreview : fresh.replyPreview,
        clientTurnId: message.clientTurnId ?? fresh.clientTurnId,
      });
      continue;
    }
    // 比这一页更早 = 用户往上翻出来的分页历史，保留。
    if (typeof message.sequence === 'number') {
      if (serverFloor !== null && message.sequence < serverFloor) {
        merged.set(message.key, message);
      }
      continue;
    }
    // SSE 可能先给出消息 ID，历史页稍后才读到这条。等匹配到权威记录再替换。
    merged.set(message.key, message);
  }
  for (const message of latest) {
    if (claimed.has(message.key)) continue;
    merged.set(message.key, message);
  }

  const ordered = [...merged.values()].sort((left, right) => {
    const a = left.sequence ?? null;
    const b = right.sequence ?? null;
    if (a === null && b === null) return 0;
    if (a === null) return 1;
    if (b === null) return -1;
    return a - b;
  });
  return applyRecalls(ordered, recalls);
}

/** 撤回在原序号上生效，增量消息为空时也要同步。正文仍留在控制台历史里。 */
function applyRecalls(rows: UiMessage[], recalls?: RecallMark[]): UiMessage[] {
  if (!recalls?.length) return rows;
  const byId = new Map(recalls.filter(m => m.recalled_at || m.retracted_at).map(m => [m.message_id, m]));
  const affected = new Set(rows.filter(r => r.role === 'user' && r.messageId && byId.has(r.messageId))
    .map(r => r.turnId));
  let changed = false;
  const result = rows.map(row => {
    const mark = row.messageId ? byId.get(row.messageId) : undefined;
    const preview = row.replyPreview;
    const recalledAt = mark?.recalled_at ?? row.recalledAt ?? mark?.retracted_at ?? null;
    const recalledByActor = row.recalledByActor || Boolean(mark?.recalled_at);
    const quote = preview && !preview.recalled && byId.has(preview.message_id)
      ? { ...preview, recalled: true, excerpt: '原消息已撤回' } : preview;
    const retriable = row.retriable && !mark && !(row.turnId && affected.has(row.turnId));
    if (recalledAt === row.recalledAt && recalledByActor === row.recalledByActor
        && quote === preview && retriable === row.retriable) return row;
    changed = true;
    return { ...row, recalledAt, recalledByActor, replyPreview: quote, retriable };
  });
  return changed ? result : rows;
}

export function useChat(
  routeSessionId: string | null,
  onTestMode: (value: boolean) => void,
  mode?: 'platform' | 'agent',
  groupId?: string | null,
  groupSpeaker?: string | null,
): ChatState {
  const routeName = mode === 'agent' ? 'agentChat' : 'chat';
  const sending = useRef(false);
  const [platformSending, setPlatformSending] = useState(false);
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [currentId, setCurrentId] = useState<string | null>(null);
  const [messages, setMessages] = useState<UiMessage[]>([]);
  const [activeTurn, setActiveTurn] = useState<TurnView | null>(null);
  const [live, setLive] = useState<LiveTurn | null>(null);
  const [typing, setTyping] = useState<TypingTarget | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [bootstrapping, setBootstrapping] = useState(true);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [loadError, setLoadError] = useState<ExplainedError | null>(null);
  /**
   * 还有没有更早的一页。
   *
   * 判据是「这一页取满了 `PAGE_SIZE`」而不是「条数为 0」：后端没有给 total，
   * 只有"这一页有没有被截断"这一个信号。取满就说可能还有——多点一次最多多
   * 一次空请求，比"少一条没加载却显示已经到头"更可接受。
   */
  const [hasMoreHistory, setHasMoreHistory] = useState(false);
  const loadingOlderRef = useRef(false);
  const [recallProposals, setRecallProposals] = useState<RecallProposalView[]>([]);
  const [recallProposalsUnavailable, setRecallProposalsUnavailable] = useState(false);
  /*
   * 语音消息（SP03）：`message_id → 语音`。
   *
   * 与撤回提议同一套"按会话加载、切换时清空"的模式——语音也是**按会话**的，
   * 留着上一个会话的映射会让播放器挂到新会话的消息下面。
   * `voicesUnavailable` 与"这个会话没有语音"必须分开：后者是正常事实，
   * 前者是"列表没取到"，界面要提示，否则用户会以为她根本没发语音。
   */
  const [voices, setVoices] = useState<Map<string, VoiceMessageView>>(new Map());
  const [voicesUnavailable, setVoicesUnavailable] = useState(false);
  const [unreadBySession, setUnreadBySession] = useState<Record<string, number>>({});
  const [lastPreviewBySession, setLastPreviewBySession] = useState<Record<string, string>>(() =>
    readStoredStringMap(LAST_PREVIEW_STORAGE_KEY),
  );

  const currentIdRef = useRef<string | null>(null);
  const sessionsRef = useRef<SessionRecord[]>([]);
  const seenCountsRef = useRef<Record<string, number>>(readStoredNumberMap(SEEN_COUNTS_STORAGE_KEY));
  const lastReportedReadSeqRef = useRef<Record<string, number>>({});
  const liveRef = useRef<LiveTurn | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const stopLiveRef = useRef<(() => Promise<void>) | null>(null);
  const messagesRef = useRef<UiMessage[]>([]);
  const activeTurnRef = useRef<TurnView | null>(null);
  const recallProposalsRef = useRef<RecallProposalView[]>([]);
  // A response started before a successful local change cannot replace that change.
  const sessionsRevisionRef = useRef(0);
  const sessionsRequestRef = useRef(0);
  const sessionsAppliedRef = useRef(0);
  const historyRevision = useRef(0);

  useEffect(() => {
    sessionsRef.current = sessions;
  }, [sessions]);

  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  const reportReadToServer = useCallback((sessionId: string, sequence: number, force: boolean) => {
    if (!sessionId) return;
    const normalized = Math.max(0, Math.trunc(sequence));
    const lastReported = lastReportedReadSeqRef.current[sessionId] ?? -1;
    if (!force && (normalized <= 0 || normalized <= lastReported)) return;
    lastReportedReadSeqRef.current[sessionId] = Math.max(lastReported, normalized);
    void api.markSessionRead(sessionId, normalized).catch(() => undefined);
  }, []);

  const markSessionRead = useCallback(
    (sessionId: string, scope: 'visible' | 'all' = 'all') => {
      if (!sessionId) return;
      const found = sessionsRef.current.find((item) => item.session_id === sessionId);
      // 平台会话由 Ling 打开时清除已有未读，后台打开或滚动不改变角标。
      if (!found || sessionMode(found) === 'platform') return;
      const visible = currentIdRef.current === sessionId ? maxSequenceFromMessages(messagesRef.current) : 0;
      // Only the sidebar command may mark a message read from its summary.
      // A poll, a slow initial page or another tab may have advanced the cursor.
      if (scope === 'visible' && (document.hidden || (found.latest_sequence ?? 0) > visible)) return;
      const knownCount =
        typeof found.message_count === 'number' && Number.isFinite(found.message_count)
          ? Math.max(0, Math.trunc(found.message_count))
          : null;
      if (knownCount !== null) {
        const prevSeen = seenCountsRef.current[sessionId] ?? 0;
        if (knownCount !== prevSeen) {
          seenCountsRef.current = {
            ...seenCountsRef.current,
            [sessionId]: Math.max(prevSeen, knownCount),
          };
          writeStoredMap(SEEN_COUNTS_STORAGE_KEY, seenCountsRef.current);
        }
      }
      setUnreadBySession((prev) => {
        if (!(sessionId in prev)) return prev;
        const next = { ...prev };
        delete next[sessionId];
        return next;
      });
      const hasServerCursor =
        typeof found.latest_sequence === 'number' || typeof found.unread_count === 'number';
      const targetSeq = scope === 'visible' ? visible : Math.max(found.latest_sequence ?? knownCount ?? 0, visible);

      if ((found.unread_count ?? 0) > 0) {
        setSessions((prev) =>
          prev.map((item) =>
            item.session_id === sessionId
              ? {
                  ...item,
                  unread_count: 0,
                  last_read_sequence: Math.max(item.last_read_sequence ?? 0, targetSeq),
                }
              : item,
          ),
        );
      }

      if (scope === 'all') {
        reportReadToServer(sessionId, targetSeq, true);
      } else if (hasServerCursor && (targetSeq > 0 || (found.unread_count ?? 0) > 0)) {
        reportReadToServer(sessionId, targetSeq, (found.unread_count ?? 0) > 0);
      }
    },
    [reportReadToServer],
  );

  const recordSessionPreview = useCallback((sessionId: string, list: UiMessage[]) => {
    if (!sessionId || list.length === 0) return;
    const snippet = lastPreviewFromMessages(list);
    if (!snippet) return;
    setLastPreviewBySession((prev) => {
      if (prev[sessionId] === snippet) return prev;
      const next = { ...prev, [sessionId]: snippet };
      writeStoredMap(LAST_PREVIEW_STORAGE_KEY, next);
      return next;
    });
  }, []);

  useEffect(() => {
    if (!currentId || messages.length === 0) return;
    recordSessionPreview(currentId, messages);
  }, [currentId, messages, recordSessionPreview]);

  useEffect(() => {
    activeTurnRef.current = activeTurn;
  }, [activeTurn]);

  useEffect(() => {
    recallProposalsRef.current = recallProposals;
  }, [recallProposals]);

  /**
   * 合并一批撤回提议（**按 `proposal_id` 去重**）。
   *
   * 为什么要走 ref 再写 state：同一轮 final 可能重复到达（幂等重放、断线
   * 重连、SSE 重放），而 `setState` 的 updater 里读 `prev` 是安全的——但
   * `applyFinal` 是普通函数、同一 tick 里可能连调两次，用 ref 保证第二次
   * 看到的是第一次的结果。终态（已撤回/已放弃/过期）不会被翻回待确认。
   */
  const addRecallProposals = useCallback((incoming: RecallProposalView[]) => {
    if (incoming.length === 0) return;
    setRecallProposals((prev) => {
      const next = mergeRecallProposals(prev, incoming);
      recallProposalsRef.current = next;
      return next;
    });
  }, []);

  /** 把某条提议推进到新状态（不可变更新，保持顺序）。 */
  const patchRecallProposal = useCallback(
    (proposalId: string, patch: Partial<RecallProposalView>) => {
      setRecallProposals((prev) => {
        const next = prev.map((item) =>
          item.proposalId === proposalId ? { ...item, ...patch } : item,
        );
        recallProposalsRef.current = next;
        return next;
      });
    },
    [],
  );

  const commitLive = useCallback((next: LiveTurn | null) => {
    liveRef.current = next;
    setLive(next);
  }, []);

  const loadSessions = useCallback(async (isActive: () => boolean = () => true) => {
    const revision = sessionsRevisionRef.current;
    const request = ++sessionsRequestRef.current;
    const list = await api.listSessions();
    if (!isActive() || revision !== sessionsRevisionRef.current || request < sessionsAppliedRef.current) {
      return null;
    }
    sessionsAppliedRef.current = request;
    const seen = new Set<string>();
    const all = list.filter((item) => {
      if (seen.has(item.session_id)) return false;
      seen.add(item.session_id);
      return true;
    });
    const unique = mode ? all.filter((item) => sessionMode(item) === mode) : all;
    const focused = sessionsRef.current.find((item) => item.session_id === currentIdRef.current);
    if (focused && !unique.some((item) => item.session_id === focused.session_id)) {
      if (focused.current_session_id || (focused.group_id && unique.some(item => item.group_id === focused.group_id))) {
        unique.push(focused);
      }
    }
    sessionsRef.current = unique;
    setSessions(unique);

    // 两类会话共用摘要，只有网页对话维护浏览器的已读游标和旧版条数基线。
    const activeId = currentIdRef.current;
    const nextSeen = { ...seenCountsRef.current };
    let seenChanged = false;
    const nextUnread: Record<string, number> = {};
    const serverPreviews: Record<string, string> = {};
    for (const item of unique) {
      if (typeof item.last_message_preview === 'string' && item.last_message_preview.trim()) {
        serverPreviews[item.session_id] = item.last_message_preview.trim();
      }
      if (sessionMode(item) === 'platform') continue;
      const count =
        typeof item.message_count === 'number' && Number.isFinite(item.message_count)
          ? Math.max(0, Math.trunc(item.message_count))
          : 0;
      const hasServerUnread =
        typeof item.unread_count === 'number' && Number.isFinite(item.unread_count);
      const recorded = nextSeen[item.session_id];
      if (item.session_id === activeId) {
        const target = Math.max(recorded ?? 0, count);
        if (recorded !== target) {
          nextSeen[item.session_id] = target;
          seenChanged = true;
        }
      } else if (hasServerUnread) {
        const unread = Math.max(0, Math.trunc(item.unread_count!));
        if (unread > 0) nextUnread[item.session_id] = unread;
        if (recorded !== count) {
          nextSeen[item.session_id] = count;
          seenChanged = true;
        }
      } else if (recorded === undefined) {
        // 首次在本浏览器见到该会话时，以当前条数为基线，避免旧历史全部亮红点。
        nextSeen[item.session_id] = count;
        seenChanged = true;
      } else if (count > recorded) {
        nextUnread[item.session_id] = count - recorded;
      } else if (count < recorded) {
        nextSeen[item.session_id] = count;
        seenChanged = true;
      }
    }
    if (seenChanged) {
      seenCountsRef.current = nextSeen;
      writeStoredMap(SEEN_COUNTS_STORAGE_KEY, nextSeen);
    }
    if (Object.keys(serverPreviews).length > 0) {
      setLastPreviewBySession((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const [id, preview] of Object.entries(serverPreviews)) {
          if (next[id] !== preview) {
            next[id] = preview;
            changed = true;
          }
        }
        if (!changed) return prev;
        writeStoredMap(LAST_PREVIEW_STORAGE_KEY, next);
        return next;
      });
    }
    setUnreadBySession((prev) => (shallowEqualNumberMap(prev, nextUnread) ? prev : nextUnread));
    return all;
  }, [mode]);

  const reloadSessions = useCallback(() => {
    void loadSessions().catch(() => undefined);
  }, [loadSessions]);

  const loadMessages = useCallback(async (sessionId: string) => {
    if (!sessionId) return;
    const revision = ++historyRevision.current;
    setLoadingMessages(true);
    setLoadError(null);
    try {
      const data = await api.messages(sessionId, PAGE_SIZE);
      if (currentIdRef.current !== sessionId || revision !== historyRevision.current) return;
      const latest = mapServerMessages(data.messages);
      /*
       * 视野是不是空的，**在更新函数外面**读 ref 决定。
       *
       * 写成"在 setMessages 的 updater 里记一个 flag、出来再读"是错的：
       * React 可能把 updater 延后到渲染阶段才跑，那时 flag 还是初始值，
       * 边界就会被静默地判错。ref 是同步的，这一帧读到什么就是什么。
       */
      const viewWasEmpty = messagesRef.current.length === 0;
      setMessages((prev) => (prev.length ? mergeLatestPage(prev, latest) : latest));
      setActiveTurn(data.active_turn);
      // 只有整体替换时才重算边界。合并时视野边界由 `loadOlder` 维护——
      // 拿"最新一页有没有取满"去改它，会把"还有更早的"误判成"到头了"。
      if (viewWasEmpty) {
        setHasMoreHistory(data.messages.length >= PAGE_SIZE);
      }
    } catch (error) {
      if (currentIdRef.current !== sessionId || revision !== historyRevision.current) return;
      const explained = explainError(error);
      if (explained.code !== 'unauthorized') setLoadError(explained);
    } finally {
      if (currentIdRef.current === sessionId && revision === historyRevision.current) setLoadingMessages(false);
    }
  }, []);

  /**
   * 往上取一页。
   *
   * 游标取**当前最早一条有 sequence 的消息**——不能用 `messages[0]`：列表首位
   * 可能是本地刚发出、还没落库的那条（`sequence = null`），拿它当游标会
   * 反复请求同一段历史。
   *
   * 合并按 `messageId` 去重：轮询在分页请求飞行期间可能已经把同一批消息
   * 写进视图，直接 prepend 会出现重复 key（React 会开始丢行）。
   */
  const loadOlder = useCallback(() => {
    const sessionId = currentIdRef.current;
    if (!sessionId || loadingOlderRef.current) return;
    const cursor = messagesRef.current.find(
      (message) => typeof message.sequence === 'number',
    )?.sequence;
    if (cursor == null) {
      setHasMoreHistory(false);
      return;
    }
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    void (async () => {
      try {
        const data = await api.messages(sessionId, PAGE_SIZE, cursor);
        if (currentIdRef.current !== sessionId) return;
        const older = mapServerMessages(data.messages);
        setHasMoreHistory(older.length >= PAGE_SIZE);
        if (older.length > 0) {
          setMessages((prev) => {
            const seen = new Set(prev.map((message) => message.key));
            const head = older.filter((message) => !seen.has(message.key));
            return head.length > 0 ? [...head, ...prev] : prev;
          });
        }
      } catch (error) {
        if (currentIdRef.current !== sessionId) return;
        const explained = explainError(error);
        if (explained.code !== 'unauthorized') {
          setNotice({ kind: 'error', text: `读取更早的消息失败：${explained.reason}` });
        }
      } finally {
        loadingOlderRef.current = false;
        if (currentIdRef.current === sessionId) setLoadingOlder(false);
      }
    })();
  }, []);

  const reloadMessages = useCallback(() => {
    const sessionId = currentIdRef.current;
    if (sessionId) void loadMessages(sessionId);
  }, [loadMessages]);

  /**
   * 拉一次「她想撤回」的待确认列表。
   *
   * 为什么要有这条：流式事件只在一轮结束时给一次，关掉标签页就再也看不到了，
   * 而提议本身还挂在库里等人确认。所以**切换会话时与刷新消息时都要拉一次**。
   *
   * 失败**只影响卡片区**：`recallProposalsUnavailable` 单独一个标志，
   * 聊天主流程（收发消息）一点都不该被它拖住——撤回提议读不到和"她不能说话"
   * 是两件事。
   */
  const loadRecallProposals = useCallback(async (sessionId: string) => {
    if (!sessionId) return;
    try {
      const { items, serverNowMs } = await api.recallProposals(sessionId);
      if (currentIdRef.current !== sessionId) return;
      const nowMs = Date.now();
      addRecallProposals(items.map((item) => proposalFromServer(item, serverNowMs, nowMs)));
      setRecallProposalsUnavailable(false);
    } catch (error) {
      if (currentIdRef.current !== sessionId) return;
      const explained = explainError(error);
      if (explained.code === 'unauthorized') return;
      setRecallProposalsUnavailable(true);
    }
  }, [addRecallProposals]);

  /**
   * 拉这个会话的语音消息。
   *
   * 失败时**不清空**已有映射、只置 `voicesUnavailable`：一次网络抖动不该让
   * 已经显示出来的播放器整片消失（那看起来像"她的语音被删了"）。
   */
  const loadVoices = useCallback(async (sessionId: string) => {
    if (!sessionId) return;
    const { voices: list, failed } = await fetchVoiceMessages(sessionId);
    if (currentIdRef.current !== sessionId) return;
    setVoicesUnavailable(failed);
    if (!failed) setVoices(indexVoicesByMessage(list));
  }, []);

  /**
   * 上报一次播放，并**本地立刻**把播放状态推进。
   *
   * 为什么要本地推进：后端已经把 `play_count` 加上去了，如果等下一次
   * 全量拉取才更新，"你听过"这三个字会在用户点击后仍然显示"还没听"——
   * 那种延迟会让人以为播放没被记录。
   */
  const noteVoicePlayed = useCallback(
    (messageId: string, info: { positionMs?: number; completed?: boolean }) => {
      setVoices((prev) => {
        const current = prev.get(messageId);
        if (!current) return prev;
        const next = new Map(prev);
        next.set(messageId, {
          ...current,
          played: true,
          play_count: current.play_count + 1,
          last_played_at: new Date().toISOString(),
        });
        return next;
      });
      void reportPlayback(messageId, info);
    },
    [],
  );

  /** 签名地址过期时重取一次（并把它写回映射，避免每次播放都失败）。 */
  const refreshVoiceUrl = useCallback(async (messageId: string) => {
    const url = await refetchVoiceUrl(messageId);
    if (!url) return null;
    setVoices((prev) => {
      const current = prev.get(messageId);
      if (!current) return prev;
      const next = new Map(prev);
      next.set(messageId, { ...current, url });
      return next;
    });
    return url;
  }, []);

  /* ------------------------------------------------------------ 首次/切换会话 */
  useEffect(() => {
    let cancelled = false;
    abortRef.current?.abort();
    abortRef.current = null;
    stopLiveRef.current = null;
    historyRevision.current++;
    activeTurnRef.current = null;
    setNotice(null);
    commitLive(null);
    setActiveTurn(null);
    setTyping(null);
    setMessages([]);
    setCurrentId(null);
    currentIdRef.current = null;
    // 撤回提议是**按会话**的：切会话必须先清空，否则上一个会话的卡片会挂到
    // 新会话的消息下面（挂错消息比不显示更糟——用户会以为她要撤的是新那条）。
    setRecallProposals([]);
    recallProposalsRef.current = [];
    setRecallProposalsUnavailable(false);
    // 语音同样按会话：切会话必须清空，否则播放器会挂到新会话的消息下面。
    setVoices(new Map());
    setVoicesUnavailable(false);
    setHasMoreHistory(false);
    loadingOlderRef.current = false;
    setLoadingOlder(false);
    setBootstrapping(true);

    (async () => {
      try {
        let list: SessionRecord[] | null = null;
        while (!cancelled && list === null) {
          list = await loadSessions(() => !cancelled);
        }
        if (cancelled || list === null) return;
        let target = routeSessionId;
        let selected = list.find((session) => session.session_id === target);
        if (target && !selected && mode) {
          selected = await api.getSession(target);
          if (cancelled) return;
          const detail = selected;
          sessionsRef.current = [...sessionsRef.current.filter((item) => item.session_id !== detail.session_id), detail];
          setSessions(sessionsRef.current);
        }
        // A dossier link must never become an unfiltered conversation after
        // a correction or a change of account. Ordinary window URLs still work.
        if (groupId && groupSpeaker != null && selected?.group_id !== groupId) {
          setBootstrapping(false);
          return;
        }
        if (selected && mode) {
          const selectedMode = sessionMode(selected);
          if (mode !== selectedMode) {
            navigate(routePath({ name: selectedMode === 'agent' ? 'agentChat' : 'chat',
              sessionId: selected.session_id }) + window.location.search, { replace: true });
            return;
          }
        }
        if (target && !selected) target = null;
        if (!target) {
          const visible = mode
            ? list.filter((item) => sessionMode(item) === mode)
            : list;
          if (visible.length > 0) {
            target = visible[0]!.session_id;
          } else if (mode !== 'platform') {
            const created = await api.createSession();
            if (cancelled) return;
            sessionsRevisionRef.current += 1;
            setSessions((prev) => [created, ...prev.filter((item) => item.session_id !== created.session_id)]);
            target = created.session_id;
          } else {
            setBootstrapping(false);
            return;
          }
          const first = visible[0];
          const query = mode === 'platform' && first?.group_id && (first.group_source_count ?? 0) > 1
            ? '?group=' + encodeURIComponent(first.group_id) : '';
          navigate(routePath({ name: routeName, sessionId: target }) + query, { replace: true });
          return;
        }
        if (groupId && selected?.group_id !== groupId) {
          navigate(routePath({ name: routeName, sessionId: target }), { replace: true });
          return;
        }
        currentIdRef.current = target;
        setCurrentId(target);
        setBootstrapping(false);
        if (groupId) return;
        await Promise.all([
          loadMessages(target),
          loadRecallProposals(target),
          loadVoices(target),
        ]);
      } catch (error) {
        if (cancelled) return;
        const explained = explainError(error);
        if (explained.code !== 'unauthorized') setLoadError(explained);
        setBootstrapping(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [routeSessionId, mode, routeName, groupId, groupSpeaker, loadMessages, loadRecallProposals, loadSessions, loadVoices, commitLive]);

  useEffect(() => {
    if (!currentId && (mode !== 'platform' || bootstrapping)) return;
    let cancelled = false;
    let timer: number;
    async function refreshList() {
      if (document.visibilityState === 'visible') {
        await loadSessions(() => !cancelled).catch(() => undefined);
      }
      if (!cancelled) timer = window.setTimeout(refreshList, SESSION_LIST_POLL_MS);
    }
    timer = window.setTimeout(refreshList, SESSION_LIST_POLL_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [currentId, mode, bootstrapping, loadSessions]);

  useEffect(
    () => () => {
      abortRef.current?.abort();
    },
    [],
  );

  // Web invitations and other background turns can arrive in an already open chat.
  // The existing session list cursor wakes an idle Web chat only when it is behind.
  // Keep the dedicated platform poll and let local SSE own a streaming turn.
  const activeTurnId = activeTurn?.turn_id ?? null;
  const watchPlatform = mode === 'platform';
  const hasLocalStream = live !== null;
  const liveSequence = watchPlatform || hasLocalStream || activeTurnId ? 0
    : sessions.find(s => s.session_id === currentId && !s.archived)?.latest_sequence ?? 0;
  const webBehind = liveSequence > 0 && liveSequence > maxSequenceFromMessages(messages);
  useEffect(() => {
    if (groupId || !currentId || loadingMessages || hasLocalStream || (!watchPlatform && !activeTurnId && !webBehind)) return;
    let cancelled = false;
    let busy = false;
    let legacyPlatform = false;
    let timer: number;
    const tick = async () => {
      window.clearTimeout(timer);
      if (busy || cancelled || document.visibilityState !== 'visible') return;
      busy = true;
      const revision = historyRevision.current;
      const stale = () => cancelled || currentIdRef.current !== currentId
        || revision !== historyRevision.current || Boolean(liveRef.current);
      try {
        const cursor = maxSequenceFromMessages(messagesRef.current);
        const after = !activeTurnId && !legacyPlatform ? cursor : undefined;
        const first = watchPlatform ? messagesRef.current.find(m => m.sequence != null)?.sequence ?? undefined : undefined;
        let data = await api.messages(currentId, PAGE_SIZE, undefined, after, first);
        // Old servers only expose retractions on a page read.
        if (first !== undefined) legacyPlatform = !Array.isArray(data.recalls);
        // A busy group can advance by more than a full page during a turn.
        // Bridge that gap from our cursor instead of jumping to the latest page.
        if (after === undefined && data.messages.length === PAGE_SIZE
            && (data.messages[0]?.sequence ?? 0) > cursor + 1) {
          if (stale()) return;
          data = await api.messages(currentId, PAGE_SIZE, undefined, cursor, first);
        }
        if (stale() || document.visibilityState !== 'visible') return;
        if (data.messages.length || data.recalls?.length) {
          const latest = mapServerMessages(data.messages);
          setMessages((prev) => mergeLatestPage(prev, latest, data.recalls));
        }
        setActiveTurn(data.active_turn);
      } catch {
        // Keep the current timeline on transient errors; retry from the same cursor.
      } finally {
        busy = false;
        if (!cancelled && document.visibilityState === 'visible') timer = window.setTimeout(tick, POLL_MS);
      }
    };
    const onVisibility = () => {
      window.clearTimeout(timer);
      if (document.visibilityState === 'visible') void tick();
    };
    if (webBehind) void tick();
    else if (document.visibilityState === 'visible') timer = window.setTimeout(tick, POLL_MS);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [groupId, watchPlatform, webBehind, activeTurnId, hasLocalStream, currentId, loadingMessages]);

  /* ------------------------------------------------------------ 流处理 */
  const pump = useCallback(
    async (options: PumpOptions) => {
      const { kind, sessionId, actorKey, userKey, clientTurnId } = options;
      const controller = new AbortController();
      abortRef.current = controller;
      historyRevision.current++;
      setLoadingMessages(false);
      setTyping(null);
      setNotice(null);
      let reader = new AbortController();
      const interrupt = () => reader.abort();
      controller.signal.addEventListener('abort', interrupt, { once: true });
      let stopTimer: number | undefined;
      let attempt: number | null = null;
      let lastSequence = 0;
      let accepted = false;
      let stopping = false;
      let following = false;
      let superseded = false;
      let turnId = options.turnId;
      let accumulated = '';
      let terminal = false;
      /**
       * 这条 SSE 响应的服务端时刻（HTTP `Date` 头）。
       *
       * 流里下发的 `recall_proposals` **没有 `created_at`**（那是落库字段），
       * 而"还能撤几秒"必须用服务端时钟算。拿这一轮响应的 `Date` 当头锚，
       * 误差只有请求往返的一瞬；拿不到时退回本机时钟并在卡片上注明。
       */
      let streamServerNowMs: number | null = null;

      commitLive({
        kind,
        sessionId,
        turnId,
        actorKey,
        attempt,
        state: 'connecting',
        stopRequested: false,
        startedAt: Date.now(),
      });

      const owned = () => currentIdRef.current === sessionId
        && abortRef.current === controller && !controller.signal.aborted;
      const patchLive = (patch: Partial<LiveTurn>) => {
        const current = liveRef.current;
        if (!owned() || !current || current.sessionId !== sessionId || current.actorKey !== actorKey) return;
        commitLive({ ...current, ...patch });
      };
      const updateActor = (patch: Partial<UiMessage>) => {
        if (!owned()) return;
        setMessages((prev) =>
          prev.map((message) => (message.key === actorKey ? { ...message, ...patch } : message)),
        );
      };
      /*
       * 只改**这一轮的**那条用户消息，按 `key` 或 `messageId` 认。
       *
       * 为什么两个身份都要认：`mergeLatestPage` 在服务端记录回来时会用
       * **服务端那条**替换本地副本（`key` 变成 `message_id`）。只按本地 key
       * 找，就会在替换之后找不到人——于是 `turn.started` 之后才到的
       * `turn.completed`（沉默理由、失败态、`state=completed`）全部落空，
       * 界面上那条用户消息"看起来发了"，但其实一个字段都没更新。
       *
       * 也不能顺手新插一条：那就是同一句话显示两遍。
       */
      const updateUser = (patch: Partial<UiMessage>) => {
        if (!owned() || !userKey) return;
        /*
         * 认人用三个身份的**并集**：本地 `key`、`clientTurnId`、`messageId`。
         *
         * 三个都要：`mergeLatestPage` 会在服务端记录回来时把本地副本换成
         * 服务端那条（`key` 变成 `message_id`、`clientTurnId` 保留）；而
         * 续传/刷新走 `loadMessages` 时 `clientTurnId` 也可能是空的。
         * 只认其中一个，就会在"恰好换过身份"的那条路径上找不到人——
         * `turn.completed` 的沉默理由、失败态、`state=completed` 全部落空，
         * 而界面看起来一切正常（消息在、只是没更新）。这正是最难查的一类。
         */
        setMessages((prev) =>
          prev.map((message) => {
            const same =
              message.key === userKey
              || (clientTurnId != null && message.clientTurnId === clientTurnId)
              || (patch.messageId != null && message.messageId === patch.messageId);
            return same ? { ...message, ...patch } : message;
          }),
        );
      };
      const ensureActor = () => {
        if (!owned()) return;
        setMessages((prev) =>
          prev.some((message) => message.key === actorKey)
            ? prev
            : [...prev, emptyActor(actorKey, turnId)],
        );
      };
      const removeActor = () => {
        if (!owned()) return;
        setMessages((prev) => prev.filter((message) => message.key !== actorKey));
      };

      /*
       * 这一轮收到的 `turn.deferred` 载荷（如果有）。
       *
       * 为什么放在 `applyFinal` 外面：`turn.deferred` 与 `turn.completed` 是
       * **两个**事件，而"她延后了"这个事实要影响终态的处理（不画空气泡、
       * 把说明挂到用户消息上）。用一个闭包变量把两件事连起来，比在
       * `TurnFinalData` 上加一个"这一轮延后过"的布尔更诚实——后者会让
       * `turn.completed` 看起来自带延后语义，而它其实没有。
       */
      let deferredInfo: TurnDeferredData | null = null;

      const applyFinal = (eventName: string, data: TurnReceipt) => {
        if (terminal || !owned()) return;
        terminal = true;
        window.clearTimeout(stopTimer);
        attempt = attemptOf(data) ?? attempt ?? (data.message && attemptOf(data.message)) ?? null;
        updateActor({ turnId, attempt, checking: false });
        if (typeof data.text === 'string' && data.text) accumulated = data.text;
        if (data.decision === 'deferred_by_floor') accumulated = '';
        const serverMessage = (data.message ?? null) as ChatMessage | null;
        const fallbackState: TurnState =
          eventName === 'turn.completed'
            ? 'completed'
            : eventName === 'turn.stopped'
              ? 'stopped'
              : 'failed';
        const finalState = (data.state ?? fallbackState) as TurnState;
        const retryAllowed = data.retriable ?? data.error?.retriable ?? (finalState === 'stopped');
        setTyping((target) => {
          if (target?.actorKey !== actorKey) return target;
          if (finalState !== 'completed' || serverMessage?.output_modality === 'voice'
              || !(serverMessage ? serverMessage.text : accumulated)) {
            return null;
          }
          return serverMessage ? { ...target, messageId: serverMessage.message_id } : target;
        });

        if (eventName === 'turn.failed') {
          const explained = explainTurnError(
            data.error ?? { code: serverMessage?.error_code ?? 'internal', retriable: retryAllowed },
          );
          updateActor({
            messageId: serverMessage?.message_id ?? null,
            text: serverMessage?.text ?? accumulated,
            state: 'failed',
            modelLabel: (data.model_label ?? serverMessage?.model_label ?? null) as string | null,
            errorCode: explained.code,
            errorMessage: explained.reason,
            errorDetail: [explained.hint, explained.detail].filter(Boolean).join(' · ') || null,
            errorTraceId: explained.traceId,
            retriable: retryAllowed,
            local: false,
          });
        } else if (eventName === 'turn.completed' && data.decision === 'recall' && !serverMessage) {
          // 独占撤回没有新回复。只用本次执行结果更新原消息，不能再走旧提议流程。
          removeActor();
          updateUser({ state: 'completed', local: false });
          setActiveTurn(null);
          const result = data.recall_result;
          const recalledAt = result?.recalled_at;
          if (
            result?.state === 'recalled' && result.message_id
            && typeof recalledAt === 'string' && Number.isFinite(Date.parse(recalledAt))
          ) {
            setMessages((prev) => prev.map((message) =>
              message.messageId === result.message_id && message.role === 'actor' && !message.system
                ? { ...message, recalledAt, recalledByActor: true }
                : message,
            ));
          } else {
            const note = result?.state !== 'recalled' && typeof result?.note === 'string'
              ? result.note.trim() : '';
            setNotice({ kind: 'error', text: note || '无法确认这条消息是否已撤回。' });
          }
          return;
        } else if (finalState === 'completed' && deferredInfo && !serverMessage) {
          /*
           * 她**选择**过一会儿再回：这一轮确实没有正文，但**不是**空回复。
           *
           * 处置与 `silence` 相同（不留空气泡、把说明挂到用户那条消息上），
           * 区别只在文案：延后是"她说了会回"，沉默是"她这次不打算说"。
           * 混成同一句会让用户以为她不想理人。
           *
           * 钳过时必须让用户看得出来（`clamped` + `requested_seconds`）：
           * 只显示实际等 5 分钟，等于把系统的上限说成她的选择——用户会以为
           * 她只想等 5 分钟，而她想等 16 分钟。
           */
          removeActor();
          if (userKey) {
            updateUser({
              state: 'completed',
              local: false,
              silenceReason: describeDeferral(deferredInfo),
            });
          }
          setActiveTurn(null);
          return;
        } else if (finalState === 'completed' && data.decision === 'silence' && !serverMessage) {
          // 她选择不说话。**不能**留一个空气泡——那会渲染成「（无内容）」，
          // 看起来像生成失败，和"她这次不想说"完全是两回事。
          // 理由挂到用户那条消息上，界面上显示「她没回：<原因>」。
          removeActor();
          if (userKey) {
            updateUser({
              state: 'completed',
              local: false,
              silenceReason: data.decision_reason || '她这次没有开口',
            });
          }
          setActiveTurn(null);
          return;
        } else if (finalState === 'completed' && !serverMessage && !accumulated) {
          removeActor();
        } else if (serverMessage) {
          updateActor({
            messageId: serverMessage.message_id,
            turnId: serverMessage.turn_id,
            text: serverMessage.text,
            outputModality: serverMessage.output_modality ?? 'text',
            speechState: serverMessage.speech_state ?? 'none',
            speechDeliveryState: serverMessage.speech_delivery_state ?? null,
            state: serverMessage.state,
            createdAt: serverMessage.created_at,
            modelLabel: serverMessage.model_label,
            errorCode: serverMessage.error_code,
            generationNote: serverMessage.handled_as === 'incomplete' ? serverMessage.handled_reason : null,
            errorMessage: null,
            errorDetail: null,
            errorTraceId: null,
            retriable: serverMessage.state === 'stopped' && retryAllowed,
            recalledAt: serverMessage.recalled_at ?? serverMessage.retracted_at ?? null,
            recalledByActor: Boolean(serverMessage.recalled_at),
            local: false,
            ...(serverMessage.reply_to_message_id !== undefined
              ? { replyToMessageId: serverMessage.reply_to_message_id }
              : {}),
            ...(serverMessage.reply_preview !== undefined
              ? { replyPreview: serverMessage.reply_preview }
              : {}),
            ...(Array.isArray(serverMessage.attachments)
              ? { attachments: serverMessage.attachments }
              : {}),
            ...(Array.isArray(serverMessage.reactions)
              ? { reactions: serverMessage.reactions }
              : {}),
          });
        } else {
          updateActor({
            text: accumulated,
            state: finalState,
            errorMessage: null,
            errorDetail: null,
            errorTraceId: null,
            retriable: finalState === 'stopped' && retryAllowed,
            local: false,
          });
        }
        /*
         * 她这一轮提议撤回的待确认项：**立刻挂卡片**，然后补一次列表。
         *
         * 流里只给 `{proposal_id, message_id, note}`，没有 `created_at`，
         * 也不含状态（别处可能已经处理过）。所以这里的职责只有两条：
         * 1. 让卡片**当场出现**（不必等一次额外请求——等一次就等于让用户
         *    在一两秒里看不到她刚提的撤回）；
         * 2. 紧接着拉一次列表，用权威的 `created_at` 覆盖掉用回复时刻顶上的
         *    那个代理值，顺便把别处已处理的状态收进来。
         */
        if (owned()) {
          const nowMs = Date.now();
          // 代理时刻：她这条回复的落库时间（提议正是在这一轮写下来的）。
          const fallbackCreatedAt = serverMessage?.created_at ?? new Date(nowMs).toISOString();
          const incoming = proposalsFromFinal(
            data.recall_proposals,
            fallbackCreatedAt,
            streamServerNowMs,
            nowMs,
          );
          if (incoming.length > 0) {
            addRecallProposals(incoming);
            void loadRecallProposals(sessionId);
          }
        }

        setActiveTurn(null);
        void loadVoices(sessionId);
        if (userKey) updateUser({ state: 'completed', local: false });
        // 历史补齐消息编号和语音等信息，按消息身份合并。
        void loadMessages(sessionId);
      };

      const showChecking = () => {
        if (terminal || !owned()) return;
        const state = stopping ? 'stopping' : 'checking';
        patchLive({ turnId, attempt, state });
        updateActor({ attempt, checking: !stopping, state: stopping ? 'stopping' : 'pending' });
      };

      stopLiveRef.current = async () => {
        if (!owned() || terminal || stopping || liveRef.current?.stopRequested) return;
        if (!accepted || !turnId) {
          setNotice({ kind: 'info', text: '还没收到轮次编号，请稍后再停止。' });
          return;
        }
        patchLive({ stopRequested: true });
        try {
          const result = readStopReceipt(await api.stopTurn(turnId, attempt), attempt);
          if (!owned() || terminal) return;
          if (!result) {
            patchLive({ stopRequested: false });
            setNotice({ kind: 'info', text: '尚未确认停止，继续接收本轮结果。' });
            return;
          }
          if (result.turn_id !== turnId || !matchesTurn(result, turnId, attempt)) {
            setNotice({ kind: 'info', text: '停止回执与本次请求不符，尚未确认停止。' });
            patchLive({ stopRequested: false });
            return;
          }
          attempt ??= attemptOf(result);
          if (isTerminalState(result.state)) {
            // 请求停止和生成可能同时完成。只认权威状态，历史页再补齐正文。
            applyFinal(`turn.${result.state}`, result);
            interrupt();
          } else if (result.state === 'stopping') {
            stopping = true;
            setTyping(null);
            showChecking();
            // 等待实时流给出最终结果。超时只切到原尝试的只读查询。
            if (!following) stopTimer = window.setTimeout(interrupt, STOP_FALLBACK_MS);
          } else {
            patchLive({ stopRequested: false, attempt });
            setNotice({ kind: 'info', text: '尚未确认停止，继续接收本轮结果。' });
          }
        } catch (error) {
          if (!owned() || terminal) return;
          patchLive({ stopRequested: false });
          setNotice({ kind: 'error', text: stopError(error) });
        }
      };

      const handleEvent = (event: SseEvent) => {
        if (!owned() || terminal || superseded || !matchesTurn(event.data, turnId, attempt)) return;
        const incoming = attemptOf(event.data);
        if (options.retryAttempt != null && incoming !== null && incoming <= options.retryAttempt) return;
        if (!accepted && event.event !== 'turn.started' && event.event !== 'turn.checking') return;
        if (event.event === 'ping' || event.event === 'heartbeat') return;
        if (typeof event.data.turn_id === 'string') turnId ??= event.data.turn_id;
        if (!turnId) return;
        if (event.data.superseded === true) {
          superseded = true;
          interrupt();
          return;
        }
        if (incoming !== null && attempt === null) {
          attempt = incoming;
          patchLive({ attempt });
          updateActor({ attempt });
        }
        switch (event.event) {
          case 'turn.started': {
            if (accepted) break;
            accepted = true;
            const data = event.data as unknown as TurnStartedData;
            const speed = data.typing_chars_per_second;
            if (!data.replayed && typeof speed === 'number' && speed >= 0.1 && speed <= 100) {
              setTyping({ actorKey, messageId: null, charsPerSecond: speed });
            }
            if (typeof data.test_mode === 'boolean') onTestMode(data.test_mode);
            if (data.user_message && data.user_message.turn_id === turnId) {
              updateUser({
                messageId: data.user_message.message_id,
                turnId,
                attempt: attemptOf(data.user_message),
                state: data.user_message.state,
                createdAt: data.user_message.created_at,
                local: false,
                errorMessage: null,
                errorDetail: null,
                errorCode: null,
                senderName: optionalText(data.user_message.sender_name),
                senderId: optionalText(data.user_message.sender_id),
                senderAvatarUrl: optionalText(data.user_message.sender_avatar_url),
                ...(typeof data.user_message.text === 'string' && data.user_message.text
                  ? { text: data.user_message.text }
                  : {}),
                ...(data.user_message.reply_to_message_id !== undefined
                  ? { replyToMessageId: data.user_message.reply_to_message_id }
                  : {}),
                ...(data.user_message.reply_preview !== undefined
                  ? { replyPreview: data.user_message.reply_preview }
                  : {}),
                ...(Array.isArray(data.user_message.attachments)
                  ? { attachments: data.user_message.attachments }
                  : {}),
                ...(Array.isArray(data.user_message.reactions)
                  ? { reactions: data.user_message.reactions }
                  : {}),
              });
            } else if (userKey) {
              updateUser({ turnId, state: 'completed', local: false });
            }
            stopping = data.state === 'stopping';
            const state = stopping ? 'stopping' : 'streaming';
            ensureActor();
            updateActor({ turnId, attempt, state });
            patchLive({ turnId, attempt, state });
            break;
          }
          case 'delta': {
            if (stopping) break;
            if (typeof event.data.sequence === 'number') {
              if (event.data.sequence <= lastSequence) break;
              lastSequence = event.data.sequence;
            }
            const data = event.data as unknown as DeltaData;
            const chunk = typeof data.text === 'string' ? data.text : '';
            if (!chunk) break;
            accumulated += chunk;
            ensureActor();
            updateActor({ text: accumulated, state: 'streaming' });
            break;
          }
          case 'turn.checking':
          case 'turn.resumed':
            accepted = true;
            ensureActor();
            updateActor({ turnId });
            updateUser({ turnId, state: 'completed', local: false });
            showChecking();
            break;
          case 'turn.deferred':
            if (isResumeFrame(event) && event.event === 'turn.deferred') deferredInfo = event.data;
            break;
          case 'turn.completed':
          case 'turn.stopped':
          case 'turn.failed': {
            const data = event.data as unknown as TurnReceipt;
            if (data.message && (data.message.role !== 'actor'
                || !matchesTurn(data.message, turnId, attempt))) break;
            // 旧版同 ID 回放可能用 turn.failed 携带仍在生成或已停止的状态。
            if (data.state != null && !isTerminalState(data.state)) {
              showChecking();
              break;
            }
            applyFinal(data.state ? `turn.${data.state}` : event.event, data);
            break;
          }
        }
      };

      let unresolved = '结果尚未确认，请刷新消息核对。';
      const recoverViaResume = async (id: string) => {
        window.clearTimeout(stopTimer);
        following = true;
        reader = new AbortController();
        showChecking();
        const outcome = await followTurnResume({
          turnId: id,
          initialAttempt: attempt,
          fetchResume: (since, current, signal) => api.resumeTurn(id, since, current, signal),
          signal: reader.signal,
          initialText: accumulated,
          idleMs: STREAM_IDLE_MS,
          onProgress: (progress) => {
            if (!owned() || terminal) return;
            attempt = progress.attempt;
            stopping ||= progress.state === 'stopping';
            showChecking();
            if (progress.text && progress.text !== accumulated) {
              accumulated = progress.text;
              updateActor({ text: accumulated });
            }
          },
        });
        if (!owned() || terminal) return;
        if (outcome.kind === 'gave_up') {
          if (outcome.reason === 'conflict') unresolved = '无法核对这次尝试，正在读取最新消息。';
          if (outcome.reason === 'forbidden') unresolved = '当前无法访问这轮对话，请核对账号和消息。';
          return;
        }
        const { progress } = outcome;
        attempt = progress.attempt;
        deferredInfo = progress.deferred ?? deferredInfo;
        let page: ChatMessage[] = [];
        if (!progress.recall) {
          try {
            page = (await api.messages(sessionId, PAGE_SIZE)).messages;
          } catch {
            // 终帧仍可核对。暂取不到历史不能推断沉默或失败。
          }
        }
        if (!owned() || terminal) return;
        const recovered = buildRecoveredFinal(id, progress, page);
        applyFinal(recovered.eventName, recovered.data);
      };

      try {
        try {
          // 历史页没有提供重试资格时，点击重试才查原尝试，避免对每条历史都做请求。
          if (kind === 'retry' && turnId && options.checkRetryState) {
            const id = turnId;
            patchLive({ state: 'checking' });
            const outcome = await followTurnResume({
              turnId: id, initialAttempt: options.retryAttempt, initialText: '',
              fetchResume: (since, current, signal) => api.resumeTurn(id, since, current, signal),
              signal: reader.signal, idleMs: STREAM_IDLE_MS, maxConsecutiveErrors: 1, deadlineMs: 0,
            });
            if (!owned()) return;
            if (outcome.kind !== 'finished' || outcome.progress.state !== options.checkRetryState
                || outcome.progress.retriable === false) {
              setNotice({ kind: 'info', text: outcome.kind === 'finished'
                ? '这次尝试已不能重试。' : '未能核对本轮状态，未发起重试。' });
              await loadMessages(sessionId);
              return;
            }
            patchLive({ state: 'connecting' });
          }
          const response = kind === 'send'
            ? await api.sendTurn(sessionId, clientTurnId ?? '', options.text ?? '', reader.signal, options.sendOptions)
            : await api.retryTurn(turnId ?? '', reader.signal, options.retryAttempt);
          streamServerNowMs = serverNowMsFromResponse(response);
          await consumeSse(response, handleEvent, { signal: reader.signal, idleMs: STREAM_IDLE_MS, strictFrames: true });
        } catch (error) {
          if (!owned() || terminal) return;
          if (rejected(error)) {
            const explained = explainError(error);
            if (kind === 'send') {
              updateUser({
                state: 'failed', errorCode: explained.code, errorMessage: explained.reason,
                errorDetail: explained.hint || null, errorTraceId: explained.traceId,
                retriable: explained.retriable && error.status !== 409,
              });
            }
            setNotice({ kind: 'error', text: kind === 'retry' ? '重试请求被拒绝。' : `发送被拒绝：${explained.reason}` });
            if (kind === 'retry') await loadMessages(sessionId);
            return;
          }
        }
        if (terminal || !owned()) return;
        if (turnId && accepted && !superseded) {
          try {
            await recoverViaResume(turnId);
          } catch (error) {
            if (error instanceof StreamAbortError && !owned()) return;
          }
        }
        if (terminal || !owned()) return;
        if (superseded) removeActor();
        else if (accepted) showChecking();
        else if (kind === 'send') updateUser({ checking: true, retriable: false });
        setNotice({ kind: 'info', text: superseded
          ? '本次尝试已被替换，正在读取最新消息。'
          : unresolved, awaitingInput: !accepted && kind === 'send' && clientTurnId ? clientTurnId : undefined });
        await loadMessages(sessionId);
      } finally {
        window.clearTimeout(stopTimer);
        controller.signal.removeEventListener('abort', interrupt);
        if (owned()) {
          abortRef.current = null;
          stopLiveRef.current = null;
          commitLive(null);
          reloadSessions();
        }
      }
    },
    [addRecallProposals, commitLive, loadMessages, loadRecallProposals, onTestMode, reloadSessions],
  );

  /* ------------------------------------------------------------ 用户动作 */
  const send = useCallback(
    (rawText: string, options?: SendTurnOptions, onDelivery?: (state: PlatformSendState) => void) => {
      const text = rawText.trim();
      const sessionId = currentIdRef.current;
      const evidenceIds = options?.attachmentEvidenceIds?.filter(Boolean) ?? [];
      const stickerId = options?.stickerId?.trim() || null;
      const replyToMessageId = options?.replyToMessageId?.trim() || null;
      const hasPayload = Boolean(text) || evidenceIds.length > 0 || Boolean(stickerId);
      if (!hasPayload || !sessionId || liveRef.current || (mode && sessionId !== routeSessionId)) return onDelivery?.('failed');
      const review = mode === 'agent' && text && !options?.voiceCall && options?.videoObservationId;
      const normalizedOptions: SendTurnOptions | undefined =
        replyToMessageId || evidenceIds.length > 0 || stickerId || options?.voiceCall || review
          ? {
              ...(review ? { videoObservationId: review } : {}),
              ...(options?.voiceCall ? { voiceCall: true } : {}),
              ...(replyToMessageId ? { replyToMessageId } : {}),
              ...(evidenceIds.length > 0 ? { attachmentEvidenceIds: evidenceIds } : {}),
              ...(stickerId ? { stickerId } : {}),
            }
          : undefined;
      if (mode === 'platform') {
        if (sending.current) return onDelivery?.('failed');
        sending.current = true;
        setPlatformSending(true);
        void api.sendPlatformMessage(sessionId, newClientTurnId(), text, normalizedOptions)
          .then((result) => {
            if (currentIdRef.current !== sessionId) return result.state;
            if (result.state !== 'sent') {
              setNotice({ kind: 'error', text: result.detail ||
                (result.state === 'uncertain' ? '平台未确认发送，未自动重发' : '未能发送') });
            }
            void loadMessages(sessionId);
            void loadSessions().catch(() => undefined);
            return result.state;
          })
          .catch((error): PlatformSendState => {
            const state = error instanceof ApiError && error.status >= 400 && error.status < 500
              && error.status !== 408 ? 'failed' : 'uncertain';
            if (currentIdRef.current !== sessionId) return state;
            const explained = explainError(error);
            setNotice({ kind: 'error', text: explained.code
              ? explained.reason : '未收到发送结果，未自动重发' });
            void loadMessages(sessionId);
            return state;
          })
          .then(onDelivery)
          .finally(() => {
            sending.current = false;
            setPlatformSending(false);
          });
        return;
      }
      const clientTurnId = newClientTurnId();
      const userKey = `local-user-${clientTurnId}`;
      const actorKey = `local-actor-${clientTurnId}`;
      const quotedTarget = replyToMessageId
        ? messagesRef.current.find((item) => item.messageId === replyToMessageId) ?? null
        : null;
      const optimisticReplyPreview: ReplyPreview | null = quotedTarget
        ? {
            message_id: quotedTarget.messageId ?? replyToMessageId!,
            sender_name: quotedTarget.senderName,
            role: quotedTarget.system ? 'system' : quotedTarget.role,
            excerpt: quotedTarget.recalledAt
              ? '原消息已撤回'
              : summarizeMessagePreview(quotedTarget) || '…',
            recalled: Boolean(quotedTarget.recalledAt),
          }
        : null;
      const optimisticAttachments: MessageAttachment[] = [
        ...evidenceIds.map((evidenceId) => ({
          kind: 'image' as const,
          evidence_id: evidenceId,
          preview_url: api.mediaPreviewUrl(sessionId, evidenceId),
        })),
        ...(stickerId
          ? [
              {
                kind: 'sticker' as const,
                sticker_id: stickerId,
                label: '表情包',
              },
            ]
          : []),
      ];
      setMessages((prev) => [
        ...prev,
        {
          key: userKey,
          messageId: null,
          turnId: null,
          clientTurnId,
          role: 'user',
          system: false,
          text: text || (stickerId ? '[表情包]' : ''),
          state: 'pending',
          createdAt: new Date().toISOString(),
          modelLabel: null,
          errorCode: null,
          errorMessage: null,
          errorDetail: null,
          errorTraceId: null,
          retriable: false,
          local: true,
          attempt: null,
          silenceReason: null,
          senderName: null,
          senderId: null,
          recalledAt: null,
          recalledByActor: false,
          sequence: null,
          replyToMessageId,
          replyPreview: optimisticReplyPreview,
          attachments: optimisticAttachments,
          reactions: [],
          sendOptions: normalizedOptions,
        },
      ]);
      void pump({
        kind: 'send',
        sessionId,
        clientTurnId,
        text,
        turnId: null,
        actorKey,
        userKey,
        sendOptions: normalizedOptions,
      });
    },
    [mode, routeSessionId, loadMessages, loadSessions, pump],
  );

  const resend = useCallback(
    (message: UiMessage) => {
      const sessionId = currentIdRef.current;
      if (!sessionId || !message.clientTurnId || liveRef.current || !message.retriable
          || !message.local || message.turnId || !messagesRef.current.includes(message)) return;
      setMessages((prev) =>
        prev.map((item) =>
          item.key === message.key
            ? {
                ...item,
                state: 'pending',
                errorCode: null,
                errorMessage: null,
                errorDetail: null,
                errorTraceId: null,
                retriable: false,
              }
            : item,
        ),
      );
      void pump({
        kind: 'send',
        sessionId,
        clientTurnId: message.clientTurnId,
        text: message.text,
        turnId: null,
        actorKey: `local-actor-${message.clientTurnId}`,
        userKey: message.key,
        sendOptions: message.sendOptions,
      });
    },
    [pump],
  );

  const toggleReaction = useCallback(async (messageId: string, emoji: string) => {
    const sessionId = currentIdRef.current;
    const cleanEmoji = emoji.trim();
    if (!sessionId || !messageId || !cleanEmoji) return;
    const target = messagesRef.current.find((item) => item.messageId === messageId);
    const previousReactions = target?.reactions;
    setMessages((prev) =>
      prev.map((item) =>
        item.messageId === messageId
          ? { ...item, reactions: applyOptimisticReaction(item.reactions, cleanEmoji) }
          : item,
      ),
    );
    try {
      const result = await api.toggleMessageReaction(sessionId, messageId, cleanEmoji);
      if (currentIdRef.current !== sessionId) return;
      setMessages((prev) =>
        prev.map((item) =>
          item.messageId === messageId ? { ...item, reactions: result.reactions } : item,
        ),
      );
    } catch (error) {
      if (currentIdRef.current === sessionId) {
        setMessages((prev) =>
          prev.map((item) =>
            item.messageId === messageId ? { ...item, reactions: previousReactions ?? [] } : item,
          ),
        );
      }
      const explained = explainError(error);
      setNotice({ kind: 'error', text: `回应失败：${explained.reason}` });
    }
  }, []);

  const retry = useCallback(
    (turnId: string, requestedAttempt?: number | null) => {
      const sessionId = currentIdRef.current;
      if (!sessionId || !turnId || liveRef.current || activeTurnRef.current) return;
      const existing = [...messagesRef.current].reverse().find(
        (message) => message.role === 'actor' && !message.system && message.turnId === turnId,
      );
      if (!existing?.retriable || existing.recalledAt
          || (requestedAttempt !== undefined && existing.attempt !== requestedAttempt)) return;
      const user = messagesRef.current.find(message => message.turnId === turnId && message.role === 'user');
      if (user?.recalledAt) return;
      // 服务端接受重试之前保留上一次的文本和状态。新尝试有单独的消息。
      setMessages(prev => prev.map(message => message.turnId === turnId
        ? { ...message, retriable: false } : message));
      void pump({
        kind: 'retry', sessionId, clientTurnId: null, text: null, turnId,
        retryAttempt: existing.attempt,
        checkRetryState: existing.retryNeedsCheck ? existing.state : undefined,
        actorKey: `retry-actor-${newClientTurnId()}`,
        userKey: user?.key ?? null,
      });
    },
    [pump],
  );

  const stop = useCallback(async () => {
    if (liveRef.current) return stopLiveRef.current?.();
    const current = activeTurnRef.current;
    const sessionId = currentIdRef.current;
    if (!current || !sessionId || current.state === 'stopping') return;
    const revision = historyRevision.current;
    const owned = () => currentIdRef.current === sessionId && revision === historyRevision.current
      && !liveRef.current && activeTurnRef.current?.turn_id === current.turn_id
      && activeTurnRef.current.attempt === current.attempt;
    try {
      const attempt = attemptOf(current);
      const result = readStopReceipt(await api.stopTurn(current.turn_id, attempt), attempt);
      if (!owned()) return;
      if (!result) {
        setNotice({ kind: 'info', text: '尚未确认停止，正在读取最新消息。' });
      } else if (result.turn_id !== current.turn_id || !matchesTurn(result, current.turn_id, attempt)) {
        setNotice({ kind: 'info', text: '停止回执与本次请求不符，尚未确认停止。' });
      } else if (result.state === 'stopping') {
        setActiveTurn({ ...current, state: 'stopping' });
        return;
      } else if (isTerminalState(result.state)) {
        setActiveTurn(null);
      } else {
        setNotice({ kind: 'info', text: '尚未确认停止，正在读取最新消息。' });
      }
      await loadMessages(sessionId);
    } catch (error) {
      if (!owned()) return;
      setNotice({ kind: 'error', text: stopError(error) });
      await loadMessages(sessionId);
    }
  }, [loadMessages]);

  const createSession = useCallback(() => {
    if (mode === 'platform' || liveRef.current) return;
    void api
      .createSession()
      .then((created) => {
        sessionsRevisionRef.current += 1;
        setSessions((prev) => [created, ...prev.filter((item) => item.session_id !== created.session_id)]);
        navigate(routePath({ name: routeName, sessionId: created.session_id }));
      })
      .catch((error: unknown) => {
        const explained = explainError(error);
        setNotice({ kind: 'error', text: `新建会话失败：${explained.reason}` });
      });
  }, [mode, routeName]);

  const renameSession = useCallback(async (sessionId: string, title: string) => {
    try {
      const updated = await api.renameSession(sessionId, title.trim());
      sessionsRevisionRef.current += 1;
      setSessions((prev) =>
        prev.map((session) => (session.session_id === sessionId ? updated : session)),
      );
      reloadSessions();
      return true;
    } catch (error) {
      const explained = explainError(error);
      setNotice({ kind: 'error', text: `改名失败：${explained.reason}` });
      return false;
    }
  }, [reloadSessions]);

  const refreshOrder = useCallback(async () => {
    try {
      await loadSessions();
    } catch (error) {
      const explained = explainError(error);
      setNotice({ kind: 'error', text: `顺序已保存，会话列表刷新失败：${explained.reason}` });
    }
  }, [loadSessions]);

  const pinSession = useCallback(async (sessionId: string, pinned: boolean) => {
    try {
      const updated = await api.pinSession(sessionId, pinned);
      sessionsRevisionRef.current += 1;
      setSessions((prev) =>
        prev.map((session) => (session.session_id === sessionId ? updated : session)),
      );
    } catch (error) {
      const explained = explainError(error);
      // 失败要说清"没置顶成功"，不能静默——用户会以为点上了，
      // 下次刷新发现顺序没变，只会以为界面在乱跳。
      setNotice({ kind: 'error', text: `${pinned ? '置顶' : '取消置顶'}失败：${explained.reason}` });
      return;
    }
    await refreshOrder();
  }, [refreshOrder]);

  const moveSession = useCallback(async (sessionId: string, anchorId: string, before: boolean) => {
    try {
      await api.moveSession(sessionId, anchorId, before);
      sessionsRevisionRef.current += 1;
    } catch (error) {
      const explained = explainError(error);
      setNotice({ kind: 'error', text: `调整顺序失败：${explained.reason}` });
      return;
    }
    await refreshOrder();
  }, [refreshOrder]);

  const archiveSession = useCallback(
    async (sessionId: string) => {
      try {
        await api.archiveSession(sessionId);
        sessionsRevisionRef.current += 1;
        setUnreadBySession((prev) => {
          if (!(sessionId in prev)) return prev;
          const next = { ...prev };
          delete next[sessionId];
          return next;
        });
        const closed = currentIdRef.current === sessionId && mode === 'platform';
        if (closed) {
          // 归档已确认，重新取列表期间也不能向旧目标发送。
          currentIdRef.current = null;
          setCurrentId(null);
          setMessages([]);
        }
        setSessions((prev) => prev.filter((session) => session.session_id !== sessionId));
        const refreshed = await loadSessions().catch(() => null);
        if (currentIdRef.current === sessionId || (closed && currentIdRef.current === null)) {
          const remaining =
            refreshed?.filter((item) => item.session_id !== sessionId && !item.archived) ??
            sessionsRef.current.filter((item) => item.session_id !== sessionId && !item.archived);
          const next = remaining.find((item) => !mode || sessionMode(item) === mode);
          if (next || closed) {
            navigate(routePath({ name: routeName, sessionId: next?.session_id ?? null }), { replace: true });
          }
        }
      } catch (error) {
        const explained = explainError(error);
        setNotice({ kind: 'error', text: `归档失败：${explained.reason}` });
      }
    },
    [loadSessions, mode, routeName],
  );

  const unarchiveSession = useCallback(
    async (sessionId: string) => {
      try {
        const updated = await api.unarchiveSession(sessionId);
        sessionsRevisionRef.current += 1;
        if (updated && updated.session_id) {
          setSessions((prev) => {
            const exists = prev.some((session) => session.session_id === updated.session_id);
            return exists
              ? prev.map((session) => (session.session_id === updated.session_id ? updated : session))
              : [updated, ...prev];
          });
        }
        await loadSessions().catch(() => undefined);
      } catch (error) {
        const explained = explainError(error);
        setNotice({ kind: 'error', text: `取消归档失败：${explained.reason}` });
      }
    },
    [loadSessions],
  );

  const selectSession = useCallback(
    (sessionId: string) => {
      const row = sessionsRef.current.find(item => item.session_id === sessionId);
      const group = mode === 'platform' && row?.group_id && (row.group_source_count ?? 0) > 1 ? row.group_id : null;
      if (sessionId === currentIdRef.current && (groupId ?? null) === group) return;
      navigate(routePath({ name: routeName, sessionId }) + (group ? '?group=' + encodeURIComponent(group) : ''));
    },
    [routeName, mode, groupId],
  );

  const reloadRecallProposals = useCallback(() => {
    const sessionId = currentIdRef.current;
    if (sessionId) void loadRecallProposals(sessionId);
  }, [loadRecallProposals]);

  /**
   * 点「撤回」：先看时间窗，再真的执行。
   *
   * 为什么**前端也要判一次**（后端本来就会判）：让用户点一个注定失败的按钮，
   * 比一开始就写"来不及"更糟。这里的判据与卡片显示用的是同一个纯函数
   * （`recallExpired`），不会出现"按钮能点但点了必失败"的错位。
   *
   * 请求在飞时状态是 `pending`：按钮禁用，防止双击变成两次不可逆请求。
   */
  const confirmRecall = useCallback(
    (proposal: RecallProposalView) => {
      const sessionId = currentIdRef.current;
      if (!sessionId) return;
      if (proposal.status === 'pending') return;
      // 窗口外直接收敛到 expired，**不发请求**。
      if (recallExpired(proposal, Date.now())) {
        patchRecallProposal(proposal.proposalId, { status: 'expired' });
        return;
      }
      patchRecallProposal(proposal.proposalId, { status: 'pending', failureNote: null });
      void api
        .confirmRecall(sessionId, proposal.proposalId)
        .then((result) => {
          if (currentIdRef.current !== sessionId) return;
          if (result.state === 'recalled') {
            patchRecallProposal(proposal.proposalId, { status: 'confirmed', failureNote: null });
            /*
             * 被撤那条在气泡上要能看出来。
             *
             * **不改 `state`**：撤回不是"生成失败/被停止"，把它改成 stopped
             * 会让界面显示「已停止，未生成内容」——而那条内容是真实生成过的，
             * 只是现在平台上看不到了。单独一个 `recalledAt` 才不会篡改事实。
             */
            const targetId = result.message_id || proposal.messageId;
            const recalledAt = result.recalled_at ?? new Date().toISOString();
            setMessages((prev) =>
              prev.map((message) =>
                message.messageId === targetId
                  ? { ...message, recalledAt, recalledByActor: true }
                  : message,
              ),
            );
            return;
          }
          // 其余四种状态各说各的：expired 是"来不及"，unsupported 是"这个渠道
          // 不支持"，uncertain 是"没拿到回执，不敢说成功"。
          if (result.state === 'expired') {
            patchRecallProposal(proposal.proposalId, {
              status: 'expired',
              failureNote: result.note || null,
            });
            return;
          }
          patchRecallProposal(proposal.proposalId, {
            status: 'failed',
            failureNote: result.note || null,
          });
        })
        .catch((error: unknown) => {
          if (currentIdRef.current !== sessionId) return;
          const explained = explainError(error);
          if (explained.code === 'not_found') {
            // 提议已经不在了（别处处理过 / 被清理）：卡片留着但不可点。
            patchRecallProposal(proposal.proposalId, { status: 'gone' });
            return;
          }
          if (explained.code === 'conflict') {
            // 409 = 已经处理过（并发双击、另一个标签页先点了）。
            patchRecallProposal(proposal.proposalId, {
              status: 'gone',
              failureNote: '这条已经处理过了',
            });
            return;
          }
          patchRecallProposal(proposal.proposalId, {
            status: 'failed',
            failureNote: explained.reason,
          });
        });
    },
    [patchRecallProposal],
  );

  const declineRecall = useCallback(
    (proposal: RecallProposalView) => {
      const sessionId = currentIdRef.current;
      if (!sessionId) return;
      if (proposal.status === 'pending') return;
      patchRecallProposal(proposal.proposalId, { status: 'pending', failureNote: null });
      void api
        .declineRecall(sessionId, proposal.proposalId)
        .then(() => {
          if (currentIdRef.current !== sessionId) return;
          patchRecallProposal(proposal.proposalId, { status: 'declined', failureNote: null });
        })
        .catch((error: unknown) => {
          if (currentIdRef.current !== sessionId) return;
          const explained = explainError(error);
          // 拒绝失败时退回"待确认"：不能因为一次网络抖动就把她的提议吞掉。
          patchRecallProposal(proposal.proposalId, {
            status: explained.code === 'not_found' ? 'gone' : 'proposed',
            failureNote: explained.code === 'not_found' ? '这条已经处理过了' : null,
          });
        });
    },
    [patchRecallProposal],
  );

  const dismissNotice = useCallback(() => setNotice(null), []);

  return {
    sessions,
    currentId,
    messages,
    typing,
    activeTurn,
    live,
    notice: notice?.awaitingInput && messages.some(message =>
      !message.local && message.role === 'user' && message.clientTurnId === notice.awaitingInput,
    ) ? null : notice,
    bootstrapping,
    loadingMessages,
    loadingOlder,
    hasMoreHistory,
    loadOlder,
    loadError,
    send,
    platformSending,
    resend,
    retry,
    stop,
    toggleReaction,
    reloadMessages,
    reloadSessions,
    createSession,
    renameSession,
    pinSession,
    moveSession,
    archiveSession,
    unarchiveSession,
    markSessionRead,
    unreadBySession,
    lastPreviewBySession,
    selectSession,
    dismissNotice,
    recallProposals,
    recallProposalsUnavailable,
    reloadRecallProposals,
    voices,
    voicesUnavailable,
    noteVoicePlayed,
    refreshVoiceUrl,
    confirmRecall,
    declineRecall,
  };
}
