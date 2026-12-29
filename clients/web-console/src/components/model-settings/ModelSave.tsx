import { useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { explainError } from '../../errors';
import type { ModelChoice, ModelPatch, ProfileDraftInput, ProfileResolution, ResolveResponse } from '../../types';
import { backupOf, choice, describe, modelKey, own, readMatches, roleName, routeOf, sameChoice, sceneKeys, scenes, speech, type Config } from './distribution';
import { confirmsPolicy, policyChanges } from './requestPolicy';
import { configuredFallback, modelsEqual, targetChanged } from './shared';

export function isDistribution(config: Awaited<ReturnType<typeof api.settingsConfig>>): config is Config {
  return !!config.model_routing && Array.isArray(config.speech_endpoints);
}

interface SaveProps {
  config: Config;
  patch: ModelPatch | null;
  saving: boolean;
  setSaving: (value: boolean) => void;
  cancel: () => void;
  saved: (next: Config) => void;
  preserve: string[];
  setPreserve: (roles: string[]) => void;
}

function roleChoice(profiles: ProfileDraftInput[], row: ProfileResolution | undefined, defaults: ModelChoice | null) {
  if (!row) return null;
  const primary = row.effective ?? profiles.find(p => p.profile === row.profile);
  return primary && choice(primary, configuredFallback(profiles, row.profile, row, backupOf(defaults)));
}

function impact(config: Config, preview: ResolveResponse, patch: ModelPatch) {
  const changes = patch.request_policy && config.request_policy
    ? policyChanges(config.request_policy, patch.request_policy) : [];
  const warnings = new Set<string>();
  const affected = new Set<string>();
  const indirect: string[] = [];
  const direct = new Set(patch.profiles?.map(p => p.profile));
  const roles = new Set<string>();
  const next = patch.model_routing;
  function backupChange(label: string, before?: ModelChoice | null, after?: ModelChoice | null) {
    const old = backupOf(before);
    const value = backupOf(after);
    const changed = modelKey(old) !== modelKey(value);
    if (changed) changes.push(label + (value ? ' · 备用模型 ' + describe(value) : '将移除原备用 · ' + describe(old)));
    if (value && after && after.provider_id !== value.provider_id && (changed || before?.provider_id !== after.provider_id))
      warnings.add('重试时，请求内容可能发往另一条连接。');
  }
  const profiles = [...(patch.profiles ?? []), ...config.profiles.filter(p => !direct.has(p.profile))];
  for (const item of patch.profiles ?? []) {
    // 首次设置默认模型时，跟随项共用下方的备用变更提示。
    if (!config.model_routing.default_model && next?.default_model && (item.mode === 'default' || item.mode === 'action')) continue;
    backupChange(roleName(item.profile),
      roleChoice(config.profiles, routeOf(config, item.profile), config.model_routing.default_model),
      roleChoice(profiles, routeOf(preview, item.profile), (next ?? config.model_routing).default_model));
  }
  if (next) {
    backupChange('默认模型', config.model_routing.default_model, next.default_model);
    for (const key of sceneKeys) {
      const old = config.model_routing.scenes[key];
      const ref = next.scenes[key];
      if (modelKey(old) !== modelKey(ref))
        changes.push(scenes[key] + (ref ? ' · ' + describe(ref) : ' · 恢复跟随说话模型'));
      backupChange(scenes[key], old, ref);
    }
    if (next.groups.length >= config.model_routing.groups.length) {
      next.groups.forEach((group, i) => backupChange('自选分组', config.model_routing.groups[i], group));
    }
  }
  if (next && modelKey(config.model_routing.default_model) !== modelKey(next.default_model))
    changes.push('默认模型 · ' + describe(next.default_model));
  if (next && next.paused !== config.model_routing.paused)
    changes.push(next.paused ? '所有场景暂停发言，保留原分配' : '恢复所有场景的发言分配');
  if (next && next.reflection_daily_limit !== config.model_routing.reflection_daily_limit)
    changes.push(`事后反思 · 每天最多额外请求 ${next.reflection_daily_limit ?? 0} 次`);
  if (patch.log_access_denials !== undefined) changes.push(patch.log_access_denials ? '记录被拒绝的接入请求' : '不再记录被拒绝的接入请求');
  if (patch.test_mode !== undefined) changes.push(patch.test_mode ? '开启测试模式' : '关闭测试模式');
  for (const row of preview.profile_resolutions) {
    const key = row.profile;
    const before = routeOf(config, key);
    const label = roleName(key);
    if (!before) continue;
    const linkChanged = row.follows !== before.follows || row.source !== before.source;
    if (modelKey(row.effective) !== modelKey(before.effective) || (linkChanged && !direct.has(key))) {
      affected.add(key);
      const changedProvider = patch.providers?.find(p => p.provider_id === before.effective?.provider_id);
      const canKeep = !changedProvider || (changedProvider.enabled &&
        !changedProvider.models?.some(m => m.model_id === before.effective?.model_id && !m.enabled));
      if (canKeep && before.effective && !direct.has(key) && direct.size && own(config, key)?.mode !== 'default')
        indirect.push(key);
      changes.push(linkChanged && row.follows ?
        label + ' · 跟随' + roleName(row.follows) + ' · ' + describe(row.effective)
        : label + '　' + describe(before.effective) + ' → ' + describe(row.effective));
      if (row.effective && before.effective?.provider_id !== row.effective.provider_id)
        roles.add(row.effective.provider_id);
    } else if (direct.has(key)) {
      const item = patch.profiles?.find(p => p.profile === key);
      const mode = item?.mode;
      const name = !item?.enabled ? '停用' : mode === 'default' ? '跟随默认' : mode === 'action' ? '跟随行动判断'
        : mode === 'slot' && key === 'reflection' ? '跟随记忆提炼'
        : mode === 'unbound' ? '解除网页绑定' : mode === 'fixed' ? '单独指定' : '沿用原设置';
      changes.push(`${label} · ${name}${row.effective ? ' · ' + describe(row.effective) : ''}`);
    }
    if (direct.has(key) && preview.memory_sources?.[key] === 'env') warnings.add('解除后，环境变量仍会提供' + label + '服务。');
    if (row.enabled && !row.effective && (direct.has(key) || affected.has(key)) && row.reason
      && !patch.profiles?.some(p => p.profile === key && p.mode === 'unbound')) warnings.add(row.reason);
  }
  for (const row of preview.speech_endpoints ?? []) {
    const before = config.speech_endpoints.find(e => e.key === row.key);
    if (!before || (modelKey(before.effective) === modelKey(row.effective) && before.source === row.source)) continue;
    const name = row.source === 'group' ? '自选分组' : row.source === 'scene' ? '按场景' : '跟随说话模型';
    if (row.source !== 'speech' || !affected.has(speech) || before.source !== 'speech')
      changes.push(`${row.label} · ${preview.model_routing?.paused ? '暂停发言' : name + ' · ' + describe(row.effective)}`);
    if (row.effective && row.effective.provider_id !== before.effective?.provider_id) roles.add(row.effective.provider_id);
    affected.add(speech);
  }
  for (const p of patch.providers ?? []) {
    const before = config.providers.find(x => x.provider_id === p.provider_id);
    changes.push(`${before ? '更新' : '新增'}连接 · ${p.provider_id} · ${p.enabled ? '启用' : '停用'}`);
    if (before?.has_secret && targetChanged(p, before)) warnings.add('新地址会沿用现有密钥，请确认地址可信。');
  }
  if (roles.size) warnings.add('使用新连接 · ' + [...roles].join('、'));
  if (affected.has(speech) && ['perception.vision', 'perception.video'].some(
    key => !routeOf(preview, key)?.effective)) warnings.add('未单独配置图片或视频理解时，原件可能交给新的对话模型。');
  if (affected.has(speech) || direct.has('life.action')) warnings.add('判断和正文分开生成时，私聊可能多一次请求。');
  return { changes, warnings: [...warnings], indirect };
}

export function ModelSave({ config, patch, saving, setSaving, cancel, saved, preserve, setPreserve }: SaveProps) {
  const [result, setResult] = useState<{ key: string; data?: ResolveResponse; error?: string }>();
  const [retry, setRetry] = useState(0);
  const [error, setError] = useState('');
  const [verify, setVerify] = useState<{ revision?: number }>();
  const lock = useRef(false);
  const key = JSON.stringify([config.revision, patch, retry]);
  useEffect(() => {
    setError('');
    setVerify(undefined);
    if (!patch) return;
    let active = true;
    const timer = setTimeout(async () => {
      try {
        const data = await api.settingsResolve(patch);
        if (!active) return;
        const complete = data.speech_endpoints && data.model_routing &&
          (!patch.model_routing || sameChoice(patch.model_routing.default_model, data.model_routing.default_model)) &&
          (patch.model_routing?.reflection_daily_limit === undefined ||
            patch.model_routing.reflection_daily_limit === data.model_routing.reflection_daily_limit) &&
          config.profile_resolutions.every(row => routeOf(data, row.profile)) &&
          config.speech_endpoints.every(e => !e.available || data.speech_endpoints?.some(x => x.key === e.key));
        const validLimits = (patch.providers ?? []).every(provider => {
          if (!provider.models?.some(m => m.context_window_tokens !== undefined || m.max_output_tokens !== undefined)) return true;
          const proposed = data.providers?.find(p => p.provider_id === provider.provider_id);
          return !!proposed && modelsEqual(proposed.models, provider.models) &&
            (proposed.max_output_tokens ?? null) === (provider.max_output_tokens ?? null);
        });
        if (data.revision !== config.revision) setResult({ key, error: '配置已更新，请重新读取后再选择。' });
        else if (!confirmsPolicy(config, patch, data)) setResult({ key, error: '服务端未确认请求设置，请重新读取并核对生效值。' });
        else if (!validLimits) setResult({ key, error: '服务端未确认型号参数，请核对版本及设置后重试。' });
        else if (!complete) setResult({ key, error: '分配预览不完整，请重新预览。' });
        else setResult({ key, data });
      } catch {
        if (active) setResult({ key, error: '暂时无法预览，请检查连接后重试。' });
      }
    }, 150);
    return () => { active = false; clearTimeout(timer); };
  }, [key]);
  const preview = result?.key === key ? result.data : undefined;
  const details = patch && preview && impact(config, preview, patch);

  async function submit() {
    if (!preview || !patch || lock.current) return;
    lock.current = true;
    setSaving(true);
    setError('');
    let expected = verify?.revision;
    try {
      if (!verify) {
        try {
          const response = await api.saveModels({ ...patch, expected_revision: config.revision });
          expected = response.published_revision;
        } catch (err) {
          if (err instanceof ApiError && err.status >= 400 && err.status < 500) {
            setError(err.status === 409 ? '配置已更新，请重新读取后再选择。'
              : err.detail || err.message || explainError(err).reason);
            return;
          }
        }
      }
      const read = await api.settingsConfig();
      if (isDistribution(read) && read.revision > config.revision
        && (expected === undefined || expected === read.revision) && readMatches(read, patch, preview, config)) {
        saved(read);
      } else if (read.revision === config.revision && expected === undefined) {
        setVerify(undefined);
        setError('当前仍是原设置，可检查连接后重试。');
      } else {
        setVerify({ revision: expected });
        setError('当前配置与预览不一致，请重新读取核对。');
      }
    } catch {
      setVerify({ revision: expected });
      setError('未能确认保存结果，请先核对当前设置。');
    } finally {
      lock.current = false;
      setSaving(false);
    }
  }

  return <>
    {patch && !details && <div className="lx-note" role="status">
      {result?.key === key && result.error ? <>{result.error}
        <button onClick={() => setRetry(r => r + 1)}>重新预览</button></> : '正在核对影响…'}
    </div>}
    {details && (details.changes.length + details.warnings.length + preserve.length > 0) && <div className="lx-impact">
      {details.changes.map(line => <div key={line}>{line}</div>)}
      {[...new Set([...preserve, ...details.indirect])].map(role =>
        <label className="lx-toggle" key={role}>
          <input type="checkbox" checked={preserve.includes(role)}
            onChange={e => setPreserve(e.target.checked ? [...preserve, role] : preserve.filter(k => k !== role))} />
          保留{roleName(role)}原模型并改为单独指定
        </label>)}
      {details.warnings.map(line => <div className="lx-warn" key={line}>{line}</div>)}
    </div>}
    {error && <div className="lx-warn" role="alert">{error}</div>}
    <div className="lx-actions">
      <button type="button" disabled={saving} onClick={cancel}>取消</button>
      <button type="button" className="lx-solid" disabled={!patch || !preview || saving}
        onClick={() => void submit()}>{saving ? '核对中…' : verify ? '核对保存结果' : '保存'}</button>
    </div>
  </>;
}
