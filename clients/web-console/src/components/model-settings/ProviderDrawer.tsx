import { useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import { explainError } from '../../errors';
import { RequestFields } from './RequestFields';
import { displayCap, inheritPolicy, outputCeiling, requestIssues } from './requestPolicy';
import type { ModelRequestPolicy, ProbeResult, ProfileDraftInput, ProfileResolution, ProviderDraftInput, ProviderView, SecretStatus } from '../../types';
import { PlusIcon, RefreshIcon } from '../Icons';
import { BinaryChoice } from '../EditorControls';
import { probeAdvice, probeOutcome } from './ProviderProbes';
import {
  LimitField,
  PROVIDER_KIND_OPTIONS,
  baseUrlPlaceholder,
  configuredFallback,
  describeModelProbe,
  kindLabel,
  modelProbeBlocker,
  modelProbeLabel,
  newProviderDraft,
  providerEquals,
  providerShapeIssues,
  roleShort,
  rolesForModel,
  targetChanged,
  toProviderDraft,
} from './shared';

interface Props {
  policy?: ModelRequestPolicy;
  readOnly?: boolean;
  profiles?: ProfileDraftInput[];
  knownKinds: readonly string[] | undefined;
  providers: ProviderDraftInput[];
  provider: ProviderDraftInput | undefined;
  saved: ProviderView | undefined;
  secretStatus: SecretStatus | undefined;
  supportsCatalog: boolean;
  probe: ProbeResult | null | undefined;
  resolutions: ProfileResolution[];
  saving: boolean;
  dirtyCount: number;
  reviewLabel?: string;
  sharedUses?: string[];
  assignedModels?: ReadonlySet<string>;
  feedback?: string;
  onCreate: (provider: ProviderDraftInput) => void;
  onPatch: (providerId: string, patch: Partial<ProviderDraftInput>) => void;
  onSecretsChanged: (status: SecretStatus) => void;
  onProbe: (providerId: string) => void;
  onAssign?: () => void;
  onReview: () => void;
  onClose: () => void;
}

export function ProviderProbePill({
  probe,
  enabled,
}: {
  probe: ProbeResult | null | undefined;
  enabled?: boolean;
}) {
  let tone = 'idle';
  let label = '未探测';
  if (enabled === false) {
    label = '已停用';
  } else if (probe === null) {
    label = '探测中…';
  } else if (probe && probeOutcome(probe) === 'inconclusive') {
    label = '未确认';
  } else if (probe?.ok) {
    tone = 'ok';
    label = `${probe.latency_ms}ms · 正常`;
  } else if (probe) {
    tone = 'error';
    label = '失败';
  } else if (enabled) {
    tone = 'ok';
    label = '使用中';
  }
  return <span className="ms-probe-pill" data-tone={tone}>{label}</span>;
}

type KindOption = { value: string; label: string };

export function ProviderFields({
  provider,
  kindOptions,
  editing = false,
  showEnabledChoice = editing,
  onPatch,
}: {
  provider: ProviderDraftInput;
  kindOptions: KindOption[];
  editing?: boolean;
  showEnabledChoice?: boolean;
  onPatch: (patch: Partial<ProviderDraftInput>) => void;
}) {
  const accountId = provider.extra?.account_id;
  const supportsNativeTools = ['openai_compatible', 'local', 'chat_responses', 'anthropic'].includes(provider.kind);

  return (
    <div className="ms-drawer__fields">
      <label className="ms-field">
        <span className="ms-field__label">显示名称 / ID</span>
        <input
          className="ms-input"
          value={provider.provider_id}
          readOnly={editing}
          placeholder="例如 星辰中转"
          onChange={(event) => onPatch({ provider_id: event.target.value })}
        />
      </label>
      <label className="ms-field">
        <span className="ms-field__label">接口协议</span>
        <select className="ms-input" value={provider.kind} onChange={(event) => onPatch({ kind: event.target.value })}>
          {kindOptions.map((option) => (
            <option key={option.value} value={option.value}>{option.label}</option>
          ))}
        </select>
      </label>
      <div className="ms-drawer__connection ms-field--wide">
        <label className="ms-field">
          <span className="ms-field__label">API Base URL</span>
          <input
            className="ms-input ms-input--mono"
            value={provider.base_url ?? ''}
            inputMode="url"
            placeholder={baseUrlPlaceholder(provider.kind)}
            disabled={provider.kind === 'fake'}
            onChange={(event) => onPatch({ base_url: event.target.value || null })}
          />
        </label>
        {showEnabledChoice ? (
          <BinaryChoice label={'供应商 ' + provider.provider_id} options={['停用', '启用']}
            value={provider.enabled} onChange={(enabled) => onPatch({ enabled })} />
        ) : null}
      </div>
      {provider.kind === 'dashscope_call' && (
        <p className="ms-muted ms-field--wide">
          填入北京工作空间地址，保存密钥并启用连接。通话使用 Fun-ASR 和 Qwen 实时合成，
          无需分配普通语音模型。发布后到「对话设置 → 语音」添加声线。
        </p>
      )}
      {provider.kind === 'cloudflare_embedding' ? (
        <label className="ms-field ms-field--wide">
          <span className="ms-field__label">Cloudflare Account ID</span>
          <input
            className="ms-input ms-input--mono"
            value={typeof accountId === 'string' ? accountId : ''}
            onChange={(event) => {
              const extra = { ...provider.extra };
              const value = event.target.value;
              if (value) extra.account_id = value;
              else delete extra.account_id;
              onPatch({ extra });
            }}
          />
        </label>
      ) : null}
      {editing && supportsNativeTools ? (
        <div className="ms-drawer__switch ms-field--wide">
          <span>工具协议已接入。已授权工具将随请求发送，是否接受以端点实际响应为准。</span>
        </div>
      ) : null}
    </div>
  );
}

function ShapeHint({ provider }: { provider: ProviderDraftInput }) {
  const issues = providerShapeIssues(provider);
  return issues.length > 0 ? (
    <p className="ms-hint ms-hint--warn" role="status">发布前还差：{issues.map((issue) => issue.message).join('；')}</p>
  ) : null;
}

function CreateProviderForm({
  kindOptions,
  providers,
  onCreate,
  onClose,
}: Pick<Props, 'providers' | 'onCreate' | 'onClose'> & { kindOptions: KindOption[] }) {
  const [provider, setProvider] = useState(() => newProviderDraft(kindOptions[0]?.value ?? '', false));
  const [error, setError] = useState('');

  return (
    <form
      className="ms-drawer__surface-content"
      onSubmit={(event) => {
        event.preventDefault();
        const id = provider.provider_id.trim();
        if (!id) {
          setError('请输入供应商名称或 ID。');
          return;
        }
        if (providers.some((item) => item.provider_id === id)) {
          setError(`「${id}」已经存在。`);
          return;
        }
        const kind = provider.kind;
        const accountId = provider.extra?.account_id;
        onCreate({
          ...provider,
          provider_id: id,
          base_url: provider.base_url?.trim() || null,
          extra: kind === 'cloudflare_embedding' && typeof accountId === 'string' && accountId.trim()
            ? { account_id: accountId.trim() }
            : {},
        });
      }}
    >
      <div className="ms-drawer__body">
        <ProviderFields
          provider={provider}
          kindOptions={kindOptions}
          onPatch={(patch) => {
            setProvider((current) => ({ ...current, ...patch }));
            setError('');
          }}
        />
        <ShapeHint provider={provider} />
        {error ? <p className="ms-error-text" role="alert">{error}</p> : null}
      </div>
      <footer className="ms-drawer__foot">
        <button type="button" className="ms-btn" onClick={onClose}>取消</button>
        <button type="submit" className="ms-btn ms-btn--primary" disabled={!provider.kind}>新增供应商</button>
      </footer>
    </form>
  );
}

function EditProviderForm({
  provider,
  policy,
  kindOptions,
  saved,
  secretStatus,
  supportsCatalog,
  probe,
  resolutions,
  readOnly,
  profiles = [],
  saving,
  dirtyCount,
  reviewLabel,
  sharedUses,
  assignedModels,
  onPatch,
  onSecretsChanged,
  onProbe,
  onAssign,
  onReview,
  onClose,
}: Omit<Props, 'provider' | 'knownKinds' | 'providers' | 'onCreate'> & {
  provider: ProviderDraftInput;
  kindOptions: KindOption[];
}) {
  const [secretBusy, setSecretBusy] = useState(false);
  const [modelInput, setModelInput] = useState('');
  const [modelError, setModelError] = useState('');
  const [modelProbes, setModelProbes] = useState(new Map<string, ProbeResult | null>());
  const probeGeneration = useRef(0);
  const id = provider.provider_id;
  const patch = (change: Partial<ProviderDraftInput>) => onPatch(id, change);
  const dirty = !saved || !providerEquals(provider, toProviderDraft(saved));
  const currentProbe = saved?.kind === provider.kind && saved.base_url === provider.base_url ? probe : undefined;
  const models = provider.models ?? [];
  const modelIds = new Set(models.map((model) => model.model_id));
  const savedModelIds = new Set(saved?.models.map((model) => model.model_id));
  const discovered = currentProbe?.ok ? [...new Set(currentProbe.models)].filter((modelId) => !modelIds.has(modelId)) : [];
  const addModel = (input: string) => {
    const modelId = input.trim();
    if (!modelId || modelIds.has(modelId)) {
      setModelError(modelId ? '这个模型已经在清单里。' : '请输入模型 ID。');
      return;
    }
    patch({ models: [...models, { model_id: modelId, note: '', enabled: true }] });
    setModelInput('');
    setModelError('');
  };

  const runModelProbe = async (modelId: string) => {
    const generation = probeGeneration.current;
    setModelProbes((current) => new Map(current).set(modelId, null));
    let result: ProbeResult;
    try {
      result = await api.probeProviderModel(id, modelId);
    } catch (error) {
      result = {
        provider_id: id,
        model_id: modelId,
        ok: false,
        detail: explainError(error).reason,
        latency_ms: 0,
        models: [],
      };
    }
    if (probeGeneration.current !== generation) return;
    setModelProbes((current) => new Map(current).set(modelId, result));
  };

  return (
    <div className="ms-drawer__surface-content">
      <div className="ms-drawer__body">
        <fieldset className="ms-drawer__editor" disabled={readOnly || saving}>
          {sharedUses && sharedUses.length > 0 && <section className="ms-drawer__section">
            <h3>共用此连接</h3>
            {sharedUses.map(line => <div key={line} className="ms-hint">{line}</div>)}
            <p className="ms-hint ms-hint--warn">改地址、换密钥或停用连接会影响以上分配。只想调整一项时可新建连接。</p>
          </section>}
          <ProviderFields provider={provider} kindOptions={kindOptions} editing onPatch={patch} />
          <ShapeHint provider={provider} />

          <ProviderSecret provider={provider} saved={saved} secretStatus={secretStatus} reviewLabel={reviewLabel}
            secretBusy={secretBusy} setSecretBusy={setSecretBusy} onSecretsChanged={status => {
              probeGeneration.current += 1;
              setModelProbes(new Map());
              onSecretsChanged(status);
            }} />

          <section className="ms-drawer__section" aria-label="连通性与模型发现">
            <div className="ms-drawer__section-head">
              <button
                type="button"
                className="ms-btn ms-btn--sm"
                disabled={dirty || !supportsCatalog || secretBusy || probe === null}
                onClick={() => onProbe(id)}
              >
                <RefreshIcon size={13} /> 探测连通并拉取模型列表
              </button>
              <span role="status"><ProviderProbePill probe={currentProbe} /></span>
            </div>
            {dirty ? <p className="ms-hint">{reviewLabel ? '保存连接后可以测试新地址。' : '发布供应商配置后即可探测新端点。'}</p> : null}
            {!dirty && !supportsCatalog ? <p className="ms-hint">此协议的模型请手动添加，可逐个测试已保存的模型。</p> : null}
            {currentProbe && !currentProbe.ok ? <p className="ms-hint ms-hint--warn">{probeAdvice(currentProbe)}</p> : null}
            {discovered.length > 0 ? (
              <div className="ms-found__items" aria-label="探测发现的模型">
                {discovered.map((modelId) => (
                  <button type="button" className="ms-found__chip" key={modelId} onClick={() => addModel(modelId)}>
                    + {modelId}
                  </button>
                ))}
              </div>
            ) : null}
          </section>

          <section className="ms-drawer__section" aria-labelledby="ms-drawer-models-title">
            <h3 id="ms-drawer-models-title">模型清单</h3>
            {models.length === 0 ? <p className="ms-muted">暂无模型。</p> : null}
            <ul className="ms-drawer__models">
              {models.map((model) => {
                const modelId = model.model_id;
                const bound = rolesForModel(resolutions, id, modelId);
                const fallbacks = resolutions.filter((item) => {
                  const fallback = configuredFallback(profiles, item.profile, item);
                  return fallback?.provider_id === id && fallback.model_id === modelId;
                });
                const tested = modelProbes.get(modelId);
                const assigned = assignedModels?.has(modelId) ?? (bound.length + fallbacks.length > 0);
                const result = tested ? describeModelProbe(tested) : null;
                const blocker = modelProbeBlocker({ published: savedModelIds.has(modelId), dirty, probing: tested === null });
                return (
                  <li className="ms-drawer-model" key={modelId}>
                    <div className="ms-drawer-model__identity">
                      <code>{modelId}</code>
                      {bound.length + fallbacks.length > 0 ? (
                        <div className="ms-drawer-model__roles">
                          {bound.map((binding) => <span className="ms-rolechip" key={binding.profile}>{roleShort(binding.profile)}</span>)}
                          {fallbacks.map(({ profile }) => <span className="ms-rolechip" key={`fallback-${profile}`}>{roleShort(profile)}回退</span>)}
                        </div>
                      ) : null}
                    </div>
                    <div className="ms-drawer-model__actions">
                      <button
                        type="button"
                        className="ms-btn ms-btn--sm"
                        aria-label={`测试模型 ${modelId}`}
                        disabled={blocker !== null || secretBusy}
                        onClick={() => void runModelProbe(modelId)}
                      >
                        {modelProbeLabel(tested === null, blocker)}
                      </button>
                      <BinaryChoice
                        label={'模型 ' + modelId}
                        options={['停用', '启用']}
                        value={model.enabled}
                        onChange={(enabled) => patch({ models: models.map((item) => item.model_id === modelId ? { ...item, enabled } : item) })}
                      />
                      <button
                        type="button"
                        className="ms-btn ms-btn--sm"
                        aria-label={`移除模型 ${modelId}`}
                        disabled={assigned}
                        title={assigned ? '请先更换或解除分配' : undefined}
                        onClick={() => patch({ models: models.filter((item) => item.model_id !== modelId) })}
                      >
                        移除
                      </button>
                    </div>
                    {result && !dirty ? (
                      <p className={`ms-model__probe-result ms-model__probe-result--${result.status}`} role="status">
                        {result.text}
                      </p>
                    ) : null}
                  </li>
                );
              })}
            </ul>
            <form className="ms-drawer__inline" onSubmit={(event) => { event.preventDefault(); addModel(modelInput); }}>
              <input
                className="ms-input ms-input--mono"
                aria-label="手动输入模型 ID"
                placeholder="手动输入模型 ID"
                value={modelInput}
                onChange={(event) => { setModelInput(event.target.value); setModelError(''); }}
              />
              <button type="submit" className="ms-btn ms-btn--sm"><PlusIcon size={14} /> 添加模型</button>
            </form>
            {modelError ? <p className="ms-error-text" role="alert">{modelError}</p> : null}
          </section>

          <ProviderLimits provider={provider} policy={policy} patch={patch} />
        </fieldset>
      </div>
      <footer className="ms-drawer__foot">
        <button type="button" className="ms-btn" disabled={saving} onClick={onClose}>关闭</button>
        {!readOnly && onAssign && provider.enabled && provider.capabilities?.length && models.some((item) => item.enabled) ? (
          <button type="button" className="ms-btn" disabled={saving || secretBusy} onClick={onAssign}>
            分配职责
          </button>
        ) : null}
        <button
          type="button"
          className="ms-btn ms-btn--primary"
          disabled={readOnly || saving || secretBusy || dirtyCount === 0}
          onClick={onReview}
        >
          {reviewLabel ?? '核对改动'}
        </button>
      </footer>
    </div>
  );
}

export function ProviderSecret({
  provider, saved, secretStatus, reviewLabel, secretBusy, setSecretBusy, confirmSave, onSecretsChanged,
}: Pick<Props, 'saved' | 'secretStatus' | 'reviewLabel' | 'onSecretsChanged'> & {
  provider: ProviderDraftInput;
  secretBusy: boolean;
  setSecretBusy: (busy: boolean) => void;
  confirmSave?: boolean;
}) {
  const id = provider.provider_id;
  const [secretInput, setSecretInput] = useState('');
  const [secretError, setSecretError] = useState('');
  const hasSecret = secretStatus?.has_secret ?? saved?.has_secret;
  const secretLast4 = secretStatus ? secretStatus.last4 : saved?.secret_last4;
  const pendingTarget = Boolean(saved && targetChanged(provider, saved));
  useEffect(() => {
    if (pendingTarget) setSecretInput('');
  }, [pendingTarget]);

  const changeSecret = async (mode: 'save' | 'delete') => {
    const secret = secretInput.trim();
    if (pendingTarget || secretBusy) return;
    if (mode === 'save' && (!secret || (confirmSave && !window.confirm('密钥会立即生效，确认保存？')))) return;
    if (mode === 'delete' && !window.confirm(`清除「${id}」的密钥？`)) return;
    setSecretError('');
    setSecretBusy(true);
    try {
      const status = mode === 'save' ? await api.setSecret(id, secret) : await api.deleteSecret(id);
      setSecretInput('');
      await onSecretsChanged(status);
    } catch {
      setSecretError(mode === 'save' ? '密钥保存失败，请重试。' : '密钥清除失败，请重试。');
    } finally {
      setSecretBusy(false);
    }
  };

  return (
    <section className="ms-drawer__section" aria-labelledby="ms-drawer-key-title">
      <div className="ms-drawer__section-head">
        <h3 id="ms-drawer-key-title">API Key</h3>
        <span className="ms-muted" role="status">
          {hasSecret ? <>已保存 · <code>••••{secretLast4}</code></> : '未保存密钥'}
        </span>
      </div>
      {confirmSave && <p className="ms-hint">密钥单独保存，立即生效。放弃其他改动不会撤销。</p>}
      {pendingTarget ? (
        <p className="ms-hint ms-hint--warn">{reviewLabel ? '新地址会沿用现有密钥。请确认地址可信，或新增连接。' : '连接改动尚未发布。若新地址使用不同密钥，请新增供应商，避免替换当前连接的密钥。'}</p>
      ) : null}
      <div className="ms-drawer__inline">
        <input
          className="ms-input"
          type="password"
          autoComplete="new-password"
          aria-label="新 API Key"
          placeholder="输入新密钥"
          value={secretInput}
          disabled={secretBusy || pendingTarget}
          onChange={(event) => setSecretInput(event.target.value)}
        />
        <button type="button" className="ms-btn ms-btn--sm" disabled={secretBusy || pendingTarget || !secretInput.trim()} onClick={() => void changeSecret('save')}>
          保存密钥
        </button>
        <button type="button" className="ms-btn ms-btn--sm" disabled={secretBusy || pendingTarget || !hasSecret} onClick={() => void changeSecret('delete')}>
          清除密钥
        </button>
      </div>
      {secretError ? <p className="ms-error-text" role="alert">{secretError}</p> : null}
    </section>
  );
}

export function ProviderLimits({ provider, patch, policy }: {
  provider: ProviderDraftInput;
  policy?: ModelRequestPolicy;
  patch: (change: Partial<ProviderDraftInput>) => void;
}) {
  const custom = useRef<ModelRequestPolicy | undefined>(undefined);
  if (policy && provider.request_mode) {
    const override = provider.request_mode === 'custom';
    const value = {
      first_response_seconds: provider.first_response_seconds ?? policy.first_response_seconds,
      timeout_seconds: provider.timeout_seconds,
      max_output_tokens: provider.max_output_tokens,
      daily_token_limit: provider.daily_token_limit,
    };
    const errors = requestIssues(value);
    const ceiling = outputCeiling(provider, policy);
    return <details className="ms-drawer__advanced rp-connection">
      <summary>请求设置 · {override ? '单独设置' : '跟随全局'}</summary>
      <BinaryChoice label="供应商请求设置" options={['跟随全局', '单独设置']} value={override}
        onChange={enabled => {
          if (!enabled) custom.current = value;
          patch(enabled ? { ...(custom.current ?? inheritPolicy(policy)), request_mode: 'custom' } : inheritPolicy(policy));
        }} />
      {override ? <RequestFields value={value} change={patch} local /> :
        <p>首次有效响应 {value.first_response_seconds} 秒，整体请求 {value.timeout_seconds} 秒。</p>}
      {errors.length ? <p className="lx-warn" role="alert">{errors.join('。')}</p> :
        <p>单次输出上限 {displayCap(ceiling)}，每日共享额度 {displayCap(policy.daily_token_limit)}。</p>}
    </details>;
  }
  return (
    <details className="ms-drawer__advanced">
      <summary>高级参数（超时与额度）</summary>
      <div className="ms-drawer__fields">
        <label className="ms-field ms-field--wide">
          <span className="ms-field__label">超时（秒）</span>
          <input
            className="ms-input"
            type="number"
            min={1}
            max={600}
            value={provider.timeout_seconds}
            onChange={(event) => patch({ timeout_seconds: Number.parseFloat(event.target.value) || 60 })}
          />
        </label>
        <LimitField label="单次输出上限（tokens）" value={provider.max_output_tokens} onChange={(max_output_tokens) => patch({ max_output_tokens })} />
        <LimitField label="日限额（tokens）" value={provider.daily_token_limit} onChange={(daily_token_limit) => patch({ daily_token_limit })} />
      </div>
      <p className="ms-hint">额度填 -1 或留空表示不限制。</p>
    </details>
  );
}

export function protocolOptions(knownKinds?: readonly string[], provider?: ProviderDraftInput) {
  const kindOptions: KindOption[] = PROVIDER_KIND_OPTIONS.filter(
    (option) => !knownKinds?.length || knownKinds.includes(option.value),
  );
  if (provider && !kindOptions.some((option) => option.value === provider.kind)) {
    kindOptions.push({ value: provider.kind, label: kindLabel(provider.kind) });
  }
  return kindOptions;
}

export function ProviderDrawer({ knownKinds, providers, provider, onCreate, ...props }: Props) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const providerId = provider?.provider_id;
  const kindOptions = protocolOptions(knownKinds, provider);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const trigger = document.activeElement;
    dialog.showModal();
    return () => {
      dialog.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, []);

  useEffect(() => {
    // 创建后切到编辑面板时，原提交按钮已经移除。
    if (providerId !== undefined) closeRef.current?.focus();
  }, [providerId]);

  const close = () => {
    if (!props.saving) props.onClose();
  };

  return (
    <dialog
      ref={dialogRef}
      className="ms-drawer"
      aria-labelledby="ms-drawer-title"
      aria-describedby="ms-drawer-desc"
      onCancel={(event) => { event.preventDefault(); close(); }}
      onClick={(event) => { if (event.target === event.currentTarget) close(); }}
    >
      <div className="ms-drawer__surface">
        <header className="ms-drawer__head">
          <div>
            {props.feedback && <p className="ms-error-text" role="alert">{props.feedback}</p>}
            <h2 id="ms-drawer-title">{provider ? `配置供应商 · ${provider.provider_id}` : '新增供应商'}</h2>
            <p id="ms-drawer-desc">
              {props.readOnly ? '仅所有者可修改和测试供应商。' : provider ? props.reviewLabel ? '密钥单独保存，立即生效。' : '密钥单独保存，立即生效。连接和模型清单随草稿发布。' : '选择接口协议并填写供应商的连接信息。'}
            </p>
          </div>
          <button ref={closeRef} type="button" className="ms-icon-btn ms-drawer__close" aria-label="关闭供应商配置" disabled={props.saving} onClick={close}>×</button>
        </header>
        {provider ? (
          <EditProviderForm key={provider.provider_id} provider={provider} kindOptions={kindOptions} {...props} />
        ) : (
          <CreateProviderForm kindOptions={kindOptions} providers={providers} onCreate={onCreate} onClose={close} />
        )}
      </div>
    </dialog>
  );
}
