import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { PlatformCapability, StickerFrequency, StickerRecord } from '../types';
import '../stickers.css';

const EMOTION_LABELS: Record<string, string> = {
  happy: '开心',
  playful: '调皮 / 撒娇',
  speechless: '无语',
  confused: '疑惑',
  shy: '害羞',
  goodnight: '晚安',
  cheer: '加油 / 鼓励',
};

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
  const [emotion, setEmotion] = useState('happy');
  const [uploading, setUploading] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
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
      setNotice(`已添加「${EMOTION_LABELS[emotion] ?? emotion}」表情包。`);
    } catch (err) {
      setError(explainError(err));
    } finally {
      setUploading(false);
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
      <section className="panel">
        <div className="stk__head">
          <div>
            <h2>情绪联动表情包</h2>
            <p className="page__hint">按当前情绪自然发送匹配表情；不支持表情包的接入器会自动静默降级为纯文本。</p>
          </div>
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

        <div className="stk__upload-bar">
          <input
            type="text"
            className="stk__input"
            value={label}
            maxLength={40}
            placeholder="表情名称（可选）"
            onChange={(e) => setLabel(e.target.value)}
          />
          <select className="stk__select" value={emotion} onChange={(e) => setEmotion(e.target.value)}>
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
              <div key={item.sticker_id} className="stk__card">
                <img className="stk__img" src={item.image_url} alt={item.label} loading="lazy" />
                <div className="stk__card-meta">
                  <strong>{item.label}</strong>
                  <span>{EMOTION_LABELS[item.emotion] ?? item.emotion}</span>
                </div>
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
  );
}
