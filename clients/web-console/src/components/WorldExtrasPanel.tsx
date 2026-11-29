import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { CreativeDraftRecord, DiaryEntryRecord, WorldRealityResponse } from '../types';
import { LivingSoulOpsPanel } from './LivingSoulOpsPanel';

export function WorldExtrasPanel(): React.ReactElement {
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

  const load = useCallback(async (signal?: AbortSignal) => {
    setError(null);
    try {
      const [r, d, c] = await Promise.all([
        api.worldReality(signal),
        api.listDiary(signal),
        api.listCreativeDrafts(signal),
      ]);
      if (!signal?.aborted) {
        setReality(r);
        setCity(r.config.city || '');
        setLat(r.config.latitude != null ? String(r.config.latitude) : '');
        setLon(r.config.longitude != null ? String(r.config.longitude) : '');
        setDiaries(d.entries);
        setDrafts(c.drafts);
      }
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    }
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
    try {
      const res = await api.shareCreativeDraft(draft.draft_id, { channel: shareChannel });
      setDrafts((prev) => prev.map((d) => (d.draft_id === draft.draft_id ? res.draft : d)));
      setNotice(`渠道 ${shareChannel} 裁决：${res.decision}（${res.reason}）`);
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
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <h2>模拟拍照与创作分享草稿</h2>
          <label className="mem-field mem-field--inline">
            <span>目标平台</span>
            <select value={shareChannel} onChange={(e) => setShareChannel(e.target.value)}>
              <option value="web">Web 控制台（带图）</option>
              <option value="onebot">OneBot / NapCat（带图）</option>
              <option value="qqbot">QQ 官方机器人（降级纯文本）</option>
              <option value="bilibili">B站（降级纯文本）</option>
            </select>
          </label>
        </div>
        {drafts.length === 0 ? (
          <p className="panel__note" style={{ marginTop: 8 }}>暂无创作草稿；日程推理自然触发模拟拍照或随手画时将出现在这里。</p>
        ) : (
          <ul className="mem-core-list" style={{ marginTop: 10 }}>
            {drafts.map((draft) => (
              <li key={draft.draft_id} className="mem-core-item">
                <div className="mem-core-item__head">
                  <span className="mem-core-item__label">{draft.kind === 'photo_share' ? '模拟拍照' : '随手创作'}</span>
                  <span className="mem-core-item__meta">{draft.state}{draft.note ? ` · ${draft.note}` : ''}</span>
                </div>
                <p className="mem-core-item__text">{draft.caption}</p>
                <div className="mem-core-item__actions">
                  <button type="button" className="btn mem-action" onClick={() => void handleShareDraft(draft)}>
                    按所选平台试发
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      <LivingSoulOpsPanel />
    </div>
  );
}
