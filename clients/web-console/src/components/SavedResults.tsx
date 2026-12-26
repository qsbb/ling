import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ApiError, request } from '../api';
import { formatDateTime } from '../format';
import { privateSourcesChanged, watchManuscriptSelection, watchPrivateSources } from '../privateWorks';
import type { UiMessage } from '../useChat';
import { WorkTrial } from './WorkTrial';
import './saved-results.css';

type Entry = {
  id: string; revision: number; ref: number; title: string; at: string;
  invitation?: number; grant?: string; message_id?: string; expires_at?: string;
};

type Span = [number, number];
type Manuscript = { body: string; last_quote?: Span; last_quote_message_id?: string; bookmark?: Span };

function splitPassage(body: string, position?: Span | null) {
  if (!position) return;
  // The server counts Unicode code points. JS string offsets count UTF-16 units.
  const [start, end] = position;
  const letters = Array.from(body);
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || start >= end || end > letters.length) return;
  return {
    position,
    before: letters.slice(0, start).join(''),
    quote: letters.slice(start, end).join(''),
    after: letters.slice(end).join(''),
  };
}

type Highlight = NonNullable<ReturnType<typeof splitPassage>>;

function editionPath(root: string, entry: Entry, action = '') {
  const grant = entry.invitation ? '?grant=' + encodeURIComponent(entry.grant ?? entry.invitation) : '';
  return root + '/' + encodeURIComponent(entry.id) + '/' + entry.revision + '/' + entry.ref + action + grant;
}

function live(item: Entry) {
  return !item.invitation || !!item.expires_at && Date.parse(item.expires_at) > Date.now();
}

function stillReadable(item: Entry, latest: Entry[]) {
  return live(item) && latest.some(entry => entry.id === item.id && entry.invitation === item.invitation
    && entry.grant === item.grant
    && entry.ref === item.ref && entry.revision === item.revision && entry.message_id === item.message_id && live(entry));
}

function indexPath(session: string) {
  return '/v1/sessions/' + encodeURIComponent(session) + '/saved-results';
}

/** The bubble is only a shortcut. A new click must authorize the exact edition again. */
export function useInvitations(session: string | undefined, messages: UiMessage[]) {
  const [entries, set] = useState<{ session: string; data: Entry[]; checking?: boolean }>();
  const candidates = messages.filter(m => m.proactive && m.messageId && !m.recalledAt)
    .map(m => m.messageId).join(',');
  useEffect(() => {
    if (!session || !candidates) { set(undefined); return; }
    let version = 0;
    let timer: number | undefined;
    const refresh = async () => {
      const ticket = ++version;
      window.clearTimeout(timer);
      try {
        const result = await request<Entry[]>(indexPath(session) + '?invitations_only=true', {cache: 'no-store'});
        if (ticket !== version) return;
        const data = result.filter(e => e.invitation && e.message_id && live(e));
        set({session, data});
        if (data.length) {
          const end = Math.min(...data.map(i => Date.parse(i.expires_at!)));
          timer = window.setTimeout(refresh, Math.min(end - Date.now(), 2147483647));
        }
      } catch {
        if (ticket === version) set(undefined);
      }
    };
    void refresh();
    const stop = watchPrivateSources(() => {
      set(previous => previous && {...previous, checking:true});
      void refresh();
    });
    const focus = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', focus);
    return () => {
      ++version;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', focus);
      stop();
    };
  }, [session, candidates]);
  return (message: UiMessage) => {
    if (!entries || entries.session !== session || !message.proactive || message.recalledAt) return;
    const entry = entries.data.find(e => e.message_id === message.messageId && live(e));
    return entry && {...entry, checking:!!entries.checking};
  };
}

export function SavedResults({ session, direct, onReply, onJumpToMessage }: {
  session: string; direct?: Entry & { checking?: boolean };
  onReply?: (messageId: string, text: string, passage?: string) => void | string;
  onJumpToMessage?: (messageId: string) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const manuscript = useRef<HTMLPreElement>(null);
  const highlight = useRef<HTMLElement>(null);
  const [destination, jump] = useState<{ target: Highlight }>();
  const [open, toggle] = useState(false);
  const [items, list] = useState<Entry[]>([]);
  const [reading, show] = useState<{
    item: Entry; body: string; quote?: Highlight; quoteMessageId?: string; bookmark?: Highlight;
  } | null>(null);
  const [confirm, ask] = useState(false);
  const [trial, openTrial] = useState(false);
  const [busy, pending] = useState<'reading' | 'closing' | 'quoting' | 'saving' | 'locating' | null>(null);
  const [passage, select] = useState<{ text: string; position: Span }>();
  const [draftError, warn] = useState('');
  const [error, report] = useState(false);
  const [checkingList, checkList] = useState(false);
  const checking = checkingList || !!direct?.checking;
  const hasShortcutIndex = direct?.checking !== undefined;
  const scrollTop = useRef(0);
  const version = useRef(0);
  const root = indexPath(session);
  const canReply = !!(onReply && reading?.item.invitation && reading.item.message_id);
  const parts = destination?.target ?? reading?.bookmark ?? reading?.quote;

  useLayoutEffect(() => {
    if (destination) highlight.current?.scrollIntoView({block:'center'});
  }, [destination]);

  useLayoutEffect(() => {
    const pane = manuscript.current?.parentElement;
    if (!checking && pane) pane.scrollTop = scrollTop.current;
  }, [checking, trial]);

  // The first visible frame must already accept a selection.
  useLayoutEffect(() => {
    if (!manuscript.current || !reading?.item.invitation || busy || confirm) return;
    return watchManuscriptSelection(manuscript.current, (text, start) => {
      const end = start + Array.from(text).length;
      select(text && Array.from(reading.body).slice(start, end).join('') === text
        ? {text, position:[start, end]} : undefined);
      warn('');
    });
  }, [reading, busy, confirm, checking, trial]);

  function clearSelection() {
    // A live browser Range can shift to other text as the highlight moves.
    const selection = window.getSelection();
    if (selection?.rangeCount === 1 && manuscript.current?.contains(selection.getRangeAt(0).commonAncestorContainer)) {
      selection.removeAllRanges();
    }
    select(undefined);
    warn('');
  }

  function locate(target: Highlight) {
    clearSelection();
    jump({target});
  }

  function invalidate() {
    ++version.current;
    openTrial(false);
    checkList(false);
    jump(undefined);
    clearSelection();
    list([]);
    show(null);
    pending(null);
    report(true);
    ask(false);
  }

  const load = async (entry?: Entry, revoke = false) => {
    const current = ++version.current;
    openTrial(false);
    scrollTop.current = 0;
    jump(undefined);
    clearSelection();
    pending(revoke ? 'closing' : 'reading');
    ask(false);
    report(false);
    show(null);
    try {
      if (!entry) {
        const result = await request<Entry[]>(root, { cache: 'no-store' });
        if (version.current === current) list(result.filter(live));
      } else {
        if (revoke) {
          await request(editionPath(root, entry, '/withdraw'), {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
          });
          if (version.current === current) list(old => old.filter(i => i.id !== entry.id && live(i)));
          if (entry.invitation) privateSourcesChanged('access');
        } else {
          const result = await request<Manuscript>(editionPath(root, entry), { cache: 'no-store' });
          if (version.current === current) {
            if (!live(entry)) invalidate();
            else show({
              item: entry, body: result.body,
              quote: entry.invitation ? splitPassage(result.body, result.last_quote) : undefined,
              quoteMessageId: entry.invitation ? result.last_quote_message_id : undefined,
              bookmark: entry.invitation ? splitPassage(result.body, result.bookmark) : undefined,
            });
          }
        }
      }
    } catch {
      if (version.current === current) invalidate();
    } finally {
      if (version.current === current) pending(null);
    }
  };

  useEffect(() => {
    if (!open) return;
    ref.current?.showModal();
    return () => { ++version.current; };
  }, [open]);

  useEffect(() => {
    if (!open || error || busy === 'closing' || (reading && !reading.item.invitation)) return;
    const invitations = reading ? [reading.item] : items.filter(item => item.invitation);
    if (!invitations.length && !busy) return;
    if (!invitations.length) return watchPrivateSources(invalidate);
    let active = true;
    let requestId = 0;
    let pendingCheck: 'background' | 'change' | undefined;
    function prune(latest?: Entry[]) {
      const valid = (item: Entry) => latest ? stillReadable(item, latest) : live(item);
      if (reading && !valid(reading.item)) { invalidate(); return; }
      // Closing the current reading can reveal the underlying list again.
      if (items.some(item => item.invitation && !valid(item))) {
        list(rows => rows.filter(item => !item.invitation || valid(item)));
      }
    }
    // Broadcasts reveal no identifiers. Hide the page while we check this
    // permission, keeping unrelated manuscripts and the reader's place.
    const verify = async (changed = false) => {
      if (changed) {
        if (busy) { invalidate(); return; }
        // The chat shortcut already refreshes this same index.
        if (hasShortcutIndex) return;
        checkList(true);
      } else if (document.hidden || pendingCheck) return;
      const ticket = ++requestId;
      pendingCheck = changed ? 'change' : 'background';
      try {
        const latest = await request<Entry[]>(root + '?invitations_only=true', { cache: 'no-store' });
        if (active && ticket === requestId) prune(latest);
      } catch {
        if (active && ticket === requestId) invalidate();
      } finally {
        if (active && ticket === requestId) {
          pendingCheck = undefined;
          checkList(false);
        }
      }
    };
    const unsubscribe = watchPrivateSources(() => void verify(true));
    const focus = () => void verify();
    const interval = window.setInterval(focus, 5000);
    const end = Math.min(...invitations.map(i => Date.parse(i.expires_at!)));
    const remaining = end - Date.now();
    const expire = () => {
      // A covered list is filtered against both the clock and the new index
      // before redisplay. Replacing it now would cancel the pending check.
      if (reading || pendingCheck !== 'change') prune();
    };
    const expiry = remaining <= 2147483647 ? window.setTimeout(expire, Math.max(0, remaining)) : undefined;
    document.addEventListener('visibilitychange', focus);
    return () => {
      active = false;
      unsubscribe();
      window.clearTimeout(expiry);
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', focus);
    };
  }, [open, items, reading, busy, error, root, hasShortcutIndex]);

  const close = () => {
    ++version.current;
    openTrial(false);
    checkList(false);
    jump(undefined);
    ref.current?.close();
    clearSelection();
    toggle(false);
    show(null);
    list([]);
    ask(false);
  };

  async function bookmark(position: Span | null) {
    if (!reading?.item.invitation || busy) return;
    const ticket = ++version.current;
    pending('saving');
    warn('');
    try {
      const result = await request<{bookmark: Span | null}>(editionPath(root, reading.item, '/bookmark'), {
        method: 'PUT', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ bookmark: position, expected: reading.bookmark?.position ?? null }),
      });
      if (ticket !== version.current) return;
      if (!live(reading.item)) { invalidate(); return; }
      clearSelection();
      jump(undefined);
      show({...reading, bookmark: splitPassage(reading.body, result.bookmark)});
    } catch (cause) {
      if (ticket !== version.current) return;
      if (cause instanceof ApiError && cause.status === 409) warn('书签已在别处更新，请重新打开作品。');
      else if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) invalidate();
      else warn('未能确认书签，请重新打开作品核对。');
    } finally {
      if (ticket === version.current) pending(null);
    }
  }

  async function revisit() {
    if (busy || !onJumpToMessage || !reading?.quote || !reading.quoteMessageId) return;
    const {item, body, quote, quoteMessageId} = reading;
    const ticket = ++version.current;
    pending('locating');
    warn('');
    try {
      // Another device can quote exactly the same words in a different message.
      const latest = await request<Manuscript>(editionPath(root, item), { cache: 'no-store' });
      if (ticket !== version.current) return;
      if (!live(item) || latest.body !== body) { invalidate(); return; }
      if (latest.last_quote_message_id !== quoteMessageId || latest.last_quote?.[0] !== quote.position[0]
        || latest.last_quote[1] !== quote.position[1]) {
        jump(undefined);
        show({...reading, quote:undefined, quoteMessageId:undefined});
        warn('引用消息已变化，请重新打开这一稿。');
        return;
      }
      close();
      onJumpToMessage(quoteMessageId);
    } catch {
      if (ticket === version.current) invalidate();
    } finally {
      if (ticket === version.current) pending(null);
    }
  }

  async function reply() {
    if (!onReply || !reading?.item.message_id || !reading.item.invitation || busy) return;
    const {item} = reading;
    const id = reading.item.message_id;
    if (!passage) {
      close();
      onReply(id, item.title);
      return;
    }
    const ticket = ++version.current;
    pending('quoting');
    try {
      const latest = await request<Entry[]>(root + '?invitations_only=true', { cache: 'no-store' });
      if (ticket !== version.current) return;
      if (!stillReadable(item, latest)) { invalidate(); return; }
      const reason = onReply(id, item.title, passage.text);
      if (reason) warn(reason);
      else close();
    } catch {
      if (ticket === version.current) invalidate();
    } finally {
      if (ticket === version.current) pending(null);
    }
  }

  return <>
    <button type="button" className={direct ? 'button button--small saved-results__read' : 'ghost-button'}
      disabled={direct?.checking}
      onClick={() => { toggle(true); void load(direct); }}>{direct ? '读这一稿' : '取阅作品'}</button>
    {open && <dialog className="saved-results" ref={ref} aria-label={trial ? '试改这一稿' : '本会话的定稿'} onCancel={close}>
      <header><h2>{trial ? '试改这一稿' : '本会话的定稿'}</h2>
        <button type="button" className="ghost-button" onClick={close}>关闭</button></header>
      {checking ? <p role="status">正在核对许可…</p>
        : busy === 'reading' || busy === 'closing' ? <p role="status">{busy === 'closing' ? '正在关闭取阅…' : '读取中…'}</p>
        : error ? <p role="alert">作品或权限已变化，请重新打开。</p>
        : trial && reading?.item.invitation ? <WorkTrial
          url={editionPath(root, reading.item, '/trial')}
          cancelUrl={id => editionPath(root, reading.item, '/trial/' + encodeURIComponent(id))}
          body={reading.body} edition={reading.item}
          back={() => openTrial(false)} unavailable={invalidate}
        /> : reading ? <>
          {reading.item.invitation && <small className="saved-results__meta">
            受邀阅读 · 截止 {formatDateTime(reading.item.expires_at)}
            {(reading.bookmark || reading.quote) && <span>
              {reading.bookmark && <button type="button" className="ghost-button" disabled={!!busy}
                onClick={() => locate(reading.bookmark!)}>回到书签</button>}
              {reading.quote && <button type="button" className="ghost-button" disabled={!!busy}
                onClick={() => locate(reading.quote!)}>定位上次引用</button>}
            </span>}
          </small>}
          <section className="saved-results__page" aria-label="阅读区" tabIndex={0}
            onScroll={e => { scrollTop.current = e.currentTarget.scrollTop; }}>
            <h3>{reading.item.title}</h3>
            <pre ref={manuscript}>{parts
              ? <>{parts.before}<mark ref={highlight}>{parts.quote}</mark>{parts.after}</>
              : reading.body}</pre>
          </section>
          {reading.item.invitation && !confirm && <div className="saved-results__passage">
            {passage ? <>
              <q>{passage.text}</q>
              <small>已选 {passage.position[1] - passage.position[0]} 字{canReply ? '，发送后会留在私聊里。' : ''}</small>
              <span>
                <button type="button" className="ghost-button" disabled={!!busy}
                  onClick={() => void bookmark(passage.position)}>{reading.bookmark ? '移动书签' : '存书签'}</button>
                <button type="button" className="ghost-button" disabled={!!busy} onClick={clearSelection}>清除选段</button>
              </span>
            </> : destination && destination.target === reading.quote && reading.quoteMessageId && onJumpToMessage ? <>
              <small>这里是你上次引用的原句。</small>
              <span><button type="button" className="ghost-button" disabled={!!busy}
                onClick={() => void revisit()}>{busy === 'locating' ? '正在核对…' : '回看那条消息'}</button></span>
            </> : reading.bookmark ? <>
              <small role="status">书签仅自己可见，随本次取阅失效。</small>
              <span><button type="button" className="ghost-button" disabled={!!busy}
                onClick={() => void bookmark(null)}>移除书签</button></span>
            </> : <small>选中正文，可以存书签{canReply ? '或带上选段回复' : ''}。</small>}
            {!passage && <button type="button" className="ghost-button" disabled={!!busy}
              onClick={() => { clearSelection(); openTrial(true); }}>试改这一稿</button>}
          </div>}
          {draftError && <p role="alert">{draftError}</p>}
          <footer>
            {!direct && <button className="ghost-button" disabled={!!busy} onClick={() => void load()}>返回列表</button>}
            {confirm ? <>
              <span>{reading.item.invitation
                ? '关闭后无法再从这里取阅，本次试改和书签也会移除。她在考虑其他邀请时不会再回看这次邀请的回复。'
                : '关闭后将无法再从这里取阅。'}</span>
              <button className="button button--small" onClick={() => void load(reading.item, true)}>确认关闭取阅</button>
              <button className="ghost-button" onClick={() => ask(false)}>取消</button>
            </> : <>
              <button className="ghost-button" disabled={!!busy} onClick={() => { clearSelection(); ask(true); }}>关闭本项取阅</button>
              {canReply && <button className="button button--small" disabled={!!busy} onClick={() => void reply()}>
                {busy === 'quoting' ? '正在核对许可…' : passage ? '带上选段回复' : '回复这次邀请'}
              </button>}
            </>}
          </footer>
        </> : !items.length ? <p>还没有可取阅的定稿。</p> :
          items.map(item => <button type="button" className="saved-results__item" key={item.id} onClick={() => void load(item)}>
            {item.title}<small>{item.invitation ? '受邀阅读 · 截止 ' + formatDateTime(item.expires_at)
              : '第 ' + item.revision + ' 版 · ' + new Date(item.at).toLocaleDateString()}</small>
          </button>)}
    </dialog>}
  </>;
}
