import {
  useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState,
  type ClipboardEvent, type DragEvent, type Ref,
} from 'react';
import { api } from '../api';
import type { MediaUploadResponse, PlatformSendState, SendTurnOptions } from '../types';
import { AttachIcon, MicIcon, PlusIcon, SendIcon, StopIcon } from './Icons';
import { AudioInputComposer } from './AudioInputComposer';
import { EmojiStickerPanel } from './chat/EmojiStickerPanel';
import {
  formatQuotedMessageText,
  QuoteComposerBar,
  type QuoteReference,
} from './chat/QuoteBlock';
import './composer.css';

export interface ComposerSelectionBar {
  count: number;
  canBatchPin: boolean;
  onBatchCopy: () => void;
  onBatchPin: () => void;
  onCancel: () => void;
}

export interface ComposerHandle {
  insertPassage: (session: string, passage: string) => string | undefined;
}

export interface ComposerProps {
  ref?: Ref<ComposerHandle>;
  busy: boolean;
  stopping: boolean;
  checking?: boolean;
  disabled: boolean;
  platform?: boolean;
  destinationHint?: string;
  sessionId: string | null;
  onSend: (text: string, options?: SendTurnOptions, onDelivery?: (state: PlatformSendState) => void) => void;
  onRestoreQuote?: (quote: QuoteReference | null) => void;
  onStop: () => void;
  /** 附件或语音改变了服务端数据：让页面刷新消息与会话列表。 */
  onAttached?: () => void;
  quoteTarget?: QuoteReference | null;
  onCancelQuote?: () => void;
  onPreviewImage?: (src: string, alt?: string) => void;
  archived?: boolean;
  onUnarchive?: () => void;
  selectionBar?: ComposerSelectionBar | null;
}

interface Attachment {
  evidenceId: string;
  name: string;
  mime: string;
  previewUrl: string | null;
}

interface RecoverableDraft {
  text: string;
  attachments: Attachment[];
  quote: QuoteReference | null;
  state: 'failed' | 'uncertain' | 'draft';
}

const MAX_HEIGHT = 168;
const ACCEPTED_IMAGE_MIMES = new Set([
  'image/png',
  'image/jpeg',
  'image/jpg',
  'image/webp',
  'image/gif',
]);

function fitDraft(node: HTMLTextAreaElement) {
  node.style.height = 'auto';
  node.style.height = `${Math.min(node.scrollHeight, MAX_HEIGHT)}px`;
}

function isSupportedImageFile(file: File): boolean {
  if (ACCEPTED_IMAGE_MIMES.has(file.type.toLowerCase())) return true;
  return /\.(png|jpe?g|webp|gif)$/i.test(file.name);
}

function supportsAttachment(file: File, platform: boolean): boolean {
  return isSupportedImageFile(file) || (!platform &&
    (['video/mp4', 'video/webm'].includes(file.type.toLowerCase()) || /\.(mp4|webm)$/i.test(file.name)));
}

function createPreviewUrl(file: File): string | null {
  if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return null;
  try {
    return URL.createObjectURL(file);
  } catch {
    return null;
  }
}

function revokePreviewUrl(url: string | null): void {
  if (!url) return;
  if (typeof URL === 'undefined' || typeof URL.revokeObjectURL !== 'function') return;
  try {
    URL.revokeObjectURL(url);
  } catch {
    /* 忽略释放失败 */
  }
}

function SmileIcon({ size = 18 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.7}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable={false}
    >
      <circle cx="12" cy="12" r="9" />
      <path d="M8.5 14.5c1 1.5 2.2 2.2 3.5 2.2s2.5-.7 3.5-2.2" />
      <circle cx="9" cy="10" r="0.8" fill="currentColor" stroke="none" />
      <circle cx="15" cy="10" r="0.8" fill="currentColor" stroke="none" />
    </svg>
  );
}

/**
 * 增强型 IM 底部输入区：
 *
 * - 默认只露 `+`（附件）、表情/表情包、`🎤`（语音）、输入框、发送；
 * - 三个浮层面板互斥（`attach` / `audio` / `emoji`），限制文案只在展开后表达；
 * - 支持 `Ctrl+V` 粘贴与拖拽图片直接上传，并在输入框上方展示缩略图预览条；
 * - 支持引用回复条（`Esc` 快速取消）、多选操作条与归档会话恢复条；
 * - 严格保留中文 IME 双判据与刷新后的 `AudioInputComposer` 任务恢复。
 */
export function Composer({
  ref,
  busy,
  stopping,
  checking = false,
  disabled,
  platform = false,
  destinationHint,
  sessionId,
  onSend,
  onStop,
  onAttached,
  quoteTarget = null,
  onCancelQuote,
  onRestoreQuote,
  onPreviewImage,
  archived = false,
  onUnarchive,
  selectionBar = null,
}: ComposerProps) {
  const [draft, setDraft] = useState({ sessionId, text: '' });
  const text = draft.sessionId === sessionId ? draft.text : '';
  const setText = useCallback((value: string | ((previous: string) => string)) => {
    setDraft((previous) => ({
      sessionId,
      text: typeof value === 'function'
        ? value(previous.sessionId === sessionId ? previous.text : '')
        : value,
    }));
  }, [sessionId]);
  useImperativeHandle(ref, () => ({
    insertPassage(session, passage) {
      if (session !== sessionId || platform || archived || disabled) return '请回到原私聊再试。';
      const next = '「' + passage + '」\n' + text;
      // The Web turn accepts up to 8,000 Unicode characters, including the reader's draft.
      if (Array.from(next.trim()).length > 8000) return '选段和草稿合计超过 8000 字，请缩短选段或草稿。';
      setText(next);
    },
  }), [sessionId, platform, archived, disabled, text, setText]);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const composingRef = useRef(false);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const objectUrlsRef = useRef<Set<string>>(new Set());
  const dragDepthRef = useRef(0);
  const uploadGeneration = useRef(0);

  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [recoverable, setRecoverable] = useState<RecoverableDraft[]>([]);
  const [attachingCount, setAttachingCount] = useState(0);
  const [attachError, setAttachError] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  /** 展开的是哪一块：`attach`（图片）、`audio`（语音）或 `emoji`（表情/表情包）。 */
  const [panel, setPanel] = useState<'attach' | 'audio' | 'emoji' | null>(null);

  const attaching = attachingCount > 0;

  const revokeAllUrls = useCallback(() => {
    for (const url of objectUrlsRef.current) {
      revokePreviewUrl(url);
    }
    objectUrlsRef.current.clear();
  }, []);

  const clearAttachments = useCallback(() => {
    revokeAllUrls();
    setAttachments([]);
    setAttachError(null);
  }, [revokeAllUrls]);

  const removeAttachment = useCallback((evidenceId: string) => {
    setAttachments((current) => {
      const target = current.find((item) => item.evidenceId === evidenceId);
      if (target?.previewUrl) {
        revokePreviewUrl(target.previewUrl);
        objectUrlsRef.current.delete(target.previewUrl);
      }
      return current.filter((item) => item.evidenceId !== evidenceId);
    });
  }, []);

  // A pending upload belongs to the open draft, even when we switch away and back.
  useEffect(() => {
    setAttachingCount(0);
    setRecoverable([]);
    return () => { uploadGeneration.current += 1; };
  }, [sessionId]);

  // 卸载时释放所有本地缩略图 ObjectURL，避免内存泄漏。
  useEffect(() => () => revokeAllUrls(), [revokeAllUrls]);

  /*
   * 刷新或切会话后清空挂起附件，并检查有没有上次未走完的语音任务。
   * 语音区收起时 `AudioInputComposer` 不挂载，所以挂载时读一次恢复键，
   * 有残留就直接展开语音区，把恢复交还给它。
   */
  useEffect(() => {
    clearAttachments();
    setDragOver(false);
    dragDepthRef.current = 0;
    if (!sessionId) {
      setPanel(null);
      return;
    }
    const panelKey = `ling-composer-panel:${sessionId}`;
    let restored: 'attach' | 'audio' | null = null;
    try {
      const remembered = window.sessionStorage.getItem(panelKey);
      if (remembered === 'audio' || remembered === 'attach') restored = remembered;
    } catch {
      /* 存储不可用时按默认收起走。 */
    }
    try {
      const raw = window.localStorage.getItem(`ling-asr:${sessionId}`);
      if (raw) {
        const saved = JSON.parse(raw) as { assetId?: unknown; requestId?: unknown; mode?: unknown };
        if (
          typeof saved.assetId === 'string'
          && typeof saved.requestId === 'string'
          && (saved.mode === 'send' || saved.mode === 'draft')
        ) {
          restored = restored ?? 'audio';
        }
      }
    } catch {
      /* 存储不可用 / 内容坏了：当作没有残留。 */
    }
    setPanel(restored);
  }, [sessionId, clearAttachments]);

  // 记住 attach/audio 展开选择（按会话）；emoji 面板为临时浮层不持久化。
  useEffect(() => {
    if (!sessionId) return;
    try {
      if (panel === 'attach' || panel === 'audio') {
        window.sessionStorage.setItem(`ling-composer-panel:${sessionId}`, panel);
      } else {
        window.sessionStorage.removeItem(`ling-composer-panel:${sessionId}`);
      }
    } catch {
      /* 存储不可用：只是少了记忆，不影响当前交互。 */
    }
  }, [panel, sessionId]);

  // 选中引用回复后自动聚焦输入框，方便直接敲字回复。
  useEffect(() => {
    if (!quoteTarget || archived || selectionBar) return;
    textareaRef.current?.focus();
  }, [quoteTarget, archived, selectionBar]);

  const pickFile = () => {
    if (busy || disabled || archived || !sessionId) return;
    setAttachError(null);
    fileRef.current?.click();
  };

  const upload = useCallback(async (file: File) => {
    if (!sessionId || busy || disabled || archived) return;
    if (!supportsAttachment(file, platform)) {
      setAttachError(`不支持的文件格式（${file.name || file.type || '未知'}），请上传支持的图片${platform ? '' : '或 MP4 / WebM 视频'}。`);
      return;
    }
    const generation = uploadGeneration.current;
    setAttachingCount((n) => n + 1);
    setAttachError(null);
    try {
      const res: MediaUploadResponse = await api.uploadMedia(sessionId, file);
      if (generation !== uploadGeneration.current) return;
      const previewUrl = res.kind === 'video' ? null : createPreviewUrl(file);
      if (previewUrl) objectUrlsRef.current.add(previewUrl);
      const displayName = file.name || `图片.${(res.mime.split('/')[1] || 'png').replace('jpeg', 'jpg')}`;
      setAttachments((current) => {
        const filtered = current.filter((item) => item.evidenceId !== res.evidence_id);
        return [
          ...filtered,
          { evidenceId: res.evidence_id, name: displayName, mime: res.mime, previewUrl },
        ];
      });
      onAttached?.();
    } catch (err) {
      // 服务端对缺授权/超限给了可执行指引，直接展示原文。
      if (generation === uploadGeneration.current) {
        setAttachError(err instanceof Error ? err.message : '上传失败');
      }
    } finally {
      if (generation === uploadGeneration.current) {
        setAttachingCount((n) => Math.max(0, n - 1));
        if (fileRef.current) fileRef.current.value = '';
      }
    }
  }, [sessionId, busy, disabled, archived, onAttached, platform]);

  const uploadMany = useCallback((files: File[]) => {
    if (!files.length) return;
    const valid: File[] = [];
    let skipped = 0;
    for (const file of files) {
      if (supportsAttachment(file, platform)) valid.push(file);
      else skipped += 1;
    }
    if (skipped > 0 && valid.length === 0) {
      setAttachError(platform ? '仅支持上传 PNG / JPEG / WebP / GIF 格式的图片。' : '请选择 PNG、JPEG、WebP、GIF 图片或 MP4、WebM 视频。');
      return;
    }
    if (skipped > 0) {
      setAttachError(`已跳过 ${skipped} 个不支持的文件，仅上传其余附件。`);
    }
    for (const file of valid) {
      void upload(file);
    }
  }, [upload, platform]);

  const showInput = !selectionBar && !archived;
  useLayoutEffect(() => {
    if (textareaRef.current) fitDraft(textareaRef.current);
  }, [text, showInput]);

  useEffect(() => {
    const node = textareaRef.current;
    if (!node || typeof ResizeObserver === 'undefined') return;
    // 侧栏切换也会让草稿换行。只处理宽度变化，忽略调整高度产生的回调。
    let width = node.offsetWidth;
    const observer = new ResizeObserver(() => {
      if (node.offsetWidth === width) return;
      width = node.offsetWidth;
      fitDraft(node);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [showInput]);

  const insertAtCursor = useCallback((snippet: string) => {
    const node = textareaRef.current;
    if (!node) {
      setText((prev) => prev + snippet);
      return;
    }
    const start = node.selectionStart ?? text.length;
    const end = node.selectionEnd ?? text.length;
    setText((prev) => {
      const safeStart = Math.min(start, prev.length);
      const safeEnd = Math.min(end, prev.length);
      return `${prev.slice(0, safeStart)}${snippet}${prev.slice(safeEnd)}`;
    });
    const nextPos = start + snippet.length;
    requestAnimationFrame(() => {
      const target = textareaRef.current;
      if (!target) return;
      target.focus();
      try {
        target.setSelectionRange(nextPos, nextPos);
      } catch {
        /* 某些受控状态下忽略选区设置错误 */
      }
    });
  }, [setText, text.length]);

  const handlePaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    if (busy || disabled || archived || !sessionId) return;
    const items = event.clipboardData?.items;
    if (!items || items.length === 0) return;
    const imageFiles: File[] = [];
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i];
      if (item && item.kind === 'file' && (item.type.startsWith('image/') || (!platform && item.type.startsWith('video/')))) {
        const file = item.getAsFile();
        if (file) imageFiles.push(file);
      }
    }
    if (imageFiles.length === 0) return;
    event.preventDefault();
    uploadMany(imageFiles);
  };

  const handleDragEnter = (event: DragEvent<HTMLDivElement>) => {
    if (busy || disabled || archived || !sessionId || selectionBar) return;
    if (!Array.from(event.dataTransfer?.types ?? []).includes('Files')) return;
    event.preventDefault();
    dragDepthRef.current += 1;
    setDragOver(true);
  };

  const handleDragOver = (event: DragEvent<HTMLDivElement>) => {
    if (busy || disabled || archived || !sessionId || selectionBar) return;
    if (!Array.from(event.dataTransfer?.types ?? []).includes('Files')) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    if (!dragOver) setDragOver(true);
  };

  const handleDragLeave = (event: DragEvent<HTMLDivElement>) => {
    if (!dragOver) return;
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) setDragOver(false);
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    if (!dragOver && !event.dataTransfer?.files?.length) return;
    event.preventDefault();
    dragDepthRef.current = 0;
    setDragOver(false);
    if (busy || disabled || archived || !sessionId || selectionBar) return;
    const files = Array.from(event.dataTransfer?.files ?? []);
    if (files.length > 0) uploadMany(files);
  };

  const releasePreviews = (items: Attachment[]) => {
    for (const { previewUrl } of items) {
      if (previewUrl && objectUrlsRef.current.delete(previewUrl)) revokePreviewUrl(previewUrl);
    }
  };

  const canSend = !busy && !disabled && !archived && !attaching
    && (text.trim().length > 0 || attachments.length > 0);

  const submit = () => {
    const trimmed = text.trim();
    if (!canSend) return;
    const attachmentEvidenceIds = attachments.map((item) => item.evidenceId);
    const hasStructuredReply = Boolean(quoteTarget?.messageId);
    const payload =
      quoteTarget && !quoteTarget.messageId && trimmed
        ? formatQuotedMessageText(quoteTarget, trimmed)
        : trimmed;
    const options: SendTurnOptions = {};
    if (hasStructuredReply && quoteTarget?.messageId) {
      options.replyToMessageId = quoteTarget.messageId;
    }
    if (attachmentEvidenceIds.length > 0) {
      options.attachmentEvidenceIds = attachmentEvidenceIds;
    }
    if (platform) {
      const generation = uploadGeneration.current;
      onSend(payload, options, (state) => {
        if (generation !== uploadGeneration.current) return;
        if (state === 'sent') releasePreviews(attachments);
        else setRecoverable((items) => [...items, { text, attachments, quote: quoteTarget, state }]);
      });
    } else {
      if (Object.keys(options).length > 0) onSend(payload, options);
      else onSend(payload);
      releasePreviews(attachments);
    }
    if (quoteTarget) onCancelQuote?.();
    setText('');
    setAttachments([]);
    setAttachError(null);
    setPanel((current) => (current === 'emoji' ? null : current));
    const node = textareaRef.current;
    if (node) {
      node.style.height = 'auto';
      const coarse = typeof window.matchMedia === 'function'
        && window.matchMedia('(pointer: coarse)').matches;
      if (coarse) node.blur();
      else node.focus();
    }
  };


  if (selectionBar) {
    return (
      <div className="composer composer--selection">
        <div
          className="composer__selection-bar"
          role="region"
          aria-label="多选操作栏"
          data-testid="composer-selection-bar"
        >
          <span className="composer__selection-count" data-testid="selection-count">
            已选 <strong>{selectionBar.count}</strong> 条
          </span>
          <div className="composer__selection-actions">
            <button
              type="button"
              className="button button--small"
              data-testid="batch-copy-btn"
              disabled={selectionBar.count === 0}
              onClick={selectionBar.onBatchCopy}
            >
              合并复制
            </button>
            {selectionBar.canBatchPin ? (
              <button
                type="button"
                className="button button--small"
                data-testid="batch-pin-btn"
                disabled={selectionBar.count === 0}
                onClick={selectionBar.onBatchPin}
              >
                批量记住
              </button>
            ) : null}
            <button
              type="button"
              className="ghost-button"
              data-testid="batch-cancel-btn"
              onClick={selectionBar.onCancel}
            >
              取消
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (archived) {
    return (
      <div className="composer composer--archived">
        <div
          className="composer__archived"
          role="status"
          data-testid="composer-archived-banner"
        >
          <span className="composer__archived-text">该会话已归档，仅可查看历史消息。</span>
          {onUnarchive ? (
            <button
              type="button"
              className="button button--small"
              data-testid="composer-unarchive-btn"
              onClick={onUnarchive}
            >
              恢复会话
            </button>
          ) : null}
        </div>
      </div>
    );
  }

  return (
    <div
      className={`composer${dragOver ? ' composer--dragover' : ''}`}
      onDragEnter={handleDragEnter}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      <input
        ref={fileRef}
        type="file"
        accept={`image/png,image/jpeg,image/webp,image/gif${platform ? '' : ',video/mp4,video/webm'}`}
        multiple
        className="composer__file"
        aria-label={platform ? '选择图片' : '选择图片或视频'}
        onChange={(event) => {
          const files = Array.from(event.target.files ?? []);
          if (files.length > 0) uploadMany(files);
        }}
      />

      {dragOver ? (
        <div className="composer__drop-hint" aria-live="polite" data-testid="composer-drop-hint">
          松开即可上传附件
        </div>
      ) : null}

      {panel === 'attach' ? (
        <div className="composer__panel" data-testid="composer-attach-panel">
          <div className="composer__panel-head">
            <span className="composer__panel-title">附件</span>
            <button
              type="button"
              className="composer__panel-close"
              aria-label="收起附件"
              onClick={() => setPanel(null)}
            >
              ×
            </button>
          </div>
          {attaching ? <span className="composer__panel-note">上传中…</span> : null}
          {attachError ? (
            <span className="composer__attach-error" role="alert">
              {attachError}
            </span>
          ) : null}
          <p className="composer__panel-note">
            {platform ? 'PNG / JPEG / WebP / GIF，支持粘贴或拖入图片。' : '图片或 MP4 / WebM 视频，每个最多 8 MB。'}
          </p>
          <button
            type="button"
            className="button button--small"
            onClick={pickFile}
            disabled={busy || disabled || attaching || !sessionId}
          >
            {platform ? '选择图片' : '选择图片或视频'}
          </button>
        </div>
      ) : null}

      {!platform && panel === 'audio' && sessionId ? (
        <div className="composer__panel" data-testid="composer-audio-panel">
          <div className="composer__panel-head">
            <span className="composer__panel-title">语音</span>
            <button
              type="button"
              className="composer__panel-close"
              aria-label="收起语音"
              onClick={() => setPanel(null)}
            >
              ×
            </button>
          </div>
          <AudioInputComposer
            sessionId={sessionId}
            disabled={busy || disabled}
            onUpdated={() => onAttached?.()}
          />
        </div>
      ) : null}

      {panel === 'emoji' ? (
        <div className="composer__emoji-host" data-testid="composer-emoji-panel">
          <EmojiStickerPanel
            open
            onSelectEmoji={(emoji) => insertAtCursor(emoji)}
            onSelectSticker={(sticker) => {
              if (busy || disabled || archived) return;
              const options: SendTurnOptions = {
                stickerId: sticker.id,
                ...(quoteTarget?.messageId ? { replyToMessageId: quoteTarget.messageId } : {}),
              };
              onSend('', options);
              if (quoteTarget) onCancelQuote?.();
              setPanel(null);
            }}
            onPreviewImage={onPreviewImage}
            onClose={() => setPanel(null)}
          />
        </div>
      ) : null}

      {recoverable.map((draft, index) => (
        <div className="composer__recovery" key={index} role="status">
          <span>{draft.state === 'uncertain' ? '请先核对是否送达' : draft.state === 'failed' ? '未发送' : '暂存草稿'}</span>
          <span className="composer__recovery-text">{draft.text || '附件'}{draft.attachments.length ? ' · 附件 ' + draft.attachments.length : ''}</span>
          <button type="button" className="button button--small" disabled={busy || attaching || disabled}
            onClick={() => {
              const other = recoverable.filter(item => item !== draft);
              if (text || attachments.length || quoteTarget) {
                other.push({ text, attachments, quote: quoteTarget, state: 'draft' });
              }
              setRecoverable(other);
              setText(draft.text);
              setAttachments(draft.attachments);
              onRestoreQuote?.(draft.quote);
              textareaRef.current?.focus();
            }}>
            {draft.state === 'uncertain' ? '已核对，恢复草稿' : '恢复草稿'}
          </button>
          <button type="button" className="composer__attach-remove" aria-label="丢弃这份草稿" onClick={() => {
            releasePreviews(draft.attachments);
            setRecoverable(items => items.filter(item => item !== draft));
          }}>×</button>
        </div>
      ))}

      {attachError && panel !== 'attach' ? (
        <div className="composer__error-strip" role="alert">
          <span className="composer__attach-error">{attachError}</span>
          <button
            type="button"
            className="composer__attach-remove"
            aria-label="关闭错误提示"
            onClick={() => setAttachError(null)}
          >
            ×
          </button>
        </div>
      ) : null}

      {attachments.length > 0 || (attaching && panel !== 'attach') ? (
        <div className="composer__preview-strip" data-testid="composer-attach">
          {attachments.map((item) => (
            <div key={item.evidenceId} className="composer__thumb-card">
              {item.previewUrl ? (
                <button
                  type="button"
                  className="composer__thumb-btn"
                  aria-label={`预览 ${item.name}`}
                  title="点击查看大图"
                  onClick={() => onPreviewImage?.(item.previewUrl!, item.name)}
                >
                  <img
                    src={item.previewUrl}
                    alt={item.name}
                    className="composer__thumb-img"
                  />
                </button>
              ) : (
                <span className="composer__thumb-fallback" aria-hidden="true">
                  <AttachIcon size={14} />
                </span>
              )}
              <span className="composer__attach-name" title={item.name}>
                {item.name}
              </span>
              <button
                type="button"
                className="composer__attach-remove"
                aria-label={item.mime.startsWith('video/') ? '移除视频' : '移除图片'}
                onClick={() => removeAttachment(item.evidenceId)}
              >
                ×
              </button>
            </div>
          ))}
          {attaching ? (
            <span className="composer__uploading-pill">上传附件中…</span>
          ) : null}
        </div>
      ) : null}

      {quoteTarget ? (
        <div className="composer__quote-wrap" data-testid="composer-quote-wrap">
          <QuoteComposerBar
            quote={quoteTarget}
            onCancel={() => onCancelQuote?.()}
          />
        </div>
      ) : null}

      <div className="composer__box">
        <div className="composer__tools">
          <button
            type="button"
            className={`composer__tool ${panel === 'attach' ? 'is-open' : ''}`}
            onClick={() => setPanel((current) => (current === 'attach' ? null : 'attach'))}
            disabled={busy || disabled || !sessionId}
            aria-label="附件"
            aria-expanded={panel === 'attach'}
            title="附件（支持粘贴或拖拽图片）"
            data-testid="composer-attach-toggle"
          >
            <PlusIcon />
          </button>
          <button
            type="button"
            className={`composer__tool ${panel === 'emoji' ? 'is-open' : ''}`}
            onClick={() => setPanel((current) => (current === 'emoji' ? null : 'emoji'))}
            disabled={busy || disabled || !sessionId}
            aria-label="表情与表情包"
            aria-expanded={panel === 'emoji'}
            title="表情与表情包"
            data-testid="composer-emoji-toggle"
          >
            <SmileIcon />
          </button>
          {!platform ? (
          <button
            type="button"
            className={`composer__tool ${panel === 'audio' ? 'is-open' : ''}`}
            onClick={() => setPanel((current) => (current === 'audio' ? null : 'audio'))}
            disabled={busy || disabled || !sessionId}
            aria-label="语音"
            aria-expanded={panel === 'audio'}
            title="语音"
            data-testid="composer-audio-toggle"
          >
            <MicIcon />
          </button>
          ) : null}
        </div>
        <textarea
          ref={textareaRef}
          className="composer__input"
          value={text}
          rows={1}
          placeholder={
            busy
              ? platform ? '正在发送…' : stopping ? '正在停止…' : checking ? '正在核对…' : '正在回应…可随时停止'
              : attachments.length > 0
                ? '附言（可选），按 Enter 直接发送图片'
                : destinationHint ?? '说点什么吧'
          }
          aria-label="消息输入框"
          disabled={disabled}
          onChange={(event) => setText(event.target.value)}
          onPaste={handlePaste}
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            composingRef.current = false;
          }}
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              if (quoteTarget && onCancelQuote) {
                event.preventDefault();
                onCancelQuote();
                return;
              }
              if (panel !== null) {
                event.preventDefault();
                setPanel(null);
                return;
              }
            }
            if (event.key !== 'Enter' || event.shiftKey) return;
            if (composingRef.current || event.nativeEvent.isComposing) return;
            event.preventDefault();
            submit();
          }}
        />
        <div className="composer__actions">
          {busy && !platform ? (
            <button
              type="button"
              className="composer__stop"
              onClick={onStop}
              disabled={stopping}
              title="停止当前生成"
            >
              <StopIcon />
              <span>{stopping ? '停止中…' : '停止'}</span>
            </button>
          ) : null}
          <button
            type="button"
            className="composer__send"
            onClick={submit}
            disabled={!canSend}
            aria-label="发送消息"
            title="发送（Enter）"
          >
            <SendIcon />
          </button>
        </div>
      </div>
      <div className="composer__hint">
        <span className="composer__hint-keys">Enter 发送 · Shift + Enter 换行</span>
        {attachments.length > 0 ? (
          <span className="composer__hint-pending" data-testid="composer-attached-hint">
            <AttachIcon size={12} /> 已附 {attachments.length} 张图片
          </span>
        ) : null}
        {panel === null ? (
          <span className="composer__hint-mode" aria-hidden="true">
            <AttachIcon size={12} /> 粘贴图片 · 表情 · 语音
          </span>
        ) : null}
      </div>
    </div>
  );
}
