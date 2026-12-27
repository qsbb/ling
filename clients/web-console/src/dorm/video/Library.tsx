import { useEffect, useRef, useState } from 'react';
import { failure, videoApi, type Discovery, type Evidence, type Item, type Materials, type Mutation, type Overview } from './api';
import { Dialog, ErrorNote, ItemButton, Original, Progress, dateLabel, earlierOnly, evidenceLabel, filters, metadata, stamp, states, usePages } from './shared';
import { LocalViewer } from './Discover';
import { DouyinPlayer } from './DouyinPlayer';
import { BiliPlayer } from './BiliPlayer';
import { History } from './History';
import { FrameTrail } from './FrameTrail';
import { navigate } from '../../route';
import { ReviewDialog } from './Review';

export function Library({ data, open, revision }: {data: Overview; open: (id: string) => void; revision: string}) {
  const [view, setView] = useState('all');
  const [filter, setFilter] = useState('');
  const [input, setInput] = useState('');
  const history = view === 'history';
  const { data: page, error, busy, reload, more } = usePages(history ? '' : JSON.stringify([data.platform, view, filter]),
    revision, (before, signal) => videoApi.list(data.platform, view, filter, before, signal));

  return <div className="vid-stack">
    <form role="search" className="vid-actions" onSubmit={event => { event.preventDefault(); setFilter(input.trim()); }}>
      <select className="field__input vid-filter" aria-label="筛选片库" value={view} onChange={e => setView(e.target.value)}>
        {Object.entries(filters).map(([key, title]) => <option value={key} key={key}>{title}</option>)}
      </select>
      <input className="field__input vid-grow" placeholder="标题、作者或编号" aria-label="片库关键词"
        value={input} type="search" maxLength={120} onChange={e => {
          setInput(e.target.value);
          if (!e.target.value) setFilter('');
        }} />
      <button className="button">查找</button>
    </form>
    {history ? <History platform={data.platform} term={filter} revision={revision} /> : <>
    <ErrorNote error={error} retry={reload} />
    {page && <div>
      {page.items.map(item => <ItemButton key={item.id} item={item} open={open} />)}
      {!page.items.length && !busy && <div className="vid-empty">
        <h2>{filter ? '没有匹配的作品' : view === 'all' ? '片库还是空的' : '这里还没有记录'}</h2>
        <p>{filter ? '试试缩短关键词，或换个筛选范围。' :
          '保存的作品、递给她的建议和她看过的内容都可以在片库找到。'}</p>
      </div>}
    </div>}
    {busy && <p role="status">正在读取片库…</p>}
    {page?.next && <div><button className="button" disabled={busy} onClick={more}>载入更多</button></div>}
    </>}
  </div>;
}

function SourceInfo({ item, add }: {item: Item; add: (url: string) => void}) {
  const url = item.details.url!, cid = item.details.cid;
  const [material, setMaterial] = useState<Materials>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const task = useRef<AbortController | null>(null);
  useEffect(() => () => task.current?.abort(), []);
  const inspect = async () => {
    const token = task.current = new AbortController();
    setError('');
    setBusy(true);
    try {
      const value = await videoApi.materials(url, cid, token.signal);
      if (!token.signal.aborted) setMaterial(value);
    } catch (e) { if (!token.signal.aborted) setError(failure(e)); }
    finally { if (!token.signal.aborted) setBusy(false); }
  };
  return <div className="vid-stack">
    <ErrorNote error={error} />
    {material ? <>
      <h3>原站资料</h3>
      <p>以下内容来自 B 站，不计入她的记录。</p>
      <details className="vid-tools"><summary>作品简介</summary><p>{material.intro || '暂无简介'}</p></details>
      <details className="vid-tools"><summary>字幕节选 · {material.subtitles.length} 句</summary>
        {material.subtitles.map((cue, i) => <div className="vid-line" key={i}>
          <p>{cue.text}</p>
          <div className="vid-actions">
            <BiliPlayer item={item} at={cue.start_sec} />
            <button className="button button--small" onClick={() => {
              const link = new URL(url);
              link.searchParams.set('t', String(Math.floor(cue.start_sec)));
              add(link.href);
            }}>从 {stamp(cue.start_sec)} 推荐</button>
          </div>
        </div>)}
        {!material.subtitles.length && <p>{material.missing?.includes('subtitles_login_required') ?
          '公开来源没有返回字幕，可能需要在原站登录查看。' : '本次未取得可读字幕。'}</p>}
      </details>
      <details className="vid-tools"><summary>热门评论 · {material.comments.length} 条</summary>
        {material.comments.map((line, i) => <p key={i}>{line}</p>)}
        {!material.comments.length && <p>本次未取得热门评论。</p>}
      </details>
      <details className="vid-tools"><summary>弹幕摘要</summary><p>{material.danmaku || '本次未取得弹幕。'}</p></details>
    </> : <div><button className="button button--small" disabled={busy} onClick={inspect}>
      {busy ? '正在读取原站资料…' : '查看字幕、评论和弹幕'}
    </button></div>}
  </div>;
}

function SampleButton({ item, evidence }: { item: Item; evidence: Evidence }) {
  const [preview, setPreview] = useState(false);
  if (item.platform !== 'douyin' || !item.details.samples) return null;
  const pages = evidence.kind === 'album' && evidence.page ? [evidence.page] :
    (evidence.seen_ms ?? []).map(ms => (item.local_points_ms?.indexOf(ms) ?? -1) + 1);
  if (!pages.length || pages.some(p => p < 1 || p > item.details.samples!)) return null;
  return <>
    <button className="button button--small" onClick={() => setPreview(true)}>核对画面</button>
    {preview && <Dialog label="这次看过的画面" close={() => setPreview(false)}>
      <div className="vid-stack">
        <LocalViewer item={item} pages={pages} />
        <small>{evidenceLabel(evidence)}</small>
        <p>{evidence.note}</p>
      </div>
    </Dialog>}
  </>;
}

type DetailProps = {
  activity: string | null;
  data: Overview; id: string; revision: string; add: (url: string) => void; busy: boolean;
  invite: (id: string, replay?: boolean, start?: number) => void; changed: () => void; back: () => void;
  search: (request: Discovery) => void;
};

export function WorkDetail({ data, id, activity, revision, invite, busy: locked, changed, back, search, add }: DetailProps) {
  const { data: entry, busy, error, more, reload } = usePages(JSON.stringify([id, activity]), revision, (before, signal) =>
    videoApi.detail(data.platform, id, before, signal, activity));
  const allRecords = () => {
    const target = new URL(window.location.href);
    target.searchParams.delete('activity');
    navigate(target.pathname + target.search, { replace: true, state: window.history.state });
  };
  const [writing, setWriting] = useState(false);
  const [actionError, setActionError] = useState('');
  const [confirm, setConfirm] = useState<number>();
  const [review, setReview] = useState<string>();
  if (!entry) return error ? <ErrorNote error={error} retry={reload} /> : <p role="status">正在读取作品…</p>;
  const item = entry.item, d = item.details;
  const canRead = data.platform === 'bilibili' ? data.capabilities.read : data.capabilities.can_analyze_uploads;
  const canInvite = !data.session && !data.other_platform && !item.hidden && d.kind !== 'link' && canRead;
  const disabled = busy || writing || locked;
  const pending = item.suggestions.filter(s => s.state === 'pending');
  const canStart = item.can_continue !== false || !!pending.length;
  const points = d.saved_starts ?? [];
  const edit = async (action: Mutation, pick?: string, position?: number) => {
    if (disabled) return;
    setWriting(true);
    setActionError('');
    try {
      await videoApi.change(item, action, pick, position);
      if (action === 'remove') back();
      changed();
    } catch (e) {
      setActionError(failure(e));
      reload();
    } finally { setWriting(false); setConfirm(undefined); }
  };
  return <div className="vid-grid vid-work" data-activity={Boolean(activity)}>
    <div className="vid-stack">
      <div>
        <h2>{item.title}</h2>
        <p>{metadata(item)}</p>
        {!!d.tags?.length && <p>{d.tags.join(' · ')}</p>}
      </div>
      {item.last_seen_at && !activity && <Progress item={item} />}
      {!activity && <FrameTrail entry={entry} add={canRead && !item.hidden ? add : undefined} />}
      {d.samples && !activity && <LocalViewer key={id} item={item} />}
      <div className="vid-actions">
        {canInvite && canStart && <button className="button button--primary" disabled={disabled} onClick={() => invite(id)}>
          {pending.length || !item.last_seen_at ? '请她现在看' : earlierOnly(item) ? '邀她补看' : '邀她继续'}
        </button>}
        {canInvite && item.last_seen_at && <button className={canStart ? 'button' : 'button button--primary'}
          disabled={disabled} onClick={() => invite(id, true)}>邀她重看</button>}
        {d.kind === 'bilibili' && canRead && !item.hidden && d.url && <button className="button"
          onClick={() => add(d.url!)}>另选分集或起点</button>}
        {d.kind === 'bilibili' && <BiliPlayer item={item} />}
        <Original url={d.url} />
      </div>
      {d.kind === 'bilibili' && !item.hidden && <small>预览会加载 B 站播放器，可能产生站内记录。</small>}
      {d.kind === 'link' && <DouyinPlayer item={item} />}
      {d.intro && <p>{d.intro}</p>}
      {data.capabilities.search && d.bvid && <div className="vid-actions">
        <button className="button button--small" onClick={() => search({ source: 'related', bvid: d.bvid, page: 1 })}>找相关作品</button>
        {item.author && <button className="button button--small" onClick={() => search({ source: 'search', query: item.author, page: 1 })}>搜作者名</button>}
      </div>}
      {d.kind === 'bilibili' && d.url && data.capabilities.read &&
        <SourceInfo key={d.url + d.cid} item={item} add={add} />}
      <ErrorNote error={actionError} />
      <section className="vid-stack vid-section">
        <h3>本地片库</h3>
        {points.map(start => <div key={start} className="vid-between">
          <strong>稍后看 · {stamp(start)}</strong>
          <div className="vid-actions">
            {canInvite && (points.length > 1 || pending.length > 0) && !pending.some(s => s.start_sec === start) &&
              <button className="button button--small" disabled={disabled}
              onClick={() => invite(id, false, start)}>从这里邀请</button>}
            {points.length > 1 && <button className="button button--small" disabled={disabled}
              onClick={() => edit('unsave', undefined, start)}>移除起点</button>}
          </div>
        </div>)}
        <div className="vid-actions">
          <button className="button button--small" disabled={disabled} onClick={() => edit(item.saved ? 'unsave' : 'save')}>
            {points.length > 1 ? '全部移出稍后看' : item.saved ? '移出稍后看' : '放入稍后看'}
          </button>
          <button className="button button--small" disabled={disabled} onClick={() => edit(item.favorite ? 'unfavorite' : 'favorite')}>
            {item.favorite ? '取消收藏' : '本地收藏'}
          </button>
          {d.kind !== 'link' && <button className="button button--small" disabled={disabled}
            onClick={() => edit(item.hidden ? 'unhide' : 'hide')}>{item.hidden ? '恢复推荐' : '不再推荐'}</button>}
          <button className="button button--small button--ghost" disabled={disabled} onClick={() => setConfirm(item.revision)}>移除记录</button>
        </div>
      </section>
    </div>
    <aside className="vid-stack">
      {!activity && item.suggestions.length > 0 && <section className="vid-stack">
        <h3>你递给她的建议</h3>
        {item.suggestions.map(s => <div key={s.id} className="vid-line">
          <div className="vid-between">
            <strong>{states[s.state]}{s.start_sec ? ' · 从 ' + stamp(s.start_sec) + ' 开始' : ''}</strong>
            {s.state === 'pending' && <div className="vid-actions">
              {d.kind === 'bilibili' && (pending.length > 1 || points.length > 0) && canInvite && <button className="button button--small"
                disabled={disabled} onClick={() => invite(id, false, s.start_sec)}>从这里邀请</button>}
              <button className="button button--small" disabled={disabled} onClick={() => edit('withdraw', s.id)}>撤回建议</button>
            </div>}
          </div>
          {s.message && <p>{s.message}</p>}
        </div>)}
        {item.hidden && !!pending.length && <p>已停止推荐，恢复后才会重新进入待选。</p>}
      </section>}
      {d.kind !== 'link' && <section className="vid-stack">
        {activity ? <div className="vid-between">
          <h3>这次活动中看过的部分</h3>
          <button type="button" className="button button--small" onClick={allRecords}>查看全部记录</button>
        </div> : <h3>她实际看过的部分</h3>}
        {!entry.history.length && <p>{activity ? '这次活动已没有可查看的片段。' :
          '还没有确认过的材料。递交建议、试排和你的预览都不计入。'}</p>}
        {entry.history.map(({ id: observationId, at, evidence, can_review }) => <article className="vid-line" key={observationId}>
          <div className="vid-between">
            <small>{dateLabel(at)} · {evidenceLabel(evidence)}</small>
            <div className="vid-actions">
              <SampleButton item={item} evidence={evidence} />
              {can_review && !item.hidden && <button type="button" className="button button--small"
                onClick={() => setReview(observationId)}>聊聊这段</button>}
            </div>
          </div>
          <p className="vid-note">{evidence.note}</p>
        </article>)}
        <ErrorNote error={error} retry={reload} />
        {entry.next && <button className="button" disabled={busy} onClick={more}>更早的记录</button>}
      </section>}
    </aside>
    {review && <ReviewDialog platform={data.platform} id={review} close={() => setReview(undefined)} />}
    {confirm != null && <Dialog label="移除这条记录？" close={() => setConfirm(undefined)} busy={writing}>
      <div className="vid-stack">
        <strong>{item.title}</strong>
        <p>本地建议、收藏、观看进度、理解记录和已存画面将一并删除，无法恢复。原站内容和已发送的聊天消息会保留。</p>
        {confirm !== item.revision && <p role="alert">内容已有更新，请关闭后重新确认。</p>}
        <div className="vid-actions">
          <button className="button" disabled={writing} onClick={() => setConfirm(undefined)}>保留</button>
          <button className="button button--danger" disabled={disabled || confirm !== item.revision}
            onClick={() => edit('remove')}>确认移除</button>
        </div>
      </div>
    </Dialog>}
  </div>;
}
