import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ApiError } from '../api';
import { openPaper, paperKey, wallTime, type Desk, type Paper } from './manuscripts';
import './desk.css';

function Notice({ message, action, onAction }: {
  message: string; action?: string; onAction?: () => void;
}) {
  return <div className="desk-notice">
    <svg viewBox="0 0 72 56" width="72" height="56" aria-hidden="true" fill="none" stroke="currentColor"
      strokeWidth="1.5" strokeLinejoin="round">
      <path d="M9 23 18 5h36l9 18v21l-5 6H14l-5-6z" fill="var(--accent-soft)" />
      <path d="M9 23h54M9 39h54m-49-14v11m44-11v11" />
      <path d="M31 23h10v8H31zM32 10c-3 6 4 9 10 5-5 8-19 1-10-5Z" fill="currentColor" />
    </svg>
    <p role="status">{message}</p>
    {onAction && <button className="dorm-link" type="button" onClick={onAction}>{action}</button>}
  </div>;
}

export function DeskReader({ desk: { snapshot, refresh } }: { desk: Desk }) {
  const [cursor, choose] = useState<string>();
  const pages = snapshot.status === 'ready' ? snapshot.shelf.pages : [];
  const index = cursor ? pages.findIndex(item => paperKey(item) === cursor) : 0;
  const item = pages[index];
  // Pin the exact sheet. A new arrival or a late refresh cannot turn the page.
  useEffect(() => { if (!cursor && item) choose(paperKey(item)); }, [cursor, item]);
  const unavailable = useCallback(() => {
    choose('withdrawn');
    refresh();
  }, [refresh]);

  if (snapshot.status === 'loading') return <Notice message="正在核对手稿…" />;
  if (snapshot.status === 'denied') return <Notice message="当前账号无法查看手稿。" />;
  if (snapshot.status === 'unavailable') {
    return <Notice message="暂时无法读取手稿匣。" action="重新读取" onAction={refresh} />;
  }
  if (!pages.length) return <Notice message="暂时没有可读的手稿。" action="刷新" onAction={refresh} />;
  if (!item) return <Notice message="刚才那一稿已经变化或不再可读。"
    action="看看现在的手稿" onAction={() => choose(undefined)} />;
  return <Reading item={item} total={pages.length} index={index} turn={i => choose(paperKey(pages[i]!))}
    unavailable={unavailable} />;
}

function Reading({ item, total, index, turn, unavailable }: {
  item: Paper; total: number; index: number; turn: (index: number) => void; unavailable: () => void;
}) {
  const { kind, id, version, at, sealed } = item;
  const key = paperKey(item);
  const [retry, attempt] = useState(0);
  const [reading, show] = useState<{ key: string; text?: string }>();
  const [full, expand] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const sheet = useRef<HTMLElement>(null);
  const resize = useRef<HTMLButtonElement>(null);
  const position = useRef<number | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    show(undefined);
    queueMicrotask(() => {
      if (signal.aborted) return;
      void openPaper({ kind, id, version }, signal).then(text => {
        if (!signal.aborted) show({ key, text });
      }).catch(error => {
        if (signal.aborted) return;
        if (error instanceof ApiError && [401, 403, 404, 409].includes(error.status)) unavailable();
        else show({ key });
      });
    });
    return () => controller.abort();
  }, [id, kind, version, key, retry, unavailable]);

  function toggle() {
    const el = sheet.current;
    position.current = el ? el.scrollTop / Math.max(1, el.scrollHeight - el.clientHeight) : 0;
    expand(!full);
  }
  useLayoutEffect(() => {
    const modal = dialog.current;
    modal?.showModal();
    const el = sheet.current;
    if (position.current !== null) {
      if (el) el.scrollTop = position.current * (el.scrollHeight - el.clientHeight);
      resize.current?.focus({ preventScroll: true });
    }
    return () => modal?.close();
  }, [full]);

  const current = reading?.key === key ? reading : undefined;
  const text = current?.text ?? '';
  // Treat the entire manuscript as inert text, including markup and links.
  const heading = text.match(/^\s*#{1,6}[ \t]+([^\r\n]+)\r?\n+/);
  const date = at ? (kind === 'work' ? '存于 ' : '起笔于 ') + at.slice(0, 4) + ' 年 ' + wallTime(at) : '';
  const content = <div className="desk-reading">
    <div className="desk-controls">
      {total > 1 && <button type="button" aria-label="上一份手稿" disabled={index === 0}
        onClick={() => turn(index - 1)}>‹</button>}
      <span aria-live="polite">{total > 1 ? `${index + 1} / ${total}` : '本地存稿'}</span>
      {total > 1 && <button type="button" aria-label="下一份手稿" disabled={index + 1 === total}
        onClick={() => turn(index + 1)}>›</button>}
      <button type="button" className="desk-zoom" ref={resize} onClick={toggle}>
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor"
          strokeWidth="1.5" strokeLinecap="round" aria-hidden="true">
          <path d={full ? 'M2 6h4V2m4 12v-4h4' : 'M2 6V2h4m8 8v4h-4'} />
        </svg>{full ? '回到小屋' : '放大阅读'}
      </button>
    </div>
    {!current ? <p role="status">正在打开这一稿…</p> : !text
      ? <Notice message="这份手稿暂时无法打开。" action="重试" onAction={() => attempt(n => n + 1)} />
      : <article key={key} ref={sheet} className="desk-paper" data-sealed={sealed} tabIndex={0} aria-label="手稿正文">
        <div className="desk-byline">
          <strong>{kind === 'draft' ? '试写的私稿' : sealed ? '已核对的成稿' : '已保存的作品稿'}</strong>
          {at && <time dateTime={at}>{date}</time>}
        </div>
        {heading && <h3>{heading[1]}</h3>}
        <pre>{heading ? text.slice(heading[0].length) : text}</pre>
        <div className="desk-colophon" aria-hidden="true">☾</div>
      </article>}
  </div>;
  return full
    ? <dialog ref={dialog} className="desk-full" aria-label="放大阅读手稿" onCancel={e => {
        e.preventDefault();
        e.stopPropagation();
        toggle();
      }}>{content}</dialog>
    : content;
}
