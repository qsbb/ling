import { useEffect, useRef, type RefObject } from 'react';
import { mountScene, type Camera, type ObjectKey, type Scene } from './scene';
import { wallTime, type Desk } from './manuscripts';

export function Studio({ embedded = false, selected, camera, select, open, owner, desk }: {
  embedded?: boolean;
  owner: boolean;
  desk: Desk;
  selected: string;
  camera: RefObject<Camera | null>;
  select: (key: ObjectKey) => void;
  open: (key: ObjectKey, x: number, y: number) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const scene = useRef<Scene | null>(null);
  const papers = owner && desk.snapshot.status === 'ready' ? desk.snapshot.shelf : null;
  useEffect(() => {
    if (typeof ResizeObserver === 'undefined') return;
    const mounted = mountScene(root.current!, { camera, select, open, owner, embedded });
    scene.current = mounted;
    return () => { mounted.dispose(); scene.current = null; };
  }, [camera, select, open, owner, embedded]);
  useEffect(() => scene.current?.selection(selected), [selected, owner, camera, select, open, embedded]);
  useEffect(() => {
    scene.current?.update(papers && {
      day: Number(papers.clock.slice(8, 10)),
      minute: Number(papers.clock.slice(11, 13)) * 60 + Number(papers.clock.slice(14, 16)),
      sheets: papers.pages.length,
      sealed: papers.pages.some(item => item.sealed),
    });
  }, [papers, camera, select, open, owner, embedded]);
  return (
    <div ref={root} className="studio" aria-label="宿舍视角">
      {!embedded && <div className="room-info">
        {papers
          ? <time dateTime={papers.clock}>她的时间 · {wallTime(papers.clock)}</time>
          : <span>单人宿舍</span>}
        <span className="mouse-tips"><span>左键旋转 · 右键平移 · 滚轮缩放 ·</span>双击打开</span>
      </div>}
      <div className="room" role="group" aria-label="可旋转宿舍">
        <div className="ground"></div>
        <canvas width="1" height="1" role="img" aria-label={embedded
          ? "单击物件查看详情，拖动旋转视角。用加减按钮缩放，向下滚动查看今天。"
          : "单击物件查看详情，双击打开页面。左键拖动旋转，右键或中键拖动平移，滚轮在指针处缩放。触屏可双指缩放和平移。"} />
        <svg className="wires" viewBox="0 0 900 700" aria-hidden="true"></svg>
        <div className="locations" role="group" aria-label="物件入口"></div>
      </div>
      <div className="cameras" role="group" aria-label="调整宿舍视角">
        <div className="pad">
          <button className="label-control" aria-label="显示物件标记" aria-pressed="false">{embedded ? <CameraIcon item="pin" /> : '⌖'}</button>
        </div>
        <div className="pad">
          <button data-action="left" aria-label="逆时针旋转 45 度">{embedded ? <CameraIcon item="left" /> : '↶'}</button>
          <output className="rotation" aria-label="旋转角度" aria-live="off">88°</output>
          <button data-action="right" aria-label="顺时针旋转 45 度">{embedded ? <CameraIcon item="right" /> : '↷'}</button>
        </div>
        <div className="pad">
          <button data-action="out" aria-label="缩小视图">{embedded ? <CameraIcon item="out" /> : '−'}</button>
          <output className="measure" aria-label="缩放比例" aria-live="off">94%</output>
          <button data-action="in" aria-label="放大视图">{embedded ? <CameraIcon item="plus" /> : '＋'}</button>
        </div>
        <div className="pad">
          <button className="reset" data-action="reset" aria-label="视角复位">{embedded ? <CameraIcon item="reset" /> : <>⊡<span>复位</span></>}</button>
        </div>
      </div>
    </div>
  );
}

const icons = {
  pin: 'M12 21s7-6.7 7-12a7 7 0 1 0-14 0c0 5.3 7 12 7 12ZM14.5 9a2.5 2.5 0 1 1-5 0a2.5 2.5 0 0 1 5 0',
  left: 'M4 5v6h6 M4 11a8.1 8.1 0 1 1 2.4 7',
  right: 'M20 5v6h-6 M20 11a8.1 8.1 0 1 0-2.4 7',
  out: 'M5 12h14',
  plus: 'M5 12h14M12 5v14',
  reset: 'M20 12a8 8 0 1 1-16 0 8 8 0 1 1 16 0M12 1v5M12 18v5M1 12h5M18 12h5M14 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
};

function CameraIcon({ item }: { item: keyof typeof icons }) {
  return (
    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
      strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={icons[item]} />
    </svg>
  );
}
