import { useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../../api';
import { navigate, routePath } from '../../route';
import { failure, videoApi, type Platform, type ReviewChoice } from './api';
import { dateLabel, Dialog, ErrorNote, evidenceLabel } from './shared';

function useExcerpt(platform?: Platform, id?: string) {
  const [result, setResult] = useState<{key: string; data?: ReviewChoice; error?: string}>();
  const [attempt, reload] = useState(0);
  const key = JSON.stringify([platform, id, attempt]);
  useEffect(() => {
    if (!platform || !id) { setResult(undefined); return; }
    const controller = new AbortController();
    videoApi.review(platform, id, controller.signal).then(data => {
      if (!controller.signal.aborted) setResult({ key, data });
    }).catch(error => {
      if (!controller.signal.aborted) setResult({ key, error: failure(error) });
    });
    return () => controller.abort();
  }, [platform, id, key]);
  return {
    data: result?.key === key ? result.data : undefined,
    error: result?.key === key ? result.error || '' : '',
    retry: () => reload(value => value + 1),
  };
}

function titleOf(data: ReviewChoice) {
  return data.title + (data.page ? ' · P' + data.page : '');
}

export function ReviewDialog({ platform, id, close }: {platform: Platform; id: string; close: () => void}) {
  const { data, error, retry } = useExcerpt(platform, id);
  const [creating, setCreating] = useState(false);
  const [issue, setIssue] = useState('');
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const open = (sessionId: string) => {
    navigate(routePath({ name: 'agentChat', sessionId }), {
      state: { videoWindow: sessionId, videoReviewId: id, videoPlatform: platform },
    });
  };
  const create = async () => {
    if (creating || !data?.can_create) return;
    setCreating(true);
    setIssue('');
    try {
      const win = await api.createSession();
      if (mounted.current) open(win.session_id);
    } catch (e) {
      if (mounted.current) setIssue(failure(e));
    } finally {
      if (mounted.current) setCreating(false);
    }
  };
  return <Dialog label="聊聊这段" close={close} busy={creating}>
    <div className="vid-stack">
      <ErrorNote error={error} retry={retry} />
      {!error && !data && <p role="status">正在核对记录与私聊…</p>}
      {data && <>
        <div className="vid-line">
          <strong>{titleOf(data)}</strong>
          <small>{dateLabel(data.at)} · {evidenceLabel(data.evidence)}</small>
          <p className="vid-note">{data.evidence.note}</p>
        </div>
        <p>选一个相同人设的私聊。发送文字后，仅这一轮会引用作品名、上面的范围和观察。不会附上原视频或推荐留言。</p>
        {!!data.windows.length && <div className="video-review-windows">
          {data.windows.map((w, index) => <button key={w.id} type="button" className="button" disabled={creating}
            onClick={() => open(w.id)}>{w.title || '未命名私聊 ' + (index + 1)}</button>)}
        </div>}
        {!data.can_create && !data.windows.length && <p role="status">当前没有使用观看时人设的网页私聊。</p>}
        {data.can_create && <button type="button" className="button button--primary" onClick={create} disabled={creating}>
          {creating ? '正在创建…' : '新建私聊'}</button>}
        <ErrorNote error={issue} />
      </>}
    </div>
  </Dialog>;
}

// Keep only opaque identifiers in the transition. Back/forward and reload must not reattach a used excerpt.
export function useVideoReview(sessionId: string | null, readerSession?: string) {
  const target = useMemo(() => {
    const state = typeof window !== 'undefined' && window.history.state;
    if (!sessionId || state?.videoWindow !== sessionId || typeof state.videoReviewId !== 'string' ||
        !state.videoReviewId || !['douyin', 'bilibili'].includes(state.videoPlatform)) return null;
    return { id: String(state.videoReviewId), platform: state.videoPlatform as Platform, sessionId };
  }, [sessionId]);
  const [dismissed, dismiss] = useState<typeof target>(null);
  const active = target && dismissed !== target ? target : null;
  useEffect(() => {
    if (!target) return;
    const state = { ...window.history.state };
    if (state.videoWindow !== target.sessionId || state.videoReviewId !== target.id) return;
    delete state.videoWindow;
    delete state.videoReviewId;
    delete state.videoPlatform;
    window.history.replaceState(state, '');
  }, [target]);
  const { data, error, retry } = useExcerpt(active?.platform, active?.id);
  const remove = () => dismiss(target);
  if (!active) return { id: undefined, pending: false, chip: null, remove };
  const allowed = data?.id === active.id && data.windows.some(win => win.id === active.sessionId);
  const issue = error || (data && !allowed ? '该私聊已无法引用这段记录' : '');
  const ready = allowed && readerSession === active.sessionId;
  const chip = <div className="video-review-chip" role="status">
    <div>
      {issue ? <ErrorNote error={issue} retry={retry} /> : ready && data ? <>
        <strong>{titleOf(data)}</strong>
        <span>{evidenceLabel(data.evidence)} · 仅随下一条文字回顾</span>
      </> : <span>正在核对可引用的记录…</span>}
    </div>
    <button type="button" className="button button--small" onClick={remove}>取消引用</button>
  </div>;
  return { id: ready ? active.id : undefined, pending: !ready, chip, remove };
}
