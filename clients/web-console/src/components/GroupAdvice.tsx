import { useEffect, useState } from 'react';
import { api, ApiError } from '../api';
import type { GroupAdviceValue } from '../types';

export function GroupAdvice({ sessionId }: { sessionId: string }) {
  const [record, setRecord] = useState<GroupAdviceValue>();
  const [draft, edit] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    api.groupAdvice(sessionId, controller.signal).then(result => {
      if (!controller.signal.aborted) {
        setRecord(result);
        edit(result.text);
      }
    }).catch(e => {
      if (!controller.signal.aborted) setError(e instanceof ApiError ? e.message : '暂时无法读取本群背景');
    });
    return () => controller.abort();
  }, [sessionId]);
  async function save() {
    if (!record || busy) return;
    setBusy(true);
    setError('');
    try {
      const current = await api.saveGroupAdvice(sessionId, { ...record, text: draft.trim() });
      setRecord(current);
      edit(current.text);
      setSaved(true);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '未能保存背景，请重试。');
    } finally { setBusy(false); }
  }
  return <div className="group-advice">
    {record && <>
      <label className="field">本群背景（可选） · 账号 {record.instance_id}
        <textarea className="field__input" rows={3} maxLength={400} disabled={busy} value={draft}
          onChange={e => { edit(e.target.value); setSaved(false); }}
          placeholder="例如，大家经常把过程图分几次发完。" />
      </label>
      <p className="panel__note">只在这个账号的本群使用。请写适合群里知道的内容。清空后，已有的旧版活跃度建议会重新生效。</p>
      <button type="button" className="ghost-button" disabled={busy || record.text === draft.trim()}
        onClick={() => void save()}>保存背景</button>
      {saved && <span role="status">{record.text ? '已保存' : '已清除'}</span>}
    </>}
    {error && <p role="alert">{error}</p>}
    <a href={'/relationships?tab=groups&group=' + encodeURIComponent(sessionId)}>编辑本群关系设定</a>
    <a href={'/relationships?tab=views&group=' + encodeURIComponent(sessionId)}>查看 Ling 对本群的看法</a>
  </div>;
}
