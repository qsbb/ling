import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api';
import { copyPlainText } from '../clipboard';
import { bubbleText } from '../displayText';
import { useVideoReview } from '../dorm/video/Review';
import { formatClock, formatDuration } from '../format';
import { localRecognizer } from '../nativeCall';
import { usePersonaName } from '../personaName';
import { navigate, routePath, sessionMode, useLocationHref } from '../route';
import type { SendTurnOptions, UserInfo } from '../types';
import { useChat, type UiMessage } from '../useChat';
import { groupPath } from '../groupSessions';
import { GroupTimeline } from './chat/GroupTimeline';
import { SavedResults, useInvitations } from './SavedResults';
import { QQHistory } from './chat/QQHistory';
import { Composer, type ComposerHandle } from './Composer';
import { AlertIcon, EyeIcon, MoreIcon, PhoneIcon, SearchIcon, SettingsIcon } from './Icons';
import { avatarInitial, avatarTone, buildQuoteExcerpt, MessageList, speakerLabel } from './MessageList';
import { PlatformAvatar } from './PlatformAvatar';
import { canOpenPromptSnapshot, promptEntryAction } from './PromptDrawer';
import {
  canRenameSession,
  describeSession,
  SessionSidebar,
  supportsOneBotDeferred,
} from './SessionSidebar';
import { RoleCallDialog, useRoleCall } from './RoleCallDialog';
import { ChatInspectorDrawer, inspectorTitles, type InspectorTab } from './chat/ChatInspectorDrawer';
import { ShareMessageDialog } from './chat/ShareMessageDialog';
import { ImageLightbox, type LightboxImage } from './chat/ImageLightbox';
import { parseQuotedMessageText, type QuoteReference } from './chat/QuoteBlock';
import './chat-page.css';

interface ChatPageProps {
  sessionId: string | null;
  mode?: 'platform' | 'agent';
  user: UserInfo;
  sidebarOpen: boolean;
  onCloseSidebar: () => void;
  onTestMode: (value: boolean) => void;
  onOpenSettings: () => void;
}

type MessageDensity = 'comfortable' | 'compact';

const DENSITY_STORAGE_KEY = 'ling.chat.density';
const NEAR_BOTTOM_THRESHOLD = 240;
const STICK_BOTTOM_THRESHOLD = 96;

function readStoredDensity(): MessageDensity {
  try {
    const raw = window.localStorage.getItem(DENSITY_STORAGE_KEY);
    if (raw === 'compact' || raw === 'comfortable') return raw;
  } catch {
    /* localStorage 不可用时使用默认舒适密度。 */
  }
  return 'comfortable';
}

function useElapsed(startedAt: number | null): string {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (startedAt === null) return;
    const timer = window.setInterval(() => setTick((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [startedAt]);
  if (startedAt === null) return '';
  return formatDuration((Date.now() - startedAt) / 1000);
}

/**
 * SSR 安全的角色名同步桥：`personaName.ts` 的 `useSyncExternalStore` 未提供
 * `getServerSnapshot`，只在客户端挂载后才订阅它，避免 `renderToStaticMarkup` 报错。
 */
function PersonaNameSync({ onChange }: { onChange: (name: string) => void }) {
  const name = usePersonaName();
  useEffect(() => {
    onChange(name);
  }, [name, onChange]);
  return null;
}

export function ChatPage({
  sessionId,
  mode,
  user,
  sidebarOpen,
  onCloseSidebar,
  onTestMode,
  onOpenSettings,
}: ChatPageProps) {
  const platform = mode === 'platform';
  const locationHref = useLocationHref();
  const params = new URLSearchParams(locationHref.split('?')[1] ?? '');
  const groupId = platform && !params.has('message') ? params.get('group') : null;
  const speaker = groupId ? params.get('speaker') : null;
  const chat = useChat(sessionId, onTestMode, mode, groupId, speaker);
  const [clientMounted, setClientMounted] = useState(false);
  const [personaName, setPersonaName] = useState('她');
  useEffect(() => {
    setClientMounted(true);
  }, []);
  const urlTargetMessageId = useMemo(() => {
    const query = locationHref.split('?')[1] ?? '';
    const value = new URLSearchParams(query).get('message')?.trim();
    return value || null;
  }, [locationHref]);

  const [jumpTargetId, setJumpTargetId] = useState<string | null>(null);
  const activeTargetMessageId = jumpTargetId ?? urlTargetMessageId;

  const locatedMessageRef = useRef<string | null>(null);
  const locatePagesRef = useRef(0);

  const [editingTitleId, setEditingTitleId] = useState<string | null>(null);
  const [savingTitle, setSavingTitle] = useState(false);
  const [titleDraft, setTitleDraft] = useState('');

  /** 统一右侧检查器抽屉：单实例互斥（overview / pov / settings / search / prompt / null）。 */
  const [inspectorTab, setInspectorTab] = useState<InspectorTab | null>(null);
  /** Web 专属实时语音通话浮层（支持开口打断）。 */
  const [voiceCallOpen, setVoiceCallOpen] = useState(false);

  /** 消息密度（舒适 / 紧凑），持久化到 localStorage。 */
  const [density, setDensity] = useState<MessageDensity>(readStoredDensity);
  /** 输入区引用回复目标。 */
  const [quoteTarget, setQuoteTarget] = useState<QuoteReference | null>(null);
  const composer = useRef<ComposerHandle>(null);
  /** 图片灯箱预览目标。 */
  const [shareMessage, setShareMessage] = useState<UiMessage | null>(null);
  const [lightboxImage, setLightboxImage] = useState<LightboxImage | null>(null);

  /** 轻量多选模式。 */
  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedMessageKeys, setSelectedMessageKeys] = useState<Set<string>>(() => new Set());
  /** 批量复制 / 批量记住等局部反馈轻提示。 */
  const [actionToast, setActionToast] = useState<{ kind: 'info' | 'error'; text: string } | null>(null);

  /** 回到底部 / 未读新消息悬浮胶囊状态。 */
  const [isNearBottom, setIsNearBottom] = useState(true);
  const isNearBottomRef = useRef(true);
  const [unreadWhileScrolledUp, setUnreadWhileScrolledUp] = useState(0);
  const prevTailRef = useRef<{ sessionId: string | null; tailKey: string | null; count: number }>({
    sessionId: null,
    tailKey: null,
    count: 0,
  });

  const listRef = useRef<HTMLDivElement | null>(null);
  const [typingVisible, setTypingVisible] = useState(false);
  const stickToBottom = useRef(true);
  const followTyping = useCallback(() => {
    const node = listRef.current;
    if (node && stickToBottom.current) node.scrollTop = node.scrollHeight;
  }, []);
  /**
   * 往上分页时保住阅读位置。
   * 新内容拼在前面，浏览器会把同一批 DOM 整体往下推 delta，补回差值避免跳动。
   */
  const scrollAnchor = useRef<{ height: number; top: number; count: number } | null>(null);
  const titleInputRef = useRef<HTMLInputElement | null>(null);
  const inspectorOpenerRef = useRef<HTMLButtonElement | null>(null);

  /**
   * 「她这次看到了什么」抽屉上下文：
   * 按消息 key 记录当前打开条目，并保存触发按钮与滚动位置，关闭时准确恢复。
   */
  const [promptOpenKey, setPromptOpenKey] = useState<string | null>(null);
  const [promptMessageId, setPromptMessageId] = useState<string | null>(null);
  const promptOpenerRef = useRef<HTMLElement | null>(null);
  const promptScrollRef = useRef<number | null>(null);
  /** 只有 owner 能看完整提示词；后端对其他人一律 404，入口也就不出现。 */
  const promptEnabled = canOpenPromptSnapshot(user.role);

  const handleDensityChange = useCallback((next: MessageDensity) => {
    setDensity(next);
    try {
      window.localStorage.setItem(DENSITY_STORAGE_KEY, next);
    } catch {
      /* 忽略存储失败 */
    }
  }, []);

  const latestActorMessage = useMemo<UiMessage | null>(() => {
    for (let i = chat.messages.length - 1; i >= 0; i -= 1) {
      const m = chat.messages[i];
      if (m && m.role === 'actor') return m;
    }
    return null;
  }, [chat.messages]);

  const session = chat.sessions.find((item) => item.session_id === chat.currentId) ?? null;
  const noPlatformSession = platform && !chat.currentId;
  const summary = groupId && session?.group_id === groupId ? session : null;
  const sidebarRows = chat.sessions.filter(row => !row.group_id || row !== session ||
    !chat.sessions.some(other => other !== row && other.group_id === row.group_id));
  const selectedGroup = session?.group_id ? sidebarRows.find(row => row.group_id === session.group_id) : null;
  const readerSession = !platform && session?.channel === 'web' && !session.archived && !session.receive_only
    ? session.session_id : undefined;
  const videoReview = useVideoReview(user.role === 'owner' && mode === 'agent' ? sessionId : null, readerSession);
  const invitationFor = useInvitations(user.role === 'owner' ? readerSession : undefined, chat.messages);
  useEffect(() => {
    if (!session && inspectorTab === 'overview') setInspectorTab(null);
  }, [session, inspectorTab]);
  const canEditPolicy = user.role === 'owner' && session !== null && !session.archived;
  const heading = session ? describeSession(session) : null;
  const variant =
    heading === null || heading.kind === 'web'
      ? 'web'
      : heading.kind === 'channel'
        ? 'private'
        : heading.kind;
  const voiceEligible = !platform && user.role === 'owner' && session?.channel === 'web' &&
    !session.archived && !session.receive_only && !session.current_session_id;
  const [localSpeech, setLocalSpeech] = useState(false);
  useEffect(() => {
    // Headless Chrome 暴露了 available，却没有本地识别服务，查询会终止渲染进程。
    if (!voiceEligible || !window.isSecureContext || navigator.userAgent.includes('HeadlessChrome/')) {
      setLocalSpeech(false);
      return;
    }
    let active = true;
    // 只检查本机中文识别能力。麦克风和设备会话由用户点击通话后启动。
    void localRecognizer(window).then(rec => {
      if (active) setLocalSpeech(rec !== null);
    }).catch(() => { if (active) setLocalSpeech(false); });
    return () => { active = false; };
  }, [voiceEligible]);
  const roleCall = useRoleCall(voiceEligible && session ? session.session_id : null);
  const canCall = voiceEligible && (localSpeech || roleCall !== null);
  const renamable = session ? canRenameSession(session, user.role) : false;
  const editingTitle = renamable && editingTitleId !== null && editingTitleId === chat.currentId;
  const titleRequired = heading?.kind === 'web';
  const busy = chat.live !== null || chat.activeTurn !== null || Boolean(chat.platformSending);
  const operator = user.role === 'owner' || user.role === 'admin';
  const sendUnavailable = platform && session
    ? !operator ? '此账号只能查看会话' : session.send_unavailable_reason
    : null;
  const destinationHint = platform && heading
    ? `以 Ling 发送到${heading.title}`
    : mode === 'agent' ? '给 Ling 发消息' : undefined;
  const stopping = chat.live?.state === 'stopping' || chat.activeTurn?.state === 'stopping';
  const checking = chat.live?.state === 'checking';
  const progressLabel = stopping ? '正在停止' : checking ? '正在核对' : '生成中';
  const elapsed = useElapsed(chat.live?.startedAt ?? null);
  const canBatchPin = Boolean(
    session && !session.archived && !session.receive_only && variant !== 'group',
  );

  // 先重置旧会话的抽屉和定位，再让新会话可操作，避免随后把第一次点击清掉。
  useLayoutEffect(() => {
    stickToBottom.current = !urlTargetMessageId;
    isNearBottomRef.current = !urlTargetMessageId;
    setIsNearBottom(!urlTargetMessageId);
    setUnreadWhileScrolledUp(0);
    setInspectorTab(null);
    setVoiceCallOpen(false);
    setPromptOpenKey(null);
    setPromptMessageId(null);
    promptOpenerRef.current = null;
    promptScrollRef.current = null;
    setQuoteTarget(null);
    setSelectionMode(false);
    setSelectedMessageKeys(new Set());
    setEditingTitleId(null);
    setJumpTargetId(null);
    setLightboxImage(null);
    setShareMessage(null);
    locatedMessageRef.current = null;
    locatePagesRef.current = 0;
  }, [chat.currentId, urlTargetMessageId, groupId]);

  const targetFoundInList = useMemo(
    () => Boolean(activeTargetMessageId && chat.messages.some((m) => m.messageId === activeTargetMessageId)),
    [chat.messages, activeTargetMessageId],
  );

  // 定位并滚动到目标消息（同时服务 URL ?message= 与引用块/搜索结果点击跳转）。
  useEffect(() => {
    if (!activeTargetMessageId || !chat.currentId || chat.bootstrapping) return;
    const locateKey = `${chat.currentId}:${activeTargetMessageId}`;
    if (targetFoundInList) {
      stickToBottom.current = false;
      if (locatedMessageRef.current !== locateKey) {
        locatedMessageRef.current = locateKey;
        requestAnimationFrame(() => {
          const el = listRef.current?.querySelector<HTMLElement>(
            `[data-message-id="${CSS.escape(activeTargetMessageId)}"]`,
          );
          el?.scrollIntoView({ block: 'center', behavior: 'smooth' });
        });
      }
      if (jumpTargetId === activeTargetMessageId) {
        const timer = window.setTimeout(() => {
          setJumpTargetId((current) => (current === activeTargetMessageId ? null : current));
        }, 3200);
        return () => window.clearTimeout(timer);
      }
      return;
    }
    if (!chat.loadingMessages && !chat.loadingOlder && chat.hasMoreHistory && locatePagesRef.current < 8) {
      locatePagesRef.current += 1;
      const node = listRef.current;
      if (node) {
        scrollAnchor.current = {
          height: node.scrollHeight,
          top: node.scrollTop,
          count: chat.messages.length,
        };
      }
      chat.loadOlder();
    }
  }, [chat, targetFoundInList, activeTargetMessageId, jumpTargetId]);

  const jumpToMessage = useCallback(
    (messageId: string) => {
      if (!messageId) return;
      locatedMessageRef.current = null;
      locatePagesRef.current = 0;
      stickToBottom.current = false;
      setJumpTargetId(messageId);
      if (typeof window !== 'undefined' && window.innerWidth < 1180 &&
          (inspectorTab === 'search' || inspectorTab === 'overview')) {
        setInspectorTab(null);
      }
      // 如果目标已经在当前列表里，立即平滑滚动到位（即便重复点击同一条引用）。
      requestAnimationFrame(() => {
        const el = listRef.current?.querySelector<HTMLElement>(
          `[data-message-id="${CSS.escape(messageId)}"]`,
        );
        el?.scrollIntoView({ block: 'center', behavior: 'smooth' });
      });
    },
    [inspectorTab],
  );

  // 监测向上翻阅期间是否有新消息到达（排除 loadOlder 往前拼接历史）。
  useEffect(() => {
    const last = chat.messages.length > 0 ? chat.messages[chat.messages.length - 1] : null;
    const tailKey = last?.key ?? null;
    const prev = prevTailRef.current;

    if (prev.sessionId !== chat.currentId) {
      prevTailRef.current = { sessionId: chat.currentId, tailKey, count: chat.messages.length };
      setUnreadWhileScrolledUp(0);
      return;
    }

    if (tailKey && prev.tailKey && tailKey !== prev.tailKey) {
      const oldIdx = chat.messages.findIndex((m) => m.key === prev.tailKey);
      const added =
        oldIdx >= 0
          ? chat.messages.length - 1 - oldIdx
          : Math.max(1, chat.messages.length - prev.count);
      if (added > 0 && !isNearBottomRef.current) {
        setUnreadWhileScrolledUp((current) => current + added);
      }
    }

    prevTailRef.current = { sessionId: chat.currentId, tailKey, count: chat.messages.length };
  }, [chat.messages, chat.currentId]);

  // 滚动位置维护：向上分页保持锚点，贴底时随流式/新消息滚到底。
  useEffect(() => {
    const node = listRef.current;
    if (!node) return;
    const anchor = scrollAnchor.current;
    if (anchor && chat.messages.length > anchor.count) {
      node.scrollTop = anchor.top + (node.scrollHeight - anchor.height);
      scrollAnchor.current = null;
      const dist = node.scrollHeight - node.scrollTop - node.clientHeight;
      stickToBottom.current = dist < STICK_BOTTOM_THRESHOLD;
      const near = dist < NEAR_BOTTOM_THRESHOLD;
      isNearBottomRef.current = near;
      setIsNearBottom(near);
      return;
    }
    if (!stickToBottom.current) return;
    node.scrollTop = node.scrollHeight;
  }, [chat.messages, chat.activeTurn, chat.live]);

  useEffect(() => {
    if (!editingTitle) return;
    titleInputRef.current?.focus();
    titleInputRef.current?.select();
  }, [editingTitle]);

  useEffect(() => {
    if (!chat.notice) return;
    const timer = window.setTimeout(() => chat.dismissNotice(), 9000);
    return () => window.clearTimeout(timer);
  }, [chat.notice, chat.dismissNotice]);

  useEffect(() => {
    if (!actionToast) return;
    const timer = window.setTimeout(() => setActionToast(null), 3200);
    return () => window.clearTimeout(timer);
  }, [actionToast]);

  const startTitleEdit = () => {
    if (!chat.currentId) return;
    setTitleDraft(heading?.title ?? '');
    setEditingTitleId(chat.currentId);
  };

  const commitTitle = async () => {
    if (!editingTitle || !editingTitleId || savingTitle || (titleRequired && !titleDraft.trim())) return;
    setSavingTitle(true);
    try {
      if (await chat.renameSession(editingTitleId, titleDraft)) {
        setEditingTitleId((current) => (current === editingTitleId ? null : current));
      }
    } finally {
      setSavingTitle(false);
    }
  };

  const closeInspector = useCallback(() => {
    const wasPrompt = inspectorTab === 'prompt';
    const opener = promptOpenerRef.current;
    const scrolledTo = promptScrollRef.current;
    promptOpenerRef.current = null;
    promptScrollRef.current = null;
    setInspectorTab(null);
    setPromptOpenKey(null);
    setPromptMessageId(null);

    if (wasPrompt) {
      /*
       * Prompt 抽屉打开时允许背景滚动，关闭后准确归还打开前的 scrollTop
       * 与触发入口焦点（与原 ChatPage 契约一致）。
       */
      window.setTimeout(() => {
        const list = listRef.current;
        if (list && scrolledTo !== null) list.scrollTop = scrolledTo;
        if (opener?.isConnected) opener.focus();
      }, 0);
    } else {
      inspectorOpenerRef.current?.focus({ preventScroll: true });
    }
  }, [inspectorTab]);

  function replyToInvitation(messageId: string, text: string, passage?: string) {
    if (passage) {
      if (!readerSession || !composer.current) return '请回到原私聊再试。';
      const error = composer.current.insertPassage(readerSession, passage);
      if (error) return error;
    }
    if (inspectorTab) closeInspector();
    setSelectionMode(false);
    setSelectedMessageKeys(new Set());
    setQuoteTarget({ messageId, senderName: personaName, excerpt: buildQuoteExcerpt(text) });
  }

  const toggleInspectorTab = (target: Exclude<InspectorTab, 'prompt'>, opener: HTMLButtonElement) => {
    if (inspectorTab === target) {
      closeInspector();
      return;
    }
    inspectorOpenerRef.current = opener;
    setPromptOpenKey(null);
    setPromptMessageId(null);
    promptOpenerRef.current = null;
    promptScrollRef.current = null;
    setVoiceCallOpen(false);
    setInspectorTab(target);
  };

  const inspectorButton = (target: Exclude<InspectorTab, 'prompt'>, testId: string, icon: React.ReactElement) => (
    <button
      type="button"
      className="chat-titlebar__action"
      data-testid={testId}
      aria-label={inspectorTitles[target]}
      title={target === 'overview' ? '更多 · 会话信息' : inspectorTitles[target]}
      aria-expanded={inspectorTab === target}
      aria-controls={inspectorTab === target ? 'chat-inspector-panel' : undefined}
      disabled={target === 'pov' && (chat.bootstrapping || Boolean(mode && sessionId && chat.currentId !== sessionId))}
      onClick={event => toggleInspectorTab(target, event.currentTarget)}
    >
      {icon}
    </button>
  );

  const togglePrompt = useCallback(
    (message: UiMessage, trigger: HTMLElement) => {
      if (inspectorTab === 'prompt' && promptEntryAction(promptOpenKey, message.key) === 'close') {
        closeInspector();
        return;
      }
      setVoiceCallOpen(false);
      promptOpenerRef.current = trigger;
      promptScrollRef.current = listRef.current?.scrollTop ?? null;
      setPromptOpenKey(message.key);
      setPromptMessageId(message.messageId);
      setInspectorTab('prompt');
    },
    [inspectorTab, closeInspector, promptOpenKey],
  );

  // 自动已读跟随当前网页私聊的可见进度。手动「标为已读」仍可直接操作侧栏。
  const canMarkRead = session !== null && sessionMode(session) === 'agent';
  useEffect(() => {
    const id = chat.currentId;
    if (!canMarkRead || !id || chat.bootstrapping || chat.loadingMessages || !isNearBottom) return;
    const mark = () => chat.markSessionRead(id, 'visible');
    mark();
    document.addEventListener('visibilitychange', mark);
    return () => document.removeEventListener('visibilitychange', mark);
  }, [canMarkRead, chat.currentId, chat.bootstrapping, chat.loadingMessages, chat.messages,
    chat.markSessionRead, isNearBottom, session?.latest_sequence, session?.unread_count]);

  const scrollToBottom = useCallback(() => {
    const node = listRef.current;
    stickToBottom.current = true;
    isNearBottomRef.current = true;
    setIsNearBottom(true);
    setUnreadWhileScrolledUp(0);
    if (!node) return;
    if (typeof node.scrollTo === 'function') {
      node.scrollTo({ top: node.scrollHeight, behavior: 'smooth' });
    } else {
      node.scrollTop = node.scrollHeight;
    }
  }, []);

  const handleSend = useCallback(
    (text: string, options?: SendTurnOptions, onDelivery?: Parameters<typeof chat.send>[2]) => {
      stickToBottom.current = true;
      isNearBottomRef.current = true;
      setIsNearBottom(true);
      setUnreadWhileScrolledUp(0);
      if (videoReview.id && !options?.voiceCall && text.trim()) {
        chat.send(text, { ...options, videoObservationId: videoReview.id });
        videoReview.remove();
      } else {
        if (onDelivery) chat.send(text, options, onDelivery);
        else chat.send(text, options);
      }
    },
    [chat, videoReview],
  );

  const handleLoadOlder = useCallback(() => {
    const node = listRef.current;
    if (node) {
      scrollAnchor.current = {
        height: node.scrollHeight,
        top: node.scrollTop,
        count: chat.messages.length,
      };
    }
    chat.loadOlder();
  }, [chat]);

  const enterSelectionMode = useCallback((initialKey: string) => {
    setQuoteTarget(null);
    setSelectionMode(true);
    setSelectedMessageKeys(new Set([initialKey]));
  }, []);

  const toggleSelectMessage = useCallback((key: string) => {
    setSelectedMessageKeys((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  const exitSelectionMode = useCallback(() => {
    setSelectionMode(false);
    setSelectedMessageKeys(new Set());
  }, []);

  const handleBatchCopy = useCallback(async () => {
    const chosen = chat.messages.filter((m) => selectedMessageKeys.has(m.key));
    if (chosen.length === 0) return;
    const formatted = chosen
      .map((m) => {
        const who =
          m.role === 'actor'
            ? personaName
            : speakerLabel(m, variant)?.name ?? (user.display_name || '我');
        const clock = formatClock(m.createdAt);
        const { body } = parseQuotedMessageText(bubbleText(m.text));
        const content = body.trim() || bubbleText(m.text).trim() || '（空消息）';
        return `${who}${clock ? ` (${clock})` : ''}:\n${content}`;
      })
      .join('\n\n');
    const ok = await copyPlainText(formatted);
    setActionToast(
      ok
        ? { kind: 'info', text: `已合并复制 ${chosen.length} 条消息` }
        : { kind: 'error', text: '复制失败，请检查剪贴板权限' },
    );
    exitSelectionMode();
  }, [chat.messages, selectedMessageKeys, personaName, variant, user.display_name, exitSelectionMode]);

  const handleBatchPin = useCallback(async () => {
    if (!session || !canBatchPin) return;
    const targets = chat.messages.filter(
      (m) =>
        selectedMessageKeys.has(m.key)
        && m.messageId
        && m.state === 'completed'
        && m.text.trim().length > 0,
    );
    if (targets.length === 0) {
      setActionToast({ kind: 'info', text: '选中的消息里没有可固定到记忆库的记录' });
      exitSelectionMode();
      return;
    }
    const results = await Promise.allSettled(
      targets.map((m) => api.pinMemoryMessage(session.session_id, m.messageId!)),
    );
    const succeeded = results.filter((r) => r.status === 'fulfilled').length;
    const failed = results.length - succeeded;
    setActionToast(
      failed === 0
        ? { kind: 'info', text: `已将 ${succeeded} 条消息固定到记忆库` }
        : { kind: 'error', text: `已固定 ${succeeded} 条，${failed} 条失败` },
    );
    exitSelectionMode();
  }, [session, canBatchPin, chat.messages, selectedMessageKeys, exitSelectionMode]);

  const meta = [
    heading ? heading.badge : null,
    summary ? '群汇总' : session?.group_id ? '原窗口' : session ? `${session.message_count} 条消息` : null,
  ].filter(Boolean);

  const showScrollPill =
    !chat.bootstrapping
    && chat.messages.length > 0
    && (!isNearBottom || unreadWhileScrolledUp > 0);

  const titleAvatarKind = session?.contact_unavailable
    ? 'unavailable'
    : heading?.kind ?? 'web';
  const titleAvatarText = heading?.kind === 'web'
    ? avatarInitial(personaName)
    : avatarInitial(heading?.title ?? '对');
  const titleAvatarTone = avatarTone(session?.peer_id || session?.session_id || heading?.title);

  return (
    <div className="chat-layout">
      {clientMounted ? <PersonaNameSync onChange={setPersonaName} /> : null}
      <SessionSidebar
        sessions={sidebarRows}
        currentId={selectedGroup?.session_id ?? chat.currentId}
        open={sidebarOpen}
        user={user}
        onClose={onCloseSidebar}
        onSelect={chat.selectSession}
        onCreate={platform ? undefined : () => {
          onCloseSidebar();
          chat.createSession();
        }}
        onRename={chat.renameSession}
        onPin={chat.pinSession}
        onMove={chat.moveSession}
        unreadBySession={chat.unreadBySession}
        lastPreviewBySession={chat.lastPreviewBySession}
        currentTyping={typingVisible}
        onArchive={chat.archiveSession}
        onUnarchive={chat.unarchiveSession}
        onMarkRead={chat.markSessionRead}
      />

      <section className="chat-main" aria-label="对话">
        <header className="chat-titlebar">
          {editingTitle ? (
            <form
              className="chat-titlebar__edit"
              onSubmit={(event) => {
                event.preventDefault();
                void commitTitle();
              }}
            >
              <input
                ref={titleInputRef}
                value={titleDraft}
                maxLength={60}
                aria-label="会话名称"
                placeholder={titleRequired ? undefined : '使用渠道名称'}
                disabled={savingTitle}
                onChange={(event) => setTitleDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Escape') setEditingTitleId(null);
                }}
              />
              <button
                type="submit"
                className="button button--small button--primary"
                disabled={savingTitle || (titleRequired && !titleDraft.trim())}
              >
                保存
              </button>
              <button
                type="button"
                className="button button--small"
                onClick={() => setEditingTitleId(null)}
              >
                取消
              </button>
            </form>
          ) : (
            <div className="chat-titlebar__identity">
              {heading ? (
                <span
                  className="chat-titlebar__avatar"
                  data-kind={titleAvatarKind}
                  data-tone={titleAvatarTone}
                  aria-hidden="true"
                >
                  <PlatformAvatar url={session?.avatar_url} fallback={titleAvatarText} />
                </span>
              ) : null}
              <div className="chat-titlebar__titles">
                <h1 className="chat-titlebar__title" data-testid="session-title" title={heading?.title}>
                  {heading?.title ?? (platform ? '平台会话' : '和 Ling 聊')}
                </h1>
                <p className="chat-titlebar__sub">
                  {!summary && platform && session?.sending_account && (session.group_id || chat.sessions.some((item) =>
                    item.session_id !== session.session_id && item.sending_account &&
                    item.sending_account !== session.sending_account)) ? (
                    <span className="chat-titlebar__stat">账号 {session.sending_account}</span>
                  ) : null}
                  {meta.map((item) => (
                    <span key={item} className="chat-titlebar__stat">
                      {item}
                    </span>
                  ))}
                  {session?.archived ? (
                    <span className="chat-titlebar__stat chat-titlebar__stat--archived">已归档</span>
                  ) : null}
                  {busy && !platform ? (
                    <span className="chat-titlebar__stat chat-titlebar__stat--busy" data-testid="generating-badge">
                      {elapsed ? `${progressLabel} · 已等待 ${elapsed}` : `${progressLabel}…`}
                    </span>
                  ) : null}
                </p>
              </div>
            </div>
          )}

          {!editingTitle && (
            <div className="chat-titlebar__actions" role="group" aria-label="会话工具">
              {canCall && (
                <button
                  type="button"
                  className="chat-titlebar__action"
                  data-testid="voice-call-toggle"
                  aria-label="语音通话"
                  title="语音通话"
                  onClick={() => {
                    if (inspectorTab !== null) closeInspector();
                    setVoiceCallOpen(true);
                  }}
                >
                  <PhoneIcon />
                </button>
              )}
              {!summary && session && inspectorButton('search', 'chat-search-toggle', <SearchIcon />)}
              {!summary && promptEnabled && !noPlatformSession && inspectorButton('pov', 'chat-pov-toggle', <EyeIcon />)}
              {!summary && canEditPolicy && inspectorButton('settings', 'session-settings-toggle', <SettingsIcon size={19} />)}
              {!summary && heading && inspectorButton('overview', 'chat-overview-toggle', <MoreIcon />)}
            </div>
          )}
        </header>

        <div
          className="chat-main__body"
          data-inspector-open={inspectorTab !== null && inspectorTab !== 'prompt' ? 'true' : undefined}
        >
          <div className="chat-main__content">
          {chat.loadError ? (
            <div className="load-error" role="alert">
              <div className="load-error__head">
                <AlertIcon />
                <strong>{chat.loadError.reason}</strong>
              </div>
              {chat.loadError.hint ? <p>{chat.loadError.hint}</p> : null}
              {chat.loadError.detail ? <p className="load-error__detail">{chat.loadError.detail}</p> : null}
              <button
                type="button"
                className="button button--small"
                onClick={() => {
                  chat.reloadSessions();
                  chat.reloadMessages();
                }}
              >
                重新读取
              </button>
            </div>
          ) : null}

          {speaker !== null && !summary && !chat.bootstrapping && !chat.loadError ? (
            <div className="messages__empty" role="status">
              <p className="messages__empty-title">这条群发言链接已失效</p>
              <p className="messages__empty-text">群来源已变更，请从<a href="/relationships">人物名册</a>重新选择。</p>
            </div>
          ) : summary && groupId ? (
            <GroupTimeline key={JSON.stringify([groupId, speaker])} id={groupId} speaker={speaker}
              session={summary} operator={operator} owner={user.role === 'owner'}
              density={density} onRefresh={chat.reloadSessions} openSettings={onOpenSettings}
              preview={(src, alt, signal?: AbortSignal) => setLightboxImage({ src, alt, signal })} />
          ) : <>
          {!groupId && session?.group_id && (
            <div className="group-line__info">
              <button type="button" className="ghost-button" onClick={() =>
                navigate(groupPath(selectedGroup?.session_id ?? session.session_id, session.group_id!))}>
                查看全群记录与来源
              </button>
              {session.group_paused && <span>本群已暂停自动参与</span>}
            </div>
          )}
          {activeTargetMessageId && chat.currentId ? (
            <div className="chat-locate-bar" role="status" data-testid="chat-locate-bar">
              <span>
                {targetFoundInList
                  ? urlTargetMessageId && !jumpTargetId
                    ? '已定位到记忆来源消息'
                    : '已定位到目标消息'
                  : chat.loadingMessages || chat.loadingOlder
                    ? '正在历史记录中定位消息…'
                    : '未在当前加载的记录中找到该消息'}
              </span>
              <div className="chat-locate-bar__actions">
                {!targetFoundInList && chat.hasMoreHistory && !chat.loadingOlder ? (
                  <button
                    type="button"
                    className="button button--small"
                    onClick={handleLoadOlder}
                  >
                    继续读取更早
                  </button>
                ) : null}
                <button
                  type="button"
                  className="ghost-button"
                  onClick={() => {
                    if (jumpTargetId) {
                      setJumpTargetId(null);
                    } else {
                      navigate(routePath({ name: 'chat', sessionId: chat.currentId }), { replace: true });
                    }
                  }}
                >
                  清除定位
                </button>
              </div>
            </div>
          ) : null}

          <div
            className="messages"
            data-prompt-open={inspectorTab === 'prompt' ? 'true' : undefined}
            data-inspector-open={inspectorTab !== null && inspectorTab !== 'prompt' ? 'true' : undefined}
            ref={listRef}
            data-testid="message-scroll"
            onScroll={(event) => {
              const node = event.currentTarget;
              const distFromBottom = node.scrollHeight - node.scrollTop - node.clientHeight;
              stickToBottom.current = distFromBottom < STICK_BOTTOM_THRESHOLD;
              const near = distFromBottom < NEAR_BOTTOM_THRESHOLD;
              if (near !== isNearBottomRef.current) {
                isNearBottomRef.current = near;
                setIsNearBottom(near);
              }
              if (near && unreadWhileScrolledUp > 0) {
                setUnreadWhileScrolledUp(0);
              }
              // 滚到顶（留 4px 余量）自动取更早一页。
              if (node.scrollTop <= 4 && chat.hasMoreHistory && !chat.loadingOlder) {
                scrollAnchor.current = {
                  height: node.scrollHeight,
                  top: node.scrollTop,
                  count: chat.messages.length,
                };
                chat.loadOlder();
              }
            }}
          >
            {chat.bootstrapping ? (
              <div className="messages__placeholder">
                <span className="spinner" aria-hidden="true" />
                正在读取会话…
              </div>
            ) : noPlatformSession ? (
              chat.loadError ? null : (
                <div className="messages__empty" role="status">
                  <p className="messages__empty-title">{chat.sessions.length ? '请选择会话' : '暂无平台会话'}</p>
                  <p className="messages__empty-text">{chat.sessions.length
                    ? '从会话列表选择要查看的好友或群聊。'
                    : '接入的平台收到消息后，会话会出现在这里。'}</p>
                  <p className="messages__empty-text">想和 Ling 私聊，点顶部的「聊天」。</p>
                </div>
              )
            ) : (
              <MessageList
                messages={chat.messages}
                typing={chat.typing}
                onTypingProgress={followTyping}
                onTypingChange={setTypingVisible}
                actorAvatarUrl={platform ? session?.actor_avatar_url : null}
                receiveOnly={Boolean(session?.receive_only)}
                activeTurn={chat.activeTurn}
                live={chat.live}
                loading={chat.loadingMessages}
                loadingOlder={chat.loadingOlder}
                hasMoreHistory={chat.hasMoreHistory}
                onLoadOlder={handleLoadOlder}
                variant={variant}
                density={density}
                onRetry={chat.retry}
                onResend={chat.resend}
                onStop={() => void chat.stop()}
                onOpenSettings={onOpenSettings}
                promptEnabled={promptEnabled}
                canViewVoiceTranscript={user.role === 'owner' || user.role === 'admin'}
                promptOpenKey={inspectorTab === 'prompt' ? promptOpenKey : null}
                highlightMessageId={activeTargetMessageId}
                onOpenPrompt={togglePrompt}
                onPinMessage={
                  session && !session.archived && !session.receive_only
                    ? (id) => api.pinMemoryMessage(session.session_id, id)
                    : undefined
                }
                onInspectMessage={operator && platform && session && !session.receive_only
                  ? id => navigate('/logs?view=messages&message_id=' + encodeURIComponent(id)) : undefined}
                onShareMessage={user.role === 'owner' && session && !session.archived && !session.receive_only ? setShareMessage : undefined}
                renderInvitation={message => {
                  const entry = invitationFor(message);
                  return readerSession && entry ? <SavedResults key={readerSession + ':' + (entry.grant ?? entry.invitation)}
                    session={readerSession} direct={entry} onReply={replyToInvitation} onJumpToMessage={jumpToMessage} /> : null;
                }}
                onReplyMessage={
                  session && !session.archived && !session.receive_only
                    ? (quote) => {
                        setSelectionMode(false);
                        setSelectedMessageKeys(new Set());
                        setQuoteTarget(quote);
                      }
                    : undefined
                }
                onJumpToMessage={jumpToMessage}
                onPreviewImage={(src, alt, signal?: AbortSignal) => setLightboxImage({ src, alt, signal })}
                onToggleReaction={
                  session && !session.archived && !session.receive_only
                    ? (messageId, emoji) => {
                        void chat.toggleReaction(messageId, emoji);
                      }
                    : undefined
                }
                selectionMode={selectionMode}
                selectedMessageKeys={selectedMessageKeys}
                onEnterSelectionMode={enterSelectionMode}
                onToggleSelectMessage={toggleSelectMessage}
                recallProposals={chat.recallProposals}
                recallUnavailable={chat.recallProposalsUnavailable}
                onReloadRecall={chat.reloadRecallProposals}
                onConfirmRecall={chat.confirmRecall}
                onDeclineRecall={chat.declineRecall}
                voices={chat.voices}
                onVoicePlayed={chat.noteVoicePlayed}
                onRefreshVoiceUrl={chat.refreshVoiceUrl}
              />
            )}
          </div>

          {showScrollPill ? (
            <div className="chat-scroll-anchor">
              <button
                type="button"
                className={`chat-scroll-bottom${unreadWhileScrolledUp > 0 ? ' chat-scroll-bottom--unread' : ''}`}
                data-testid="scroll-to-bottom"
                aria-label={unreadWhileScrolledUp > 0 ? `查看 ${unreadWhileScrolledUp} 条新消息` : '回到底部'}
                onClick={scrollToBottom}
              >
                {unreadWhileScrolledUp > 0 ? `↓ ${unreadWhileScrolledUp} 条新消息` : '↓ 回到底部'}
              </button>
            </div>
          ) : null}

          {!selectionMode && videoReview.chip}
          {noPlatformSession ? null : session?.receive_only && !selectionMode ? (
            <p className="chat-receive-only" role="status">仅接收和查看，本会话不会回复 QQ 消息。</p>
          ) : sendUnavailable && !session?.archived && !selectionMode ? (
            <p className="chat-receive-only" role="status">{sendUnavailable}</p>
          ) : (
            <Composer
              ref={composer}
              platform={platform}
              destinationHint={destinationHint}
              busy={busy}
              stopping={stopping}
              checking={checking}
              disabled={videoReview.pending || !chat.currentId || chat.bootstrapping || Boolean(mode && chat.currentId !== sessionId)}
              sessionId={chat.currentId}
              onSend={handleSend}
              onStop={() => void chat.stop()}
              onAttached={() => {
                chat.reloadMessages();
                chat.reloadSessions();
              }}
              quoteTarget={quoteTarget}
              onCancelQuote={() => setQuoteTarget(null)}
              onRestoreQuote={setQuoteTarget}
              onPreviewImage={(src, alt, signal?: AbortSignal) => setLightboxImage({ src, alt, signal })}
              archived={Boolean(session?.archived)}
              onUnarchive={
                session
                  ? () => void chat.unarchiveSession(session.session_id)
                  : undefined
              }
              selectionBar={
                selectionMode
                  ? {
                      count: selectedMessageKeys.size,
                      canBatchPin,
                      onBatchCopy: () => void handleBatchCopy(),
                      onBatchPin: () => void handleBatchPin(),
                      onCancel: exitSelectionMode,
                    }
                  : null
              }
            />
          )}

          </>}
          {voiceEligible && voiceCallOpen && session && <RoleCallDialog
            key={session.session_id}
            session={session.session_id}
            profile={roleCall}
            local={localSpeech}
            onRefresh={() => { chat.reloadMessages(); chat.reloadSessions(); }}
            nativeOwner={voiceEligible}
            open
            busy={busy}
            lastReplyText={latestActorMessage?.text || ''}
            onSendText={(text) => handleSend(text, { voiceCall: true })}
            onInterrupt={() => chat.stop()}
            onOpenModelSettings={() => {
              setVoiceCallOpen(false);
              navigate('/settings/model');
            }}
            onClose={() => setVoiceCallOpen(false)}
          />}

          {chat.notice ? (
            <div className={`toast toast--${chat.notice.kind}`} role="status">
              <div className="toast__body">
                <strong>{chat.notice.text}</strong>
                {chat.notice.detail ? <span>{chat.notice.detail}</span> : null}
              </div>
              <button
                type="button"
                className="toast__close"
                onClick={chat.dismissNotice}
                aria-label="关闭提示"
              >
                ×
              </button>
            </div>
          ) : actionToast ? (
            <div className={`toast toast--${actionToast.kind}`} role="status" data-testid="chat-action-toast">
              <div className="toast__body">
                <strong>{actionToast.text}</strong>
              </div>
              <button
                type="button"
                className="toast__close"
                onClick={() => setActionToast(null)}
                aria-label="关闭提示"
              >
                ×
              </button>
            </div>
          ) : null}
          </div>

          <ChatInspectorDrawer
            tab={inspectorTab}
            avatarText={titleAvatarText}
            onRename={renamable ? () => {
              closeInspector();
              startTitleEdit();
            } : undefined}
            onPinSession={renamable && !session?.archived && !session?.current_session_id
              ? (id, pinned) => {
                  chat.dismissNotice();
                  return chat.pinSession(id, pinned);
                }
              : undefined}
            overviewActions={session && (
              <>
                {user.role === 'owner' && session.channel === 'onebot' && !session.archived &&
                  !session.current_session_id && <QQHistory key={session.session_id} id={session.session_id}
                    onRefresh={() => { chat.reloadMessages(); chat.reloadSessions(); }} />}
                {readerSession && <SavedResults key={readerSession} session={readerSession} onReply={replyToInvitation}
                  onJumpToMessage={jumpToMessage} />}
                {session.current_session_id ? (
                  <button type="button" className="ghost-button"
                    onClick={() => chat.selectSession(session.current_session_id!)}>
                    返回当前会话
                  </button>
                ) : session.historical_session_ids?.length ? (
                  <details>
                    <summary>旧记录</summary>
                    {session.historical_session_ids.map((id, index) => (
                      <button key={id} type="button" className="ghost-button" onClick={() => chat.selectSession(id)}>
                        记录 {index + 1}
                      </button>
                    ))}
                  </details>
                ) : null}
              </>
            )}
            onClose={closeInspector}
            session={session}
            heading={heading}
            variant={variant}
            user={user}
            messages={chat.messages}
            latestActorMessage={latestActorMessage}
            hasMoreHistory={chat.hasMoreHistory}
            loadingOlder={chat.loadingOlder}
            onLoadOlder={handleLoadOlder}
            onJumpToMessage={jumpToMessage}
            canEditPolicy={canEditPolicy}
            groupReplyLimit={heading?.kind === 'group' ? session?.group_reply_max_parts ?? null : undefined}
            onebotDeferred={Boolean(session && !session.archived && supportsOneBotDeferred(session))}
            allowWorldbook={Boolean(
              session && !session.receive_only && session.channel === 'web' && heading?.kind !== 'group',
            )}
            accessTarget={
              session && (heading?.kind === 'group' || heading?.kind === 'private') && session.peer_id
                ? { kind: heading.kind, id: session.peer_id }
                : undefined
            }
            onGroupReplyLimitSaved={chat.reloadSessions}
            promptEnabled={promptEnabled}
            promptMessageId={promptMessageId}
            onOpenPromptForMessage={togglePrompt}
            density={density}
            onDensityChange={handleDensityChange}
            onArchiveSession={chat.archiveSession}
            onUnarchiveSession={chat.unarchiveSession}
          />
        </div>
      </section>

      {shareMessage && session && <ShareMessageDialog source={session} message={shareMessage} close={() => setShareMessage(null)} />}
      <ImageLightbox
        image={lightboxImage}
        onClose={() => setLightboxImage(null)}
      />
    </div>
  );
}
