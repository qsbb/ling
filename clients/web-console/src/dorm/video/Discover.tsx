import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ApiError } from '../../api';
import { SearchIcon } from '../../components/Icons';
import { failure, videoApi, type Discovery, type Hit, type Item, type Overview } from './api';
import { ErrorNote, metadata, Original, precise, Progress, usePages } from './shared';
import { DouyinPlayer } from './DouyinPlayer';

type ResultPage = { request: Discovery; items: Hit[]; next: number | null };

export function SearchVideos({ enabled, read, add, related }: {
  enabled: boolean; read: boolean; add: (url: string) => void; related?: Discovery;
}) {
  const [input, setInput] = useState('');
  const [result, setResult] = useState<ResultPage>();
  const [selected, setSelected] = useState<Hit[]>([]);
  const pages = useRef(new Map<number, ResultPage>());
  const heading = useRef<HTMLDivElement>(null);
  const shouldScroll = useRef(false);
  const [error, setError] = useState<{message: string; query?: string}>();
  const [busy, setBusy] = useState(false);
  const active = useRef<AbortController | null>(null);
  const previous = useRef<Discovery | undefined>(undefined);
  async function discover(request: Discovery, paging = false) {
    if (!enabled) return;
    active.current?.abort();
    const controller = active.current = new AbortController();
    setError(undefined);
    const cached = paging && pages.current.get(request.page);
    if (cached) {
      shouldScroll.current = true;
      setResult(cached);
      setBusy(false);
      return;
    }
    setBusy(true);
    try {
      const data = await videoApi.discover(request, controller.signal);
      if (controller.signal.aborted) return;
      if (!paging) pages.current.clear();
      const seen = new Set(Array.from(pages.current.values()).flatMap(page => page.items.map(hit => hit.url)));
      const items = data.items.filter(hit => !seen.has(hit.url));
      const page = paging && !items.length && result ? { ...result, next: null } :
        { request, items, next: data.next };
      pages.current.set(page.request.page, page);
      shouldScroll.current = paging && page.request.page !== result?.request.page;
      setResult(page);
    } catch (e) {
      if (!controller.signal.aborted) {
        const limited = e instanceof ApiError && (e.status === 429 || e.status === 503);
        setError({ message: failure(e), query: limited && request.source === 'search' ? request.query : undefined });
      }
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  useLayoutEffect(() => {
    if (shouldScroll.current) heading.current?.scrollIntoView({ block: 'start' });
    shouldScroll.current = false;
  }, [result]);
  useEffect(() => () => active.current?.abort(), []);
  useEffect(() => {
    if (!read || !enabled) setSelected([]);
    if (!enabled) {
      active.current?.abort();
      pages.current.clear();
      setResult(undefined);
      setBusy(false);
      setError(undefined);
    }
    if (enabled && related && previous.current !== related) {
      previous.current = related;
      setInput(related.query ?? '');
      void discover(related);
    }
  }, [related, enabled, read]);
  const drop = (url: string) => setSelected(list => list.filter(hit => hit.url !== url));
  if (!enabled) return <div className="vid-empty">
    <h2>公开发现已关闭</h2>
    <p>可在<a href="/extensions?tab=capabilities">工具活动</a>中开启 B 站搜索。{read && '也可以直接粘贴作品链接。'}</p>
    <Original url="https://www.bilibili.com/" label="去 B 站 ↗" />
  </div>;
  return <div className="vid-stack">
    <form className="vid-actions" role="search" onSubmit={e => {
      e.preventDefault();
      if (input.trim() && !busy) void discover({ source: 'search', query: input.trim(), page: 1 });
    }}>
      <input className="field__input vid-grow" aria-label="搜索 B 站" type="search" placeholder="搜作品或作者名"
        value={input} maxLength={100} onChange={e => setInput(e.target.value)} />
      <button className="button button--primary" disabled={busy || !input.trim()}><SearchIcon size={16} />搜索</button>
      <button className="button" type="button" disabled={busy}
        onClick={() => void discover({ source: 'popular', page: 1 })}>看热门</button>
    </form>
    {busy && <p role="status">正在读取公开列表…</p>}
    <ErrorNote error={error?.message ?? ''} />
    {error?.query && input.trim() === error.query && <div className="vid-actions">
      <a className="button button--small" href={'https://search.bilibili.com/all?' +
        new URLSearchParams({ keyword: error.query })} target="_blank" rel="noopener noreferrer">去 B 站搜索 ↗</a>
      <small>原站可能记录搜索词。{read && '找到作品后可复制链接，点「推荐给她」。'}</small>
    </div>}
    {error && result && <p>暂时保留上次的结果和选择。</p>}
    {read && selected.length > 0 && <div className="vid-selection">
      <details>
        <summary>已选 {selected.length} / 8</summary>
        {selected.map(hit => <div className="vid-between" key={hit.url}>
          <span>{hit.title || hit.url}</span>
          <button className="button button--small button--ghost" aria-label={'移出 ' + (hit.title || hit.url)}
            onClick={() => drop(hit.url)}>移出</button>
        </div>)}
      </details>
      <div className="vid-actions">
        <button className="button button--primary" onClick={() => add(selected.map(h => h.url).join('\n'))}>
          核对所选 · {selected.length} 条
        </button>
        <button className="button button--ghost" onClick={() => setSelected([])}>清空已选</button>
      </div>
    </div>}
    {!result && !error && !busy && <div className="vid-empty">
      <h2>找一部值得一起聊的作品</h2>
      <p>按关键词找片，或者看看公开热门。搜索内容会发送给 B 站。</p>
    </div>}
    {result && <>
      <div className="vid-between" ref={heading}>
        <strong>{result.request.source === 'search' ? '搜索 · ' + result.request.query :
          result.request.source === 'popular' ? '公开热门' : '相关作品'}</strong>
        <small>第 {result.request.page} 页</small>
      </div>
      {!result.items.length && <p>没有找到作品，可以换个关键词。</p>}
      <div className="vid-hits">
        {result.items.map(hit => {
          const checked = selected.some(h => h.url === hit.url);
          return <article className="vid-hit" key={hit.url}>
          <h3>{read ? <label className="vid-check">
            <input type="checkbox" aria-label={'选择 ' + (hit.title || hit.url)} checked={checked}
              disabled={!checked && selected.length >= 8}
              onChange={event => event.target.checked ? setSelected(list => [...list, hit]) : drop(hit.url)} />
            {hit.title || '未提供标题'}
          </label> : hit.title || '未提供标题'}</h3>
          <small>{[hit.author, Number(hit.published_at) ? new Date(Number(hit.published_at) * 1000)
            .toLocaleDateString('zh-CN') : ''].filter(Boolean).join(' · ')}</small>
          {hit.snippet && <p className="vid-snippet">{hit.snippet}</p>}
          <div className="vid-actions">
            {read && <button className="button button--small" onClick={() => add(hit.url)}>选分集与起点</button>}
            <Original url={hit.url} />
          </div>
        </article>;
        })}
      </div>
      <div className="vid-actions">
        {result.request.page > 1 && <button className="button" disabled={busy} onClick={() => {
          void discover({ ...result.request, page: result.request.page - 1 }, true);
        }}>上一页</button>}
        {result.next && <button className="button" disabled={busy} onClick={() => {
          void discover({ ...result.request, page: result.next! }, true);
        }}>下一页</button>}
        {!result.next && result.items.length > 0 && <small>没有更多不同的作品了</small>}
      </div>
    </>}
  </div>;
}

export function LocalViewer({ item, prev, next, selected, pages }: {
  item: Item; prev?: () => void; next?: () => void; selected?: boolean; pages?: number[];
}) {
  const strip = useRef<HTMLDivElement>(null);
  const [index, setIndex] = useState(1);
  const [failed, setFailed] = useState(false);
  const start = useRef<{x: number; y: number} | null>(null);
  const n = pages?.length ?? item.details.samples ?? 0;
  const page = pages?.[index - 1] ?? index;
  const position = item.local_points_ms?.[page - 1];
  const album = item.details.kind === 'album';
  function showPreview() {
    const el = strip.current;
    const area = el?.closest('dialog, .dorm-content');
    if (!area || !el) return;
    const rect = el.getBoundingClientRect(), bounds = area.getBoundingClientRect();
    if (rect.top < bounds.top) area.scrollTop += rect.top - bounds.top;
    else if (rect.bottom > bounds.bottom) area.scrollTop += rect.bottom - bounds.bottom;
  }
  useLayoutEffect(() => {
    if (selected) {
      strip.current?.querySelector<HTMLElement>('.vid-viewer')?.focus({preventScroll: true});
      showPreview();
    }
  }, [selected, item.id]);
  const image = (step: number) => {
    showPreview();
    setIndex(i => Math.max(1, Math.min(n, i + step)));
    setFailed(false);
  };
  return <div className="vid-stack" ref={strip}>
    <div className="vid-viewer" tabIndex={0} role="group"
      aria-label={'我的预览' + (n > 1 ? '，左右换图' : '') + (prev || next ? '，上下换作品' : '')}
      onKeyDown={event => {
        if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey) return;
        if (event.key === 'ArrowLeft') image(-1);
        else if (event.key === 'ArrowRight') image(1);
        else if (event.key === 'ArrowDown' && next) next();
        else if (event.key === 'ArrowUp' && prev) prev();
        else return;
        event.preventDefault();
      }}
      onTouchStart={e => {
        const finger = e.touches[0];
        start.current = finger && e.touches.length === 1 ? { x: finger.clientX, y: finger.clientY } : null;
      }}
      onTouchCancel={() => { start.current = null; }}
      onTouchEnd={e => {
        const finger = e.changedTouches[0], from = start.current;
        start.current = null;
        if (!finger || !from) return;
        const x = finger.clientX - from.x, y = finger.clientY - from.y;
        if (Math.abs(x) < 44 || Math.abs(x) < Math.abs(y) * 1.5) return;
        if (n > 1) image(x < 0 ? 1 : -1);
        else if (x < 0) next?.();
        else prev?.();
      }}>
      {failed ? <span>这张画面暂时不可用</span> :
        <img key={page} src={videoApi.sample(item.id, page)}
          onError={() => setFailed(true)} draggable={false} alt={item.title + ' · 第 ' + page + ' 张'} />}
      <small aria-live="polite">{pages ? '对应画面' : '我的预览'} · {album ? '图集' : '采样画面'} {page} / {item.details.samples}
        {position != null && ' · ' + precise(position / 1000)}
      </small>
    </div>
    {n > 1 && <div className="vid-actions">
      <button className="button button--small" onClick={() => image(-1)} disabled={index <= 1}>上一张</button>
      <button className="button button--small" onClick={() => image(1)} disabled={index >= n}>下一张</button>
    </div>}
  </div>;
}

export function ShortFeed({ revision, open, data, active }: {
  revision: string; open: (id: string) => void; data: Overview; active: boolean;
}) {
  const [view, setView] = useState('feed');
  const { data: list, busy, error, more, reload } = usePages('shorts-' + view, revision, (before, signal) =>
    videoApi.list('douyin', view, '', before, signal));
  const [id, setId] = useState<string>();
  const items = list?.items.filter(item => !item.hidden && (item.details.samples || item.details.kind === 'link')) ?? [];
  const index = Math.max(0, items.findIndex(item => item.id === id));
  const item = items[index];
  const prev = items[index - 1], next = items[index + 1];
  return <div className="vid-stack">
    <div className="vid-between">
      <select className="field__input vid-filter" aria-label="预览来源" value={view}
        onChange={e => { setView(e.target.value); setId(undefined); }}>
        <option value="feed">全部片单</option><option value="links">抖音分享</option><option value="local">自有短片与图集</option>
      </select>
      <Original url="https://www.douyin.com/" label="打开抖音 ↗" />
    </div>
    <p>按片库顺序浏览。抖音推荐流在原站查看，你的预览不会改变她的进度。</p>
    <ErrorNote error={error} retry={reload} />
    {busy && <p role="status">正在载入片单…</p>}
    {item ? <div className="vid-grid">
      {item.details.kind === 'link' ? <div className="vid-stack vid-share">
        <h3>{item.title}</h3>
        {item.details.type === 'note' ? <p>图文在抖音原站展示。</p> :
          active && <DouyinPlayer item={item} next={next} advance={setId} />}
        <div><Original url={item.details.url} /></div>
      </div> : <LocalViewer key={item.id} item={item} selected={item.id === id}
        prev={prev && (() => setId(prev.id))} next={next && (() => setId(next.id))} />}
      <div className="vid-stack">
        {item.details.kind !== 'link' && <h3>{item.title}</h3>}
        <small>第 {index + 1} 条 · {metadata(item)}</small>
        {items.length > 1 && <div className="vid-actions">
          <button className="button" disabled={!prev} onClick={() => setId(prev?.id)}>上一条</button>
          <button className="button" disabled={!next} onClick={() => setId(next?.id)}>下一条</button>
        </div>}
        {item.details.kind !== 'link' && <>
          <strong>她的记录</strong>
          {item.last_seen_at ? <Progress item={item} /> : <p>暂时没有确认过的画面。</p>}
        </>}
        <div className="vid-actions">
          <button className="button" onClick={() => open(item.id)}>查看详情</button>
          {data.session?.current && item.id !== data.session.current &&
            <button className="button" onClick={() => open(data.session!.current!)}>回到她正在看的作品</button>}
        </div>
      </div>
    </div> : !busy && !error && <div className="vid-empty">
      <h3>这里还没有可预览的作品</h3>
      <p>{view !== 'local' && '可以添加抖音分享链接。'}{view !== 'links' &&
        (data.capabilities.local_clips ? '也可以添加有权提供的短片或图集。' : '可以先添加图集。')}</p>
    </div>}
    {list?.next && <div><button className="button" disabled={busy} onClick={more}>载入更多</button></div>}
  </div>;
}
