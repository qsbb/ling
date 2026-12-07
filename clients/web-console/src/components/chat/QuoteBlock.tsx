import type { ReactElement } from 'react';
import './quote-block.css';

export interface QuoteReference {
  messageId: string | null;
  senderName: string;
  excerpt: string;
}

const MAX_EXCERPT_LEN = 120;
const QUOTE_LINE_RE =
  /^> \[quote:([^|\]]*)\|([^\]]*)\][ \t]*([^\r\n]*)(?:\r?\n\r?\n|\r?\n|$)([\s\S]*)$/;

function sanitizeId(value: string | null): string {
  if (!value) return '';
  return value.replace(/[\r\n|[\]]+/g, '').trim();
}

function sanitizeSender(value: string): string {
  const cleaned = value.replace(/[\r\n|[\]]+/g, ' ').replace(/\s+/g, ' ').trim();
  return cleaned || '消息';
}

function sanitizeExcerpt(value: string): string {
  const cleaned = value.replace(/\r?\n+/g, ' ').replace(/\s+/g, ' ').trim();
  if (cleaned.length <= MAX_EXCERPT_LEN) return cleaned;
  return `${cleaned.slice(0, MAX_EXCERPT_LEN - 1)}…`;
}

export function formatQuotedMessageText(quote: QuoteReference, body: string): string {
  const id = sanitizeId(quote.messageId);
  const safeSender = sanitizeSender(quote.senderName);
  const safeExcerpt = sanitizeExcerpt(quote.excerpt);
  return `> [quote:${id}|${safeSender}] ${safeExcerpt}\n\n${body}`;
}

export function parseQuotedMessageText(text: string): { quote: QuoteReference | null; body: string } {
  const matched = QUOTE_LINE_RE.exec(text);
  if (!matched) {
    return { quote: null, body: text };
  }
  const rawId = (matched[1] ?? '').trim();
  const rawSender = (matched[2] ?? '').trim();
  const rawExcerpt = (matched[3] ?? '').trim();
  const body = matched[4] ?? '';
  return {
    quote: {
      messageId: rawId || null,
      senderName: rawSender || '消息',
      excerpt: rawExcerpt,
    },
    body,
  };
}

export function QuoteBlock({
  quote,
  own = false,
  onJump,
}: {
  quote: QuoteReference;
  own?: boolean;
  onJump?: (messageId: string) => void;
}): ReactElement {
  const clickable = Boolean(quote.messageId && onJump);
  const excerpt = quote.excerpt.trim() || '（原消息）';
  const className = [
    'quote-block',
    own ? 'quote-block--own' : '',
    clickable ? 'quote-block--clickable' : '',
  ]
    .filter(Boolean)
    .join(' ');

  const inner = (
    <>
      <span className="quote-block__bar" aria-hidden="true" />
      <span className="quote-block__content">
        <span className="quote-block__sender">{quote.senderName}</span>
        <span className="quote-block__excerpt">{excerpt}</span>
      </span>
    </>
  );

  if (clickable && quote.messageId && onJump) {
    return (
      <button
        type="button"
        className={className}
        data-testid="quote-block"
        data-quote-message-id={quote.messageId}
        title="点击跳转到原消息"
        onClick={() => onJump(quote.messageId!)}
      >
        {inner}
      </button>
    );
  }

  return (
    <div
      className={className}
      data-testid="quote-block"
      data-quote-message-id={quote.messageId ?? undefined}
    >
      {inner}
    </div>
  );
}

export function QuoteComposerBar({
  quote,
  onCancel,
}: {
  quote: QuoteReference;
  onCancel: () => void;
}): ReactElement {
  const excerpt = quote.excerpt.trim() || '（原消息）';
  const shortExcerpt = excerpt.length > 60 ? `${excerpt.slice(0, 60)}…` : excerpt;
  return (
    <div className="quote-composer-bar" data-testid="quote-composer-bar" role="status">
      <span className="quote-composer-bar__bar" aria-hidden="true" />
      <div className="quote-composer-bar__body">
        <span className="quote-composer-bar__label">回复 {quote.senderName}</span>
        <span className="quote-composer-bar__excerpt" title={excerpt}>
          {shortExcerpt}
        </span>
      </div>
      <button
        type="button"
        className="quote-composer-bar__cancel"
        data-testid="quote-composer-cancel"
        aria-label="取消引用"
        onClick={onCancel}
      >
        ×
      </button>
    </div>
  );
}
