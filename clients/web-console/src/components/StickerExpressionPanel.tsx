import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { navigate } from '../route';
import { FilePicker } from './FilePicker';
import { EditorPane, SectionEditor } from './EditorControls';
import { CheckIcon, DashboardIcon, SlidersIcon } from './Icons';
import { useDialogueSection } from './useDialogueSection';
import { EMOTION_LABELS } from '../stickerEmotions';
import type {
  PlatformCapability,
  StickerAutoTagResult,
  StickerFrequency,
  StickerRecord,
} from '../types';
import { StickerCandidatePool, formatPendingBadge } from './StickerCandidatePool';
import '../stickers.css';

const FREQUENCY_OPTIONS: Array<{ value: StickerFrequency; label: string }> = [
  { value: 'never', label: '从不发送' },
  { value: 'occasional', label: '30 分钟' },
  { value: 'active', label: '5 分钟' },
];

export function StickerExpressionPanel({ children, onDirtyChange, collectionDirty }: {
  children?: React.ReactNode;
  onDirtyChange?: (dirty: boolean) => void;
  collectionDirty?: boolean;
}): React.ReactElement {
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
  const [view, setView] = useDialogueSection('expressions', ['library', 'review', 'collect']);
  const [reviewDirty, setReviewDirty] = useState(false);
  const [changingFrequency, setChangingFrequency] = useState(false);
  const libraryDirty = !!label || !!emotion || uploading;
  useEffect(() => { onDirtyChange?.(reviewDirty || libraryDirty); }, [onDirtyChange, reviewDirty, libraryDirty]);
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
    if (changingFrequency || next === frequency) return;
    setChangingFrequency(true);
    setNotice(null);
    setError(null);
    try {
      const result = await api.setStickerFrequency(next);
      setFrequency(result.frequency);
      setNotice('表情包发送频率已更新。');
    } catch (err) {
      setError(explainError(err));
    } finally {
      setChangingFrequency(false);
    }
  }

  async function handleFileChange(file: File): Promise<void> {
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
      setEmotion('');
      setNotice(
        created.emotion
          ? `已添加「${EMOTION_LABELS[created.emotion] ?? created.emotion}」表情包。`
          : '已添加表情包，标签暂时为空；可以稍后批量自动打标。',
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
      await load(undefined, true);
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

  return (
    <div className="stk" data-testid="sticker-expression-panel">
      <SectionEditor label="表情包分区" current={view} onSelect={setView} sections={[
        { key: 'library', label: '表情图库', icon: <DashboardIcon />,
          detail: loading ? '读取中…' : '已收录 ' + items.length + ' 张', pending: libraryDirty },
        { key: 'review', label: '待审池', icon: <CheckIcon />, pending: reviewDirty,
          detail: '审核与修改标签',
          badge: pendingBadge && <span className="stk-tabs__badge" data-testid="sticker-pending-badge">{pendingBadge}</span> },
        { key: 'collect', label: '自动采集', icon: <SlidersIcon />, detail: '按接收账号设置', pending: collectionDirty },
      ]}>
        <EditorPane active={view === 'collect'}>{children}</EditorPane>
        {/* 待审池常驻，图库页也显示当前待审数量。 */}
        <div role="region" aria-label="待审池" className="stk__view" hidden={view !== 'review'}>
          <StickerCandidatePool onPendingCountChange={setPendingCount} onDirtyChange={setReviewDirty}
            onApproved={() => void load(undefined, true)} />
        </div>
        <div role="region" aria-label="表情图库" className="stk__view" hidden={view !== 'library'}>
          <section className="panel">
            <div className="stk__head">
              <div>
                <h2>情绪联动表情包</h2>
                <p className="page__hint">根据当前情绪选用表情。不支持表情的平台只发送文字。</p>
              </div>
            </div>
            <div className="stk__head-actions">
              <span>最短发送间隔</span>
              <div className="stk__freq" role="group" aria-label="最短发送间隔">
                {FREQUENCY_OPTIONS.map((opt) => (
                  <button
                    key={opt.value}
                    type="button"
                    className={`stk__freq-btn${frequency === opt.value ? ' stk__freq-btn--active' : ''}`}
                    aria-pressed={frequency === opt.value}
                    disabled={changingFrequency || loading}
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
                disabled={uploading}
                aria-label="表情名称"
                placeholder="表情名称（可选）"
                onChange={(e) => setLabel(e.target.value)}
              />
              <select
                className="stk__select"
                aria-label="情绪标签"
                disabled={uploading}
                value={emotion}
                onChange={(e) => setEmotion(e.target.value)}
              >
                <option value="">先不分类（等自动打标）</option>
                {emotionTags.map((tag) => (
                  <option key={tag} value={tag}>{EMOTION_LABELS[tag] ?? tag}</option>
                ))}
              </select>
              <FilePicker
                label={uploading ? '上传中…' : '上传表情图'}
                disabled={uploading}
                accept="image/png,image/gif,image/webp,image/jpeg"
                onPick={handleFileChange}
              />
            </div>

            <div className="stk__head-actions">
              <span>{loading ? '正在读取图库…' : `已收录 ${items.length} 张`}</span>
              <button
                type="button"
                className="btn"
                data-testid="sticker-auto-tag"
                disabled={tagging || items.length === 0}
                onClick={() => void handleAutoTag()}
              >
                {tagging ? '自动打标中…' : '批量自动打标'}
              </button>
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

            {!loading && !error && items.length === 0 ? (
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
                    <StickerDelete item={item} onDeleted={() => {
                      setItems((prev) => prev.filter((x) => x.sticker_id !== item.sticker_id));
                      setNotice(`已删除「${item.label}」。`);
                    }} />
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
                        实时通话 {p.supports_realtime_voice_call ? '支持' : '此渠道不支持'}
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
      </SectionEditor>
    </div>
  );
}

function StickerDelete({ item, onDeleted }: { item: StickerRecord; onDeleted: () => void }) {
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function remove() {
    setDeleting(true);
    setError(null);
    try {
      const result = await api.deleteSticker(item.sticker_id);
      if (result.deleted && result.sticker_id === item.sticker_id) onDeleted();
      else setError('未确认删除，请刷新图库核对。');
    } catch (err) {
      setError(explainError(err).reason);
    } finally {
      setDeleting(false);
    }
  }

  return (
    <>
      <button type="button" className="btn stk__del" disabled={deleting}
        onClick={() => { setConfirming(!confirming); setError(null); }}>
        {confirming ? '取消' : '删除'}
      </button>
      {confirming && (
        <button type="button" className="button button--danger stk__del" disabled={deleting}
          aria-label={`确认删除「${item.label}」`} onClick={() => void remove()}>
          {deleting ? '删除中…' : '确认删除'}
        </button>
      )}
      {error && <small role="alert">{error}</small>}
    </>
  );
}
