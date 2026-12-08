import React, { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useFocusTrap } from '../shell';
import '../voice-call.css';
import { LocalVoiceCall } from '../nativeCall';

export type VoiceCallPhase = 'listening' | 'thinking' | 'muted' | 'unavailable';

export interface VoiceCallOverlayProps {
  open: boolean;
  busy: boolean;
  nativeOwner: boolean;
  lastReplyText: string;
  onSendText: (text: string) => Promise<void> | void;
  onInterrupt: () => Promise<void> | void;
  onOpenModelSettings: () => void;
  onClose: () => void;
}

export function VoiceCallOverlay({
  open,
  nativeOwner,
  busy,
  lastReplyText,
  onSendText,
  onInterrupt,
  onOpenModelSettings,
  onClose,
}: VoiceCallOverlayProps): React.ReactElement | null {
  const [muted, setMuted] = useState(false);
  const [label, setLabel] = useState('检查本机语音能力…');
  const [caption, setCaption] = useState('');
  const [transcript, setTranscript] = useState('');
  const [errorText, setErrorText] = useState<string | null>(null);


  const panelRef = useRef<HTMLDivElement | null>(null);
  const callRef = useRef<LocalVoiceCall | null>(null);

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

  useEffect(() => {
    if (!open || muted) return;
    setCaption('');
    setErrorText(null);
    if (!nativeOwner) {
      setErrorText('本地设备通话限所有者的一对一聊天使用。仍可输入文字。');
      return;
    }
    setLabel('检查本机语音能力…');
    const call = new LocalVoiceCall(state => {
      if (state.error) setErrorText(state.error);
      if (state.label) setLabel(state.label);
      if (state.caption) setCaption(state.caption);
    });
    callRef.current = call;
    void call.start();
    return () => { call.close(); callRef.current = null; };
  }, [open, nativeOwner, muted]);

  if (!open) return null;

  const phase: VoiceCallPhase = errorText
    ? 'unavailable'
    : muted
      ? 'muted'
      : busy
        ? 'thinking'
        : 'listening';

  const phaseLabel: Record<VoiceCallPhase, string> = {
    listening: label,
    thinking: '回应中 · 开口可直接打断',
    muted: '已静音',
    unavailable: '本地语音不可用',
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
          <span className="vcall-badge">本地设备通话</span>
          <button type="button" className="vcall-close" aria-label="挂断并关闭" onClick={onClose}>
            ×
          </button>
        </header>

        <div className="vcall-stage">
          <div
            className={`vcall-ring vcall-ring--${phase}`}
            aria-hidden="true"
          />
          <p className="vcall-phase">{phaseLabel[phase]}</p>
          {caption ? <p className="vcall-sub">{caption}</p> : null}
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
            placeholder="输入文字到当前聊天…"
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
          {busy || (nativeOwner && !errorText && !muted) ? (
            <button type="button" className="btn" onClick={() => { callRef.current?.interrupt(); if (busy) void onInterrupt(); }}>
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
