// @vitest-environment jsdom
/**
 * Phase 1 IM 升级验收测试（依据 pre-implementation acceptance_checklist.md 编写）。
 *
 * 覆盖：
 * 1. SessionSidebar：搜索、渠道筛选胶囊（及空分类隐藏）、未读徽标、最后摘要、右键菜单、归档与外部键不泄漏。
 * 2. MessageList & QuoteBlock：时间分割线阈值、同人连续分组、引用编解码与点击回跳、右键菜单角色裁剪、多选模式与紧凑度。
 * 3. Composer & EmojiStickerPanel：粘贴/拖拽上传图片与缩略图预览/释放、引用条与 Esc 取消、表情/表情包面板互斥切换、
 *    归档与 receive_only 保护、中文 IME 回车防护、多选操作条。
 * 4. ChatPage & ChatInspectorDrawer & ImageLightbox：统一右侧抽屉单实例切换、切会话状态复位、
 *    PromptDrawer 滚动位置与焦点恢复、回到底部与未读新消息胶囊、图片灯箱开关。
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatPage } from './components/ChatPage';
import { Composer } from './components/Composer';
import { MessageList, shouldShowTimeDivider } from './components/MessageList';
import { SessionSidebar } from './components/SessionSidebar';
import { ImageLightbox } from './components/chat/ImageLightbox';
import { InChatSearchPanel } from './components/chat/InChatSearchPanel';
import {
  formatQuotedMessageText,
  parseQuotedMessageText,
  type QuoteReference,
} from './components/chat/QuoteBlock';
import type { SessionRecord, UserInfo } from './types';
import type { UiMessage } from './useChat';

vi.mock('./personaName', () => ({ usePersonaName: () => '灵' }));

const OWNER: UserInfo = {
  id: 'u-owner',
  username: 'deploy',
  role: 'owner',
  subject_id: 'subject-owner',
  display_name: '主人',
};

const GROUP_KEY = 'onebot-default:group:100200400';

function makeSession(patch: Partial<SessionRecord> & { session_id: string }): SessionRecord {
  return {
    schema_version: 'v1',
    actor_id: 'actor_ling',
    subject_id: 'subject-owner',
    window_id: patch.session_id,
    title: '新的对话',
    created_at: '2026-12-05T08:00:00Z',
    updated_at: '2026-12-06T12:00:00Z',
    message_count: 10,
    archived: false,
    channel: 'web',
    ...patch,
  };
}

function makeMessage(patch: Partial<UiMessage> & { key: string }): UiMessage {
  const { key, ...rest } = patch;
  return {
    key,
    messageId: key,
    turnId: 'turn-1',
    clientTurnId: null,
    role: 'user',
    system: false,
    text: '你好',
    state: 'completed',
    createdAt: '2026-12-06T10:00:00Z',
    modelLabel: null,
    errorCode: null,
    errorMessage: null,
    errorDetail: null,
    errorTraceId: null,
    retriable: false,
    local: false,
    attempt: 1,
    silenceReason: null,
    senderName: null,
    senderId: null,
    recalledAt: null,
    recalledByActor: false,
    sequence: 1,
    ...rest,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

beforeEach(() => {
  window.localStorage.clear();
  window.history.replaceState(null, '', '/');
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = vi.fn();
  }
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/* ---------------------------------------------------------- 1. SessionSidebar */

describe('SessionSidebar IM 升级', () => {
  const sessions: SessionRecord[] = [
    makeSession({
      session_id: 'g1',
      title: GROUP_KEY,
      display_name: '阿懒的家',
      channel: 'onebot-default',
      peer_id: '100200400',
      pinned: true,
      message_count: 42,
      unread_count: 3,
    }),
    makeSession({
      session_id: 'w1',
      title: '深夜聊天',
      display_name: '深夜聊天',
      channel: 'web',
      message_count: 7,
    }),
    makeSession({
      session_id: 'p1',
      title: 'onebot-default:private:100200300',
      display_name: '阿岚',
      channel: 'onebot-default',
      peer_id: '100200300',
      message_count: 15,
    }),
  ];

  it('支持按群号/名称搜索，并且主行不泄漏原始外部键', () => {
    render(
      <SessionSidebar
        sessions={sessions}
        currentId="w1"
        open={true}
        user={OWNER}
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={async () => true}
        onPin={async () => undefined}
        onMove={async () => undefined}
        unreadBySession={{ g1: 9, p1: 4, w1: 0 }}
        lastPreviewBySession={{ g1: '今晚开会吗？' }}
      />,
    );

    // 外部键不泄漏
    expect(document.body.textContent).not.toContain(GROUP_KEY);
    // 展示最后摘要与未读角标（0 不显示）
    expect(screen.getByText('今晚开会吗？')).toBeTruthy();
    // 平台只用 Ling 的未读数。即使本地有旧计数，服务端没报的会话也不补角标。
    expect(screen.getAllByTestId('session-unread-badge').map((el) => el.textContent)).toEqual(['3']);

    const search = screen.getByTestId('session-search-input') as HTMLInputElement;
    fireEvent.change(search, { target: { value: '100200400' } });
    expect(screen.getByText('阿懒的家')).toBeTruthy();
    expect(screen.queryByText('深夜聊天')).toBeNull();
    expect(screen.queryByText('阿岚')).toBeNull();

    // 清空恢复全部
    fireEvent.change(search, { target: { value: '' } });
    expect(screen.getByText('深夜聊天')).toBeTruthy();
    expect(screen.getByText('阿岚')).toBeTruthy();
  });

  it('渠道筛选胶囊按存在类型显示，无群/私聊时自动隐藏', () => {
    const { rerender } = render(
      <SessionSidebar
        sessions={sessions}
        currentId="w1"
        open={true}
        user={OWNER}
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={async () => true}
        onPin={async () => undefined}
        onMove={async () => undefined}
      />,
    );

    const groupPill = screen.getByTestId('session-filter-group');
    fireEvent.click(groupPill);
    expect(screen.getByText('阿懒的家')).toBeTruthy();
    expect(screen.queryByText('深夜聊天')).toBeNull();
    expect(screen.queryByText('阿岚')).toBeNull();

    // 仅剩网页会话时，“群”与“私聊”胶囊隐藏，“全部”保留
    rerender(
      <SessionSidebar
        sessions={[sessions[1]!]}
        currentId="w1"
        open={true}
        user={OWNER}
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={async () => true}
        onPin={async () => undefined}
        onMove={async () => undefined}
      />,
    );
    expect(screen.queryByTestId('session-filter-group')).toBeNull();
    expect(screen.queryByTestId('session-filter-private')).toBeNull();
    expect(screen.getByTestId('session-filter-all')).toBeTruthy();
  });

  it('仅网页会话支持手动标为已读，平台会话可归档或关闭菜单', async () => {
    const onMarkRead = vi.fn();
    const onArchive = vi.fn(async () => undefined);
    vi.spyOn(window, 'confirm').mockReturnValue(true);

    render(
      <SessionSidebar
        sessions={sessions}
        currentId="w1"
        open={true}
        user={OWNER}
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={async () => true}
        onPin={async () => undefined}
        onMove={async () => undefined}
        unreadBySession={{ w1: 2 }}
        onMarkRead={onMarkRead}
        onArchive={onArchive}
      />,
    );

    const rowTarget = screen.getByText('阿懒的家').closest('li') ?? screen.getByText('阿懒的家');
    fireEvent.contextMenu(rowTarget, { clientX: 120, clientY: 160 });

    const menu = screen.getByRole('menu');
    expect(within(menu).getByRole('menuitem', { name: /归档/ })).toBeTruthy();
    expect(within(menu).queryByRole('menuitem', { name: /已读/ })).toBeNull();

    // 长按松手发出的兼容鼠标事件不能关菜单，下一次真正的外部点击才关。
    fireEvent.mouseDown(rowTarget);
    expect(screen.getByRole('menu')).toBeTruthy();
    fireEvent.pointerDown(rowTarget);
    expect(screen.queryByRole('menu')).toBeNull();
    fireEvent.contextMenu(rowTarget, { clientX: 120, clientY: 160 });

    // Escape 关闭菜单
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByRole('menu')).toBeNull();
    });

    // 同一列表中，网页会话保留手动已读。
    fireEvent.contextMenu(screen.getByText('深夜聊天'), { clientX: 120, clientY: 160 });
    const markReadItem = within(screen.getByRole('menu')).getByRole('menuitem', { name: /已读/ });
    fireEvent.click(markReadItem);
    expect(onMarkRead).toHaveBeenCalledWith('w1');

    // 再次右键 -> 归档（兼容二次确认按钮或 window.confirm）
    fireEvent.contextMenu(rowTarget, { clientX: 120, clientY: 160 });
    const archiveItem = within(screen.getByRole('menu')).getByRole('menuitem', { name: /归档/ });
    fireEvent.click(archiveItem);

    if (onArchive.mock.calls.length === 0) {
      const confirmBtn = screen.queryByRole('button', { name: /确认归档|确定|确认/ });
      if (confirmBtn) fireEvent.click(confirmBtn);
    }
    await waitFor(() => {
      expect(onArchive).toHaveBeenCalledWith('g1');
    });
  });
});

/* ---------------------------------------------------------- 2. MessageList & QuoteBlock */

describe('MessageList 与 QuoteBlock IM 升级', () => {
  it('shouldShowTimeDivider 按 5 分钟阈值与跨自然日判断', () => {
    expect(shouldShowTimeDivider(null, '2026-12-06T10:00:00Z')).toBe(true);
    expect(shouldShowTimeDivider('2026-12-06T10:00:00Z', '2026-12-06T10:02:00Z')).toBe(false);
    expect(shouldShowTimeDivider('2026-12-06T10:00:00Z', '2026-12-06T10:05:00Z')).toBe(true);
    expect(shouldShowTimeDivider(new Date(2026, 11, 5, 23, 59).toISOString(), new Date(2026, 11, 6, 0, 1).toISOString())).toBe(true);
  });

  it('formatQuotedMessageText / parseQuotedMessageText 编解码往返与普通文本隔离', () => {
    const ref: QuoteReference = {
      messageId: 'msg-42',
      senderName: '灵|角色',
      excerpt: '第一行\n第二行',
    };
    const formatted = formatQuotedMessageText(ref, '收到，马上看');
    const parsed = parseQuotedMessageText(formatted);
    expect(parsed.quote).not.toBeNull();
    expect(parsed.quote?.messageId).toBe('msg-42');
    expect(parsed.quote?.senderName).not.toContain('|');
    expect(parsed.quote?.excerpt).not.toContain('\n');
    expect(parsed.body).toBe('收到，马上看');

    const plain = parseQuotedMessageText('普通正文内容');
    expect(plain.quote).toBeNull();
    expect(plain.body).toBe('普通正文内容');
  });

  it('渲染时间分割线、连续消息分组、引用块跳转、右键菜单角色裁剪与多选', () => {
    const onJumpToMessage = vi.fn();
    const onReplyMessage = vi.fn();
    const onPinMessage = vi.fn(async () => ({ memory_id: 'mem-1', pinned: true }));
    const onInspectMessage = vi.fn();
    const onOpenPrompt = vi.fn();
    const onEnterSelectionMode = vi.fn();
    const onToggleSelectMessage = vi.fn();

    const quotedText = formatQuotedMessageText(
      { messageId: 'm1', senderName: '主人', excerpt: '早安' },
      '早安呀！',
    );

    const msgs: UiMessage[] = [
      makeMessage({
        key: 'm1',
        messageId: 'm1',
        role: 'user',
        text: '早安',
        createdAt: '2026-12-06T10:00:00Z',
        sequence: 1,
      }),
      makeMessage({
        key: 'm2',
        messageId: 'm2',
        role: 'user',
        text: '今天天气真好',
        createdAt: '2026-12-06T10:01:30Z',
        sequence: 2,
      }),
      makeMessage({
        key: 'm3',
        messageId: 'm3',
        role: 'actor',
        text: quotedText, recallState: 'expired',
        createdAt: '2026-12-06T10:09:00Z',
        sequence: 3,
      }),
    ];

    const { container, rerender } = render(
      <MessageList
        messages={msgs}
        activeTurn={null}
        live={null}
        loading={false}
        loadingOlder={false}
        hasMoreHistory={false}
        onLoadOlder={() => undefined}
        onRetry={() => undefined}
        onResend={() => undefined}
        onStop={() => undefined}
        onOpenSettings={() => undefined}
        variant="web"
        promptEnabled={true}
        onInspectMessage={onInspectMessage}
        onOpenPrompt={onOpenPrompt}
        onPinMessage={onPinMessage}
        onJumpToMessage={onJumpToMessage}
        onReplyMessage={onReplyMessage}
        onEnterSelectionMode={onEnterSelectionMode}
        onToggleSelectMessage={onToggleSelectMessage}
        density="compact"
      />,
    );

    // 紧凑度类生效
    expect(container.querySelector('.messages__list--compact')).toBeTruthy();

    // m1 与 m3 前各有时间分割线，m2（间隔 1.5 分钟）没有
    expect(screen.getAllByTestId('time-divider')).toHaveLength(2);

    // m2 同发送者连续消息带分组类；m3 不带
    const m2Node = container.querySelector('[data-message-id="m2"]');
    const m3Node = container.querySelector('[data-message-id="m3"]');
    expect(m2Node?.className).toContain('message--grouped');
    expect(m3Node?.className ?? '').not.toContain('message--grouped');
    expect(m3Node?.textContent).toContain('平台拒绝撤回');
    expect(m3Node?.textContent).not.toContain('撤回结果未确认');

    // 引用块渲染正常且不泄漏原始标记，点击可跳转
    expect(document.body.textContent).not.toContain('[quote:m1');
    const quoteTrigger = within(m3Node as HTMLElement).getByRole('button', { name: /早安/ });
    fireEvent.click(quoteTrigger);
    expect(onJumpToMessage).toHaveBeenCalledWith('m1');

    // 右键 actor 消息：出现引用回复、记住这条、查看这次视野、多选
    const actorBubble = (m3Node as HTMLElement).querySelector('.message__bubble') ?? (m3Node as HTMLElement);
    fireEvent.contextMenu(actorBubble, { clientX: 200, clientY: 200 });
    fireEvent.click(screen.getByRole('menuitem', { name: '排查这条消息' }));
    expect(onInspectMessage).toHaveBeenCalledWith('m3');
    fireEvent.contextMenu(actorBubble, { clientX: 200, clientY: 200 });
    const actorMenu = screen.getByRole('menu');
    expect(within(actorMenu).getByRole('menuitem', { name: /查看.*视野|看到了什么/ })).toBeTruthy();
    expect(within(actorMenu).getByRole('menuitem', { name: /记住/ })).toBeTruthy();
    fireEvent.click(within(actorMenu).getByRole('menuitem', { name: /引用|回复/ }));
    expect(onReplyMessage).toHaveBeenCalledTimes(1);

    // 切到群聊 + 多选模式：不出现记住这条，且每条非系统消息出现复选框
    rerender(
      <MessageList
        messages={msgs}
        activeTurn={null}
        live={null}
        loading={false}
        loadingOlder={false}
        hasMoreHistory={false}
        onLoadOlder={() => undefined}
        onRetry={() => undefined}
        onResend={() => undefined}
        onStop={() => undefined}
        onOpenSettings={() => undefined}
        variant="group"
        promptEnabled={false}
        onOpenPrompt={onOpenPrompt}
        onPinMessage={onPinMessage}
        selectionMode={true}
        selectedMessageKeys={new Set(['m1'])}
        onToggleSelectMessage={onToggleSelectMessage}
      />,
    );

    const checkboxes = screen.getAllByTestId('message-select-checkbox') as HTMLInputElement[];
    expect(checkboxes).toHaveLength(3);
    expect(checkboxes[0]?.checked).toBe(true);
    expect(checkboxes[1]?.checked).toBe(false);
    fireEvent.click(checkboxes[1]!);
    expect(onToggleSelectMessage).toHaveBeenCalledWith('m2');
  });
});

/* ---------------------------------------------------------- 3. Composer & EmojiStickerPanel */

describe('Composer IM 升级与边界守卫', () => {
  it('支持粘贴图片上传、缩略图预览与移除释放 ObjectURL', async () => {
    const createUrl = vi.fn(() => 'blob:mock-image-1');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: revokeUrl }));
    const onPreviewImage = vi.fn();
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/media')) {
        return jsonResponse({
          evidence_id: 'ev-img-1',
          kind: 'image',
          mime: 'image/png',
          bytes: 128,
          note: '图片已上传',
        });
      }
      return jsonResponse({ schema_version: 'v1' });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={() => undefined}
        onStop={() => undefined}
        onPreviewImage={onPreviewImage}
      />,
    );

    const textarea = screen.getByLabelText('消息输入框');
    const file = new File([new Uint8Array([137, 80, 78, 71])], 'shot.png', { type: 'image/png' });
    fireEvent.paste(textarea, {
      clipboardData: {
        items: [{ kind: 'file', type: 'image/png', getAsFile: () => file }],
        files: [file],
      },
    });

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining('/v1/sessions/s1/media'),
        expect.objectContaining({ method: 'POST' }),
      );
    });

    const previewImg = await screen.findByRole('img');
    expect((previewImg as HTMLImageElement).src).toContain('blob:mock-image-1');
    fireEvent.click(previewImg);
    expect(onPreviewImage).toHaveBeenCalledWith('blob:mock-image-1', expect.any(String));

    // 移除图片应释放 ObjectURL
    const removeBtn = screen.getByRole('button', { name: /移除|删除|取消.*图|关闭/ });
    fireEvent.click(removeBtn);
    expect(revokeUrl).toHaveBeenCalledWith('blob:mock-image-1');
  });

  it('引用条支持 Escape 取消与格式化发送，并保持中文 IME 回车守卫', () => {
    const onSend = vi.fn();
    const onCancelQuote = vi.fn();
    const quote: QuoteReference = { messageId: 'm-9', senderName: '灵', excerpt: '等下见' };

    render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={onSend}
        onStop={() => undefined}
        quoteTarget={quote}
        onCancelQuote={onCancelQuote}
      />,
    );

    expect(screen.getByText(/等下见/)).toBeTruthy();
    const textarea = screen.getByLabelText('消息输入框');

    // Escape 取消引用
    fireEvent.keyDown(textarea, { key: 'Escape' });
    expect(onCancelQuote).toHaveBeenCalledTimes(1);

    // 中文 IME 组合中按 Enter 不发送
    fireEvent.change(textarea, { target: { value: '好的' } });
    fireEvent.compositionStart(textarea);
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true });
    expect(onSend).not.toHaveBeenCalled();

    // 组合结束后按 Enter：有 messageId 时走 Phase 2 结构化 replyToMessageId（正文不重复拼文本前缀）
    fireEvent.compositionEnd(textarea);
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: false });
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend).toHaveBeenCalledWith('好的', { replyToMessageId: 'm-9' });
    expect(onCancelQuote).toHaveBeenCalledTimes(2);
  });

  it('无 messageId 的本地引用回退为文本前缀编码（区分于结构化 replyToMessageId）', () => {
    const onSend = vi.fn();
    render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={onSend}
        onStop={() => undefined}
        quoteTarget={{ messageId: null, senderName: '灵', excerpt: '本地草稿' }}
      />,
    );
    const textarea = screen.getByLabelText('消息输入框');
    fireEvent.change(textarea, { target: { value: '收到' } });
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: false });
    expect(onSend).toHaveBeenCalledTimes(1);
    const parsed = parseQuotedMessageText(onSend.mock.calls[0]?.[0] as string);
    expect(parsed.quote?.senderName).toBe('灵');
    expect(parsed.body).toBe('收到');
  });

  it('表情/表情包面板可切换、插入 Emoji 并与附件面板互斥', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/v1/stickers')) {
        return jsonResponse({
          frequency: 'medium',
          items: [
            {
              sticker_id: 'stk-1',
              label: '开心点头',
              emotion: 'happy',
              image_url: 'data:image/png;base64,AAAA',
              mime_type: 'image/png',
              created_at: '2026-12-06T10:00:00Z',
            },
          ],
          emotion_tags: ['happy'],
          platforms: [],
        });
      }
      return jsonResponse({ schema_version: 'v1' });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={() => undefined}
        onStop={() => undefined}
      />,
    );

    // 先打开附件面板，再打开表情面板 -> 附件面板应自动收起
    fireEvent.click(screen.getByTestId('composer-attach-toggle'));
    expect(screen.getByTestId('composer-attach-panel')).toBeTruthy();

    fireEvent.click(screen.getByTestId('composer-emoji-toggle'));
    expect(screen.queryByTestId('composer-attach-panel')).toBeNull();

    // 点击一个 Emoji 插入输入框
    const emojiButtons = screen.getAllByRole('button', { name: /😀|😊|😂|👍|❤️|✨/ });
    expect(emojiButtons.length).toBeGreaterThan(0);
    fireEvent.click(emojiButtons[0]!);
    const textarea = screen.getByLabelText('消息输入框') as HTMLTextAreaElement;
    expect(textarea.value.length).toBeGreaterThan(0);
  });

  it('archived 守卫与多选操作条正常工作', () => {
    const onUnarchive = vi.fn();
    const onBatchCopy = vi.fn();
    const onBatchPin = vi.fn();
    const onCancel = vi.fn();

    const { rerender } = render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={() => undefined}
        onStop={() => undefined}
        archived={true}
        onUnarchive={onUnarchive}
      />,
    );

    expect(screen.queryByLabelText('消息输入框')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /恢复会话|取消归档/ }));
    expect(onUnarchive).toHaveBeenCalledTimes(1);

    rerender(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={() => undefined}
        onStop={() => undefined}
        selectionBar={{
          count: 2,
          canBatchPin: true,
          onBatchCopy,
          onBatchPin,
          onCancel,
        }}
      />,
    );
    expect(screen.getByTestId('selection-count').textContent).toMatch(/已选\s*2\s*条/);
    fireEvent.click(screen.getByRole('button', { name: /合并复制/ }));
    fireEvent.click(screen.getByRole('button', { name: /批量记住/ }));
    fireEvent.click(screen.getByRole('button', { name: /取消/ }));
    expect(onBatchCopy).toHaveBeenCalledTimes(1);
    expect(onBatchPin).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it.each(['failed', 'uncertain'] as const)('慢上传不串图，平台 %s 后保留原稿和下一稿', async state => {
    let complete!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { complete = resolve; })));
    const onSend = vi.fn();
    const props = { busy: false, stopping: false, disabled: false, onSend, onStop: vi.fn(), platform: true };
    const { container } = render(<Composer {...props} sessionId="a" />);
    const box = screen.getByLabelText('消息输入框') as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: '第一条' } });
    const file = new File(['test'], '第一张.png', { type: 'image/png' });
    fireEvent.change(container.querySelector('.composer__file')!, { target: { files: [file] } });
    fireEvent.keyDown(box, { key: 'Enter' });
    fireEvent.click(container.querySelector('.composer__send')!);
    expect(onSend).not.toHaveBeenCalled();
    expect(box.value).toBe('第一条');
    await act(async () => { complete(jsonResponse({ evidence_id: 'first', mime: 'image/png' })); });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('第一条', { attachmentEvidenceIds: ['first'] }, expect.any(Function));
    fireEvent.change(box, { target: { value: '第二条' } });
    act(() => onSend.mock.calls[0]![2](state));
    expect(box.value).toBe('第二条');
    fireEvent.click(screen.getByRole('button', { name: state === 'failed' ? '恢复草稿' : '已核对，恢复草稿' }));
    expect(box.value).toBe('第一条');
    expect(screen.getByText('第一张.png')).toBeTruthy();
    expect(onSend).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: '恢复草稿' }));
    expect(box.value).toBe('第二条');
    expect(screen.queryByText('第一张.png')).toBeNull();
  });

  it('切换会话时未完成的上传不会进入当前草稿', async () => {
    let complete!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { complete = resolve; })));
    const onAttached = vi.fn();
    const props = { busy: false, stopping: false, disabled: false, onSend: vi.fn(), onStop: vi.fn(), onAttached };
    const { rerender } = render(<Composer {...props} sessionId="a" />);
    const file = new File(['test'], '只属于A.png', { type: 'image/png' });
    fireEvent.change(screen.getByLabelText('选择图片或视频'), { target: { files: [file] } });
    expect(typeof complete).toBe('function');
    rerender(<Composer {...props} sessionId="b" />);
    await act(async () => { complete(jsonResponse({ evidence_id: 'old-image', mime: 'image/png' })); });
    expect(screen.queryByTestId('composer-attach')).toBeNull();
    expect(screen.queryByText('只属于A.png')).toBeNull();
    expect(onAttached).not.toHaveBeenCalled();
  });

  it('支持拖拽图片高亮并上传预览', async () => {
    const createUrl = vi.fn(() => 'blob:mock-drop-1');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: revokeUrl }));
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/media')) {
        return jsonResponse({
          evidence_id: 'ev-drop-1',
          kind: 'image',
          mime: 'image/webp',
          bytes: 256,
          note: '图片已上传',
        });
      }
      return jsonResponse({ schema_version: 'v1' });
    });
    vi.stubGlobal('fetch', fetchMock);

    const { container } = render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={() => undefined}
        onStop={() => undefined}
      />,
    );

    const dropZone = container.querySelector('.composer') as HTMLElement;
    expect(dropZone).toBeTruthy();
    const file = new File([new Uint8Array([82, 73, 70, 70])], 'drop.webp', { type: 'image/webp' });
    fireEvent.dragOver(dropZone, { dataTransfer: { types: ['Files'], files: [file] } });
    expect(dropZone.className).toContain('composer--dragover');

    fireEvent.drop(dropZone, { dataTransfer: { types: ['Files'], files: [file] } });
    expect(dropZone.className).not.toContain('composer--dragover');

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining('/v1/sessions/s1/media'),
        expect.objectContaining({ method: 'POST' }),
      );
    });
    const img = await screen.findByRole('img');
    expect((img as HTMLImageElement).src).toContain('blob:mock-drop-1');
  });
});

/* ---------------------------------------------------------- 4. ChatPage & ImageLightbox */

describe('ChatPage 统一抽屉、滚动胶囊、焦点恢复与图片灯箱', () => {
  function stubChatBackend(listReady?: Promise<void>) {
    const s1 = makeSession({ session_id: 's1', title: '对话一', message_count: 2 });
    const s2 = makeSession({ session_id: 's2', title: '对话二', message_count: 1 });

    const msgsBySession: Record<string, unknown[]> = {
      s1: [
        {
          schema_version: 'v1',
          message_id: 'm1',
          turn_id: 't1',
          role: 'user',
          text: '早上好',
          state: 'completed',
          created_at: '2026-12-06T09:00:00Z',
          sequence: 1,
          origin: 'user_statement',
          error_code: null,
          model_label: null,
        },
        {
          schema_version: 'v1',
          message_id: 'm2',
          turn_id: 't1',
          role: 'actor',
          text: '早安，今天想聊什么？',
          state: 'completed',
          created_at: '2026-12-06T09:01:00Z',
          sequence: 2,
          origin: 'actor_reply',
          error_code: null,
          model_label: 'studio/chat',
        },
      ],
      s2: [
        {
          schema_version: 'v1',
          message_id: 'm20',
          turn_id: 't2',
          role: 'user',
          text: '另一个会话的消息',
          state: 'completed',
          created_at: '2026-12-06T09:30:00Z',
          sequence: 1,
          origin: 'user_statement',
          error_code: null,
          model_label: null,
        },
      ],
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/v1/sessions' || url.startsWith('/v1/sessions?')) {
        await listReady;
        return jsonResponse({ schema_version: 'v1', sessions: [s1, s2] });
      }
      if (url.includes('/sessions/s1/messages')) {
        return jsonResponse({ schema_version: 'v1', messages: msgsBySession.s1, active_turn: null });
      }
      if (url.includes('/sessions/s2/messages')) {
        return jsonResponse({ schema_version: 'v1', messages: msgsBySession.s2, active_turn: null });
      }
      if (url.includes('/living/state')) {
        return jsonResponse({
          actor_id: 'actor_ling',
          valence: 0.6,
          arousal: 0.4,
          mood_label: '平静',
          social_battery: 0.9,
          current_obsessions: [],
          soft_catchphrases: [],
          updated_at: '2026-12-06T09:01:00Z',
        });
      }
      if (url.includes('/living/self-canon')) return jsonResponse({ entries: [] });
      if (url.includes('/living/unsent-drafts')) return jsonResponse({ drafts: [] });
      if (url.includes('/recall-proposals')) return jsonResponse({ schema_version: 'v1', proposals: [] });
      if (url.includes('/voice-messages')) return jsonResponse({ schema_version: 'v1', voice_messages: [] });
      if (url.includes('/messages/m2/prompt')) {
        return jsonResponse({
          state: 'available',
          message_id: 'm2',
          turn_id: 't1',
          created_at: '2026-12-06T09:01:00Z',
          expires_at: null,
          model: { provider_id: 'studio', model_id: 'chat', profile: 'daily' },
          token_total: 420,
          truncated: false,
          sections: [{ key: 'system', label: '设定', tokens: 100, items: [{ role: 'system', content: '测试设定' }] }],
        });
      }
      if (url.includes('/dialogue-policy')) {
        return jsonResponse({
          session_id: 's1',
          effective: {},
          overrides: {},
          sources: {},
          fields: [],
        });
      }
      return jsonResponse({ schema_version: 'v1' });
    });
    vi.stubGlobal('fetch', fetchMock);
    return { fetchMock };
  }

  it('等待会话归属期间不能先打开视角抽屉，确认后第一次点击就生效', async () => {
    let releaseList!: () => void;
    stubChatBackend(new Promise<void>((resolve) => { releaseList = resolve; }));
    render(
      <ChatPage
        sessionId="s1"
        mode="agent"
        user={OWNER}
        sidebarOpen={false}
        onCloseSidebar={() => undefined}
        onTestMode={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );
    try {
      const toggle = screen.getByTestId<HTMLButtonElement>('chat-pov-toggle');
      expect(toggle.disabled).toBe(true);
      fireEvent.click(toggle);
      expect(screen.queryByTestId('chat-pov-panel')).toBeNull();
    } finally {
      releaseList();
    }
    await within(screen.getByTestId('message-scroll')).findByText('早安，今天想聊什么？');
    const toggle = screen.getByTestId<HTMLButtonElement>('chat-pov-toggle');
    expect(toggle.disabled).toBe(false);
    fireEvent.click(toggle);
    expect(await screen.findByTestId('chat-pov-panel')).toBeTruthy();
  });

  it('消息菜单忽略打开前的滚动通知，列表真正移动时仍然关闭', async () => {
    stubChatBackend();
    render(
      <ChatPage
        sessionId="s1"
        mode="agent"
        user={OWNER}
        sidebarOpen={false}
        onCloseSidebar={() => undefined}
        onTestMode={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );
    const list = screen.getByTestId('message-scroll');
    await within(list).findByText('早安，今天想聊什么？');
    const more = within(list).getAllByRole('button', { name: '更多消息操作' })[0]!;
    // 浏览器已滚动到按钮，scroll 事件可以在 click 之后才到达。
    list.scrollTop = 180;
    fireEvent.click(more);
    expect(screen.getByRole('menu')).toBeTruthy();
    fireEvent.scroll(list);
    expect(screen.getByRole('menu')).toBeTruthy();
    list.scrollTop -= 1;
    fireEvent.scroll(list);
    expect(screen.queryByRole('menu')).toBeNull();

    fireEvent.click(more);
    list.scrollLeft = 1;
    fireEvent.scroll(list);
    expect(screen.queryByRole('menu')).toBeNull();
  });

  it('右侧检查器单实例切换、PromptDrawer 滚动/焦点恢复、切换会话复位及回底胶囊', async () => {
    stubChatBackend();

    const { rerender } = render(
      <ChatPage
        sessionId="s1"
        user={OWNER}
        sidebarOpen={false}
        onCloseSidebar={() => undefined}
        onTestMode={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );

    await within(screen.getByTestId('message-scroll')).findByText('早安，今天想聊什么？');

    // 1. 单实例切换：打开 POV -> 切换 Search -> 切换 Overview
    fireEvent.click(screen.getByTestId('chat-pov-toggle'));
    expect(await screen.findByTestId('chat-pov-panel')).toBeTruthy();

    fireEvent.click(screen.getByTestId('chat-search-toggle'));
    expect(screen.queryByTestId('chat-pov-panel')).toBeNull();

    fireEvent.click(screen.getByTestId('chat-overview-toggle'));
    expect(await screen.findByTestId('session-details')).toBeTruthy();

    // Escape 关闭抽屉
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByTestId('session-details')).toBeNull();
    });

    // 2. PromptDrawer 滚动位置与焦点恢复
    const scroller = screen.getByTestId('message-scroll') as HTMLDivElement;
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 2000 });
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
    scroller.scrollTop = 180;
    fireEvent.scroll(scroller);

    // 距底 1220 > 240 -> 出现回到底部胶囊
    expect(await screen.findByTestId('scroll-to-bottom')).toBeTruthy();

    // 展开详情点击 prompt-entry
    const promptBtn = screen.getByTestId('prompt-entry');
    promptBtn.focus();
    fireEvent.click(promptBtn);
    await screen.findByText('测试设定');

    // 打开期间改动滚动位置，关闭后应恢复到 180 且焦点回到 promptBtn
    scroller.scrollTop = 0;
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByText('测试设定')).toBeNull();
    });
    expect(scroller.scrollTop).toBe(180);
    expect(document.activeElement).toBe(promptBtn);

    // 3. 切换会话复位抽屉（验证导航触发 + 切会话后搜索抽屉关闭）
    fireEvent.click(screen.getByTestId('chat-search-toggle'));
    expect(await screen.findByTestId('in-chat-search-input')).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByText('对话二'));
    });
    expect(window.location.pathname).toContain('s2');
    rerender(
      <ChatPage
        sessionId="s2"
        user={OWNER}
        sidebarOpen={false}
        onCloseSidebar={() => undefined}
        onTestMode={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );
    await within(screen.getByTestId('message-scroll')).findByText('另一个会话的消息');
    expect(screen.queryByTestId('in-chat-search-input')).toBeNull();
    expect(screen.queryByTestId('chat-pov-panel')).toBeNull();
    expect(screen.queryByTestId('session-details')).toBeNull();
  });

  it('最后一个平台会话归档后，等待列表刷新期间也不再显示旧目标的发送入口', async () => {
    const group = makeSession({ session_id: 'g1', channel: 'onebot', title: GROUP_KEY, display_name: '本群' });
    const web = makeSession({ session_id: 'w1' });
    let archived = false;
    let resume!: () => void;
    const refresh = new Promise<void>(resolve => { resume = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).split('?')[0];
      if (path === '/v1/sessions') {
        if (archived) await refresh;
        return jsonResponse({ sessions: archived ? [web] : [group, web] });
      }
      if (path === '/v1/sessions/g1') {
        if (init?.method === 'DELETE') archived = true;
        return jsonResponse({ ...group, archived });
      }
      return jsonResponse({ messages: [], active_turn: null, proposals: [], voice_messages: [] });
    }));

    render(
      <ChatPage
        sessionId="g1" mode="platform" user={OWNER} sidebarOpen
        onCloseSidebar={() => undefined} onTestMode={() => undefined} onOpenSettings={() => undefined}
      />,
    );
    const input = await screen.findByLabelText('消息输入框');
    await waitFor(() => expect((input as HTMLTextAreaElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: '更多操作：本群' }));
    fireEvent.click(screen.getByRole('menuitem', { name: /归档会话/ }));
    fireEvent.click(screen.getByTestId('session-archive-confirm-btn'));
    try {
      await waitFor(() => expect(archived).toBe(true));
      await waitFor(() => expect(screen.queryByLabelText('消息输入框')).toBeNull());
    } finally {
      await act(async () => resume());
    }
    expect(await screen.findByText('暂无平台会话')).toBeTruthy();
    expect(screen.queryByLabelText('消息输入框')).toBeNull();
  });

  it.each([false, true])('receive_only 会话仅能查看（已有消息：%s）', async (hasHistory) => {
    const roSession = makeSession({
      session_id: 's-ro',
      title: 'onebot-default:group:100200401',
      display_name: '只读群聊',
      channel: 'onebot-default',
      peer_id: '100200401',
      receive_only: true,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/v1/sessions' || url.startsWith('/v1/sessions?')) {
          return jsonResponse({ schema_version: 'v1', sessions: [roSession] });
        }
        if (url.includes('/messages')) {
          return jsonResponse({ schema_version: 'v1', messages: hasHistory ? [{ schema_version: 'v1', message_id: 'm-ro', turn_id: 't-ro', role: 'user', text: '只读历史', state: 'completed', created_at: '2026-12-06T10:00:00Z', sequence: 1, origin: 'user_statement', reactions: [{ emoji: '😂', count: 1, reacted_by_me: false }] }] : [], active_turn: null });
        }
        if (url.includes('/recall-proposals')) return jsonResponse({ schema_version: 'v1', proposals: [] });
        if (url.includes('/voice-messages')) return jsonResponse({ schema_version: 'v1', voice_messages: [] });
        return jsonResponse({ schema_version: 'v1' });
      }),
    );

    render(
      <ChatPage
        sessionId="s-ro"
        user={OWNER}
        sidebarOpen={false}
        onCloseSidebar={() => undefined}
        onTestMode={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );

    expect(await screen.findByText(/仅接收和查看/)).toBeTruthy();
    expect(screen.queryByLabelText('消息输入框')).toBeNull();
    if (hasHistory) {
      expect(await screen.findByText('只读历史', { selector: '.message__text' })).toBeTruthy();
      expect((screen.getByTestId('reaction-pill') as HTMLButtonElement).disabled).toBe(true);
      expect(screen.queryByTestId('message-quick-reactions')).toBeNull();
    } else {
      expect(await screen.findByText('暂无接收记录')).toBeTruthy();
      expect(screen.queryByText(/发送第一句话/)).toBeNull();
    }
  });

  it('ImageLightbox 支持打开、展示图片与 Escape 关闭', () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <ImageLightbox image={null} onClose={onClose} />,
    );
    expect(screen.queryByRole('dialog')).toBeNull();

    rerender(
      <ImageLightbox image={{ src: 'data:image/png;base64,AAAA', alt: '测试图片' }} onClose={onClose} />,
    );
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(screen.getByAltText('测试图片')).toBeTruthy();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});


/* ---------------------------------------------------------- 5. Phase 2 全栈 IM 升级 */

describe('Phase 2 全栈 IM 升级', () => {
  it('真实图片缩略图与表情包气泡渲染，点击打开灯箱，表情包不重复输出原始占位文案', () => {
    const onPreviewImage = vi.fn();
    const msgs: UiMessage[] = [
      makeMessage({
        key: 'm-img',
        messageId: 'm-img',
        role: 'user',
        text: '看这张夕阳',
        sequence: 1,
        attachments: [
          {
            kind: 'image',
            evidence_id: 'ev-sun',
            preview_url: '/v1/sessions/s1/media/ev-sun/preview',
            label: 'sunset.png',
            mime: 'image/png',
          },
        ],
      }),
      makeMessage({
        key: 'm-stk',
        messageId: 'm-stk',
        role: 'actor',
        text: '[表情包:开心点头]',
        sequence: 2,
        attachments: [
          {
            kind: 'sticker',
            sticker_id: 'stk-1',
            preview_url: 'data:image/png;base64,AAAA',
            label: '开心点头',
            mime: 'image/png',
          },
        ],
      }),
    ];

    render(
      <MessageList
        messages={msgs}
        activeTurn={null}
        live={null}
        loading={false}
        loadingOlder={false}
        hasMoreHistory={false}
        onLoadOlder={() => undefined}
        onRetry={() => undefined}
        onResend={() => undefined}
        onStop={() => undefined}
        onOpenSettings={() => undefined}
        variant="web"
        promptEnabled={false}
        onOpenPrompt={() => undefined}
        onPreviewImage={onPreviewImage}
      />,
    );

    const imgThumb = screen.getByTestId('message-attachment-image') as HTMLImageElement;
    expect(imgThumb.getAttribute('src')).toBe('/v1/sessions/s1/media/ev-sun/preview');
    fireEvent.click(imgThumb);
    expect(onPreviewImage).toHaveBeenCalledWith('/v1/sessions/s1/media/ev-sun/preview', 'sunset.png');

    const stickerImg = screen.getByTestId('message-attachment-sticker') as HTMLImageElement;
    expect(stickerImg.alt).toBe('开心点头');
    expect(document.body.textContent).not.toContain('[表情包:开心点头]');
    fireEvent.click(stickerImg);
    expect(onPreviewImage).toHaveBeenCalledWith('data:image/png;base64,AAAA', '开心点头');
  });

  it('结构化 replyPreview 正常渲染跳转，且 recalled=true 时遮蔽原文为「原消息已撤回」', () => {
    const onJumpToMessage = vi.fn();
    const msgs: UiMessage[] = [
      makeMessage({
        key: 'm-r1',
        messageId: 'm-r1',
        role: 'actor',
        text: '同意这个方案',
        sequence: 1,
        replyToMessageId: 'm-orig',
        replyPreview: {
          message_id: 'm-orig',
          sender_name: '主人',
          role: 'user',
          excerpt: '明天十点出发',
          recalled: false,
        },
      }),
      makeMessage({
        key: 'm-unavailable',
        messageId: 'm-unavailable',
        role: 'user',
        text: '> [quote:m-hidden|旧引用] 不应恢复的旧摘录\n\n本条正文',
        sequence: 3,
        replyToMessageId: 'm-hidden',
        replyPreview: null,
      }),
      makeMessage({
        key: 'm-r2',
        messageId: 'm-r2',
        role: 'user',
        text: '嗯嗯',
        sequence: 2,
        replyToMessageId: 'm-gone',
        replyPreview: {
          message_id: 'm-gone',
          sender_name: '灵',
          role: 'actor',
          excerpt: '不应泄漏的已撤回原文',
          recalled: true,
        },
      }),
    ];

    render(
      <MessageList
        messages={msgs}
        activeTurn={null}
        live={null}
        loading={false}
        loadingOlder={false}
        hasMoreHistory={false}
        onLoadOlder={() => undefined}
        onRetry={() => undefined}
        onResend={() => undefined}
        onStop={() => undefined}
        onOpenSettings={() => undefined}
        variant="web"
        promptEnabled={false}
        onOpenPrompt={() => undefined}
        onJumpToMessage={onJumpToMessage}
      />,
    );

    const normalQuoteBtn = screen.getByRole('button', { name: /明天十点出发/ });
    fireEvent.click(normalQuoteBtn);
    expect(onJumpToMessage).toHaveBeenCalledWith('m-orig');

    expect(screen.getByText(/原消息已撤回/)).toBeTruthy();
    expect(document.body.textContent).not.toContain('不应泄漏的已撤回原文');
    expect(screen.getByText('本条正文')).toBeTruthy();
    expect(document.body.textContent).not.toContain('不应恢复的旧摘录');
  });

  it('表情回应胶囊展示计数与本人高亮态，支持点击胶囊与悬浮快捷回应切换', () => {
    const onToggleReaction = vi.fn();
    const msgs: UiMessage[] = [
      makeMessage({
        key: 'm-react',
        messageId: 'm-react',
        role: 'actor',
        text: '太棒了！',
        sequence: 1,
        reactions: [
          { emoji: '❤️', count: 2, reacted_by_me: true },
          { emoji: '👍', count: 1, reacted_by_me: false },
        ],
      }),
    ];

    render(
      <MessageList
        messages={msgs}
        activeTurn={null}
        live={null}
        loading={false}
        loadingOlder={false}
        hasMoreHistory={false}
        onLoadOlder={() => undefined}
        onRetry={() => undefined}
        onResend={() => undefined}
        onStop={() => undefined}
        onOpenSettings={() => undefined}
        variant="web"
        promptEnabled={false}
        onOpenPrompt={() => undefined}
        onToggleReaction={onToggleReaction}
      />,
    );

    const reactionBar = screen.getByTestId('message-reactions');
    const pills = within(reactionBar).getAllByTestId('reaction-pill');
    expect(pills).toHaveLength(2);
    expect(pills[0]?.getAttribute('aria-pressed')).toBe('true');
    expect(pills[1]?.getAttribute('aria-pressed')).toBe('false');

    fireEvent.click(pills[1]!);
    expect(onToggleReaction).toHaveBeenCalledWith('m-react', '👍');

    const quickReact = screen.getByTestId('quick-react-😂');
    fireEvent.click(quickReact);
    expect(onToggleReaction).toHaveBeenCalledWith('m-react', '😂');
  });

  it('Composer 支持纯图片无字发送与表情包一键直发（携带 replyToMessageId）', async () => {
    const createUrl = vi.fn(() => 'blob:mock-pure-img');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: revokeUrl }));
    const onSend = vi.fn();
    const onCancelQuote = vi.fn();

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/media')) {
          return jsonResponse({
            evidence_id: 'ev-pure-1',
            kind: 'image',
            mime: 'image/png',
            bytes: 120,
            note: 'ok',
          });
        }
        if (url.includes('/v1/stickers')) {
          return jsonResponse({
            frequency: 'medium',
            items: [
              {
                sticker_id: 'stk-send-1',
                label: '开心点头',
                emotion: 'happy',
                image_url: 'data:image/png;base64,AAAA',
                mime_type: 'image/png',
                created_at: '2026-12-06T10:00:00Z',
              },
            ],
            emotion_tags: ['happy'],
            platforms: [],
          });
        }
        return jsonResponse({ schema_version: 'v1' });
      }),
    );

    render(
      <Composer
        busy={false}
        stopping={false}
        disabled={false}
        sessionId="s1"
        onSend={onSend}
        onStop={() => undefined}
        quoteTarget={{ messageId: 'm-q1', senderName: '灵', excerpt: '看看图' }}
        onCancelQuote={onCancelQuote}
      />,
    );

    // 1. 纯图片发送（文本框为空时发送键应可用）
    const textarea = screen.getByLabelText('消息输入框');
    const file = new File([new Uint8Array([137, 80, 78, 71])], 'pure.png', { type: 'image/png' });
    fireEvent.paste(textarea, {
      clipboardData: {
        items: [{ kind: 'file', type: 'image/png', getAsFile: () => file }],
        files: [file],
      },
    });
    await screen.findByRole('img');

    const sendBtn = screen.getByLabelText('发送消息') as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(false);
    fireEvent.click(sendBtn);
    expect(onSend).toHaveBeenCalledWith('', {
      replyToMessageId: 'm-q1',
      attachmentEvidenceIds: ['ev-pure-1'],
    });

    // 2. 表情包一键直发
    fireEvent.click(screen.getByTestId('composer-emoji-toggle'));
    fireEvent.click(screen.getByRole('tab', { name: /表情包/ }));
    const stickerBtn = await screen.findByTestId('chat-sticker-send-stk-send-1');
    fireEvent.click(stickerBtn);
    expect(onSend).toHaveBeenCalledWith('', {
      stickerId: 'stk-send-1',
      replyToMessageId: 'm-q1',
    });
  });

  it('InChatSearchPanel 支持服务端检索与分页，以及 404 时平滑回退本地搜索', async () => {
    const onJump = vi.fn();
    let failServer = false;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/messages/search')) {
          if (failServer) return jsonResponse({ error: { code: 'not_found', message: 'not found' } }, 404);
          return jsonResponse({
            messages: [
              {
                schema_version: 'v1',
                message_id: 'srv-hit-1',
                turn_id: 't-old',
                role: 'actor',
                text: '服务端历史里的晚霞记录',
                state: 'completed',
                created_at: '2026-12-01T18:00:00Z',
                sequence: 3,
                origin: 'actor_reply',
                error_code: null,
                model_label: null,
              },
            ],
            has_more: true,
          });
        }
        return jsonResponse({ schema_version: 'v1' });
      }),
    );

    const localMsgs = [
      makeMessage({ key: 'loc-1', messageId: 'loc-1', text: '本地已加载的星光消息', sequence: 10 }),
    ];

    const { rerender } = render(
      <InChatSearchPanel
        sessionId="s1"
        messages={localMsgs}
        hasMoreHistory={false}
        loadingOlder={false}
        onLoadOlder={() => undefined}
        onJumpToMessage={onJump}
      />,
    );

    const input = screen.getByTestId('in-chat-search-input');
    fireEvent.change(input, { target: { value: '晚霞' } });

    expect(await screen.findByText(/服务端历史里的/)).toBeTruthy();
    expect(screen.getByTestId('in-chat-search-load-more')).toBeTruthy();
    fireEvent.click(screen.getByText(/服务端历史里的/).closest('button')!);
    expect(onJump).toHaveBeenCalledWith('srv-hit-1');

    // 服务端 404 回退到本地搜索
    failServer = true;
    rerender(
      <InChatSearchPanel
        sessionId="s1"
        messages={localMsgs}
        hasMoreHistory={false}
        loadingOlder={false}
        onLoadOlder={() => undefined}
        onJumpToMessage={onJump}
      />,
    );
    fireEvent.change(input, { target: { value: '星光' } });
    expect(await screen.findByText(/本地已加载的/)).toBeTruthy();
  });

  it('服务端下发的 last_message_preview / unread_count 优先展示，并触发 POST /read 同步游标', async () => {
    const readCalls: Array<{ url: string; body: unknown }> = [];
    const s1 = makeSession({
      session_id: 's-srv-1',
      title: '服务端未读测试',
      message_count: 12,
      last_message_preview: '来自服务端的权威摘要',
      latest_sequence: 12,
      last_read_sequence: 7,
      unread_count: 5,
    });
    const s2 = makeSession({
      session_id: 's-srv-2',
      title: '另一个有未读的会话',
      message_count: 20,
      last_message_preview: '群里刚发的通知',
      latest_sequence: 20,
      last_read_sequence: 17,
      unread_count: 3,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? 'GET';
        if (url === '/v1/sessions' || url.startsWith('/v1/sessions?')) {
          return jsonResponse({ schema_version: 'v1', sessions: [s1, s2] });
        }
        if (url.endsWith('/read') && method === 'POST') {
          readCalls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null });
          return jsonResponse({ session_id: 's-srv-1', last_read_sequence: 12, unread_count: 0 });
        }
        if (url.includes('/messages')) {
          return jsonResponse({ schema_version: 'v1', messages: [{
            message_id: 'm12', sequence: 12, role: 'actor', text: '加载后的消息',
            state: 'completed', created_at: '2026-12-05T08:00:00Z',
          }], active_turn: null });
        }
        if (url.includes('/recall-proposals')) return jsonResponse({ schema_version: 'v1', items: [] });
        if (url.includes('/voice-messages')) return jsonResponse({ schema_version: 'v1', voice_messages: [] });
        return jsonResponse({ schema_version: 'v1' });
      }),
    );

    render(
      <ChatPage
        sessionId="s-srv-1"
        user={OWNER}
        sidebarOpen={true}
        onCloseSidebar={() => undefined}
        onTestMode={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );

    expect(await screen.findByText('群里刚发的通知')).toBeTruthy();
    expect(screen.getByText('3')).toBeTruthy();

    await waitFor(() => {
      expect(readCalls).toEqual([{url:'/v1/sessions/s-srv-1/read',body:{sequence:12}}]);
    });
  });
});
