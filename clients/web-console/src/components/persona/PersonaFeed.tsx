import { useState } from 'react';
import { personaProfilesApi } from '../../api';
import { explainError } from '../../errors';
import '../../tool-activity.css';
import type { FeedSelection } from '../../personaProfiles';

const STATES: Record<string, string> = {
  disabled: 'B 站视频读取功能尚未启用',
  preview: '已按当前人设排序',
  read: '已取得所选视频的字幕',
  skipped: '这次没有选中视频',
  blocked: '候选都命中了本次禁选主题',
  busy: '媒体正在使用，请稍后重试',
  unavailable: '媒体槽位暂不可用',
  metadata_unavailable: '未能读取候选视频资料',
  selection_unavailable: '模型本次无法完成选择',
  content_unavailable: '未取得所选视频可用的字幕',
  lease_lost: '媒体槽位已失效',
  persona_changed: '生效人设已更新，请重新选择',
};

export function PersonaFeed({ initialSource = '' }: { initialSource?: string } = {}) {
  const [source, setSource] = useState(initialSource);
  const [banned, setBanned] = useState('');
  const [result, setResult] = useState<FeedSelection | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const videos = source.split(/\s+/u).filter(Boolean);
  async function run(preview: boolean) {
    if (busy || videos.length < 1 || videos.length > 8) return;
    setBusy(true);
    setError('');
    setResult(null);
    try {
      setResult(await personaProfilesApi.feed(
        videos, banned.split(/[、，,]/u).map((topic) => topic.trim()).filter(Boolean), preview,
      ));
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="editor-panel tool-feed">
      <h2>按当前人设选视频</h2>
      <p className="page__hint">读取字幕需要启用 B 站观看能力，搜索权限单独管理。</p>
      <label className="field">
        <span className="field__label">B 站 BV 号或视频链接，每行一条，最多八条</span>
        <textarea className="field__input" value={source} rows={4} disabled={busy}
          onChange={(event) => { setSource(event.target.value); setResult(null); setError(''); }} />
      </label>
      <label className="field">
        <span className="field__label">本次禁选主题</span>
        <input className="field__input" value={banned} placeholder="主题用顿号分开"
          disabled={busy} onChange={(event) => { setBanned(event.target.value); setResult(null); setError(''); }} />
      </label>
      <div className="panel__actions">
        <button type="button" className="button" disabled={busy || videos.length === 0 || videos.length > 8}
          onClick={() => void run(true)}>查看排序</button>
        <button type="button" className="button button--primary" disabled={busy || videos.length === 0 || videos.length > 8}
          onClick={() => void run(false)}>选一条并读取字幕</button>
      </div>
      {videos.length > 8 && <p role="alert">一次最多八条，请分批提交。</p>}
      {error && <p role="alert" className="banner banner--error">{error}</p>}
      {result && <div aria-live="polite">
        <p>{STATES[result.state] || '本次无法完成读取'}
          {result.revision !== null ? ` · 人设修订 ${result.revision}` : ''}</p>
        {result.issues?.map(({ line, reason }) => <p key={line}>第 {line} 条 · {reason}</p>)}
        <ol>{result.candidates.map(({ candidate, blocked, score }) => (
          <li key={candidate.video_id}>
            {candidate.title || candidate.video_id}
            {candidate.video_id === result.selected_video_id ? ' · 已选中' : ''}
            {blocked ? ' · 禁选' : score > 0 ? ' · 偏好' : score < 0 ? ' · 较少选择' : ''}
          </li>
        ))}</ol>
        {result.receipt && <>
          <p>已读取 {result.receipt.video_id}</p>
          <blockquote className="persona-profile__preview">{result.receipt.excerpt}</blockquote>
        </>}
      </div>}
    </section>
  );
}
