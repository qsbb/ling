import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement, type ReactNode } from 'react';
import { api } from '../../api';
import { bubbleText } from '../../displayText';
import { formatSessionTime } from '../../format';
import type { ChatMessage } from '../../types';
import type { UiMessage } from '../../useChat';
import { parseQuotedMessageText } from './QuoteBlock';
import './in-chat-search.css';

interface SearchHit {
  key: string;
  messageId: string | null;
  sequence: number | null;
  createdAt: string;
  searchableText: string;
  senderLabel: string;
}

const SNIPPET_BEFORE = 24;
const SNIPPET_AFTER = 64;
const SERVER_SEARCH_DEBOUNCE_MS = 220;
const SERVER_SEARCH_LIMIT = 30;

function extractSearchableText(rawText: string): string {
  const cleaned = bubbleText(rawText);
  const { body, quote } = parseQuotedMessageText(cleaned);
  const trimmedBody = body.trim();
  if (trimmedBody) return trimmedBody;
  if (quote?.excerpt) return quote.excerpt;
  return cleaned.trim();
}

function hitFromServerMessage(message: ChatMessage): SearchHit {
  const senderLabel =
    message.role === 'actor'
      ? '她'
      : message.sender_name?.trim() || '我';
  return {
    key: message.message_id,
    messageId: message.message_id,
    sequence: typeof message.sequence === 'number' ? message.sequence : null,
    createdAt: message.created_at,
    searchableText: extractSearchableText(message.text),
    senderLabel,
  };
}

function buildHighlightedSnippet(text: string, query: string): ReactNode {
  const lowerText = text.toLowerCase();
  const lowerQuery = query.toLowerCase();
  const firstIndex = lowerText.indexOf(lowerQuery);
  if (firstIndex === -1) return text.slice(0, SNIPPET_BEFORE + SNIPPET_AFTER);

  const start = Math.max(0, firstIndex - SNIPPET_BEFORE);
  const end = Math.min(text.length, firstIndex + query.length + SNIPPET_AFTER);
  const slice = text.slice(start, end);
  const lowerSlice = slice.toLowerCase();

  const parts: ReactNode[] = [];
  if (start > 0) parts.push('…');

  let cursor = 0;
  let matchAt = lowerSlice.indexOf(lowerQuery, cursor);
  let keyIdx = 0;
  while (matchAt !== -1) {
    if (matchAt > cursor) {
      parts.push(slice.slice(cursor, matchAt));
    }
    const matched = slice.slice(matchAt, matchAt + query.length);
    parts.push(
      <mark key={keyIdx} className="in-chat-search__mark">
        {matched}
      </mark>,
    );
    keyIdx += 1;
    cursor = matchAt + query.length;
    matchAt = lowerSlice.indexOf(lowerQuery, cursor);
  }
  if (cursor < slice.length) {
    parts.push(slice.slice(cursor));
  }
  if (end < text.length) parts.push('…');

  return parts;
}

export function InChatSearchPanel({
  sessionId = null,
  messages,
  hasMoreHistory,
  loadingOlder,
  onLoadOlder,
  onJumpToMessage,
}: {
  sessionId?: string | null;
  messages: UiMessage[];
  hasMoreHistory: boolean;
  loadingOlder: boolean;
  onLoadOlder: () => void;
  onJumpToMessage: (messageId: string) => void;
}): ReactElement {
  const [query, setQuery] = useState('');
  const normalizedQuery = query.trim();

  const [remoteHits, setRemoteHits] = useState<SearchHit[] | null>(null);
  const [remoteHasMore, setRemoteHasMore] = useState(false);
  const [remoteLoading, setRemoteLoading] = useState(false);
  const [remoteLoadingMore, setRemoteLoadingMore] = useState(false);
  const [remoteFallback, setRemoteFallback] = useState(false);
  const loadMoreAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    loadMoreAbortRef.current?.abort();
    loadMoreAbortRef.current = null;
    setRemoteLoadingMore(false);

    if (!sessionId || !normalizedQuery) {
      setRemoteHits(null);
      setRemoteHasMore(false);
      setRemoteLoading(false);
      setRemoteFallback(false);
      return;
    }

    const controller = new AbortController();
    setRemoteLoading(true);
    setRemoteFallback(false);

    const timer = window.setTimeout(() => {
      void api
        .searchSessionMessages(sessionId, normalizedQuery, {
          limit: SERVER_SEARCH_LIMIT,
          signal: controller.signal,
        })
        .then((response) => {
          if (controller.signal.aborted) return;
          const items = Array.isArray(response.messages)
            ? response.messages.map(hitFromServerMessage)
            : [];
          setRemoteHits(items);
          setRemoteHasMore(Boolean(response.has_more));
          setRemoteFallback(false);
        })
        .catch(() => {
          if (controller.signal.aborted) return;
          // 服务端不支持检索或返回 404/错误时，无缝降级为已加载消息本地检索。
          setRemoteHits(null);
          setRemoteHasMore(false);
          setRemoteFallback(true);
        })
        .finally(() => {
          if (!controller.signal.aborted) setRemoteLoading(false);
        });
    }, SERVER_SEARCH_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [sessionId, normalizedQuery]);

  const localHits = useMemo<SearchHit[]>(() => {
    if (!normalizedQuery) return [];
    const needle = normalizedQuery.toLowerCase();
    const matched: SearchHit[] = [];
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const message = messages[i];
      if (!message || message.recalledAt) continue;
      const text = extractSearchableText(message.text);
      if (!text) continue;
      if (text.toLowerCase().includes(needle)) {
        const senderLabel =
          message.role === 'actor'
            ? '她'
            : message.senderName?.trim() || '我';
        matched.push({
          key: message.key,
          messageId: message.messageId,
          sequence: message.sequence ?? null,
          createdAt: message.createdAt,
          searchableText: text,
          senderLabel,
        });
      }
    }
    return matched;
  }, [messages, normalizedQuery]);

  const usingRemote = Boolean(sessionId && !remoteFallback && remoteHits !== null);
  const activeHits = usingRemote ? (remoteHits ?? []) : localHits;

  const oldestRemoteSequence = useMemo(() => {
    if (!remoteHits || remoteHits.length === 0) return null;
    let minSeq: number | null = null;
    for (const hit of remoteHits) {
      if (typeof hit.sequence === 'number') {
        if (minSeq === null || hit.sequence < minSeq) minSeq = hit.sequence;
      }
    }
    return minSeq;
  }, [remoteHits]);

  const handleLoadMoreRemote = useCallback(() => {
    if (!sessionId || !normalizedQuery || remoteLoadingMore || !remoteHasMore) return;
    if (oldestRemoteSequence === null) return;
    loadMoreAbortRef.current?.abort();
    const controller = new AbortController();
    loadMoreAbortRef.current = controller;
    setRemoteLoadingMore(true);

    void api
      .searchSessionMessages(sessionId, normalizedQuery, {
        limit: SERVER_SEARCH_LIMIT,
        beforeSequence: oldestRemoteSequence,
        signal: controller.signal,
      })
      .then((response) => {
        if (controller.signal.aborted) return;
        const incoming = Array.isArray(response.messages)
          ? response.messages.map(hitFromServerMessage)
          : [];
        setRemoteHits((current) => {
          const prev = current ?? [];
          const seen = new Set(prev.map((item) => item.messageId ?? item.key));
          const merged = [...prev];
          for (const item of incoming) {
            const id = item.messageId ?? item.key;
            if (!seen.has(id)) {
              seen.add(id);
              merged.push(item);
            }
          }
          return merged;
        });
        setRemoteHasMore(Boolean(response.has_more));
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setRemoteHasMore(false);
      })
      .finally(() => {
        if (!controller.signal.aborted) setRemoteLoadingMore(false);
      });
  }, [sessionId, normalizedQuery, remoteLoadingMore, remoteHasMore, oldestRemoteSequence]);

  return (
    <section
      className="in-chat-search"
      aria-label="会话内搜索"
      data-testid="in-chat-search-panel"
      data-search-mode={usingRemote ? 'server' : 'local'}
    >
      <div className="in-chat-search__box">
        <input
          type="search"
          className="in-chat-search__input"
          value={query}
          placeholder="搜索当前会话消息…"
          aria-label="搜索会话消息"
          data-testid="in-chat-search-input"
          autoFocus
          onChange={(event) => setQuery(event.target.value)}
        />
        {query ? (
          <button
            type="button"
            className="in-chat-search__clear"
            aria-label="清空关键词"
            onClick={() => setQuery('')}
          >
            ×
          </button>
        ) : null}
      </div>

      <div className="in-chat-search__meta" data-testid="in-chat-search-count">
        {normalizedQuery ? (
          usingRemote ? (
            <span>
              全量历史找到 <strong>{activeHits.length}{remoteHasMore ? '+' : ''}</strong> 条匹配
            </span>
          ) : (
            <span>
              找到 <strong>{activeHits.length}</strong> 条匹配（已加载 {messages.length} 条）
            </span>
          )
        ) : sessionId ? (
          <span>支持检索完整会话历史（当前已加载 {messages.length} 条）</span>
        ) : (
          <span>已在当前加载的 {messages.length} 条消息中准备就绪</span>
        )}
      </div>

      {remoteLoading && normalizedQuery ? (
        <p className="in-chat-search__status" data-testid="in-chat-search-loading">
          <span className="spinner" aria-hidden="true" />
          正在搜索历史消息…
        </p>
      ) : null}

      {!normalizedQuery ? (
        <p className="in-chat-search__empty">
          输入关键词搜索聊天记录，点击结果可立即定位到对应消息。
        </p>
      ) : activeHits.length === 0 && !remoteLoading ? (
        <div className="in-chat-search__empty" data-testid="in-chat-search-empty">
          <p>
            {usingRemote
              ? `未在会话历史中找到「${normalizedQuery}」。`
              : `在已加载的 ${messages.length} 条消息中未找到「${normalizedQuery}」。`}
          </p>
        </div>
      ) : activeHits.length > 0 ? (
        <ul className="in-chat-search__list" data-testid="in-chat-search-results">
          {activeHits.map((hit) => {
            const targetId = hit.messageId;
            return (
              <li key={hit.key} className="in-chat-search__row">
                <button
                  type="button"
                  className="in-chat-search__item"
                  data-testid="in-chat-search-result"
                  disabled={!targetId}
                  onClick={() => {
                    if (targetId) onJumpToMessage(targetId);
                  }}
                >
                  <span className="in-chat-search__item-head">
                    <span className="in-chat-search__sender">{hit.senderLabel}</span>
                    <span className="in-chat-search__time">
                      {formatSessionTime(hit.createdAt)}
                    </span>
                  </span>
                  <span className="in-chat-search__snippet">
                    {buildHighlightedSnippet(hit.searchableText, normalizedQuery)}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      ) : null}

      {usingRemote && remoteHasMore && oldestRemoteSequence !== null ? (
        <div className="in-chat-search__footer">
          <button
            type="button"
            className="button button--small in-chat-search__load-older"
            data-testid="in-chat-search-load-more"
            disabled={remoteLoadingMore}
            onClick={handleLoadMoreRemote}
          >
            {remoteLoadingMore ? '正在加载更多匹配…' : '加载更多匹配'}
          </button>
        </div>
      ) : !usingRemote && hasMoreHistory ? (
        <div className="in-chat-search__footer">
          <button
            type="button"
            className="button button--small in-chat-search__load-older"
            data-testid="in-chat-search-load-older"
            disabled={loadingOlder}
            onClick={onLoadOlder}
          >
            {loadingOlder ? '正在加载更早历史…' : '加载更早的历史消息继续搜'}
          </button>
        </div>
      ) : null}
    </section>
  );
}
