import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { navigate, routePath, sessionMode, useLocationHref } from '../route';
import { api } from '../api';
import { describeSession, unavailableLabel } from '../components/SessionSidebar';
import { formatRangeInZone } from '../life/timelineModel';
import { describeGeneration } from '../creativeGeneration';
import { usePanelPress } from './usePanelPress';
import { Studio } from './Studio';
import { useDesk, type Desk } from './manuscripts';
import { DeskReader } from './DeskReader';
import { ShareTrial } from './ShareTrial';
import type { Camera } from './scene';
import { ChevronIcon } from '../components/Icons';
import { VideoApp } from './video/VideoApp';
import { backVideo, tabs as videoTabs } from './video/shared';
import { useNarrowLayout } from '../shell';
import { AppDrawer, desktopPath, DeviceApps, Glyph, openPanel } from './AppGrid';
import { AppStatusContext, available, deviceLabel, deviceSource, names, type App, type Device, type OpenApp } from './apps';
import './dorm.css';

export type DormApp = App;
type Mode = 'room' | 'apps';
const links: Partial<Record<App, [string, string]>> = {
  wardrobe: ['管理人设与穿搭', '/persona?tab=appearance'],
  books: ['管理世界书', '/world?tab=lorebook'], web: ['查看世界书', '/world?tab=lorebook'],
  calendar: ['查看完整日程', '/world?tab=now'],
};
type ListApp = Exclude<OpenApp, Device | 'desk' | 'live' | 'desktop' | 'bilibili' | 'douyin'>;
type Entry = { id: string; title: string; meta: string; path?: string; ref?: string };
type Content = { rows: Entry[]; empty: string; notice?: string };

async function read(id: ListApp, owner: boolean, signal: AbortSignal): Promise<Content> {
  if (id === 'qq' || id === 'wx' || id === 'sessions') {
    const sessions = await api.listSessions({ ensureDefault: false, signal });
    return {
      rows: sessions.filter(s => !s.archived && sessionMode(s) === 'platform' &&
        (id === 'sessions' || (id === 'qq' ? s.channel === 'onebot' || s.channel === 'qqbot' : s.channel === 'wechat')))
        .map(s => {
          const { title, badge } = describeSession(s);
          const status = unavailableLabel(s) ?? (s.receive_only ? '只接收' : s.send_unavailable_reason ? '不能发送' : '');
          return {
            id: s.session_id, title,
            meta: [badge, s.peer_id, s.channel, s.sending_account, status].filter(Boolean).join(' · '),
            path: routePath({ name: 'chat', sessionId: s.session_id }),
          };
        }),
      empty: '暂无可见的平台会话',
    };
  }
  if (id === 'books' || id === 'web') {
    const { items } = await api.listKnowledge({ signal });
    return {
      rows: items.filter(i => id === 'books' || !!i.source_url).map(i => ({
        id: i.item_id, title: i.topic, meta: id === 'web' ? i.source_url! : i.claim,
      })),
      empty: id === 'web' ? '暂无带来源链接的资料' : '暂无知识条目',
      notice: id === 'web' ? '知识库中的网页来源' : '',
    };
  }
  if (id === 'wardrobe') {
    const { items, today } = await api.listWardrobe(signal);
    return {
      rows: items.map(item => ({
        id: item.outfit_id, title: item.name, meta: item.description_zh,
        path: '/persona?tab=appearance',
      })),
      empty: '衣柜里还没有穿搭',
      notice: today ? '今日穿搭 · ' + today.name : '今天还未选定穿搭',
    };
  }
  if (id === 'calendar') {
    const [day, creative] = await Promise.all([
      api.lifeTimeline(), owner ? api.listCreativeDrafts(signal).catch(() => null) : null,
    ]);
    const rows: Entry[] = [];
    for (const slot of day.segments) {
      if (slot.status !== 'current' || !slot.is_leaf) continue;
      const range = formatRangeInZone(slot.display_start_at, slot.display_end_at, day.display_timezone);
      rows.push({ id: slot.segment_id, title: slot.title, meta: range + (slot.commitment_level === 'confirmed' ? ' · 已约定' : ' · 计划'),
        ref: !slot.anchor_kind && slot.commitment_level === 'tentative' ? 'schedule_segment:' + slot.segment_id : undefined });
      for (const draft of creative?.drafts ?? []) {
        if (draft.origin?.segment_id === slot.segment_id) {
          rows.push({ id: draft.draft_id, title: draft.caption, meta: '这段计划下保存的草稿',
            path: draftPath(draft.draft_id), ref: 'creative_draft:' + draft.draft_id });
        }
      }
    }
    return { rows, empty: '当天暂无可见时段', notice: day.display_date + (owner && !creative ? ' · 关联草稿读取失败' : '') };
  }
  const { drafts } = await api.listCreativeDrafts(signal);
  return {
    rows: drafts.filter(d => id === 'album' ? !!d.image_url : d.kind === (id === 'cam' ? 'photo_share' : 'creative_sketch'))
      .map(d => ({
        id: d.draft_id, title: d.caption, path: draftPath(d.draft_id),
        ref: d.origin ? 'creative_draft:' + d.draft_id : undefined,
        meta: [d.origin && '来自「' + d.origin.title + '」', describeGeneration(d) || (d.image_url ? '已有图片' : '草稿')].filter(Boolean).join(' · '),
      })),
    empty: id === 'album' ? '暂无已生成的图片' : '暂无草稿',
  };
}

function draftPath(id: string) {
  return '/world?tab=diary&draft=' + encodeURIComponent(id);
}

function ContentList({ id, owner, expanded }: {
  id: ListApp; owner: boolean; expanded: boolean;
}) {
  const [content, setContent] = useState<Content | null>(null);
  const [retry, setRetry] = useState(0);
  const [failed, setFailed] = useState(false);
  const link = links[id] ?? (['cam', 'art', 'album'].includes(id) ? ['管理创作与分享预览', '/world?tab=diary'] as const : null);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setFailed(false);
    read(id, owner, signal).then(data => { if (!signal.aborted) setContent(data); },
      () => { if (!signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [id, owner, retry]);
  return <>
    {failed ? <button className="dorm-link" onClick={() => setRetry(n => n + 1)}>读取失败，重试</button>
      : !content ? <p role="status">读取中…</p> : <>
        {content.notice && <p>{content.notice}</p>}
        {expanded && owner && <ShareTrial sources={content.rows.flatMap(row =>
          row.ref ? [{ ref: row.ref, title: row.title + ' · ' + row.meta }] : [])} />}
        {!content.rows.length && content.empty && <p>{content.empty}</p>}
        {content.rows.map(item => {
          const label = <span>{item.title}{item.meta && <small>{item.meta}</small>}</span>;
          return item.path
            ? <button className="dorm-entry" key={item.id} onClick={() => navigate(item.path!)}>
                {label}<span aria-hidden="true">›</span>
              </button>
            : <div className="dorm-entry" key={item.id}>{label}</div>;
        })}
      </>}
    {link && <button className="dorm-link" onClick={() => navigate(link[1])}>{link[0]} →</button>}
  </>;
}

function AppContent({ id, owner, desk, expanded, open }: {
  id: App; owner: boolean; desk: Desk; expanded: boolean; open: (id: App) => void;
}) {
  const { desktopPending } = useContext(AppStatusContext);
  if (!available(id, owner)) return null;
  switch (id) {
    case 'desk': return <DeskReader desk={desk} />;
    case 'phone':
    case 'computer': return <DeviceApps device={id} owner={owner} />;
    case 'bilibili':
    case 'douyin': return <VideoApp platform={id} expanded={expanded} expand={() => open(id)} />;
    // Bookmarked app previews remain usable. New tiles open these workspaces directly.
    case 'live': return <button className="dorm-link" onClick={() => navigate('/live')}>打开直播控制台 →</button>;
    case 'desktop': return <button className="dorm-link" onClick={() => navigate(desktopPath(desktopPending))}>
      {desktopPending ? '查看待确认操作' : '管理桌面设备'} →
    </button>;
    default: return <ContentList id={id} owner={owner} expanded={expanded} />;
  }
}

export function DormPreview({ id, owner, desk, open, dismiss }: {
  id: App;
  owner: boolean;
  desk: Desk;
  open: (key: App) => void;
  dismiss: () => void;
}) {
  if (!available(id, owner)) return null;
  return (
    <section className="dorm dw-detail" aria-label={names[id]}>
      <header>
        <h2><Glyph id={id} />{names[id]}</h2>
        {id !== 'desk' && <button className="dw-more" onClick={() => open(id)}>打开 ↗</button>}
        <button className="dw-close" aria-label="关闭物件详情" onClick={dismiss}>×</button>
      </header>
      <div className="dorm-content" key={id + String(owner)}>
        <AppContent id={id} owner={owner} desk={desk} expanded={false} open={open} />
      </div>
    </section>
  );
}

// Lives in the signed-in shell. Only geometry and navigation survive a page change.
export type DormMemory = { compact?: boolean; camera: { current: Camera | null }; room?: App; apps?: App };

export default function Dorm({ mode, app, from = null, owner, memory }: {
  mode: Mode; app: string | null; from?: string | null; owner: boolean; memory?: DormMemory;
}) {
  const local = useRef<DormMemory>({ camera: { current: null } });
  const state = memory ?? local.current;
  const [selection, setSelection] = useState<Partial<Record<Mode, App>>>({});
  const narrow = useNarrowLayout();
  const fallback = mode === 'room' ? 'phone' : owner ? 'bilibili' : 'qq';
  const selected = selection[mode] ?? state[mode] ?? fallback;
  const select = useCallback((key: App) => {
    state[mode] = key;
    setSelection(previous => ({ ...previous, [mode]: key }));
  }, [mode, state]);
  const active = available(app, owner) && (mode === 'room' || app !== 'desk') ? app : null;
  const query = new URLSearchParams(useLocationHref().split('?')[1]);
  const videoDetail = (active === 'bilibili' || active === 'douyin') && !!query.get('item');
  const videoParent = window.history.state?.videoFromWorld ? '世界' :
    videoTabs.find(t => t.key === query.get('tab'))?.label ?? '现在';
  const id = active ?? (available(selected, owner) ? selected : fallback);
  const source = mode === 'room' && active ? deviceSource(active, from) : undefined;
  const device = mode === 'apps' && deviceLabel(id);
  const singlePane = mode === 'apps' && narrow;
  const desk = useDesk(owner && mode === 'room', id === 'desk');
  const panelPress = usePanelPress();
  const surface = useRef<HTMLDivElement>(null);
  const detail = useRef<HTMLElement>(null);
  const camera = state.camera;
  const pivot = useRef('50% 50%');
  const path = '/dashboard?view=' + mode;
  const close = useCallback(() => {
    if (videoDetail) { backVideo(); return; }
    if (source) select(source);
    const parent = source ? path + '&app=' + source : path;
    const previous = window.history.state?.dormParent;
    if (previous === parent || previous === path) window.history.back();
    else navigate(parent, { replace: true });
  }, [path, select, source, videoDetail]);
  const open = useCallback((key: App, x?: number, y?: number) => {
    const r = surface.current!.getBoundingClientRect();
    pivot.current = x === undefined || y === undefined ? '50% 50%' : (x - r.left) + 'px ' + (y - r.top) + 'px';
    select(key);
    openPanel(path + '&app=' + key, path);
  }, [path, select]);

  useLayoutEffect(() => {
    if (!active) return;
    const el = detail.current!;
    el.focus({ preventScroll: true });
    if (matchMedia('(prefers-reduced-motion: reduce)').matches || !el.animate) return;
    const animation = el.animate([
      { transform: 'scale(.14)', opacity: 0.15, transformOrigin: pivot.current },
      { transform: 'scale(1)', opacity: 1, transformOrigin: pivot.current },
    ], { duration: 360, easing: 'cubic-bezier(.18,.76,.24,1)' });
    return () => animation.cancel();
  }, [active]);
  useEffect(() => {
    if (!active) return;
    const escape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || e.isComposing) return;
      if (!document.querySelector('dialog[open], [aria-modal="true"]')) close();
    };
    window.addEventListener('keydown', escape);
    return () => window.removeEventListener('keydown', escape);
  }, [active, close]);

  return <div className="page dash">
    <header className="dash__head dorm-nav">
      <div className="dorm-trail">
        <button className="dash__refresh" onClick={() => navigate('/dashboard')}>总览</button>
        <ChevronIcon />
        <strong className="dash__title">{mode === 'room' ? '宿舍' : '应用'}</strong>
      </div>
      <button className="button" onClick={() => navigate('/dashboard?view=' + (mode === 'room' ? 'apps' : 'room'))}>
        {mode === 'room' ? '查看应用' : '进入宿舍'}
      </button>
    </header>
    <div className="dorm" data-mode={mode} ref={surface}>
      <div className="dorm-layout" data-expanded={!!active}>
        <div className="surface" inert={!!active}>
          {mode === 'room' ? <Studio owner={owner} desk={desk} selected={id} camera={camera} select={select} open={open} /> :
            <AppDrawer owner={owner} selected={id} preview={singlePane ? undefined : select} open={open} />}
        </div>
        {(!singlePane || active) && (
          <section {...panelPress} className="dorm-detail" ref={detail} tabIndex={-1} aria-label={names[id]}>
            <header>
              <h1><Glyph id={id} /><span>{names[id]}{device && <small>{device}</small>}</span></h1>
              {active ? <button onClick={close}>返回{videoDetail ? videoParent : source ? names[source] : mode === 'room' ? '宿舍' : '应用'}</button>
                : id !== 'desk' && <button onClick={() => open(id)}>打开 ↗</button>}
            </header>
            <div className="dorm-content" key={id + String(owner)}>
              <AppContent id={id} owner={owner} desk={desk} expanded={!!active} open={open} />
            </div>
          </section>
        )}
      </div>
    </div>
  </div>;
}
