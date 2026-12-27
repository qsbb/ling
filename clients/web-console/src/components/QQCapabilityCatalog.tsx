import { useMemo, useState } from 'react';
import type { QQCapability, QQGrant } from '../api';

const terms: Record<string, string> = {
  qq_send_like: '点赞 名片赞 名片点赞 资料点赞 回赞',
  qq_get_profile_like: '名片赞 名片点赞 查赞 赞数',
  qq_profile_like_people: '名片赞 名片点赞 谁赞了我 点赞人 回赞',
  qq_set_qq_profile: '改名 改昵称 改名字 修改昵称 改签名',
  qq_set_self_longnick: '改签名',
  qq_set_qq_avatar: '换头像 改头像 修改头像',
  qq_set_group_portrait: '换头像 改头像 修改头像',
  qq_set_group_card: '改名 群昵称 群备注名',
  qq_set_group_name: '改名 改群名',
  qq_set_friend_remark: '改名 改备注',
  qq_set_group_remark: '改名 改备注',
  qq_set_msg_emoji_like: '表情回应 贴表情',
  qq_client_open_miniapp: '打开小程序 小程序打开',
  qq_get_mini_app_ark: '小程序制卡 小程序分享',
};

function versionName(version: string) {
  if (version.startsWith('snowluma-')) return 'SnowLuma ' + version.slice('snowluma-'.length);
  return /^\d+\./.test(version) ? 'NapCat ' + version : version;
}

function platforms(c: QQCapability) {
  if (c.channel === 'qqbot') return ['QQ 官方机器人'];
  if (c.route === 'client' || c.route === 'client_or_handoff') return ['QQ 客户端'];
  if (!c.versions?.length) return ['OneBot'];
  return c.versions.map(versionName);
}

const byVersion = new Intl.Collator('zh-CN', { numeric: true }).compare;

function limits(c: QQCapability, version: string) {
  const conditions = [];
  if (c.audience === 'account_private') conditions.push('仅限私聊');
  const groups = (c.group_only_versions ?? []).map(versionName);
  if (version && groups.includes(version)) conditions.push('仅限群聊');
  if (!version && groups.length) conditions.push(groups.join('、') + ' 仅限群聊');
  if (c.allowed_role === 'owner') conditions.push('需群主');
  if (c.allowed_role === 'administrator_or_owner') conditions.push('需群主或管理员');
  if (c.route === 'client') conditions.push('需单独授权设备');
  return conditions.join(' · ');
}

function catalogRows(catalog: QQCapability[]) {
  // Merge only names that toggle the very same permission. One native method
  // can also have multiple independent grants (e.g. totals vs. visitors).
  const grouped = new Map<string, QQCapability[]>();
  for (const entry of catalog) {
    const key = entry.channel + ':' + entry.grant_key;
    const group = grouped.get(key);
    if (group) group.push(entry);
    else grouped.set(key, [entry]);
  }
  return Array.from(grouped, ([key, entries]) => {
    const item = entries.find(c => c.action && c.tool_id === 'qq_' + c.action) ?? entries[0]!;
    const versions = [...new Set(entries.flatMap(platforms))].sort(byVersion);
    const napcat = versions.filter(v => v.startsWith('NapCat '));
    const labels = versions.filter(v => !v.startsWith('NapCat '));
    if (napcat.length) labels.unshift('NapCat ' + napcat.map(v => v.slice('NapCat '.length)).join('、'));
    const keywords = [
      ...entries.flatMap(c => [c.action, c.channel, c.label, c.category, c.tool_id, c.route, ...(c.versions ?? [])]),
      ...versions, limits(item, ''), terms[item.tool_id], versions.some(v => v.startsWith('SnowLuma ')) ? '雪露' : '',
    ].join(' ').toLowerCase();
    return { key, item, versions, keywords, platform: labels.join(' · ') };
  }).sort((a, b) => Number(b.item.model_callable) - Number(a.item.model_callable));
}

type Props = {
  catalog: QQCapability[];
  chosen: string[];
  grant: QQGrant | null;
  disabled: boolean;
  onChange: (id: string, checked: boolean) => void;
};

export function QQCapabilityCatalog({ catalog, chosen, grant, disabled, onChange }: Props) {
  const [query, setQuery] = useState('');
  const [version, setVersion] = useState('');
  const [scope, setScope] = useState('');
  const entries = useMemo(() => catalogRows(catalog), [catalog]);
  const choices = [...new Set(entries.flatMap(e => e.versions))].sort(byVersion);
  const selected = new Set(chosen);
  const filter = query.trim().toLowerCase().split(/\s+/);
  const current = choices.includes(version) ? version : '';
  const rows = entries.filter(({ item, versions, keywords }) => {
    if (current && !versions.includes(current)) return false;
    if (scope === 'selected' && !selected.has(item.grant_key)) return false;
    if (scope === 'review' && !(item.model_callable && item.requires_confirmation)) return false;
    if (scope === 'available' && !item.model_callable) return false;
    if (scope === 'internal' && item.model_callable) return false;
    return filter.every(term => term === 'sl' ? versions.some(v => v.startsWith('SnowLuma ')) : keywords.includes(term));
  });
  const last = grant?.last_projection;
  return <details className="qq-catalog">
    <summary>完整能力目录</summary>
    <p>同一权限只列一次，切换筛选保留勾选。版本来自适配目录，当前账号能否执行以实际权限和回执为准。</p>
    <div className="qq-capabilities__windows qq-catalog__filters">
      <label>筛选能力<input type="search" value={query} onChange={e => setQuery(e.target.value)}
        placeholder="名片点赞、改名或工具名" /></label>
      {choices.length > 1 && <label>适用平台与版本<select value={current} onChange={e => setVersion(e.target.value)}>
        <option value="">全部平台与版本</option>
        {choices.map(v => <option key={v}>{v}</option>)}
      </select></label>}
      <label>授权状态<select value={scope} onChange={e => setScope(e.target.value)}>
        <option value="">全部状态</option>
        {grant && <option value="selected">已勾选</option>}
        <option value="available">可按窗口授权</option>
        <option value="review">操作前需确认</option>
        <option value="internal">不向模型开放</option>
      </select></label>
    </div>
    <p role="status">{rows.length ? '显示 ' + rows.length + ' / ' + entries.length + ' 项' : '没有匹配的能力，请调整筛选条件。'}</p>
    <ul className="qq-catalog__list">{rows.map(({ item: c, key, platform }) => <li key={key}>
      <label><input type="checkbox" aria-label={c.label} checked={selected.has(c.grant_key)}
        disabled={disabled || !grant || !c.model_callable}
        onChange={e => onChange(c.grant_key, e.currentTarget.checked)} />
        {c.label}</label>
      <small>{current || platform} · {c.model_callable ? c.tool_id : c.action || c.tool_id}</small>
      <small>{[!c.model_callable ? '不向模型开放' : c.requires_confirmation ? '操作前需确认' : '可按窗口授权',
        c.model_callable && limits(c, current), c.live_verified && '已实机核验'].filter(Boolean).join(' · ')}
        {last && c.model_callable && <> / 上一轮实际请求{last.forwarded.includes(c.tool_id) ? '已列入（不代表调用）'
          : last.has_wire && last.names_complete ? '未列入' : '无完整名单证据'}</>}
        {c.evidence && '。' + c.evidence}</small>
    </li>)}</ul>
  </details>;
}
