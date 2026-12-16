import { useEffect, useRef, type RefObject } from 'react';
import { mountScene, type Camera, type ObjectKey, type Scene } from './scene';

export function Studio({ selected, camera, select, open, owner }: {
  owner: boolean;
  selected: string;
  camera: RefObject<Camera | null>;
  select: (key: ObjectKey) => void;
  open: (key: ObjectKey, x: number, y: number) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const scene = useRef<Scene | null>(null);
  useEffect(() => {
    const mounted = mountScene(root.current!, { camera, select, open, owner });
    scene.current = mounted;
    return () => { mounted.dispose(); scene.current = null; };
  }, [camera, select, open, owner]);
  useEffect(() => scene.current?.selection(selected), [selected, owner]);
  return (
    <div ref={root} className="studio" aria-label="宿舍视角">
      <div className="room-info">
        <span>单人宿舍</span>
        <span className="mouse-tips"><span>左键旋转 · 右键平移 · 滚轮缩放 ·</span>双击打开</span>
      </div>
      <div className="room" role="group" aria-label="可旋转宿舍">
        <div className="ground"></div>
        <canvas width="1" height="1" role="img" aria-label="单击物件查看详情，双击打开页面。左键拖动旋转，右键或中键拖动平移，滚轮在指针处缩放。触屏可双指缩放和平移。"></canvas>
        <svg className="wires" viewBox="0 0 900 700" aria-hidden="true"></svg>
        <div className="locations" role="group" aria-label="物件入口"></div>
      </div>
      <div className="cameras" role="group" aria-label="调整宿舍视角">
        <div className="pad"><button className="label-control" aria-label="显示物件标记" aria-pressed="false">⌖</button></div>
        <div className="pad">
          <button data-action="left" aria-label="逆时针旋转 45 度">↶</button>
          <output className="rotation" aria-label="旋转角度" aria-live="off">88°</output>
          <button data-action="right" aria-label="顺时针旋转 45 度">↷</button>
        </div>
        <div className="pad">
          <button data-action="out" aria-label="缩小视图">−</button>
          <output className="measure" aria-label="缩放比例" aria-live="off">94%</output>
          <button data-action="in" aria-label="放大视图">＋</button>
        </div>
        <div className="pad"><button className="reset" data-action="reset" aria-label="视角复位">⊡<span>复位</span></button></div>
      </div>
    </div>
  );
}
