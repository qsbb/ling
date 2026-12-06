import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useFocusTrap } from '../shell';
import '../voice-call.css';

export type VoiceCallPhase = 'listening' | 'thinking' | 'muted' | 'unavailable';

export interface VoiceCallOverlayProps {
  open: boolean;
  busy: boolean;
  lastReplyText: string;
  onSendText: (text: string) => Promise<void> | void;
  onInterrupt: () => Promise<void> | void;
  onOpenModelSettings: () => void;
  onClose: () => void;
}

const VAD_RMS_THRESHOLD = 0.045;
const VAD_BARGE_IN_FRAMES = 4;

/**
 * Web 控制台专属实时语音通话与开口打断浮层（P1-2）。
 *
 * 能力边界声明：
 * - 实时全双工语音通话 + 浏览器端 VAD 开口打断仅在 Web 控制台提供；
 * - OneBot / QQ官方机器人 / 微信 / B站不支持全双工实时通话，仍沿用各自平台消息或语音条形态。
 */
export function VoiceCallOverlay({
  open,
  busy,
  lastReplyText,
  onSendText,
  onInterrupt,
  onOpenModelSettings,
  onClose,
}: VoiceCallOverlayProps): React.ReactElement | null {
  const [muted, setMuted] = useState(false);
  const [level, setLevel] = useState(0);
  const [transcript, setTranscript] = useState('');
  const [errorText, setErrorText] = useState<string | null>(null);
  const [bargeInCount, setBargeInCount] = useState(0);

  const panelRef = useRef<HTMLDivElement | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const ctxRef = useRef<AudioContext | null>(null);
  const rafRef = useRef<number | null>(null);
  const speechFramesRef = useRef(0);
  const busyRef = useRef(busy);
  busyRef.current = busy;
  const mutedRef = useRef(muted);
  mutedRef.current = muted;

  useFocusTrap(panelRef, open);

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

  const stopAudioCapture = useCallback(() => {
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    if (ctxRef.current) {
      void ctxRef.current.close();
      ctxRef.current = null;
    }
    if (streamRef.current) {
      for (const track of streamRef.current.getTracks()) track.stop();
      streamRef.current = null;
    }
    setLevel(0);
  }, []);

  useEffect(() => {
    if (!open) {
      stopAudioCapture();
      return;
    }
    if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
      setErrorText('当前浏览器环境不支持麦克风采集（需要 HTTPS 或 localhost）。');
      return;
    }
    let cancelled = false;
    setErrorText(null);
    navigator.mediaDevices
      .getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
      .then((stream) => {
        if (cancelled) {
          for (const track of stream.getTracks()) track.stop();
          return;
        }
        streamRef.current = stream;
        const audioCtx = new AudioContext();
        ctxRef.current = audioCtx;
        const source = audioCtx.createMediaStreamSource(stream);
        const analyser = audioCtx.createAnalyser();
        analyser.fftSize = 512;
        source.connect(analyser);
        const buf = new Float32Array(analyser.fftSize);

        const tick = () => {
          if (cancelled) return;
          analyser.getFloatTimeDomainData(buf);
          let sum = 0;
          for (let i = 0; i < buf.length; i++) sum += (buf[i] ?? 0) * (buf[i] ?? 0);
          const rms = Math.sqrt(sum / buf.length);
          setLevel(mutedRef.current ? 0 : Math.min(1, rms * 8));

          if (!mutedRef.current && busyRef.current && rms >= VAD_RMS_THRESHOLD) {
            speechFramesRef.current += 1;
            if (speechFramesRef.current >= VAD_BARGE_IN_FRAMES) {
              speechFramesRef.current = 0;
              setBargeInCount((c) => c + 1);
              if (typeof document !== 'undefined') {
                document.querySelectorAll('audio').forEach((el) => {
                  if (!el.paused) el.pause();
                });
              }
              void onInterrupt();
            }
          } else {
            speechFramesRef.current = 0;
          }
          rafRef.current = requestAnimationFrame(tick);
        };
        rafRef.current = requestAnimationFrame(tick);
      })
      .catch(() => {
        if (!cancelled) {
          setErrorText('无法访问麦克风，请检查浏览器权限后重试。');
        }
      });

    return () => {
      cancelled = true;
      stopAudioCapture();
    };
  }, [open, onInterrupt, stopAudioCapture]);

  if (!open) return null;

  const phase: VoiceCallPhase = errorText
    ? 'unavailable'
    : muted
      ? 'muted'
      : busy
        ? 'thinking'
        : 'listening';

  const phaseLabel: Record<VoiceCallPhase, string> = {
    listening: '聆听中 · 随时可开口说话',
    thinking: '回应中 · 开口可直接打断',
    muted: '已静音',
    unavailable: '麦克风不可用',
  };

  async function handleQuickSend(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    const text = transcript.trim();
    if (!text) return;
    setTranscript('');
    await onSendText(text);
  }

  const overlay = (
    <div className="vcall-backdrop" role="dialog" aria-modal="true" aria-label="实时语音通话" data-testid="voice-call-overlay">
      <div className="vcall-panel" ref={panelRef} tabIndex={-1}>
        <header className="vcall-head">
          <span className="vcall-badge">Web 实时通话 · 支持开口打断</span>
          <button type="button" className="vcall-close" aria-label="挂断并关闭" onClick={onClose}>
            ×
          </button>
        </header>

        <div className="vcall-stage">
          <div
            className={`vcall-ring vcall-ring--${phase}`}
            style={{ transform: `scale(${1 + level * 0.22})` }}
            aria-hidden="true"
          />
          <p className="vcall-phase">{phaseLabel[phase]}</p>
          {bargeInCount > 0 ? <p className="vcall-sub">已触发打断 {bargeInCount} 次</p> : null}
        </div>

        {errorText ? (
          <div className="vcall-error" role="alert">
            <p>{errorText}</p>
            <button type="button" className="btn" onClick={onOpenModelSettings}>
              前往设置检查语音模型
            </button>
          </div>
        ) : null}

        {lastReplyText ? (
          <div className="vcall-caption" aria-live="polite">
            {lastReplyText}
          </div>
        ) : null}

        <form className="vcall-quick" onSubmit={(e) => void handleQuickSend(e)}>
          <input
            type="text"
            value={transcript}
            placeholder="也可直接键入一句补充或模拟语音转写…"
            onChange={(e) => setTranscript(e.target.value)}
          />
          <button type="submit" className="btn" disabled={!transcript.trim()}>
            发送
          </button>
        </form>

        <footer className="vcall-controls">
          <button
            type="button"
            className={`btn${muted ? ' btn--primary' : ''}`}
            onClick={() => setMuted((v) => !v)}
          >
            {muted ? '取消静音' : '静音'}
          </button>
          {busy ? (
            <button type="button" className="btn" onClick={() => void onInterrupt()}>
              立即打断
            </button>
          ) : null}
          <button type="button" className="btn button--danger" onClick={onClose}>
            挂断
          </button>
        </footer>
      </div>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(overlay, document.body) : overlay;
}
