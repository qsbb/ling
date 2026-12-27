import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import { explainError } from '../../errors';
import { memoryTabHref } from '../../memory/memoryHelpers';
import { navigate } from '../../route';
import type { ArchiveInspection, GistDetail, GistLink } from '../../types';
import { ArchiveWindowSelect } from './ArchiveWindowSelect';
import { GistEditor } from './GistEditor';

function describe(info: ArchiveInspection): string {
  switch (info.state) {
    case 'disabled': return info.gist_mode === 'records' ? '当前只按需查阅记录。' : '尚未启用经历整理。';
    case 'paused': return '经历整理已暂停。';
    case 'unavailable': return '当前没有可继续整理这条记录的本人私聊，或先前的经历已移除。';
    case 'choose': return '选一个本人私聊，和这个窗口里的其他经历一起使用。';
    case 'ready': return '可直接沿用这条短摘要，整理时无需调用模型。';
    case 'needs_model': return info.model
      ? '只把这条长摘要（' + info.characters + ' 字）和角色信息分段交给 ' +
        info.model.model_id + '（' + info.model.destination + '），每段最多 ' + info.section_length + ' 字。'
      : '这条长摘要需要分段整理，记忆整理模型还未就绪。';
    case 'queued': return '已排队，等待后台整理。';
    case 'pending': return (info.cursor ? '已处理 ' + info.cursor + ' / ' + info.characters + ' 字。' : '') +
      '等待完成，若任务中断可在星图重试。';
    case 'processed': return info.gist_mode === 'shadow' ? '已在后台整理，尚未在星图和对话中使用。'
      : info.items.length ? '已整理出 ' + info.items.length + ' 段经历。' : '已处理，没有保留可查看的经历。';
  }
}

export function ArchiveInspector({ id, text, onReload }: { id: string; text: string; onReload: () => void }) {
  const [info, setInfo] = useState<ArchiveInspection>();
  const [detail, setDetail] = useState<GistDetail>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(true);
  const current = useRef<AbortController | null>(null);

  const read = useCallback(async (windowId?: string, link?: GistLink) => {
    current.current?.abort();
    const load = new AbortController();
    current.current = load;
    setBusy(true);
    setError('');
    setDetail(undefined);
    try {
      if (link) {
        const item = await api.gistDetail(link, load.signal);
        if (!load.signal.aborted) setDetail(item);
      } else {
        const next = await api.inspectImport(id, load.signal, windowId);
        if (!load.signal.aborted) setInfo(next);
      }
    } catch (cause) {
      if (!load.signal.aborted) {
        setInfo(undefined);
        setError(explainError(cause).reason);
      }
    } finally {
      if (!load.signal.aborted) setBusy(false);
    }
  }, [id]);
  useEffect(() => {
    void read();
    return () => current.current?.abort();
  }, [read]);

  async function process() {
    if (busy || !info?.window_id || !info.scope_ref) return;
    setBusy(true);
    setError('');
    try {
      setInfo(await api.projectImport(id, info.window_id, info.scope_ref, info.model?.model_ref));
    } catch (cause) {
      setInfo(undefined);
      setError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  }

  const selected = info?.windows.find(w => w.id === info.window_id);
  const canProcess = info?.state === 'ready' || (info?.state === 'needs_model' && info.model);
  const showSettings = info && (info.state === 'disabled' || info.state === 'paused' || info.gist_mode === 'shadow');
  return (
    <section className="mem-inspector__section mem-archive-state" aria-label="经历整理" aria-busy={busy}>
      <div className="mem-archive-state__head">
        <h4>经历整理</h4>
        <button type="button" className="ghost-button" disabled={busy}
          onClick={() => void read(info?.window_id ?? undefined)}>刷新状态</button>
      </div>
      {error && <span role="alert">{error}</span>}
      {busy && <span role="status">处理中…</span>}
      {info && <>
        {info.windows.length > 1 && (info.state === 'choose' || info.state === 'needs_model' || info.state === 'ready')
          ? <ArchiveWindowSelect windows={info.windows} value={info.window_id} disabled={busy}
              empty="选择私聊" onChange={windowId => void read(windowId)} />
          : selected && <small>{selected.title || '未命名私聊'} · {selected.channel}</small>}
        {!detail && <p role="status">{describe(info)}</p>}
        {showSettings && <button className="mem-text-button" type="button"
          onClick={() => navigate(memoryTabHref('settings'))}>查看学习设置</button>}
        {canProcess && <button type="button" className="button button--small" disabled={busy}
          onClick={() => void process()}>{info.model ? '确认发送并整理这一条' : '只整理这一条'}</button>}
        {info.state === 'pending' && info.gist_mode === 'active' && <button type="button" className="mem-text-button"
          onClick={() => navigate(memoryTabHref('graph'))}>去星图查看任务</button>}
        {!detail && info.items.map(item =>
          <button className="mem-text-button" key={item.id} type="button" disabled={busy}
            onClick={() => void read(undefined, item)}>
            {item.muted ? '不主动提起 · ' : ''}{info.items.length === 1 ? '查看经历与关联' : item.title} →
          </button>)}
        {detail && <>
          <button type="button" className="ghost-button" onClick={() => setDetail(undefined)}>返回整理结果</button>
          {detail.gist !== text.trim() && !detail.gist.includes(detail.title) && <h4>{detail.title}</h4>}
          <GistEditor key={detail.id} item={detail} sameAsSource={detail.gist === text.trim()}
            onChanged={() => { void read(); onReload(); }} />
        </>}
      </>}
    </section>
  );
}
