import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { MessageAttachment } from '../../types';

const hints: Record<string, string> = {
  expired: '视频已过期', missing: '找不到原视频', evidence_lost: '视频凭据已失效',
  wrong_route: '接收账号与原消息不符', offline: '原接收账号未连接', unverified: '未能核实原接收账号',
  source_changed: '来源已变更，请刷新会话', denied: '原平台拒绝访问', unsupported: '来源不支持视频预览',
  oversize: '超过视频预览大小限制', format: '未识别到可播放的 MP4 或 WebM 视频',
  network: '加载失败，请重试', decode: '浏览器不支持该视频的编码', hidden: '原消息不可用',
};

// Keep only the current playback in memory. Paused players share the two-minute web media lifetime.
const IDLE_MS = 120_000;

export function VideoAttachment({ att, label, icon }: {att: MessageAttachment; label: string; icon: ReactNode}) {
  const [requested, setRequested] = useState(false);
  const [src, setSrc] = useState('');
  const [problem, setProblem] = useState(att.preview_status ?? '');
  const ref = useRef<HTMLVideoElement>(null);
  const path = att.preview_url;
  const expires = att.preview_expires_at ? Date.parse(att.preview_expires_at) : null;

  useEffect(() => {
    if (expires === null || !Number.isFinite(expires)) return;
    let timer: number;
    const expire = () => {
      const ms = expires - Date.now();
      if (ms > 0) timer = window.setTimeout(expire, Math.min(ms, 2147483647));
      else { setProblem('expired'); setRequested(false); }
    };
    expire();
    return () => window.clearTimeout(timer);
  }, [expires]);

  useEffect(() => {
    if (!requested || !path) return;
    const abort = new AbortController();
    const { signal } = abort;
    let url = '';
    const fail = (reason: string) => {
      if (!signal.aborted) { setProblem(reason); setRequested(false); }
    };
    async function load(route: string) {
      if (!/^\/v1\/sessions\/[\w-]+\/messages\/[\w-]+\/attachments\/[\w-]+\/preview$/.test(route)) {
        fail('unsupported');
        return;
      }
      try {
        const response = await fetch(route, { signal, mode: 'same-origin', redirect: 'error', cache: 'no-store' });
        if (!response.ok) {
          fail(response.headers.get('X-Ling-Preview') ?? (response.status >= 500 ? 'network' : 'hidden'));
          return;
        }
        if (!/^video\/(mp4|webm)(;|$)/i.test(response.headers.get('Content-Type') ?? '')) {
          fail('format');
          return;
        }
        const blob = await response.blob();
        if (signal.aborted) return;
        url = URL.createObjectURL(blob);
        setSrc(url);
      } catch { fail('network'); }
    }
    void load(path);
    return () => {
      abort.abort();
      if (url) URL.revokeObjectURL(url);
      setSrc('');
    };
  }, [requested, path]);

  useEffect(() => {
    const player = ref.current;
    if (!src || !player) return;
    let timer: number;
    const stop = () => window.clearTimeout(timer);
    const idle = () => {
      stop();
      if (player.paused || player.ended) timer = window.setTimeout(() => setRequested(false), IDLE_MS);
    };
    idle();
    player.addEventListener('play', stop);
    player.addEventListener('pause', idle);
    player.addEventListener('ended', idle);
    return () => {
      stop();
      player.removeEventListener('play', stop);
      player.removeEventListener('pause', idle);
      player.removeEventListener('ended', idle);
    };
  }, [src]);

  const disabled = !path || Boolean(problem && !['network', 'offline', 'unverified', 'denied'].includes(problem));
  const action = requested ? '取消加载' : problem ? '重试播放' : '播放视频';
  return <span className="message__clip" data-kind="video">
    {requested && src ? <>
      <video ref={ref} controls playsInline autoPlay src={src} aria-label={label}
        onError={() => { setProblem('decode'); setRequested(false); }} />
      <span className="message__clip-caption"><span>{label}</span>
        <button type="button" className="ghost-button" onClick={() => setRequested(false)}>关闭视频</button>
      </span>
    </> : <button type="button" className="message__media" disabled={disabled}
        aria-label={disabled ? undefined : action + ' ' + label}
        onClick={() => { setProblem(''); setRequested(!requested); }}>
      <span className="message__media-icon" aria-hidden="true">{icon}</span>
      <span className="message__media-info">
        <span className="message__media-label">{label}</span>
        <span className="message__media-hint" role="status">{requested ? '正在加载 · 取消' :
          problem ? (hints[problem] ?? '视频暂不可用') + (disabled ? '' : ' · 重试') : '播放视频'}</span>
      </span>
    </button>}
    {att.description && <span className="message__media-hint">{att.description}</span>}
  </span>;
}
