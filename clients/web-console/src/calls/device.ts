import workletUrl from './worklet.ts?worker&url';

export interface AudioEvents {
  rendered(id: number, until: number, time: number): void;
  hold(id: number): void;
  packet(id: number, data: ArrayBuffer): void;
  lostMic(): void;
  failed(reason: string): void;
}

export interface CallDevice {
  prepare(capture: boolean): Promise<void>;
  acquire(): Promise<void>;
  microphone(id: number | null): void;
  open(id: number): void;
  pcm(id: number, chunk: Int16Array): void;
  resume(id: number): void;
  cut(id: number): void;
  time(): number;
  dispose(): void;
}

/** A single worklet keeps the microphone and the speaker on one audio timeline. */
export class BrowserDevice implements CallDevice {
  private context?: AudioContext;
  private node?: AudioWorkletNode;
  private input?: MediaStreamAudioSourceNode;
  private stream?: MediaStream;
  private epoch = 0;
  private closed = false;
  private route = '';

  constructor(private readonly events: AudioEvents) {}

  async prepare(capture: boolean): Promise<void> {
    if (!window.isSecureContext || !window.AudioContext || !window.AudioWorkletNode) {
      throw new Error('请使用支持实时音频的浏览器，通过 HTTPS 或本机地址打开。');
    }
    // A permission sheet or loading the worklet can take longer than the page stays visible.
    document.addEventListener('visibilitychange', this.visibility);
    window.addEventListener('pagehide', this.hidden);
    if (document.hidden) return this.hidden();
    const context = this.context = new AudioContext({ latencyHint: 'interactive' });
    // Resume inside the click handler. The microphone is opt-in and stays disconnected until connected.
    await Promise.all([context.resume(), context.audioWorklet.addModule(workletUrl),
      capture ? this.acquire() : Promise.resolve()]);
    if (this.closed) return;
    if (document.hidden) return this.hidden();
    if (context.state !== 'running' || context.sampleRate < 24000) throw new Error('当前设备无法启动通话音频。');
    const node = this.node = new AudioWorkletNode(context, 'ling-duplex', {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
      channelCount: 1, channelCountMode: 'explicit',
    });
    node.onprocessorerror = () => this.events.failed('音频处理已中止。');
    node.port.onmessage = ({ data: m }) => {
      if (this.closed) return;
      if (m.type === 'rendered') this.events.rendered(m.id, m.until, m.time);
      if (m.type === 'hold') this.events.hold(m.id);
      if (m.type === 'mic') this.events.packet(m.id, m.data);
    };
    node.connect(context.destination);
    context.onstatechange = () => {
      if (!this.closed && context.state !== 'running') this.events.failed('音频已被系统中断。');
    };
    context.addEventListener('sinkchange', this.routeChanged);
    this.route = await this.outputs();
    if (!this.closed) navigator.mediaDevices?.addEventListener?.('devicechange', this.routeChanged);
  }

  private hidden = () => this.events.failed('离开通话页面，已停止录音和播放。');
  private visibility = () => { if (document.hidden) this.hidden(); };
  private outputs = async (): Promise<string> => {
    try {
      const devices = await navigator.mediaDevices?.enumerateDevices?.();
      return (devices ?? []).filter(d => d.kind === 'audiooutput').map(d => d.deviceId + '/' + d.groupId).join(',');
    } catch {
      return '';
    }
  };
  private routeChanged = async (e: Event) => {
    const route = await this.outputs();
    if (!this.closed && (e.type === 'sinkchange' || (this.route && route !== this.route))) {
      this.events.failed('音频输出设备已变化。为避免意外外放，请确认后重新拨号。');
    }
  };

  async acquire(): Promise<void> {
    if (this.stream) return;
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('浏览器无法打开麦克风。可选择只听和打字。');
    const epoch = ++this.epoch;
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: false },
      });
    } catch {
      throw new Error('没有取得麦克风权限。可选择只听和打字。');
    }
    if (this.closed || epoch !== this.epoch || document.hidden) {
      stream.getTracks().forEach(t => t.stop());
      if (!this.closed && document.hidden) this.hidden();
      return;
    }
    this.stream = stream;
    for (const track of stream.getAudioTracks()) {
      track.onended = track.onmute = () => {
        if (!this.closed && this.stream === stream) this.events.lostMic();
      };
    }
  }

  microphone(id: number | null): void {
    this.input?.disconnect();
    this.input = undefined;
    if (id !== null && this.stream && this.node && this.context) {
      this.node.port.postMessage({ type: 'mic', id });
      this.input = this.context.createMediaStreamSource(this.stream);
      this.input.connect(this.node);
      return;
    }
    this.epoch += 1;
    this.node?.port.postMessage({ type: 'mic', id: null });
    this.stream?.getTracks().forEach(track => {
      track.onended = track.onmute = null;
      track.stop();
    });
    this.stream = undefined;
    if (id !== null) this.events.lostMic();
  }

  open(id: number): void { this.node?.port.postMessage({ type: 'open', id }); }
  pcm(id: number, pcm: Int16Array): void {
    this.node?.port.postMessage({ type: 'pcm', id, pcm }, [pcm.buffer]);
  }
  resume(id: number): void { this.node?.port.postMessage({ type: 'resume', id }); }
  cut(id: number): void { this.node?.port.postMessage({ type: 'cut', id }); }

  time(): number {
    const c = this.context;
    if (!c) return 0;
    const time = c.getOutputTimestamp?.().contextTime;
    if (time != null && Number.isFinite(time)) return time;
    return Math.max(0, c.currentTime - (c.baseLatency || 0) - (c.outputLatency || 0));
  }

  dispose(): void {
    if (this.closed) return;
    this.closed = true;
    document.removeEventListener('visibilitychange', this.visibility);
    window.removeEventListener('pagehide', this.hidden);
    navigator.mediaDevices?.removeEventListener?.('devicechange', this.routeChanged);
    this.microphone(null);
    this.node?.disconnect();
    this.node?.port.close();
    if (this.context) {
      this.context.removeEventListener('sinkchange', this.routeChanged);
      this.context.onstatechange = null;
      void this.context.close().catch(() => undefined);
    }
  }
}
