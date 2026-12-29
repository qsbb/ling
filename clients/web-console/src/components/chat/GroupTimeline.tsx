import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { explainError } from '../../errors';
import { formatDateTime } from '../../format';
import { navigate } from '../../route';
import { groupPath, groupSessions, type Group, type Received, type Timeline } from '../../groupSessions';
import type { SessionRecord } from '../../types';
import { buildServerMessage, SESSION_LIST_POLL_MS } from '../../useChat';
import { MessageList } from '../MessageList';
import { GroupSources, label, openOriginal, routes } from './GroupSources';
import './group-timeline.css';

type Props = {
  id: string; speaker: string | null; session: SessionRecord; owner: boolean; operator: boolean;
  onRefresh: () => void; density: 'comfortable' | 'compact'; openSettings: () => void;
  preview: (src: string, alt?: string, signal?: AbortSignal) => void;
};

export function GroupTimeline({ id, speaker, session, owner, operator, onRefresh, density, preview, openSettings }: Props) {
  const [group, setGroup] = useState<Group>();
  const [page, setPage] = useState<Timeline>();
  const [source, setSource] = useState('');
  const [term, setTerm] = useState('');
  const [search, setSearch] = useState('');
  const [expanded, setExpanded] = useState(false);
  const [forgotten, setForgotten] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  const [sender, setSender] = useState('');
  const controller = useRef<AbortController | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const scroll = useRef<{ top: number; height: number } | 'end' | null>('end');
  const loaded = useRef<Timeline | undefined>(undefined);

  const read = useCallback(async (mode: 'fresh' | 'older' | 'refresh') => {
    if (controller.current && mode === 'refresh') return;
    const prior = loaded.current;
    if (mode === 'older' && !prior?.next_before) return;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    const signal = request.signal;
    setBusy(true);
    if (mode === 'fresh') { setPage(undefined); loaded.current = undefined; }
    try {
      const [detail, first] = await Promise.all([
        groupSessions.get(id, signal),
        groupSessions.list(id, search, source, signal, mode === 'older' ? prior?.next_before ?? undefined : undefined, speaker),
      ]);
      if (signal.aborted) return;
      if (first.revision !== detail.revision || mode === 'older' && first.revision !== prior?.revision) {
        throw new Error('群来源已变化，请重新读取。');
      }
      const node = scroller.current;
      const nearEnd = !node || node.scrollHeight - node.scrollTop - node.clientHeight < 48;
      const list = mode === 'older' ? [...first.messages, ...(prior?.messages ?? [])] : first.messages;
      const result = { ...first, messages: list };
      if (mode === 'older' && node) scroll.current = { top: node.scrollTop, height: node.scrollHeight };
      else scroll.current = nearEnd || mode === 'fresh' ? 'end' : null;
      if (prior?.revision !== detail.revision) setSender('');
      setGroup(detail); setError(''); setPage(result); loaded.current = result;
    } catch (err) {
      if (!signal.aborted) {
        setError(explainError(err).reason || '群记录读取失败。');
        setPage(undefined); loaded.current = undefined;
        setGroup(undefined); setSender('');
      }
    } finally {
      if (!signal.aborted) { setBusy(false); controller.current = null; }
    }
  }, [id, search, source, speaker]);
  useEffect(() => {
    void read('fresh');
    return () => controller.current?.abort();
  }, [read, reload, session.group_revision]);
  useEffect(() => {
    if (loaded.current && !expanded && (loaded.current.messages.length <= 50 || !source && !search && !page?.next_before))
      void read('refresh');
  }, [session.message_count, session.last_message_at, read]);
  useEffect(() => {
    // Keep the visible tail fresh without jumping away from a page of older originals.
    const refresh = () => {
      if (!expanded && !document.hidden && loaded.current && loaded.current.messages.length <= 50) void read('refresh');
    };
    const timer = window.setInterval(refresh, SESSION_LIST_POLL_MS);
    window.addEventListener('focus', refresh);
    return () => { window.clearInterval(timer); window.removeEventListener('focus', refresh); };
  }, [expanded, read]);
  useLayoutEffect(() => {
    const node = scroller.current;
    const anchor = scroll.current;
    if (!node || !anchor || !page) return;
    node.scrollTop = anchor === 'end' ? node.scrollHeight : anchor.top + node.scrollHeight - anchor.height;
    scroll.current = null;
  }, [page]);
  const items = useMemo(() => (page?.messages ?? []).map(row => ({
    ...buildServerMessage({ ...row, created_at: row.occurred_at }), retriable: false,
  })), [page]);
  const originals = useMemo(() => new Map(page?.messages.map(row => [row.message_id, row])), [page]);
  const windows = new Map<string, (Group['sources'])[number]>();
  for (const row of group?.sources ?? []) if (!row.excluded) windows.set(row.window_id, row);
  const available = group ? routes(group).filter(s => s.can_participate && !s.send_unavailable_reason) : [];
  const selected = available.length === 1 ? available[0] : available.find(s => s.window_id === sender);
  const primary = group?.sources.find(s => s.window_id === group.primary && s.can_participate);
  function originLink(row?: Received) {
    if (!row) return null;
    const received = formatDateTime(row.received_at);
    return <button type="button" className="group-line__origin" title={'收件时间 ' + received + ' · 查看原件'}
      onClick={() => openOriginal(row.window_id, row.message_id)}>
      {row.receiver} · {row.role === 'actor' ? row.delivery_confirmed_at ? '已确认发出' : '发出未确认'
        : row.history_only ? '历史补档' : row.record_only ? '仅留档' : '接收'} · #{row.sequence} ↗
    </button>;
  }
  return <>
    <div className="group-line__bar">
      <select className="input" aria-label="筛选接收账号" value={source}
        onChange={event => setSource(event.target.value)}>
        <option value="">全部来源</option>
        {[...windows.values()].map(s => <option value={s.window_id} key={s.window_id}>{label(s)}</option>)}
      </select>
      <form role="search" onSubmit={e => { e.preventDefault(); setSearch(term.trim()); }}>
        <input type="search" aria-label="搜索本群" className="input" placeholder="搜索本群" maxLength={128}
          value={term} onChange={e => { setTerm(e.target.value); if (!e.target.value) setSearch(''); }} />
        <button type="submit" className="ghost-button">搜索</button>
      </form>
      <button type="button" className="ghost-button" onClick={() => setExpanded(true)} disabled={!group}>
        群来源与参与</button>
    </div>
    <div className="group-line__info">
      <span>{!group ? '群记录' : group.paused ? '已暂停自动参与' :
        primary ? '普通入口 ' + primary.receiver : '暂无普通入口'}</span>
      {speaker !== null ? <>
        <span role="status">仅显示所选账号的群发言{search ? ' · “' + search + '”' : ''}</span>
        <button type="button" className="ghost-button" onClick={() => navigate(groupPath(session.session_id, id))}>
          查看全群发言
        </button>
      </> : <span>{search ? '正在查找“' + search + '”' : source ? '按原窗口查看' : '未核实为同一事件的收件分别显示'}</span>}
      <button type="button" className="ghost-button" disabled={busy} onClick={() => setReload(n => n + 1)}>刷新</button>
    </div>
    <div className="messages group-line__messages" ref={scroller} aria-label="群汇总记录">
      {forgotten && <p className="card__hint" role="status">已处理本群遗忘。原回执与手填设定保留。</p>}
      {error ? <p role="alert" className="field__error">{error}</p> : page && !items.length ?
        <div className="messages__empty"><p>{search ? '未找到匹配消息' :
            speaker !== null ? '此账号在当前范围内没有可查看的发言' : '暂无可查看的聊天原件'}</p>
          {speaker === null && <p className="card__hint">导入的摘要可在群来源中核对数量。</p>}</div> :
        <MessageList variant="group" messages={items} loading={busy && !page} live={null} activeTurn={null}
          actorAvatarUrl={session.actor_avatar_url} density={density} receiveOnly
          hasMoreHistory={Boolean(page?.next_before)} loadingOlder={busy && Boolean(page?.next_before)}
          onLoadOlder={() => void read('older')} onPreviewImage={preview} onOpenSettings={openSettings}
          onRetry={() => {}} onResend={() => {}} onStop={() => {}}
          renderSource={message => originLink(originals.get(message.key))} />}
    </div>
    {operator && group && <div className="group-line__footer">
      {available.length > 1 ?
        <select aria-label="本次手动发言账号" className="input" value={sender} onChange={e => setSender(e.target.value)}>
          <option value="">选择本次发言账号</option>
          {available.map(s => <option key={s.window_id} value={s.window_id}>{label(s)}</option>)}
        </select> : selected ? <span>发言账号 {selected.receiver}</span> : <span>当前没有可发送的账号，可查看群来源。</span>}
      {!!available.length && <button className="button" disabled={!selected} type="button"
        onClick={() => selected && openOriginal(selected.window_id)}>前往发言</button>}
    </div>}
    {expanded && group && <GroupSources group={group} owner={owner} close={() => setExpanded(false)}
      onForget={() => {
        controller.current?.abort(); loaded.current = undefined;
        setPage(undefined); setSender(''); setSearch(''); setTerm(''); setSource('');
        setForgotten(true); setExpanded(false); setReload(n => n + 1); onRefresh();
      }}
      onRefresh={result => { setGroup(result); setSender(''); setSource(''); setReload(n => n + 1); onRefresh(); }} />}
  </>;
}
