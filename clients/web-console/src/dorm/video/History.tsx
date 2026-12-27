import { useState } from 'react';
import { videoApi, type HistoryRow, type Platform } from './api';
import { ErrorNote, evidenceLabel, goVideo, usePages } from './shared';
import { ReviewDialog } from './Review';

const sources = { owner: '你添加的', autonomous: '她自己发现', popular: '公开热门' };
const dayName = (at: string) => new Date(at).toLocaleDateString('zh-CN', {
  year: 'numeric', month: 'long', day: 'numeric',
});
const moment = (at: string) => new Date(at).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit'});

function byDay(items: HistoryRow[]) {
  const days = new Map<string, Map<string, HistoryRow[]>>();
  for (const item of items) {
    const key = dayName(item.at);
    const works = days.get(key) ?? new Map<string, HistoryRow[]>();
    if (!days.has(key)) days.set(key, works);
    const rows = works.get(item.item_id);
    if (rows) rows.push(item);
    else works.set(item.item_id, [item]);
  }
  return days;
}

export function History({ platform, term, revision }: {platform: Platform; term: string; revision: string}) {
  const [kind, setKind] = useState('');
  const [source, setSource] = useState('');
  const [day, setDay] = useState('');
  const [review, setReview] = useState<string>();
  const filters = { q: term, kind, source, day };
  const { data, busy, error, more, reload } = usePages(JSON.stringify([platform, filters]), revision,
    (before, signal) => videoApi.history(platform, filters, before, signal));
  return <div className="vid-stack">
    <div className="vid-history-fields">
      <select className="field__input" aria-label="记录类型" value={kind} onChange={e => setKind(e.target.value)}>
        <option value="">全部类型</option>
        <option value="frames">采样画面</option>
        {platform === 'bilibili' ? <><option value="subtitles">字幕</option><option value="intro">作品简介</option></> :
          <option value="album">图集</option>}
      </select>
      {platform === 'bilibili' && <select className="field__input" aria-label="作品来源" value={source}
        onChange={e => setSource(e.target.value)}>
        <option value="">全部来源</option>
        {Object.entries(sources).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>}
      <input type="date" aria-label="观看日期" className="field__input" value={day} max="9998-12-31"
        onChange={e => setDay(e.target.value)} />
      {(day || kind || source) && <button className="button button--ghost" onClick={() => {
        setDay(''); setSource(''); setKind('');
      }}>重置筛选</button>}
    </div>
    <small>按这台设备的本地日期分组，只列出她实际确认的材料。</small>
    <ErrorNote error={error} retry={reload} />
    {data && Array.from(byDay(data.items), ([date, works]) => <section key={date} className="vid-stack">
      <h3>{date}</h3>
      {Array.from(works, ([id, rows]) => {
        const work = rows[0]!;
        return <details className="vid-history" key={id} onToggle={event => {
          const panel = event.currentTarget;
          if (panel.open) panel.querySelector('article')?.scrollIntoView({ block: 'nearest' });
        }}>
          <summary>
            <span>
              <strong>{work.title}</strong>
              <small>{[work.author, work.page && 'P' + work.page + ' ' + (work.part_title || ''),
                sources[work.source], work.hidden && '不再推荐'].filter(Boolean).join(' · ')}</small>
            </span>
            <small>{moment(work.at)} · {rows.length} 批</small>
          </summary>
          {rows.map(row => <article className="vid-line" key={row.id}>
            <small>{moment(row.at)} · {evidenceLabel(row.evidence)}</small>
            <p className="vid-note">{row.evidence.note}</p>
            <div className="vid-actions">
              <button className="button button--small" onClick={() => goVideo('library', id, row.activity_id)}>查看这次活动</button>
              {row.can_review && !row.hidden && <button className="button button--small"
                onClick={() => setReview(row.id)}>聊聊这段</button>}
            </div>
          </article>)}
        </details>;
      })}
    </section>)}
    {data && !data.items.length && !busy && <div className="vid-empty">
      <h2>{term || day || kind || source ? '没有匹配的记录' : '还没有确认过的材料'}</h2>
      <p>你的预览和只打开过的列表不会记在这里。</p>
    </div>}
    {busy && <p role="status">正在读取记录…</p>}
    {data?.next && <div><button className="button" disabled={busy} onClick={more}>更早的记录</button></div>}
    {review && <ReviewDialog platform={platform} id={review} close={() => setReview(undefined)} />}
  </div>;
}
