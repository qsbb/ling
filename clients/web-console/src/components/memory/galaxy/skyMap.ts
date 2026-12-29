import type { Cloud, Star, Lens } from './atlasData';

// Stable per-record jitter, independent of the order of an API page.
function seedOf(id: string) {
  let value = 2166136261;
  for (let i = 0; i < id.length; i++) value = Math.imul(value ^ id.charCodeAt(i), 16777619);
  return (value >>> 0) % 1000003;
}
const noise = (i: number) => {
  const n = Math.sin(i * 14.719 + 4.323) * 2463.872;
  return n - Math.floor(n);
};
export type XY = { x: number; y: number };
export type Site = XY & {
  key: string;
  owner?: Cloud;
  e?: Star;
  n: number;
  rank: number;
  title: string;
  when?: string;
  isYear?: boolean;
};
export type Dot = XY & { e: Star; kind: number; r: number; color: number; base: boolean };
const tau = Math.PI * 2;
export function bounds(points: XY[]) {
  let l = Infinity,
    r = -Infinity,
    t = Infinity,
    b = -Infinity;
  for (const p of points) {
    l = Math.min(l, p.x);
    r = Math.max(r, p.x);
    t = Math.min(t, p.y);
    b = Math.max(b, p.y);
  }
  return { x: (l + r) / 2, y: (t + b) / 2, w: r - l, h: b - t };
}
// A few real memories should leave room for their titles at 1×. Move close
// neighbors apart in screen space while retaining the curve of each arm.
// Only a screenful of captions enters this pass, never the full large graph.
function spreadApart(points: Dot[], sites: Site[], width: number, height: number) {
  const narrow = width < 600;
  const margin = Math.min(width * 0.21, 102);
  const floor = height - (narrow ? 147 : 119);
  const column = Math.min(width * 0.5, narrow ? 145 : 203);
  const row = narrow ? 93 : 107;
  const contain = (p: XY) => {
    p.x = Math.max(margin, Math.min(width - margin, p.x));
    p.y = Math.max(76, Math.min(floor, p.y));
  };
  if (points.length === 1) {
    points[0]!.x = width / 2;
    points[0]!.y = height / 2 - 20;
  }
  points.forEach(contain);
  for (let pass = 0; pass < 20; pass++) {
    for (const [i, a] of points.entries()) {
      for (let j = 0; j < i; j++) {
        const b = points[j]!;
        const dx = (a.x - b.x) / column,
          dy = (a.y - b.y) / row;
        const distance = Math.hypot(dx, dy);
        if (distance >= 1.1) continue;
        const angle = distance ? Math.atan2(dy, dx) : noise(i + j) * tau;
        const step = (1.1 - distance) / 2;
        const x = Math.cos(angle) * column * step,
          y = Math.sin(angle) * row * step;
        a.x += x;
        a.y += y;
        b.x -= x;
        b.y -= y;
        contain(a);
        contain(b);
      }
    }
  }
  const locations = new Map(points.map((p) => [p.e.id, p]));
  for (const site of sites) {
    const peers = site.owner!.ids.flatMap((id) => locations.get(id) ?? []);
    if (!peers.length) continue;
    const b = bounds(peers);
    site.x = b.x;
    site.y = b.y;
  }
}

export function mapSky(
  groups: Cloud[],
  stars: Star[],
  available: ReadonlyMap<string, Star>,
  lens: Lens,
  w: number,
  h: number,
  query: string,
) {
  const sites: Site[] = [],
    points: Dot[] = [];
  const match = new Set(stars.map((e) => e.id));
  const small = w < 600;
  const tiny = stars.length <= Math.min(32, Math.max(4, Math.floor((w * h) / 26500)));
  const tilt = h > w * 1.1 ? -1.22 : -0.27;
  const project = (x: number, y: number) => ({
    x: Math.cos(tilt) * x - Math.sin(tilt) * y * 0.54,
    y: Math.sin(tilt) * x + Math.cos(tilt) * y * 0.54,
  });
  function arm(t: number, branch: number, key: number) {
    const r = 0.017 + Math.pow(t, 1.01) * 0.983;
    const a = 3.56 * Math.log((r + 0.095) / 1.03) + branch * Math.PI + 0.075;
    const spread = (0.061 + 0.079 * r) * (noise(key * 119) < 0.21 ? 1.87 : 1);
    const q = (noise(key * 31) + noise(key * 18) - 1) * spread * 1.7;
    const l = r + spread * (noise(key * 13) + noise(key * 79) - 1);
    return project(Math.cos(a) * l - Math.sin(a) * q, Math.sin(a) * l + Math.cos(a) * q);
  }
  // Positions are chosen once for a search/lens. Selection, page, date
  // drill-down and magnification never recompute them.
  const hosts = new Map<string, XY>();
  const timeSites: Site[] = [];
  const active = new Set(match);
  for (const [j, g] of groups.entries()) {
    const ids = g.ids;
    const n = ids.reduce((total, id) => total + Number(match.has(id)), 0);
    const seed = seedOf(g.id);
    let center = groups.length === 1 && j === 0 ? { x: 0, y: 0 } : arm(noise(seed * 27), seed % 2, seed);
    const shared = ids.find((id) => hosts.has(id));
    const large = ids.length > 24;
    if (shared !== undefined && !large) {
      const star = hosts.get(shared)!;
      center = { x: star.x + (star.x > 0 ? -0.038 : 0.038), y: star.y + 0.028 };
    }
    const site = {
      ...center,
      key: g.id,
      owner: g,
      n,
      rank: (query && g.title.toLowerCase().includes(query) ? 35 : 0) + (noise(21 * seed) + Math.min(0.5, n / 100)),
      title: g.title,
    };
    sites.push(site);
    const years = [...new Set(ids.map((id) => available.get(id)!.day.slice(0, 4)))];
    const radius = large ? Math.min(0.55, 0.019 * Math.sqrt(ids.length)) : 0.018 + 0.026 * Math.sqrt(ids.length / 9);
    const yearsMap = new Map<string, string[]>();
    for (const [ix, id] of ids.entries()) {
      const e = available.get(id)!;
      active.add(id);
      const k = seedOf(id) * 47 + 379;
      let x = center.x,
        y = center.y;
      if (large) {
        const year = e.day.slice(0, 4),
          month = e.day.slice(0, 7);
        for (const key of [year, month]) {
          if (!yearsMap.has(key)) yearsMap.set(key, []);
          yearsMap.get(key)!.push(id);
        }
        const yr = years.indexOf(year),
          a = -2.85 + (yr * tau) / years.length + seed * 0.17;
        if (years.length > 1) {
          x += Math.cos(a) * radius * 0.66;
          y += Math.sin(a) * radius * 0.445;
        }
        const m = Number(month.slice(5)) - 1;
        const angle = 2.4 * m + 0.23 * yr,
          r = radius * (0.13 + 0.19 * Math.sqrt(m / 11)) * (years.length > 1 ? 1 : 2.1);
        x += Math.cos(angle) * r;
        y += Math.sin(angle) * r * 0.85;
        const b = noise(k * 39) * tau,
          d = radius * (0.016 + 0.072 * Math.sqrt(noise(k))) * (years.length > 1 ? 1 : 2.1);
        x += Math.cos(b) * d;
        y += Math.sin(b) * d * 0.86;
      } else {
        const a = (tau * ix) / ids.length + noise(seed * 13) * tau + (noise(k) * 0.28 - 0.14);
        const d = radius * (0.51 + noise(k * 63) * 0.46);
        x += Math.cos(a) * d;
        y += Math.sin(a) * d * 0.74;
      }
      if (large && small) y = center.y + (y - center.y) * 1.53;
      if (!hosts.has(id)) hosts.set(id, { x, y });
    }
    for (const [when, list] of yearsMap) {
      const isYear = when.length === 4;
      const b = bounds(list.map((id) => hosts.get(id)!));
      timeSites.push({
        x: b.x,
        y: b.y,
        key: g.id + '/' + when,
        owner: g,
        when,
        isYear,
        title: isYear ? when + ' 年' : Number(when.slice(5)) + ' 月',
        n: list.length,
        rank: list.length,
      });
    }
  }
  for (const id of active) {
    const e = available.get(id)!;
    const i = seedOf(id) * 47 + 379;
    const kind = e.links[lens].length === 0 ? 0 : e.links[lens].length > 1 ? 2 : 1;
    let p = hosts.get(id);
    if (!p) {
      const phi = noise(i * 137) * tau,
        r = Math.sqrt(noise(i * 9));
      p =
        groups.length < 3 || noise(i * 11) < 0.56
          ? arm(noise(i * 18), i % 2, i)
          : project(r * Math.cos(phi) * 1.04, r * Math.sin(phi) * 1.08);
    }
    const brightness = noise(19 * i);
    points.push({
      ...p,
      e,
      kind,
      base: match.has(id),
      r: brightness,
      color: kind === 1 ? [1, 1, 3, 4, 5][i % 5]! : kind,
    });
  }
  const ext = points.reduce((r, p) => ({ x: Math.max(r.x, Math.abs(p.x)), y: Math.max(r.y, Math.abs(p.y)) }), {
    x: 0.005,
    y: 0.005,
  });
  const scale =
    Math.min((w - 36) / (2 * ext.x), (h - (small ? 135 : 84)) / (2 * ext.y)) *
    (groups.length === 1 && stars.length > 24 ? 0.7 : 1);
  function fit(p: XY) {
    p.x = w / 2 + p.x * scale;
    p.y = h / 2 - (small ? 12 : 0) + p.y * scale;
  }
  for (const p of points) fit(p);
  for (const s of sites) fit(s);
  for (const s of timeSites) fit(s);
  if (tiny)
    spreadApart(
      points.filter((p) => p.base),
      sites,
      w,
      h,
    );
  const byId = new Map<string, Dot>();
  const events: Site[] = [];
  for (const p of points) {
    byId.set(p.e.id, p);
    const s = {
      x: p.x,
      y: p.y,
      key: 'e' + p.e.id,
      e: p.e,
      n: 1,
      title: p.e.title,
      rank: noise((seedOf(p.e.id) * 47 + 379) * 71) * 0.8,
    };
    if (!tiny && p.kind === 0 && p.base) sites.push(s);
    events.push(s);
  }
  const order = (a: Site, b: Site) => b.rank - a.rank;
  return {
    sites: sites.sort(order),
    points,
    events: events.sort(order),
    byId,
    timeSites: timeSites.sort(order),
    tiny,
  };
}
