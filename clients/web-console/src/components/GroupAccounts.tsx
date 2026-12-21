import { useEffect, useState } from 'react';
import { api, ApiError, type ConversationPolicyScope, type InstanceDialoguePolicy,
  type InstanceDialoguePolicyPreview, type WindowPolicyChange } from '../api';
import type { GroupLimit } from '../types';
import { GroupLimitInput, describeLimit, validLimit } from './GroupLimitInput';

const switches = [
  ['group_attention_deferred', '普通消息', '先看一段', '即时判断'],
  ['group_mention_requires_reply', '群里被点名', '必须回应', '由模型决定'],
] as const;
const errorText = (e: unknown) => e instanceof ApiError ? e.message : '未能读取或保存账号设置，请重试。';

function AccountForm({ scope, id }: { scope: ConversationPolicyScope; id: string }) {
  const [policy, setPolicy] = useState<InstanceDialoguePolicy>();
  const [change, setChange] = useState<WindowPolicyChange>({ set: {}, clear: [] });
  const [preview, setPreview] = useState<InstanceDialoguePolicyPreview>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  useEffect(() => {
    let live = true;
    api.instanceDialoguePolicy(scope, id).then(p => { if (live) setPolicy(p); })
      .catch(e => { if (live) setError(errorText(e)); });
    return () => { live = false; };
  }, [scope, id]);
  if (!policy) return <p role="status">{error || '读取账号设置中…'}</p>;
  type Key = typeof switches[number][0] | 'group_turn_budget';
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
    setPreview(undefined);
    setError('');
    setSaved(false);
  }
  async function submit() {
    setBusy(true);
    setError('');
    try {
      if (preview) {
        setPolicy(await api.saveInstanceDialoguePolicy(scope, id, change, preview.preview_token));
        setChange({ set: {}, clear: [] });
        setPreview(undefined);
        setSaved(true);
      } else setPreview(await api.previewInstanceDialoguePolicy(scope, id, change));
    } catch (e) {
      setError(errorText(e));
      setPreview(undefined);
    } finally { setBusy(false); }
  }
  const limit = current('group_turn_budget') as GroupLimit | 'inherit';
  return <div className="group-account-fields">
    {switches.map(([key, title, yes, no]) => (
      <label key={key}>{title}
        <select value={String(current(key))} disabled={busy}
          onChange={e => edit(key, e.target.value === 'inherit' ? 'inherit' : e.target.value === 'true')}>
          <option value="inherit">跟随全局 · {policy.fields[key].global_value ? yes : no}</option>
          <option value="true">{yes}</option><option value="false">{no}</option>
        </select>
      </label>
    ))}
    <label htmlFor="account-limit">普通接话上限</label>
    <GroupLimitInput id="account-limit" disabled={busy} value={limit}
      parent={'跟随全局 · ' + describeLimit(policy.fields.group_turn_budget.global_value)}
      onChange={value => edit('group_turn_budget', value)} />
    {preview && <p role="status">涉及 {preview.proposed.affected_active_windows} 个使用中的会话，
      {preview.proposed.affected_archived_windows} 个已归档。已有单独设置的字段继续按会话设置执行。</p>}
    {error && <p role="alert">{error}</p>}
    {saved && <p role="status">已保存账号设置</p>}
    <button type="button" className="ghost-button" onClick={() => void submit()}
      disabled={busy || !validLimit(limit) || !(change.clear.length || Object.keys(change.set).length)}>
      {preview ? '确认保存账号设置' : '预览账号变更'}
    </button>
  </div>;
}

export function GroupAccounts() {
  const requested = new URLSearchParams(window.location.search).get('account') ?? '';
  const [selected, setSelected] = useState(requested);
  const [open, setOpen] = useState(Boolean(requested));
  const [accounts, setAccounts] = useState<{ key: string; scope: ConversationPolicyScope; id: string; name: string }[]>([]);
  const [issue, setIssue] = useState('');
  useEffect(() => {
    if (!open) return;
    let live = true;
    const platforms = ['onebot', 'qqbot'] as const;
    void Promise.allSettled(platforms.map(scope => api.connectorInstances(scope))).then(results => {
      if (!live) return;
      setIssue(results.some(r => r.status === 'rejected') ? '部分平台的账号列表未加载，请重新展开。' : '');
      setAccounts(results.flatMap((result, i) => result.status === 'rejected' ? [] :
        (result.value.items ?? []).map(a => ({ key: platforms[i] + '/' + a.instance_id,
          scope: platforms[i]!, id: a.instance_id, name: a.display_name || a.instance_id }))));
    });
    return () => { live = false; };
  }, [open]);
  const account = accounts.find(a => a.key === selected);
  return <details className="panel group-accounts" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>按账号设置</summary>
    {issue && <p role="alert">{issue}</p>}
    <label>接收账号 <select value={selected} onChange={e => setSelected(e.target.value)}>
      <option value="">选择账号</option>
      {accounts.map(a => <option value={a.key} key={a.key}>{a.name} · {a.scope} / {a.id}</option>)}
    </select></label>
    {account && <AccountForm key={account.key} scope={account.scope} id={account.id} />}
  </details>;
}
