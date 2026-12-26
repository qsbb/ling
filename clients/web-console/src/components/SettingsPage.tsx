import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { navigate, onNavigationAttempt, useLocationHref } from '../route';
import { PageTabs, PageTabPanel } from './PageTabs';
import { modelChanges, ModelReview } from './model-settings/ModelReview';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { formatSessionTime } from '../format';
import type {
  ModelHealthResponse,
  ProbeResult,
  ProfileDraftInput,
  ProviderDraftInput,
  QuickConfigPreview,
  ResolveResponse,
  SecretStatus,
  SettingsConfig,
  SlotDraftInput,
  ValidationIssue,
} from '../types';
import { AlertIcon, ArrowLeftIcon, PlusIcon, RefreshIcon } from './Icons';
import { VideoModeSection } from './model-settings/VideoModeSection';
import { ProviderDrawer, ProviderProbePill } from './model-settings/ProviderDrawer';
import { probeOutcome } from './model-settings/ProviderProbes';
import { RolesPanel } from './model-settings/RolesPanel';
import {
  MessageBanner,
  MsSwitch,
  kindLabel,
  catalogCapabilities,
  missingProfile,
  providerGlyph,
  roleBadgeState,
  toProfileDraft,
  targetChanged,
  toProviderDraft,
  visibleRoleKeys,
  type PanelMessage,
} from './model-settings/shared';
import '../model-settings.css';
import { ModelDistribution } from './model-settings/ModelDistribution';
import { cacheRate, usageTotal } from './model-settings/DailyUsage';
import { isDistribution } from './model-settings/ModelSave';

interface SettingsPageProps {
  owner: boolean;
  onBack: () => void;
  onTestMode: (value: boolean) => void;
}

type DrawerTarget = { mode: 'create' } | { mode: 'edit'; providerId: string };

const MODEL_TABS = [
  { key: 'providers', label: '供应商与模型', testid: 'model-providers' },
  { key: 'profiles', label: '职责与生成', testid: 'model-profiles' },
  { key: 'history', label: '发布与回滚', testid: 'model-history' },
] as const;
type ModelTab = (typeof MODEL_TABS)[number]['key'];

const PROVIDER_FILTERS = [
  { label: '全部', capabilities: [] },
  { label: '对话', capabilities: ['chat'] },
  { label: '记忆', capabilities: ['embed', 'rerank'] },
  { label: '语音', capabilities: ['asr', 'tts', 'voice_call'] },
] as const;

function blockingErrors(issues: ValidationIssue[]): ValidationIssue[] {
  return issues.filter((issue) => (issue.severity ?? 'error') === 'error');
}

export function SettingsPage({ owner, onBack, onTestMode }: SettingsPageProps) {
  const [config, setConfig] = useState<SettingsConfig | null>(null);
  const [health, setHealth] = useState<ModelHealthResponse | null>(null);
  const [daily, setDaily] = useState<Awaited<ReturnType<typeof api.settingsUsage>> | null>(null);
  const usage = daily?.usage ?? {};
  const profileUsage = daily?.profile_usage ?? null;
  const loadUsage = useCallback(async () => {
    // 用量不可用时仍可打开和修改配置。
    setDaily(await api.settingsUsage().catch(() => null));
  }, []);
  const [providers, setProviders] = useState<ProviderDraftInput[]>([]);
  const [profiles, setProfiles] = useState<ProfileDraftInput[]>([]);
  const [slots, setSlots] = useState<SlotDraftInput[]>([]);
  const [quickConfig, setQuickConfig] = useState<QuickConfigPreview | null>(null);
  const [quickConfigBusy, setQuickConfigBusy] = useState(false);
  const href = useLocationHref();
  const requestedTab = new URLSearchParams(href.split('?')[1]).get('tab');
  const [testMode, setTestMode] = useState(false);
  const [logDenials, setLogDenials] = useState(true);
  const [filter, setFilter] = useState<(typeof PROVIDER_FILTERS)[number]>(PROVIDER_FILTERS[0]);
  const [drawer, setDrawer] = useState<DrawerTarget | null>(null);
  const [secretStatuses, setSecretStatuses] = useState(new Map<string, SecretStatus>());
  const [catalogProbes, setCatalogProbes] = useState(new Map<string, ProbeResult | null>());
  const catalogRequests = useRef(new Map<string, symbol>());
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState<ExplainedError | null>(null);
  const [saving, setSaving] = useState(false);
  /*
   * `saving` 是**渲染状态**：同一个事件里连点两次「保存」，两次回调读到的
   * `saving` 都还是 false，于是发两份 draft+publish（实测点两次 = 发布两次）。
   * 所以再加一个同步 ref 当闸门——它在第一次点击时立刻置位，不经过 re-render。
   */
  const savingRef = useRef(false);
  const [message, setMessage] = useState<PanelMessage | null>(null);
  const [issues, setIssues] = useState<ValidationIssue[]>([]);
  const [revisionBusy, setRevisionBusy] = useState<number | null>(null);

  const loadConfig = useCallback(
    async () => {
      setLoadError(null);
      try {
        const [nextConfig, nextHealth] = await Promise.all([
          api.settingsConfig(),
          // 健康度是锦上添花：接口失败不该让整页打不开。
          api.settingsHealth().catch(() => null),
          loadUsage(),
        ]);
        setConfig(nextConfig);
        setHealth(nextHealth);
        setProviders(nextConfig.providers.map(toProviderDraft));
        setProfiles(nextConfig.profiles.map(toProfileDraft));
        setSlots(
          (nextConfig.slots ?? []).map((slot) => ({
            slot: slot.slot,
            provider_id: slot.provider_id,
            model_id: slot.model_id,
          })),
        );
        setTestMode(nextConfig.test_mode);
        setLogDenials(nextConfig.log_access_denials);
        catalogRequests.current.clear();
        setCatalogProbes(new Map());
        setSecretStatuses((current) => {
          const next = new Map(current);
          for (const provider of nextConfig.providers) next.delete(provider.provider_id);
          return next;
        });
        setIssues([]);
        onTestMode(nextConfig.test_mode);
      } catch (error) {
        setLoadError(explainError(error));
      } finally {
        setLoading(false);
      }
    },
    [onTestMode, loadUsage],
  );

  useEffect(() => {
    void loadConfig();
  }, [loadConfig]);

  const routeDraft = useMemo(() => ({
    providers: providers.map((provider) => ({ ...provider, models: provider.models ?? [] })),
    profiles,
    slots,
    test_mode: testMode,
  }), [providers, profiles, slots, testMode]);

  // 快速配置是基于当时草稿的整组补丁。换页或继续编辑后，旧响应不能再写回。
  const quickRequest = useRef<symbol | null>(null);
  useLayoutEffect(() => {
    quickRequest.current = null;
    setQuickConfig(null);
    setQuickConfigBusy(false);
  }, [routeDraft, href]);

  const requestQuickConfig = async () => {
    const request = Symbol();
    quickRequest.current = request;
    setQuickConfigBusy(true);
    try {
      const preview = await api.quickConfigPreview(routeDraft);
      if (quickRequest.current === request) setQuickConfig(preview);
    } catch (error) {
      if (quickRequest.current !== request) return;
      const explained = explainError(error);
      setMessage({
        kind: 'error',
        text: `快速配置算不出来：${explained.reason}`,
        detail: explained.detail ?? explained.hint,
      });
    } finally {
      if (quickRequest.current === request) setQuickConfigBusy(false);
    }
  };

  // 服务端只重置确认框内有槽位的职责。旧版只返回这几条，用补丁合并，
  // 保留预览外的隐藏绑定和未保存的非槽位选择。
  const applyQuickConfig = (next: ProfileDraftInput[]) => {
    if (!quickConfig || !quickRequest.current) return;
    const targets = new Set(quickConfig.rows.map((item) => item.profile));
    setProfiles((current) => {
      const merged = new Map(current.map((item) => [item.profile, item]));
      for (const item of next) {
        if (targets.has(item.profile)) merged.set(item.profile, item);
      }
      return [...merged.values()];
    });
    setQuickConfig(null);
  };

  const baseline = useMemo(() => {
    if (!config) return null;
    return {
      providers: config.providers.map(toProviderDraft),
      profiles: config.profiles.map(toProfileDraft),
      slots: (config.slots ?? []).map((slot) => ({
        slot: slot.slot,
        provider_id: slot.provider_id,
        model_id: slot.model_id,
      })),
      testMode: config.test_mode,
      logDenials: config.log_access_denials,
    };
  }, [config]);

  const changes = useMemo(() => baseline && modelChanges(baseline, {
    providers, profiles, slots, testMode, logDenials,
  }), [baseline, providers, profiles, slots, testMode, logDenials]);

  // 把结果绑定到请求时那份草稿。连续选择、预览失败或撤销时立即回到已发布值，
  // 不让上一份预览冒充新草稿。初次加载直接复用 /config，无需额外请求。
  const routeDirty = !config?.model_routing && (changes?.routeDirty ?? false);
  const [preview, setPreview] = useState<{ draft: typeof routeDraft; result: ResolveResponse | null }>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!routeDirty) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      void api.settingsResolve(routeDraft)
        .then((preview) => {
          // 不完整的响应也不能用已发布的值冒充新草稿。
          const keys = new Set(preview.profile_resolutions.map((item) => item.profile));
          return visibleRoleKeys(config?.known_profiles).every((key) => keys.has(key)) ? preview : null;
        })
        .catch(() => null)
        .then((result) => {
          if (!cancelled) setPreview({ draft: routeDraft, result });
        });
    }, 250);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [routeDirty, routeDraft, retry, config]);
  const result = routeDirty && preview?.draft === routeDraft ? preview.result : undefined;
  const resolutions = result?.profile_resolutions ?? config?.profile_resolutions ?? [];
  const slotViews = result?.slots ?? config?.slots ?? [];

  const patchProvider = (providerId: string, patch: Partial<ProviderDraftInput>) => {
    setProviders((current) =>
      current.map((provider) => {
        if (provider.provider_id !== providerId) return provider;
        const next = { ...provider, ...patch };
        if (patch.kind !== undefined && patch.kind !== provider.kind) {
          const original = baseline?.providers.find((item) => item.provider_id === providerId);
          next.capabilities = original?.kind === next.kind
            ? original.capabilities
            : config?.kind_capabilities?.[next.kind];
        }
        return next;
      }),
    );
  };

  const addProvider = (provider: ProviderDraftInput) => {
    const capabilities = config?.kind_capabilities?.[provider.kind];
    setProviders((current) => [...current, { ...provider, capabilities }]);
    setFilter(PROVIDER_FILTERS[0]);
    setDrawer({ mode: 'edit', providerId: provider.provider_id });
  };

  const runCatalogProbe = async (providerId: string) => {
    if (catalogRequests.current.has(providerId)) return;
    const request = Symbol();
    catalogRequests.current.set(providerId, request);
    setCatalogProbes((current) => new Map(current).set(providerId, null));

    let result: ProbeResult;
    try {
      result = await api.probeProvider(providerId);
    } catch (error) {
      result = {
        provider_id: providerId,
        status: 'inconclusive',
        ok: false,
        detail: explainError(error).reason,
        latency_ms: 0,
        models: [],
      };
    }
    // 刷新配置或更换密钥会使在途结果失效。
    if (catalogRequests.current.get(providerId) !== request) return;
    catalogRequests.current.delete(providerId);
    setCatalogProbes((current) => new Map(current).set(providerId, result));
  };

  const updateSecretStatus = (status: SecretStatus) => {
    setSecretStatuses((current) => new Map(current).set(status.provider_id, status));
    catalogRequests.current.delete(status.provider_id);
    setCatalogProbes((current) => {
      const next = new Map(current);
      next.delete(status.provider_id);
      return next;
    });
  };

  const patchProfile = (profile: string, patch: Partial<ProfileDraftInput>) => {
    setProfiles((current) => {
      if (!current.some((item) => item.profile === profile)) {
        // 服务端还没有这条记录：默认按「跟随槽位」起步（这是改版后的正常
        // 状态），而不是"选了空模型"。
        return [...current, { ...missingProfile(profile), ...patch, profile }];
      }
      return current.map((item) => (item.profile === profile ? { ...item, ...patch } : item));
    });
  };

  const patchSlot = (slot: string, patch: Partial<SlotDraftInput>) => {
    setSlots((current) => {
      if (!current.some((item) => item.slot === slot)) {
        return [
          ...current,
          { slot, provider_id: '', model_id: '', ...patch },
        ];
      }
      return current.map((item) => (item.slot === slot ? { ...item, ...patch } : item));
    });
  };

  const discard = () => {
    if (!baseline) return;
    setProviders(baseline.providers.map((provider) => ({ ...provider, models: [...(provider.models ?? [])] })));
    setTestMode(baseline.testMode);
    setLogDenials(baseline.logDenials);
    setProfiles(baseline.profiles.map((profile) => ({ ...profile })));
    setSlots(baseline.slots.map((slot) => ({ ...slot })));
    setIssues([]);
    setMessage(null);
  };

  const dirtyCount = changes?.count ?? 0;
  // 旧服务的职责表单在页内切换标签时共享草稿，离开整页前才需确认。
  const guardLegacy = dirtyCount > 0 && config != null && !isDistribution(config);
  useLayoutEffect(() => {
    if (!guardLegacy) return;
    return onNavigationAttempt(proceed => {
      if (window.confirm('离开将放弃尚未保存的模型设置。继续？')) proceed();
    }, true);
  }, [guardLegacy]);
  const canPublish = owner && dirtyCount > 0 && (!routeDirty || Boolean(result));
  const controlsBusy = saving || refreshing || revisionBusy !== null;

  const refresh = async () => {
    if (dirtyCount > 0 && !window.confirm('重新读取会撤销未保存的改动。继续？')) return;
    setRefreshing(true);
    setMessage(null);
    try {
      await loadConfig();
    } finally {
      setRefreshing(false);
    }
  };

  const save = async () => {
    if (!config || !canPublish) return false;
    // 同一个 tick 内的重复点击也挡住（见 `savingRef` 的注释）。
    if (savingRef.current) return false;
    savingRef.current = true;
    setSaving(true);
    setMessage(null);
    try {
      const draft = await api.saveDraft({
        providers: providers.map((provider) => ({ ...provider, models: provider.models ?? [] })),
        profiles,
        slots,
        test_mode: testMode,
        log_access_denials: logDenials,
      });
      setIssues(draft.validation_errors);
      const blocking = blockingErrors(draft.validation_errors);
      if (blocking.length > 0) {
        setMessage({
          kind: 'error',
          text: `还没有生效：${blocking.length} 处需要先修`,
          detail: blocking
            .slice(0, 5)
            .map((issue) => `${issue.field}：${issue.message}`)
            .join('\n'),
        });
        return false;
      }
      const published = await api.publish(draft.revision);
      setMessage({
        kind: 'ok',
        text: `已保存并生效 · 修订 #${published.published_revision}`,
      });
      await loadConfig();
      return true;
    } catch (error) {
      const explained = explainError(error);
      setMessage({
        kind: 'error',
        text: `保存失败：${explained.reason}`,
        detail: explained.detail ?? explained.hint,
      });
      return false;
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  const showTab = (tab: ModelTab) => {
    setDrawer(null);
    navigate(`/settings/model?tab=${tab}`);
  };

  const republish = async (revision: number, mode: 'publish' | 'rollback') => {
    if (dirtyCount > 0 && !window.confirm('发布修订会撤销未保存的改动。继续？')) return;
    setRevisionBusy(revision);
    setMessage(null);
    try {
      const result =
        mode === 'publish'
          ? await api.publish(revision)
          : await api.rollback(revision);
      setMessage({
        kind: 'ok',
        text: mode === 'publish' ? `已发布修订 #${result.published_revision}` : `已回滚并发布修订 #${result.published_revision}`,
      });
      await loadConfig();
    } catch (error) {
      const explained = explainError(error);
      setMessage({
        kind: 'error',
        text: `${mode === 'publish' ? '发布' : '回滚'}失败：${explained.reason}`,
        detail: explained.detail ?? explained.hint,
      });
    } finally {
      setRevisionBusy(null);
    }
  };

  if (loading) {
    return (
      <div className="page">
        <div className="page__loading">
          <span className="spinner" aria-hidden="true" /> 正在读取模型设置…
        </div>
      </div>
    );
  }

  if (loadError || !config) {
    return (
      <div className="page">
        <button type="button" className="back-link" onClick={onBack}>
          <ArrowLeftIcon /> 返回系统
        </button>
        <div className="load-error" role="alert">
          <div className="load-error__head">
            <AlertIcon />
            <strong>{loadError?.reason ?? '设置读取失败'}</strong>
          </div>
          {loadError?.hint ? <p>{loadError.hint}</p> : null}
          <button type="button" className="button button--small" disabled={refreshing} onClick={() => void refresh()}>
            <RefreshIcon /> 重新读取
          </button>
        </div>
      </div>
    );
  }

  // 旧服务端不认识固定、默认、场景分配和带修订检查的保存接口。
  if (isDistribution(config)) {
    return <ModelDistribution config={config} owner={owner} onBack={onBack}
      usage={usage} profileUsage={profileUsage} health={health} onRefreshUsage={loadUsage}
      onConfig={next => { setConfig(next); onTestMode(next.test_mode); }} />;
  }

  const warnings = issues.filter((issue) => issue.severity === 'warning');
  const published = config.revisions.find((revision) => revision.state === 'published');
  const enabledCount = providers.filter((provider) => provider.enabled).length;
  const persistedProbeTargets = config.providers.filter((provider) => {
    const capabilities = catalogCapabilities(provider);
    return provider.enabled && capabilities.some((capability) => capability === 'chat' || capability === 'asr');
  });
  const probes = persistedProbeTargets
    .map((provider) => catalogProbes.get(provider.provider_id))
    .filter((probe): probe is ProbeResult => Boolean(probe));
  const failedProbes = probes.filter(probe => probeOutcome(probe) === 'unavailable').length;
  const uncertainProbes = probes.filter(probe => probeOutcome(probe) === 'inconclusive').length;
  const probingAll = persistedProbeTargets.some((provider) => catalogProbes.get(provider.provider_id) === null);
  const byResolution = new Map(resolutions.map((resolution) => [resolution.profile, resolution]));
  const byProfile = new Map((result ? profiles : config.profiles).map((profile) => [profile.profile, profile]));
  const memorySources = result?.memory_sources ?? config.memory_sources;
  const problemRoles = visibleRoleKeys(config.known_profiles).filter((key) => {
    const state = roleBadgeState(byResolution.get(key), byProfile.get(key), memorySources?.[key]);
    return state === 'fell_back' || state === 'unavailable';
  }).length;
  const total = usageTotal(Object.values(usage));
  const activeTab = MODEL_TABS.find((t) => t.key === requestedTab)?.key
    ?? (config.providers.length && visibleRoleKeys(config.known_profiles).length ? 'profiles' : 'providers');
  const visibleProviders = providers.filter((provider) => {
    if (filter.capabilities.length === 0) return true;
    const capabilities = catalogCapabilities(provider);
    return filter.capabilities.some((capability) => capabilities.includes(capability));
  });
  const savedProviders = new Map(config.providers.map((provider) => [provider.provider_id, provider]));
  const retainedSecrets = providers.flatMap((provider) => {
    const id = provider.provider_id;
    const saved = savedProviders.get(id);
    if (!saved || !targetChanged(provider, saved)) return [];
    return (secretStatuses.get(id)?.has_secret ?? saved.has_secret) ? [id] : [];
  });
  const selectedProvider = drawer?.mode === 'edit'
    ? providers.find((provider) => provider.provider_id === drawer.providerId)
    : undefined;
  const selectedSaved = selectedProvider ? savedProviders.get(selectedProvider.provider_id) : undefined;
  const selectedProbe = selectedProvider ? catalogProbes.get(selectedProvider.provider_id) : undefined;

  return (
    <div className="page model-page">
      <header className="ms-head">
        <div className="ms-head__main">
          <button type="button" className="back-link" onClick={onBack}>
            <ArrowLeftIcon /> 返回系统
          </button>
          <h1 className="ms-head__title">模型与生成</h1>
        </div>
        <div className="ms-head__meta">
          <span className="ms-revision">
            当前修订 #{config.revision}
            {published?.published_at ? ` · ${formatSessionTime(published.published_at)}` : ''}
          </span>
          {config.test_mode ? <span className="ms-chip ms-chip--test">测试模式</span> : null}
          <button
            type="button"
            className="ms-btn ms-btn--sm"
            title="重新读取已生效的配置"
            disabled={controlsBusy}
            onClick={() => void refresh()}
          >
            <RefreshIcon size={14} /> {refreshing ? '刷新中…' : '刷新'}
          </button>
        </div>
      </header>

      {!owner ? <p className="ms-muted">仅所有者可修改模型配置。视频读取方式属于个人偏好。</p> : null}
      <PageTabs label="模型设置" tabs={MODEL_TABS} current={activeTab} onSelect={showTab} />
      {dirtyCount > 0 ? (
        <div className="ms-head__draft">
          <span className="ms-draft-count" role="status">
            {dirtyCount} 处未保存
            {routeDirty && (result === undefined ? ' · 正在预览…' : result
              ? ' · 草稿预览' : ' · 预览失败，仍显示已发布值')}
          </span>
          {result === null ? (
            <button type="button" className="ms-link" disabled={controlsBusy}
              onClick={() => { setPreview(undefined); setRetry((n) => n + 1); }}>重新预览</button>
          ) : null}
          <button type="button" className="ms-btn ms-btn--sm" disabled={controlsBusy} onClick={discard}>
            撤销改动
          </button>
          {activeTab !== 'history' ? (
            <button type="button" className="ms-btn ms-btn--sm ms-btn--primary"
              disabled={controlsBusy} onClick={() => showTab('history')}>核对改动</button>
          ) : null}
        </div>
      ) : null}

      <dl className="ms-kpi-grid" aria-label="模型设置概览">
        <div className="ms-kpi">
          <dt>供应商</dt>
          <dd><strong>{enabledCount} / {providers.length}</strong> 启用</dd>
          {probes.length > 0 ? (
            <dd className="ms-kpi__note">已探测 {probes.length} 家
              {failedProbes > 0 && ` · ${failedProbes} 家失败`}
              {uncertainProbes > 0 && ` · ${uncertainProbes} 家未确认`}
              {!failedProbes && !uncertainProbes && ' · 连接正常'}
            </dd>
          ) : null}
        </div>
        <div className="ms-kpi" data-tone={problemRoles > 0 ? 'warn' : 'ok'}>
          <dt>{result ? '预览' : '已发布'} · 异常或回退</dt>
          <dd><strong>{problemRoles}</strong> {problemRoles === 0 ? '全部正常' : '项待检查'}</dd>
        </div>
        <div className="ms-kpi">
          <dt>今日 Token 消耗</dt>
          <dd>{total.tokens > 0 || total.calls != null
            ? <strong>{total.estimated ? '约 ' : ''}{total.tokens.toLocaleString()}</strong> : '暂无统计'}</dd>
          {total.calls != null && <dd className="ms-kpi__note">
            {total.calls.toLocaleString()} 次 · 缓存命中率 {cacheRate(total.cache_hit_ratio)}
          </dd>}
        </div>
      </dl>

      {message ? <MessageBanner message={message} /> : null}

      {issues.length > 0 ? (
        <div className={`ms-issues${warnings.length === issues.length ? ' ms-issues--warn' : ''}`}>
          <strong>
            {warnings.length === issues.length ? '可以保存，但这些地方值得看一眼' : '校验问题'}
          </strong>
          <ul>
            {issues.slice(0, 8).map((issue) => (
              <li key={`${issue.field}:${issue.message}`}>
                <code>{issue.field}</code> {issue.message}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <PageTabPanel tab="providers" current={activeTab}>
        <section className="ms-library" inert={controlsBusy} aria-labelledby="ms-library-title">
          <header className="ms-library__head">
            <div>
              <h2 id="ms-library-title">供应商与模型库</h2>
              <p>{owner ? '选择供应商编辑连接和模型清单' : '选择供应商查看连接和模型清单'}</p>
            </div>
            {owner ? <div className="ms-library__actions">
              <button
                type="button"
                className="ms-btn ms-btn--sm"
                title="探测当前修订中启用的对话与语音识别供应商"
                disabled={probingAll || persistedProbeTargets.length === 0}
                onClick={() => {
                  for (const provider of persistedProbeTargets) void runCatalogProbe(provider.provider_id);
                }}
              >
                <RefreshIcon size={13} /> {probingAll ? '探测中…' : '全部探测'}
              </button>
              <button
                type="button"
                className="ms-btn ms-btn--sm ms-btn--primary"
                aria-haspopup="dialog"
                onClick={() => setDrawer({ mode: 'create' })}
              >
                <PlusIcon size={14} /> 新增
              </button>
            </div> : null}
          </header>

          <div className="ms-capability-filters" role="group" aria-label="按能力筛选供应商">
            {PROVIDER_FILTERS.map((item) => (
              <button type="button" key={item.label} aria-pressed={filter === item} onClick={() => setFilter(item)}>
                {item.label}
              </button>
            ))}
          </div>

          {visibleProviders.length === 0 ? (
            <p className="ms-library__empty">{providers.length ? '此类别暂无供应商。' : '暂无供应商，点击「新增」开始配置。'}</p>
          ) : (
            <ul className="ms-prov-list">
              {visibleProviders.map((provider) => {
                const id = provider.provider_id;
                const saved = savedProviders.get(id);
                const probe = saved?.kind === provider.kind && saved.base_url === provider.base_url
                  ? catalogProbes.get(id)
                  : undefined;
                const summary = (provider.models ?? []).map((model) => model.model_id).join(' · ');
                return (
                  <li key={id}>
                    <button
                      type="button"
                      className="ms-prov-card"
                      aria-haspopup="dialog"
                      onClick={() => setDrawer({ mode: 'edit', providerId: id })}
                    >
                      <span className="ms-prov-card__glyph" aria-hidden="true">{providerGlyph(id)}</span>
                      <span className="ms-prov-card__identity">
                        <strong>{id}</strong>
                        <span>{kindLabel(provider.kind)}</span>
                      </span>
                      <ProviderProbePill enabled={provider.enabled} probe={probe} />
                      <span className="ms-prov-card__summary" title={summary || undefined}>
                        {summary || '暂无模型 · 点击配置'}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}

          <details className="ms-library__run">
            <summary>运行选项</summary>
            <fieldset className="ms-fields" disabled={!owner}>
              <div className="ms-run__row">
                <div><strong>测试模式</strong><p>用本地测试供应商生成对话。</p></div>
                <MsSwitch checked={testMode} label="测试模式" onChange={setTestMode} />
              </div>
              <div className="ms-run__row">
                <div><strong>入站拒绝日志</strong><p>逐条记录白名单拒绝。</p></div>
                <MsSwitch checked={logDenials} label="入站拒绝日志" onChange={setLogDenials} />
              </div>
            </fieldset>
          </details>
        </section>

      </PageTabPanel>
      <PageTabPanel tab="profiles" current={activeTab}>
        <div className="ms-routes" inert={controlsBusy}>
          <RolesPanel
            cockpit
            readOnly={!owner}
            testMode={testMode}
            config={config}
            providers={providers}
            profiles={profiles}
            slots={slots}
            resolutions={resolutions}
            slotViews={slotViews}
            memorySources={memorySources}
            profileUsage={profileUsage}
            previewStatus={!routeDirty ? 'published' : result === undefined ? 'pending' : result ? 'ready' : 'failed'}
            quickConfig={quickConfig}
            quickConfigBusy={quickConfigBusy}
            health={health}
            dirtyCount={dirtyCount}
            saving={saving}
            onPatchProfile={patchProfile}
            onPatchSlot={patchSlot}
            onDiscard={discard}
            onSave={() => showTab('history')}
            onRequestQuickConfig={() => void requestQuickConfig()}
            onCloseQuickConfig={() => setQuickConfig(null)}
            onApplyQuickConfig={applyQuickConfig}
          />

          <section
            className="ms-video-card"
            data-settings-card="video"
            data-testid="settings-card-video"
            aria-labelledby="ms-video-card-title"
          >
            <div className="ms-video-card__head">
              <div>
                <h2 className="ms-video-card__title" id="ms-video-card-title">
                  她怎么看视频
                </h2>
                <p className="ms-video-card__desc">
                  抽帧还是原生视频输入；跟着当前视觉/多模态模型能力走，改完立即生效，无需发布草稿。
                </p>
              </div>
              <span className="ms-chip ms-chip--on">即时生效</span>
            </div>
            <VideoModeSection />
          </section>
        </div>
      </PageTabPanel>

      {activeTab === 'providers' && drawer && (drawer.mode === 'create' || selectedProvider) ? (
        <ProviderDrawer
          readOnly={!owner}
          profiles={profiles}
          knownKinds={config.known_kinds}
          providers={providers}
          provider={selectedProvider}
          saved={selectedSaved}
          secretStatus={selectedProvider ? secretStatuses.get(selectedProvider.provider_id) : undefined}
          supportsCatalog={Boolean(selectedSaved && catalogCapabilities(selectedSaved).some(
            (capability) => capability === 'chat' || capability === 'asr',
          ))}
          probe={selectedProbe}
          resolutions={resolutions}
          saving={saving}
          dirtyCount={dirtyCount}
          onCreate={addProvider}
          onPatch={patchProvider}
          onSecretsChanged={updateSecretStatus}
          onProbe={(providerId) => void runCatalogProbe(providerId)}
          onAssign={() => showTab('profiles')}
          onReview={() => showTab('history')}
          onClose={() => setDrawer(null)}
        />
      ) : null}

      <PageTabPanel tab="history" current={activeTab}>
        {changes && dirtyCount > 0 ? (
          <ModelReview config={config} changes={changes} preview={result}>
            {retainedSecrets.length > 0 ? (
              <span className="ms-hint ms-hint--warn" role="alert">
                {retainedSecrets.join('、')} 的连接将变更，发布后会沿用现有密钥。请确认新地址可信。
              </span>
            ) : null}
            <button type="button" className="ms-btn ms-btn--primary"
              disabled={controlsBusy || !canPublish} onClick={() => void save()}>
              {saving ? '保存中…' : '保存并生效'}
            </button>
          </ModelReview>
        ) : null}
        <section className="ms-review" aria-label="修订历史">
          <h2>修订历史</h2>
          <p className="ms-muted">
            {config.revisions.length ? '回滚会生成一条新的发布记录。' : '暂无修订记录。'}
          </p>
          <ul className="ms-revisions">
            {config.revisions.map((revision) => {
              const isCurrent = revision.state === 'published';
              return (
                <li className="ms-revision-row" key={revision.revision}>
                  <div className="ms-revision-row__main">
                    <strong>#{revision.revision}</strong>
                    <span className={`ms-chip${isCurrent ? ' ms-chip--on' : ''}`}>
                      {isCurrent ? '当前生效' : revision.state}
                    </span>
                    <span className="ms-muted">
                      {formatSessionTime(revision.published_at ?? revision.created_at) || '—'}
                    </span>
                  </div>
                  <div className="ms-revision-row__side">
                    {revision.note ? <span className="ms-revision-row__note">{revision.note}</span> : null}
                    {revision.validation_errors.length > 0 ? (
                      <span className="ms-muted">{revision.validation_errors.length} 个问题</span>
                    ) : null}
                    {owner && !isCurrent ? (
                      <>
                        <button
                          type="button"
                          className="ms-btn ms-btn--sm"
                          disabled={controlsBusy}
                          onClick={() => void republish(revision.revision, 'publish')}
                        >
                          发布
                        </button>
                        <button
                          type="button"
                          className="ms-btn ms-btn--sm"
                          disabled={controlsBusy}
                          onClick={() => void republish(revision.revision, 'rollback')}
                        >
                          回滚到此
                        </button>
                      </>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      </PageTabPanel>
    </div>
  );
}
