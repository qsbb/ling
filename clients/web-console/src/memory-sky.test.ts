// @vitest-environment jsdom
import { createElement } from 'react';
import { cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryGraphCanvas, type MemoryGraphCanvasProps } from './components/MemoryGraphCanvas';
import { buildMemoryGraphLayout, preserveGraphAnchor, visibleGraph } from './memoryGraph';
import type { MemoryGraphResponse } from './types';

const at = '2026-12-01T08:00:00Z';
const source = {
  summary_origin: 'source_compilation',
  source_visibility: 'subject_private',
  source_window_id: null,
  confidence: null,
};

function graph(themes: number, events: number, members = 10): MemoryGraphResponse {
  return {
    graph_version: '1',
    generated_at: at,
    state: 'ready',
    total_events: Math.max(events, themes * members),
    total_themes: themes,
    limit: 100,
    offset: 0,
    has_more: themes * members > events,
    unclustered_event_ids: [],
    themes: Array.from({ length: themes }, (_, i) => ({
      ...source,
      id: 't' + i,
      summary: '主题 ' + i,
      topic_terms: ['雨天'],
      period_start: at,
      period_end: at,
      event_ids: Array.from({ length: members }, (_, j) => 'e' + (i * members + j)),
    })),
    events: Array.from({ length: events }, (_, i) => ({
      ...source,
      id: 'e' + i,
      summary: '记忆 ' + i,
      occurred_start: at,
      occurred_end: at,
      source_event_ids: [],
      source_count: 1,
      source_ids: ['source' + i],
    })),
  };
}

function readTransform(value: string) {
  const parts = value.match(/translate3d\(([-\d.]+)px, ([-\d.]+)px, 0(?:px)?\) scale\(([\d.]+)\)/)!;
  return { x: Number(parts[1]), y: Number(parts[2]), scale: Number(parts[3]) };
}

const view = { w: 720, h: 480 };
const camera = { x: 0, y: 0, scale: 1 };
const props = (data: MemoryGraphResponse): MemoryGraphCanvasProps => ({
  layout: buildMemoryGraphLayout(data),
  plate: 'sky',
  selectedEventId: null,
  selectedThemeId: null,
  onSelectTheme: vi.fn(),
  onSelectEvent: vi.fn(),
  onPlateChange: vi.fn(),
  onClearSelection: vi.fn(),
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('记忆星图', () => {
  it('主题补齐后忽略旧布局排队的指针点击，允许键盘和新点击', async () => {
    const pending = props(graph(0, 3));
    const ready = props(graph(1, 3, 3));
    const view = render(createElement(MemoryGraphCanvas, { ...pending, themesPending: true }));
    const oldClick = new MouseEvent('click', { bubbles: true, detail: 1 });
    Object.defineProperty(oldClick, 'timeStamp', { value: performance.now() - 1 });
    view.rerender(createElement(MemoryGraphCanvas, ready));
    const node = view.getAllByTestId('mg-event-node')[0]!;
    fireEvent.click(node, { detail: 1 });
    expect(ready.onSelectEvent).not.toHaveBeenCalled();
    fireEvent.click(node, { detail: 0 });
    expect(ready.onSelectEvent).toHaveBeenCalledOnce();
    await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
    fireEvent(node, oldClick);
    expect(ready.onSelectEvent).toHaveBeenCalledOnce();
    fireEvent.pointerDown(node);
    fireEvent.click(node, { detail: 1 });
    expect(ready.onSelectEvent).toHaveBeenCalledTimes(2);
  });

  it('星团标签能区分同一固定开头的主题，保留短标题和无障碍全文', () => {
    const data = graph(3, 6, 2);
    const names = ['旧书店、河岸', '新唱片、窗边', '冬夜手记'];
    data.themes.forEach((theme, index) => {
      const name = names[index]!;
      theme.topic_terms = index === 2 ? ['咖啡'] : name.split('、');
      theme.summary_origin = 'topic_compilation';
      theme.summary = index === 2 ? name : '这段时间有几件事都提到：' + name;
    });
    const screen = render(createElement(MemoryGraphCanvas, props(data)));
    for (const [i, theme] of data.themes.entries()) {
      const button = screen.container.querySelector(`[data-theme-id="${theme.id}"].mg-theme-node`)!;
      expect(button.getAttribute('aria-label')).toContain(theme.summary);
      expect(button.querySelector('.mg-theme-node__terms')?.textContent).toBe(names[i]);
    }
  });

  it('页外主题变多时只渲染附近节点，平移后能访问最远处的主题与占位点', () => {
    const layout = buildMemoryGraphLayout(graph(400, 100));
    const first = visibleGraph(layout, camera, view);
    const last = layout.themes.at(-1)!;
    expect(first.events.length).toBeGreaterThan(0);
    expect(first.themes).not.toContain(last);
    const moved = visibleGraph(layout, { x: view.w / 2 - last.x, y: view.h / 2 - last.y, scale: 1 }, view);
    expect(moved.themes).toContain(last);
    expect(moved.unloadedPips.some((item) => item.themeId === last.theme.id)).toBe(true);
    expect(moved.links.every((item) => item.unloaded)).toBe(true);
    const screen = render(createElement(MemoryGraphCanvas, props(graph(400, 100))));
    expect(screen.getAllByTestId('mg-theme-node').length).toBeLessThan(layout.themes.length / 10);
    expect(screen.getByTestId('mg-minimap').querySelectorAll('*').length).toBeLessThan(10);
  });

  it('极远全览合并星点，放大或回到最近主题后恢复可交互按钮', () => {
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(296);
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(382);
    const screen = render(createElement(MemoryGraphCanvas, props(graph(400, 100))));
    expect(screen.getAllByTestId('mg-event-node').length).toBeGreaterThan(0);
    fireEvent.click(screen.getByTestId('mg-fit-view'));
    expect(screen.getByTestId('mg-atlas-points').getAttribute('d')!.match(/M/g)).toHaveLength(400);
    expect(screen.queryAllByTestId('mg-theme-node')).toHaveLength(0);
    fireEvent.click(screen.getByTestId('mg-focus-latest'));
    expect(screen.getAllByTestId('mg-theme-node').length).toBeGreaterThan(0);
    expect(screen.queryByTestId('mg-atlas-points')).toBeNull();
  });

  it('三组主题初始视角完整呈现，窄屏能看到最近主题与组内事件', () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get');
    const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get');
    const input = props(graph(3, 12, 4));
    for (const [w, h] of [[1184, 605], [296, 386]] as const) {
      width.mockReturnValue(w);
      height.mockReturnValue(h);
      const screen = render(createElement(MemoryGraphCanvas, input));
      const frame = readTransform(screen.getByTestId('mg-star-world').style.transform);
      const { events, themes } = input.layout;
      const check = w > 300 ? [...events, ...themes] : [...events.filter((e) => e.themeId === 't2'), themes[2]!];
      expect(check).toHaveLength(w > 300 ? 15 : 5);
      for (const node of check) {
        const x = node.x * frame.scale + frame.x;
        const y = node.y * frame.scale + frame.y;
        expect(x).toBeGreaterThan(25);
        expect(x).toBeLessThan(w - 25);
        expect(y).toBeGreaterThan(45);
        expect(y).toBeLessThan(h - 45);
      }
      screen.unmount();
    }
  });

  it('高密度主题中已加载事件的位置一一对应，所有可见连线均来自成员数据', () => {
    const layout = buildMemoryGraphLayout(graph(1, 120, 120));
    expect(new Set(layout.events.map((node) => [node.x, node.y].join(','))).size).toBe(120);
    expect(layout.links.map((link) => link.eventId)).toEqual(layout.themes[0]!.theme.event_ids);
  });

  it('事件先到时不报告独立事件，补主题后保持选中按钮、焦点和用户视角', () => {
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(view.w);
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(view.h);
    const pending = props(graph(0, 6));
    const complete = props(graph(24, 6, 3));
    const screen = render(createElement(MemoryGraphCanvas, { ...pending, themesPending: true }));
    expect(screen.queryByText('独立事件')).toBeNull();
    const button = screen.getByRole('button', { name: /^事件：记忆 0，/ });
    fireEvent.click(button);
    expect(pending.onSelectEvent).toHaveBeenCalledWith('e0', null);
    button.focus();
    fireEvent.keyDown(button, { key: '+' });
    const world = screen.getByTestId('mg-star-world');
    const oldTransform = world.style.transform;
    const oldNode = pending.layout.eventMap.e0!;
    const newNode = complete.layout.eventMap.e0!;
    const before = readTransform(oldTransform);
    expect(newNode.x).not.toBe(oldNode.x);
    screen.rerender(createElement(MemoryGraphCanvas, { ...complete, selectedEventId: 'e0' }));
    const after = readTransform(world.style.transform);
    expect(after.scale).toBe(before.scale);
    expect(after.x + newNode.x * after.scale).toBeCloseTo(before.x + oldNode.x * before.scale);
    expect(after.y + newNode.y * after.scale).toBeCloseTo(before.y + oldNode.y * before.scale);
    expect(document.activeElement).toBe(button);
    expect(button.getAttribute('aria-pressed')).toBe('true');
    fireEvent.keyDown(button, { key: 'Escape' });
    expect(complete.onClearSelection).toHaveBeenCalledTimes(1);
  });

  it('没有选中时保留视口中最近事件的位置，未看到任何事件时不强制居中', () => {
    const oldLayout = buildMemoryGraphLayout(graph(0, 1));
    const nextLayout = buildMemoryGraphLayout(graph(2, 1));
    const old = oldLayout.eventMap.e0!;
    const next = nextLayout.eventMap.e0!;
    const updated = preserveGraphAnchor(oldLayout, nextLayout, camera, view, null, null);
    expect(updated.x + next.x).toBe(old.x);
    expect(updated.y + next.y).toBe(old.y);
    const away = { x: 900, y: 900, scale: 1.25 };
    expect(preserveGraphAnchor(oldLayout, nextLayout, away, view, null, null)).toEqual(away);
  });

  it('只看关联按真实边处理跨主题事件，保留键盘选择、全屏退出与底图入口', () => {
    const data = graph(2, 5, 2);
    data.themes[1]!.event_ids.push('e0');
    data.unclustered_event_ids.push('e4');
    const input = { ...props(data), selectedEventId: 'e0' };
    const screen = render(createElement(MemoryGraphCanvas, input));
    expect(screen.getAllByTestId('mg-event-node')).toHaveLength(5);
    fireEvent.click(screen.getByRole('button', { name: '只看关联' }));
    expect(screen.getAllByTestId('mg-theme-node')).toHaveLength(2);
    expect(screen.getAllByTestId('mg-event-node')).toHaveLength(1);
    expect(screen.container.querySelectorAll('.mg-link')).toHaveLength(2);
    fireEvent.click(screen.getByRole('button', { name: '宣纸底图' }));
    expect(input.onPlateChange).toHaveBeenCalledWith('paper');
    fireEvent.click(screen.getByRole('button', { name: '全屏' }));
    expect(screen.getByRole('button', { name: '退出全屏' })).toBeTruthy();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.getByRole('button', { name: '全屏' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '只看关联' }));
    expect(screen.getAllByTestId('mg-event-node')).toHaveLength(5);
  });
});
