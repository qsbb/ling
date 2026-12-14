import { useCallback, useEffect, useMemo, useState, type ReactElement } from 'react';
import { api } from '../../api';
import { explainError } from '../../errors';
import { emotionLabel } from '../../stickerEmotions';
import type { StickerRecord } from '../../types';
import './emoji-sticker-panel.css';

type PanelTab = 'emoji' | 'stickers';
type EmojiCategoryKey = 'faces' | 'gestures' | 'daily' | 'symbols';

interface EmojiCategory {
  key: EmojiCategoryKey;
  label: string;
  items: readonly string[];
}

const EMOJI_CATEGORIES: readonly EmojiCategory[] = [
  {
    key: 'faces',
    label: '表情',
    items: [
      '😀', '😄', '😁', '😆', '😅', '😂', '🤣', '😊',
      '😇', '🙂', '😉', '😌', '😍', '🥰', '😘', '😋',
      '😜', '🤪', '🤨', '🧐', '🤓', '😎', '🥳', '😏',
      '😒', '😔', '😢', '😭', '😤', '😮', '😳', '🥺',
      '😴', '🤔', '🤭', '🤫', '😬', '🫠', '🫣', '🥹',
    ],
  },
  {
    key: 'gestures',
    label: '手势',
    items: [
      '👋', '🤚', '👌', '✌️', '🤞', '🤟', '🤘', '🤙',
      '👍', '👎', '👏', '🙌', '🫶', '🤝', '🙏', '💪',
      '☝️', '👆', '👇', '👈', '👉', '✍️', '🫡', '🫂',
    ],
  },
  {
    key: 'daily',
    label: '日常',
    items: [
      '☕', '🍵', '🧋', '🍰', '🍜', '🍱', '🍙', '🍎',
      '🌙', '⭐', '☀️', '⛅', '🌧️', '❄️', '🌈', '🌸',
      '🌿', '🍀', '🐱', '🐶', '🐰', '🦊', '🎵', '🎧',
      '📚', '✏️', '💻', '📷', '🎁', '🎈', '🎉', '🕯️',
    ],
  },
  {
    key: 'symbols',
    label: '符号',
    items: [
      '❤️', '🧡', '💛', '💚', '💙', '💜', '🤍', '🤎',
      '💔', '❣️', '💕', '💖', '✨', '💫', '🔥', '💥',
      '💬', '💭', '💤', '💯', '✅', '❌', '❗', '❓',
    ],
  },
];

export function EmojiStickerPanel({
  open,
  onSelectEmoji,
  onSelectSticker,
  onPreviewImage,
  onClose,
}: {
  open: boolean;
  onSelectEmoji: (emoji: string) => void;
  onSelectSticker?: (sticker: { id: string; label: string; imageUrl: string }) => void;
  onPreviewImage?: (src: string, alt?: string) => void;
  onClose: () => void;
}): ReactElement | null {
  const [tab, setTab] = useState<PanelTab>('emoji');
  const [category, setCategory] = useState<EmojiCategoryKey>('faces');
  const [stickers, setStickers] = useState<StickerRecord[]>([]);
  const [emotionTags, setEmotionTags] = useState<string[]>([]);
  const [selectedEmotion, setSelectedEmotion] = useState<string>('');
  const [stickersLoaded, setStickersLoaded] = useState(false);
  const [loadingStickers, setLoadingStickers] = useState(false);
  const [stickerError, setStickerError] = useState<string | null>(null);

  const loadStickers = useCallback(async (signal?: AbortSignal) => {
    setLoadingStickers(true);
    setStickerError(null);
    try {
      const response = await api.listStickers(signal);
      if (signal?.aborted) return;
      setStickers(Array.isArray(response.items) ? response.items : []);
      setEmotionTags(Array.isArray(response.emotion_tags) ? response.emotion_tags : []);
      setStickersLoaded(true);
    } catch (error) {
      if (signal?.aborted) return;
      setStickerError(explainError(error).reason);
    } finally {
      if (!signal?.aborted) setLoadingStickers(false);
    }
  }, []);

  useEffect(() => {
    if (!open || tab !== 'stickers' || stickersLoaded) return;
    const controller = new AbortController();
    void loadStickers(controller.signal);
    return () => {
      controller.abort();
      setLoadingStickers(false);
    };
  }, [open, tab, stickersLoaded, loadStickers]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
      }
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [open, onClose]);

  const activeCategory = useMemo(
    () => EMOJI_CATEGORIES.find((item) => item.key === category) ?? EMOJI_CATEGORIES[0]!,
    [category],
  );

  const availableEmotions = useMemo(() => {
    const tags = new Set<string>(emotionTags);
    for (const item of stickers) {
      if (item.emotion) tags.add(item.emotion);
    }
    return Array.from(tags);
  }, [emotionTags, stickers]);

  const filteredStickers = useMemo(() => {
    if (!selectedEmotion) return stickers;
    return stickers.filter((item) => item.emotion === selectedEmotion);
  }, [stickers, selectedEmotion]);

  if (!open) return null;

  return (
    <section
      className="emoji-sticker-panel"
      aria-label="表情与表情包"
      data-testid="emoji-sticker-panel"
    >
      <header className="emoji-sticker-panel__head">
        <div className="emoji-sticker-panel__tabs" role="tablist" aria-label="表情分类">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'emoji'}
            className={`emoji-sticker-panel__tab${tab === 'emoji' ? ' is-active' : ''}`}
            data-testid="emoji-tab-unicode"
            onClick={() => setTab('emoji')}
          >
            常用表情
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'stickers'}
            className={`emoji-sticker-panel__tab${tab === 'stickers' ? ' is-active' : ''}`}
            data-testid="emoji-tab-stickers"
            onClick={() => setTab('stickers')}
          >
            表情包
            {stickersLoaded ? (
              <span className="emoji-sticker-panel__count">{stickers.length}</span>
            ) : null}
          </button>
        </div>
        <button
          type="button"
          className="emoji-sticker-panel__close"
          aria-label="收起表情面板"
          data-testid="emoji-panel-close"
          onClick={onClose}
        >
          ×
        </button>
      </header>

      {tab === 'emoji' ? (
        <div className="emoji-sticker-panel__body" role="tabpanel">
          <div className="emoji-sticker-panel__cats" role="group" aria-label="表情分组">
            {EMOJI_CATEGORIES.map((item) => (
              <button
                key={item.key}
                type="button"
                className={`emoji-sticker-panel__pill${category === item.key ? ' is-active' : ''}`}
                aria-pressed={category === item.key}
                onClick={() => setCategory(item.key)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <div className="emoji-sticker-panel__emoji-grid">
            {activeCategory.items.map((emoji) => (
              <button
                key={emoji}
                type="button"
                className="emoji-sticker-panel__emoji-btn"
                aria-label={`插入表情 ${emoji}`}
                onClick={() => onSelectEmoji(emoji)}
              >
                {emoji}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <div className="emoji-sticker-panel__body" role="tabpanel">
          {availableEmotions.length > 0 ? (
            <div className="emoji-sticker-panel__cats" role="group" aria-label="情绪标签筛选">
              <button
                type="button"
                className={`emoji-sticker-panel__pill${selectedEmotion === '' ? ' is-active' : ''}`}
                aria-pressed={selectedEmotion === ''}
                onClick={() => setSelectedEmotion('')}
              >
                全部
              </button>
              {availableEmotions.map((tag) => (
                <button
                  key={tag}
                  type="button"
                  className={`emoji-sticker-panel__pill${selectedEmotion === tag ? ' is-active' : ''}`}
                  aria-pressed={selectedEmotion === tag}
                  onClick={() => setSelectedEmotion(tag)}
                >
                  {emotionLabel(tag)}
                </button>
              ))}
            </div>
          ) : null}

          {loadingStickers ? (
            <p className="emoji-sticker-panel__state" data-testid="sticker-panel-loading">
              <span className="spinner" aria-hidden="true" />
              正在读取表情包库…
            </p>
          ) : stickerError ? (
            <div className="emoji-sticker-panel__state emoji-sticker-panel__state--error" role="alert">
              <span>{stickerError}</span>
              <button
                type="button"
                className="button button--small"
                onClick={() => void loadStickers()}
              >
                重试
              </button>
            </div>
          ) : filteredStickers.length === 0 ? (
            <p className="emoji-sticker-panel__state" data-testid="sticker-panel-empty">
              {stickers.length === 0
                ? '表情包库暂时为空，可在「系统 → 对话设置 → 表情包」中上传表情包。'
                : '该情绪分类下暂无表情包。'}
            </p>
          ) : (
            <>
              {onSelectSticker ? (
                <p className="emoji-sticker-panel__hint">
                  点击表情包直接发送{onPreviewImage ? ' · 点右上角「大图」可缩放预览' : ''}
                </p>
              ) : null}
              <div className="emoji-sticker-panel__sticker-grid" data-testid="sticker-panel-grid">
                {filteredStickers.map((item) => (
                  <div
                    key={item.sticker_id}
                    className="emoji-sticker-panel__sticker-card"
                    data-testid={`chat-sticker-${item.sticker_id}`}
                  >
                    <button
                      type="button"
                      className="emoji-sticker-panel__sticker-pick"
                      data-testid={`chat-sticker-send-${item.sticker_id}`}
                      aria-label={`发送表情包 ${item.label}`}
                      title={
                        item.caption
                          ? `点击发送 · ${item.caption}`
                          : `点击发送：${item.label}`
                      }
                      onClick={() =>
                        onSelectSticker?.({
                          id: item.sticker_id,
                          label: item.label,
                          imageUrl: item.image_url,
                        })
                      }
                    >
                      <span className="emoji-sticker-panel__sticker-thumb">
                        <img src={item.image_url} alt={item.label} loading="lazy" />
                      </span>
                      <span className="emoji-sticker-panel__sticker-label">{item.label}</span>
                    </button>
                    {onPreviewImage ? (
                      <button
                        type="button"
                        className="emoji-sticker-panel__sticker-preview"
                        data-testid={`chat-sticker-preview-${item.sticker_id}`}
                        aria-label={`预览表情包 ${item.label}`}
                        title="查看大图"
                        onClick={(event) => {
                          event.stopPropagation();
                          onPreviewImage(item.image_url, item.label);
                        }}
                      >
                        大图
                      </button>
                    ) : null}
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
}
