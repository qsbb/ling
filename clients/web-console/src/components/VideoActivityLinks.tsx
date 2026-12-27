import { useLayoutEffect, useRef } from 'react';
import type { VideoActivityLink } from '../types';
import { navigate } from '../route';
import './video-activity.css';

type Props = {
  area: 'records' | 'timeline';
  item: {activity_id: string; video_items?: VideoActivityLink[]};
};

export function VideoActivityLinks({ area, item }: Props) {
  const target = useRef<HTMLDivElement>(null);
  const videos = item.video_items ?? [];
  useLayoutEffect(() => {
    const group = target.current;
    if (!group) return;
    const state = { ...window.history.state };
    if (state.videoArea !== area || state.videoActivity !== item.activity_id) return;
    const button = Array.from(group.querySelectorAll('button')).find(it => it.dataset.item === state.videoWork);
    const parent = group.closest<HTMLDetailsElement>('details.life-full-schedule');
    if (parent) parent.open = true;
    delete state.videoArea;
    delete state.videoActivity;
    delete state.videoWork;
    window.history.replaceState(state, '');
    const focus = button || group;
    focus.focus({ preventScroll: true });
    focus.scrollIntoView({ block: 'nearest' });
  }, [area, item.activity_id, videos.length]);
  if (!videos.length) return null;
  function open(entry: VideoActivityLink) {
    const q = new URLSearchParams({
      view: 'apps', app: entry.platform, tab: 'library', item: entry.item_id, activity: item.activity_id,
    });
    window.history.replaceState({
      ...window.history.state, videoArea: area, videoActivity: item.activity_id, videoWork: entry.item_id,
    }, '');
    navigate('/dashboard?' + q, { state: { videoFromWorld: '1' } });
  }
  return <div className="life-video-links" ref={target} tabIndex={-1} aria-label="本次浏览记录">
    {videos.map(entry => <button type="button" key={entry.item_id} data-item={entry.item_id}
      className="button button--small" onClick={() => open(entry)}>
      <span>{entry.title}{entry.page ? ' · P' + entry.page : ''}</span>
      <span>查看 {entry.batches} 批</span>
    </button>)}
  </div>;
}
