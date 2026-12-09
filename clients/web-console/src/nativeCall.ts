// Only opt into recognition implemented *on this device*. Never use a network
// recognizer, install a language pack, or accept typed text as an ASR result.
type RecognitionResult = {isFinal: boolean; 0: {transcript: string}};
type Recognition = {
  processLocally: boolean; lang: string; continuous: boolean; interimResults: boolean;
  start(): void; abort(): void;
  onstart: (() => void) | null; onspeechstart: (() => void) | null; onend: (() => void) | null;
  onerror: ((ev: {error: string}) => void) | null;
  onresult: ((ev: {resultIndex: number; results: ArrayLike<RecognitionResult>}) => void) | null;
};
export type RecognitionClass = {
  new(): Recognition;
  available?(cfg: {langs: string[]; processLocally: true}): Promise<string>;
};
type DeviceWindow = Window & {SpeechRecognition?: RecognitionClass; webkitSpeechRecognition?: RecognitionClass};
export const unavailable = '此浏览器没有可用的本地中文语音识别。可以打字，不会改用云端识别。';

export async function localRecognizer(win: DeviceWindow): Promise<Recognition | null> {
  const Type = win.SpeechRecognition ?? win.webkitSpeechRecognition;
  if (!Type?.available || !('processLocally' in Type.prototype)) return null;
  if (await Type.available({ langs: ['zh-CN'], processLocally: true }) !== 'available') return null;
  const rec = new Type();
  rec.processLocally = true;
  if (rec.processLocally !== true) return null;
  rec.lang = 'zh-CN';
  rec.continuous = false;
  rec.interimResults = true;
  return rec;
}

type Choice = { state?: string; turn_id?: string; action?: string; text?: string; session_id?: string; device_key?: string };
export type CallStatus = (state: {label?: string; caption?: string; error?: string; listening?: boolean}) => void;

export class LocalVoiceCall {
  private rec: Recognition | null = null;
  private closed = false;
  private path = '';
  private key = '';
  private generation = 0;
  private turn?: Promise<string | undefined>;
  private turnQueue: Promise<unknown> = Promise.resolve();
  private sequence = 0;
  private speaking: SpeechSynthesisUtterance | null = null;

  constructor(private status: CallStatus, private win = window as DeviceWindow) {}

  private async post(path: string, body: object = {}, withKey = true): Promise<Choice> {
    const res = await this.win.fetch(path, { method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', ...(withKey ? {'X-Ling-Device-Key': this.key} : {}) },
      body: JSON.stringify(body) });
    if (!res.ok) throw Error('设备会话不可用，请重新接通。');
    return res.json();
  }

  private cancelOutput() {
    ++this.generation;
    if (this.speaking) {
      this.speaking.onend = this.speaking.onerror = null;
      this.speaking = null;
      this.win.speechSynthesis.cancel();
    }
  }

  private begin() {
    this.cancelOutput();
    this.sequence = 0;
    const gen = this.generation;
    const request = this.turnQueue.then(async () => {
      if (this.closed || gen !== this.generation) return;
      return (await this.post(this.path + '/turns')).turn_id;
    });
    this.turn = request;
    this.turnQueue = request.catch(() => undefined);
    // If speechstart has no result, still consume a failure from this async event.
    void request.catch(() => this.fail('设备会话不可用，请重新接通。'));
  }

  private fail(message: string) {
    if (this.closed) return;
    this.status({error: message, listening:false});
    this.close();
  }

  async start() {
    try {
      const rec = await localRecognizer(this.win);
      if (this.closed) return;
      if (!rec) { this.fail(unavailable); return; }
      const synth = this.win.speechSynthesis;
      // Don't substitute a cloud voice. A device without local output can still pause.
      const voice = synth?.getVoices().find(v => v.localService && /^zh/i.test(v.lang));
      const created = await this.post('/v1/embodiment/sessions', {
        device_id: this.win.crypto.randomUUID(), presence:'phone_call', actions: voice ? ['speak'] : [],
      }, false);
      if (!created.session_id || !created.device_key) throw Error();
      this.path = '/v1/embodiment/sessions/' + encodeURIComponent(created.session_id);
      this.key = created.device_key;
      if (this.closed) { await this.post(this.path + '/end'); return; }
      this.rec = rec;
      let granted = false, heardRound = false;
      rec.onstart = () => {
        heardRound = false;
        if (!granted) {
          granted = true;
          this.turnQueue = this.post(this.path + '/grant', {microphone: true})
            .catch(() => this.fail('设备授权失败，请重新接通。'));
        }
        this.status({label: voice ? '正在本机聆听，开口可打断播音' : '正在本机聆听；此设备没有本地中文播音音色', listening:true});
      };
      rec.onspeechstart = () => { heardRound = true; this.begin(); };
      rec.onresult = event => {
        const entry = event.results[event.resultIndex];
        if (this.closed || !entry) return;
        const text = entry[0].transcript.trim();
        if (!text) return;
        if (!heardRound) { heardRound = true; this.begin(); }
        const gen = this.generation, seq = this.sequence++, turn = this.turn;
        this.status({caption: (entry.isFinal ? '转写：' : '临时字幕：') + text});
        void (async () => {
          const tid = await turn;
          if (this.closed || gen !== this.generation || !tid) return;
          const url = this.path + '/turns/' + encodeURIComponent(tid);
          const result = await this.post(url + '/input', {sequence:seq, is_final:entry.isFinal, text});
          if (this.closed || gen !== this.generation || result.turn_id !== tid ||
              result.state !== 'offered' || result.action !== 'speak' || !result.text || !voice) return;
          const utterance = new SpeechSynthesisUtterance(result.text);
          utterance.voice = voice;
          this.speaking = utterance;
          // A generated string isn't audible. Only device callbacks produce receipts.
          const settle = (ms: number, completed: boolean) => {
            if (this.closed || this.speaking !== utterance || gen !== this.generation) return;
            this.speaking = null;
            void this.post(url + '/receipt', {action:'speak', played_ms:ms, executed:completed && ms > 0})
              .catch(() => this.fail('设备回执未能送达，不会重复播放。'));
            this.status({label: completed && ms > 0 ? '本机已播完，等待下一句' : '没有收到完整播音回执'});
          };
          utterance.onstart = () => this.status({label:'本机正在播音，开口可打断'});
          utterance.onend = ev => settle(Math.max(0, Math.round((ev.elapsedTime || 0) * 1000)), true);
          utterance.onerror = ev => settle(Math.max(0, Math.round((ev.elapsedTime || 0) * 1000)), false);
          synth.speak(utterance);
        })().catch(() => this.fail('设备连接中断，可以打字。'));
      };
      rec.onerror = ev => {
        if (ev.error !== 'no-speech' && ev.error !== 'aborted')
          this.fail('本机识别未就绪或没有麦克风权限，可以打字。');
      };
      rec.onend = () => {
        if (!this.closed) {
          try { rec.start(); } catch { this.fail('本机识别已结束，可以打字。'); }
        }
      };
      rec.start();
    } catch { this.fail('本机识别或设备会话不可用，可以打字。'); }
  }

  interrupt() {
    const old = this.turn;
    this.turn = undefined;
    this.cancelOutput();
    if (old) void old.then(tid => tid ? this.post(this.path + '/turns/' + encodeURIComponent(tid) + '/interrupt') : undefined)
      .catch(() => { /* No retries of previously offered output. */ });
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.cancelOutput();
    if (this.rec) {
      this.rec.onend = this.rec.onresult = this.rec.onerror = this.rec.onspeechstart = this.rec.onstart = null;
      this.rec.abort();
    }
    if (this.path) void this.post(this.path + '/end').catch(() => undefined);
  }
}
