import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { MessageAttachment } from '../../types';

export type OpenPreview = (src: string, alt?: string, signal?: AbortSignal) => void;

const reasons: Record<string, string> = {
  expired: '原图已过期',
  missing: '找不到原图',
  evidence_lost: '原图凭据已失效',
  wrong_route: '接收账号与原消息不符',
  offline: '原接收账号未连接',
  unverified: '未能核实原接收账号',
  source_changed: '来源已变更，请刷新会话',
  denied: '原平台已拒绝访问',
  unsupported: '来源不支持预览',
  oversize: '原图超过预览大小限制',
  format: '无法显示此图片格式',
  network: '网络暂时不可用',
};
const temporary = new Set(['offline', 'unverified', 'network']);

export function previewKey(att: MessageAttachment, index: number) {
  if (att.attachment_id) return [att.attachment_id, att.preview_version, att.preview_status].join('/');
  return [att.evidence_id ?? att.sticker_id ?? att.face_id ?? att.kind, att.preview_url, index].join('/');
}

export function AttachmentPreview({ att, label, own, icon, open }: {
  att: MessageAttachment;
  label: string;
  own: boolean;
  icon: ReactNode;
  open?: OpenPreview;
}) {
  const path = att.preview_url?.trim();
  const platform = Boolean(att.attachment_id);
  const [attempt, retry] = useState(0);
  const [failure, setFailure] = useState<string | null>(att.preview_status ?? null);
  const [asset, setAsset] = useState<{ src: string; signal: AbortSignal } | null>(null);
  const holder = useRef<HTMLSpanElement>(null);
  const sticker = att.kind === 'sticker';
  const expires = att.preview_expires_at ? Date.parse(att.preview_expires_at) : null;
  const [expired, setExpired] = useState(expires !== null && expires <= Date.now());

  useEffect(() => {
    if (expires === null || !Number.isFinite(expires)) return;
    let timer: number;
    function schedule() {
      const remaining = expires! - Date.now();
      if (remaining <= 0) setExpired(true);
      else timer = window.setTimeout(schedule, Math.min(remaining, 2147483647));
    }
    schedule();
    return () => window.clearTimeout(timer);
  }, [expires]);

  useEffect(() => {
    if (!platform || !path || expired || att.preview_status) return;
    const controller = new AbortController();
    const { signal } = controller;
    let objectUrl: string | undefined;
    let observer: IntersectionObserver | undefined;
    async function read(url: string) {
      if (!/^\/v1\/sessions\/[\w-]+\/messages\/[\w-]+\/attachments\/[\w-]+\/preview$/.test(url)) {
        setFailure('unsupported');
        return;
      }
      try {
        const response = await fetch(url, { signal, mode: 'same-origin', redirect: 'error', cache: 'no-store' });
        if (signal.aborted) return;
        if (!response.ok) {
          setFailure(response.headers.get('X-Ling-Preview') ?? (response.status >= 500 ? 'network' : 'hidden'));
          return;
        }
        if (!/^image\/(png|jpeg|gif|webp)$/.test(response.headers.get('Content-Type') ?? '')) {
          setFailure('format');
          return;
        }
        const blob = await response.blob();
        if (signal.aborted) return;
        objectUrl = URL.createObjectURL(blob);
        setAsset({ src: objectUrl, signal });
      } catch {
        if (!signal.aborted) setFailure('network');
      }
    }
    if (holder.current && typeof IntersectionObserver !== 'undefined') {
      observer = new IntersectionObserver(entries => {
        if (!entries.some(entry => entry.isIntersecting) || signal.aborted) return;
        observer?.disconnect();
        void read(path);
      });
      observer.observe(holder.current);
    } else void read(path);
    return () => {
      observer?.disconnect();
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [platform, path, expired, att.preview_status, attempt]);

  const reason = expired ? 'expired' : failure;
  const src = platform ? asset?.src : path;
  if (!reason && src) {
    return (
      <button type="button" className={sticker ? 'message__attachment-sticker-btn' : 'message__attachment-image-btn'}
        aria-label={`${sticker ? '查看表情包' : '预览图片'}：${label}`}
        onClick={() => asset ? open?.(src, label, asset.signal) : open?.(src, label)}>
        <img src={src} alt={label} loading="lazy" onError={() => setFailure('format')}
          className={sticker ? 'message__attachment-sticker' : 'message__attachment-image'}
          data-testid={sticker ? 'message-attachment-sticker' : 'message-attachment-image'} />
      </button>
    );
  }
  const loading = !reason && Boolean(path);
  const hint = loading ? '加载中…' : (reasons[reason ?? ''] ?? (sticker ? '表情包暂不可预览' : '图片暂不可预览'));
  return (
    <span className="message__media" data-kind={att.kind} ref={holder} data-own={own ? 'true' : undefined}
      data-testid={loading ? 'message-attachment-loading' : 'message-attachment-fallback'}>
      <span className="message__media-icon" aria-hidden="true">{icon}</span>
      <span className="message__media-info">
        <span className="message__media-label">{label}</span>
        <span className="message__media-hint" role="status">{hint}</span>
      </span>
      {reason && temporary.has(reason) ? (
        <button type="button" className="message__media-retry" aria-label={`重试加载${label}`}
          onClick={() => { setFailure(null); retry(value => value + 1); }}>重试</button>
      ) : null}
    </span>
  );
}
