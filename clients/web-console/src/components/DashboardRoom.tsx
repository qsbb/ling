import {
  lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode,
} from 'react';
import type { DormApp, DormMemory } from '../dorm/Dorm';
import { useDesk, wallDate, wallTime } from '../dorm/manuscripts';
import { usePanelPress } from '../dorm/usePanelPress';
import { navigate } from '../route';
import { useNarrowLayout } from '../shell';
import { useRoomScroll } from './useRoomScroll';
import { DraftSpotlight } from './DashboardStories';
import type { DashboardPayload } from '../types';
import '../dorm/dorm.css';
import '../dashboard.css';
import '../dashboard-room.css';

const Studio = lazy(() => import('../dorm/Studio').then(m => ({ default: m.Studio })));
const Preview = lazy(() => import('../dorm/Dorm').then(m => ({ default: m.DormPreview })));

function Arrow({ up = false }: { up?: boolean }) {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={up ? 'M5 15l7-7 7 7' : 'M5 8l7 7 7-7'} />
    </svg>
  );
}

function ObjectSheet({ children, close }: { children: ReactNode; close: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const press = usePanelPress();
  useLayoutEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog className="dw-sheet" ref={ref} aria-label="物件详情" {...press}
      onCancel={close} onClick={e => { if (e.target === ref.current) close(); }}>
      {children}
    </dialog>
  );
}

interface RoomProps {
  owner: boolean;
  memory?: DormMemory;
  data: DashboardPayload;
  now: ReactNode;
  schedule: (calendar: () => void) => ReactNode;
  recent: ReactNode;
  children: ReactNode;
}

export function DashboardRoom({ owner, memory, data, now, schedule, recent, children }: RoomProps) {
  const local = useRef<DormMemory>({ camera: { current: null } });
  const state = memory ?? local.current;
  const pair = useRef<HTMLDivElement>(null);
  const [choice, setSelected] = useState<DormApp | null>(null);
  const selected = !owner && choice === 'desk' ? null : choice;
  const desk = useDesk(owner, selected === 'desk', data.generated_at);
  const clock = desk.snapshot.status === 'ready' && desk.snapshot.shelf.clock;
  const [opened, setOpened] = useState(!!state.compact);
  const narrow = useNarrowLayout();
  const dismiss = useCallback(() => setSelected(null), []);
  const move = useRoomScroll(pair, state, narrow, dismiss, setOpened);
  const press = usePanelPress();
  const select = useCallback((key: DormApp) => {
    state.room = key;
    setSelected(key);
    if (!narrow) move.current(true);
  }, [state, narrow, move]);
  const open = useCallback((key: DormApp) => {
    state.room = key;
    navigate('/dashboard?view=room&app=' + key);
  }, [state]);
  useEffect(() => {
    if (!selected || narrow) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !document.querySelector('dialog[open], .nav-drawer')) dismiss();
    };
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, [selected, narrow, dismiss]);

  const detail = selected && (
    <Suspense fallback={<p role="status">正在打开…</p>}>
      <Preview key={selected} id={selected} owner={owner} desk={desk} select={select} open={open} dismiss={dismiss} />
    </Suspense>
  );
  return (
    <>
      <div className="dw-pair" ref={pair}>
        <div className="dw-seat">
          <section className="dorm dw-scene" aria-label="我的小屋">
            <div className="dw-head">
              <h2>我的小屋</h2>
              {clock && (
                <time dateTime={clock} title={wallTime(clock)}>
                  她的时间 · <span>{wallDate(clock)} </span>{clock.slice(11, 16)}
                </time>
              )}
              <button type="button" className="dw-open" title="进入完整宿舍" aria-label="进入完整宿舍"
                onClick={() => navigate('/dashboard?view=room')}>
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
                  <path d="M14 4h6v6m0-6-7 7M10 20H4v-6m0 6 7-7" />
                </svg>
              </button>
            </div>
            <Suspense fallback={<p role="status">正在打开小屋…</p>}>
              <Studio embedded owner={owner} desk={desk} camera={state.camera} selected={selected ?? ''} select={select} open={open} />
            </Suspense>
            <button className="dw-reveal" type="button" onClick={e => move.current(true, !e.detail)}>
              查看今天<Arrow />
            </button>
            <button className="dw-expand" type="button" aria-label="放大小屋" title="放大小屋并返回顶部"
              onClick={e => move.current(false, !e.detail)}>
              <Arrow up />放大小屋
            </button>
          </section>
        </div>
        <div className="dw-side" {...press}>
          <section className="day-now" aria-label="她现在怎样" inert={!!selected && !narrow}>
            {now}
            {opened && owner && <DraftSpotlight data={data} select={select} />}
          </section>
          {!narrow && detail}
        </div>
      </div>
      <div className="dash-board__main dw-under">
        {schedule(() => select('calendar'))}
        {recent}
      </div>
      <div className="dw-meta">{children}</div>
      {narrow && detail && <ObjectSheet close={dismiss}>{detail}</ObjectSheet>}
    </>
  );
}
