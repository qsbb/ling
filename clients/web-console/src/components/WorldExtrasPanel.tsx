import React, { useCallback, useEffect, useState } from 'react';
import { useLocationHref } from '../route';
import { api, ApiError, request } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { privateSourcesChanged } from '../privateWorks';
import { PrivateDrafts } from './PrivateDrafts';
import {
  canStartGeneration,
  describeGeneration,
  describeTargetProblem,
  generateActionLabel,
  generationStateOf,
} from '../creativeGeneration';
import type {
  CreativeDraftRecord,
  CreativeImageTarget,
  DiaryEntryRecord,
  ProviderView,
  WardrobeListResponse,
  ImageSelection,
  WorldRealityResponse,
} from '../types';
import { LivingSoulOpsPanel } from './LivingSoulOpsPanel';
import { PrivatePracticeDisclosure } from './PrivatePracticePanel';

export interface ImageModelOption {
  key: string;
  provider_id: string;
  model_id: string;
  label: string;
}

export function imageModelOptions(providers: readonly ProviderView[]): ImageModelOption[] {
  const options: ImageModelOption[] = [];
  for (const provider of providers) {
    if (provider.kind !== 'openai_compatible' || !provider.enabled) continue;
    if (!provider.base_url) continue;
    let host: string;
    try { host = new URL(provider.base_url).host; } catch { continue; }
    for (const model of provider.models ?? []) {
      if (!model.enabled) continue;
      options.push({
        key: `${provider.provider_id}\u0000${model.model_id}`,
        provider_id: provider.provider_id,
        model_id: model.model_id,
        label: `${provider.provider_id} · ${model.model_id} · ${host}`,
      });
    }
  }
  return options;
}

function WorldRealitySection({
  reality,
  city,
  lat,
  lon,
  onCityChange,
  onLatChange,
  onLonChange,
  onSubmit,
}: {
  reality: WorldRealityResponse | null;
  city: string;
  lat: string;
  lon: string;
  onCityChange: (value: string) => void;
  onLatChange: (value: string) => void;
  onLonChange: (value: string) => void;
  onSubmit: (event: React.FormEvent) => void;
}) {
  return (
    <section className="panel mem-section">
      <h2>位置与真实天气感知</h2>
      <p className="panel__note">
        {reality?.weather.status === 'ready'
          ? `${reality.weather.city} · ${reality.weather.condition} · ${reality.weather.temperature_c}℃`
          : reality?.weather.note || '未配置位置时绝不编造天气。'}
      </p>
      <form className="mem-core-form" onSubmit={onSubmit}>
        <div className="mem-core-form__grid">
          <label className="mem-field">
            <span>城市</span>
            <input value={city} placeholder="例如：上海" onChange={(e) => onCityChange(e.target.value)} />
          </label>
          <label className="mem-field">
            <span>纬度</span>
            <input value={lat} placeholder="31.23" onChange={(e) => onLatChange(e.target.value)} />
          </label>
          <label className="mem-field">
            <span>经度</span>
            <input value={lon} placeholder="121.47" onChange={(e) => onLonChange(e.target.value)} />
          </label>
        </div>
        <div className="mem-form-actions">
          <button type="submit" className="btn btn--primary mem-action">保存并同步天气</button>
        </div>
      </form>
    </section>
  );
}

function WorldDiarySection({
  diaries,
  title,
  content,
  onTitleChange,
  onContentChange,
  onSubmit,
}: {
  diaries: readonly DiaryEntryRecord[];
  title: string;
  content: string;
  onTitleChange: (value: string) => void;
  onContentChange: (value: string) => void;
  onSubmit: (event: React.FormEvent) => void;
}) {
  return (
    <section className="panel mem-section">
      <h2>角色日记（主观感受 · 不入事实库）</h2>
      <form className="mem-core-form" onSubmit={onSubmit}>
        <label className="mem-field">
          <span>日记标题</span>
          <input value={title} placeholder="例如：窗外下起小雨的一晚" onChange={(e) => onTitleChange(e.target.value)} />
        </label>
        <label className="mem-field">
          <span>正文</span>
          <textarea value={content} rows={3} placeholder="记录第一人称主观感受…" onChange={(e) => onContentChange(e.target.value)} />
        </label>
        <div className="mem-form-actions">
          <button type="submit" className="btn btn--primary mem-action" disabled={!title.trim() || !content.trim()}>
            写入日记
          </button>
        </div>
      </form>
      <ul className="mem-core-list world-section__list">
        {diaries.map((entry) => (
          <li key={entry.entry_id} className="mem-core-item">
            <div className="mem-core-item__head">
              <span className="mem-core-item__label">{entry.title}</span>
              <span className="mem-core-item__meta">
                {entry.date} · {entry.mood}{entry.weather_note ? ` · ${entry.weather_note}` : ''}
              </span>
            </div>
            <p className="mem-core-item__text">{entry.content}</p>
          </li>
        ))}
      </ul>
    </section>
  );
}

function WorldCreativeSection({
  looks, selections, onAppearanceChange,
  drafts,
  shareChannel,
  modelOptions,
  targets,
  busyDraft,
  onShareChannelChange,
  onRefresh,
  onTargetChange,
  selectedTargets,
  onGenerate,
  onShare,
}: {
  looks: WardrobeListResponse | null;
  selections: Record<string, ImageSelection>;
  onAppearanceChange: (id: string, next: ImageSelection) => void;
  drafts: readonly CreativeDraftRecord[];
  shareChannel: string;
  modelOptions: readonly ImageModelOption[];
  targets: Record<string, { primary: string; backup: string }>;
  busyDraft: string | null;
  onShareChannelChange: (channel: string) => void;
  onRefresh: () => void;
  onTargetChange: (draftId: string, field: 'primary' | 'backup', value: string) => void;
  selectedTargets: (draftId: string) => {
    primary: CreativeImageTarget | null;
    backup: CreativeImageTarget | null;
  };
  onGenerate: (draft: CreativeDraftRecord) => void;
  onShare: (draft: CreativeDraftRecord) => void;
}) {
  const selected = new URLSearchParams(useLocationHref().split('?')[1]).get('draft');
  const targetRow = React.useRef<HTMLLIElement>(null);
  const found = drafts.some(d => d.draft_id === selected);
  useEffect(() => {
    if (found) targetRow.current?.focus();
  }, [selected, found]);
  return (
    <section className="panel mem-section">
      <div className="world-creative__head">
        <h2>模拟拍照与创作分享草稿</h2>
        <div className="world-creative__toolbar">
          <button type="button" className="btn mem-action" onClick={onRefresh}>
            刷新草稿状态
          </button>
          <label className="mem-field mem-field--inline">
            <span>预览平台</span>
            <select value={shareChannel} onChange={(e) => onShareChannelChange(e.target.value)}>
              <option value="web">Web 控制台</option>
              <option value="onebot">OneBot / NapCat</option>
              <option value="qqbot">QQ 官方机器人</option>
              <option value="bilibili">B站</option>
            </select>
          </label>
        </div>
      </div>
      <p className="panel__note">只预览分享方式，不会向任何会话发送。</p>
      {drafts.length === 0 ? (
        <p className="panel__note world-section__note">
          暂无创作草稿。
        </p>
      ) : (
        <ul className="mem-core-list world-section__list">
          {drafts.map((draft) => {
            const selection = selections[draft.draft_id] ?? { signature: looks?.signature ?? '' };
            const target = targets[draft.draft_id] ?? { primary: '', backup: '' };
            const state = generationStateOf(draft);
            const canStart = canStartGeneration(draft);
            const busy = busyDraft === draft.draft_id;
            const resolved = selectedTargets(draft.draft_id);
            const problem = describeTargetProblem(resolved.primary, resolved.backup);
            return (
              <li key={draft.draft_id} className="mem-core-item"
                  tabIndex={-1} ref={draft.draft_id === selected ? targetRow : null} data-testid={`creative-${draft.draft_id}`}>
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">
                    {draft.kind === 'photo_share' ? '模拟拍照' : '随手创作'}
                  </span>
                  <span className="mem-core-item__meta">草稿</span>
                </div>
                <p className="mem-core-item__text">{draft.caption}</p>
                {draft.origin && <p className="panel__note">来自计划「{draft.origin.title}」</p>}
                {draft.image_prompt ? (
                  <p className="panel__note">画面提示词：{draft.image_prompt}</p>
                ) : null}
                {draft.image_url ? (
                  <img className="creative-draft__image" src={draft.image_url} alt={`${draft.caption} 的插画`} />
                ) : null}
                {describeGeneration(draft) ? (
                  <p className="panel__note" role="status">{describeGeneration(draft)}</p>
                ) : null}
                <div className="creative-draft__targets">
                  <label className="mem-field mem-field--inline">
                    <span>主模型</span>
                    <select
                      value={target.primary}
                      disabled={!canStart || busy}
                      onChange={(e) => onTargetChange(draft.draft_id, 'primary', e.target.value)}
                    >
                      <option value="">选择供应商与模型</option>
                      {modelOptions.map((option) => (
                        <option key={option.key} value={option.key}>{option.label}</option>
                      ))}
                    </select>
                  </label>
                  <label className="mem-field mem-field--inline">
                    <span>备用模型</span>
                    <select
                      value={target.backup}
                      disabled={!canStart || busy}
                      onChange={(e) => onTargetChange(draft.draft_id, 'backup', e.target.value)}
                    >
                      <option value="">不用备用</option>
                      {modelOptions.map((option) => (
                        <option key={option.key} value={option.key}>{option.label}</option>
                      ))}
                    </select>
                  </label>
                </div>
                {canStart && looks?.signature && (
                  <fieldset className="creative-look" disabled={busy}>
                    <legend>角色出镜 · {looks.name || '当前人设'}</legend>
                    {([
                      ['use_prompt', '角色提示词', looks.has_prompt],
                      ['use_reference', '参考图', looks.has_reference],
                      ['use_outfit', '今日穿搭 · ' + looks.today?.name, !!looks.today],
                    ] as const).map(([field, label, enabled]) => enabled && (
                      <label key={field}>
                        <input type="checkbox" checked={!!selection[field]}
                          onChange={e => onAppearanceChange(draft.draft_id, { ...selection, [field]: e.target.checked })} />
                        {label}
                      </label>
                    ))}
                    <a href="/persona?tab=appearance">管理外观与衣柜</a>
                    <small>{selection.use_reference || selection.use_prompt || selection.use_outfit
                      ? '生成时会把勾选的资料发送给所选模型，包括启用的备用模型。' +
                        (selection.use_reference ? ' 使用参考图需要模型支持图片编辑。' : '')
                      : '只用画面提示词。'}</small>
                  </fieldset>
                )}
                {problem ? (
                  <p className="panel__note" role="status">{problem}</p>
                ) : null}
                <div className="mem-core-item__actions">
                  <button
                    type="button"
                    className="btn btn--primary mem-action"
                    data-testid={`creative-generate-${draft.draft_id}`}
                    disabled={!canStart || busy}
                    onClick={() => onGenerate(draft)}
                  >
                    {generateActionLabel(draft, busy)}
                  </button>
                  <button type="button" className="btn mem-action" onClick={() => onShare(draft)}>
                    预览分享方式
                  </button>
                </div>
                {state === 'uncertain' ? (
                  <p className="panel__note">已有未确认的生成请求，按设计不再发起新请求。</p>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

type PrivateThought = { activity_id: string; kind: 'reflection' | 'question'; text: string };

function ReflectionDisclosure() {
  const [opened, setOpened] = useState(false);
  const clearing = React.useRef(false);
  const [thought, setThought] = useState<PrivateThought | null>(null);
  const [status, setStatus] = useState('读取中…');
  const [busy, setBusy] = useState(true);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    setThought(null);
    if (!opened || clearing.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    setBusy(true);
    setStatus('读取中…');
    void request<PrivateThought | null>('/v1/life/reflection', { signal, cache: 'no-store' })
      .then((current) => {
        if (signal.aborted) return;
        setThought(current);
        setStatus(current ? '' : '暂时没有可查看的想法。');
      })
      .catch(() => { if (!signal.aborted) setStatus('暂时无法读取，请刷新后再试。'); })
      .finally(() => { if (!signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [opened, revision]);

  async function clear() {
    if (!thought || busy || !window.confirm('清除当前人设的全部独处想法和疑问？依赖这些想法的作品将停止展示和续写。其他作品和活动记录会保留。')) return;
    clearing.current = true;
    setBusy(true);
    setThought(null);
    setStatus('正在清除…');
    try {
      await request('/v1/life/reflection/clear', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_activity_id: thought.activity_id }),
      });
      setStatus('已清除独处想法和疑问。');
    } catch (cause) {
      setStatus(cause instanceof ApiError && cause.status === 409
        ? '内容已变化，请刷新后重新确认。'
        : '暂时无法确认清除结果，请刷新查看。');
    } finally {
      privateSourcesChanged();
      clearing.current = false;
      setBusy(false);
    }
  }

  return (
    <details className="panel mem-section private-practice" onToggle={(e) => setOpened(e.currentTarget.open)}>
      <summary><h2>独处时的想法</h2></summary>
      {thought && <>
        <p className="panel__note">{thought.kind === 'question' ? '最近留下的疑问' : '最近留下的体会'}</p>
        <p className="private-practice__artifact">{thought.text}</p>
      </>}
      {status && <p className="panel__note" role="status">{status}</p>}
      <div className="private-practice__actions">
        <button type="button" className="btn mem-action" disabled={busy}
          onClick={() => setRevision((value) => value + 1)}>刷新想法</button>
        {thought && <button type="button" className="btn mem-action" disabled={busy} onClick={clear}>
          清除独处想法
        </button>}
      </div>
    </details>
  );
}

export function WorldExtrasPanel({ practiceOwner = false }: { practiceOwner?: boolean } = {}): React.ReactElement {
  const [reality, setReality] = useState<WorldRealityResponse | null>(null);
  const [diaries, setDiaries] = useState<DiaryEntryRecord[]>([]);
  const [drafts, setDrafts] = useState<CreativeDraftRecord[]>([]);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [city, setCity] = useState('');
  const [lat, setLat] = useState('');
  const [lon, setLon] = useState('');
  const [diaryTitle, setDiaryTitle] = useState('');
  const [diaryContent, setDiaryContent] = useState('');
  const [shareChannel, setShareChannel] = useState('web');

  const [targets, setTargets] = useState<Record<string, { primary: string; backup: string }>>({});
  const [busyDraft, setBusyDraft] = useState<string | null>(null);
  const [modelOptions, setModelOptions] = useState<ImageModelOption[]>([]);

  const [configRevision, setConfigRevision] = useState<number>();
  const [looks, setLooks] = useState<WardrobeListResponse | null>(null);
  const [selections, setSelections] = useState<Record<string, ImageSelection>>({});
  const load = useCallback(async (signal?: AbortSignal) => {
    setError(null);
    try {
      const [r, d, c, w, settings] = await Promise.all([
        api.worldReality(signal),
        api.listDiary(signal),
        api.listCreativeDrafts(signal),
        practiceOwner ? api.listWardrobe(signal).catch(() => null) : null,
        api.settingsConfig().catch(() => null),
      ]);
      if (!signal?.aborted) {
        setReality(r);
        setCity(r.config.city || '');
        setLat(r.config.latitude != null ? String(r.config.latitude) : '');
        setLon(r.config.longitude != null ? String(r.config.longitude) : '');
        setDiaries(d.entries);
        setDrafts(c.drafts);
        setLooks(w);
        setConfigRevision(settings?.revision);
        setModelOptions(settings ? imageModelOptions(settings.providers) : []);
      }
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    }
  }, [practiceOwner]);

  const refreshDrafts = useCallback(async () => {
    const [creative, clothes, settings] = await Promise.all([
      api.listCreativeDrafts(),
      practiceOwner ? api.listWardrobe().catch(() => null) : null,
      api.settingsConfig().catch(() => null),
    ]);
    setDrafts(creative.drafts);
    if (settings?.revision !== configRevision) {
      setTargets({});
      setConfigRevision(settings?.revision);
      setModelOptions(settings ? imageModelOptions(settings.providers) : []);
    }
    setLooks(clothes);
    setSelections({});
  }, [practiceOwner, configRevision]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function handleSaveReality(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    setError(null);
    setNotice(null);
    try {
      const res = await api.updateWorldReality({
        city: city.trim(),
        latitude: lat.trim() ? Number(lat) : null,
        longitude: lon.trim() ? Number(lon) : null,
        enabled: Boolean(city.trim() && lat.trim() && lon.trim()),
      });
      setReality(res);
      setNotice('位置与真实天气感知已更新。');
    } catch (err) {
      setError(explainError(err));
    }
  }

  async function handleAddDiary(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    if (!diaryTitle.trim() || !diaryContent.trim()) return;
    setError(null);
    try {
      const created = await api.createDiary({
        title: diaryTitle.trim(),
        content: diaryContent.trim(),
        weather_note:
          reality?.weather.status === 'ready'
            ? `${reality.weather.city} ${reality.weather.condition} ${reality.weather.temperature_c ?? ''}℃`
            : null,
      });
      setDiaries((prev) => [created, ...prev]);
      setDiaryTitle('');
      setDiaryContent('');
      setNotice('已记录主观日记（不会写入用户事实记忆）。');
    } catch (err) {
      setError(explainError(err));
    }
  }

  async function handleShareDraft(draft: CreativeDraftRecord): Promise<void> {
    setError(null);
    setNotice(null);
    try {
      const res = await api.shareCreativeDraft(draft.draft_id, { channel: shareChannel });
      const explanation = res.decision === 'share_with_image' ? '可预览图文'
        : res.decision === 'text_only_share' ? '可预览纯文字' : '这次不适合分享';
      setNotice(`分享预览（未发送）：${explanation}。`);
    } catch (err) {
      setError(explainError(err));
    }
  }

  function selectedTargets(draftId: string): {
    primary: CreativeImageTarget | null;
    backup: CreativeImageTarget | null;
  } {
    const { primary, backup } = targets[draftId] ?? { primary: '', backup: '' };
    const toTarget = (key: string): CreativeImageTarget | null => {
      const option = modelOptions.find((item) => item.key === key);
      return option ? { provider_id: option.provider_id, model_id: option.model_id } : null;
    };
    return { primary: toTarget(primary), backup: toTarget(backup) };
  }

  async function handleGenerate(draft: CreativeDraftRecord): Promise<void> {
    const { primary, backup } = selectedTargets(draft.draft_id);
    const problem = describeTargetProblem(primary, backup);
    if (problem || !primary) {
      setError(explainError({ code: 'invalid_request', message: problem ?? '先选主模型', retriable: false }));
      return;
    }
    setError(null);
    setNotice(null);
    setBusyDraft(draft.draft_id);
    try {
      const res = await api.generateCreativeDraft(draft.draft_id, {
        targets: backup ? [primary, backup] : [primary],
        ...(practiceOwner ? { appearance: {
          ...(selections[draft.draft_id] ?? { signature: '' }), config_revision: configRevision,
        } } : {}),
      });
      setDrafts((prev) => prev.map((d) => (d.draft_id === draft.draft_id ? { ...d, ...res.draft } : d)));
      // The draft card owns running, rejected and uncertain states.
      setNotice(res.draft.generation_state === 'ready' ? '插画已生成。' : null);
    } catch (err) {
      setError(explainError(err));
      try {
        await refreshDrafts();
      } catch {
        // Keep primary error intact.
      }
    } finally {
      setBusyDraft(null);
    }
  }

  async function handleRefreshDrafts(): Promise<void> {
    setError(null);
    try {
      await refreshDrafts();
    } catch (err) {
      setError(explainError(err));
    }
  }

  return (
    <div className="mem-content" data-testid="world-extras-panel">
      {notice ? <div className="kb__notice" role="status">{notice}</div> : null}
      {error ? (
        <div className="kb__error" role="alert">
          <strong>{error.reason}</strong>
          {error.hint ? <p>{error.hint}</p> : null}
        </div>
      ) : null}

      <WorldRealitySection
        reality={reality}
        city={city}
        lat={lat}
        lon={lon}
        onCityChange={setCity}
        onLatChange={setLat}
        onLonChange={setLon}
        onSubmit={(e) => void handleSaveReality(e)}
      />

      <WorldDiarySection
        diaries={diaries}
        title={diaryTitle}
        content={diaryContent}
        onTitleChange={setDiaryTitle}
        onContentChange={setDiaryContent}
        onSubmit={(e) => void handleAddDiary(e)}
      />

      <WorldCreativeSection
        looks={looks}
        selections={selections}
        onAppearanceChange={(id, next) => setSelections(prev => ({ ...prev, [id]: next }))}
        drafts={drafts}
        shareChannel={shareChannel}
        modelOptions={modelOptions}
        targets={targets}
        busyDraft={busyDraft}
        onShareChannelChange={setShareChannel}
        onRefresh={() => void handleRefreshDrafts()}
        onTargetChange={(draftId, field, value) =>
          setTargets((prev) => ({
            ...prev,
            [draftId]: {
              primary: field === 'primary' ? value : (prev[draftId]?.primary ?? ''),
              backup: field === 'backup' ? value : (prev[draftId]?.backup ?? ''),
            },
          }))
        }
        selectedTargets={selectedTargets}
        onGenerate={(draft) => void handleGenerate(draft)}
        onShare={(draft) => void handleShareDraft(draft)}
      />

      {practiceOwner && <ReflectionDisclosure />}
      {practiceOwner && <PrivateDrafts />}
      {practiceOwner ? <PrivatePracticeDisclosure /> : null}
      <LivingSoulOpsPanel />
    </div>
  );
}
