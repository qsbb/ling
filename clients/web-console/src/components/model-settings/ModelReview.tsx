import type { ReactNode } from 'react';
import type {
  MemorySource, ProfileDraftInput, ProfileResolution, ProviderDraftInput,
  ResolveResponse, SettingsConfig, SlotDraftInput,
} from '../../types';
import {
  configuredFallback, extraEquals, fallbackWarning, modelsEqual, profileEquals, providerEquals, resolutionChanged,
  roleLabel, slotLabel, visibleRoleKeys,
} from './shared';

interface ModelDraft {
  providers: ProviderDraftInput[];
  profiles: ProfileDraftInput[];
  slots: SlotDraftInput[];
  testMode: boolean;
  logDenials: boolean;
}

function modelLabel(value: { provider_id: string; model_id: string } | null | undefined) {
  return value?.provider_id && value.model_id ? `${value.provider_id} / ${value.model_id}` : '未设置';
}

// 变更计数和发布清单共用一份差异。密钥单独保存，此处只显示供应商字段名。
export function modelChanges(base: ModelDraft, draft: ModelDraft) {
  const profiles = new Set<string>();
  const connections = new Set<string>();
  const details: { label: string; value: string; slot?: boolean }[] = [];
  for (const item of draft.profiles) {
    const prev = base.profiles.find((p) => p.profile === item.profile);
    if (!prev || !profileEquals(item, prev)) profiles.add(item.profile);
  }
  for (const slot of draft.slots) {
    const prev = base.slots.find((s) => s.slot === slot.slot);
    if ((prev?.provider_id ?? '') !== slot.provider_id || (prev?.model_id ?? '') !== slot.model_id) {
      details.push({ label: slot.slot, value: `${modelLabel(prev)} → ${modelLabel(slot)}`, slot: true });
    }
  }
  for (const provider of draft.providers) {
    const id = provider.provider_id;
    const prev = base.providers.find((p) => p.provider_id === id);
    if (prev && providerEquals(provider, prev)) continue;
    const fields: string[] = [];
    if (!prev) {
      fields.push('新增供应商');
    } else {
      if (prev.enabled !== provider.enabled) fields.push(provider.enabled ? '启用' : '停用');
      if (prev.kind !== provider.kind || prev.base_url !== provider.base_url || !extraEquals(prev.extra, provider.extra)) {
        fields.push('连接与协议');
        connections.add(id);
      }
      if (!modelsEqual(prev.models, provider.models)) fields.push('模型清单');
      if (prev.request_mode !== provider.request_mode) fields.push(provider.request_mode === 'custom' ? '单独设置' : '跟随全局');
      if (prev.first_response_seconds !== provider.first_response_seconds) fields.push('首次响应');
      if (prev.timeout_seconds !== provider.timeout_seconds) fields.push('整体请求时间');
      if (prev.max_output_tokens !== provider.max_output_tokens) fields.push('输出上限');
      if (prev.daily_token_limit !== provider.daily_token_limit) fields.push('每日额度');
    }
    details.push({ label: `供应商 · ${id}`, value: fields.join('、') || '修改配置' });
  }
  if (base.testMode !== draft.testMode) details.push({ label: '测试模式', value: draft.testMode ? '开启' : '关闭' });
  const routeDirty = details.length + profiles.size > 0;
  if (base.logDenials !== draft.logDenials) {
    details.push({ label: '入站拒绝日志', value: draft.logDenials ? '开启' : '关闭' });
  }
  return { profiles, connections, details, routeDirty, count: details.length + profiles.size, base, draft };
}

function describe(res: ProfileResolution | undefined, source: MemorySource | undefined) {
  if (source === 'env') return '环境变量';
  if (!res) return '无解析结果';
  if (!res.enabled) return '已停用';
  if (!res.effective) return '不可用';
  const model = modelLabel(res.effective);
  if (res.source === 'inherited' && res.follows) return `${model} · 跟随${roleLabel(res.follows)}`;
  if (res.source === 'legacy_fallback') return `${model} · 借用日常对话`;
  if (res.fell_back) return `${model} · 已回退`;
  return `${model} · ${res.source === 'explicit' ? '单独指定' : '跟随默认'}`;
}

export function ModelReview({ config, changes, preview, children }: {
  children: ReactNode;
  config: SettingsConfig;
  changes: ReturnType<typeof modelChanges>;
  preview: ResolveResponse | null | undefined;
}) {
  const before = new Map(config.profile_resolutions?.map((r) => [r.profile, r]));
  const after = new Map(preview?.profile_resolutions.map((r) => [r.profile, r]));
  const ready = !changes.routeDirty || Boolean(preview);
  const impacts = ready ? visibleRoleKeys(config.known_profiles).flatMap((key) => {
    const old = before.get(key);
    const next = changes.routeDirty ? after.get(key) : old;
    const source = config.memory_sources?.[key];
    const nextSource = preview?.memory_sources ? preview.memory_sources[key] : source;
    const previousFallback = configuredFallback(config.profiles, key, old);
    const fallback = configuredFallback(changes.draft.profiles, key, next);
    const previousWarning = fallbackWarning(key, previousFallback, old?.effective ?? null, changes.base.providers, changes.base.testMode);
    const warning = fallbackWarning(key, fallback, next?.effective ?? null, changes.draft.providers, changes.draft.testMode);
    const fallbackChanged = previousWarning !== warning || previousFallback?.provider_id !== fallback?.provider_id
      || previousFallback?.model_id !== fallback?.model_id;
    const connection = changes.connections.has(next?.effective?.provider_id ?? '')
      || changes.connections.has(fallback?.provider_id ?? '');
    const direct = changes.profiles.has(key);
    if (!direct && !connection && !fallbackChanged && !resolutionChanged(next, old) && source === nextSource) return [];
    const kind = connection ? '连接变更' : direct ? '直接修改' : '联动变化';
    return [(
      <li key={key} data-impact={key}>
        <strong>{roleLabel(key)} <small>{kind}</small></strong>
        <span>
          {describe(old, source)}
          {previousFallback || fallbackChanged ? <span className="ms-review__backup">回退 · {modelLabel(previousFallback)}{previousWarning ? `（${previousWarning}）` : ''}</span> : null}
        </span>
        <span aria-hidden="true">→</span>
        <span>
          {describe(next, nextSource)}
          {fallback || fallbackChanged ? <span className="ms-review__backup">回退 · {modelLabel(fallback)}{warning ? `（${warning}）` : ''}</span> : null}
        </span>
      </li>
    )];
  }) : [];
  return (
    <section className="ms-review" aria-label="本次改动">
      <h2>本次改动</h2>
      {changes.details.length > 0 ? (
        <ul className="ms-review__details">
          {changes.details.map(({ label, value, slot }) => (
            <li key={label}>
              <strong>{slot ? `默认槽位 · ${slotLabel(config.slots, label)}` : label}</strong>
              <span>{value}</span>
            </li>
          ))}
        </ul>
      ) : null}
      {!ready ? (
        <p className="ms-muted">{preview === null ? '无法确认影响范围，请重新预览。' : '正在核对受影响的职责…'}</p>
      ) : impacts.length > 0 ? (
        <>
          <p className="ms-muted">已发布 → 本次生效后</p>
          <ul className="ms-review__impacts">{impacts}</ul>
        </>
      ) : <p className="ms-muted">各职责使用的模型不变。</p>}
      <div className="ms-review__actions">{children}</div>
    </section>
  );
}
