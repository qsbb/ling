import type {
  ModelChoice, ModelPatch, ModelRef, ModelRouting, ProfileDraftInput, ProfileResolution, ProviderDraftInput,
  ResolveResponse, Scene, SettingsConfig, SpeechChoice, SpeechEndpoint,
} from '../../types';
import { confirmsPolicy } from './requestPolicy';
import { configuredFallback, providerEquals, providerHasCapability, roleMeta, toProviderDraft } from './shared';
import roleGroups from './roleGroups.json';
import type { PickerItem } from './ModelPicker';

export type Config = SettingsConfig & { model_routing: ModelRouting; speech_endpoints: SpeechEndpoint[] };
export const speech = 'dialogue.fast';
export const chains = roleGroups.map(({ title, hint, roles }) => ({
  title, hint, roles: roles.map(role => role.key),
}));
export function roleName(key: string) {
  // 通话合成有用量记录，连接由人设声线决定，不加入可绑定职责。
  if (key === 'realtime.voice') return '实时语音';
  const role = roleMeta(key);
  return role?.distributionLabel ?? role?.label ?? key;
}

// 编辑和删除检查仍需保留已停用的历史绑定。生效视图只显示当前职责可用的分配。
export function activeFallback(
  profiles: ProfileDraftInput[], key: string, route?: ProfileResolution, defaultBackup: ModelRef | null = null,
) {
  if (route?.enabled === false || route?.effective === null) return null;
  return configuredFallback(profiles.filter(p => p.enabled), key, route, defaultBackup);
}

export const scenes: Record<Scene, string> = { message: '消息对话', realtime: '实时交谈', live: '直播发言' };
export const sceneKeys = Object.keys(scenes) as Scene[];
const text = roleGroups.flatMap(group => group.roles).filter(role => 'text' in role && role.text);
export const defaultRoles = text.filter(role => 'allowDefault' in role && role.allowDefault).map(role => role.key);
export const textRoles = text.map(role => role.key);
export const isMedia = (role: string) => role.startsWith('perception.');
export const routeOf = (cfg: Pick<Config, 'profile_resolutions'>, role: string) =>
  cfg.profile_resolutions.find(r => r.profile === role);
export const own = (cfg: Config, role: string) => cfg.profiles.find(p => p.profile === role);
export const modelKey = (ref?: ModelRef | null) =>
  ref?.provider_id && ref.model_id ? JSON.stringify([ref.provider_id, ref.model_id]) : '';
export const describe = (ref?: ModelRef | null) => ref?.model_id ? `${ref.model_id} · ${ref.provider_id}` : '未分配';
export const backupOf = (ref?: ModelChoice | null) =>
  ref?.fallback_provider_id && ref.fallback_model_id ?
    { provider_id: ref.fallback_provider_id, model_id: ref.fallback_model_id } : null;
export const sameChoice = (a?: ModelChoice | null, b?: ModelChoice | null) =>
  modelKey(a) === modelKey(b) && modelKey(backupOf(a)) === modelKey(backupOf(b));
export const choice = (ref: ModelRef, backup?: ModelRef | null): SpeechChoice => ({
  provider_id: ref.provider_id, model_id: ref.model_id, fallback_provider_id: backup?.provider_id || null,
  fallback_model_id: backup?.model_id || null,
});
export const profile = (role: string, mode: ProfileDraftInput['mode'], ref?: SpeechChoice): ProfileDraftInput => ({
  profile: role, mode, enabled: true, ...choice(ref ?? { provider_id: '', model_id: '' }, backupOf(ref)),
});
export function groupLabel(config: Config, keys: string[]) {
  const labels = keys.map(key => config.speech_endpoints.find(e => e.key === key)?.label ?? '已移除');
  return labels.length > 2 ? `${labels[0]}等 ${labels.length} 个渠道` : labels.join('、');
}
export function sourceName(config: Config, ep: SpeechEndpoint) {
  if (ep.source === 'group') {
    const group = config.model_routing.groups.find(g => g.endpoints.includes(ep.key));
    return group ? `自选 · ${groupLabel(config, group.endpoints)}` : '自选分组';
  }
  if (ep.source === 'scene') return scenes[ep.scene];
  return own(config, speech)?.mode === 'default' ? '说话模型 · 跟随默认' : '说话模型';
}
export function source(cfg: Config, role: string) {
  const row = routeOf(cfg, role);
  const binding = own(cfg, role);
  if (role === speech && cfg.model_routing.paused) return '已暂停';
  if (cfg.memory_sources?.[role] === 'env') return '环境变量';
  if (row?.enabled === false) return '已停用';
  if (row?.fell_back) return '已回退';
  if (!row?.effective) return binding || textRoles.includes(role) ? '待配置' : '未启用';
  if (binding?.mode === 'default') return '跟随默认';
  if (binding?.mode === 'action') return '跟随行动判断';
  if (role === 'reflection' && row.follows === 'memory.extract') return '跟随记忆提炼';
  if (row.source === 'inherited' && row.follows) return '沿用 · ' + roleName(row.follows);
  if (row.source === 'legacy_fallback') return '沿用 · 说话模型';
  if (row.source === 'slot') return '沿用 · ' + (cfg.slots.find(s => s.slot === row.slot)?.label ?? '原设置');
  return '单独指定';
}
export function followsDefault(cfg: Config, role: string): boolean {
  const item = own(cfg, role);
  if (item?.enabled === false) return false;
  if (item?.mode === 'default') return true;
  const row = routeOf(cfg, role);
  if (row?.source === 'legacy_fallback') return followsDefault(cfg, speech);
  return !!(row?.source === 'inherited' && row.follows && followsDefault(cfg, row.follows));
}

export function modelOptions(config: Config, role: string, providers: ProviderDraftInput[], current?: ModelRef | null) {
  const refs = new Map<string, ModelRef>();
  const items: PickerItem[] = [];
  const add = (ref: ModelRef | null | undefined) => {
    const key = modelKey(ref);
    if (!key || !ref || refs.has(key)) return;
    const p = providers.find(p => p.provider_id === ref.provider_id);
    const capable = p && providerHasCapability(p, config.profile_capabilities?.[role] ?? 'chat');
    if (!capable && key !== modelKey(current)) return;
    refs.set(key, { provider_id: ref.provider_id, model_id: ref.model_id });
    const model = p?.models?.find(m => m.model_id === ref.model_id);
    items.push({
      id: key, label: ref.model_id, brand: ref.provider_id,
      icon: p?.kind === 'local' ? 'local' : p?.kind === 'openai_compatible' ? 'model' : 'cloud',
      disabled: !capable || !p.enabled || (p.kind === 'fake' && !config.test_mode) || model?.enabled === false,
    });
  };
  for (const p of providers) for (const model of p.models ?? []) add({ provider_id: p.provider_id, model_id: model.model_id });
  const routing = config.model_routing;
  for (const ref of [...config.profiles, ...Object.values(routing.scenes), ...routing.groups]) {
    add(ref);
    add(backupOf(ref));
  }
  for (const row of config.profile_resolutions) add(row.effective);
  add(routing.default_model);
  add(backupOf(routing.default_model));
  add(current);
  return { items, refs };
}

export interface ProviderUse {
  model: string;
  label: string;
  target: string;
  status: string;
  channels?: string[];
}

export function providerUses(cfg: Config, id: string) {
  const uses: ProviderUse[] = [];
  function add(ref: ModelRef | null | undefined, label: string, target: string, status: string, channels?: string[]) {
    if (ref?.model_id && ref.provider_id === id) uses.push({ model: ref.model_id, label, target, status, channels });
  }
  const routing = cfg.model_routing;
  add(routing.default_model, '默认模型', 'default', '默认');
  add(backupOf(routing.default_model), '默认模型的备用', 'default', '备用');
  for (const row of cfg.profile_resolutions) {
    const key = row.profile;
    const label = roleName(key);
    const primary = own(cfg, key);
    const backup = configuredFallback(cfg.profiles, key, row);
    const channels = key === speech ? cfg.speech_endpoints.filter(e => e.source === 'speech').map(e => e.label) : undefined;
    const current = modelKey(row.effective);
    add(primary, label, key, current === modelKey(primary) ? '首选 · 生效' : '首选 · 未生效', channels);
    if (current !== modelKey(primary) && current !== modelKey(backup)) {
      add(row.effective, label, key, source(cfg, key) + ' · 生效', channels);
    }
    const via = row.follows && modelKey(backup) !== modelKey(backupOf(primary)) ? '跟随' + roleName(row.follows) : '备用';
    add(backup, label + '备用', key, via + (current === modelKey(backup) ? ' · 生效' : ''));
  }
  // Even an unused legacy slot remains a binding for the server's removal check.
  for (const slot of cfg.slots) {
    if (slot.configured && !uses.some(u => u.model === slot.model_id && slot.roles.includes(u.target)))
      add(slot, slot.label + ' · 原设置', slot.roles[0] ?? 'default', '原有绑定');
  }
  const scoped = (value: SpeechChoice | undefined, name: string, target: string, channels: string[]) => {
    if (!value) return;
    add(value, name, target, routing.paused ? '已暂停' : '首选', channels);
    add(backupOf(value), name + '备用', target, '备用', channels);
  };
  for (const key of sceneKeys) scoped(routing.scenes[key], scenes[key], key,
    cfg.speech_endpoints.filter(e => e.scene === key && e.source === 'scene').map(e => e.label));
  routing.groups.forEach((g, i) => scoped(g, groupLabel(cfg, g.endpoints), 'group-' + i,
    g.endpoints.map(k => cfg.speech_endpoints.find(e => e.key === k)?.label ?? '已移除')));
  return uses;
}

export function connectionUses(cfg: Config, id: string) {
  const uses = new Map<string, Set<string>>();
  for (const { model, label } of providerUses(cfg, id)) {
    const labels = uses.get(model) ?? new Set<string>();
    labels.add(label);
    uses.set(model, labels);
  }
  return [...uses].map(([model, labels]) => `${model} · ${[...labels].join('、')}`);
}

export function readMatches(view: Config, patch: ModelPatch, preview?: ResolveResponse, before: Config = view) {
  if (!confirmsPolicy(before, patch, view)) return false;
  if (patch.test_mode !== undefined && view.test_mode !== patch.test_mode) return false;
  if (patch.log_access_denials !== undefined && view.log_access_denials !== patch.log_access_denials) return false;
  for (const p of patch.providers ?? []) {
    const read = view.providers.find(v => v.provider_id === p.provider_id);
    if (!read || !providerEquals(toProviderDraft(read), p)) return false;
  }
  for (const p of patch.profiles ?? []) {
    const read = own(view, p.profile);
    if (p.mode === 'unbound' ? !!read : !read || p.mode !== read.mode || p.enabled !== read.enabled
      || !sameChoice(p, read)) return false;
  }
  const want = patch.model_routing;
  const got = view.model_routing;
  if (want && (want.paused !== got.paused || !sameChoice(want.default_model, got.default_model)
    || (want.reflection_daily_limit ?? 0) !== (got.reflection_daily_limit ?? 0)
    || sceneKeys.some(k => !sameChoice(want.scenes[k], got.scenes[k]))
    || want.groups.length !== got.groups.length
    || want.groups.some((g, i) => !sameChoice(g, got.groups[i]) ||
      JSON.stringify(g.endpoints) !== JSON.stringify(got.groups[i]?.endpoints)))) return false;
  return !preview || (preview.profile_resolutions.every(r => {
    const read = routeOf(view, r.profile);
    return read?.source === r.source && modelKey(read.effective) === modelKey(r.effective);
  }) && preview.speech_endpoints?.every(e => {
    const read = view.speech_endpoints.find(x => x.key === e.key);
    return read?.source === e.source && modelKey(read.effective) === modelKey(e.effective);
  }));
}
