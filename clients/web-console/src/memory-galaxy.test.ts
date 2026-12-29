import { expect, it } from 'vitest';
import { filterAtlas, indexAtlas, timeBins } from './components/memory/galaxy/atlasData';
import { mapSky } from './components/memory/galaxy/skyMap';
import { around, origin } from './components/memory/galaxy/linearCamera';
import type { MemoryGraphPoint, MemoryGraphTheme } from './types';

function group(id: string, summary: string, summary_origin: string, event_ids: string[]): MemoryGraphTheme {
  return {
    id,
    summary,
    summary_origin,
    event_ids,
    source_window_id: null,
    source_visibility: 'subject_private',
    period_start: '2026-01-01',
    period_end: '2026-03-31',
    topic_terms: [],
    confidence: null,
  };
}

it('同一条记录只画一次，切换视角和撤下单个关联保留其他依据', () => {
  const points: MemoryGraphPoint[] = [
    ['a', '2026-01-10', '给旧相机换零件'],
    ['b', '2026-01-20', '带上修好的相机去书店'],
    ['c', '2026-01-21', '帮店主搬箱子'],
    ['d', '2026-02-10', '散步时遇见小猫'],
  ];
  const themes = [
    group('fix', '修相机', 'followup', ['a', 'b']),
    group('shop', '书店搬迁', 'period_gist', ['b', 'c']),
    group('camera', '旧相机', 'shared_object', ['a', 'b']),
    group('photo', '摄影', 'shared_topic', ['a', 'b', 'd']),
    group('missing', '无权读取', 'period_gist', ['b', 'removed']),
  ];
  const data = indexAtlas(points, themes, []);
  const view = filterAtlas(data, 'story', '', 'all');
  expect([view.groups.length, view.alone, view.cross]).toEqual([2, 1, 1]);
  const sky = mapSky(view.groups, view.stars, data.byId, 'story', 1200, 600, '');
  expect(sky.points.map((p) => p.e.id)).toEqual(['a', 'b', 'c', 'd']);
  expect(filterAtlas(data, 'object', '旧相机', 'all').stars.map((s) => s.id)).toEqual(['a', 'b']);
  expect(filterAtlas(data, 'topic', '摄影', 'all').stars.map((s) => s.id)).toEqual(['a', 'b', 'd']);
  const changed = indexAtlas(points, themes, [{ event: 'b', group: 'fix' }]);
  expect(changed.byId.get('b')?.links).toEqual({ story: ['shop'], object: ['camera'], topic: ['photo'] });
  expect(data.byId.get('b')?.links.story).toEqual(['fix', 'shop']);
});

it('同年大星云在图上和详情中都能定位年份和月份，日期不新增归属', () => {
  const points: MemoryGraphPoint[] = Array.from({ length: 100 }, (_, i) => [
    String(i),
    i % 2 ? '2026-02-04' : '2026-01-12',
    '海边的日记 ' + i,
  ]);
  const data = indexAtlas(
    points,
    [
      group(
        'topic',
        '海边',
        'shared_topic',
        points.map((p) => p[0]),
      ),
    ],
    [],
  );
  const view = filterAtlas(data, 'topic', '', 'all');
  const sky = mapSky(view.groups, view.stars, data.byId, 'topic', 375, 480, '');
  for (const span of ['', '2026']) {
    for (const bin of timeBins(data.stars, span)) {
      expect(sky.timeSites.find((site) => site.when === bin.key)?.n).toBe(bin.count);
    }
  }
  expect(timeBins(data.stars, '2026-01')).toEqual([]);
  expect(data.clouds.size).toBe(1);
});

it('倍率以指针为中心变化，捏合时同时跟随双指中点', () => {
  const anchor = { x: 150, y: 80 };
  const next = around(origin, 2.5, anchor);
  expect(next).toEqual({ x: -225, y: -120, z: 2.5 });
  const moved = around(next, 5, anchor, { x: 170, y: 90 });
  expect(moved.x + anchor.x * moved.z).toBe(170);
  expect(moved.y + anchor.y * moved.z).toBe(90);
});
