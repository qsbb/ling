/**
 * 交互式记忆星图画布（SVG 星轨与星线 + 可访问 HTML 星体节点）。
 *
 * 视觉与交互设计：
 * - 支持「夜空星盘 (sky)」与「宣纸舆图 (paper)」两套观星底板。
 * - 支持鼠标/触屏拖拽平移、滚轮居中缩放、一键适配全图，并保持所有星体节点
 *   均可键盘 Tab / Enter 访问。
 * - 只绘制后端提供的 `theme -> event_ids` 星座连线；独立事件置于星盘赤道
 *   下方的「独立事件星带」，绝不伪造归属关系。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  formatGraphDateRange,
  formatThemePeriod,
  graphVisibilityLabel,
  type GraphStarEventNode,
  type GraphThemeCluster,
  type MemoryGraphLayout,
} from '../memoryGraph';

export type StarMapPlate = 'sky' | 'paper';

export interface MemoryGraphCanvasProps {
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
}

interface ViewportTransform {
  x: number;
  y: number;
  scale: number;
}

type HoveredItem =
  | { kind: 'theme'; cluster: GraphThemeCluster }
  | { kind: 'event'; node: GraphStarEventNode }
  | { kind: 'unloaded'; themeId: string; eventId: string; x: number; y: number };

const MIN_SCALE = 0.28;
const MAX_SCALE = 2.15;

/** 首屏可读缩放下限：低于此比例时不再全览，而是聚焦最新星域。 */
const READABLE_SCALE = 0.8;
/** 全览缩放到这个比例以下即视为「无法阅读」，首屏改用聚焦镜头。 */
const OVERVIEW_UNREADABLE_BELOW = 0.68;

/** 缩放分级：缩远全览态隐藏事件标签，只保留主题主星与星云轮廓。 */
export type ZoomTier = 'overview' | 'mid' | 'detail';

export function zoomTierFor(scale: number): ZoomTier {
  if (scale < 0.55) return 'overview';
  if (scale < 0.95) return 'mid';
  return 'detail';
}

function clampScale(value: number): number {
  return Math.max(MIN_SCALE, Math.min(MAX_SCALE, value));
}

function truncateText(text: string, maxChars: number): string {
  const clean = text.replace(/\s+/g, ' ').trim();
  if (clean.length <= maxChars) return clean;
  return `${clean.slice(0, maxChars)}…`;
}

export function MemoryGraphCanvas({
  layout,
  plate,
  onPlateChange,
  selectedThemeId,
  selectedEventId,
  onSelectTheme,
  onSelectEvent,
  focusRequest = null,
  highlightedThemeIds = null,
}: MemoryGraphCanvasProps): React.ReactElement {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [transform, setTransform] = useState<ViewportTransform>({ x: 0, y: 0, scale: 1 });
  const [viewportSize, setViewportSize] = useState<{ w: number; h: number }>({ w: 960, h: 560 });
  const [dragging, setDragging] = useState(false);
  const [animateGlide, setAnimateGlide] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [hovered, setHovered] = useState<HoveredItem | null>(null);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
    moved: boolean;
  } | null>(null);

  /** 全览所需的适配比例：不裁剪、不放大超过 1.05。 */
  const fitScaleFor = useCallback(
    (el: HTMLElement): number => {
      const vw = el.clientWidth;
      const vh = el.clientHeight;
      if (vw <= 0 || vh <= 0) return 1;
      return clampScale(Math.min((vw - 32) / layout.width, (vh - 32) / layout.height, 1.05));
    },
    [layout.height, layout.width],
  );

  /** 用户主动点击「适配全图」：整幅星图居中铺满，允许缩到不可读的全览态。 */
  const fitToView = useCallback(() => {
    const el = viewportRef.current;
    if (!el) {
      setTransform({ x: 0, y: 0, scale: 1 });
      return;
    }
    const vw = el.clientWidth;
    const vh = el.clientHeight;
    if (vw <= 0 || vh <= 0) return;
    setViewportSize({ w: vw, h: vh });
    setAnimateGlide(true);
    const fitScale = fitScaleFor(el);
    const x = Math.round((vw - layout.width * fitScale) / 2);
    const y = Math.round((vh - layout.height * fitScale) / 2);
    setTransform({ x, y, scale: Number(fitScale.toFixed(3)) });
  }, [fitScaleFor, layout.height, layout.width]);

  /**
   * 首屏/切换筛选后的镜头：整图放不下可读比例时，不展示缩成像素点的全览，
   * 而是用可读缩放对准「最新时期主题」；否则按全览居中。
   */
  const focusDefaultView = useCallback(() => {
    const el = viewportRef.current;
    if (!el) {
      setTransform({ x: 0, y: 0, scale: 1 });
      return;
    }
    const vw = el.clientWidth;
    const vh = el.clientHeight;
    if (vw <= 0 || vh <= 0) return;
    setViewportSize({ w: vw, h: vh });
    setAnimateGlide(true);
    const fitScale = fitScaleFor(el);
    if (fitScale >= OVERVIEW_UNREADABLE_BELOW) {
      const x = Math.round((vw - layout.width * fitScale) / 2);
      const y = Math.round((vh - layout.height * fitScale) / 2);
      setTransform({ x, y, scale: Number(fitScale.toFixed(3)) });
      return;
    }

    // 最新星域：优先取时期最晚的主题，退回到画布上最靠右的星团
    let anchor: { x: number; y: number } | null = null;
    let anchorTs = Number.NEGATIVE_INFINITY;
    for (const cluster of layout.themes) {
      const ts = Date.parse(cluster.theme.period_start ?? '');
      const key = Number.isNaN(ts) ? Number.NEGATIVE_INFINITY : ts;
      if (anchor === null || key > anchorTs) {
        anchor = { x: cluster.x, y: cluster.y };
        anchorTs = key;
      }
    }
    if (anchor === null) {
      const scale = clampScale(READABLE_SCALE);
      setTransform({ x: Math.round((vw - layout.width * scale) / 2), y: Math.round(vh * 0.5 - layout.height * 0.18 * scale), scale });
      return;
    }
    const scale = clampScale(READABLE_SCALE);
    setTransform({
      x: Math.round(vw * 0.5 - anchor.x * scale),
      y: Math.round(vh * 0.42 - anchor.y * scale),
      scale: Number(scale.toFixed(3)),
    });
  }, [fitScaleFor, layout.height, layout.themes, layout.width]);

  const focusPoint = useCallback((cx: number, cy: number, minScale = 0.92) => {
    const el = viewportRef.current;
    if (!el) return;
    const vw = el.clientWidth;
    const vh = el.clientHeight;
    if (vw <= 0 || vh <= 0) return;
    setViewportSize({ w: vw, h: vh });
    setAnimateGlide(true);
    setTransform((prev) => {
      const nextScale = clampScale(Math.max(prev.scale, minScale));
      return {
        scale: nextScale,
        x: Math.round(vw * 0.5 - cx * nextScale),
        y: Math.round(vh * 0.5 - cy * nextScale),
      };
    });
  }, []);

  const layoutDatasetKey = useMemo(
    () =>
      [
        layout.width,
        layout.height,
        layout.themes.map((c) => c.theme.id).join(','),
        layout.events
          .filter((e) => !e.fromThemeDetail)
          .map((e) => e.event.id)
          .join(','),
      ].join('|'),
    [layout.events, layout.height, layout.themes, layout.width],
  );
  const lastFocusedDatasetRef = useRef<string | null>(null);

  useEffect(() => {
    if (lastFocusedDatasetRef.current === layoutDatasetKey) return;
    lastFocusedDatasetRef.current = layoutDatasetKey;
    focusDefaultView();
  }, [focusDefaultView, layoutDatasetKey]);

  /** 外部定位请求（时期索引条/主题速查）：把镜头平滑移到目标星域。 */
  const lastFocusNonce = useRef<number | null>(null);
  useEffect(() => {
    if (!focusRequest) return;
    if (lastFocusNonce.current === focusRequest.nonce) return;
    lastFocusNonce.current = focusRequest.nonce;
    focusPoint(focusRequest.x, focusRequest.y, focusRequest.minScale ?? READABLE_SCALE);
  }, [focusPoint, focusRequest]);

  const selectionPointRef = useRef<{ x: number; y: number } | null>(null);
  useEffect(() => {
    if (selectedEventId && layout.eventMap[selectedEventId]) {
      const node = layout.eventMap[selectedEventId]!;
      selectionPointRef.current = { x: node.x, y: node.y };
    } else if (selectedThemeId && layout.themeMap[selectedThemeId]) {
      const cluster = layout.themeMap[selectedThemeId]!;
      selectionPointRef.current = { x: cluster.x, y: cluster.y };
    } else {
      selectionPointRef.current = null;
    }
  }, [layout.eventMap, layout.themeMap, selectedEventId, selectedThemeId]);

  /** 侧栏开合或窗口尺寸变化时重新取景：有选中星体就保持居中，否则回到可读首屏镜头。 */
  useEffect(() => {
    const el = viewportRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    let lastW = el.clientWidth;
    let lastH = el.clientHeight;
    const ro = new ResizeObserver(() => {
      if (Math.abs(el.clientWidth - lastW) > 8 || Math.abs(el.clientHeight - lastH) > 8) {
        lastW = el.clientWidth;
        lastH = el.clientHeight;
        const target = selectionPointRef.current;
        if (target) {
          focusPoint(target.x, target.y, 0.86);
        } else {
          focusDefaultView();
        }
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [focusDefaultView, focusPoint]);

  const zoomBy = useCallback((factor: number) => {
    const el = viewportRef.current;
    const cx = (el?.clientWidth ?? 800) / 2;
    const cy = (el?.clientHeight ?? 540) / 2;
    setTransform((prev) => {
      const nextScale = clampScale(Number((prev.scale * factor).toFixed(3)));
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
      setAnimateGlide(false);
      const rect = el.getBoundingClientRect();
      const pointerX = event.clientX - rect.left;
      const pointerY = event.clientY - rect.top;
      const factor = event.deltaY < 0 ? 1.12 : 0.89;
      setTransform((prev) => {
        const nextScale = clampScale(Number((prev.scale * factor).toFixed(3)));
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
      event.currentTarget.setPointerCapture(event.pointerId);
      dragRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        originX: transform.x,
        originY: transform.y,
        moved: false,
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
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) drag.moved = true;
    setTransform((prev) => ({
      ...prev,
      x: Math.round(drag.originX + dx),
      y: Math.round(drag.originY + dy),
    }));
  }, []);

  const endDrag = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    dragRef.current = null;
    setDragging(false);
  }, []);

  /** 聚焦逻辑：选中某个主题/事件或输入主题速查词时，高亮目标星座，轻柔淡出无关星域。 */
  const activeFocus = useMemo(() => {
    if (selectedThemeId) {
      const cluster = layout.themeMap[selectedThemeId];
      const memberIds = new Set(cluster?.theme.event_ids ?? []);
      return {
        themeIds: new Set([selectedThemeId]),
        themeId: selectedThemeId,
        eventIds: memberIds,
        hasFocus: true,
      };
    }
    if (selectedEventId) {
      const node = layout.eventMap[selectedEventId];
      return {
        themeIds: node?.themeId ? new Set([node.themeId]) : new Set<string>(),
        themeId: node?.themeId ?? null,
        eventIds: new Set([selectedEventId]),
        hasFocus: true,
      };
    }
    if (highlightedThemeIds && highlightedThemeIds.size > 0) {
      const memberIds = new Set<string>();
      for (const tid of highlightedThemeIds) {
        const cluster = layout.themeMap[tid];
        if (cluster) {
          for (const eid of cluster.theme.event_ids) memberIds.add(eid);
        }
      }
      return {
        themeIds: highlightedThemeIds,
        themeId: null,
        eventIds: memberIds,
        hasFocus: true,
      };
    }
    return {
      themeIds: new Set<string>(),
      themeId: null,
      eventIds: new Set<string>(),
      hasFocus: false,
    };
  }, [highlightedThemeIds, layout.eventMap, layout.themeMap, selectedEventId, selectedThemeId]);

  const zoomPct = Math.round(transform.scale * 100);
  const zoomTier = zoomTierFor(transform.scale);
  const showMinimap = layout.themes.length >= 4;

  /** 小地图点击瞬移：把小地图上的比例坐标换算成画布世界坐标并平滑飞镜。 */
  const handleMinimapClick = useCallback(
    (event: React.MouseEvent<SVGSVGElement>) => {
      const rect = event.currentTarget.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const ratioX = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      const ratioY = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
      focusPoint(ratioX * layout.width, ratioY * layout.height, Math.max(transform.scale, READABLE_SCALE));
    },
    [focusPoint, layout.height, layout.width, transform.scale],
  );

  // 当前视口在画布世界坐标下的可见矩形（用于绘制小地图取景框）
  const safeScale = Math.max(0.05, transform.scale);
  const viewWorldX = Math.max(0, -transform.x / safeScale);
  const viewWorldY = Math.max(0, -transform.y / safeScale);
  const viewWorldW = Math.min(layout.width, viewportSize.w / safeScale);
  const viewWorldH = Math.min(layout.height, viewportSize.h / safeScale);

  return (
    <div
      className={`mg-stage mg-stage--${plate}${dragging ? ' mg-stage--dragging' : ''}${expanded ? ' mg-stage--expanded' : ''}`}
      data-testid="mg-star-stage"
      data-plate={plate}
      data-zoom-tier={zoomTier}
    >
      <div
        ref={viewportRef}
        className="mg-viewport"
        role="region"
        aria-label="记忆星图画布"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
      >
        <div
          className={`mg-world${animateGlide && !dragging ? ' mg-world--animated' : ''}`}
          style={{
            width: `${layout.width}px`,
            height: `${layout.height}px`,
            transform: `translate3d(${transform.x}px, ${transform.y}px, 0) scale(${transform.scale})`,
          }}
          data-testid="mg-star-world"
        >
          {/* SVG 星盘底层：背景星尘、时间经线、主题星云晕环、星座连线 */}
          <svg
            className="mg-svg"
            viewBox={`0 0 ${layout.width} ${layout.height}`}
            width={layout.width}
            height={layout.height}
            aria-hidden="true"
          >
            <defs>
              <radialGradient id="mg-theme-halo" cx="50%" cy="50%" r="50%">
                <stop offset="0%" stopColor="var(--mg-theme-glow)" stopOpacity="0.28" />
                <stop offset="55%" stopColor="var(--mg-theme-glow)" stopOpacity="0.09" />
                <stop offset="100%" stopColor="var(--mg-theme-glow)" stopOpacity="0" />
              </radialGradient>
              <radialGradient id="mg-theme-halo-active" cx="50%" cy="50%" r="50%">
                <stop offset="0%" stopColor="var(--mg-theme-glow)" stopOpacity="0.44" />
                <stop offset="60%" stopColor="var(--mg-theme-glow)" stopOpacity="0.16" />
                <stop offset="100%" stopColor="var(--mg-theme-glow)" stopOpacity="0" />
              </radialGradient>
            </defs>

            {/* 环境微星尘 */}
            <g className="mg-ambient">
              {layout.ambientStars.map((star, idx) => (
                <circle
                  key={idx}
                  cx={star.x}
                  cy={star.y}
                  r={star.r}
                  className="mg-ambient__dot"
                  style={{
                    opacity: star.opacity,
                    animationDelay: `${star.twinkleDelay}s`,
                  }}
                />
              ))}
            </g>

            {/* 时间经线 */}
            <g className="mg-meridians">
              {layout.meridians.map((meridian) => (
                <g key={meridian.x}>
                  <line
                    x1={meridian.x}
                    y1={36}
                    x2={meridian.x}
                    y2={layout.height - 20}
                    className="mg-meridian__line"
                  />
                  <text x={meridian.x} y={24} textAnchor="middle" className="mg-meridian__label">
                    {meridian.label}
                  </text>
                </g>
              ))}
            </g>

            {/* 主题星域与独立事件星带分隔赤道 */}
            {layout.equatorY !== null ? (
              <g className="mg-equator">
                <line
                  x1={36}
                  y1={layout.equatorY}
                  x2={layout.width - 36}
                  y2={layout.equatorY}
                  className="mg-equator__line"
                />
                <text x={52} y={layout.equatorY + 18} className="mg-equator__label">
                  独立事件星带
                </text>
              </g>
            ) : null}

            {/* 主题星云光环与轨道圈 */}
            {layout.themes.map((cluster) => {
              const isSelected = selectedThemeId === cluster.theme.id;
              const isHighlighted = activeFocus.themeIds.has(cluster.theme.id);
              const isDim = activeFocus.hasFocus && !isHighlighted;
              return (
                <g
                  key={`halo-${cluster.theme.id}`}
                  className={`mg-cluster-bg${isDim ? ' is-dim' : ''}${isSelected ? ' is-selected' : ''}`}
                >
                  <circle
                    cx={cluster.x}
                    cy={cluster.y}
                    r={cluster.haloRadius}
                    fill={isSelected ? 'url(#mg-theme-halo-active)' : 'url(#mg-theme-halo)'}
                  />
                  <circle
                    cx={cluster.x}
                    cy={cluster.y}
                    r={cluster.orbitRadius}
                    className="mg-cluster-bg__orbit"
                  />
                </g>
              );
            })}

            {/* 后端给出的主题 ↔ 事件连线 */}
            <g className="mg-links">
              {layout.links.map((link) => {
                const isActive =
                  selectedThemeId === link.themeId ||
                  (selectedEventId !== null && link.eventId === selectedEventId);
                const isDim = activeFocus.hasFocus && !isActive;
                return (
                  <line
                    key={`${link.themeId}:${link.eventId}`}
                    x1={link.x1}
                    y1={link.y1}
                    x2={link.x2}
                    y2={link.y2}
                    className={`mg-link${link.unloaded ? ' mg-link--unloaded' : ''}${
                      isActive ? ' mg-link--active' : ''
                    }${isDim ? ' is-dim' : ''}`}
                    data-theme-id={link.themeId}
                    data-event-id={link.eventId}
                  />
                );
              })}
            </g>
          </svg>

          {/* HTML 交互节点层：主题主星 */}
          {layout.themes.map((cluster) => {
            const isSelected = selectedThemeId === cluster.theme.id;
            const isRelated = activeFocus.themeIds.has(cluster.theme.id);
            const isDim = activeFocus.hasFocus && !isRelated;
            const periodLabel = formatThemePeriod(
              cluster.theme.period_start,
              cluster.theme.period_end,
            );
            const termsPreview = cluster.theme.topic_terms.slice(0, 3);
            const unloadedCount = cluster.unloadedEventIds.length;

            return (
              <button
                key={cluster.theme.id}
                type="button"
                className={`mg-theme-node${isSelected ? ' is-selected' : ''}${
                  isDim ? ' is-dim' : ''
                }${cluster.hydrated ? ' is-hydrated' : ''}`}
                style={{ left: `${cluster.x}px`, top: `${cluster.y}px` }}
                data-testid="mg-theme-node"
                data-theme-id={cluster.theme.id}
                aria-pressed={isSelected}
                aria-label={`时期主题：${periodLabel}，${cluster.theme.summary}，共 ${cluster.totalEventCount} 件事件${
                  unloadedCount > 0 ? `，其中 ${unloadedCount} 件待展开加载` : ''
                }${cluster.unloadedSampled ? `，轨道上抽样显示 ${cluster.unloadedPipCount} 个待展开星点` : ''}`}
                onClick={() => {
                  onSelectTheme(cluster.theme.id);
                  focusPoint(cluster.x, cluster.y, 0.88);
                }}
                onMouseEnter={() => setHovered({ kind: 'theme', cluster })}
                onMouseLeave={() => setHovered((cur) => (cur?.kind === 'theme' && cur.cluster.theme.id === cluster.theme.id ? null : cur))}
              >
                <span className="mg-theme-node__star" aria-hidden="true" />
                <span className="mg-theme-node__period">{periodLabel}</span>
                <span className="mg-theme-node__terms">
                  {termsPreview.length > 0
                    ? termsPreview.join(' · ')
                    : truncateText(cluster.theme.summary, 16)}
                </span>
                <span className="mg-theme-node__count">
                  {cluster.totalEventCount} 件事
                  {unloadedCount > 0 ? ` · +${unloadedCount} 展开` : ''}
                </span>
                {cluster.unloadedSampled ? (
                  <span className="mg-theme-node__sampled" aria-hidden="true">
                    轨道抽样 {cluster.unloadedPipCount}
                  </span>
                ) : null}
              </button>
            );
          })}

          {/* HTML 交互节点层：未在当前分页载入的主题事件虚星点（超过上限时抽样） */}
          {layout.unloadedPips.map((pip) => {
            const isActive = activeFocus.themeIds.has(pip.themeId);
            const isDim = activeFocus.hasFocus && !isActive;
            return (
              <button
                key={`pip-${pip.themeId}-${pip.eventId}`}
                type="button"
                className={`mg-unloaded-pip${isDim ? ' is-dim' : ''}`}
                style={{ left: `${pip.x}px`, top: `${pip.y}px` }}
                data-testid="mg-unloaded-pip"
                data-theme-id={pip.themeId}
                data-event-id={pip.eventId}
                aria-label="当前分页未载入的主题事件，点击展开主题详情"
                onClick={() => {
                  const cluster = layout.themeMap[pip.themeId];
                  onSelectTheme(pip.themeId);
                  if (cluster) focusPoint(cluster.x, cluster.y, 0.9);
                }}
                onMouseEnter={() =>
                  setHovered({
                    kind: 'unloaded',
                    themeId: pip.themeId,
                    eventId: pip.eventId,
                    x: pip.x,
                    y: pip.y,
                  })
                }
                onMouseLeave={() =>
                  setHovered((cur) =>
                    cur?.kind === 'unloaded' && cur.eventId === pip.eventId ? null : cur,
                  )
                }
              >
                <span className="mg-unloaded-pip__dot" aria-hidden="true" />
              </button>
            );
          })}

          {/* HTML 交互节点层：事件星体（主题成员星 + 独立事件孤星） */}
          {layout.events.map((node) => {
            const isSelected = selectedEventId === node.event.id;
            const isInFocusedTheme =
              node.themeId !== null && activeFocus.themeIds.has(node.themeId);
            const isDim =
              activeFocus.hasFocus && !isSelected && !isInFocusedTheme && !activeFocus.eventIds.has(node.event.id);
            const isLone = node.themeId === null;

            return (
              <button
                key={node.event.id}
                type="button"
                className={`mg-event-star mg-event-star--mag${node.magnitude}${
                  isLone ? ' mg-event-star--lone' : ' mg-event-star--member'
                }${node.fromThemeDetail ? ' mg-event-star--hydrated' : ''}${
                  isSelected ? ' is-selected' : ''
                }${isDim ? ' is-dim' : ''}`}
                style={{ left: `${node.x}px`, top: `${node.y}px` }}
                data-testid="mg-event-node"
                data-event-id={node.event.id}
                data-clustered={isLone ? 'false' : 'true'}
                aria-pressed={isSelected}
                aria-label={`${isLone ? '独立事件' : '主题事件'}：${node.event.summary}，${formatGraphDateRange(
                  node.event.occurred_start,
                  node.event.occurred_end,
                )}，${node.event.source_count} 条来源`}
                onClick={() => {
                  onSelectEvent(node.event.id, node.themeId);
                  focusPoint(node.x, node.y, 0.95);
                }}
                onMouseEnter={() => setHovered({ kind: 'event', node })}
                onMouseLeave={() =>
                  setHovered((cur) =>
                    cur?.kind === 'event' && cur.node.event.id === node.event.id ? null : cur,
                  )
                }
              >
                <span className="mg-event-star__core" aria-hidden="true" />
                <span className="mg-event-star__label">
                  {truncateText(node.event.summary, isLone ? 18 : 13)}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      {/* 悬浮只读摘要提示卡（锚定于星台而非滚动视口内，防止随内部聚焦偏移） */}
      {hovered ? (
        <div className="mg-tooltip" role="status" aria-live="polite">
          {hovered.kind === 'theme' ? (
            <>
              <div className="mg-tooltip__kicker">
                时期主题 · {formatThemePeriod(hovered.cluster.theme.period_start, hovered.cluster.theme.period_end)}
              </div>
              <p className="mg-tooltip__title">{hovered.cluster.theme.summary}</p>
              <div className="mg-tooltip__meta">
                <span>共 {hovered.cluster.totalEventCount} 件事件</span>
                <span>{graphVisibilityLabel(hovered.cluster.theme.source_visibility)}</span>
                {hovered.cluster.unloadedEventIds.length > 0 ? (
                  <span>点击展开读取其余 {hovered.cluster.unloadedEventIds.length} 件</span>
                ) : null}
              </div>
            </>
          ) : hovered.kind === 'event' ? (
            <>
              <div className="mg-tooltip__kicker">
                {hovered.node.themeId ? '主题内事件' : '独立事件'} ·{' '}
                {formatGraphDateRange(
                  hovered.node.event.occurred_start,
                  hovered.node.event.occurred_end,
                )}
              </div>
              <p className="mg-tooltip__title">{hovered.node.event.summary}</p>
              <div className="mg-tooltip__meta">
                <span>{hovered.node.event.source_count} 条来源</span>
                <span>{graphVisibilityLabel(hovered.node.event.source_visibility)}</span>
                {hovered.node.fromThemeDetail ? <span>主题详情补载</span> : null}
              </div>
            </>
          ) : (
            <>
              <div className="mg-tooltip__kicker">未载入的主题成员</div>
              <p className="mg-tooltip__title">该事件不在当前分页，点击展开主题详情查看</p>
            </>
          )}
        </div>
      ) : null}

      {/* 右上角星域雷达小地图：多主题大画布下实时指示当前视口，点击任意位置飞镜直达 */}
      {showMinimap ? (
        <div className="mg-minimap" data-testid="mg-minimap" aria-label="星域雷达小地图">
          <svg
            className="mg-minimap__svg"
            viewBox={`0 0 ${layout.width} ${layout.height}`}
            preserveAspectRatio="xMidYMid meet"
            onClick={handleMinimapClick}
          >
            {layout.themes.map((cluster) => {
              const isSel = selectedThemeId === cluster.theme.id;
              const isHit = activeFocus.themeIds.has(cluster.theme.id);
              return (
                <circle
                  key={cluster.theme.id}
                  cx={cluster.x}
                  cy={cluster.y}
                  r={isSel || isHit ? Math.max(46, layout.width * 0.014) : Math.max(30, layout.width * 0.009)}
                  className={`mg-minimap__dot${isSel || isHit ? ' is-active' : ''}`}
                />
              );
            })}
            <rect
              x={viewWorldX}
              y={viewWorldY}
              width={Math.max(40, viewWorldW)}
              height={Math.max(40, viewWorldH)}
              className="mg-minimap__viewport"
            />
          </svg>
        </div>
      ) : null}

      {/* 底部浮层栏：自适应防重叠排布图例与视角控制 */}
      <div className="mg-stage-footer">
        <div className="mg-legend" aria-label="星图图例">
          <span>
            <i className="mg-legend__swatch mg-legend__swatch--theme" aria-hidden="true" />
            时期主题
          </span>
          <span>
            <i className="mg-legend__swatch mg-legend__swatch--member" aria-hidden="true" />
            主题事件
          </span>
          <span>
            <i className="mg-legend__swatch mg-legend__swatch--lone" aria-hidden="true" />
            独立事件
          </span>
          {layout.unloadedPips.length > 0 ? (
            <span>
              <i className="mg-legend__swatch mg-legend__swatch--unloaded" aria-hidden="true" />
              待展开事件
            </span>
          ) : null}
        </div>

        <div className="mg-controls" role="group" aria-label="画布控制">
          <button
            type="button"
            className="mg-controls__btn"
            aria-label="放大星图"
            onClick={() => zoomBy(1.2)}
          >
            +
          </button>
          <span className="mg-controls__zoom" aria-live="polite">
            {zoomPct}%
          </span>
          <button
            type="button"
            className="mg-controls__btn"
            aria-label="缩小星图"
            onClick={() => zoomBy(0.84)}
          >
            −
          </button>
          <button
            type="button"
            className="mg-controls__btn mg-controls__btn--text"
            data-testid="mg-fit-view"
            onClick={fitToView}
          >
            适配全图
          </button>
          <button
            type="button"
            className="mg-controls__btn mg-controls__btn--text"
            data-testid="mg-focus-latest"
            onClick={focusDefaultView}
          >
            聚焦最新
          </button>
          <button
            type="button"
            className="mg-controls__btn mg-controls__btn--text"
            data-testid="mg-expand-canvas"
            aria-pressed={expanded}
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded ? '还原高度' : '展开画布'}
          </button>
          <button
            type="button"
            className="mg-controls__btn mg-controls__btn--text"
            aria-pressed={plate === 'paper'}
            onClick={() => onPlateChange(plate === 'sky' ? 'paper' : 'sky')}
          >
            {plate === 'sky' ? '宣纸底图' : '夜空星盘'}
          </button>
        </div>
      </div>
    </div>
  );
}
