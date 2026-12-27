import { useEffect, useId, useState } from 'react';
import { api, ApiError } from '../api';
import type { GroupAdviceValue } from '../types';
import { ChevronIcon, EyeIcon, RelationshipsIcon } from './Icons';

const accountChanged = '接收账号已变更，请重新打开本群后再编辑。';

export function GroupLinks({ sessionId }: { sessionId: string }) {
  const group = encodeURIComponent(sessionId);
  return (
    <div className="group-links">
      <a href={'/relationships?tab=groups&group=' + group}>
        <RelationshipsIcon />编辑本群关系设定<ChevronIcon size={15} />
      </a>
      <a href={'/relationships?tab=views&group=' + group}>
        <EyeIcon />查看 Ling 对本群的看法<ChevronIcon size={15} />
      </a>
    </div>
  );
}

export function GroupAdvice({ sessionId, instanceId, onDirtyChange }: {
  sessionId: string;
  instanceId: string | null;
  onDirtyChange?: (sessionId: string, dirty: boolean) => void;
}) {
  const [record, setRecord] = useState<GroupAdviceValue>();
  const [draft, edit] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [conflict, setConflict] = useState<'stale' | 'review'>();
  const [attempt, retry] = useState(0);
  const id = useId();
  const dirty = !!record && record.text !== draft.trim();
  useEffect(() => { onDirtyChange?.(sessionId, dirty); }, [sessionId, dirty, onDirtyChange]);
  useEffect(() => {
    const controller = new AbortController();
    setError('');
    api.groupAdvice(sessionId, controller.signal).then(result => {
      if (!controller.signal.aborted) {
        if (instanceId !== null && result.instance_id !== instanceId) {
          setError(accountChanged);
          return;
        }
        setRecord(result);
        edit(result.text);
      }
    }).catch(e => {
      if (!controller.signal.aborted) setError(e instanceof ApiError ? e.message : '暂时无法读取本群背景');
    });
    return () => controller.abort();
  }, [sessionId, instanceId, attempt]);

  async function compare() {
    if (!record || busy) return;
    setBusy(true);
    setError('');
    try {
      const latest = await api.groupAdvice(sessionId);
      if (latest.instance_id !== record.instance_id) {
        setError(accountChanged);
        return;
      }
      setRecord(latest);
      if (latest.text === draft.trim()) {
        setConflict(undefined);
        setNotice('输入和最新背景一致，无需保存。');
      } else {
        setConflict('review');
      }
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '暂时无法读取最新背景，请重试。');
    } finally { setBusy(false); }
  }

  async function save() {
    if (!record || busy || !dirty || conflict === 'stale') return;
    setBusy(true);
    setError('');
    try {
      const current = await api.saveGroupAdvice(sessionId, { ...record, text: draft.trim() });
      setRecord(current);
      edit(current.text);
      setConflict(undefined);
      setNotice(current.text ? '已保存' : '已清除');
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setConflict('stale');
        setError('账号或背景发生了变化。你的草稿已保留，请先查看最新背景。');
      } else {
        setError(e instanceof ApiError ? e.message : '未能保存背景，请重试。');
      }
    } finally { setBusy(false); }
  }
  function update(value: string) {
    edit(value);
    setNotice('');
    if (conflict !== 'stale') setError('');
    if (conflict === 'review' && value.trim() === record?.text) setConflict(undefined);
  }
  return (
    <div className="group-advice">
      <label htmlFor={id}>
        <span>本群背景 <small>可选</small></span>
        {(record?.instance_id || instanceId) && <small>账号 {record?.instance_id ?? instanceId}</small>}
      </label>
      {record ? (
        <>
          <textarea id={id} rows={3} maxLength={400} disabled={busy} value={draft}
            onChange={e => update(e.target.value)} aria-describedby={id + '-hint' + (error ? ' ' + id + '-error' : '')}
            placeholder="例如，大家经常把过程图分几次发完。" />
          <small id={id + '-hint'}>{record.text && !draft.trim()
            ? '保存会清除本群背景。已有的旧版活跃度建议将重新生效。'
            : '仅用于这个账号的本群，请填写适合群成员知道的内容。'}</small>
          {conflict === 'review' && (
            <div className="group-advice__latest" role="status">
              <strong>最新背景</strong>
              <p>{record.text || '背景已清空'}</p>
            </div>
          )}
          {dirty && conflict !== 'stale' && (
            <div className="group-actions">
              <button type="button" className="button" disabled={busy} onClick={() => update(record.text)}>
                {conflict === 'review' ? '采用最新背景' : '撤销背景修改'}
              </button>
              <button type="button" className="button button--primary" disabled={busy}
                onClick={() => void save()}>
                {busy ? '保存中…' : !draft.trim() ? '清除背景' : conflict === 'review' ? '保存我的修改' : '保存背景'}
              </button>
            </div>
          )}
          {notice && <small role="status">{notice}</small>}
        </>
      ) : !error && <small role="status">正在读取本群背景…</small>}
      {error && <p id={id + '-error'} role="alert">{error}</p>}
      {conflict === 'stale' && (
        <div className="group-actions">
          <button type="button" className="button" disabled={busy}
            onClick={() => void compare()}>{busy ? '读取中…' : '查看最新背景'}</button>
        </div>
      )}
      {!record && error && <button type="button" className="button" onClick={() => retry(n => n + 1)}>重试</button>}
    </div>
  );
}
