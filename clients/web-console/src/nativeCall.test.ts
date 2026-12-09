import { afterEach, expect, it, vi } from 'vitest';
import { LocalVoiceCall, localRecognizer } from './nativeCall';

afterEach(() => vi.unstubAllGlobals());
function recognizer(initial = 'available') {
  let instance: R | undefined;
  class R {
    static available = vi.fn(async () => initial);
    static install = vi.fn();
    private local = false;
    get processLocally() { return this.local; }
    set processLocally(value: boolean) { this.local = value; }
    onstart: (() => void) | null = null;
    onspeechstart: (() => void) | null = null;
    onend: (() => void) | null = null;
    onresult: ((v: object) => void) | null = null;
    start() { this.onstart?.(); }
    abort = vi.fn();
    constructor() { instance = this; }
  }
  return {R, device:() => instance!};
}
it('checks installed, explicitly local support without installing or using a cloud recognizer', async () => {
  for (const availability of ['downloadable', 'unavailable', 'available']) {
    const {R, device} = recognizer(availability);
    const rec = await localRecognizer({SpeechRecognition:R} as unknown as Window);
    expect(R.available).toHaveBeenCalledWith({langs:['zh-CN'],processLocally:true});
    expect(R.install).not.toHaveBeenCalled();
    if (availability !== 'available') { expect(device()).toBeUndefined(); expect(rec).toBeNull(); }
    else expect(rec?.processLocally).toBe(true);
  }
});
it('a late offer cannot reach the speaker; only ended on the fresh utterance posts a receipt', async () => {
  const {R,device} = recognizer();
  let index = 0;
  let late: ((v:object)=>void) | undefined;
  let readbacks = 0;
  const speak = vi.fn();
  const cancel = vi.fn();
  const fetch = vi.fn(async (path: string, opts: RequestInit) => {
    const data = JSON.parse(opts.body as string);
    let result: object = {};
    if (path.endsWith('/sessions')) result={session_id:'s',device_key:'k'};
    else {
      expect((opts.headers as Record<string,string>)['X-Ling-Device-Key']).toBe('k');
      if (path.endsWith('/turns')) result={turn_id:'t'+(++index)};
      if (path.endsWith('/input') && data.text === 'old') result=await new Promise(r=>{late=r;});
      if (path.endsWith('/input') && data.text === 'new') result={turn_id:'t2',state:'offered',action:'speak',text:'new audio'};
      if (path.endsWith('/receipt')) { ++readbacks; expect(data).toEqual({action:'speak',executed:true,played_ms:350}); }
    }
    return {ok:true,json:async()=>result};
  });
  vi.stubGlobal('SpeechSynthesisUtterance', class { constructor(public text: string) {} });
  const call = new LocalVoiceCall(vi.fn(), {SpeechRecognition:R,fetch,crypto:{randomUUID:()=>'device'},
    speechSynthesis:{getVoices:()=>[{localService:true,lang:'zh-CN'}], speak, cancel}} as unknown as Window);
  await call.start();
  function final(text: string) {
    device().onspeechstart?.();
    device().onresult?.({resultIndex:0,results:[{isFinal:true,0:{transcript:text}}]});
  }
  final('old');
  await vi.waitFor(()=>expect(late).toBeDefined());
  final('new');
  await vi.waitFor(()=>expect(speak).toHaveBeenCalledTimes(1));
  expect(readbacks).toBe(0);
  late!({turn_id:'t1',state:'offered',action:'speak',text:'stale'});
  const utt=speak.mock.calls[0]![0];
  expect(utt.text).toBe('new audio');
  utt.onend({elapsedTime:0.35});
  await vi.waitFor(()=>expect(readbacks).toBe(1));
  expect(speak).toHaveBeenCalledTimes(1);
  call.close();
});
