import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { navigate } from '../route';
import { EMOTION_LABELS } from '../stickerEmotions';
import type {
  PlatformCapability,
  StickerAutoTagResult,
  StickerFrequency,
  StickerRecord,
} from '../types';
import { StickerCandidatePool, formatPendingBadge } from './StickerCandidatePool';
import '../stickers.css';

type StickerView = 'library' | 'review';

const FREQUENCY_OPTIONS: Array<{ value: StickerFrequency; label: string }> = [
  { value: 'never', label: '从不发送' },
  { value: 'occasional', label: '偶尔（推荐）' },
  { value: 'active', label: '活跃' },
];

export function StickerExpressionPanel(): React.ReactElement {
  const [items, setItems] = useState<StickerRecord[]>([]);
  const [frequency, setFrequency] = useState<StickerFrequency>('occasional');
  const [platforms, setPlatforms] = useState<PlatformCapability[]>([]);
  const [emotionTags, setEmotionTags] = useState<string[]>(Object.keys(EMOTION_LABELS));
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [label, setLabel] = useState('');
  /** 空串 = 先不分类，留给批量自动打标。**不是**"默认开心"。 */
  const [emotion, setEmotion] = useState('');
  const [uploading, setUploading] = useState(false);
  const [tagging, setTagging] = useState(false);
  const [tagResult, setTagResult] = useState<StickerAutoTagResult | null>(null);
  const [needsVisionConfig, setNeedsVisionConfig] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [view, setView] = useState<StickerView>('library');
  const [pendingCount, setPendingCount] = useState<number | null>(null);
  const pendingBadge = formatPendingBadge(pendingCount);

  /** `quiet`：待审池收录后的后台刷新，不闪加载态、不清掉当前提示。 */
  const load = useCallback(async (signal?: AbortSignal, quiet = false) => {
    if (!quiet) {
      setLoading(true);
      setError(null);
    }
    try {
      const res = await api.listStickers(signal);
      if (!signal?.aborted) {
        setItems(res.items);
        setFrequency(res.frequency);
        setPlatforms(res.platforms);
        if (res.emotion_tags.length > 0) setEmotionTags(res.emotion_tags);
      }
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function handleFrequency(next: StickerFrequency): Promise<void> {
    setError(null);
    try {
      await api.setStickerFrequency(next);
      setFrequency(next);
      setNotice('表情包发送频率已更新。');
    } catch (err) {
      setError(explainError(err));
    }
  }

  async function handleFileChange(event: React.ChangeEvent<HTMLInputElement>): Promise<void> {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    setUploading(true);
    setError(null);
    setNotice(null);
    try {
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ''));
        reader.onerror = () => reject(new Error('读取图片失败'));
        reader.readAsDataURL(file);
      });
      const created = await api.addSticker({
        label: label.trim() || file.name.replace(/\.[^.]+$/, ''),
        emotion,
        image_url: dataUrl,
        mime_type: file.type || 'image/png',
      });
      setItems((prev) => [created, ...prev]);
      setLabel('');
      setNotice(
        created.emotion
          ? `已添加「${EMOTION_LABELS[created.emotion] ?? created.emotion}」表情包。`
          : '已添加表情包，标签订为空；可以稍后批量自动打标。',
      );
    } catch (err) {
      setError(explainError(err));
    } finally {
      setUploading(false);
    }
  }

  async function handleEmotion(sticker: StickerRecord, next: string): Promise<void> {
    setError(null);
    setNotice(null);
    try {
      const res = await api.setStickerEmotion(sticker.sticker_id, next);
      setItems((prev) => prev.map((item) => (item.sticker_id === sticker.sticker_id ? res.item : item)));
      setEditingId(null);
      setNotice(`「${res.item.label}」已标为${EMOTION_LABELS[res.item.emotion] ?? res.item.emotion}。`);
    } catch (err) {
      setError(explainError(err));
    }
  }

  async function handleAutoTag(): Promise<void> {
    setError(null);
    setNotice(null);
    setNeedsVisionConfig(false);
    setTagging(true);
    try {
      const result = await api.autoTagStickers();
      setTagResult(result);
      // 计数是服务端算的，列表以刷新结果为准：两者不一致时，界面必须显示刷新后的状态。
      const res = await api.listStickers();
      setItems(res.items);
    } catch (err) {
      const explained = explainError(err);
      setError(explained);
      // 409 = 没配视觉模型或还在测试模式。这是**配置没做好**，不是网络问题，
      // 所以给一个能点过去的入口，而不是只说一句失败。
      setNeedsVisionConfig(explained.code === 'config_invalid' || explained.code === 'conflict');
    } finally {
      setTagging(false);
    }
  }

  async function handleDelete(sticker: StickerRecord): Promise<void> {
    setError(null);
    try {
      await api.deleteSticker(sticker.sticker_id);
      setItems((prev) => prev.filter((x) => x.sticker_id !== sticker.sticker_id));
    } catch (err) {
      setError(explainError(err));
    }
  }

  return (
    <div className="stk" data-testid="sticker-expression-panel">
      <div className="stk-tabs" role="tablist" aria-label="表情包分区">
        <button
          type="button"
          role="tab"
          id="stk-tab-library"
          aria-selected={view === 'library'}
          aria-controls="stk-panel-library"
          className={`stk-tabs__tab${view === 'library' ? ' stk-tabs__tab--active' : ''}`}
          data-testid="sticker-tab-library"
          onClick={() => setView('library')}
        >
          已收录图库
          {!loading ? <span className="stk-tabs__count">{items.length}</span> : null}
        </button>
        <button
          type="button"
          role="tab"
          id="stk-tab-review"
          aria-selected={view === 'review'}
          aria-controls="stk-panel-review"
          className={`stk-tabs__tab${view === 'review' ? ' stk-tabs__tab--active' : ''}`}
          data-testid="sticker-tab-review"
          onClick={() => setView('review')}
        >
          偷图待审池
          {pendingBadge ? (
            <span className="stk-tabs__badge" data-testid="sticker-pending-badge" aria-label={`${pendingBadge} 张待审`}>
              {pendingBadge}
            </span>
          ) : null}
        </button>
      </div>

      {/* 两个面板都常驻 DOM（`hidden` 切换）：待审池要在图库页就把角标数出来。 */}
      <div
        role="tabpanel"
        id="stk-panel-review"
        aria-labelledby="stk-tab-review"
        className="stk__view"
        hidden={view !== 'review'}
      >
        <StickerCandidatePool
          onPendingCountChange={setPendingCount}
          onApproved={() => void load(undefined, true)}
        />
      </div>

      <div
        role="tabpanel"
        id="stk-panel-library"
        aria-labelledby="stk-tab-library"
        className="stk__view"
        hidden={view !== 'library'}
      >
        <section className="panel">
          <div className="stk__head">
            <div>
              <h2>情绪联动表情包</h2>
              <p className="page__hint">按当前情绪自然发送匹配表情；不支持表情包的接入器会自动静默降级为纯文本。</p>
            </div>
            <div className="stk__head-actions">
              <button
                type="button"
                className="btn"
                data-testid="sticker-auto-tag"
                disabled={tagging || items.length === 0}
                onClick={() => void handleAutoTag()}
              >
                {tagging ? '自动打标中…' : '批量自动打标'}
              </button>
              <div className="stk__freq" role="group" aria-label="发送频率">
              {FREQUENCY_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  type="button"
                  className={`stk__freq-btn${frequency === opt.value ? ' stk__freq-btn--active' : ''}`}
                  aria-pressed={frequency === opt.value}
                  onClick={() => void handleFrequency(opt.value)}
                >
                    {opt.label}
                </button>
              ))}
              </div>
            </div>
          </div>

          <div className="stk__upload-bar">
            <input
              type="text"
              className="stk__input"
              value={label}
              maxLength={40}
              placeholder="表情名称（可选）"
              onChange={(e) => setLabel(e.target.value)}
            />
            <select
              className="stk__select"
              aria-label="情绪标签"
              value={emotion}
              onChange={(e) => setEmotion(e.target.value)}
            >
              <option value="">先不分类（等自动打标）</option>
              {emotionTags.map((tag) => (
                <option key={tag} value={tag}>{EMOTION_LABELS[tag] ?? tag}</option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn--primary"
              disabled={uploading}
              onClick={() => fileRef.current?.click()}
            >
              {uploading ? '上传中…' : '上传表情图'}
            </button>
            <input
              ref={fileRef}
              type="file"
              accept="image/png,image/gif,image/webp,image/jpeg"
              hidden
              onChange={(e) => void handleFileChange(e)}
            />
          </div>

          {tagResult ? (
            <div className="stk__notice" role="status" data-testid="sticker-auto-tag-result">
              共 {tagResult.total} 张：新标 {tagResult.tagged} 张，保留手工标注 {tagResult.skipped_manual} 张，
              跳过不可用 {tagResult.skipped_invalid} 张。
            </div>
          ) : null}
          {needsVisionConfig ? (
            <div className="stk__error" role="alert">
              <strong>自动打标需要先配好视觉模型</strong>
              <p>
                当前没有可用的感知模型，或还处在测试模式。
                <button type="button" className="link-button" onClick={() => navigate('/settings/model')}>
                  去设置里配置
                </button>
              </p>
            </div>
          ) : null}
          {notice ? <div className="stk__notice" role="status">{notice}</div> : null}
          {error ? (
            <div className="stk__error" role="alert">
              <strong>{error.reason}</strong>
              {error.hint ? <p>{error.hint}</p> : null}
            </div>
          ) : null}

          {!loading && items.length === 0 ? (
            <div className="stk__empty">还没有上传表情包。支持 PNG / GIF / WebP（单张 ≤ 1.5MB）。</div>
          ) : (
            <div className="stk__grid">
              {items.map((item) => (
                <div key={item.sticker_id} className="stk__card" data-testid={`sticker-card-${item.sticker_id}`}>
                  <div className="stk__img-wrap">
                    <img
                      className="stk__img"
                      src={item.image_url}
                      alt={item.label}
                      title={item.caption || undefined}
                      loading="lazy"
                    />
                    {item.auto_collected ? (
                      <span className="stk__badge" title="高置信度自动入库，未经人工审核">自动采集</span>
                    ) : null}
                  </div>
                  <div className="stk__card-meta">
                    <strong>{item.label}</strong>
                    <span>{item.emotion ? EMOTION_LABELS[item.emotion] ?? item.emotion : '未分类'}</span>
                  </div>
                  {editingId === item.sticker_id ? (
                    <select
                      className="stk__select"
                      aria-label={`${item.label} 的情绪标签`}
                      value={item.emotion}
                      onChange={(e) => void handleEmotion(item, e.target.value)}
                    >
                      <option value="" disabled>选择标签</option>
                      {emotionTags.map((tag) => (
                        <option key={tag} value={tag}>{EMOTION_LABELS[tag] ?? tag}</option>
                      ))}
                    </select>
                  ) : (
                    <button
                      type="button"
                      className="btn stk__del"
                      onClick={() => setEditingId(item.sticker_id)}
                    >
                      改标签
                    </button>
                  )}
                  <button type="button" className="btn stk__del" onClick={() => void handleDelete(item)}>
                    删除
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        {platforms.length > 0 ? (
          <section className="panel stk__matrix" data-testid="platform-capability-matrix">
            <h3>各接入平台能力差异</h3>
            <div className="stk__platform-grid">
              {platforms.map((p) => (
                <div key={p.channel} className="stk__platform-card">
                  <div className="stk__platform-name">{p.label}</div>
                  <div className="stk__platform-caps">
                    <span className={p.supports_stickers ? 'stk__cap stk__cap--ok' : 'stk__cap'}>
                      表情包 {p.supports_stickers ? '支持' : '降级文本'}
                    </span>
                    <span className={p.supports_realtime_voice_call ? 'stk__cap stk__cap--ok' : 'stk__cap'}>
                      实时通话 {p.supports_realtime_voice_call ? '支持' : '仅 Web'}
                    </span>
                    <span className={p.supports_interactive_confirmation ? 'stk__cap stk__cap--ok' : 'stk__cap'}>
                      工具确认 {p.supports_interactive_confirmation ? '交互卡片' : '回 Web 确认'}
                    </span>
                  </div>
                  {!p.supports_stickers && p.sticker_degradation_note ? (
                    <p className="stk__platform-note">{p.sticker_degradation_note}</p>
                  ) : null}
                </div>
              ))}
            </div>
          </section>
        ) : null}
      </div>
    </div>
  );
}
