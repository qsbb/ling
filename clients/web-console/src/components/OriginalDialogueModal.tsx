/**
 * 原对话定位弹窗：基于现有 `GET /v1/sessions/{session_id}/messages` 接口，
 * 用 `source_window_id` 和 `source_message_id` 定位并高亮来源原话，
 * 同时提供直接跳转到对话页的入口。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import {
  formatGraphDateTime,
  locateSessionMessage,
  ORIGINAL_DIALOGUE_MAX_PAGES,
  ORIGINAL_DIALOGUE_PAGE_SIZE,
  originalSessionHref,
  type FetchSessionMessagesFn,
  type LocatedSessionMessages,
} from '../memoryGraph';
import { navigate } from '../route';
import type { ChatMessage, MemoryGraphSource } from '../types';
import { AlertIcon, CloseIcon, RefreshIcon } from './Icons';

export interface OriginalDialogueModalProps {
  source: MemoryGraphSource;
  sessionId: string;
  messageId: string;
  onClose: () => void;
  /** 可注入便于测试；运行时默认调用 `api.messages`。 */
  fetchMessages?: FetchSessionMessagesFn;
  onNavigateSession?: (href: string) => void;
}

type ModalLoadState =
  | { status: 'loading'; data: LocatedSessionMessages | null; loadingMore: boolean }
  | { status: 'ok'; data: LocatedSessionMessages; loadingMore: boolean }
  | { status: 'error'; error: ExplainedError; data: LocatedSessionMessages | null };

function dialogueErrorCopy(error: ExplainedError): { title: string; detail: string; retryable: boolean } {
  if (error.code === 'not_found') {
    return {
      title: '找不到原对话会话',
      detail: '该会话可能已不存在，或不属于当前登录账号。',
      retryable: false,
    };
  }
  if (error.code === 'forbidden') {
    return {
      title: '无权限查看该原对话',
      detail: '当前账号没有访问该来源会话的权限。',
      retryable: false,
    };
  }
  if (error.code === 'unauthorized') {
    return {
      title: '登录状态已失效',
      detail: '请重新登录后再定位原对话。',
      retryable: false,
    };
  }
  return {
    title: '读取原对话失败',
    detail: error.reason || '请稍后重试。',
    retryable: error.retriable,
  };
}

function messageSpeaker(msg: ChatMessage): string {
  if (msg.role === 'actor') return '她';
  if (msg.role === 'system') return '系统';
  const name = msg.sender_name?.trim();
  if (name) return name;
  if (msg.sender_id?.trim()) return `成员 ${msg.sender_id.trim()}`;
  return '你';
}

export function OriginalDialogueModal({
  source,
  sessionId,
  messageId,
  onClose,
  fetchMessages = api.messages,
  onNavigateSession = (href) => navigate(href),
}: OriginalDialogueModalProps): React.ReactElement {
  const [state, setState] = useState<ModalLoadState>({
    status: 'loading',
    data: null,
    loadingMore: false,
  });
  const requestSeq = useRef(0);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const targetRowRef = useRef<HTMLLIElement | null>(null);
  const scrolledToTarget = useRef(false);

  const runLocate = useCallback(
    async (opts?: { continueFrom?: LocatedSessionMessages }) => {
      const seq = ++requestSeq.current;
      const existing = opts?.continueFrom ?? null;
      if (existing) {
        setState({ status: 'ok', data: existing, loadingMore: true });
      } else {
        scrolledToTarget.current = false;
        setState({ status: 'loading', data: null, loadingMore: false });
      }

      try {
        const result = await locateSessionMessage(fetchMessages, sessionId, messageId, {
          pageSize: ORIGINAL_DIALOGUE_PAGE_SIZE,
          maxPages: ORIGINAL_DIALOGUE_MAX_PAGES,
          startBeforeSequence: existing?.earliestSequence ?? null,
          existingMessages: existing?.messages ?? [],
          isCancelled: () => seq !== requestSeq.current,
        });
        if (seq !== requestSeq.current) return;
        setState({ status: 'ok', data: result, loadingMore: false });
      } catch (cause) {
        if (seq !== requestSeq.current) return;
        setState({ status: 'error', error: explainError(cause), data: existing });
      }
    },
    [fetchMessages, messageId, sessionId],
  );

  useEffect(() => {
    void runLocate();
    return () => {
      requestSeq.current += 1;
    };
  }, [runLocate]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
      }
    };
    document.addEventListener('keydown', onKeyDown, true);
    dialogRef.current?.focus();
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [onClose]);

  useEffect(() => {
    if (state.status === 'ok' && state.data.found && !scrolledToTarget.current) {
      scrolledToTarget.current = true;
      requestAnimationFrame(() => {
        targetRowRef.current?.scrollIntoView({ block: 'center', behavior: 'smooth' });
      });
    }
  }, [state]);

  const sessionHref = originalSessionHref(sessionId, messageId);
  const errCopy = state.status === 'error' ? dialogueErrorCopy(state.error) : null;

  return (
    <div className="mg-modal" data-testid="mg-original-modal">
      <button
        type="button"
        className="mg-modal__scrim"
        aria-label="关闭原对话定位弹窗"
        onClick={onClose}
      />
      <div
        ref={dialogRef}
        className="mg-modal__panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="mg-original-title"
        tabIndex={-1}
      >
        <header className="mg-modal__head">
          <div className="mg-modal__title-wrap">
            <h3 id="mg-original-title">原对话定位</h3>
            <p className="mg-modal__sub">
              <span>会话 <code>{sessionId}</code></span>
              <span>消息 <code>{messageId}</code></span>
            </p>
          </div>
          <div className="mg-modal__head-actions">
            <a
              className="button button--small"
              href={sessionHref}
              data-testid="mg-open-in-chat"
              onClick={(event) => {
                if (
                  event.button !== 0 ||
                  event.metaKey ||
                  event.ctrlKey ||
                  event.shiftKey ||
                  event.altKey
                ) {
                  return;
                }
                event.preventDefault();
                onClose();
                onNavigateSession(sessionHref);
              }}
            >
              在对话页中打开 ↗
            </a>
            <button
              type="button"
              className="icon-button"
              aria-label="关闭"
              onClick={onClose}
            >
              <CloseIcon size={17} />
            </button>
          </div>
        </header>

        <div className="mg-modal__source-ref">
          <span className="mg-modal__source-tag">记忆来源摘录</span>
          <p>{source.text}</p>
        </div>

        <div className="mg-modal__body">
          {state.status === 'loading' ? (
            <div className="mg-modal__status" role="status">
              <span className="spinner" aria-hidden="true" />
              <span>正在读取会话历史并定位目标消息…</span>
            </div>
          ) : null}

          {state.status === 'error' && errCopy ? (
            <div className="mg-error-box" role="alert" data-testid="mg-original-error">
              <AlertIcon size={15} />
              <div>
                <strong>{errCopy.title}</strong>
                <p>{errCopy.detail}</p>
                {state.error.traceId ? <p className="mg-muted">trace：{state.error.traceId}</p> : null}
              </div>
              {errCopy.retryable ? (
                <button
                  type="button"
                  className="button button--small"
                  onClick={() => void runLocate()}
                >
                  <RefreshIcon size={13} /> 重试
                </button>
              ) : null}
            </div>
          ) : null}

          {state.status === 'ok' ? (
            <>
              {state.data.found ? (
                <div className="mg-modal__banner mg-modal__banner--ok" role="status">
                  已定位到来源消息（共查阅 {state.data.messages.length} 条会话记录）。
                </div>
              ) : state.data.hasMoreOlder ? (
                <div className="mg-modal__banner mg-modal__banner--warn" role="status">
                  <span>
                    已查阅最近 {state.data.messages.length} 条消息，尚未找到目标消息，可以继续向前检索。
                  </span>
                  <button
                    type="button"
                    className="button button--small"
                    disabled={state.loadingMore}
                    data-testid="mg-original-search-older"
                    onClick={() => void runLocate({ continueFrom: state.data })}
                  >
                    {state.loadingMore ? '正在查找更早消息…' : '继续向前查找'}
                  </button>
                </div>
              ) : (
                <div className="mg-modal__banner mg-modal__banner--warn" role="status" data-testid="mg-original-not-found">
                  已翻至会话开头（共 {state.data.messages.length} 条），未在当前历史中找到消息{' '}
                  <code>{messageId}</code>，它可能已被清理或不再可见。
                </div>
              )}

              {state.data.messages.length > 0 ? (
                <ol className="mg-dialogue" aria-label="原对话上下文">
                  {state.data.messages.map((msg) => {
                    const isTarget = msg.message_id === messageId;
                    const recalled = Boolean(msg.recalled_at || msg.retracted_at);
                    return (
                      <li
                        key={msg.message_id}
                        ref={isTarget ? targetRowRef : undefined}
                        className={`mg-dialogue__item mg-dialogue__item--${msg.role}${
                          isTarget ? ' mg-dialogue__item--target' : ''
                        }`}
                        data-message-id={msg.message_id}
                        data-target-message={isTarget ? 'true' : undefined}
                      >
                        <div className="mg-dialogue__meta">
                          <span className="mg-dialogue__speaker">{messageSpeaker(msg)}</span>
                          <time dateTime={msg.created_at}>{formatGraphDateTime(msg.created_at)}</time>
                          {isTarget ? (
                            <span className="mg-dialogue__pin" data-testid="mg-target-badge">
                              来源原话
                            </span>
                          ) : null}
                          {recalled ? <span className="mg-dialogue__recalled">已撤回</span> : null}
                        </div>
                        <p className="mg-dialogue__text">{msg.text || '（无文字内容）'}</p>
                      </li>
                    );
                  })}
                </ol>
              ) : null}
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
