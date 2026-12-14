import { useState } from 'react';
import { LiveIcon } from '../Icons';
import { personaProfilesApi } from '../../api';
import { explainError } from '../../errors';
import type { FeedSelection } from '../../personaProfiles';

const STATES: Record<string, string> = {
  disabled: 'B 站视频读取功能尚未启用',
  preview: '已按当前人设排序',
  read: '已取得所选视频的字幕',
  skipped: '这次没有选中视频',
  blocked: '候选都命中了本次禁选主题',
  budget: '后台视频预算没有放行',
  busy: '媒体槽位正在使用',
  unavailable: '媒体槽位暂不可用',
  metadata_unavailable: '未能读取候选视频资料',
  selection_unavailable: '模型本次无法完成选择',
  content_unavailable: '未取得所选视频可用的字幕',
  lease_lost: '媒体槽位已失效',
  persona_changed: '生效人设已更新，请重新选择',
};

export function PersonaFeed() {
  const [source, setSource] = useState('');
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
    <details className="tool-disclosure">
      <summary><LiveIcon /><span>按当前人设选视频</span></summary>
      <p className="page__hint">手动提交候选视频需启用 B 站观看能力，和上面的搜索授权分别管理。</p>
      <label className="field">
        <span className="field__label">B 站 BV 号或视频链接，每行一条，最多八条</span>
        <textarea className="field__input" value={source} rows={4} onChange={(event) => setSource(event.target.value)} />
      </label>
      <label className="field">
        <span className="field__label">本次禁选主题</span>
        <input className="field__input" value={banned} placeholder="主题用顿号分开"
          onChange={(event) => setBanned(event.target.value)} />
      </label>
      <div className="panel__actions">
        <button type="button" className="button" disabled={busy || videos.length === 0 || videos.length > 8}
          onClick={() => void run(true)}>查看排序</button>
        <button type="button" className="button button--primary" disabled={busy || videos.length === 0 || videos.length > 8}
          onClick={() => void run(false)}>选一条并读取字幕</button>
      </div>
      {error && <p role="alert" className="banner banner--error">{error}</p>}
      {result && <div aria-live="polite">
        <p>{STATES[result.state] || '本次无法完成读取'}
          {result.revision !== null ? ` · 人设修订 ${result.revision}` : ''}</p>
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
    </details>
  );
}
