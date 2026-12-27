import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { navigate } from '../../route';
import { failure, videoApi, type Detail, type Evidence, type Item, type Overview, type Platform, type Tab } from './api';

export const platformName = { bilibili: '哔哩哔哩', douyin: '抖音' };
export const tabs = [
  { key: 'now', label: '现在', testid: 'video-now' },
  { key: 'discover', label: '发现', testid: 'video-discover' },
  { key: 'library', label: '片库', testid: 'video-library' },
] as const;
export const filters = {
  all: '全部', pending: '待她选择', continue: '可以继续', saved: '稍后看',
  favorite: '本地收藏', history: '她的记录', hidden: '不再推荐',
};
export const states = { pending: '待选', opened: '已打开', skipped: '已略过', later: '稍后看' };

export function stamp(seconds: number) {
  const t = Math.floor(seconds);
  const parts = [Math.floor(t / 60) % 60, t % 60];
  if (t >= 3600) parts.unshift(Math.floor(t / 3600));
  return parts.map(p => String(p).padStart(2, '0')).join(':');
}
export function dateLabel(s: string) {
  return new Date(s).toLocaleString('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}
export function precise(seconds: number) {
  const ms = Math.round(seconds * 1000);
  return stamp(ms / 1000) + (ms % 1000 ? '.' + String(ms % 1000).padStart(3, '0').replace(/0+$/, '') : '');
}

export function earlierOnly(item: Item) {
  const rest = Object.values(item.progress).filter(part => part.more);
  return !!rest.length && rest.every(part => part.next_sec == null && part.earlier_sec != null);
}

export function evidenceLabel(p: Evidence) {
  switch (p.kind) {
    case 'frames': return '采样画面 · ' + (p.seen_ms ?? []).map(ms => precise(ms / 1000)).join('、');
    case 'album': return '图集 · 第 ' + p.page + ' / ' + p.total + ' 张';
    case 'intro': return '读过作品简介';
    case 'subtitles': return '字幕 · ' + p.count + ' 句' +
      (p.start_sec != null ? ' · 最近一批 ' + precise(p.start_sec) + ' 至 ' + precise(p.last_sec ?? p.start_sec) : '');
  }
}

export function metadata(item: Item) {
  const d = item.details;
  if (d.kind === 'link') return d.type === 'note' ? '抖音图文 · 去原站查看' : '抖音分享 · 仅供你预览';
  if (d.kind === 'album') return '自有图集 · ' + d.samples + ' 张';
  if (d.kind === 'clip') return '自有短片 · ' + d.samples + ' 个采样点';
  return [item.author, d.parts && d.parts > 1 ? 'P' + d.page + ' ' + (d.part_title ?? '') : '',
    d.duration_sec ? stamp(d.duration_sec) : '', d.popular_page ? '公开热门' :
      item.origin === 'autonomous' ? '她自己发现' : ''].filter(Boolean).join(' · ');
}
export function Progress({ item }: { item: Item }) {
  const proofs = Object.values(item.progress);
  if (!proofs.length) return null;
  return <div className="vid-progress">
    {proofs.map(p => <span key={p.kind}>
      <span>{evidenceLabel(p)}</span>
      {(p.next_sec != null || p.earlier_sec != null) && <small className="vid-next">
        {p.next_sec != null ? '下次可从 ' + precise(p.next_sec) + ' 接着看' +
          (p.earlier_sec != null ? '，前面另有空缺' : '') : '余下的内容在前面，可从 ' + precise(p.earlier_sec!) + ' 补看'}
      </small>}
    </span>)}
  </div>;
}

export function ItemButton({ item, open, badge }: {item: Item; open: (id: string) => void; badge?: string}) {
  const d = item.details;
  return <button className="vid-row" onClick={() => open(item.id)}>
    {d.samples ? <img className="vid-cover" alt="" loading="lazy" src={videoApi.sample(item.id, 1)} /> :
      <span className="vid-mark" aria-hidden="true">{d.kind === 'link' ? '↗' : 'P' + d.page}</span>}
    <span className="vid-body">
      <strong>{item.title}</strong>
      <small>{metadata(item)}</small>
      <Progress item={item} />
      <small className="vid-flags">{[badge, item.hidden && '不再推荐', item.favorite && '已收藏',
        item.saved && (d.saved_starts?.length ? '稍后看 ' + d.saved_starts.map(stamp).join('、') : '稍后看'),
        !badge && item.suggestions.some(p => p.state === 'pending') && '待选'].filter(Boolean).join(' · ')}</small>
    </span>
    <span aria-hidden="true">›</span>
  </button>;
}

export function Original({ url, label = '去原站 ↗' }: {url?: string; label?: string}) {
  if (!url || !/^https:\/\/(?:www\.bilibili\.com|(?:v|www)\.douyin\.com)\//.test(url)) return null;
  return <a className="button button--small" href={url} target="_blank" rel="noopener noreferrer">{label}</a>;
}

export function Dialog({ label, close, busy, children, shown = true }: {
  label: string; close: () => void; busy?: boolean; children: ReactNode; shown?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    if (!shown) return;
    dialog.showModal();
    return () => dialog.close();
  }, [shown]);
  return <dialog className="vid-dialog" aria-label={label} ref={ref}
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <div className="vid-between vid-dialog-title">
      <h2>{label}</h2><button className="button button--ghost" disabled={busy} onClick={close}>关闭</button>
    </div>
    {children}
  </dialog>;
}

export function ErrorNote({ error, retry }: { error: string; retry?: () => void }) {
  return error ? <div className="vid-error" role="alert">{error}
    {retry && <button className="button button--small" onClick={retry}>重新载入</button>}
  </div> : null;
}

export function goVideo(tab: Tab, id?: string, activity?: string) {
  const url = new URL(location.href);
  url.searchParams.delete('activity');
  if (tab === 'now') url.searchParams.delete('tab');
  else url.searchParams.set('tab', tab);
  const state = window.history.state ?? {};
  if (id) {
    url.searchParams.set('item', id);
    if (activity) url.searchParams.set('activity', activity);
    navigate(url.pathname + url.search, { state: { ...state, videoParent: location.pathname + location.search } });
  } else {
    url.searchParams.delete('item');
    navigate(url.pathname + url.search, { replace: true, state: { dormParent: state.dormParent } });
  }
}

export function backVideo() {
  if (window.history.state?.videoFromWorld) { window.history.back(); return; }
  const parent = window.history.state?.videoParent;
  const url = new URL(location.href);
  url.searchParams.delete('item');
  url.searchParams.delete('activity');
  if (parent === url.pathname + url.search) window.history.back();
  else navigate(url.pathname + url.search, { replace: true });
}

// Only refresh the owner projection. Never repeat a platform request on focus or a timer.
export function useOverview(platform: Platform, revision: number) {
  const [data, setData] = useState<Overview>();
  const [error, setError] = useState('');
  useEffect(() => {
    let controller: AbortController | undefined;
    let timer: number | undefined;
    async function load() {
      clearTimeout(timer);
      controller?.abort();
      controller = new AbortController();
      const { signal } = controller;
      if (document.hidden) return;
      try {
        const next = await videoApi.overview(platform, signal);
        if (signal.aborted) return;
        setData(next);
        setError('');
        timer = window.setTimeout(load, next.session?.state === 'running' ? 2500 : 30000);
      } catch (e) {
        if (!signal.aborted) { setError(failure(e)); setData(undefined); }
      }
    }
    void load();
    document.addEventListener('visibilitychange', load);
    return () => {
      clearTimeout(timer);
      controller?.abort();
      document.removeEventListener('visibilitychange', load);
    };
  }, [platform, revision]);
  return { data, error };
}

export function usePages<T extends Detail | {items: {id: string}[]; next: string | null}>(
  key: string, revision: string, load: (before: string | null, signal: AbortSignal) => Promise<T>,
) {
  const [result, setResult] = useState<{key: string; data: T}>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  const data = result?.key === key ? result.data : undefined;
  async function fetchPage(before: string | null) {
    request.current?.abort();
    const controller = request.current = new AbortController();
    setBusy(true);
    setError('');
    try {
      const page = await load(before, controller.signal);
      if (controller.signal.aborted) return;
      if (before && data) {
        if ('items' in page && 'items' in data) {
          page.items = [...new Map([...data.items, ...page.items].map(item => [item.id, item])).values()];
        } else if ('history' in page && 'history' in data) {
          page.history = [...data.history, ...page.history];
        }
      }
      setResult({ key, data: page });
    } catch (e) {
      if (!controller.signal.aborted) { setError(failure(e)); if (!before) setResult(undefined); }
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  useEffect(() => {
    let active = true;
    queueMicrotask(() => { if (active && key) void fetchPage(null); });
    return () => { active = false; request.current?.abort(); };
  }, [key, revision]);
  return { data, busy, error, more: () => void fetchPage(data?.next ?? null), reload: () => void fetchPage(null) };
}
