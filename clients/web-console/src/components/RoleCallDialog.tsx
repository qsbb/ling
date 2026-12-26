import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { callApi, type CallProfile } from '../calls/api';
import { CallLink, type CallView } from '../calls/link';
import { navigate } from '../route';
import { useFocusTrap } from '../shell';
import { VoiceCallOverlay, type VoiceCallOverlayProps } from './VoiceCallOverlay';
import { avatarInitial } from './MessageList';
import '../voice-call.css';

/** Probe the current private audience, without opening either browser audio device. */
export function useRoleCall(session: string | null): CallProfile | null {
  const [entry, set] = useState<{ session: string; profile: CallProfile }>();
  useEffect(() => {
    if (!session || !window.isSecureContext || !window.AudioContext || !window.AudioWorkletNode) return;
    const ac = new AbortController();
    const load = async () => {
      try {
        const profile = await callApi.profile(session, ac.signal);
        if (!ac.signal.aborted && typeof profile?.available === 'boolean') set({ session, profile });
      } catch {
        if (!ac.signal.aborted) set(undefined);
      }
    };
    void load();
    window.addEventListener('focus', load);
    return () => { ac.abort(); window.removeEventListener('focus', load); };
  }, [session]);
  return entry && entry.session === session ? entry.profile : null;
}

type Props = VoiceCallOverlayProps & {
  session: string;
  local: boolean;
  profile: CallProfile | null;
  onRefresh: () => void;
};

function phase(view: CallView): string {
  if (view.stage === 'preparing') return '正在准备音频';
  if (view.stage === 'dialing') return '正在呼叫';
  if (view.stage === 'ended') return '通话结束';
  if (view.held) return '等你说完';
  if (view.playing) return '正在说话';
  if (view.output) return '正在回应';
  return view.mic ? '正在听' : '可以打字';
}

function elapsed(seconds: number): string {
  return [Math.floor(seconds / 60), seconds % 60].map(v => String(v).padStart(2, '0')).join(':');
}

export function RoleCallDialog(props: Props) {
  const [native, setNative] = useState(false);
  const [initial] = useState(props.profile);
  if (!props.open) return null;
  if (native || !initial) return <VoiceCallOverlay {...props} />;
  return <RoleCall {...props} initial={initial} startLocal={() => setNative(true)} />;
}

function RoleCall({ initial, session, local, onClose, onRefresh, startLocal }: Props & {
  initial: CallProfile; startLocal: () => void;
}) {
  const [profile, setProfile] = useState(initial);
  const [captions, setCaptions] = useState(false);
  const [canMute, setCanMute] = useState(false);
  const [text, setText] = useState('');
  const [view, setView] = useState<CallView>();
  const [seconds, setSeconds] = useState(0);
  const panel = useRef<HTMLDivElement>(null);
  const active = useRef<CallLink | null>(null);
  const reload = useRef(onRefresh);
  reload.current = onRefresh;
  const connected = view?.stage === 'connected';
  const captionBox = useRef<HTMLDivElement>(null);
  useFocusTrap(panel, true);

  useEffect(() => () => {
    const current = active.current;
    active.current = null;
    current?.hangup();
  }, []);
  useEffect(() => {
    if (!connected) return;
    const start = performance.now();
    const timer = window.setInterval(() => setSeconds(Math.floor((performance.now() - start) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [connected]);
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { e.stopPropagation(); onClose(); }
    };
    document.addEventListener('keydown', escape, true);
    return () => document.removeEventListener('keydown', escape, true);
  }, [onClose]);
  useEffect(() => {
    const box = captionBox.current;
    if (box) box.scrollTop = box.scrollHeight;
  }, [view?.caption, view?.transcript]);

  const start = (mic: boolean) => {
    if (!profile.available || active.current) return;
    setCanMute(mic);
    setSeconds(0);
    const link = new CallLink({
      mic, captions,
      invite: signal => callApi.dial(session, profile, mic, captions, signal),
      update: state => {
        if (active.current !== link) return;
        setView(state);
        if (state.stage === 'ended') {
          active.current = null;
          setText('');
          void callApi.profile(session).then(p => {
            if (!active.current) { setProfile(p); setCaptions(false); }
          }).catch(() => undefined);
        }
      },
      refresh: () => reload.current(),
    });
    active.current = link;
    void link.start();
  };

  const choosing = !view || view.stage === 'ended';
  const name = profile.recipient_label || '角色通话';
  return createPortal(
    <div className="vcall-backdrop" role="dialog" aria-modal="true" aria-label="实时语音通话" data-testid="voice-call-overlay">
      <div className="vcall-panel vcall-role" ref={panel} tabIndex={-1}>
        <header className="vcall-head">
          <span className="vcall-badge">{connected ? `已接通 · ${elapsed(seconds)}` : '私聊语音通话'}</span>
          <button type="button" className="vcall-close" aria-label={choosing ? '关闭' : '挂断并关闭'} onClick={onClose}>×</button>
        </header>
        <div className="vcall-stage">
          <div aria-hidden className={`vcall-portrait${view?.playing ? ' is-speaking' : view?.mic ? ' is-listening' : ''}`}>{avatarInitial(name)}</div>
          <h2>{name}</h2>
          <p className="vcall-sub" role="status">
            {profile.voice_alias ? `${profile.voice_alias} · ` : ''}
            {view && !choosing ? phase(view) : '角色声线'}
          </p>
        </div>
        {view?.note && <p className="vcall-note" role="status">{view.note}</p>}
        {choosing ? <>
          {profile.available ? <>
            <div className="vcall-terms">
              {profile.destinations.map(d => <p key={d}>{d}</p>)}
              <p>{profile.retention}</p>
            </div>
            {profile.captions_allowed && <label className="vcall-check">
              <input type="checkbox" checked={captions} onChange={e => setCaptions(e.target.checked)} />
              本次显示实时字幕
            </label>}
            <div className="vcall-actions">
              {profile.mic_allowed &&
                <button className="btn btn--primary" onClick={() => start(true)}>开麦拨号</button>}
              <button className={profile.mic_allowed ? 'btn' : 'btn btn--primary'} onClick={() => start(false)}>只听和打字</button>
            </div>
          </> : <div className="vcall-terms">
            <p>{profile.reason || '当前私聊还没有可用的通话声线。'}</p>
            <button className="btn" onClick={() => { onClose(); navigate('/settings/dialogue?tab=voice'); }}>设置通话声线</button>
          </div>}
          {local && <button className="vcall-local" onClick={startLocal}>使用本地设备通话</button>}
        </> : <>
          {connected && <div className="vcall-track" data-active={view.mic}>
            <span aria-hidden />{view.mic ? '麦克风已打开' : canMute ? '麦克风已关闭' : '只听和打字'}
          </div>}
          {connected && captions && <div className="vcall-caption" ref={captionBox}>
            {view.transcript && <p><strong>你</strong> {view.transcript}</p>}
            {view.caption && <p><strong>{name}</strong> {view.caption}</p>}
            {!view.transcript && !view.caption && <p>开始说话后，字幕会显示在这里。</p>}
          </div>}
          {connected && <form className="vcall-quick" onSubmit={event => {
            event.preventDefault();
            if (active.current?.sendText(text)) setText('');
          }}>
            <input aria-label="通话中输入文字" value={text} maxLength={4000}
              placeholder="输入文字…" onChange={e => setText(e.target.value)} />
            <button className="btn" type="submit" disabled={!text.trim()}>发送</button>
          </form>}
          <footer className="vcall-controls">
            {connected && canMute && <button className="btn" disabled={view.switching}
              onClick={() => view.mic ? active.current?.mute() : void active.current?.unmute()}>
              {view.switching ? '切换中' : view.mic ? '静音' : '开麦'}
            </button>}
            {connected && <button className="btn" disabled={!view.output} onClick={() => active.current?.interrupt()}>打断</button>}
            <button className="btn button--danger" onClick={onClose}>{connected ? '挂断' : '取消呼叫'}</button>
          </footer>
        </>}
      </div>
    </div>, document.body,
  );
}
