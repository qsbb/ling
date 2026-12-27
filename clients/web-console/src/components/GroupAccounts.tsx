import { useEffect, useState } from 'react';
import { api, ApiError, type ConversationPolicyScope, type InstanceDialoguePolicy,
  type InstanceDialoguePolicyPreview, type WindowPolicyChange } from '../api';
import type { GroupLimit } from '../types';
import { GroupLimitInput, describeLimit, validLimit } from './GroupLimitInput';

const errorText = (e: unknown) => e instanceof ApiError ? e.message : '未能读取或保存账号设置，请重试。';

interface AccountProps {
  revision: number;
  onDirtyChange: (dirty: boolean) => void;
}

function AccountForm({ scope, id, revision, onDirtyChange }: AccountProps & { scope: ConversationPolicyScope; id: string }) {
  const [policy, setPolicy] = useState<InstanceDialoguePolicy>();
  const [change, setChange] = useState<WindowPolicyChange>({ set: {}, clear: [] });
  const [review, setReview] = useState<{ revision: number; result: InstanceDialoguePolicyPreview }>();
  const preview = review?.revision === revision ? review.result : undefined;
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [attempt, retry] = useState(0);
  const [loaded, setLoaded] = useState(-1);
  const [readError, setReadError] = useState('');
  const dirty = change.clear.length > 0 || Object.keys(change.set).length > 0;
  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);
  // 全局规则发布后，保留这个账号尚未提交的覆盖项。继承值和预览需要重新读取。
  useEffect(() => {
    let live = true;
    setReadError('');
    setReview(undefined);
    setError('');
    api.instanceDialoguePolicy(scope, id).then(p => {
      if (live) {
        setPolicy(p);
        setLoaded(revision);
      }
    }).catch(e => { if (live) setReadError(errorText(e)); });
    return () => { live = false; };
  }, [scope, id, revision, attempt]);
  if (readError) return <div className="group-actions">
    <span role="alert">{readError}</span>
    <button type="button" className="button" onClick={() => retry(n => n + 1)}>重新读取</button>
  </div>;
  if (!policy || loaded !== revision) return <p role="status">读取账号设置中…</p>;
  type Key = 'group_attention_deferred' | 'group_turn_budget';
  const current = (key: Key) => {
    if (change.clear.includes(key)) return 'inherit';
    const field = policy.fields[key];
    return change.set[key] ?? (field.has_instance_override ? field.instance_override : 'inherit');
  };
  function edit(key: Key, value: boolean | GroupLimit | 'inherit') {
    const set = { ...change.set };
    const clear = change.clear.filter(k => k !== key);
    delete set[key];
    const field = policy!.fields[key];
    if (value === 'inherit') {
      if (field.has_instance_override) clear.push(key);
    } else if (!field.has_instance_override || JSON.stringify(value) !== JSON.stringify(field.instance_override)) {
      Object.assign(set, { [key]: value });
    }
    setChange({ set, clear });
    setReview(undefined);
    setError('');
    setSaved(false);
  }
  async function submit() {
    if (busy || !dirty) return;
    setBusy(true);
    setError('');
    try {
      if (preview) {
        setPolicy(await api.saveInstanceDialoguePolicy(scope, id, change, preview.preview_token));
        setChange({ set: {}, clear: [] });
        setReview(undefined);
        setSaved(true);
      } else setReview({ revision, result: await api.previewInstanceDialoguePolicy(scope, id, change) });
    } catch (e) {
      setError(errorText(e));
      setReview(undefined);
    } finally { setBusy(false); }
  }
  const limit = current('group_turn_budget') as GroupLimit | 'inherit';
  return <div className="group-account-fields">
    <label className="group-accounts__row">普通消息
      <select value={String(current('group_attention_deferred'))} disabled={busy}
        onChange={e => edit('group_attention_deferred', e.target.value === 'inherit' ? 'inherit' : e.target.value === 'true')}>
        <option value="inherit">跟随全局 · {policy.fields.group_attention_deferred.global_value ? '稍后一起看' : '即时判断'}</option>
        <option value="true">稍后一起看</option>
        <option value="false">即时判断</option>
      </select>
    </label>
    <div className="group-accounts__row">
      <label htmlFor="account-limit">普通接话上限</label>
      <GroupLimitInput id="account-limit" disabled={busy} value={limit}
        parent={'跟随全局 · ' + describeLimit(policy.fields.group_turn_budget.global_value)}
        onChange={value => edit('group_turn_budget', value)} />
    </div>
    {preview && <p role="status">涉及 {preview.proposed.affected_active_windows} 个使用中的会话，
      {preview.proposed.affected_archived_windows} 个已归档。已有单独设置的字段继续按会话设置执行。</p>}
    {error && <p role="alert">{error}</p>}
    {saved && <p role="status">已保存账号设置</p>}
    {dirty && <div className="group-actions">
      <button type="button" className="button" disabled={busy} onClick={() => {
        setChange({ set: {}, clear: [] });
        setReview(undefined);
        setError('');
      }}>撤销改动</button>
      <button type="button" className="button button--primary" onClick={() => void submit()}
        disabled={busy || !validLimit(limit)}>
        {busy ? '处理中…' : preview ? '确认保存账号设置' : '预览账号变更'}
      </button>
    </div>}
  </div>;
}

export function GroupAccounts({ revision, pending, onDirtyChange }: AccountProps & { pending?: boolean }) {
  const requested = new URLSearchParams(window.location.search).get('account') ?? '';
  const [selected, setSelected] = useState(requested);
  const [attempt, retry] = useState(0);
  const [loading, setLoading] = useState(true);
  const [accounts, setAccounts] = useState<{ key: string; scope: ConversationPolicyScope; id: string; name: string }[]>([]);
  const [issue, setIssue] = useState('');
  useEffect(() => {
    setLoading(true);
    let live = true;
    const platforms = ['onebot', 'qqbot'] as const;
    void Promise.allSettled(platforms.map(scope => api.connectorInstances(scope))).then(results => {
      if (!live) return;
      setLoading(false);
      setIssue(results.some(r => r.status === 'rejected') ? '部分平台的账号列表未加载。' : '');
      setAccounts(results.flatMap((result, i) => result.status === 'rejected' ? [] :
        (result.value.items ?? []).map(a => ({ key: platforms[i] + '/' + a.instance_id,
          scope: platforms[i]!, id: a.instance_id, name: a.display_name || a.instance_id }))));
    });
    return () => { live = false; };
  }, [attempt]);
  const account = accounts.find(a => a.key === selected);
  return (
    <section className="editor-panel group-accounts">
      <h2>账号设置</h2>
      <p>未单独设置的选项跟随全局规则。保存前可以预览受影响的会话。</p>
      {issue && <div className="group-actions">
        <span role="alert">{issue}</span>
        <button type="button" className="button" disabled={loading} onClick={() => retry(n => n + 1)}>重试</button>
      </div>}
      <label className="group-accounts__row">接收账号
        <select value={selected} aria-describedby={pending ? 'account-switch-note' : undefined} disabled={!accounts.length} onChange={e => {
          setSelected(e.target.value);
          onDirtyChange(false);
        }}>
          <option value="">{loading ? '读取中…' : accounts.length ? '选择账号' : '暂无可选账号'}</option>
          {accounts.map(a => <option value={a.key} key={a.key}>{a.name} · {a.scope} / {a.id}</option>)}
        </select>
      </label>
      {pending && <small className="group-switch-note" id="account-switch-note">切换账号会舍弃这个账号未保存的修改。</small>}
      {!loading && selected && !account && <p role="alert">没有找到该接收账号，请重新选择。</p>}
      {account && <AccountForm key={account.key} scope={account.scope} id={account.id}
        revision={revision} onDirtyChange={onDirtyChange} />}
    </section>
  );
}
