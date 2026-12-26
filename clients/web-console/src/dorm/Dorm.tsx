import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { navigate, routePath, sessionMode } from '../route';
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
import './dorm.css';

const names = {
  phone: '手机', computer: '电脑', qq: 'QQ', wx: '微信', sessions: '全部会话',
  art: '画画', cam: '相机', album: '相册', live: '直播', desktop: '桌面',
  wardrobe: '衣柜', web: '浏览', calendar: '日历', books: '知识库', desk: '手稿匣',
};
type App = keyof typeof names;
export type DormApp = App;
type Mode = 'room' | 'apps';
const groups: [string, App[]][] = [
  ['通讯', ['qq', 'wx', 'sessions']],
  ['创作与影音', ['art', 'cam', 'album', 'live']],
  ['工具与资料', ['desktop', 'web', 'calendar', 'books', 'wardrobe']],
];
const links: Partial<Record<App, [string, string]>> = {
  wardrobe: ['管理人设与穿搭', '/persona?tab=appearance'],
  desktop: ['管理桌面设备', '/desktop'], live: ['打开直播控制台', '/live'],
  books: ['管理世界书', '/world?tab=lorebook'], web: ['查看世界书', '/world?tab=lorebook'],
  calendar: ['查看完整日程', '/world?tab=now'],
};
const symbols: Record<App, [string, string]> = {
  desk: ['#a66840','M4 5h16l2 7v8H2v-8l2-7Z M2 12h20 M10 12v3h4v-3 M8 8h8'],
  wardrobe: ['#946477','M8 4l-6 4 3 5 2-1v9h10v-9l2 1 3-5-6-4a4 4 0 0 1-8 0z'],
  phone: ['#418476','M7 2h10v20H7z M10 18h4'], computer: ['#526a8c','M2 4h20v13H2z M12 17v4 M7 21h10'],
  qq: ['#438bc4','M4 11a8 8 0 1 1 4 7l-5 2 2-5z M9 11h.5 M14 11h.5'],
  wx: ['#419769','M5 14l-2 2 1-4a6 5 0 1 1 10-5 M18 18l3 2-1-4a6 5 0 1 0-2 2z'],
  sessions: ['#7281aa','M3 5h18v14H3z M7 10h10 M7 14h6'],
  art: ['#c77946','M5 14L16 3l5 5-11 11-7 2z M5 14l5 5 M14 5l5 5'],
  cam: ['#516377','M2 7h5l2-3h6l2 3h5v13H2z M16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0'],
  album: ['#8872a3','M3 4h18v16H3z M4 17l6-7 4 5 3-3 4 5 M16 8h1'],
  live: ['#c66772','M3 6h13v12H3z M16 11l5-3v8l-5-3z'],
  desktop: ['#566e87','M2 4h20v13H2z M12 17v4 M7 21h10'],
  web: ['#358d9f','M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M3 12h18 M12 3q-8 9 0 18 8-9 0-18'],
  calendar: ['#b65743','M3 6h18v15H3z M3 10h18 M8 3v5 M16 3v5 M8 14h2 M14 14h2 M8 17h2'],
  books: ['#8f794d','M3 4h5v16H3z M8 4h5v16H8z M14 5l4-1 3 15-4 1z'],
};

function Glyph({ id }: { id: App }) {
  const [color, path] = symbols[id];
  return <span className="dorm-glyph" style={{ backgroundColor: color }} aria-hidden="true">
    <svg viewBox="0 0 24 24" width="23" height="23" fill="none" stroke="currentColor"
         strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={path} /></svg>
  </span>;
}

function available(id: string | null, owner: boolean): id is App {
  return !!id && Object.hasOwn(names, id) && (owner || !['live', 'desktop', 'wardrobe', 'desk'].includes(id));
}

type Entry = { id: string; title: string; meta: string; path?: string; app?: App; ref?: string };
type Content = { rows: Entry[]; empty: string; notice?: string };

async function read(id: Exclude<App, 'desk'>, owner: boolean, signal: AbortSignal): Promise<Content> {
  if (id === 'phone' || id === 'computer') {
    const apps: App[] = id === 'phone' ? ['qq', 'wx', 'sessions'] : ['desktop', 'live', 'web', 'art'];
    return { rows: apps.filter(a => available(a, owner)).map(app => ({ id: app, app, title: names[app], meta: '' })), empty: '' };
  }
  if (id === 'live' || id === 'desktop') return { rows: [], empty: '' };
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

function ContentList({ id, owner, open, expanded }: {
  id: Exclude<App, 'desk'>; owner: boolean; open: (app: App) => void; expanded: boolean;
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
          const label = <>{item.app && <Glyph id={item.app} />}<span>{item.title}{item.meta && <small>{item.meta}</small>}</span></>;
          return item.app || item.path
            ? <button className="dorm-entry" key={item.id} onClick={() => item.app ? open(item.app) : navigate(item.path!)}>
                {label}<span aria-hidden="true">›</span>
              </button>
            : <div className="dorm-entry" key={item.id}>{label}</div>;
        })}
      </>}
    {link && <button className="dorm-link" onClick={() => navigate(link[1])}>{link[0]} →</button>}
  </>;
}

export function DormPreview({ id, owner, desk, select, open, dismiss }: {
  id: App;
  owner: boolean;
  desk: Desk;
  select: (key: App) => void;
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
        {id === 'desk' ? <DeskReader desk={desk} /> : <ContentList id={id} owner={owner} open={select} expanded={false} />}
      </div>
    </section>
  );
}

// Lives in the signed-in shell. Only geometry and navigation survive a page change.
export type DormMemory = { compact?: boolean; camera: { current: Camera | null }; room?: App; apps?: App };

export default function Dorm({ mode, app, owner, memory }: {
  mode: Mode; app: string | null; owner: boolean; memory?: DormMemory;
}) {
  const local = useRef<DormMemory>({ camera: { current: null } });
  const state = memory ?? local.current;
  const [selection, setSelection] = useState<Partial<Record<Mode, App>>>({});
  const selected = selection[mode] ?? state[mode] ?? (mode === 'apps' ? 'qq' : 'phone');
  const select = useCallback((key: App) => {
    state[mode] = key;
    setSelection(previous => ({ ...previous, [mode]: key }));
  }, [mode, state]);
  const active = available(app, owner) && (mode === 'room' || app !== 'desk') ? app : null;
  const id = active ?? (available(selected, owner) ? selected : 'phone');
  const desk = useDesk(owner && mode === 'room', id === 'desk');
  const panelPress = usePanelPress();
  const surface = useRef<HTMLDivElement>(null);
  const detail = useRef<HTMLElement>(null);
  const camera = state.camera;
  const pivot = useRef('50% 50%');
  const path = '/dashboard?view=' + mode;
  const close = useCallback(() => navigate(path, { replace: true }), [path]);
  const open = useCallback((key: App, x?: number, y?: number) => {
    const r = surface.current!.getBoundingClientRect();
    pivot.current = x === undefined || y === undefined ? '50% 50%' : (x - r.left) + 'px ' + (y - r.top) + 'px';
    select(key);
    navigate(path + '&app=' + key);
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
      if (e.key === 'Escape' && !document.querySelector('dialog[open]')) close();
    };
    window.addEventListener('keydown', escape);
    return () => window.removeEventListener('keydown', escape);
  }, [active, close]);

  return <div className="page dash">
    <header className="dash__head dorm-nav">
      <button className="dash__refresh" onClick={() => navigate('/dashboard')}>‹ 总览</button>
      <div className="dash__meta">
        <button className="dash__refresh" aria-pressed={mode === 'room'} onClick={() => navigate('/dashboard?view=room')}>宿舍</button>
        <button className="dash__refresh" aria-pressed={mode === 'apps'} onClick={() => navigate('/dashboard?view=apps')}>应用</button>
      </div>
    </header>
    <div className="dorm" ref={surface}>
      <div className="dorm-layout" data-expanded={!!active}>
        <div className="surface" inert={!!active}>
          {mode === 'room' ? <Studio owner={owner} desk={desk} selected={id} camera={camera} select={select} open={open} /> :
            <div className="dorm-drawer">
              {groups.map(([label, ids]) => <section key={label}>
                <h2>{label}</h2>
                <div>{ids.filter(key => available(key, owner)).map(key =>
                  <button key={key} aria-pressed={key === id} onClick={e => {
                    if (!e.detail) open(key);
                    else select(key);
                  }} onDoubleClick={e => open(key, e.clientX, e.clientY)}>
                    <Glyph id={key} />{names[key]}
                  </button>
                )}</div>
              </section>)}
            </div>}
        </div>
        <section {...panelPress} className="dorm-detail" ref={detail} tabIndex={-1} aria-label={names[id]}>
          <header>
            <h1><Glyph id={id} />{names[id]}</h1>
            {active ? <button onClick={close}>返回{mode === 'room' ? '宿舍' : '应用'}</button>
              : id !== 'desk' && <button onClick={() => open(id)}>打开 ↗</button>}
          </header>
          <div className="dorm-content" key={id + String(owner)}>
            {id === 'desk' ? <DeskReader desk={desk} /> : <ContentList id={id} owner={owner} open={open} expanded={!!active} />}
          </div>
        </section>
      </div>
    </div>
  </div>;
}
