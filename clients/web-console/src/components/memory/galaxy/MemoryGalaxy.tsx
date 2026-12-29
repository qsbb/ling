import { useMemo, useState, useId, useLayoutEffect } from 'react';
import type { MemoryGraphPoint, MemoryGraphTheme } from '../../../types';
import type { StarMapPlate } from '../../MemoryGraphCanvas';
import { MemoryGraphInspector, type MemoryGraphInspectorProps } from '../../MemoryGraphInspector';
import { useTabFocus } from '../../PageTabs';
import { AtlasSky } from './AtlasSky';
import {
  filterAtlas,
  indexAtlas,
  lenses,
  memberPageSize,
  timeBins,
  type Cloud,
  type Filter,
  type HiddenLink,
  type Lens,
  type Star,
} from './atlasData';
import './galaxy.css';

const fmt = (n: number) => n.toLocaleString('zh-CN');
interface GalaxyProps {
  lens: Lens;
  onLensChange: (lens: Lens) => void;
  points: MemoryGraphPoint[];
  themes: MemoryGraphTheme[];
  query: string;
  clearQuery: () => void;
  list: boolean;
  plate: StarMapPlate;
  onPlateChange: (plate: StarMapPlate) => void;
  inspector: MemoryGraphInspectorProps;
}

function Pager({ size, page, step, go }: { size: number; page: number; step: number; go: (page: number) => void }) {
  const pages = Math.max(1, Math.ceil(size / step));
  if (pages <= 1) return null;
  return (
    <div>
      <button aria-label="上一页" disabled={!page} onClick={() => go(page - 1)}>
        ‹
      </button>
      <span>
        {page + 1} / {pages}
      </span>
      <button aria-label="下一页" disabled={page + 1 >= pages} onClick={() => go(page + 1)}>
        ›
      </button>
    </div>
  );
}

export function MemoryGalaxy({
  lens,
  onLensChange,
  points,
  themes,
  query,
  clearQuery,
  list,
  plate,
  onPlateChange,
  inspector,
}: GalaxyProps) {
  const { selection, onClose, onSelectEvent, onBackToTheme } = inspector;
  const [hidden, setHidden] = useState<HiddenLink[]>([]);
  const data = useMemo(() => indexAtlas(points, themes, hidden), [points, themes, hidden]);
  const parent = selection?.kind === 'theme' ? selection.themeId : selection?.fromThemeId;
  const focus = parent ? data.clouds.get(parent) : undefined;
  const selected = selection?.kind === 'event' ? data.byId.get(selection.eventId) : undefined;
  const [filter, setFilter] = useState<Filter>('all');
  const [period, locate] = useState('');
  const [sheet, setSheet] = useState(0);
  const [page, setPage] = useState(0);
  const [listMode, kind] = useState<'events' | 'clouds'>('events');
  const id = useId();
  const tabFocus = useTabFocus(lens);
  const q = query.trim().toLowerCase();
  const { stars, counts, groups, alone, cross } = useMemo(
    () => filterAtlas(data, lens, q, filter),
    [data, lens, q, filter],
  );
  const members = useMemo(
    () => (focus ? focus.ids.map((i) => data.byId.get(i)!).filter((e) => e.day.startsWith(period)) : []),
    [data, focus, period],
  );
  const bins = useMemo(() => timeBins(members, period), [members, period]);
  const memberIds = useMemo(
    () => new Set(members.slice(page * memberPageSize, (page + 1) * memberPageSize).map((e) => e.id)),
    [members, page],
  );
  const stamp = JSON.stringify([lens, q, filter, hidden.length]);
  useLayoutEffect(() => {
    setSheet(0);
    setPage(0);
    locate('');
  }, [q]);
  function reset() {
    onClose();
    setPage(0);
    locate('');
  }
  function clear() {
    reset();
    setSheet(0);
    setFilter('all');
    clearQuery();
  }
  function toggle(next: Filter) {
    reset();
    setSheet(0);
    setFilter(filter === next ? 'all' : next);
    kind('events');
  }
  function showLens(next: Lens) {
    if (lens === next) return;
    onLensChange(next);
    setFilter('all');
    setSheet(0);
    locate('');
    setPage(0);
    if (selected) {
      if (q) clearQuery();
      onSelectEvent(selected.id, selected.links[next][0] ?? null);
    } else onClose();
  }
  function browse(g: Cloud, when = '') {
    if (g.mode !== lens || !counts.has(g.id)) {
      onLensChange(g.mode);
      setFilter('all');
      clearQuery();
      setSheet(0);
    }
    locate(when);
    setPage(0);
    onBackToTheme(g.id);
  }
  function open(e: Star) {
    const group = focus && e.links[lens].includes(focus.id) ? focus.id : e.links[lens][0];
    if (group !== focus?.id) {
      setPage(0);
      locate('');
    }
    onSelectEvent(e.id, group ?? null);
  }
  function into(when: string) {
    if (selection?.kind === 'event' && focus) onBackToTheme(focus.id);
    locate(when);
    setPage(0);
  }
  function back() {
    if (selected && focus) onBackToTheme(focus.id);
    else if (period) into(period.length === 7 ? period.slice(0, 4) : '');
    else reset();
  }
  const available = useMemo(() => {
    const result = { story: 0, object: 0, topic: 0 };
    for (const cloud of data.clouds.values()) result[cloud.mode]++;
    return result;
  }, [data]);
  const items = listMode === 'events' ? stars : groups;
  const links = selected
    ? Object.values(selected.links)
        .flat()
        .map((key) => data.clouds.get(key)!)
    : [];
  const context = selected ? (
    <div className="mg-sky-memberships">
      {links.length > 0 ? <strong>所属星云</strong> : <span>暂时没有关联星云</span>}
      {links.map((g) => (
        <div key={g.id}>
          <button className="mg-text-link" onClick={() => browse(g)}>
            {lenses[g.mode][0]} · {g.title}
          </button>
          <button
            className="mg-text-link"
            title={'仅在本次浏览中隐藏与「' + g.title + '」的关联'}
            onClick={() => {
              reset();
              setSheet(0);
              setHidden((prev) => [...prev, { event: selected.id, group: g.id }]);
            }}
          >
            本次隐藏关联
          </button>
        </div>
      ))}
    </div>
  ) : focus ? (
    <>
      <p className="mg-basis">{focus.basis}</p>
      {!!period && (
        <button className="mg-text-link" onClick={back}>
          ‹ 上一层　{period}
        </button>
      )}
      {!!bins.length && (
        <div className="mg-time-bins" aria-label="按时间定位">
          {bins.map((bin) => (
            <button key={bin.key} className="mg-chip-btn" onClick={() => into(bin.key)}>
              {bin.title} · {bin.count} 件
            </button>
          ))}
        </div>
      )}
      <div className="mg-sky-section">
        <strong>相关记忆</strong>
        <Pager size={members.length} page={page} step={memberPageSize} go={setPage} />
        <span>{members.length} 件</span>
      </div>
    </>
  ) : null;
  return (
    <>
      <div className="mg-cloud-summary">
        <div className="mg-lens" role="tablist" aria-label="聚合方式">
          {(Object.keys(lenses) as Lens[]).map((l) => (
            <button
              key={l}
              role="tab"
              {...tabFocus(l)}
              aria-selected={l === lens}
              id={id + l}
              title={lenses[l][1]}
              aria-controls={id}
              onClick={() => showLens(l)}
            >
              {lenses[l][0]}
              {l !== lens && available[l] > 0 && <span aria-hidden="true"> {fmt(available[l])}</span>}
            </button>
          ))}
        </div>
        <div role="status" className="mg-cloud-totals" data-testid="mg-stats">
          <span>
            {filter !== 'all' || q ? '匹配 ' : ''}
            {fmt(stars.length)} 件记忆
          </span>
          <span>{fmt(groups.length)} 片星云</span>
          {(alone > 0 || filter === 'alone') && (
            <button onClick={() => toggle('alone')} aria-pressed={filter === 'alone'}>
              {fmt(alone)} 件独立
            </button>
          )}
          {(cross > 0 || filter === 'cross') && (
            <button onClick={() => toggle('cross')} aria-pressed={filter === 'cross'}>
              {fmt(cross)} 件跨组
            </button>
          )}
          {(filter !== 'all' || q) && (
            <button className="mg-text-link" onClick={clear}>
              清除筛选
            </button>
          )}
          {!!hidden.length && (
            <button
              onClick={() => {
                reset();
                setSheet(0);
                setHidden((prev) => prev.slice(0, -1));
              }}
            >
              撤销隐藏关联（{hidden.length}）
            </button>
          )}
        </div>
        {!list && <span className="mg-sky-help">{lens === 'story' ? '滚轮缩放，拖动平移' : lenses[lens][1]}</span>}
      </div>
      <div
        role="tabpanel"
        id={id}
        aria-labelledby={id + lens}
        className={'mg-body' + (selection ? ' mg-body--with-inspector' : '')}
      >
        <div className="mg-stage-col">
          {!list ? (
            <AtlasSky
              stars={stars}
              members={members}
              available={data.byId}
              close={reset}
              atPeriod={browse}
              groups={groups}
              lens={lens}
              openGroup={browse}
              openEvent={open}
              selected={selected?.id}
              focus={focus}
              stamp={stamp}
              query={q}
              back={back}
              reset={clear}
              bins={bins}
              into={into}
              period={period}
              plate={plate}
              onPlateChange={onPlateChange}
            />
          ) : (
            <section className="mg-sky-list" data-testid="mg-atlas-list">
              <div className="mg-sky-list-head">
                <button
                  aria-pressed={listMode === 'events'}
                  onClick={() => {
                    setSheet(0);
                    kind('events');
                  }}
                >
                  记忆 {fmt(stars.length)}
                </button>
                <button
                  aria-pressed={listMode === 'clouds'}
                  onClick={() => {
                    setSheet(0);
                    kind('clouds');
                  }}
                >
                  星云 {fmt(groups.length)}
                </button>
                <Pager size={items.length} page={sheet} step={20} go={setSheet} />
              </div>
              <div className="mg-sky-rows" key={stamp + listMode + sheet}>
                {!items.length && (
                  <p>
                    {listMode === 'clouds' && stars.length
                      ? '这些记忆在当前视角下都是独立的。'
                      : '没有符合条件的记忆。'}
                  </p>
                )}
                {items.slice(sheet * 20, sheet * 20 + 20).map((item) => {
                  const event = 'day' in item;
                  return (
                    <button
                      key={item.id}
                      aria-pressed={event ? selected?.id === item.id : focus?.id === item.id}
                      onClick={() => (event ? open(item) : browse(item))}
                    >
                      <small>{event ? item.day : fmt(counts.get(item.id)!) + ' 件'}</small>
                      <span>
                        {item.title}
                        <small>
                          {event
                            ? item.links[lens].map((key) => data.clouds.get(key)!.title).join(' · ') || '独立记忆'
                            : item.basis}
                        </small>
                      </span>
                      <span>›</span>
                    </button>
                  );
                })}
              </div>
            </section>
          )}
        </div>
        {selection && (
          <MemoryGraphInspector
            key={selected?.id ?? focus?.id}
            {...inspector}
            context={context}
            memberIds={focus ? memberIds : undefined}
            visibleCount={focus?.ids.length}
            onClose={reset}
          />
        )}
      </div>
    </>
  );
}
