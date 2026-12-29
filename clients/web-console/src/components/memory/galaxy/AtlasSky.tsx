import type { Cloud, Star, Lens, Bin } from './atlasData';
import type { StarMapPlate } from '../../MemoryGraphCanvas';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { clamp, maximum, origin, useLinearCamera, type View } from './linearCamera';
import { mapSky, bounds, type Dot, type Site, type XY } from './skyMap';

const fmt = (n: number) => n.toLocaleString('zh-CN');
const fade = (n: number, a: number, b: number) => clamp((n - a) / (b - a), 0, 1);
const screen = (p: XY, v: View) => ({ x: p.x * v.z + v.x, y: p.y * v.z + v.y });
function palette(paper: boolean) {
  const colors = paper
    ? ['#a65414', '#205bb3', '#007c69', '#183a76', '#137b96', '#6553a5']
    : ['#ffcb85', '#a5d9ff', '#a6ffe6', '#edfaff', '#6ac1f5', '#acaefd'];
  const sprites = colors.map((c) => {
    const tile = document.createElement('canvas');
    tile.width = tile.height = 56;
    const ctx = tile.getContext('2d')!,
      g = ctx.createRadialGradient(28, 28, 0, 28, 28, 28);
    g.addColorStop(0, c + '6a');
    g.addColorStop(0.35, c + '18');
    g.addColorStop(1, c + '00');
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 56, 56);
    return tile;
  });
  return { colors, sprites };
}
function draw(
  canvas: HTMLCanvasElement,
  w: number,
  h: number,
  v: View,
  points: Dot[],
  colors: string[],
  sprites: HTMLCanvasElement[],
  paper: boolean,
  active: Set<string> | null,
  order: Dot[],
  selected: string | undefined,
  density: number,
  watch: Set<string> | null,
  weight: number,
) {
  const ctx = canvas.getContext('2d')!,
    dpr = Math.min(2, devicePixelRatio || 1);
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (order.length > 1) {
    ctx.beginPath();
    for (const [i, p] of order.entries()) {
      const { x, y } = screen(p, v);
      if (!i) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.setLineDash([2, 5]);
    ctx.strokeStyle = colors[2]!;
    ctx.globalAlpha = 0.46;
    ctx.stroke();
    ctx.setLineDash([]);
  }
  const mag = (w < 600 ? 0.78 : 1) * Math.min(3.4, Math.pow(v.z, 0.31)) * (density < 1300 ? 1.32 : 1);
  for (const p of points) {
    const x = p.x * v.z + v.x,
      y = p.y * v.z + v.y;
    if (x < -15 || y < -15 || x > w + 15 || y > h + 15) continue;
    const follower = watch?.has(p.e.id);
    const bright = active?.has(p.e.id);
    if (!bright && !p.base) continue;
    const dim = active && !bright;
    const size = follower
      ? 3 + weight * 1.85
      : bright && active!.size <= 24
        ? 4.8
        : Math.max(0.42, (0.53 + 1.16 * p.r ** 3) * mag * (dim ? 0.62 : 1));
    const tint = p.color;
    ctx.fillStyle = colors[tint]!;
    ctx.globalAlpha = dim
      ? 0.15
      : bright || follower
        ? 0.97
        : ((paper ? 0.39 : 0.34) + p.r * 0.54) * (1 - 0.67 * weight);
    ctx.beginPath();
    if (p.kind === 0) {
      const d = size * 1.27;
      ctx.moveTo(x, y - d);
      ctx.lineTo(x + d, y);
      ctx.lineTo(x, y + d);
      ctx.lineTo(x - d, y);
      ctx.closePath();
    } else ctx.arc(x, y, size, 0, Math.PI * 2);
    ctx.fill();
    if (!dim && (p.r > 0.59 || bright) && !paper) {
      const halo = size * (p.kind === 0 ? 4.5 : 6);
      ctx.globalAlpha = follower ? 0.94 : 0.76 * (1 - weight * 0.65);
      ctx.drawImage(sprites[tint]!, x - halo, y - halo, 2 * halo, 2 * halo);
    }
    if (!dim && (p.kind === 2 || p.e.id === selected)) {
      ctx.globalAlpha = 0.95;
      ctx.strokeStyle = colors[2]!;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(x, y, size + (p.e.id === selected ? 8 : 3), 0, Math.PI * 2);
      ctx.stroke();
    }
  }
  ctx.globalAlpha = 1;
}
function framing(pts: XY[], w: number, h: number, from: View, precise: boolean) {
  if (!pts.length) return from;
  const b = bounds(pts),
    small = w < 580;
  const roomX = Math.max(72, w - (precise ? (small ? 142 : 242) : small ? 62 : 115)),
    roomY = Math.max(92, h - (precise ? (small ? 176 : 202) : 140));
  const z =
    pts.length === 1
      ? Math.max(from.z, 4)
      : clamp(Math.min(roomX / Math.max(1, b.w), roomY / Math.max(1, b.h)), 1, maximum);
  return { z, x: w / 2 - b.x * z, y: h / 2 - b.y * z - (precise ? 14 : 1) };
}

interface SkyProps {
  groups: Cloud[];
  stars: Star[];
  available: ReadonlyMap<string, Star>;
  lens: Lens;
  openGroup: (group: Cloud) => void;
  openEvent: (star: Star) => void;
  focus?: Cloud;
  members: Star[];
  selected?: string;
  stamp: string;
  query: string;
  back: () => void;
  reset: () => void;
  bins: Bin[];
  into: (date: string) => void;
  period: string;
  close: () => void;
  atPeriod: (group: Cloud, date: string) => void;
  plate: StarMapPlate;
  onPlateChange: (plate: StarMapPlate) => void;
}
type Caption = {
  t: number;
  b: number;
  l: number;
  r: number;
  anchor: number;
  x: number;
  y: number;
  title: string;
  width: number;
  site: Site;
  opacity: number;
  above: number;
  isMember: boolean;
  wrap: boolean;
  compact: boolean;
};

export function AtlasSky({
  groups,
  stars,
  available,
  lens,
  openGroup,
  openEvent,
  focus,
  members,
  selected,
  stamp,
  query,
  back,
  reset,
  bins,
  into,
  period,
  close,
  atPeriod,
  plate,
  onPlateChange,
}: SkyProps) {
  const ref = useRef<HTMLDivElement>(null),
    paperRef = useRef<HTMLCanvasElement>(null);
  const [size, resize] = useState({ w: 880, h: 500, fw: 880 });
  const { w, h, fw } = size,
    small = w < 600;
  const paper = plate === 'paper',
    [full, setFull] = useState(false);
  const colors = useMemo(() => palette(paper), [paper]);
  const sky = useMemo(
    () => mapSky(groups, stars, available, lens, fw, h, query),
    [groups, stars, available, lens, fw, h, query],
  );
  const chosen = useMemo(() => members.map((e) => sky.byId.get(e.id)).filter(Boolean) as Dot[], [members, sky]);
  const marked = useMemo(
    () =>
      focus
        ? new Set<string>(chosen.map((p) => p.e.id))
        : selected !== undefined
          ? new Set<string>([selected])
          : null,
    [chosen, focus, selected],
  );
  const ambient = useMemo(() => new Set(stars.map((e) => e.id)), [stars]);
  const saved = useRef<View | null>(null);
  const tracked = useRef<string | null>(null);
  const track = (at: XY, from: View) => {
    if (marked || sky.tiny) return;
    const previous = sky.sites.find((s) => s.key === tracked.current);
    if (previous) {
      const p = screen(previous, from);
      if (Math.hypot(p.x - at.x, p.y - at.y) < Math.max(42, 24 * from.z)) return;
    }
    let next = null,
      d = 42;
    for (const el of ref.current!.querySelectorAll<HTMLElement>('.mg-sky-anchor[data-star=cloud]')) {
      const delta = Math.hypot(Number(el.dataset.x) - at.x, Number(el.dataset.y) - at.y);
      if (delta < d) {
        d = delta;
        next = el.dataset.site!;
      }
    }
    tracked.current = next;
  };
  const clearFocus = () => {
    tracked.current = null;
    saved.current = null;
    if (focus || selected !== undefined) close();
  };
  function tap(p: XY, c: View) {
    let best = Infinity,
      runner = Infinity,
      hit: Dot | null = null;
    for (const d of sky.points) {
      if (!(marked || ambient).has(d.e.id)) continue;
      const dx = d.x * c.z + c.x - p.x,
        dy = d.y * c.z + c.y - p.y;
      const distance = dx * dx + dy * dy;
      if (distance < best) {
        runner = best;
        best = distance;
        hit = d;
      } else if (distance < runner) runner = distance;
    }
    // A sparse, unambiguous point is selectable at every scale.
    if (hit && best < 14 ** 2 && (runner > 21 ** 2 || (best < 25 && runner > 10 ** 2))) {
      openEvent(hit.e);
      return true;
    }
    return false;
  }
  const cam = useLinearCamera(ref, tap, clearFocus, track);
  const v = cam.v;
  useLayoutEffect(() => {
    const el = ref.current!,
      frame = el.closest('.mg-body')!;
    function measure() {
      const w = el.clientWidth,
        h = el.clientHeight,
        fw = frame.clientWidth;
      if (w && h) resize((old) => (old.w === w && old.h === h && old.fw === fw ? old : { w, h, fw }));
    }
    measure();
    const obs = new ResizeObserver(measure);
    obs.observe(el);
    obs.observe(frame);
    return () => obs.disconnect();
  }, []);
  useEffect(() => {
    const collapse = () => setFull(document.fullscreenElement === ref.current?.closest('.mg-body'));
    document.addEventListener('fullscreenchange', collapse);
    return () => document.removeEventListener('fullscreenchange', collapse);
  }, []);
  const prior = useRef({ stamp, key: '', fw, h });
  const key = (focus?.id || '') + '/' + period + '/' + (selected ?? '');
  useLayoutEffect(() => {
    const old = prior.current;
    prior.current = { stamp, key, fw, h };
    if (stamp !== old.stamp || old.fw !== fw || old.h !== h) {
      tracked.current = null;
      saved.current = null;
      cam.fly(origin);
    }
    if (!focus && selected === undefined) {
      if (saved.current) {
        cam.fly(saved.current, 330);
        saved.current = null;
      }
      return;
    }
    if (old.key === key && old.fw === fw && old.h === h && stamp === old.stamp) return;
    const width = ref.current!.clientWidth,
      height = ref.current!.clientHeight;
    if (!saved.current) saved.current = cam.current.current;
    const from = cam.current.current;
    const focusPoints = focus ? chosen : sky.points.filter((p) => p.e.id === selected);
    let target = framing(focusPoints, width, height, from, !bins.length);
    const d = selected && sky.byId.get(selected);
    if (d) {
      const a = screen(d, from),
        room = width < 510 ? 82 : 140;
      if (
        a.x >= room &&
        a.y > 80 &&
        a.x < width - room &&
        a.y < height - 118 &&
        from.z > 1 &&
        old.key.startsWith((focus?.id || '') + '/')
      ) {
        target = from;
      } else if (focusPoints.length > 9 || !focus || from.z > target.z) {
        const z = Math.max(from.z, target.z, 4);
        target = { z, x: width / 2 - d.x * z, y: height / 2 - d.y * z - 14 };
      }
    }
    cam.fly(target, 350);
  }, [key, fw, h, stamp]);
  const followed = useMemo(() => {
    const group = sky.sites.find((s) => s.key === tracked.current);
    if (!group?.owner || group.n > 18) return null;
    const ids = group.owner.ids.filter((id) => ambient.has(id));
    return {
      group,
      ids: new Set(ids),
      points: ids.map((id) => sky.byId.get(id)!) as Dot[],
      captions: sky.events.filter((s) => ids.includes(s.e!.id)),
    };
  }, [sky, tracked.current, ambient]);
  const watching =
    !marked &&
    followed &&
    followed.points.some((p) => {
      const { x, y } = screen(p, v);
      return x >= 0 && x < w && y >= 0 && y < h;
    })
      ? followed
      : null;
  const weight = watching ? fade(v.z, 2, 10) : 0;
  const measured = useMemo(() => {
    let count = 0;
    for (const p of sky.points) {
      const x = p.x * v.z + v.x,
        y = p.y * v.z + v.y;
      if (x >= 0 && y >= 0 && x <= w && y <= h && (marked ? marked.has(p.e.id) : p.base)) count++;
    }
    return count;
  }, [v, sky, w, h, marked]);
  useLayoutEffect(() => {
    if (!paperRef.current) return;
    draw(
      paperRef.current,
      w,
      h,
      v,
      sky.points,
      colors.colors,
      colors.sprites,
      paper,
      marked,
      focus && lens === 'story' && !bins.length ? chosen : weight > 0.4 && watching ? watching.points : [],
      selected,
      stars.length,
      weight && watching ? watching.ids : null,
      weight,
    );
  }, [
    v,
    w,
    h,
    sky,
    paper,
    marked,
    chosen,
    focus,
    selected,
    bins.length,
    lens,
    weight,
    watching,
    stars.length,
    colors,
  ]);
  const binLookup = useMemo(() => new Map(bins.map((b) => [b.key, b])), [bins]);
  const groupIds = useMemo(() => new Set(groups.map((g) => g.id)), [groups]);
  const labels: Caption[] = [];
  const legendHeight = w <= 490 && !focus ? 80 : 50;
  const cap = Math.max(
    3,
    Math.min(40, Math.floor(((w * h) / (small ? 42000 : 77500)) * (1 + Math.min(2, (v.z - 1) * 0.22)))),
  );
  function place(site: Site, alpha: number, isMember = false, priority = false) {
    if (alpha <= 0.04) return;
    const { x, y } = screen(site, v);
    if (x < 7 || x > w - 7 || y < 46 || y > h - legendHeight) return;
    let title = site.title;
    const time = site.when,
      compact = !!time && !!focus && !site.isYear;
    if (time && !focus) title = site.owner!.title + ' · ' + title;
    const labelSize = small ? 13 : 14;
    const pad = isMember ? 15 : 24;
    const preferred = compact ? 50 : Math.max(time ? 72 : 94, Array.from(title).length * labelSize + pad);
    const width = Math.min(preferred, small ? Math.min(196, w * 0.55) : Math.min(282, w - 12));
    const wrap = width < preferred;
    const height = compact ? 46 : wrap ? 85 : 70;
    const anchor = clamp(x, width / 2 + 6, w - width / 2 - 6);
    const gap = compact ? 2 : isMember ? 3 : small ? 10 : Math.max(13, 40 - (v.z - 1) * 9);
    const tries = compact ? [0, 1, 2] : isMember ? [0, 1] : [0];
    for (const above of tries) {
      const t = y - (compact ? [23, 39, 7][above]! : above ? height - 14 : 14),
        b = t + height,
        l = anchor - width / 2,
        r = anchor + width / 2;
      if (t < 45 || b > h - legendHeight || Math.abs(anchor - x) > width * 0.47) continue;
      if (labels.some((q) => q.r + gap > l && r + gap > q.l && b + gap * 0.6 > q.t && q.b + gap * 0.6 > t)) continue;
      const opacity = priority ? 1 : Math.min(alpha, fade(t, 41, 59), fade(h - legendHeight - b, -5, 11));
      if (opacity < 0.1) continue;
      labels.push({ t, b, l, r, anchor, x, y, title, width, site, opacity, above, isMember, wrap, compact });
      return;
    }
  }
  const z = v.z;
  const pointOnly = !groups.length || stars.length === 1;
  const groupFade = pointOnly ? 0 : Math.max(0, 1 - fade(z, 6, 14));
  const near = fade(z, 2.1, 6.7);
  const grouped = !!focus;
  if (selected !== undefined) {
    const s = sky.events.find((c) => c.e!.id === selected);
    if (s) place(s, 1, true, true);
  }
  if (grouped && bins.length) {
    for (const s of sky.timeSites)
      if (s.owner?.id === focus?.id && !!s.when && binLookup.has(s.when)) place(s, 1, false, true);
  }
  if (watching) {
    if (groupFade > 0) place(watching.group, groupFade);
    for (const s of watching.captions) place(s, near, true);
  }
  const nearby = 1 - 0.54 * weight;
  if (!marked && groupFade > 0) {
    const budget = Math.min(cap, Math.ceil(cap * groupFade));
    for (const s of sky.sites) {
      if (labels.length >= budget) break;
      if (s.owner && s.n === 1 && !s.title.toLowerCase().includes(query)) continue;
      place(s, groupFade * nearby);
    }
  }
  if (!marked && near > 0) {
    for (const s of sky.timeSites) {
      if (labels.length >= cap) break;
      if (!s.owner || !groupIds.has(s.owner.id)) continue;
      place(s, near * (s.isYear ? 1 - fade(z, 6, 11) : fade(z, 4, 9)));
    }
  }
  if (marked && bins.length && near > 0) {
    for (const s of sky.timeSites) {
      if (labels.length >= cap) break;
      if (s.owner?.id === focus?.id && s.when?.length === 7 && !binLookup.has(s.when)) place(s, near);
    }
  }
  const eventFade = (marked && !bins.length) || pointOnly || sky.tiny || stars.length < 28 ? 1 : near;
  if (eventFade > 0) {
    for (const s of sky.events) {
      if (labels.length >= cap && !((grouped && !bins.length && members.length <= 24) || sky.tiny)) break;
      const id = s.e!.id;
      if (id === selected || !(marked || ambient).has(id)) continue;
      place(s, eventFade * nearby, true, grouped || sky.tiny);
    }
  }
  const plateLabel = paper ? '深蓝' : '暖白';
  return (
    <div
      data-testid="mg-star-stage"
      className={'mg-stage mg-sky galaxy mg-galaxy mg-linear-sky mg-stage--' + (paper ? 'paper' : 'sky')}
    >
      <div
        className="mg-viewport"
        ref={ref}
        data-visible={measured}
        data-zoom={Number(z.toFixed(3)).toFixed(Number.isInteger(z) ? 1 : 3)}
        data-tx={v.x}
        data-ty={v.y}
        tabIndex={0}
        aria-label="记忆星图，滚轮或双指缩放，拖动平移，按 0 返回全图"
        {...cam.handlers}
      >
        <canvas ref={paperRef} aria-hidden="true" />
        <div className="mg-sky-top">
          {focus ? (
            <button onClick={back}>‹　{selected ? '返回星云' : period ? '上一层' : '返回星图'}</button>
          ) : z > 1 ? (
            <button onClick={cam.home}>‹　全图</button>
          ) : (
            <span>{query ? '查找结果' : '全景'}</span>
          )}
          <span className="mg-sky-count">
            {focus
              ? period
                ? focus.title + ' · ' + period
                : focus.title
              : fmt(measured) + ' 件' + (z > 1 ? '在视野内' : '')}
          </span>
        </div>
        <div className="mg-sky-options">
          <button
            type="button"
            onClick={() => onPlateChange(paper ? 'sky' : 'paper')}
            aria-label={'切换至' + plateLabel + '底色'}
            title={'切换至' + plateLabel + '底色'}
          >
            ◐
          </button>
          {document.fullscreenEnabled && (
            <button
              type="button"
              aria-label={full ? '退出全屏' : '进入全屏'}
              title={full ? '退出全屏' : '进入全屏'}
              onClick={() =>
                full ? document.exitFullscreen() : ref.current!.closest('.mg-body')!.requestFullscreen()
              }
            >
              <svg width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7">
                <path
                  d={
                    full
                      ? 'M1 6H6V1 M14 1V6H19 M19 14H14V19 M6 19V14H1'
                      : 'M7 2H2V7 M13 2H18V7 M18 13V18H13 M7 18H2V13'
                  }
                />
              </svg>
            </button>
          )}
        </div>
        {labels.map(({ x, y, anchor, t, width, site, title, opacity, above, isMember, wrap, compact }) => (
          <button
            className={
              'mg-map-caption ' + (site.when ? 'mg-sky-period' : isMember ? 'mg-sky-member' : 'mg-sky-anchor')
            }
            data-star={
              site.e
                ? site.e.links[lens].length > 1
                  ? 'cross'
                  : site.e.links[lens].length
                    ? 'event'
                    : 'alone'
                : site.when
                  ? 'time'
                  : 'cloud'
            }
            title={title}
            data-testid={site.e ? 'mg-event-node' : site.when ? 'mg-period-node' : 'mg-theme-node'}
            data-event-id={site.e?.id}
            data-theme-id={site.owner?.id}
            key={site.key}
            data-site={site.key}
            data-tracked={!!(watching && site.e && watching.ids.has(site.e.id))}
            data-x={x}
            data-y={y}
            data-compact={compact}
            data-above={above}
            data-wrap={wrap}
            aria-pressed={site.e ? selected === site.e.id : undefined}
            onClick={() =>
              site.e
                ? openEvent(site.e)
                : site.when
                  ? focus
                    ? into(site.when)
                    : atPeriod(site.owner!, site.when)
                  : openGroup(site.owner!)
            }
            style={{ top: t, left: anchor, width, opacity }}
          >
            <i aria-hidden="true" style={{ left: 'calc(50% + ' + (x - anchor) + 'px)', top: y - t }} />
            <b>{title}</b>
            {site.e ? <small>{site.e.day}</small> : <small>{fmt(site.n)} 件</small>}
          </button>
        ))}
        {!stars.length && (
          <div className="mg-sky-empty">
            没有符合条件的记忆<button onClick={reset}>清除筛选</button>
          </div>
        )}
        {!!stars.length && !focus && (
          <div className="mg-sky-key">
            <span>
              ● <em>云内</em>
            </span>
            <span>
              ◆ <em>独立</em>
            </span>
            <span>
              ◎ <em>跨组</em>
            </span>
          </div>
        )}
        {!!stars.length && (
          <div className="mg-sky-zoom">
            <button aria-label="缩小" onClick={() => cam.zoom(-1)} disabled={z <= 1}>
              −
            </button>
            <input
              type="range"
              aria-label="星图倍率"
              min={1}
              max={maximum}
              step={0.01}
              value={z}
              aria-valuetext={Number(z.toFixed(2)) + ' 倍'}
              onChange={(e) => cam.zoom(Number(e.target.value), undefined, 0, true)}
            />
            <button aria-label="放大" onClick={() => cam.zoom(1)} disabled={z >= maximum}>
              ＋
            </button>
            <button
              className="mg-sky-ratio"
              data-testid="mg-fit-view"
              aria-label="还原全图"
              title="还原全图"
              onClick={cam.home}
            >
              {Number(z.toFixed(2))}×
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
