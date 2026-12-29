import { Fragment, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { copyPlainText } from '../clipboard';
import { formatClock, formatDateTime, formatModelLabel } from '../format';
import { retryLabel } from '../errors';
import { usePersonaName } from '../personaName';
import type { RecallProposalView } from '../recall';
import type { LiveTurn, TypingTarget, UiMessage } from '../useChat';
import { useTypingText } from './chat/useTypingText';
import type { MessageAttachment, TurnView } from '../types';
import { ChatContextMenu, type ChatContextMenuProps, type ContextMenuItem } from './chat/ChatContextMenu';
import { QuoteBlock, parseQuotedMessageText, type QuoteReference } from './chat/QuoteBlock';
import { AlertIcon, CheckIcon, PinIcon, RefreshIcon, StopIcon } from './Icons';
import { PROMPT_DRAWER_ID, PROMPT_ENTRY_LABEL } from './PromptDrawer';
import { PlatformAvatar } from './PlatformAvatar';
import { RecallCard, RecallUnavailableCard } from './RecallCard';
import { VoicePlayer, type VoiceMessageView } from './VoicePlayer';
import { bubbleText } from '../displayText';
import { fetchOperatorSpeechText } from '../voiceMessages';
import './message-list-im.css';

export function OperatorSpeechText({ messageId }: { messageId: string }) {
  const [text, setText] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);

  return (
    <div className="voice-message__operator">
      <button
        type="button"
        className="voice-message__transcript"
        disabled={loading}
        aria-expanded={text !== null}
        onClick={async () => {
          if (text !== null) {
            setText(null);
            return;
          }
          setLoading(true);
          setFailed(false);
          const transcript = await fetchOperatorSpeechText(messageId);
          setText(transcript);
          setFailed(transcript === null);
          setLoading(false);
        }}
      >
        {text !== null ? '隐藏正文' : loading ? '读取中…' : '后台查看正文'}
      </button>
      {text !== null ? (
        <p className="voice-message__text" data-testid="voice-operator-text">{text}</p>
      ) : failed ? (
        <p className="voice-message__error" role="alert">正文读取失败。</p>
      ) : null}
    </div>
  );
}

/**
 * 会话类型决定「谁在说话」怎么读。
 *
 * - `web`：浏览器前面这位问她，`role=user` 是"我发的"，靠右、不署名；
 * - `group`：同一个群窗口里所有人都在，`role=user` 是群里某个人，必须署名；
 * - `private`：对面那位，署名可以省（标题栏已经写着是谁），但没有名字时
 *   不能假装知道。
 */
export type DialogueVariant = 'web' | 'group' | 'private';

export interface SpeakerLabel {
  name: string;
  /** 号码单独一行小字显示；没有就不渲染这一行，绝不拼成 `@号码 名字`。 */
  id: string | null;
}

export interface DialogueRow {
  message: UiMessage;
  /** 从当前会话视角靠右的气泡。发言人、头像与操作权限始终按 message.role 判断。 */
  own: boolean;
  /** 渠道会话中需要标明发言人的来信。 */
  inbound: boolean;
  speaker: SpeakerLabel | null;
  /** 同一个人连续多条只署一次；换人必须重新署名。 */
  showSpeaker: boolean;
  /** 同一段连续相同原因只在最后一条给一句说明。 */
  silence: { text: string; run: number } | null;
}

export interface MessageListProps {
  typing?: TypingTarget | null;
  onTypingProgress?: () => void;
  onTypingChange?: (busy: boolean) => void;
  receiveOnly?: boolean;
  messages: UiMessage[];
  activeTurn: TurnView | null;
  live: LiveTurn | null;
  loading: boolean;
  /** 正在往上取更早的一页。 */
  loadingOlder?: boolean;
  /** 还有更早的历史（决定顶部那行是"读取更早"还是"已经到头"）。 */
  hasMoreHistory?: boolean;
  onLoadOlder?: () => void;
  onRetry: (turnId: string, attempt?: number | null) => void;
  onResend: (message: UiMessage) => void;
  onStop: () => void;
  onOpenSettings: () => void;
  variant?: DialogueVariant;
  actorAvatarUrl?: string | null;
  /**
   * 「她这次看到了什么」入口是否可见：只有 owner 能看（后端对其他人 404）。
   * 默认关，既有页面与测试不受影响。
   */
  promptEnabled?: boolean;
  canViewVoiceTranscript?: boolean;
  /** 当前抽屉打开的那条消息（按 `key` 比，再点同一条 = 收起）。 */
  promptOpenKey?: string | null;
  /** 从记忆星图定位跳转而来时高亮目标消息。 */
  highlightMessageId?: string | null;
  /** 点击入口。第二个参数是入口元素本身，关闭抽屉后要把焦点还给它。 */
  onOpenPrompt?: (message: UiMessage, trigger: HTMLElement) => void;
  onPinMessage?: (messageId: string) => Promise<unknown>;
  /**
   * 她提议撤回、还没处理完的（按 `message_id` 挂到对应消息下面）。
   *
   * 默认空数组：其它调用方（测试、别的页面）不受影响。
   */
  recallProposals?: RecallProposalView[];
  /** 撤回提议列表读不到：只在卡片区降级，聊天照常。 */
  recallUnavailable?: boolean;
  onReloadRecall?: () => void;
  onConfirmRecall?: (proposal: RecallProposalView) => void;
  onDeclineRecall?: (proposal: RecallProposalView) => void;
  /** 注入时钟（单测用固定时间；运行时是 `Date.now`）。 */
  recallClock?: () => number;
  /**
   * 语音消息（SP03）：`message_id → 可播放的语音`。
   *
   * 默认空 Map：没有语音的会话、以及既有测试，行为完全不变。语音信息来自
   * 独立端点 `GET /v1/sessions/{id}/voice-messages`——**不塞进消息契约**，
   * 那样 `types.ts`（SP00 独占）就必须为"有没有音频"改一次。
   */
  voices?: Map<string, VoiceMessageView>;
  /** 上报一次播放（后端按 `(message_id, subject)` 累加）。 */
  onVoicePlayed?: (messageId: string, info: { positionMs?: number; completed?: boolean }) => void;
  /** 签名 URL 过期后重取地址。不传则过期时直接报错。 */
  onRefreshVoiceUrl?: (messageId: string) => Promise<string | null>;
  /** 消息密度：舒适（默认）或紧凑。 */
  density?: 'comfortable' | 'compact';
  /** 点击「引用回复」时回调。 */
  onInspectMessage?: (id: string) => void;
  onShareMessage?: (message: UiMessage) => void;
  renderInvitation?: (message: UiMessage) => React.ReactNode;
  renderSource?: (message: UiMessage) => React.ReactNode;
  onReplyMessage?: (quote: QuoteReference) => void;
  /** 点击气泡内引用块跳转原消息。 */
  onJumpToMessage?: (messageId: string) => void;
  /** 点击可预览图片时打开灯箱（预留给图片消息/缩略图预览）。 */
  onPreviewImage?: (src: string, alt?: string) => void;
  /** 是否处于多选模式。 */
  selectionMode?: boolean;
  /** 当前已选中的消息 key 集合。 */
  selectedMessageKeys?: ReadonlySet<string>;
  /** 从单条消息菜单进入多选模式并勾选该条。 */
  onEnterSelectionMode?: (initialKey: string) => void;
  /** 多选模式下切换某条消息的选中态。 */
  onToggleSelectMessage?: (key: string) => void;
  /** 点击或快捷切换某条消息的 emoji 回应（Phase 2）。 */
  onToggleReaction?: (messageId: string, emoji: string) => void;
}

export const QUICK_REACTION_EMOJIS = ['👍', '❤️', '😂', '😮', '🙏'] as const;

const TIME_DIVIDER_GAP_MS = 5 * 60 * 1000;
const RECALL_STATUS: Record<string, string> = {
  partial: '已撤回部分消息', uncertain: '撤回结果未确认',
  expired: '平台拒绝撤回，可能已超时或缺少权限', unsupported: '平台不支持撤回',
  not_found: '撤回时平台未找到消息',
};

/**
 * 判断两条消息之间是否需要插入居中时间分割线：
 * - 第一条消息（`prevCreatedAt` 为空）：显示日期/时间头；
 * - 跨本地自然日：始终插入；
 * - 同日间隔 ≥ 5 分钟：插入。
 */
export function shouldShowTimeDivider(
  prevCreatedAt: string | null | undefined,
  currCreatedAt: string | null | undefined,
): boolean {
  if (!currCreatedAt) return false;
  const curr = new Date(currCreatedAt);
  if (Number.isNaN(curr.getTime())) return false;
  if (!prevCreatedAt) return true;
  const prev = new Date(prevCreatedAt);
  if (Number.isNaN(prev.getTime())) return true;
  const differentDay =
    prev.getFullYear() !== curr.getFullYear() ||
    prev.getMonth() !== curr.getMonth() ||
    prev.getDate() !== curr.getDate();
  if (differentDay) return true;
  return Math.abs(curr.getTime() - prev.getTime()) >= TIME_DIVIDER_GAP_MS;
}

/** 格式化消息时间分割线文案（今天 HH:mm / 昨天 HH:mm / MM-DD HH:mm）。 */
export function formatDividerTime(
  iso: string | null | undefined,
  now: Date = new Date(),
): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad2 = (value: number) => String(value).padStart(2, '0');
  const hhmm = `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  const isSameDay = (a: Date, b: Date) =>
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate();
  if (isSameDay(date, now)) {
    return `今天 ${hhmm}`;
  }
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (isSameDay(date, yesterday)) {
    return `昨天 ${hhmm}`;
  }
  const mmdd = `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  if (date.getFullYear() !== now.getFullYear()) {
    return `${date.getFullYear()}-${mmdd} ${hhmm}`;
  }
  return `${mmdd} ${hhmm}`;
}

/**
 * 被撤那条的摘要：卡片上要让人确认"撤的是哪一句"。
 *
 * 取不到正文时返回 `null`（卡片会换成"不在这一屏里"的说明）——**绝不**用
 * "（无内容）"之类的占位符冒充正文，那会让人以为要撤的是一条空消息。
 */
export function recallExcerpt(messages: UiMessage[], messageId: string): string | null {
  const target = messages.find((message) => message.messageId === messageId);
  const text = (target?.text ?? '').trim();
  if (!text) return null;
  // 摘要只取首段前 80 字：卡片是"确认一下"的提示，不是全文阅读器。
  const firstLine = text.split('\n')[0] ?? text;
  const compact = firstLine.replace(/\s+/g, ' ');
  return compact.length > 80 ? `${compact.slice(0, 80)}…` : compact;
}

const SETTINGS_CODES = new Set([
  'secret_missing',
  'config_invalid',
  'provider_unavailable',
  'provider_timeout',
  'provider_error',
]);

function cleanText(value: string | null | undefined): string | null {
  const text = (value ?? '').trim();
  return text || null;
}

/**
 * 一条消息该挂谁的署名。
 *
 * 她自己的话（`role=actor`）不署名：她不是"群里某个人"，气泡和头像已经把她
 * 和成员分开了；每句都挂一遍名字，反而把群成员的名字淹掉。
 * 网页会话里 `role=user` 是浏览器前面这位，也不需要署名。
 */
export function speakerLabel(
  message: UiMessage,
  variant: DialogueVariant,
): SpeakerLabel | null {
  if (message.role !== 'user' || variant === 'web') return null;
  const name = cleanText(message.senderName);
  const id = cleanText(message.senderId);
  if (name) return { name, id };
  // 没有群名片就只报号码，绝不编名字；同一个号码也不再重复第二行。
  if (id) return { name: `成员 ${id}`, id: null };
  return null;
}

/** 同一条原因可能带多余空白/换行，比较前先折平，否则"同一段"会被拆开。 */
export function normalizeSilenceReason(value: string | null | undefined): string | null {
  const text = cleanText(value);
  return text ? text.replace(/\s+/g, ' ') : null;
}

function rightSideRole(variant: DialogueVariant): UiMessage['role'] {
  return variant === 'web' ? 'user' : 'actor';
}

/**
 * 把消息列表编组成渲染行。
 *
 * 发言人：连续同一人只署一次（读起来像一段对话），换人一定重新署名——
 * 宁可多署一次，也不能把两个不同的人读成同一个人。
 *
 * 沉默原因：同一段连续相同的理由只在段末说一次，并标出条数。每条都刷一遍
 * 「她没回：…」时，用户读到的是噪音，反而分不清她"没看见"还是"不想理"。
 */
export function buildDialogueRows(
  messages: UiMessage[],
  variant: DialogueVariant,
): DialogueRow[] {
  const rows: DialogueRow[] = [];
  let previousSpeaker: string | null = null;

  for (const message of messages) {
    if (message.system) {
      rows.push({
        message,
        own: false,
        inbound: false,
        speaker: null,
        showSpeaker: false,
        silence: null,
      });
      previousSpeaker = null;
      continue;
    }
    const own = message.role === rightSideRole(variant);
    const speaker = speakerLabel(message, variant);
    const speakerKey = speaker ? `${speaker.name}|${speaker.id ?? ''}|${message.senderAvatarUrl ?? ''}` : null;
    const showSpeaker = speaker !== null && speakerKey !== previousSpeaker;
    rows.push({ message, own, inbound: speaker !== null, speaker, showSpeaker, silence: null });
    previousSpeaker = speakerKey;
  }

  let index = 0;
  while (index < rows.length) {
    const reason = normalizeSilenceReason(rows[index]?.message.silenceReason);
    if (!reason) {
      index += 1;
      continue;
    }
    let end = index + 1;
    while (
      end < rows.length &&
      normalizeSilenceReason(rows[end]?.message.silenceReason) === reason
    ) {
      end += 1;
    }
    const last = rows[end - 1];
    if (last) last.silence = { text: reason, run: end - index };
    index = end;
  }

  return rows;
}

/** 稳定的小色号：同一个人永远同一个色，不同人尽量分开。 */
export function avatarTone(key: string | null | undefined): number {
  let sum = 0;
  for (const char of key ?? '') {
    sum = (sum + (char.codePointAt(0) ?? 0)) % 9973;
  }
  return sum % 4;
}

export function avatarInitial(name: string | null | undefined): string {
  const text = cleanText(name);
  if (!text) return '·';
  const first = Array.from(text)[0] ?? '·';
  return first.toUpperCase();
}

export function statusText(
  message: UiMessage,
  liveTurnId: string | null,
  variant: DialogueVariant = 'web',
): string {
  if (message.checking) return '正在核对…';
  if (message.role === 'user') {
    switch (message.state) {
      case 'pending':
        return '发送中…';
      case 'failed':
        return '发送失败';
      case 'stopped':
        return '已停止';
      default:
        // 「已送达」是网页发出的消息才有的概念。群里的消息由 QQ 抵达，
        // 一条条标"已送达"只会把真正需要看的状态（失败/停止）淹掉。
        return variant === 'web' ? '已送达' : '';
    }
  }
  const live = liveTurnId !== null && message.turnId === liveTurnId;
  switch (message.state) {
    case 'pending':
      return live ? '正在连接…' : '生成中…';
    case 'streaming':
      return '正在回应…';
    case 'stopping':
      return '正在停止…';
    case 'completed':
      return '已完成';
    case 'stopped':
      return '已停止';
    case 'failed':
      return '失败';
    default:
      return '';
  }
}

function ErrorCard({ message, onRetry, onResend, onOpenSettings }: {
  message: UiMessage;
  onRetry: (turnId: string, attempt?: number | null) => void;
  onResend: (message: UiMessage) => void;
  onOpenSettings: () => void;
}) {
  const isUser = message.role === 'user';
  const canRetry = !isUser && message.turnId !== null && message.retriable;
  const detail = !isUser && message.turnId && !message.retriable
    ? '本轮不能重试，请先核对执行结果。' : message.errorDetail;
  const canResend = isUser && message.retriable && message.local && message.clientTurnId !== null;
  return (
    <div className="message-error" role="alert">
      <div className="message-error__head">
        <AlertIcon />
        <span>{message.errorMessage ?? (isUser ? '发送失败' : '生成失败')}</span>
      </div>
      {detail ? <p className="message-error__hint">{detail}</p> : null}
      <div className="message-error__actions">
        {canResend ? (
          <button type="button" className="button button--small" onClick={() => onResend(message)}>
            <RefreshIcon /> 重新发送
          </button>
        ) : null}
        {canRetry && message.turnId ? (
          <button
            type="button"
            className="button button--small button--primary"
            onClick={() => onRetry(message.turnId as string, message.attempt)}
          >
            <RefreshIcon /> {retryLabel(message.state)}
          </button>
        ) : null}
        {message.errorCode && SETTINGS_CODES.has(message.errorCode) ? (
          <button type="button" className="button button--small" onClick={onOpenSettings}>
            打开设置
          </button>
        ) : null}
      </div>
      {message.errorTraceId ? (
        <p className="message-error__trace">trace {message.errorTraceId}</p>
      ) : null}
    </div>
  );
}

/**
 * 她没回的原因。
 *
 * 单独一行、小字、中性色：这不是错误，是她的选择，所以不能用错误样式；
 * 也不能和「已送达 12:23」挤在一行——一个是传输状态，一个是她的判断。
 */
function SilenceNote({ note }: { note: { text: string; run: number } }) {
  return (
    <p
      className={`message__silence${note.run > 1 ? ' message__silence--run' : ''}`}
      data-testid="silence-reason"
      data-run={note.run}
    >
      <span className="message__silence-tag">她没回</span>
      <span className="message__silence-text">{note.text}</span>
      {note.run > 1 ? (
        // 合并后的说明更淡：它解释的是一整段，不是某一条。
        <span className="message__silence-run">连续 {note.run} 条</span>
      ) : null}
    </p>
  );
}

/**
 * 顶部「读取更早」。
 *
 * 为什么要有这一行而不只靠滚到顶自动拉：自动拉在触控板上会连发好几次
 * （每次拼接又让 scrollTop 接近 0），给手滑的人一个明确的按钮，比让列表
 * 自己动更可预期。滚动到顶也仍然触发一次（见 `onScroll`）。
 */
function HistoryEdge({
  loading,
  hasMore,
  onLoad,
}: {
  loading: boolean;
  hasMore: boolean;
  onLoad: (() => void) | undefined;
}) {
  if (!hasMore && !loading) {
    return (
      <li className="messages__edge messages__edge--end" data-testid="history-start">
        这里是这段对话的开头
      </li>
    );
  }
  return (
    <li className="messages__edge" data-testid="history-edge">
      <button
        type="button"
        className="messages__edge-button"
        disabled={loading}
        onClick={() => onLoad?.()}
      >
        {loading ? (
          <>
            <span className="spinner" aria-hidden="true" />
            正在读取更早的消息…
          </>
        ) : (
          '读取更早的消息'
        )}
      </button>
    </li>
  );
}

/** 消息类型的人话标签：媒体占位与语音共用一套"这是什么"的说明。 */
const MEDIA_LABELS: Record<string, string> = {
  image: '图片',
  voice: '语音',
  video: '视频',
  file: '文件',
  face: 'QQ 表情',
  '表情包': '表情包',
  '表情': '表情',
};

function MediaKindIcon({ kind }: { kind: string }) {
  const props = {
    width: 14,
    height: 14,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.75,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    'aria-hidden': true,
    focusable: false,
  };
  switch (kind) {
    case 'image':
      return (
        <svg {...props}>
          <rect x="3.5" y="4.5" width="17" height="15" rx="2.5" />
          <circle cx="9" cy="9.5" r="1.4" />
          <path d="m4.5 16.5 4.5-4.5 3.5 3.5 2.5-2.5 4.5 3.5" />
        </svg>
      );
    case 'voice':
      return (
        <svg {...props}>
          <rect x="9" y="3.5" width="6" height="10.5" rx="3" />
          <path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v2.5" />
        </svg>
      );
    case 'video':
      return (
        <svg {...props}>
          <rect x="3.5" y="5" width="17" height="14" rx="2.5" />
          <path d="m10 9.2 5.2 2.8L10 14.8Z" fill="currentColor" stroke="none" />
        </svg>
      );
    case 'file':
      return (
        <svg {...props}>
          <path d="M6 3.5h8l4 4v13H6Z" />
          <path d="M14 3.5V7.5h4" />
          <path d="M9 12h6M9 15.5h4.5" />
        </svg>
      );
    default:
      return (
        <svg {...props}>
          <circle cx="12" cy="12" r="8.5" />
          <circle cx="9.2" cy="10" r="0.9" fill="currentColor" stroke="none" />
          <circle cx="14.8" cy="10" r="0.9" fill="currentColor" stroke="none" />
          <path d="M8.8 14.5c.8 1.2 1.9 1.8 3.2 1.8s2.4-.6 3.2-1.8" />
        </svg>
      );
  }
}

function QuickActionIcon({ kind }: { kind: 'copy' | 'reply' | 'select' | 'more' }) {
  const props = {
    width: 13,
    height: 13,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.8,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    'aria-hidden': true,
    focusable: false,
  };
  switch (kind) {
    case 'copy':
      return (
        <svg {...props}>
          <rect x="9" y="9" width="11" height="11" rx="2" />
          <path d="M5 15H4.5A1.5 1.5 0 0 1 3 13.5v-9A1.5 1.5 0 0 1 4.5 3h9A1.5 1.5 0 0 1 15 4.5V5" />
        </svg>
      );
    case 'reply':
      return (
        <svg {...props}>
          <path d="M9 10 4 15l5 5" />
          <path d="M4 15h10.5a5.5 5.5 0 0 0 5.5-5.5V6" />
        </svg>
      );
    case 'select':
      return (
        <svg {...props}>
          <rect x="4" y="4" width="16" height="16" rx="3" />
          <path d="m8.5 12.2 2.3 2.3 4.8-5" />
        </svg>
      );
    case 'more':
      return (
        <svg {...props}>
          <circle cx="6" cy="12" r="1.4" fill="currentColor" stroke="none" />
          <circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none" />
          <circle cx="18" cy="12" r="1.4" fill="currentColor" stroke="none" />
        </svg>
      );
  }
}

/**
 * 正文里的媒体占位（`[image]` / `[voice]` …）。
 *
 * 连接器把入站媒体的**位置**以方括号标记写进正文（`bridge._MEDIA_MARKERS`
 * 认的就是这一套），但没有任何字节或 URL 随消息契约下发——入站媒体按设计
 * 不落本地盘。所以这里**不画一张假图片**：画成"这里有一张图片"的结构化卡片，
 * 让版式、阅读顺序和"她看到的是占位"这件事都不被藏起来。
 */
function MediaTokens({
  text,
  own,
}: {
  text: string;
  own: boolean;
}) {
  const parts = text.split(/(\[(?:image|voice|video|file|表情包|表情)\])/g);
  if (parts.length <= 1) return <>{text}</>;
  return (
    <>
      {parts.map((part, index) => {
        const matched = /^\[(image|voice|video|file|表情包|表情)\]$/.exec(part);
        if (!matched) {
          return part ? <span key={index}>{part}</span> : null;
        }
        const key = matched[1] ?? 'image';
        return (
          <span
            key={index}
            className="message__media"
            data-kind={key}
            data-testid="message-media"
            data-own={own ? 'true' : undefined}
          >
            <span className="message__media-icon" aria-hidden="true">
              <MediaKindIcon kind={key} />
            </span>
            <span className="message__media-info">
              <span className="message__media-label">{MEDIA_LABELS[key] ?? '附件'}</span>
            </span>
          </span>
        );
      })}
    </>
  );
}

function TypingBody({ text, speed, own, streaming, onProgress, onTypingChange }: {
  text: string;
  speed: number;
  own: boolean;
  streaming: boolean;
  onProgress?: () => void;
  onTypingChange?: (busy: boolean) => void;
}) {
  const { shown, skip } = useTypingText(text, speed, onProgress);
  const typing = shown.length < text.length;
  const busy = typing || streaming;
  // 在绘制前遮住会话摘要。即使终帧已经入库，气泡也可能还有内容没播完。
  useLayoutEffect(() => {
    if (!busy || !onTypingChange) return;
    onTypingChange(true);
    return () => onTypingChange(false);
  }, [busy, onTypingChange]);
  return (
    <>
      <span className="message__text" aria-busy={busy}>
        <MediaTokens text={shown} own={own} />
      </span>
      {busy ? <span className="caret" aria-hidden="true" /> : null}
      {typing && !streaming ? (
        <button type="button" className="message__show-all" onClick={skip}>显示全文</button>
      ) : null}
    </>
  );
}

// A connector's display text includes markers at the original segment positions.
const PLATFORM_MARKERS: Record<string, string> = {
  图片: 'image', 表情: 'face', 表情包: 'sticker', 语音: 'voice',
  视频: 'video', 文件: 'file', 在线文件: 'file', 在线文件夹: 'file',
};

function interleavePlatformAttachments(body: string, attachments: MessageAttachment[]) {
  if (!attachments.length || attachments.some((item) => !item.segment_type)) return null;
  const markers = [...body.matchAll(/\[(图片|表情包|表情|语音|视频|文件|在线文件夹?)(?:[：:][^\]]*)?\]/g)];
  if (markers.length !== attachments.length || markers.some((marker, i) => {
    const item = attachments[i];
    return PLATFORM_MARKERS[marker[1]!] !== item?.kind &&
      !(marker[1] === '图片' && item?.kind === 'sticker' && item.segment_type === 'image');
  })) return null;
  let end = 0;
  const parts = markers.map((marker) => {
    const start = marker.index!;
    const text = body.slice(end, start);
    end = start + marker[0].length;
    return text;
  });
  return [...parts, body.slice(end)];
}

function shouldHideFallbackBodyText(body: string, attachments: MessageAttachment[]): boolean {
  if (attachments.length === 0) return false;
  const trimmed = body.trim();
  if (!trimmed) return true;
  const hasStickerPreview = attachments.some((att) => att.kind === 'sticker' && Boolean(att.preview_url));
  if (hasStickerPreview && /^(?:\[表情包(?::[^\]]*)?\]\s*)+$/.test(trimmed)) {
    return true;
  }
  const hasImagePreview = attachments.some((att) => att.kind === 'image' && Boolean(att.preview_url));
  if (hasImagePreview && /^(?:\[image\]\s*)+$/i.test(trimmed)) {
    return true;
  }
  return false;
}

function summarizeAttachments(attachments: MessageAttachment[]): string {
  const first = attachments[0];
  if (!first) return '';
  if (first.kind === 'sticker') {
    return first.label ? `[表情包] ${first.label}` : '[表情包]';
  }
  if (first.kind === 'image') {
    if (attachments.length > 1) return `[图片 ×${attachments.length}]`;
    return first.label ? `[图片] ${first.label}` : '[图片]';
  }
  return `[${MEDIA_LABELS[first.kind] ?? '附件'}]`;
}

function QQNativeFace({ id }: { id?: string | null }) {
  const [broken, setBroken] = useState(false);
  const label = id ? `QQ 表情 #${id}` : 'QQ 表情';
  return (
    <span className="message__attachment-face" data-kind="face" data-testid="message-attachment-face"
      title={label}>
      {id && /^(0|[1-9][0-9]{0,5})$/.test(id) && !broken ? (
        <img width={24} height={24} src={`/v1/media/qq-faces/${id}`}
          alt={label} loading="lazy" onError={() => setBroken(true)} />
      ) : label}
    </span>
  );
}

function MessageAttachments({
  attachments,
  own,
  onPreviewImage,
}: {
  attachments: MessageAttachment[];
  own: boolean;
  onPreviewImage?: (src: string, alt?: string) => void;
}) {
  const [broken, setBroken] = useState<Record<number, boolean>>({});
  if (attachments.length === 0) return null;

  const imageCount = attachments.filter((att) => att.kind === 'image' && Boolean(att.preview_url)).length;
  const containerClass = [
    'message__attachments',
    imageCount >= 2 ? 'message__attachments--multi' : '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <div className={containerClass} data-testid="message-attachments">
      {attachments.map((att, index) => {
        const key = `${att.evidence_id ?? att.sticker_id ?? att.face_id ?? att.kind}-${index}`;
        const url = cleanText(att.preview_url);
        const label = cleanText(att.label) ?? MEDIA_LABELS[att.kind] ?? '附件';
        if (att.kind === 'face') return <QQNativeFace key={key} id={att.face_id} />;
        const isBroken = Boolean(broken[index]);

        if (att.kind === 'image' && url && !isBroken) {
          return (
            <button
              key={key}
              type="button"
              className="message__attachment-image-btn"
              aria-label={`预览图片：${label}`}
              onClick={() => onPreviewImage?.(url, label)}
            >
              <img
                src={url}
                alt={label}
                loading="lazy"
                className="message__attachment-image"
                data-testid="message-attachment-image"
                onError={() => setBroken((prev) => ({ ...prev, [index]: true }))}
              />
            </button>
          );
        }

        if (att.kind === 'sticker' && url && !isBroken) {
          return (
            <button
              key={key}
              type="button"
              className="message__attachment-sticker-btn"
              aria-label={`查看表情包：${label}`}
              onClick={() => onPreviewImage?.(url, label)}
            >
              <img
                src={url}
                alt={label}
                loading="lazy"
                className="message__attachment-sticker"
                data-testid="message-attachment-sticker"
                onError={() => setBroken((prev) => ({ ...prev, [index]: true }))}
              />
            </button>
          );
        }

        const fallbackHint = isBroken || (!url && (att.kind === 'image' || att.kind === 'sticker'))
          ? att.kind === 'sticker'
            ? '表情包暂不可预览'
            : '图片暂不可预览'
          : cleanText(att.description);

        return (
          <span
            key={key}
            className="message__media"
            data-kind={att.kind}
            data-testid={isBroken || (!url && (att.kind === 'image' || att.kind === 'sticker')) ? 'message-attachment-fallback' : 'message-media'}
            data-own={own ? 'true' : undefined}
          >
            <span className="message__media-icon" aria-hidden="true">
              <MediaKindIcon kind={att.kind} />
            </span>
            <span className="message__media-info">
              <span className="message__media-label">{label}</span>
              {fallbackHint ? <span className="message__media-hint">{fallbackHint}</span> : null}
            </span>
          </span>
        );
      })}
    </div>
  );
}

type PinStatus = 'idle' | 'pending' | 'saved' | 'failed';

function MessagePinButton({
  message,
  onPinMessage,
  pinState,
  onPin,
}: {
  message: UiMessage;
  onPinMessage?: (messageId: string) => Promise<unknown>;
  pinState: PinStatus;
  onPin: () => void;
}) {
  const pinnable = Boolean(onPinMessage && message.messageId && message.state === 'completed' && message.text.trim());
  if (!pinnable) return null;

  return (
    <span className="message__pin-wrap">
      <button
        type="button"
        className={`message__pin${pinState === 'saved' ? ' message__pin--saved' : ''}`}
        data-testid="message-pin"
        disabled={pinState === 'pending' || pinState === 'saved'}
        onClick={onPin}
      >
        {pinState === 'saved' ? <CheckIcon size={12} /> : <PinIcon size={12} />}
        <span>
          {pinState === 'saved' ? '已固定到记忆库' : pinState === 'pending' ? '正在固定…' : '记住这条'}
        </span>
      </button>
      {pinState === 'failed' ? (
        <span className="message__pin-error" role="alert">这条消息暂时无法固定。</span>
      ) : null}
    </span>
  );
}

/**
 * 一条消息的详情：模型、尝试次数、时间、以及「她这次看到了什么」。
 *
 * 这些原来散在气泡下方的 meta 行里——模型徽标每条都刷一遍，把真正要读的
 * 状态（失败/停止/失败原因）淹掉。现在状态留在主行（它决定"要不要处理"），
 * 其余收进这条消息自己的折叠区，默认收起。
 */
function MessageDetails({
  message,
  align,
  promptEnabled,
  promptOpen,
  clock,
  onOpenPrompt,
}: {
  message: UiMessage;
  align: 'start' | 'end';
  promptEnabled: boolean;
  promptOpen: boolean;
  clock: string;
  onOpenPrompt: ((message: UiMessage, trigger: HTMLElement) => void) | undefined;
}) {
  const hasPrompt = message.role === 'actor' && promptEnabled && onOpenPrompt !== undefined;
  /*
   * 只放**主行没有**的事实。时间在主行（读历史时"什么时候说的"是阅读本身
   * 需要的），这里再列一遍就是同一信息说两次；`clock` 仅用于 `title` 悬停。
   */
  type Fact = { label: string; value: string; title?: string };
  const candidates: Array<Fact | null> = [
    message.modelLabel ? { label: '模型', value: formatModelLabel(message.modelLabel), title: message.modelLabel } : null,
    (message.attempt ?? 0) > 1 ? { label: '尝试', value: `第 ${message.attempt} 次`, title: clock } : null,
  ];
  const facts = candidates.filter((item): item is Fact => item !== null);

  if (!hasPrompt && facts.length === 0) return null;

  return (
    <details
      className={`message__details${align === 'end' ? ' message__details--own' : ''}`}
      data-testid="message-details"
    >
      {/*
        summary 只写「详情」。原来写成「详情 · 她这次看到了什么」，展开后下面
        又是一个同名按钮——同一句话在同一块里出现两次。
      */}
      <summary className="message__details-summary">详情</summary>
      {facts.length > 0 ? (
        <dl className="message__facts">
          {facts.map((fact) => (
            <div key={fact.label}>
              <dt>{fact.label}</dt>
              <dd title={fact.title}>{fact.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {hasPrompt ? (
        <button
          type="button"
          className="message__prompt"
          data-testid="prompt-entry"
          aria-haspopup="dialog"
          aria-expanded={promptOpen}
          aria-controls={PROMPT_DRAWER_ID}
          onClick={(event) => onOpenPrompt(message, event.currentTarget)}
        >
          {PROMPT_ENTRY_LABEL}
        </button>
      ) : null}
    </details>
  );
}

function sameSenderGroup(prev: DialogueRow | null, curr: DialogueRow): boolean {
  if (!prev || prev.message.system || curr.message.system) return false;
  if (prev.message.role !== curr.message.role) return false;
  if (curr.message.role === 'actor') return true;
  if ((prev.message.senderAvatarUrl ?? null) !== (curr.message.senderAvatarUrl ?? null)) return false;
  if (prev.speaker || curr.speaker) {
    return (
      prev.speaker?.name === curr.speaker?.name &&
      prev.speaker?.id === curr.speaker?.id
    );
  }
  return (
    cleanText(prev.message.senderId) === cleanText(curr.message.senderId) &&
    cleanText(prev.message.senderName) === cleanText(curr.message.senderName)
  );
}

export function buildQuoteExcerpt(text: string): string {
  const trimmed = text.trim();
  if (!trimmed) return '（无内容）';
  const firstLine = trimmed.split('\n')[0] ?? trimmed;
  const compact = firstLine.replace(/\s+/g, ' ');
  return compact.length > 80 ? `${compact.slice(0, 80)}…` : compact;
}

export function MessageList({
  renderSource,
  typing,
  onTypingProgress,
  onTypingChange,
  receiveOnly = false,
  messages,
  activeTurn,
  live,
  loading,
  loadingOlder = false,
  hasMoreHistory = false,
  onLoadOlder,
  onRetry,
  onResend,
  onStop,
  onOpenSettings,
  variant = 'web',
  actorAvatarUrl,
  promptEnabled = false,
  canViewVoiceTranscript = false,
  promptOpenKey = null,
  highlightMessageId = null,
  onOpenPrompt,
  onPinMessage,
  recallProposals = [],
  recallUnavailable = false,
  onReloadRecall,
  onConfirmRecall,
  onDeclineRecall,
  recallClock,
  voices,
  onVoicePlayed,
  onRefreshVoiceUrl,
  density = 'comfortable',
  onReplyMessage,
  onInspectMessage,
  onShareMessage,
  renderInvitation,
  onJumpToMessage,
  onPreviewImage,
  selectionMode = false,
  selectedMessageKeys,
  onEnterSelectionMode,
  onToggleSelectMessage,
  onToggleReaction,
}: MessageListProps) {
  const liveTurnId = live?.turnId ?? null;
  const actorName = usePersonaName();
  const actorAvatar = (
    <div className="message__avatar message__avatar--self" role="img" aria-label={actorName} title={actorName}>
      <PlatformAvatar url={actorAvatarUrl} fallback={avatarInitial(actorName)} />
    </div>
  );
  const rows = buildDialogueRows(messages, variant);
  const [pinStates, setPinStates] = useState<Record<string, PinStatus>>({});
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [contextMenu, setContextMenu] = useState<{
    messageKey: string;
    x: number;
    y: number;
    triggerEl: HTMLElement | null;
    scrollOrigin: ChatContextMenuProps['scrollOrigin'];
  } | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const longPressTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
      if (longPressTimerRef.current !== null) {
        window.clearTimeout(longPressTimerRef.current);
      }
    };
  }, []);

  const clearLongPress = () => {
    if (longPressTimerRef.current !== null) {
      window.clearTimeout(longPressTimerRef.current);
      longPressTimerRef.current = null;
    }
  };

  const handleCopyMessage = async (messageKey: string, text: string) => {
    const clean = text.trim();
    if (!clean) return;
    const ok = await copyPlainText(clean);
    if (!ok) return;
    setCopiedKey(messageKey);
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedKey((prev) => (prev === messageKey ? null : prev));
    }, 1800);
  };

  const handlePinMessage = async (message: UiMessage) => {
    if (!onPinMessage || variant === 'group' || !message.messageId) return;
    const current = pinStates[message.key] ?? 'idle';
    if (current === 'pending' || current === 'saved') return;
    setPinStates((prev) => ({ ...prev, [message.key]: 'pending' }));
    try {
      await onPinMessage(message.messageId);
      setPinStates((prev) => ({ ...prev, [message.key]: 'saved' }));
    } catch {
      setPinStates((prev) => ({ ...prev, [message.key]: 'failed' }));
    }
  };

  const resolveSenderName = (row: DialogueRow): string => {
    if (row.message.role === 'actor') return actorName;
    if (row.speaker?.name) return row.speaker.name;
    return cleanText(row.message.senderName) ?? (variant === 'web' ? '我' : '对方');
  };

  const getMessageDisplayParts = (message: UiMessage) => {
    const raw = bubbleText(message.text);
    const parsed = raw ? parseQuotedMessageText(raw) : { quote: null, body: '' };
    const structured = message.replyPreview
      ? {
          messageId: message.replyPreview.message_id || null,
          senderName:
            cleanText(message.replyPreview.sender_name) ??
            (message.replyPreview.role === 'actor'
              ? actorName
              : message.replyPreview.role === 'system'
                ? '系统'
                : '对方'),
          excerpt: message.replyPreview.recalled
            ? '原消息已撤回'
            : message.replyPreview.excerpt.trim() || '（原消息）',
        }
      : null;
    // Only legacy text-only messages own their embedded quote. A structured reply
    // with no server preview must not revive an unavailable excerpt.
    const quote = structured ?? (message.replyToMessageId ? null : parsed.quote);
    const body = structured ? (parsed.quote ? parsed.body : raw) : parsed.body;
    const attachments = message.attachments ?? [];
    const hideFallbackBody = shouldHideFallbackBodyText(body, attachments);
    const visibleBody = hideFallbackBody ? '' : body;
    const copyable = (visibleBody || body || (message.replyToMessageId ? '' : raw)).trim();
    return {
      raw,
      quote,
      body,
      visibleBody,
      attachments,
      copyable,
    };
  };

  const triggerReply = (row: DialogueRow) => {
    if (!onReplyMessage) return;
    const { visibleBody, body, raw, attachments } = getMessageDisplayParts(row.message);
    const source = visibleBody || body || raw || summarizeAttachments(attachments);
    onReplyMessage({
      messageId: row.message.messageId,
      senderName: resolveSenderName(row),
      excerpt: buildQuoteExcerpt(source),
    });
  };

  const openMenuAt = (
    messageKey: string,
    x: number,
    y: number,
    triggerEl: HTMLElement | null,
  ) => {
    const list = triggerEl?.closest('.messages');
    setContextMenu({
      messageKey, x, y, triggerEl,
      scrollOrigin: list ? { element: list, top: list.scrollTop, left: list.scrollLeft } : undefined,
    });
  };

  const activeMenuRow = contextMenu
    ? rows.find((item) => item.message.key === contextMenu.messageKey && !item.message.system) ?? null
    : null;

  const activeMenuItems: ContextMenuItem[] = (() => {
    if (!contextMenu || !activeMenuRow) return [];
    const { message } = activeMenuRow;
    const { copyable } = getMessageDisplayParts(message);
    const items: ContextMenuItem[] = [];

    if (copyable) {
      items.push({
        id: 'copy',
        label: copiedKey === message.key ? '已复制正文' : '复制正文',
        onSelect: () => {
          void handleCopyMessage(message.key, copyable);
        },
      });
    }

    const id = message.messageId;
    if (onInspectMessage && id && !message.recalledAt && message.state === 'completed') {
      items.push({ id: 'inspect', label: '排查这条消息', onSelect: () => onInspectMessage(id) });
    }

    if (onShareMessage && message.messageId && !message.recalledAt && message.state === 'completed') {
      items.push({ id: 'share', label: '分享到会话', onSelect: () => onShareMessage(message) });
    }

    if (onReplyMessage) {
      items.push({
        id: 'reply',
        label: '引用回复',
        onSelect: () => triggerReply(activeMenuRow),
      });
    }

    const pinnable = Boolean(
      onPinMessage &&
        variant !== 'group' &&
        message.messageId &&
        message.state === 'completed' &&
        message.text.trim(),
    );
    if (pinnable) {
      const status = pinStates[message.key] ?? 'idle';
      items.push({
        id: 'pin',
        label:
          status === 'saved'
            ? '已固定到记忆库'
            : status === 'pending'
              ? '正在固定…'
              : '记住这条',
        disabled: status === 'saved' || status === 'pending',
        onSelect: () => {
          void handlePinMessage(message);
        },
      });
    }

    if (promptEnabled && message.role === 'actor' && onOpenPrompt) {
      items.push({
        id: 'prompt',
        label: '查看这次视野',
        onSelect: () => {
          const trigger =
            contextMenu.triggerEl ??
            (typeof document !== 'undefined' ? document.body : null);
          if (trigger) {
            onOpenPrompt(message, trigger);
          }
        },
      });
    }

    const canRetryActor =
      message.role !== 'user' &&
      message.turnId !== null &&
      message.retriable && (message.state === 'failed' || message.state === 'stopped');
    if (canRetryActor && message.turnId) {
      const turnId = message.turnId;
      items.push({
        id: 'retry',
        label: message.state === 'stopped' ? '继续这一轮' : retryLabel(message.state),
        dividerBefore: items.length > 0,
        onSelect: () => onRetry(turnId, message.attempt),
      });
    }

    const canResendUser =
      message.role === 'user' &&
      (message.state === 'failed' || message.state === 'stopped') &&
      message.retriable && message.local &&
      message.clientTurnId !== null;
    if (canResendUser) {
      items.push({
        id: 'resend',
        label: '重新发送',
        dividerBefore: items.length > 0,
        onSelect: () => onResend(message),
      });
    }

    if (onEnterSelectionMode && !selectionMode) {
      items.push({
        id: 'select',
        label: '多选',
        dividerBefore: items.length > 0,
        onSelect: () => onEnterSelectionMode(message.key),
      });
    }

    if (onToggleReaction && message.messageId) {
      const targetMessageId = message.messageId;
      QUICK_REACTION_EMOJIS.forEach((emoji, idx) => {
        const reacted = Boolean(
          message.reactions?.some((reaction) => reaction.emoji === emoji && reaction.reacted_by_me),
        );
        items.push({
          id: `react-${idx}`,
          label: reacted ? `取消回应 ${emoji}` : `回应 ${emoji}`,
          dividerBefore: idx === 0 && items.length > 0,
          onSelect: () => onToggleReaction(targetMessageId, emoji),
        });
      });
    }

    return items;
  })();

  /*
   * 提议按 `message_id` 分桶：卡片挂在"她想撤的那条"下面。
   * 找不到对应消息的提议**不能丢**——那条消息可能已经滚出这一页（后端只给
   * 最近 200 条），而提议仍然有效。它们统一挂到列表末尾一个"另外的提议"块里。
   */
  const byMessage = new Map<string, RecallProposalView[]>();
  const orphans: RecallProposalView[] = [];
  const knownIds = new Set(
    messages.map((message) => message.messageId).filter((id): id is string => Boolean(id)),
  );
  for (const proposal of recallProposals) {
    if (!knownIds.has(proposal.messageId)) {
      orphans.push(proposal);
      continue;
    }
    const list = byMessage.get(proposal.messageId) ?? [];
    list.push(proposal);
    byMessage.set(proposal.messageId, list);
  }
  // 语音按 message_id 取：`voices` 缺省时返回 undefined，既有路径零影响。
  const voiceFor = (messageId: string | null | undefined) =>
    messageId && voices ? voices.get(messageId) : undefined;

  const renderProposals = (messageId: string | null) => {
    const list = messageId ? byMessage.get(messageId) : undefined;
    if (!list || list.length === 0) return null;
    return (
      <div className="message__recall">
        {list.map((proposal) => (
          <RecallCard
            key={proposal.proposalId}
            proposal={proposal}
            excerpt={recallExcerpt(messages, proposal.messageId)}
            onConfirm={onConfirmRecall ?? (() => undefined)}
            onDecline={onDeclineRecall ?? (() => undefined)}
            {...(recallClock ? { clock: recallClock } : {})}
          />
        ))}
      </div>
    );
  };
  const actorOnRight = rightSideRole(variant) === 'actor';
  const showGeneratingRow =
    activeTurn !== null &&
    (live === null || live.turnId !== activeTurn.turn_id) &&
    !messages.some(
      (message) =>
        message.role === 'actor' &&
        message.turnId === activeTurn.turn_id &&
        (message.state === 'streaming' || message.state === 'pending'),
    );

  if (loading && messages.length === 0) {
    return (
      <div className="messages__placeholder">
        <span className="spinner" aria-hidden="true" />
        正在读取服务端历史…
      </div>
    );
  }

  let prevNonSystemRow: DialogueRow | null = null;
  let prevNonSystemCreatedAt: string | null = null;

  const listClass = [
    'messages__list',
    density === 'compact' ? 'messages__list--compact' : '',
    selectionMode ? 'messages__list--selecting' : '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <>
      <ol className={listClass} aria-live="polite">
        {messages.length > 0 ? (
          <HistoryEdge loading={loadingOlder} hasMore={hasMoreHistory} onLoad={onLoadOlder} />
        ) : null}
        {messages.length === 0 ? (
          <li className="messages__empty">
            <p className="messages__empty-title">{receiveOnly ? '暂无接收记录' : '开始一段对话'}</p>
            <p className="messages__empty-text">{receiveOnly ? '收到的群消息会显示在这里。' : '发送第一句话，回复会逐段出现在这里。'}</p>
          </li>
        ) : null}

        {rows.map((row) => {
          const { message } = row;
          if (message.system) {
            return (
              <li key={message.key} className="message message--system">
                <p>{message.text}</p>
              </li>
            );
          }

          const showDivider = shouldShowTimeDivider(prevNonSystemCreatedAt, message.createdAt);
          const dividerLabel = showDivider ? formatDividerTime(message.createdAt) : '';
          const grouped = !showDivider && sameSenderGroup(prevNonSystemRow, row);
          prevNonSystemRow = row;
          prevNonSystemCreatedAt = message.createdAt;

          const streaming = message.state === 'streaming' || message.state === 'pending';
          const {
            quote,
            visibleBody: displayBodyText,
            body,
            attachments,
            copyable,
          } = getMessageDisplayParts(message);
          const reactions = message.reactions ?? [];
          /*
           * 失败且没有任何正文：气泡不画。错误卡片（下面）已经说清了失败原因
           * 与可做的动作；再留一个空壳气泡，读者只会看到一块莫名其妙的色块。
           * 有正文或附件时气泡照旧保留——那是失败前已经生成出来的部分，不该藏。
           */
          const emptyFailure =
            message.state === 'failed' && !streaming && !message.text && attachments.length === 0;
          const clock = formatClock(message.createdAt);
          const exactTime = formatDateTime(message.createdAt) || clock;
          const rowStatus = statusText(message, liveTurnId, variant);
          const isSelected = Boolean(selectionMode && selectedMessageKeys?.has(message.key));
          const menuOpenForRow = contextMenu?.messageKey === message.key;
          const interleaved = interleavePlatformAttachments(body, attachments);
          const isStickerOnlyBubble =
            attachments.length > 0 &&
            attachments.every((att) => att.kind === 'sticker' && Boolean(att.preview_url)) &&
            !displayBodyText &&
            !quote &&
            !message.recalledAt;

          const isActor = message.role === 'actor';
          const target = typing && isActor && !message.recalledAt && message.outputModality !== 'voice'
            && (streaming || message.state === 'completed')
            && (typing.messageId ? typing.messageId === message.messageId : typing.actorKey === message.key)
            ? typing : null;
          const isHighlighted = Boolean(
            highlightMessageId && message.messageId === highlightMessageId,
          );
          const rowClass = [
            'message',
            isActor ? 'message--actor' : 'message--user',
            row.own ? 'message--own' : 'message--inbound',
            row.speaker && !row.showSpeaker ? 'message--continued' : '',
            grouped ? 'message--grouped' : '',
            isHighlighted ? 'message--highlighted' : '',
            selectionMode ? 'message--selectable' : '',
            isSelected ? 'message--selected' : '',
            menuOpenForRow ? 'message--menu-open' : '',
          ]
            .filter(Boolean)
            .join(' ');

          const canShowQuickbar = !selectionMode && !emptyFailure;
          const canReact = Boolean(onToggleReaction && message.messageId);
          const canOpenMenu =
            Boolean(copyable) ||
            Boolean(onReplyMessage) ||
            Boolean(onEnterSelectionMode) ||
            canReact ||
            Boolean(promptEnabled && message.role === 'actor' && onOpenPrompt) ||
            Boolean(onPinMessage && variant !== 'group' && message.messageId && message.state === 'completed' && message.text.trim()) ||
            message.state === 'failed' ||
            message.state === 'stopped';

          return (
            <Fragment key={target ? `typing-${target.actorKey}` : message.key}>
              {showDivider && dividerLabel ? (
                <li
                  className="messages__time-divider"
                  data-testid="time-divider"
                  aria-label={dividerLabel}
                >
                  <span className="messages__time-divider-pill">{dividerLabel}</span>
                </li>
              ) : null}
              <li
                className={rowClass}
                data-state={message.state}
                data-role={message.role}
                data-message-id={message.messageId ?? undefined}
                data-highlighted={isHighlighted ? 'true' : undefined}
                data-selected={isSelected ? 'true' : undefined}
                /*
                  服务端序号：分页/轮询的游标与顺序都以它为准，也是真实浏览器里
                  唯一能"按序号断言"的东西（本地未落库的消息没有序号）。
                */
                data-sequence={message.sequence ?? undefined}
                onClick={
                  selectionMode
                    ? (event) => {
                        const target = event.target as HTMLElement | null;
                        if (target?.closest('button, a, input, label, summary, audio')) return;
                        onToggleSelectMessage?.(message.key);
                      }
                    : undefined
                }
              >
                {selectionMode ? (
                  <label
                    className="message__select"
                    onClick={(event) => event.stopPropagation()}
                  >
                    <input
                      type="checkbox"
                      className="message__select-input"
                      data-testid="message-select-checkbox"
                      checked={isSelected}
                      aria-label={`选择${resolveSenderName(row)}的消息`}
                      onChange={() => onToggleSelectMessage?.(message.key)}
                    />
                    <span className="message__select-box" aria-hidden="true">
                      {isSelected ? <CheckIcon size={12} /> : null}
                    </span>
                  </label>
                ) : null}
                {/* 头像始终属于发言人，左右由行样式处理。 */}
                {isActor ? (
                  actorAvatar
                ) : (
                  <span
                    className="message__avatar message__avatar--member"
                    data-tone={avatarTone(variant === 'web' ? 'web' : message.senderId ?? row.speaker?.name ?? message.key)}
                    aria-hidden="true"
                  >
                    <PlatformAvatar
                      url={message.senderAvatarUrl}
                      fallback={avatarInitial(resolveSenderName(row))}
                    />
                  </span>
                )}
                <div className="message__body">
                  {renderSource?.(message)}
                  {row.speaker && row.showSpeaker ? (
                    <div className="message__sender">
                      <span className="message__sender-name" title={row.speaker.name}>
                        {row.speaker.name}
                      </span>
                      {row.speaker.id ? (
                        <span className="message__sender-id" title={row.speaker.id}>
                          {row.speaker.id}
                        </span>
                      ) : null}
                    </div>
                  ) : null}
                  {emptyFailure ? null : (
                    <div className="message__bubble-wrap">
                      {canShowQuickbar && canOpenMenu ? (
                        <div
                          className="message__quickbar"
                          data-testid="message-quickbar"
                          role="toolbar"
                          aria-label="消息快捷操作"
                        >
                          {canReact && message.messageId ? (
                            <>
                              <div
                                className="message__quickbar-reactions"
                                data-testid="message-quick-reactions"
                              >
                                {QUICK_REACTION_EMOJIS.map((emoji) => {
                                  const reacted = reactions.some(
                                    (item) => item.emoji === emoji && item.reacted_by_me,
                                  );
                                  return (
                                    <button
                                      key={emoji}
                                      type="button"
                                      className={`message__quickbtn message__quickbtn--emoji${
                                        reacted ? ' message__quickbtn--emoji-active' : ''
                                      }`}
                                      data-testid={`quick-react-${emoji}`}
                                      title={reacted ? `取消回应 ${emoji}` : `回应 ${emoji}`}
                                      aria-label={reacted ? `取消回应 ${emoji}` : `回应 ${emoji}`}
                                      aria-pressed={reacted}
                                      onClick={() => onToggleReaction?.(message.messageId!, emoji)}
                                    >
                                      {emoji}
                                    </button>
                                  );
                                })}
                              </div>
                              <span className="message__quickbar-sep" aria-hidden="true" />
                            </>
                          ) : null}
                          {copyable ? (
                            <button
                              type="button"
                              className={`message__quickbtn${copiedKey === message.key ? ' message__quickbtn--done' : ''}`}
                              data-testid="message-copy-action"
                              title="复制正文"
                              aria-label="复制正文"
                              onClick={() => void handleCopyMessage(message.key, copyable)}
                            >
                              {copiedKey === message.key ? (
                                <>
                                  <CheckIcon size={12} />
                                  <span>已复制</span>
                                </>
                              ) : (
                                <>
                                  <QuickActionIcon kind="copy" />
                                  <span>复制</span>
                                </>
                              )}
                            </button>
                          ) : null}
                          {onReplyMessage ? (
                            <button
                              type="button"
                              className="message__quickbtn"
                              data-testid="message-reply-action"
                              title="引用回复"
                              aria-label="引用回复"
                              onClick={() => triggerReply(row)}
                            >
                              <QuickActionIcon kind="reply" />
                              <span>引用</span>
                            </button>
                          ) : null}
                          {onEnterSelectionMode ? (
                            <button
                              type="button"
                              className="message__quickbtn"
                              data-testid="message-select-action"
                              title="多选"
                              aria-label="多选"
                              onClick={() => onEnterSelectionMode(message.key)}
                            >
                              <QuickActionIcon kind="select" />
                              <span>多选</span>
                            </button>
                          ) : null}
                          <button
                            type="button"
                            className="message__quickbtn message__quickbtn--icon"
                            data-testid="message-more-action"
                            title="更多操作"
                            aria-label="更多操作"
                            aria-haspopup="menu"
                            aria-expanded={menuOpenForRow}
                            onClick={(event) => {
                              const rect = event.currentTarget.getBoundingClientRect();
                              openMenuAt(message.key, rect.left, rect.bottom + 4, event.currentTarget);
                            }}
                          >
                            <QuickActionIcon kind="more" />
                          </button>
                        </div>
                      ) : null}
                      <div
                        className={`message__bubble ${streaming ? 'message__bubble--streaming' : ''}${
                          message.recalledAt ? ' message__bubble--recalled' : ''
                        }${isStickerOnlyBubble ? ' message__bubble--sticker-only' : ''}`}
                        onContextMenu={
                          !selectionMode && canOpenMenu
                            ? (event) => {
                                event.preventDefault();
                                openMenuAt(
                                  message.key,
                                  event.clientX,
                                  event.clientY,
                                  event.currentTarget,
                                );
                              }
                            : undefined
                        }
                        onTouchStart={
                          !selectionMode && canOpenMenu
                            ? (event) => {
                                const touch = event.touches[0];
                                if (!touch) return;
                                const x = touch.clientX;
                                const y = touch.clientY;
                                const targetEl = event.currentTarget;
                                clearLongPress();
                                longPressTimerRef.current = window.setTimeout(() => {
                                  openMenuAt(message.key, x, y, targetEl);
                                  longPressTimerRef.current = null;
                                }, 520);
                              }
                            : undefined
                        }
                        onTouchMove={clearLongPress}
                        onTouchEnd={clearLongPress}
                        onTouchCancel={clearLongPress}
                      >
                        {/*
                          撤回后的气泡：正文仍然显示（用户可能正需要确认撤掉的是哪一句），
                          但整体降权 + 一个「已撤回」徽标。**不能**把正文换成"已撤回"三个字
                          ——那就等于替用户决定了"内容不重要"，而撤回恰恰是因为内容重要。
                        */}
                        {!message.recalledAt && message.recallState && RECALL_STATUS[message.recallState] && (
                          <span className="message__recalled">
                            {RECALL_STATUS[message.recallState]}
                          </span>
                        )}
                        {message.recalledAt ? (
                          <span className="message__recalled" data-testid="message-recalled">
                            {message.recalledByActor ? '她撤回了这条' : '对方撤回了一条消息'}
                          </span>
                        ) : null}
                        {quote ? (
                          <QuoteBlock quote={quote} own={row.own} onJump={onJumpToMessage} />
                        ) : null}
                        {interleaved ? interleaved.map((part, index) => (
                          <Fragment key={index}>
                            {part ? <span className="message__text"><MediaTokens text={part} own={row.own} /></span> : null}
                            {attachments[index]?.kind === 'face' ? (
                              <QQNativeFace key={attachments[index]?.face_id} id={attachments[index]?.face_id} />
                            ) : attachments[index] ? (
                              <MessageAttachments attachments={[attachments[index]!]}
                                own={row.own} onPreviewImage={onPreviewImage} />
                            ) : null}
                          </Fragment>
                        )) : attachments.length > 0 ? (
                          <MessageAttachments
                            attachments={attachments}
                            own={row.own}
                            onPreviewImage={onPreviewImage}
                          />
                        ) : null}
                        {interleaved ? null : displayBodyText && target ? (
                          <TypingBody text={displayBodyText} speed={target.charsPerSecond}
                            own={row.own} streaming={streaming} onProgress={onTypingProgress}
                            onTypingChange={onTypingChange} />
                        ) : displayBodyText ? (
                          <span className="message__text">
                            <MediaTokens text={displayBodyText} own={row.own} />
                          </span>
                        ) : quote || attachments.length > 0 ? null : streaming ? (
                          <span className="message__typing" aria-label={message.checking ? '正在核对' : '正在生成'}>
                            <i />
                            <i />
                            <i />
                          </span>
                        ) : message.outputModality === 'voice' ? (
                          <span className="message__empty">
                            语音 · {message.speechState === 'ready' ? '已生成' :
                              message.speechState === 'failed' ? '生成失败' :
                              message.speechState === 'cancelled' ? '已取消' : '处理中'}
                          </span>
                        ) : message.state === 'stopped' ? (
                          <span className="message__empty">已停止，未生成内容</span>
                        ) : message.state === 'failed' ? (
                          // 失败时正文本来就可能是空的，而下面紧跟着错误卡片。
                          // 再写一句「（无内容）」等于同一件事说两遍，还把错误推远。
                          null
                        ) : (
                          <span className="message__empty">（无内容）</span>
                        )}
                        {!target && streaming && message.text ? <span className="caret" aria-hidden="true" /> : null}
                      </div>
                    </div>
                  )}
                  {reactions.length > 0 ? (
                    <div
                      className={`message__reactions${row.own ? ' message__reactions--own' : ''}`}
                      data-testid="message-reactions"
                      role="group"
                      aria-label="消息回应"
                    >
                      {reactions.map((reaction) => (
                        <button
                          key={reaction.emoji}
                          type="button"
                          className={`message__reaction-pill${
                            reaction.reacted_by_me ? ' message__reaction-pill--active' : ''
                          }`}
                          data-testid="reaction-pill"
                          data-emoji={reaction.emoji}
                          data-reacted={reaction.reacted_by_me ? 'true' : undefined}
                          aria-pressed={reaction.reacted_by_me}
                          disabled={!onToggleReaction || !message.messageId}
                          title={
                            reaction.reacted_by_me
                              ? `取消回应 ${reaction.emoji}`
                              : `回应 ${reaction.emoji}`
                          }
                          onClick={() => {
                            if (onToggleReaction && message.messageId) {
                              onToggleReaction(message.messageId, reaction.emoji);
                            }
                          }}
                        >
                          <span className="message__reaction-emoji" aria-hidden="true">
                            {reaction.emoji}
                          </span>
                          <span className="message__reaction-count">{reaction.count}</span>
                        </button>
                      ))}
                    </div>
                  ) : null}
                  {/*
                    语音消息（SP03）：`<audio>` 放不进气泡文本里——它是块级控件，
                    塞进 `message__text` 会让正文与播放器互相挤。所以挂在气泡**下面**，
                    与撤回卡片同一位置约定（"紧贴这条消息"）。

                    只画她自己说的（`role=actor`）：用户的语音属于入站媒体，另一套授权。
                  */}
                  {isActor && message.proactive && !message.recalledAt && !selectionMode && renderInvitation?.(message)}
                  {isActor && voiceFor(message.messageId) ? (
                    <VoicePlayer
                      voice={voiceFor(message.messageId)!}
                      onPlayed={onVoicePlayed}
                      refreshUrl={onRefreshVoiceUrl}
                    />
                  ) : null}
                  {isActor && canViewVoiceTranscript && message.outputModality === 'voice' ? (
                    <OperatorSpeechText messageId={message.messageId ?? message.key} />
                  ) : null}
                  {message.state === 'failed' ? (
                    <ErrorCard
                      message={message}
                      onRetry={onRetry}
                      onResend={onResend}
                      onOpenSettings={onOpenSettings}
                    />
                  ) : message.role === 'user' && message.errorMessage && !message.recalledAt ? (
                    <p className="message-error__hint" role="status">{message.errorMessage}</p>
                  ) : null}
                  {/* 她想撤回这条：卡片紧贴在这条消息下面，不另找地方。 */}
                  {renderProposals(message.messageId)}
                  {/*
                    主行只留**要人处理的信号**：失败/停止/生成中，以及"继续这一轮"。
                    模型名、第几次尝试这类"事后想核对"的信息收进下面的详情折叠区
                    （图七的问题就是它们逐条挤在气泡之间）。
                    时间保留在主行：读历史时"这条是什么时候说的"是阅读本身需要的。
                  */}
                  <div
                    className={`message__meta${row.own ? ' message__meta--own' : ''}`}
                  >
                    {isActor && !message.recalledAt && message.generationNote ? (
                      <span role="status">{message.generationNote}</span>
                    ) : null}
                    {rowStatus ? (
                      <span className={`state state--${message.state}`}>
                        {message.state === 'completed' ? <CheckIcon size={12} /> : null}
                        {message.state === 'streaming' || message.state === 'pending' ? (
                          <span className="state__pulse" aria-hidden="true" />
                        ) : null}
                        {rowStatus}
                      </span>
                    ) : null}
                    {message.state === 'stopped' && message.turnId && message.retriable ? (
                      <button
                        type="button"
                        className="button button--small"
                        onClick={() => onRetry(message.turnId as string, message.attempt)}
                      >
                        <RefreshIcon /> 继续这一轮
                      </button>
                    ) : null}
                    {clock ? (
                      <span className="message__time" title={exactTime}>
                        {clock}
                      </span>
                    ) : null}
                  </div>
                  <div className={`message__actions-row${row.own ? ' message__actions-row--own' : ''}`}>
                    {canShowQuickbar && canOpenMenu ? (
                      <button
                        type="button"
                        className="message__mobile-more"
                        aria-label="更多消息操作"
                        aria-haspopup="menu"
                        aria-expanded={menuOpenForRow}
                        onClick={(event) => {
                          const rect = event.currentTarget.getBoundingClientRect();
                          openMenuAt(message.key, rect.left, rect.bottom + 4, event.currentTarget);
                        }}
                      >
                        <QuickActionIcon kind="more" />
                      </button>
                    ) : null}
                    <MessagePinButton
                      message={message}
                      onPinMessage={variant === 'group' ? undefined : onPinMessage}
                      pinState={pinStates[message.key] ?? 'idle'}
                      onPin={() => void handlePinMessage(message)}
                    />
                    {/*
                      详情折叠：模型、尝试次数、精确时间，以及「她这次看到了什么」。
                      没有 turn_id / 已经被归档的消息**也要能点**——服务端 404 时
                      抽屉里给「这次没有记录」，不在入口上提前猜。
                    */}
                    <MessageDetails
                      message={message}
                      align={row.own ? 'end' : 'start'}
                      promptEnabled={promptEnabled}
                      promptOpen={promptOpenKey === message.key}
                      clock={clock}
                      onOpenPrompt={onOpenPrompt}
                    />
                  </div>
                  {row.silence ? <SilenceNote note={row.silence} /> : null}
                </div>
              </li>
            </Fragment>
          );
        })}

        {orphans.length > 0 ? (
          <li className="messages__recall-orphans" data-testid="recall-orphans">
            <p className="messages__recall-orphans-title">其它还没处理的撤回提议</p>
            {orphans.map((proposal) => (
              <RecallCard
                key={proposal.proposalId}
                proposal={proposal}
                excerpt={null}
                onConfirm={onConfirmRecall ?? (() => undefined)}
                onDecline={onDeclineRecall ?? (() => undefined)}
                {...(recallClock ? { clock: recallClock } : {})}
              />
            ))}
          </li>
        ) : null}

        {recallUnavailable ? (
          <li className="messages__recall-unavailable">
            <RecallUnavailableCard {...(onReloadRecall ? { onRetry: onReloadRecall } : {})} />
          </li>
        ) : null}

        {showGeneratingRow && activeTurn ? (
          <li className={`message message--actor ${actorOnRight ? 'message--own' : 'message--inbound'} message--generating`} data-role="actor">
            {actorAvatar}
            <div className="message__body">
              <div className="message__bubble message__bubble--streaming">
                <span className="message__typing" aria-label={activeTurn.state === 'stopping' ? '正在停止' : '服务端仍在生成'}>
                  <i />
                  <i />
                  <i />
                </span>
              </div>
              <div className={`message__meta${actorOnRight ? ' message__meta--own' : ''}`}>
                <span className="state state--streaming">
                  <span className="state__pulse" aria-hidden="true" />
                  {activeTurn.state === 'stopping' ? '正在停止…' : '服务端仍在生成'}
                </span>
                {activeTurn.state !== 'stopping' && <span className="message__attempt">刷新不会中断生成</span>}
                <button type="button" className="button button--small" disabled={activeTurn.state === 'stopping'} onClick={onStop}>
                  <StopIcon size={12} /> 停止
                </button>
              </div>
            </div>
          </li>
        ) : null}
      </ol>
      {contextMenu && activeMenuItems.length > 0 ? (
        <ChatContextMenu
          open={true}
          x={contextMenu.x}
          y={contextMenu.y}
          scrollOrigin={contextMenu.scrollOrigin}
          items={activeMenuItems}
          onClose={() => setContextMenu(null)}
          ariaLabel="消息操作菜单"
        />
      ) : null}
    </>
  );
}
