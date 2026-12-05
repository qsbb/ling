import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import {
  canStartGeneration,
  describeGeneration,
  describeTargetProblem,
  generateActionLabel,
  generationStateOf,
} from '../creativeGeneration';
import {
  EMPTY_OUTFIT_DRAFT,
  OUTFIT_FORMALITY_OPTIONS,
  OUTFIT_WEATHER_OPTIONS,
  draftFromItem,
  nextOutfitId,
  outfitPayload,
  toggleWeather,
  type OutfitDraft,
} from '../wardrobe';
import type {
  CreativeDraftRecord,
  CreativeImageTarget,
  DiaryEntryRecord,
  ProviderView,
  WardrobeItem,
  WorldRealityResponse,
} from '../types';
import { LivingSoulOpsPanel } from './LivingSoulOpsPanel';
import { PrivatePracticeDisclosure } from './PrivatePracticePanel';

/** 供应商下能被生图网关使用的模型：这家得是兼容供应商、已启用、有地址和模型。 */
interface ImageModelOption {
  key: string;
  provider_id: string;
  model_id: string;
  label: string;
}

/**
 * 候选来自**已发布**的设置（`GET /v1/settings/config`），不是本地草稿：
 * 生图走的是生效配置，拿草稿里的组合去请求只会得到 422。
 */
export function imageModelOptions(providers: readonly ProviderView[]): ImageModelOption[] {
  const options: ImageModelOption[] = [];
  for (const provider of providers) {
    if (provider.kind !== 'openai_compatible' || !provider.enabled) continue;
    if (!provider.base_url) continue;
    for (const model of provider.models ?? []) {
      if (!model.enabled) continue;
      options.push({
        key: `${provider.provider_id}\u0000${model.model_id}`,
        provider_id: provider.provider_id,
        model_id: model.model_id,
        label: `${provider.provider_id} · ${model.model_id}`,
      });
    }
  }
  return options;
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

  /** 主备选择：`draft_id → 目标 key`。两张图各自记，不共用一个。 */
  const [targets, setTargets] = useState<Record<string, { primary: string; backup: string }>>({});
  const [busyDraft, setBusyDraft] = useState<string | null>(null);
  const [modelOptions, setModelOptions] = useState<ImageModelOption[]>([]);

  const [wardrobe, setWardrobe] = useState<WardrobeItem[]>([]);
  const [outfitDraft, setOutfitDraft] = useState<OutfitDraft>(EMPTY_OUTFIT_DRAFT);
  const [wardrobeBusy, setWardrobeBusy] = useState(false);

  const load = useCallback(async (signal?: AbortSignal) => {
    setError(null);
    try {
      const [r, d, c, w, settings] = await Promise.all([
        api.worldReality(signal),
        api.listDiary(signal),
        api.listCreativeDrafts(signal),
        api.listWardrobe(signal),
        // 设置读失败不该连坐整个世界页：候选取不到时生图入口只是不可用。
        api.settingsConfig().catch(() => null),
      ]);
      if (!signal?.aborted) {
        setReality(r);
        setCity(r.config.city || '');
        setLat(r.config.latitude != null ? String(r.config.latitude) : '');
        setLon(r.config.longitude != null ? String(r.config.longitude) : '');
        setDiaries(d.entries);
        setDrafts(c.drafts);
        setWardrobe(w.items);
        setModelOptions(settings ? imageModelOptions(settings.providers) : []);
      }
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    }
  }, []);

  /**
   * 拿回服务端的权威状态：草稿的生图进度**和**衣橱。
   *
   * 两者一起刷，是因为它们会互相影响——生图会把当日穿搭并进画面提示词，
   * 而衣橱里改过的标签在下一张图上才生效。只刷一半会让界面显示一个
   * "其中一项是真的"的混合状态。
   *
   * 409 与中断之后也走这里：那时服务端可能已经认领了草稿，本地状态一定旧了。
   */
  const refreshDrafts = useCallback(async () => {
    const [creative, clothes] = await Promise.all([
      api.listCreativeDrafts(),
      api.listWardrobe(),
    ]);
    setDrafts(creative.drafts);
    setWardrobe(clothes.items);
  }, []);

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

  function targetOf(draftId: string): { primary: string; backup: string } {
    return targets[draftId] ?? { primary: '', backup: '' };
  }

  function optionByKey(key: string): ImageModelOption | undefined {
    return modelOptions.find((option) => option.key === key);
  }

  function selectedTargets(draftId: string): {
    primary: CreativeImageTarget | null;
    backup: CreativeImageTarget | null;
  } {
    const { primary, backup } = targetOf(draftId);
    const toTarget = (key: string): CreativeImageTarget | null => {
      const option = optionByKey(key);
      return option ? { provider_id: option.provider_id, model_id: option.model_id } : null;
    };
    return { primary: toTarget(primary), backup: toTarget(backup) };
  }

  async function handleGenerate(draft: CreativeDraftRecord): Promise<void> {
    const { primary, backup } = selectedTargets(draft.draft_id);
    const problem = describeTargetProblem(primary, backup);
    if (problem || !primary) {
      setError({ ...explainError(new Error(problem ?? '先选主模型')) });
      return;
    }
    setError(null);
    setNotice(null);
    setBusyDraft(draft.draft_id);
    try {
      const res = await api.generateCreativeDraft(draft.draft_id, {
        targets: backup ? [primary, backup] : [primary],
      });
      setDrafts((prev) => prev.map((d) => (d.draft_id === draft.draft_id ? res.draft : d)));
      setNotice(
        res.draft.generation_state === 'ready'
          ? '插画已生成。'
          : '生成已提交，结果未就绪；刷新可看到最新状态。',
      );
    } catch (err) {
      const explained = explainError(err);
      // 409/中断之后**不重试**：服务端可能已经在调用上游。拉一次权威状态即可。
      setError(explained);
      try {
        await refreshDrafts();
      } catch {
        // 刷新失败不覆盖主错误：原错误更能说明发生了什么。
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

  async function handleSaveOutfit(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    const payload = outfitPayload(outfitDraft);
    if ('error' in payload) {
      setError({ ...explainError(new Error(payload.error)) });
      return;
    }
    setError(null);
    setNotice(null);
    setWardrobeBusy(true);
    const outfitId =
      outfitDraft.outfit_id ||
      nextOutfitId(
        wardrobe.map((item) => item.outfit_id),
        Date.now(),
      );
    try {
      const res = await api.saveWardrobeItem(outfitId, payload.body);
      setWardrobe((prev) => {
        const exists = prev.some((item) => item.outfit_id === res.item.outfit_id);
        return exists
          ? prev.map((item) => (item.outfit_id === res.item.outfit_id ? res.item : item))
          : [res.item, ...prev];
      });
      setNotice(`已保存「${res.item.name}」。`);
      setOutfitDraft(EMPTY_OUTFIT_DRAFT);
    } catch (err) {
      setError(explainError(err));
    } finally {
      setWardrobeBusy(false);
    }
  }

  async function handleDeleteOutfit(item: WardrobeItem): Promise<void> {
    setError(null);
    try {
      await api.deleteWardrobeItem(item.outfit_id);
      setWardrobe((prev) => prev.filter((entry) => entry.outfit_id !== item.outfit_id));
      setNotice(`已删除「${item.name}」。`);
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

      <section className="panel mem-section">
        <h2>位置与真实天气感知</h2>
        <p className="panel__note">
          {reality?.weather.status === 'ready'
            ? `${reality.weather.city} · ${reality.weather.condition} · ${reality.weather.temperature_c}℃`
            : reality?.weather.note || '未配置位置时绝不编造天气。'}
        </p>
        <form className="mem-core-form" onSubmit={(e) => void handleSaveReality(e)}>
          <div className="mem-core-form__grid">
            <label className="mem-field">
              <span>城市</span>
              <input value={city} placeholder="例如：上海" onChange={(e) => setCity(e.target.value)} />
            </label>
            <label className="mem-field">
              <span>纬度</span>
              <input value={lat} placeholder="31.23" onChange={(e) => setLat(e.target.value)} />
            </label>
            <label className="mem-field">
              <span>经度</span>
              <input value={lon} placeholder="121.47" onChange={(e) => setLon(e.target.value)} />
            </label>
          </div>
          <div className="mem-form-actions">
            <button type="submit" className="btn btn--primary mem-action">保存并同步天气</button>
          </div>
        </form>
      </section>

      <section className="panel mem-section">
        <h2>角色日记（主观感受 · 不入事实库）</h2>
        <form className="mem-core-form" onSubmit={(e) => void handleAddDiary(e)}>
          <label className="mem-field">
            <span>日记标题</span>
            <input value={diaryTitle} placeholder="例如：窗外下起小雨的一晚" onChange={(e) => setDiaryTitle(e.target.value)} />
          </label>
          <label className="mem-field">
            <span>正文</span>
            <textarea value={diaryContent} rows={3} placeholder="记录第一人称主观感受…" onChange={(e) => setDiaryContent(e.target.value)} />
          </label>
          <div className="mem-form-actions">
            <button type="submit" className="btn btn--primary mem-action" disabled={!diaryTitle.trim() || !diaryContent.trim()}>
              写入日记
            </button>
          </div>
        </form>
        <ul className="mem-core-list" style={{ marginTop: 12 }}>
          {diaries.map((entry) => (
            <li key={entry.entry_id} className="mem-core-item">
              <div className="mem-core-item__head">
                <span className="mem-core-item__label">{entry.title}</span>
                <span className="mem-core-item__meta">{entry.date} · {entry.mood}{entry.weather_note ? ` · ${entry.weather_note}` : ''}</span>
              </div>
              <p className="mem-core-item__text">{entry.content}</p>
            </li>
          ))}
        </ul>
      </section>

      <section className="panel mem-section">
        <h2>衣橱</h2>
        <p className="panel__note">
          日程生图时会把当日穿搭的英文标签并进画面提示词；没有匹配的穿搭就只按日记提示词画。
        </p>
        <form className="mem-core-form" onSubmit={(e) => void handleSaveOutfit(e)}
          data-testid="wardrobe-form">
          <div className="mem-core-form__grid">
            <label className="mem-field">
              <span>名称</span>
              <input value={outfitDraft.name} maxLength={80}
                onChange={(e) => setOutfitDraft((prev) => ({ ...prev, name: e.target.value }))} />
            </label>
            <label className="mem-field">
              <span>中文描述</span>
              <input value={outfitDraft.description_zh} maxLength={500}
                onChange={(e) => setOutfitDraft((prev) => ({ ...prev, description_zh: e.target.value }))} />
            </label>
            <label className="mem-field">
              <span>英文生图标签</span>
              <input value={outfitDraft.prompt_tags_en} maxLength={500}
                placeholder="linen coat, cream sneakers"
                onChange={(e) => setOutfitDraft((prev) => ({ ...prev, prompt_tags_en: e.target.value }))} />
            </label>
            <label className="mem-field">
              <span>场合</span>
              <select value={outfitDraft.formality}
                onChange={(e) =>
                  setOutfitDraft((prev) => ({
                    ...prev,
                    formality: e.target.value as OutfitDraft['formality'],
                  }))
                }>
                {OUTFIT_FORMALITY_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </select>
            </label>
          </div>
          <div role="group" aria-label="适合天气" className="wardrobe-weather">
            {OUTFIT_WEATHER_OPTIONS.map((option) => (
              <label key={option.value} className="wardrobe-weather__item">
                <input
                  type="checkbox"
                  checked={outfitDraft.weather_suitability.includes(option.value)}
                  onChange={() =>
                    setOutfitDraft((prev) => ({
                      ...prev,
                      weather_suitability: toggleWeather(prev.weather_suitability, option.value),
                    }))
                  }
                />
                {option.label}
              </label>
            ))}
          </div>
          <div className="mem-form-actions">
            <button type="submit" className="btn btn--primary mem-action" disabled={wardrobeBusy}>
              {outfitDraft.outfit_id ? '保存修改' : '新增穿搭'}
            </button>
            {outfitDraft.outfit_id ? (
              <button type="button" className="btn mem-action"
                onClick={() => setOutfitDraft(EMPTY_OUTFIT_DRAFT)}>
                取消编辑
              </button>
            ) : null}
          </div>
        </form>
        {wardrobe.length === 0 ? (
          <p className="panel__note">衣橱还是空的。加一套之后，她按天气和场合挑衣服。</p>
        ) : (
          <ul className="mem-core-list" style={{ marginTop: 10 }}>
            {wardrobe.map((item) => (
              <li key={item.outfit_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">{item.name}</span>
                  <span className="mem-core-item__meta">
                    {OUTFIT_FORMALITY_OPTIONS.find((o) => o.value === item.formality)?.label ?? item.formality}
                    {' · '}
                    {item.weather_suitability
                      .map((w) => OUTFIT_WEATHER_OPTIONS.find((o) => o.value === w)?.label ?? w)
                      .join('/')}
                  </span>
                </div>
                <p className="mem-core-item__text">{item.description_zh}</p>
                <div className="mem-core-item__actions">
                  <button type="button" className="btn mem-action"
                    onClick={() => setOutfitDraft(draftFromItem(item))}>
                    编辑
                  </button>
                  <button type="button" className="btn mem-action" onClick={() => void handleDeleteOutfit(item)}>
                    删除
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="panel mem-section">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <h2>模拟拍照与创作分享草稿</h2>
          <div style={{ display: 'flex', gap: 10, alignItems: 'flex-end', flexWrap: 'wrap' }}>
            <button type="button" className="btn mem-action" onClick={() => void handleRefreshDrafts()}>
              刷新草稿状态
            </button>
            <label className="mem-field mem-field--inline">
              <span>预览平台</span>
              <select value={shareChannel} onChange={(e) => setShareChannel(e.target.value)}>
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
          <p className="panel__note" style={{ marginTop: 8 }}>暂无创作草稿；日程推理自然触发模拟拍照或随手画时将出现在这里。</p>
        ) : (
          <ul className="mem-core-list" style={{ marginTop: 10 }}>
            {drafts.map((draft) => {
              const { primary, backup } = targetOf(draft.draft_id);
              const state = generationStateOf(draft);
              const canStart = canStartGeneration(draft);
              const busy = busyDraft === draft.draft_id;
              return (
                <li key={draft.draft_id} className="mem-core-item" data-testid={`creative-${draft.draft_id}`}>
                  <div className="mem-core-item__head">
                    <span className="mem-core-item__label">{draft.kind === 'photo_share' ? '模拟拍照' : '随手创作'}</span>
                    <span className="mem-core-item__meta">
                      草稿
                    </span>
                  </div>
                  <p className="mem-core-item__text">{draft.caption}</p>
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
                      <select value={primary}
                        disabled={!canStart || busy}
                        onChange={(e) =>
                          setTargets((prev) => ({
                            ...prev,
                            [draft.draft_id]: { primary: e.target.value, backup: prev[draft.draft_id]?.backup ?? '' },
                          }))
                        }>
                        <option value="">选择供应商与模型</option>
                        {modelOptions.map((option) => (
                          <option key={option.key} value={option.key}>{option.label}</option>
                        ))}
                      </select>
                    </label>
                    <label className="mem-field mem-field--inline">
                      <span>备用模型</span>
                      <select value={backup}
                        disabled={!canStart || busy}
                        onChange={(e) =>
                          setTargets((prev) => ({
                            ...prev,
                            [draft.draft_id]: { primary: prev[draft.draft_id]?.primary ?? '', backup: e.target.value },
                          }))
                        }>
                        <option value="">不用备用</option>
                        {modelOptions.map((option) => (
                          <option key={option.key} value={option.key}>{option.label}</option>
                        ))}
                      </select>
                    </label>
                  </div>
                  {describeTargetProblem(selectedTargets(draft.draft_id).primary, selectedTargets(draft.draft_id).backup) ? (
                    <p className="panel__note" role="status">
                      {describeTargetProblem(selectedTargets(draft.draft_id).primary, selectedTargets(draft.draft_id).backup)}
                    </p>
                  ) : null}
                  <div className="mem-core-item__actions">
                    <button type="button" className="btn btn--primary mem-action"
                      data-testid={`creative-generate-${draft.draft_id}`}
                      disabled={!canStart || busy}
                      onClick={() => void handleGenerate(draft)}>
                      {generateActionLabel(draft, busy)}
                    </button>
                    <button type="button" className="btn mem-action" onClick={() => void handleShareDraft(draft)}>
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

      {practiceOwner ? <PrivatePracticeDisclosure /> : null}
      <LivingSoulOpsPanel />
    </div>
  );
}
