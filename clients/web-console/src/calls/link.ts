import { type Invite, eventId, mediaPath, protocol, reason } from './api';
import { type AudioEvents, type CallDevice, BrowserDevice } from './device';
import { Downlink, SpeakerClock, micHz, speakerHz } from './pcm';

export interface CallView {
  stage: 'preparing' | 'dialing' | 'connected' | 'ended';
  mic: boolean;
  switching: boolean;
  output: boolean;
  playing: boolean;
  held: boolean;
  transcript: string;
  caption: string;
  note: string;
  result: string;
}

export function initialView(): CallView {
  return {
    stage: 'preparing', mic: false, switching: false, output: false, playing: false, held: false,
    transcript: '', caption: '', note: '', result: '',
  };
}

interface Options {
  mic: boolean;
  captions: boolean;
  preview?: boolean;
  invite: (signal: AbortSignal) => Promise<Invite>;
  update: (value: CallView) => void;
  refresh?: () => void;
  textReceipt?: (id: string, accepted: boolean) => void;
}

class Output {
  data: Downlink;
  captions = new Map<string,{ text: string; start: number; end?: number }>();
  clock = new SpeakerClock();
  hold = '';
  reported = 0;
  stopped = false;
  done = false;
  constructor(readonly id: number) { this.data = new Downlink(id); }

  text(at: number, confirmed = false): string {
    return [...this.captions.values()]
      .filter(p => confirmed ? p.end != null && p.end <= at : p.start < at)
      .map(p => p.text).join('');
  }
}

// Control frames are parsed as untrusted data. No provider origin, token or cross-origin URL
// can be supplied as a dial target. The binding ticket only ever travels in the first frame.
type Frame = Record<string, unknown>;
function str(x: unknown): string {
  if (typeof x !== 'string') throw new TypeError('invalid control');
  return x;
}
function pos(x: unknown): number {
  if (typeof x !== 'number' || !Number.isSafeInteger(x) || x < 0) throw new RangeError('invalid position');
  return x;
}
function streamId(x: unknown): number {
  const id = pos(x);
  if (id < 1 || id >= 2 ** 32) throw new RangeError('invalid stream');
  return id;
}

export class CallLink {
  private view = initialView();
  private device: CallDevice;
  private socket?: WebSocket;
  private abort = new AbortController();
  private bound = false;
  private timer?: number;
  private joining?: number;
  private grant?: number;
  private windowSamples = 0;
  private sent = 0;
  private acknowledged = 0;
  private output?: Output;
  private mic: number | null = null;
  private wantMic: boolean;
  private listen = '';
  private transcripts = new Map<string,{ revision: number; text: string; final: boolean }>();
  private last = 0;
  private lastMic = 0;
  private previewDone = false;

  constructor(private options: Options, createDevice: (events: AudioEvents) => CallDevice = e => new BrowserDevice(e)) {
    this.wantMic = options.mic;
    this.device = createDevice({
      rendered: (id, until, time) => {
        const out = this.output;
        if (out?.id === id && !out.stopped) out.clock.mark(time, until, out.data.received);
      },
      hold: id => this.onHold(id),
      packet: (id, bytes) => this.uplink(id, bytes),
      lostMic: () => this.mute('麦克风被中断，可以继续打字。'),
      failed: note => this.close('device_unavailable', note),
    });
  }

  private get closed(): boolean { return this.abort.signal.aborted; }
  private show(change: Partial<CallView>): void {
    if (this.closed && change.stage !== 'ended') return;
    this.view = { ...this.view, ...change };
    this.options.update(this.view);
  }

  async start(): Promise<void> {
    try {
      this.show(initialView());
      await this.device.prepare(this.wantMic);
      if (this.closed) return;
      this.show({ stage: 'dialing' });
      const invite = await this.options.invite(this.abort.signal);
      if (this.closed) return;
      if (invite.media_path !== mediaPath || invite.purpose !== (this.options.preview ? 'preview' : 'call')) {
        throw new Error('通话邀请与当前入口不符。');
      }
      const url = new URL(mediaPath, location.origin);
      url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = this.socket = new WebSocket(url);
      ws.binaryType = 'arraybuffer';
      ws.onopen = () => this.send('bind', { call_id: invite.call_id, ticket: invite.ticket });
      ws.onmessage = ({ data }) => {
        if (this.closed) return;
        try {
          if (typeof data === 'string') this.control(JSON.parse(data));
          else if (data instanceof ArrayBuffer) this.downlink(data);
          else throw new Error('invalid frame');
        } catch {
          this.close('invalid_frame', '通话数据不连续或格式不兼容，请重新拨号。');
        }
      };
      ws.onclose = ws.onerror = () => this.close('disconnected');
      this.joining = window.setTimeout(() => this.close('timeout'), 60000);
      this.timer = window.setInterval(() => this.tick(), 20);
    } catch (error) {
      if (!this.closed) this.close('unavailable', error instanceof Error ? error.message : '无法开始通话。');
    }
  }

  private send(type: string, fields: Frame): boolean {
    const ws = this.socket;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify({ type, ...fields }));
      return true;
    } catch {
      this.close('disconnected');
      return false;
    }
  }

  private renew(ttl: number): void {
    if (!ttl || ttl > 30000) throw new RangeError('invalid grant');
    window.clearTimeout(this.grant);
    this.grant = window.setTimeout(() => this.close('grant_expired'), ttl);
  }

  private control(m: Frame): void {
    const type = str(m.type);
    const capture = this.options.mic;
    if (type === 'ended') {
      const code = str(m.reason);
      this.close(code === 'completed' && !this.previewDone ? 'unknown' : code);
      return;
    }
    if (type === 'error') {
      const note = reason(str(m.code));
      if (m.code === 'private_chat_required' && m.event_id) this.options.textReceipt?.(str(m.event_id), false);
      if (m.scope === 'input' && capture && m.code !== 'invalid_cursor') {
        this.wantMic = false;
        this.mic = null;
        this.device.microphone(null);
        this.show({ mic: false, switching: false, note });
      } else if (m.scope === 'call' || m.code === 'invalid_cursor') this.close('failed', note);
      else if (m.scope !== 'cue') this.show({ note });
      return;
    }
    if (type === 'bound') {
      if (this.bound || m.protocol !== protocol || m.up_hz !== micHz || m.down_hz !== speakerHz ||
          m.capture !== capture || m.captions !== this.options.captions ||
          m.purpose !== (this.options.preview ? 'preview' : 'call')) throw new Error('wrong binding');
      this.bound = true;
      this.renew(pos(m.ttl_ms ?? 30000));
      if (capture && m.mic_window != null) {
        this.windowSamples = pos(m.mic_window);
        if (this.windowSamples < micHz / 50 || this.windowSamples > micHz) throw new RangeError('invalid mic window');
      }
      this.send('ready', { capture, playback: true, resources: [] });
      return;
    }
    if (!this.bound) throw new Error('missing binding');
    if (type === 'grant') {
      this.renew(pos(m.ttl_ms));
      return;
    }
    if (type === 'mic.ack') {
      if (this.mic && this.mic === m.mic_id) {
        const received = pos(m.received_until);
        if (received > this.sent) throw new RangeError('invalid mic position');
        this.acknowledged = Math.max(this.acknowledged, received);
      }
      return;
    }
    if (type === 'connected' || type === 'mic.state') {
      const starting = type === 'connected';
      if (this.view.stage !== (starting ? 'dialing' : 'connected')) throw new Error('mic state');
      const id = m.mic_id == null ? null : streamId(m.mic_id);
      if (id !== null && (!capture || this.options.preview)) throw new Error('unexpected microphone');
      if (id !== null && (id <= this.lastMic || !this.wantMic)) return;
      window.clearTimeout(this.joining);
      this.mic = id;
      if (id) this.lastMic = id;
      this.sent = this.acknowledged = 0;
      this.wantMic = !!id;
      this.show({ stage: 'connected', mic: !!id, switching: false, ...(id ? { note: '' } : {}) });
      this.device.microphone(id);
      return;
    }
    if (this.view.stage !== 'connected') throw new Error('not connected');
    if (type === 'listen.start') {
      if (m.mic_id !== this.mic || !this.mic) return;
      this.listen = str(m.listen_id);
      this.transcripts.clear();
      this.show({ transcript: '' });
      return;
    }
    if (type === 'transcript') {
      if (!this.options.captions || m.listen_id !== this.listen || !this.listen) return;
      const key = str(m.utterance_id);
      const previous = this.transcripts.get(key);
      const revision = pos(m.revision);
      if (previous && (previous.final || revision <= previous.revision)) return;
      this.transcripts.set(key, { revision, text: str(m.text), final: m.final === true });
      this.show({ transcript: [...this.transcripts.values()].map(t => t.text).join('') });
      return;
    }
    if (type === 'listen.end') {
      if (this.listen === m.listen_id) {
        this.listen = '';
        this.show({ transcript: [...this.transcripts.values()].filter(t => t.final).map(t => t.text).join('') });
        this.transcripts.clear();
      }
      return;
    }
    if (type === 'input.accepted') {
      if (m.source === 'text' && m.event_id) this.options.textReceipt?.(str(m.event_id), true);
      if (this.view.note === reason('private_chat_required')) this.show({ note: '' });
      this.options.refresh?.();
      return;
    }
    if (type === 'output.open') {
      const id = streamId(m.output_id);
      if (id <= this.last) return;
      if (this.output || (m.kind === 'preview') !== !!this.options.preview) throw new Error('unexpected output');
      this.last = id;
      this.output = new Output(id);
      this.device.open(id);
      this.show({ output: true, playing: false, held: false, caption: '' });
      return;
    }
    const out = this.output;
    if (!out || m.output_id !== out.id) return;
    if (type === 'settled') {
      const until = pos(m.confirmed_until);
      if (until > out.clock.played) throw new Error('unverified playback');
      this.previewDone = !!this.options.preview && out.done && m.state === 'completed' && until === out.data.end;
      this.device.cut(out.id);
      this.output = undefined;
      this.show({
        playing: false, output: false, held: false, caption: out.text(until, true),
        ...(m.state === 'failed' && !this.view.note ? { note: reason('output_failed') } : {}),
      });
      this.options.refresh?.();
      return;
    }
    if (type === 'cancel') {
      if (!out.stopped) this.interrupt(str(m.reason));
      if (m.reason === 'playback_timeout' || m.reason === 'voice_unavailable') this.show({ note: reason(m.reason) });
      return;
    }
    if (out.stopped || out.done) return;
    if (type === 'output.part') {
      const start = pos(m.start_sample);
      if (start !== out.data.received) throw new Error('caption gap');
      if (this.options.captions && m.text) out.captions.set(str(m.part_id), { start, text: str(m.text) });
    } else if (type === 'output.boundary') {
      const part = out.captions.get(str(m.part_id));
      if (part) part.end = pos(m.end_sample);
    } else if (type === 'output.end') {
      out.data.finish(pos(m.total_samples));
      this.tick();
    } else if (type === 'resume' && out.hold && m.hold_id === out.hold) {
      out.hold = '';
      this.device.resume(out.id);
      this.show({ held: false, playing: out.clock.played > 0 });
    }
  }

  private downlink(bytes: ArrayBuffer): void {
    const out = this.output;
    if (!out || out.stopped || out.done) return;
    const pcm = out.data.decode(bytes);
    // Allow one packet of slack for peers that account for progress by whole frames.
    if (out.data.received - out.reported > 21 * speakerHz / 50) throw new Error('audio backlog');
    if (pcm) this.device.pcm(out.id, pcm);
  }

  private uplink(id: number, data: ArrayBuffer): void {
    if (this.closed || this.mic !== id || !this.wantMic || !this.socket) return;
    if (this.socket.bufferedAmount > micHz * 2 ||
        (this.windowSamples && this.sent + micHz / 50 - this.acknowledged > this.windowSamples)) {
      this.mute('网络积压，已关麦。恢复后可重新打开。');
      return;
    }
    if (this.socket.readyState !== WebSocket.OPEN) return this.close('disconnected');
    try {
      this.socket.send(data);
      this.sent += micHz / 50;
    } catch {
      this.close('disconnected');
    }
  }

  private position(out: Output): number {
    return out.hold || out.stopped ? out.clock.played : out.clock.read(this.device.time());
  }

  private tick(): void {
    const out = this.output;
    if (!out || out.done || out.stopped || out.hold || this.closed) return;
    const cursor = this.position(out);
    const done = !!out.data.end && cursor === out.data.end;
    if (!done && cursor - out.reported < speakerHz * .06) return;
    out.done = done;
    out.reported = cursor;
    const caption = out.text(cursor);
    if (caption !== this.view.caption || this.view.playing !== !done) this.show({ playing: !done, caption });
    this.send('playback', { state: done ? 'done' : 'playing', output_id: out.id, played_until: cursor });
  }

  private onHold(id: number): void {
    const out = this.output;
    if (!out || out.id !== id || out.hold || out.done || out.stopped) return;
    if (!this.mic) {
      this.device.resume(id);
      return;
    }
    const played = this.position(out);
    out.hold = eventId();
    this.show({ held: true, playing: false });
    this.send('hold', {
      output_id: id, event_id: out.hold, played_until: played,
      ...(this.listen ? { listen_id: this.listen } : {}),
    });
  }

  interrupt(why = 'button'): void {
    const out = this.output;
    if (!out || out.stopped || this.closed) return;
    const played = this.position(out);
    out.stopped = true;
    this.device.cut(out.id);
    this.show({ playing: false, output: false, held: false, caption: out.text(played, true) });
    this.send('interrupt', { event_id: eventId(), output_id: out.id, played_until: played, reason: why });
  }

  sendText(raw: string): string | null {
    if (this.closed || this.options.preview || this.view.stage !== 'connected' || !raw.trim()) return null;
    this.interrupt('new_input');
    this.show({ transcript: this.options.captions ? raw.trim() : '', note: '' });
    const id = eventId();
    return this.send('input.text', { event_id: id, text: raw.trim() }) ? id : null;
  }

  mute(note = ''): void {
    if (!this.options.mic || this.closed) return;
    this.wantMic = false;
    this.mic = null;
    this.listen = '';
    this.transcripts.clear();
    this.device.microphone(null);
    this.show({ mic: false, switching: this.bound, note, transcript: '' });
    if (this.view.stage === 'connected') this.send('mute', { event_id: eventId(), muted: true });
    else this.close('device_unavailable');
  }

  async unmute(): Promise<void> {
    if (!this.options.mic || this.view.stage !== 'connected' || this.wantMic || this.closed) return;
    this.wantMic = true;
    this.show({ switching: true, note: '' });
    try {
      await this.device.acquire();
      if (!this.closed && this.wantMic) this.send('mute', { event_id: eventId(), muted: false });
    } catch {
      this.wantMic = false;
      this.show({ switching: false, note: '无法打开麦克风，请检查权限。' });
    }
  }

  hangup(): void {
    if (this.closed) return;
    const out = this.output;
    const last = out && !out.stopped ? { output_id: out.id, played_until: this.position(out) } : {};
    this.send('hangup', { event_id: eventId(), ...last });
    this.close('hangup');
  }

  private close(code: string, note?: string): void {
    if (this.closed) return;
    this.abort.abort();
    window.clearInterval(this.timer);
    window.clearTimeout(this.grant);
    window.clearTimeout(this.joining);
    this.device.dispose();
    this.mic = null;
    this.output = undefined;
    this.transcripts.clear();
    const ws = this.socket;
    if (ws) {
      ws.onopen = ws.onclose = ws.onerror = ws.onmessage = null;
      ws.close();
    }
    this.show({ ...initialView(), stage: 'ended', result: code, note: note || reason(code) });
    if (this.bound) this.options.refresh?.();
  }
}
