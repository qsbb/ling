/** 星体用可访问按钮，星线只取自后端给出的主题成员。 */
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  formatGraphDateRange,
  formatThemePeriod,
  graphVisibilityLabel,
  graphThemeCaption,
  preserveGraphAnchor,
  visibleGraph,
  type GraphCamera,
  type MemoryGraphLayout,
} from '../memoryGraph';
import '../memory-sky.css';

export type StarMapPlate = 'sky' | 'paper';

// Only numeric geometry and identifiers may survive a trip out of the canvas.
export interface GraphViewport {
  page: string;
  camera: GraphCamera;
  w: number;
  h: number;
  anchor?: { x: number; y: number; event: string | null; theme: string | null };
}

export interface MemoryGraphCanvasProps {
  viewport?: React.RefObject<GraphViewport | null>;
  layout: MemoryGraphLayout;
  plate: StarMapPlate;
  onPlateChange: (plate: StarMapPlate) => void;
  selectedThemeId: string | null;
  selectedEventId: string | null;
  onSelectTheme: (themeId: string) => void;
  onSelectEvent: (eventId: string, themeId: string | null) => void;
  /**
   * 外部（时期索引条/主题速查）请求把镜头移到某个星域。
   * `nonce` 变化即触发一次定位，相同的坐标重复点击也能再次生效。
   */
  focusRequest?: { x: number; y: number; nonce: number; minScale?: number } | null;
  /** 主题速查命中集合（非空时高亮命中星团、淡出未命中星团）。 */
  highlightedThemeIds?: ReadonlySet<string> | null;
  /** 事件已到、主题尚未确认时，事件没有“独立”结论。 */
  themesPending?: boolean;
  onClearSelection?: () => void;
}

const READABLE_SCALE = 0.84;
const MAX_SCALE = 2.15;

/** 缩放分级：缩远全览态隐藏事件标签，只保留主题主星与星云轮廓。 */
export type ZoomTier = 'overview' | 'mid' | 'detail';

export function zoomTierFor(scale: number): ZoomTier {
  if (scale < 0.55) return 'overview';
  if (scale < 0.95) return 'mid';
  return 'detail';
}


function clampScale(value: number): number {
  return Math.max(0.001, Math.min(MAX_SCALE, value));
}

function truncateText(text: string, maxChars: number): string {
  const clean = text.replace(/\s+/g, ' ').trim();
  return clean.length <= maxChars ? clean : clean.slice(0, maxChars) + '…';
}

function Glyph({ path }: { path: string }) {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.7" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true">
      <path d={path} />
    </svg>
  );
}

const starPath = 'M10 3l2.5 7.5L20 13l-7.5 2.5L10 23l-2.5-7.5L0 13l7.5-2.5z M19 1v7 M15.5 4.5h7';
const targetPath = 'M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0M1 12h5m12 0h5M12 1v5m0 12v5m0-11h.1';

/** 一块固定大小的星尘纹理。使用三条复合路径，避免为每个背景点分配 DOM。 */
function StarDust({ stars }: { stars: MemoryGraphLayout['ambientStars'] }) {
  const id = useId();
  const paths = useMemo(() => {
    const layers = ['', '', ''];
    for (const star of stars) {
      const x = star.x;
      const y = star.y;
      const layer = star.r < 1.45 ? 0 : star.opacity < 0.68 ? 1 : 2;
      layers[layer] += layer === 2 ? `M${x - 2} ${y}h4m-2 -2v4` : `M${x} ${y}h.1`;
    }
    return layers;
  }, [stars]);
  return (
    <svg className="mg-dust" aria-hidden="true">
      <defs>
        <pattern id={id} width="577" height="391" patternUnits="userSpaceOnUse" stroke="currentColor" strokeLinecap="round">
          <path d={paths[0]} opacity=".28" strokeWidth=".78" />
          <path d={paths[1]} opacity=".43" strokeWidth="1.4" />
          <path d={paths[2]} opacity=".57" strokeWidth=".75" />
        </pattern>
      </defs>
      <rect width="100%" height="100%" fill={`url(#${id})`} />
    </svg>
  );
}

export function MemoryGraphCanvas({
  viewport,
  layout,
  plate,
  onPlateChange,
  selectedThemeId,
  selectedEventId,
  onSelectTheme,
  onSelectEvent,
  focusRequest = null,
  highlightedThemeIds = null,
  themesPending = false,
  onClearSelection,
}: MemoryGraphCanvasProps): React.ReactElement {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const saved = useRef(viewport?.current);
  const [transform, setTransform] = useState<GraphCamera>({ x: 0, y: 0, scale: 1 });
  const [viewportSize, setViewportSize] = useState(() =>
    layout.themes.length <= 4 && layout.events.length <= 12
      ? { w: layout.width, h: layout.height }
      : { w: 960, h: 560 },
  );
  const [dragging, setDragging] = useState(false);
  const [animateGlide, setAnimateGlide] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [onlyRelated, setOnlyRelated] = useState(false);
  const [hovered, setHovered] = useState<{ kind: 'theme' | 'event' | 'unloaded'; id: string } | null>(null);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
  } | null>(null);
  const interacted = useRef(false);
  const wasPending = useRef(themesPending);
  const placedAt = useRef(0);
  const pointerDownAt = useRef<number | null>(null);
  // A queued input can be dispatched against a different star after React
  // commits the theme layout. Keep keyboard activation independent of it.
  useLayoutEffect(() => {
    const completed = wasPending.current && !themesPending;
    wasPending.current = themesPending;
    if (!completed) return;
    placedAt.current = Number.POSITIVE_INFINITY;
    const frame = requestAnimationFrame(() => { placedAt.current = performance.now(); });
    return () => {
      cancelAnimationFrame(frame);
      placedAt.current = 0;
    };
  }, [themesPending]);
  const previous = useRef<{ layout: MemoryGraphLayout; key: string } | null>(null);
  const selectionPoint = selectedEventId ? layout.eventMap[selectedEventId]
    : selectedThemeId ? layout.themeMap[selectedThemeId] : undefined;

  const frameGraph = useCallback((fit: boolean) => {
    const el = viewportRef.current;
    if (!el || !el.clientWidth || !el.clientHeight) return;
    const w = el.clientWidth;
    const h = el.clientHeight;
    setViewportSize({ w, h });
    const ratio = Math.min((w - 32) / layout.width, (h - 72) / layout.height, 1.1);
    const smallGraph = layout.themes.length <= 4 && layout.events.length <= 20;
    const overview = fit || ratio >= (smallGraph ? 0.48 : 0.63);
    const latest = [...layout.themes].reverse().find((theme) => theme.loadedEventCount > 0)
      ?? layout.events.at(-1) ?? layout.themes.at(-1);
    // 窄屏以最近的完整星团为起点。两侧各给事件文字留白，避免只显示半颗星。
    const readable = latest && 'orbitRadius' in latest
      ? Math.min(READABLE_SCALE, Math.max(0.43, (w - 90) / (latest.orbitRadius * 2.46)))
      : READABLE_SCALE;
    const scale = clampScale(overview ? ratio : readable);
    // 大图首屏要能直接阅读最近的主题。镜头靠边时尽量利用剩下的可见区域。
    const position = (length: number, span: number, center: number) => {
      if (overview || span * scale <= length) return (length - span * scale) / 2;
      return Math.min(0, Math.max(length - span * scale, length / 2 - center * scale));
    };
    setTransform({
      x: position(w, layout.width, latest?.x ?? 0),
      y: position(h, layout.height, latest?.y ?? 0),
      scale,
    });
  }, [layout]);

  const focusPoint = useCallback((cx: number, cy: number, minScale = 0.92) => {
    const el = viewportRef.current;
    if (!el || !el.clientWidth || !el.clientHeight) return;
    const w = el.clientWidth;
    const h = el.clientHeight;
    interacted.current = true;
    setAnimateGlide(true);
    setTransform((prev) => {
      const scale = clampScale(Math.max(prev.scale, minScale));
      return { scale, x: w / 2 - cx * scale, y: h / 2 - cy * scale };
    });
  }, []);

  // 只以当页事件标识页面。主题补齐、跨页展开、来源刷新都不应重置用户镜头。
  const key = useMemo(() => JSON.stringify(
    layout.events.filter((e) => !e.fromThemeDetail).map((e) => e.event.id).sort(),
  ), [layout]);
  useLayoutEffect(() => {
    const last = previous.current;
    if (last?.layout === layout) return;
    previous.current = { layout, key };
    const hoverId = hovered?.kind === 'event' ? hovered.id : null;
    const focusedId = viewportRef.current?.querySelector<HTMLElement>('button[data-event-id]:focus')?.dataset.eventId;
    const anchorId = selectedEventId ?? focusedId ?? hoverId;
    setHovered(null);
    setAnimateGlide(false);
    if (!last || last.key !== key) {
      interacted.current = false;
      setOnlyRelated(false);
      frameGraph(false);
    } else if (!interacted.current && !selectionPoint && !anchorId) {
      frameGraph(false);
    } else {
      setTransform((old) =>
        preserveGraphAnchor(last.layout, layout, old, viewportSize, anchorId, selectedThemeId),
      );
    }
  }, [key, layout, selectionPoint, selectedEventId, selectedThemeId, frameGraph, viewportSize, hovered]);

  useLayoutEffect(() => {
    const old = saved.current;
    if (!old || interacted.current) return;
    const anchor = old.anchor;
    // Wait for the authorized page, including lazy theme members. A new
    // pointer/keyboard movement wins over a late restoration.
    if (anchor && (!selectionPoint || anchor.event !== selectedEventId || anchor.theme !== selectedThemeId)) return;
    if (!anchor && (old.page !== key || themesPending)) return;
    saved.current = null;
    interacted.current = true;
    const w = viewportRef.current?.clientWidth || old.w;
    const h = viewportRef.current?.clientHeight || old.h;
    const { x, y, scale } = old.camera;
    setViewportSize({ w, h });
    setTransform({
      scale,
      x: x + (w - old.w) / 2 + (anchor && selectionPoint ? (anchor.x - selectionPoint.x) * scale : 0),
      y: y + (h - old.h) / 2 + (anchor && selectionPoint ? (anchor.y - selectionPoint.y) * scale : 0),
    });
  }, [key, selectionPoint, selectedEventId, selectedThemeId, themesPending]);

  useLayoutEffect(() => {
    if (viewport) viewport.current = {
      page: key, camera: transform, ...viewportSize,
      anchor: selectionPoint && {
        x: selectionPoint.x, y: selectionPoint.y, event: selectedEventId, theme: selectedThemeId,
      },
    };
  }, [viewport, key, transform, viewportSize, selectedEventId, selectedThemeId, selectionPoint]);

  const lastFocusNonce = useRef<number | null>(null);
  useEffect(() => {
    if (!focusRequest || lastFocusNonce.current === focusRequest.nonce) return;
    lastFocusNonce.current = focusRequest.nonce;
    setOnlyRelated(false);
    focusPoint(focusRequest.x, focusRequest.y, focusRequest.minScale ?? READABLE_SCALE);
  }, [focusPoint, focusRequest]);

  // 隐藏的页签会收到 0×0 的测量，保留进入前的视口，避免再次打开时挪动。
  useLayoutEffect(() => {
    const el = viewportRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      if (!w || !h || (w === viewportSize.w && h === viewportSize.h)) return;
      setViewportSize({ w, h });
      if (selectionPoint) focusPoint(selectionPoint.x, selectionPoint.y, 0);
      else if (!interacted.current) frameGraph(false);
      else setTransform((old) => ({
        ...old,
        x: old.x + (w - viewportSize.w) / 2,
        y: old.y + (h - viewportSize.h) / 2,
      }));
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [focusPoint, frameGraph, viewportSize, selectionPoint]);

  // 让阅读栏随星图一起进入全屏。嵌入式浏览器不支持原生全屏时使用页面内展开。
  const toggleExpanded = () => {
    const host = viewportRef.current?.closest<HTMLElement>('.mg-body') ?? viewportRef.current?.parentElement;
    if (!host) return;
    if (expanded) {
      if (document.fullscreenElement === host) void document.exitFullscreen().catch(() => {});
    } else if (host.requestFullscreen) {
      void host.requestFullscreen().catch(() => {});
    }
    setExpanded(!expanded);
  };

  useEffect(() => {
    if (!expanded) return;
    const host = viewportRef.current?.closest<HTMLElement>('.mg-body') ?? viewportRef.current?.parentElement;
    const changed = () => {
      if (document.fullscreenElement !== host) setExpanded(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      if (host && document.fullscreenElement === host) void document.exitFullscreen().catch(() => {});
      setExpanded(false);
    };
    document.addEventListener('fullscreenchange', changed);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('fullscreenchange', changed);
      document.removeEventListener('keydown', onKey);
      if (host && document.fullscreenElement === host) void document.exitFullscreen().catch(() => {});
    };
  }, [expanded]);

  const zoomBy = useCallback((factor: number) => {
    const el = viewportRef.current;
    interacted.current = true;
    setAnimateGlide(false);
    const cx = (el?.clientWidth ?? 800) / 2;
    const cy = (el?.clientHeight ?? 540) / 2;
    setTransform((prev) => {
      const nextScale = clampScale(prev.scale * factor);
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: Math.round(cx - (cx - prev.x) * ratio),
        y: Math.round(cy - (cy - prev.y) * ratio),
      };
    });
  }, []);

  /**
   * Only intercept wheel events for Ctrl/Cmd + wheel zoom (including trackpad pinch).
   * Normal wheel scrolling passes through to the page.
   */
  useEffect(() => {
    const el = viewportRef.current;
    if (!el) return undefined;
    const onNativeWheel = (event: WheelEvent) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      interacted.current = true;
      setAnimateGlide(false);
      const rect = el.getBoundingClientRect();
      const pointerX = event.clientX - rect.left;
      const pointerY = event.clientY - rect.top;
      const factor = event.deltaY < 0 ? 1.12 : 0.89;
      setTransform((prev) => {
        const nextScale = clampScale(prev.scale * factor);
        const ratio = nextScale / prev.scale;
        return {
          scale: nextScale,
          x: Math.round(pointerX - (pointerX - prev.x) * ratio),
          y: Math.round(pointerY - (pointerY - prev.y) * ratio),
        };
      });
    };
    el.addEventListener('wheel', onNativeWheel, { passive: false });
    return () => el.removeEventListener('wheel', onNativeWheel);
  }, []);

  const handlePointerDown = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (event.button !== 0) return;
      // 点击星体按钮时由按钮自身处理，不抢占焦点
      if ((event.target as HTMLElement | null)?.closest('button')) return;
      event.currentTarget.setPointerCapture?.(event.pointerId);
      dragRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        originX: transform.x,
        originY: transform.y,
      };
      setAnimateGlide(false);
      setDragging(true);
    },
    [transform.x, transform.y],
  );

  const handlePointerMove = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    interacted.current = true;
    setTransform((prev) => ({
      ...prev,
      x: Math.round(drag.originX + dx),
      y: Math.round(drag.originY + dy),
    }));
  }, []);

  // 当主题按钮在屏幕上已经小于约 10px，改用可点选放大的定位图，避免生成几千个
  // 无法操作的微型按钮。再次放大后恢复逐项键盘导航与详情入口。
  const atlas = transform.scale < 0.25 && !onlyRelated;
  const atlasPoints = useMemo(() => [
    ...layout.themes,
    ...layout.events.filter((event) => !event.themeId),
  ], [layout]);

  const endDrag = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (event.currentTarget.hasPointerCapture?.(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    dragRef.current = null;
    setDragging(false);
    if (atlas && event.type === 'pointerup' &&
        Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < 4) {
      const rect = event.currentTarget.getBoundingClientRect();
      const x = (event.clientX - rect.left - transform.x) / transform.scale;
      const y = (event.clientY - rect.top - transform.y) / transform.scale;
      let distance = Infinity;
      let target = { x, y };
      for (const item of atlasPoints) {
        const d = Math.hypot(x - item.x, y - item.y);
        if (d < distance) {
          distance = d;
          target = item;
        }
      }
      focusPoint(target.x, target.y);
    }
  }, [atlas, atlasPoints, focusPoint, transform]);


  const focus = useMemo(() => {
    const themes = new Set<string>();
    const events = new Set<string>();
    if (selectedThemeId) themes.add(selectedThemeId);
    else if (selectedEventId) events.add(selectedEventId);
    else for (const id of highlightedThemeIds ?? []) themes.add(id);
    // 循环遍历真实边，兼容同一事件归属于多个主题，避免按文本猜测关联。
    for (const edge of layout.links) {
      if (selectedEventId === edge.eventId) themes.add(edge.themeId);
      if (!selectedEventId && themes.has(edge.themeId)) events.add(edge.eventId);
    }
    return { themes, events, active: Boolean(themes.size || events.size) };
  }, [selectedThemeId, selectedEventId, highlightedThemeIds, layout.links]);
  const hasRelations = !!(selectionPoint && focus.themes.size && focus.events.size);
  useEffect(() => {
    if (!hasRelations) setOnlyRelated(false);
  }, [hasRelations]);
  const related = onlyRelated && hasRelations;
  const zoomTier = zoomTierFor(transform.scale);
  // 主题补齐时，选中的节点可能瞬间超出旧视口。保持按钮挂载，键盘焦点才不会丢失。
  const visible = useMemo(
    () => atlas
      ? { themes: [], events: [], unloadedPips: [], links: [] }
      : visibleGraph(layout, transform, viewportSize, related ? focus : undefined, selectionPoint),
    [atlas, layout, transform, viewportSize, related, focus, selectionPoint],
  );

  const eventLabels = useMemo(() => {
    const ids = new Set<string>();
    if (zoomTier === 'overview' && transform.scale < 0.43) return ids;
    // 标签按星等和选中优先级排列，靠近已有标签和星体时留给悬停或键盘焦点展示。
    const labels = visible.themes.map((t) => ({ x: t.x, y: t.y }));
    const nodes = [...visible.events].sort((a, b) => b.magnitude - a.magnitude);
    const dx = 100 / transform.scale;
    const dy = 34 / transform.scale;
    for (const node of nodes) {
      if (focus.active && !focus.events.has(node.event.id)) continue;
      if (zoomTier === 'overview' && ids.size >= 5) break;
      if (zoomTier === 'mid' && !focus.active && nodes.length > 14 && ids.size >= 8) break;
      if (labels.some((label) => Math.abs(label.x - node.x) < dx && Math.abs(label.y - node.y) < dy)) continue;
      if (nodes.some((other) => other !== node && Math.abs(other.x - node.x) < dx / 2 &&
          other.y >= node.y && other.y - node.y < dy)) continue;
      labels.push(node);
      ids.add(node.event.id);
    }
    return ids;
  }, [visible, transform.scale, zoomTier, focus]);

  const frame = (fit: boolean) => {
    interacted.current = true;
    setAnimateGlide(true);
    setOnlyRelated(false);
    frameGraph(fit);
  };

  const handleKey = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const step = event.shiftKey ? 180 : 72;
    const motions: Record<string, [number, number]> = {
      ArrowLeft: [step, 0], ArrowRight: [-step, 0], ArrowUp: [0, step], ArrowDown: [0, -step],
    };
    const motion = motions[event.key];
    if (motion) {
      event.currentTarget.focus({ preventScroll: true });
      interacted.current = true;
      setAnimateGlide(false);
      setTransform((old) => ({ ...old, x: old.x + motion[0], y: old.y + motion[1] }));
    } else if (event.key === 'Home') frame(false);
    else if (event.key === '0') frame(true);
    else if (event.key === '+' || event.key === '=') zoomBy(1.2);
    else if (event.key === '-') zoomBy(1 / 1.2);
    else if (event.key === 'Escape' && !expanded) onClearSelection?.();
    else return;
    event.preventDefault();
  };

  const revealFocused = (event: React.FocusEvent, node: { x: number; y: number }) => {
    if (!event.currentTarget.matches(':focus-visible')) return;
    const x = node.x * transform.scale + transform.x;
    const y = node.y * transform.scale + transform.y;
    if (x < 55 || x > viewportSize.w - 55 || y < 64 || y > viewportSize.h - 76) {
      focusPoint(node.x, node.y, 0);
    }
  };

  const showMinimap = layout.themes.length >= 4 || layout.events.length > 20;
  const minimapPath = useMemo(
    () => atlasPoints.map(({ x, y }) => `M${x} ${y}h.1`).join(''),
    [atlasPoints],
  );
  const hoveredTheme = hovered?.kind === 'theme' ? layout.themeMap[hovered.id] : null;
  const hoveredEvent = hovered?.kind === 'event' ? layout.eventMap[hovered.id] : null;
  const viewX = -transform.x / transform.scale;
  const viewY = -transform.y / transform.scale;
  const viewW = viewportSize.w / transform.scale;
  const viewH = viewportSize.h / transform.scale;
  const plateLabel = plate === 'sky' ? '宣纸底图' : '夜空星盘';

  return (
    <div
      className={`mg-stage mg-sky mg-stage--${plate}${dragging ? ' mg-stage--dragging' : ''}${expanded ? ' mg-stage--expanded' : ''}`}
      data-testid="mg-star-stage"
      data-plate={plate}
      data-zoom-tier={zoomTier}
      data-atlas={atlas || undefined}
    >
      <div
        ref={viewportRef}
        className="mg-viewport"
        role="region"
        aria-label={atlas ? '星图全览，点击任意区域放大' : '记忆星图画布'}
        aria-description="方向键移动，正负号缩放，0 适配全图，Home 聚焦最新，回车打开详情。"
        tabIndex={0}
        onKeyDown={handleKey}
        onPointerDownCapture={event => {
          pointerDownAt.current = event.timeStamp;
          if (event.timeStamp < placedAt.current) {
            event.preventDefault();
            event.stopPropagation();
          }
        }}
        onClickCapture={event => {
          const started = pointerDownAt.current ?? event.timeStamp;
          pointerDownAt.current = null;
          if (event.detail > 0 && started < placedAt.current) {
            event.preventDefault();
            event.stopPropagation();
          }
        }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
      >
        <StarDust stars={layout.ambientStars} />
        <div
          className={`mg-world${animateGlide && !dragging ? ' mg-world--animated' : ''}`}
          style={{
            '--mg-caption-scale': Math.min(3, 1 / transform.scale),
            '--mg-star-scale': Math.min(2.5, Math.max(1, 0.73 / transform.scale)),
            width: layout.width,
            height: layout.height,
            transform: `translate3d(${transform.x}px, ${transform.y}px, 0) scale(${transform.scale})`,
          } as React.CSSProperties}
          data-testid="mg-star-world"
        >
          <svg className="mg-svg" viewBox={`0 0 ${layout.width} ${layout.height}`}
            width={layout.width} height={layout.height} aria-hidden="true">
            {atlas && (
              <path data-testid="mg-atlas-points" d={minimapPath} stroke="var(--mg-theme-glow)"
                strokeLinecap="round" fill="none" strokeWidth={5 / transform.scale} />
            )}
            {visible.links.map((link) => {
              const active = focus.themes.has(link.themeId) && focus.events.has(link.eventId);
              return (
                <line
                  key={`${link.themeId}:${link.eventId}`}
                  x1={link.x1} y1={link.y1} x2={link.x2} y2={link.y2}
                  className={`mg-link${link.unloaded ? ' mg-link--unloaded' : ''}${active ? ' mg-link--active' : focus.active ? ' is-dim' : ''}`}
                  data-theme-id={link.themeId}
                  data-event-id={link.eventId}
                />
              );
            })}
          </svg>
          {visible.themes.map((cluster) => {
            const { theme, totalEventCount } = cluster;
            const selected = theme.id === selectedThemeId;
            const dim = focus.active && !focus.themes.has(theme.id);
            const name = graphThemeCaption(theme);
            return (
              <button
                key={`theme-${theme.id}`}
                type="button"
                className={`mg-theme-node${selected ? ' is-selected' : ''}${dim ? ' is-dim' : ''}`}
                style={{ left: cluster.x, top: cluster.y }}
                data-testid="mg-theme-node"
                data-theme-id={theme.id}
                aria-pressed={selected}
                aria-label={`时期主题：${formatThemePeriod(theme.period_start, theme.period_end)}，${theme.summary}，共 ${totalEventCount} 件事件`}
                onFocus={(ev) => revealFocused(ev, cluster)}
                onClick={() => {
                  setHovered(null);
                  onSelectTheme(theme.id);
                  focusPoint(cluster.x, cluster.y);
                }}
                onMouseEnter={() => setHovered({ kind: 'theme', id: theme.id })}
                onMouseLeave={() => setHovered(null)}
              >
                <span className="mg-theme-node__star" aria-hidden="true"><Glyph path={starPath} /></span>
                <span className="mg-theme-node__terms">{truncateText(name, 11)}</span>
              </button>
            );
          })}
          {visible.unloadedPips.map((pip) => (
            <button
              key={`pip-${pip.themeId}-${pip.eventId}`}
              type="button"
              className={`mg-unloaded-pip${focus.active && !focus.events.has(pip.eventId) ? ' is-dim' : ''}`}
              style={{ left: pip.x, top: pip.y }}
              data-testid="mg-unloaded-pip"
              data-theme-id={pip.themeId}
              data-event-id={pip.eventId}
              aria-label="当前分页未载入的主题事件，点击展开主题详情"
              onFocus={(ev) => revealFocused(ev, pip)}
              onClick={() => {
                setHovered(null);
                const cluster = layout.themeMap[pip.themeId];
                onSelectTheme(pip.themeId);
                if (cluster) focusPoint(cluster.x, cluster.y);
              }}
              onMouseEnter={() => setHovered({ kind: 'unloaded', id: pip.eventId })}
              onMouseLeave={() => setHovered(null)}
            >
              <span className="mg-unloaded-pip__dot" aria-hidden="true" />
            </button>
          ))}
          {visible.events.map((node) => {
            const { event } = node;
            const selected = event.id === selectedEventId;
            const dim = focus.active && !focus.events.has(event.id);
            const kind = themesPending ? '事件' : node.themeId ? '主题事件' : '独立事件';
            return (
              <button
                key={`event-${event.id}`}
                type="button"
                className={`mg-event-star mg-event-star--mag${node.magnitude}${
                  node.themeId || themesPending ? ' mg-event-star--member' : ' mg-event-star--lone'
                }${node.fromThemeDetail ? ' mg-event-star--hydrated' : ''}${
                  selected ? ' is-selected' : dim ? ' is-dim' : ''
                }${eventLabels.has(event.id) ? ' has-caption' : ''}`}
                style={{ left: node.x, top: node.y }}
                data-testid="mg-event-node"
                data-event-id={event.id}
                data-clustered={themesPending ? undefined : String(Boolean(node.themeId))}
                aria-pressed={selected}
                aria-label={`${kind}：${event.summary}，${formatGraphDateRange(event.occurred_start, event.occurred_end)}，${event.source_count} 条来源`}
                onFocus={(ev) => revealFocused(ev, node)}
                onClick={() => {
                  setHovered(null);
                  onSelectEvent(event.id, node.themeId);
                  focusPoint(node.x, node.y, 0.95);
                }}
                onMouseEnter={() => setHovered({ kind: 'event', id: event.id })}
                onMouseLeave={() => setHovered(null)}
              >
                <span className="mg-event-star__core" aria-hidden="true" />
                <span className="mg-event-star__label">{truncateText(event.summary, 9)}</span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="mg-sky-tools">
        <span className="mg-sky-title"><Glyph path={starPath} /> 记忆星图</span>
        <button type="button" disabled={!hasRelations} aria-pressed={related} data-testid="mg-only-related"
          aria-label="只看关联" title={hasRelations ? '只看关联' : '先选择有连线的事件或主题'}
          onClick={() => {
            setOnlyRelated(!related);
            if (!related && selectionPoint) focusPoint(selectionPoint.x, selectionPoint.y, 0);
          }}>
          <Glyph path={targetPath} /><span>只看关联</span>
        </button>
        <button type="button" title={plateLabel} aria-label={plateLabel} aria-pressed={plate === 'paper'}
          onClick={() => onPlateChange(plate === 'sky' ? 'paper' : 'sky')}>
          <Glyph path="M12 21a9 9 0 1 0 0-18 9 9 0 1 0 0 18M12 3v18m3-17v16m3-14v12" />
        </button>
        <button type="button" title={expanded ? '退出全屏' : '全屏'} aria-label={expanded ? '退出全屏' : '全屏'}
          aria-pressed={expanded} data-testid="mg-expand-canvas" onClick={toggleExpanded}>
          <Glyph path={expanded
            ? 'M3 8h5V3m8 0v5h5m0 8h-5v5M8 21v-5H3'
            : 'M3 8V3h5m8 0h5v5m0 8v5h-5M8 21H3v-5'} />
        </button>
      </div>
      {hovered && !dragging ? (
        <div className="mg-tooltip" role="status" aria-live="polite">
          {hoveredTheme ? (
            <>
              <div className="mg-tooltip__kicker">
                {formatThemePeriod(hoveredTheme.theme.period_start, hoveredTheme.theme.period_end)}
              </div>
              <p className="mg-tooltip__title">{hoveredTheme.theme.summary}</p>
              <div className="mg-tooltip__meta">
                <span>{hoveredTheme.totalEventCount} 件事件</span>
                <span>{graphVisibilityLabel(hoveredTheme.theme.source_visibility)}</span>
                {hoveredTheme.unloadedEventIds.length > 0 &&
                  <span>展开其余 {hoveredTheme.unloadedEventIds.length} 件</span>}
              </div>
            </>
          ) : hoveredEvent ? (
            <>
              <div className="mg-tooltip__kicker">
                {formatGraphDateRange(hoveredEvent.event.occurred_start, hoveredEvent.event.occurred_end)}
              </div>
              <p className="mg-tooltip__title">{hoveredEvent.event.summary}</p>
              <div className="mg-tooltip__meta">
                <span>{hoveredEvent.event.source_count} 条来源</span>
                <span>{graphVisibilityLabel(hoveredEvent.event.source_visibility)}</span>
                {hoveredEvent.fromThemeDetail ? <span>主题详情补载</span> : null}
              </div>
            </>
          ) : hovered.kind === 'unloaded' ? '点击展开该主题的其他事件' : null}
        </div>
      ) : null}

      {showMinimap && !related && !atlas ? (
        <div className="mg-minimap" data-testid="mg-minimap" aria-label="星图小地图">
          <svg className="mg-minimap__svg" viewBox={`0 0 ${layout.width} ${layout.height}`}
            preserveAspectRatio="none" onClick={(event) => {
              const rect = event.currentTarget.getBoundingClientRect();
              if (!rect.width || !rect.height) return;
              focusPoint(
                (event.clientX - rect.left) / rect.width * layout.width,
                (event.clientY - rect.top) / rect.height * layout.height,
                READABLE_SCALE,
              );
            }}>
            <path d={minimapPath} fill="none" stroke="currentColor" strokeLinecap="round"
              vectorEffect="non-scaling-stroke" strokeWidth={layout.themes.length > 100 ? 1 : 2.6} />
            {selectionPoint && <path d={`M${selectionPoint.x} ${selectionPoint.y}h.1`}
              stroke="var(--mg-theme-glow)" vectorEffect="non-scaling-stroke" strokeLinecap="round" strokeWidth="5" />}
            <rect x={viewX} y={viewY} width={viewW} height={viewH} vectorEffect="non-scaling-stroke"
              className="mg-minimap__viewport" />
          </svg>
        </div>
      ) : null}

      <div className="mg-stage-footer">
        {atlas ? (
          <span className="mg-atlas-hint">点击星点放大</span>
        ) : <div className="mg-legend" aria-label="星图图例">
          {!themesPending && layout.themes.length > 0 && (
            <span><i className="mg-legend__swatch mg-legend__swatch--theme" />主题</span>
          )}
          {(themesPending || layout.links.some((link) => !link.unloaded)) && (
            <span><i className="mg-legend__swatch mg-legend__swatch--member" />{themesPending ? '事件' : '主题事件'}</span>
          )}
          {!themesPending && layout.events.some((node) => !node.themeId) && (
            <span><i className="mg-legend__swatch mg-legend__swatch--lone" />独立事件</span>
          )}
          {visible.unloadedPips.length > 0 && (
            <span><i className="mg-legend__swatch mg-legend__swatch--unloaded" />待展开</span>
          )}
        </div>}
        <div className="mg-controls" role="group" aria-label="画布控制">
          <button type="button" className="mg-controls__btn" aria-label="缩小星图" onClick={() => zoomBy(1 / 1.2)}>
            <Glyph path="M4 12h16" />
          </button>
          <span className="mg-controls__zoom" aria-live="polite">{Math.max(1, Math.round(transform.scale * 100))}%</span>
          <button type="button" className="mg-controls__btn" aria-label="放大星图" onClick={() => zoomBy(1.2)}>
            <Glyph path="M4 12h16M12 4v16" />
          </button>
          <button type="button" className="mg-controls__btn" title="适配全图" aria-label="适配全图"
            data-testid="mg-fit-view" onClick={() => frame(true)}>
            <Glyph path="M3 3l6 6M3 8V3h5m13 0-6 6m1-6h5v5m0 13-6-6m6 1v5h-5M3 21l6-6m-1 6H3v-5" />
          </button>
          <button type="button" className="mg-controls__btn" title="聚焦最新" aria-label="聚焦最新"
            data-testid="mg-focus-latest" onClick={() => frame(false)}>
            <Glyph path="M3 4v6h6M3 10a9 9 0 1 1 1.4 7.1" />
          </button>
        </div>
      </div>
    </div>
  );
}
