import { useEffect, useState } from 'react';
import { api } from '../../api';
import { explainError, type ExplainedError } from '../../errors';
import type { WardrobeItem, WardrobeListResponse } from '../../types';
import {
  EMPTY_OUTFIT_DRAFT,
  OUTFIT_FORMALITY_OPTIONS,
  OUTFIT_WEATHER_OPTIONS,
  draftFromItem,
  nextOutfitId,
  outfitPayload,
  toggleWeather,
  type OutfitDraft,
} from '../../wardrobe';

function WorldWardrobeSection({
  wardrobe,
  outfitDraft,
  busy,
  onDraftChange,
  onSave,
  onDelete, onWear,
}: {
  wardrobe: readonly WardrobeItem[];
  outfitDraft: OutfitDraft;
  busy: boolean;
  onDraftChange: React.Dispatch<React.SetStateAction<OutfitDraft>>;
  onSave: (event: React.FormEvent) => void;
  onDelete: (item: WardrobeItem) => void;
  onWear?: (item: WardrobeItem) => void;
}) {
  return (
    <section className="panel mem-section">
      <h2>衣柜</h2>
      <p className="panel__note">
        选为今日穿搭后，生图时可以带上这套衣服的标签。
      </p>
      <form className="mem-core-form" onSubmit={onSave} data-testid="wardrobe-form">
        <div className="mem-core-form__grid">
          <label className="mem-field">
            <span>名称</span>
            <input
              value={outfitDraft.name}
              maxLength={80}
              onChange={(e) => onDraftChange((prev) => ({ ...prev, name: e.target.value }))}
            />
          </label>
          <label className="mem-field">
            <span>中文描述</span>
            <input
              value={outfitDraft.description_zh}
              maxLength={500}
              onChange={(e) => onDraftChange((prev) => ({ ...prev, description_zh: e.target.value }))}
            />
          </label>
          <label className="mem-field">
            <span>英文生图标签</span>
            <input
              value={outfitDraft.prompt_tags_en}
              maxLength={500}
              placeholder="linen coat, cream sneakers"
              onChange={(e) => onDraftChange((prev) => ({ ...prev, prompt_tags_en: e.target.value }))}
            />
          </label>
          <label className="mem-field">
            <span>场合</span>
            <select
              value={outfitDraft.formality}
              onChange={(e) =>
                onDraftChange((prev) => ({
                  ...prev,
                  formality: e.target.value as OutfitDraft['formality'],
                }))
              }
            >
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
                  onDraftChange((prev) => ({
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
          <button type="submit" className="btn btn--primary mem-action" disabled={busy}>
            {outfitDraft.outfit_id ? '保存修改' : '新增穿搭'}
          </button>
          {outfitDraft.outfit_id ? (
            <button
              type="button"
              className="btn mem-action"
              onClick={() => onDraftChange(EMPTY_OUTFIT_DRAFT)}
            >
              取消编辑
            </button>
          ) : null}
        </div>
      </form>
      {wardrobe.length === 0 ? (
        <p className="panel__note">衣柜里还没有穿搭。</p>
      ) : (
        <ul className="mem-core-list world-section__list">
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
                {onWear && <button type="button" className="btn mem-action" disabled={busy}
                  onClick={() => onWear(item)}>今天穿这套</button>}
                <button
                  type="button"
                  className="btn mem-action"
                  onClick={() => onDraftChange(draftFromItem(item))}
                >
                  编辑
                </button>
                <button type="button" className="btn mem-action" onClick={() => onDelete(item)}>
                  删除
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function Wardrobe({ persona }: { persona?: string }) {
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [today, setToday] = useState<WardrobeListResponse['today']>(null);
  const [date, setDate] = useState('');
  const [reload, setReload] = useState(0);
  const [wardrobe, setWardrobe] = useState<WardrobeItem[]>([]);
  const [outfitDraft, setOutfitDraft] = useState<OutfitDraft>(EMPTY_OUTFIT_DRAFT);
  const [wardrobeBusy, setWardrobeBusy] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    api.listWardrobe(signal, persona).then(data => {
      if (signal.aborted) return;
      setWardrobe(data.items);
      setToday(data.today);
      setDate(data.date ?? '');
      setError(null);
    }, err => { if (!signal.aborted) setError(explainError(err)); });
    return () => controller.abort();
  }, [persona, reload]);

  async function wear(id: string | null) {
    if (!persona || !date) return;
    setWardrobeBusy(true);
    setError(null);
    try {
      const result = await api.changeToday(persona, date, id);
      setToday(result.today);
      setNotice(result.today ? '今日穿搭已更新' : '已清除今日穿搭');
    } catch (err) {
      setError(explainError(err));
    } finally {
      setWardrobeBusy(false);
    }
  }

  async function handleSaveOutfit(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    const payload = outfitPayload(outfitDraft);
    if ('error' in payload) {
      setError(explainError({ code: 'invalid_request', message: payload.error, retriable: false }));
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
      const res = await api.saveWardrobeItem(outfitId, payload.body, persona);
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
      await api.deleteWardrobeItem(item.outfit_id, persona);
      if (today?.outfit_id === item.outfit_id) setToday(null);
      setWardrobe((prev) => prev.filter((entry) => entry.outfit_id !== item.outfit_id));
      setNotice(`已删除「${item.name}」。`);
    } catch (err) {
      setError(explainError(err));
    }
  }

  return <div className="mem-content">
    <section className="panel look-today">
      <div><h2>今日穿搭</h2><small>{date}</small></div>
      <div><strong>{today?.name || '尚未选定'}</strong>{today && <p>{today.description_zh}</p>}</div>
      {today && <button className="button button--small" disabled={wardrobeBusy} onClick={() => void wear(null)}>清除</button>}
      <button className="button button--small" onClick={() => setReload(n => n + 1)}>刷新衣柜</button>
    </section>
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error.reason}</p>}
      <WorldWardrobeSection
        onWear={persona && date ? item => void wear(item.outfit_id) : undefined}
        wardrobe={wardrobe}
        outfitDraft={outfitDraft}
        busy={wardrobeBusy}
        onDraftChange={setOutfitDraft}
        onSave={(e) => void handleSaveOutfit(e)}
        onDelete={(item) => void handleDeleteOutfit(item)}
      />

  </div>;
}
