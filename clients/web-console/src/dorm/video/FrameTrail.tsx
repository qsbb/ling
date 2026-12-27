import { useState } from 'react';
import type { Detail } from './api';
import { dateLabel, Original, precise, stamp } from './shared';
import { BiliPlayer } from './BiliPlayer';

export function FrameTrail({ entry, add }: {entry: Detail; add?: (url: string) => void}) {
  const { item, history } = entry;
  const { duration_sec: duration, url } = item.details;
  const points = item.progress.frames?.seen_ms ?? [];
  const [chosen, select] = useState<number>();
  if (item.details.kind !== 'bilibili' || !points.length || !url) return null;
  const selected = chosen != null && points.includes(chosen) ? chosen : item.latest?.evidence.seen_ms?.at(-1) ?? points.at(-1)!;
  const record = history.find(row => row.evidence.kind === 'frames' && row.evidence.seen_ms?.includes(selected));
  const start = Math.floor(selected / 1000);
  const target = new URL(url);
  target.searchParams.set('t', String(start));
  return <details className="vid-tools vid-trail">
    <summary>核对画面位置 · {points.length} 个采样点</summary>
    <div className="vid-stack">
      <p>每个点只代表一张确认过的画面。点之间没有连续播放记录。</p>
      {duration != null && duration > 0 && <div aria-hidden="true">
        <div className="vid-axis">
          {points.map(t => <i key={t} data-on={t === selected}
            style={{ left: Math.min(100, 100 * t / (duration * 1000)) + '%' }} />)}
        </div>
        <div className="vid-between"><small>00:00</small><small>{stamp(duration)}</small></div>
      </div>}
      <div className="vid-actions" role="group" aria-label="已确认的采样点">
        {points.map(t => <button className="button button--small" key={t} aria-pressed={t === selected}
          onClick={() => select(t)}>{precise(t / 1000)}</button>)}
      </div>
      <div aria-live="polite">
        <strong>{precise(selected / 1000)}</strong>
        {record ? <>
          <p>{dateLabel(record.at)} · 这一批的观察</p>
          <p>{record.evidence.note}</p>
        </> : <p>这张画面已确认。可在更早的记录里查看当时的观察。</p>}
      </div>
      <div className="vid-actions">
        <BiliPlayer item={item} at={selected / 1000} />
        <Original url={target.href} label={'去原站 ' + stamp(start) + ' ↗'} />
        {add && <button className="button button--small" onClick={() => add(target.href)}>从 {stamp(start)} 推荐</button>}
      </div>
    </div>
  </details>;
}
