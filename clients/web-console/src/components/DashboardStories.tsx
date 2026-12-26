import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api } from '../api';
import type { DormApp } from '../dorm/Dorm';
import { formatDayTimeInZone } from '../life/timelineModel';
import { isRoutineSleep } from '../life/restModel';
import { navigate } from '../route';
import { ORIGIN_LABELS } from '../shared/labels';
import type { CreativeDraftRecord, DashboardPayload, TodayOutlineOut } from '../types';

const marks = {
  reading: 'M12 6Q8 3 2 4v15q5-1 10 2q5-3 10-2V4q-6-1-10 2v15',
  gardening: 'M3 21Q6 14 15 9M7 16C2 8 12 5 20 3C20 15 14 20 7 16Z',
  clock: 'M21 12a9 9 0 1 1-18 0a9 9 0 1 1 18 0ZM12 7v5l4 2',
  creative_sketch: 'M4 20l1-5L17 3a2.5 2.5 0 0 1 4 4L9 19l-5 1ZM14 6l4 4',
  photo_share: 'M3 4h18v16H3zM4 17l6-6 4 4 2-2 5 5M16 8h.1',
};
function Mark({ kind }: { kind: string }) {
  const name = Object.hasOwn(marks, kind) ? kind as keyof typeof marks : 'clock';
  return (
    <span className={'day-glyph ' + name}>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
        strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d={marks[name]} />
      </svg>
    </span>
  );
}

function StoryDialog({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog ref={ref} className="day-dialog" aria-label={title}
      onCancel={close} onClick={e => { if (e.target === ref.current) close(); }}>
      <article>
        <header>
          <h2>{title}</h2>
          <button className="dw-close" onClick={close} aria-label="关闭预览">×</button>
        </header>
        {children}
      </article>
    </dialog>
  );
}

// Only mounted for the owner, after the room is collapsed. A matching
// activity id establishes a connection. A caption or timestamp does not.
export function DraftSpotlight({ data, select }: {
  data: DashboardPayload;
  select: (id: DormApp) => void;
}) {
  const [draft, setDraft] = useState<CreativeDraftRecord | null>(null);
  const [retry, setRetry] = useState(0);
  const [failed, setFailed] = useState(false);
  const [view, setView] = useState<string | null>(null);
  const [broken, setBroken] = useState<string | null>(null);
  const activity = data.sections.activity;
  const activityId = activity?.status === 'ok' ? activity.data?.activity_id : null;
  useEffect(() => {
    const request = new AbortController();
    api.listCreativeDrafts(request.signal).then(({ drafts }) => {
      if (request.signal.aborted) return;
      const visible = drafts.filter(d => d.state === 'draft' && d.draft_id);
      const related = typeof activityId === 'string' && activityId !== '' && visible.find(d => d.origin?.activity_id === activityId);
      setDraft(related || visible[0] || null);
      setFailed(false);
    }).catch(() => {
      if (!request.signal.aborted) {
        setDraft(null);
        setFailed(true);
      }
    });
    return () => request.abort();
  }, [activityId, data.generated_at, retry]);

  if (failed) return (
    <div className="dash-card__unavailable" role="status">暂时无法读取创作草稿
      <button className="dash-card__retry" onClick={() => setRetry(n => n + 1)}>重试</button>
    </div>
  );
  if (!draft) return null;
  const photo = draft.kind === 'photo_share';
  const title = draft.caption || (photo ? '模拟拍照' : '随手创作');
  const meta = [photo ? '照片草稿' : '创作草稿', formatDayTimeInZone(draft.created_at, data.timezone)]
    .filter(Boolean).join(' · ');
  const outline = data.sections.today_outline;
  const today = outline?.status === 'ok' ? outline.data as Partial<TodayOutlineOut> : null;
  const slot = draft.origin?.segment_id && today?.items?.find(item => item.segment_id === draft.origin?.segment_id);
  const image = draft.image_url && broken !== draft.image_url ? draft.image_url : null;
  function go(id: DormApp) {
    setView(null);
    select(id);
  }
  return (
    <>
      <button className="day-cover" onClick={() => setView(draft.draft_id)} aria-label={'查看草稿 ' + title}>
        {image ? <img src={image} referrerPolicy="no-referrer" alt="" onError={() => setBroken(image)} /> : <Mark kind={draft.kind} />}
        <span className="work-copy"><strong>{title}</strong><span>{meta}</span></span>
        <span aria-hidden="true">›</span>
      </button>
      {view === draft.draft_id && (
        <StoryDialog title={title} close={() => setView(null)}>
          {image && <img src={image} referrerPolicy="no-referrer" alt={title} />}
          <p>{meta}</p>
          <div className="day-actions">
            <button className="button" onClick={() => go(photo ? 'cam' : 'art')}>{photo ? '查看相机' : '查看画架'}</button>
            {slot && <button className="button" onClick={() => go('calendar')}>关联日程 · {isRoutineSleep(slot) ? '休息时段' : slot.title}</button>}
            <button className="button" onClick={() => navigate('/world?tab=diary&draft=' + encodeURIComponent(draft.draft_id))}>打开草稿</button>
          </div>
        </StoryDialog>
      )}
    </>
  );
}

export function RecentStories({ items, timezone }: { items: Record<string, unknown>[]; timezone: string }) {
  const [selected, select] = useState<string | null>(null);
  return (
    <div className="day-rows">
      {items.map(item => {
        const key = String(item.experience_id);
        const meta = formatDayTimeInZone(String(item.occurred_at), timezone) + ' · ' +
          (ORIGIN_LABELS[String(item.origin)] ?? String(item.origin ?? '未知来源'));
        return (
          <div key={key}>
            <button className="day-row" onClick={() => select(key)}>
              <Mark kind={String(item.kind)} />
              <span className="day-record"><span>{String(item.summary ?? '')}</span><small>{meta}</small></span>
              <span aria-hidden="true">›</span>
            </button>
            {key === selected && (
              <StoryDialog title="生活记录" close={() => select(null)}>
                <p>{String(item.summary ?? '')}</p>
                <small>{meta}</small>
              </StoryDialog>
            )}
          </div>
        );
      })}
    </div>
  );
}
