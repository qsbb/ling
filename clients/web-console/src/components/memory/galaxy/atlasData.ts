import { formatGraphDateTime, graphThemeCaption } from '../../../memoryGraph';
import type { MemoryGraphPoint, MemoryGraphTheme } from '../../../types';

export const lenses = {
  story: ['按经历', '有共同来源的阶段印象或明确的后续'],
  object: ['按对象', '同一个人、地点或物件'],
  topic: ['按话题', '同一话题下可以有多段经历'],
} as const;
export type Lens = keyof typeof lenses;
export type Star = { id: string; title: string; day: string; links: Record<Lens, string[]> };
export type Cloud = { id: string; title: string; basis: string; ids: string[]; mode: Lens };
export type Bin = { key: string; title: string; count: number };
export type HiddenLink = { event: string; group: string };

const origins: Record<string, [Lens, string]> = {
  followup: ['story', '后续 · 整理时确认了前后两件事的延续关系'],
  period_gist: ['story', '阶段印象 · 这些记忆共同支撑这段印象'],
  shared_object: ['object', '共同对象 · 来源指向同一个已标注的对象'],
  shared_topic: ['topic', '共同话题 · 这些记忆提到了相同的名称或标签'],
  topic_compilation: ['topic', '共同话题 · 同一时期的来源中有重复的关键词'],
};

export function indexAtlas(points: MemoryGraphPoint[], themes: MemoryGraphTheme[], hidden: HiddenLink[]) {
  const byId = new Map<string, Star>();
  for (const [id, at, title] of points) {
    byId.set(id, {
      id,
      title,
      day: formatGraphDateTime(at).slice(0, 10),
      links: { story: [], object: [], topic: [] },
    });
  }
  const clouds = new Map<string, Cloud>();
  for (const theme of themes) {
    const origin = origins[theme.summary_origin];
    if (!origin || !theme.event_ids.every((id) => byId.has(id))) continue;
    const [mode, basis] = origin;
    const excluded = new Set(hidden.filter((item) => item.group === theme.id).map((item) => item.event));
    const ids = [...new Set(theme.event_ids)].filter((id) => !excluded.has(id));
    if (ids.length < 2) continue;
    const title = graphThemeCaption(theme);
    clouds.set(theme.id, { id: theme.id, title, basis, ids, mode });
    for (const id of ids) byId.get(id)!.links[mode].push(theme.id);
  }
  return { stars: [...byId.values()], byId, clouds };
}

export type Atlas = ReturnType<typeof indexAtlas>;
export type Filter = 'all' | 'alone' | 'cross';

export function filterAtlas(data: Atlas, lens: Lens, q: string, filter: Filter) {
  const all = [...data.clouds.values()].filter((g) => g.mode === lens);
  const matched = new Set(all.filter((g) => g.title.toLowerCase().includes(q)).map((g) => g.id));
  const stars = data.stars.filter((e) => {
    const ids = e.links[lens];
    if ((filter === 'alone' && ids.length) || (filter === 'cross' && ids.length < 2)) return false;
    return !q || e.title.toLowerCase().includes(q) || ids.some((id) => matched.has(id));
  });
  const counts = new Map<string, number>();
  for (const e of stars) {
    for (const id of e.links[lens]) counts.set(id, 1 + (counts.get(id) ?? 0));
  }
  const groups = all
    .filter((g) => counts.has(g.id))
    .sort((a, b) => Number(matched.has(b.id)) - Number(matched.has(a.id)));
  return {
    stars,
    counts,
    groups,
    alone: stars.filter((e) => !e.links[lens].length).length,
    cross: stars.filter((e) => e.links[lens].length > 1).length,
  };
}

// Dates only locate members inside a cloud. They never create a relationship.
export const memberPageSize = 8;
export function timeBins(members: Star[], period: string): Bin[] {
  if (members.length <= memberPageSize * 3 || period.length >= 7) return [];
  const counts = new Map<string, number>();
  for (const e of members) {
    const key = e.day.slice(0, period ? 7 : 4);
    counts.set(key, 1 + (counts.get(key) ?? 0));
  }
  return [...counts]
    .sort(([a], [b]) => b.localeCompare(a))
    .map(([key, count]) => ({
      key,
      count,
      title: period ? Number(key.slice(5)) + ' 月' : key + ' 年',
    }));
}
