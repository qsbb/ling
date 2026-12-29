import { useCallback, useEffect, useRef, useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import './image-lightbox.css';

export interface LightboxImage {
  src: string;
  alt?: string;
  signal?: AbortSignal;
}

const MIN_SCALE = 0.5;
const MAX_SCALE = 3;
const STEP = 0.25;

function clampScale(value: number): number {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, Math.round(value * 100) / 100));
}

function downloadFilename(image: LightboxImage): string {
  const base = (image.alt ?? '').trim().replace(/[\\/:*?"<>|]+/g, '_');
  if (base) return base;
  return 'image';
}

export function ImageLightbox({
  image,
  onClose,
}: {
  image: LightboxImage | null;
  onClose: () => void;
}): ReactElement | null {
  const [scale, setScale] = useState(1);
  const [fitMode, setFitMode] = useState<'fit' | 'actual'>('fit');
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    setScale(1);
    setFitMode('fit');
  }, [image?.src]);

  useEffect(() => {
    const signal = image?.signal;
    if (!signal) return;
    if (signal.aborted) { onClose(); return; }
    signal.addEventListener('abort', onClose, { once: true });
    return () => signal.removeEventListener('abort', onClose);
  }, [image?.signal, onClose]);

  const zoomIn = useCallback(() => {
    setFitMode('actual');
    setScale((current) => clampScale(current + STEP));
  }, []);

  const zoomOut = useCallback(() => {
    setFitMode('actual');
    setScale((current) => clampScale(current - STEP));
  }, []);

  const toggleFit = useCallback(() => {
    setFitMode((current) => {
      if (current === 'fit') {
        setScale(1);
        return 'actual';
      }
      setScale(1);
      return 'fit';
    });
  }, []);

  useEffect(() => {
    if (!image) return;
    closeRef.current?.focus();

    const body = document.body;
    const prevOverflow = body.style.overflow;
    body.style.overflow = 'hidden';

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
      } else if (event.key === '+' || event.key === '=') {
        event.preventDefault();
        zoomIn();
      } else if (event.key === '-') {
        event.preventDefault();
        zoomOut();
      } else if (event.key === '0') {
        event.preventDefault();
        setScale(1);
        setFitMode('fit');
      }
    };

    document.addEventListener('keydown', onKeyDown, true);
    return () => {
      body.style.overflow = prevOverflow;
      document.removeEventListener('keydown', onKeyDown, true);
    };
  }, [image, onClose, zoomIn, zoomOut]);

  if (!image) return null;

  const percent = Math.round(scale * 100);

  const node = (
    <div
      className="image-lightbox"
      role="dialog"
      aria-modal="true"
      aria-label={image.alt ? `预览图片：${image.alt}` : '图片预览'}
      data-testid="image-lightbox"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
      onWheel={(event) => {
        event.preventDefault();
        if (event.deltaY < 0) zoomIn();
        else if (event.deltaY > 0) zoomOut();
      }}
    >
      <div className="image-lightbox__toolbar" role="toolbar" aria-label="图片操作">
        <span className="image-lightbox__caption" title={image.alt}>
          {image.alt || '图片预览'}
        </span>
        <div className="image-lightbox__controls">
          <button
            type="button"
            className="image-lightbox__btn"
            aria-label="缩小"
            data-testid="lightbox-zoom-out"
            disabled={scale <= MIN_SCALE}
            onClick={zoomOut}
          >
            −
          </button>
          <span className="image-lightbox__scale" data-testid="lightbox-scale">
            {percent}%
          </span>
          <button
            type="button"
            className="image-lightbox__btn"
            aria-label="放大"
            data-testid="lightbox-zoom-in"
            disabled={scale >= MAX_SCALE}
            onClick={zoomIn}
          >
            +
          </button>
          <button
            type="button"
            className="image-lightbox__btn image-lightbox__btn--text"
            data-testid="lightbox-fit-toggle"
            onClick={toggleFit}
          >
            {fitMode === 'fit' ? '1:1' : '适应'}
          </button>
          <a
            className="image-lightbox__btn image-lightbox__btn--text"
            href={image.src}
            download={downloadFilename(image)}
            target="_blank"
            rel="noopener noreferrer"
            data-testid="lightbox-download"
          >
            下载
          </a>
          <button
            ref={closeRef}
            type="button"
            className="image-lightbox__btn image-lightbox__btn--close"
            aria-label="关闭预览"
            data-testid="lightbox-close"
            onClick={onClose}
          >
            ×
          </button>
        </div>
      </div>

      <div
        className="image-lightbox__stage"
        onClick={(event) => {
          if (event.target === event.currentTarget) onClose();
        }}
      >
        <img
          src={image.src}
          alt={image.alt ?? '预览图片'}
          className={`image-lightbox__img${fitMode === 'fit' ? ' image-lightbox__img--fit' : ''}`}
          style={{ transform: `scale(${scale})` }}
          draggable={false}
        />
      </div>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(node, document.body) : node;
}
