import react from '@vitejs/plugin-react';
import { fileURLToPath } from 'node:url';
import { chromium, type Browser, type BrowserContext, type WebSocketRoute } from 'playwright';
import { afterAll, afterEach, beforeAll, expect, it } from 'vitest';
import { createServer, type ViteDevServer } from 'vite';
import { mediaPath, protocol } from './api';

const root = fileURLToPath(new URL('../..', import.meta.url));
const voicesPath = '/v1/settings/speech/call-voices';
const callPath = '/v1/sessions/w/voice-calls';
const profile = {
  available: true, reason: '', profile_ref: 'private-profile', voice_alias: '夜雨', recipient_label: '小禾',
  destinations: ['百炼北京处理语音', '私聊使用原有的对话与记忆服务'], retention: '定稿与已播内容保存在此私聊。',
  mic_allowed: true, captions_allowed: true,
};
const voice = { id: 'cv1', alias: '夜雨', provider_id: 'talk', source_kind: 'clone', revoked: false, created_at: '' };
let browser: Browser;
let server: ViteDevServer;
let context: BrowserContext;
let address = '';
const json = (body: unknown, status = 200) => ({ status, json: body });

beforeAll(async () => {
  server = await createServer({ root, configFile: false, plugins: [react()], logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 } });
  await server.listen();
  const addr = server.httpServer?.address();
  if (!addr || typeof addr === 'string') throw new Error('Vite 未启动');
  address = 'http://127.0.0.1:' + addr.port;
  browser = await chromium.launch({ args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'] });
}, 60000);
afterEach(async () => { await context?.close(); });
afterAll(async () => { await browser?.close(); await server?.close(); });

async function open(width: number, preview = false, stall = false, endBeforeConnect?: string) {
  context = await browser.newContext({ viewport: { width, height: 800 } });
  const page = await context.newPage();
  page.setDefaultTimeout(8500);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', msg => {
    if (msg.type() === 'error' && !msg.text().includes('404')) errors.push(msg.text());
  });
  await page.addInitScript(() => {
    const tracks: MediaStreamTrack[] = [];
    const original = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async constraints => {
      const stream = await original(constraints);
      tracks.push(...stream.getTracks());
      return stream;
    };
    Object.defineProperty(window,'trackStates',{ get: () => tracks.map(t=>t.readyState) });
  });
  const tracks = () => page.evaluate(() => Reflect.get(window, 'trackStates') as string[]);
  let added = false;
  let previewed = false;
  let capture = false;
  let captions = false;
  const writes: { path: string; body: Record<string,unknown> }[] = [];
  const received: Record<string,unknown>[] = [];
  const packets: Buffer[] = [];
  let socket: WebSocketRoute;
  const send = (type: string, fields: object = {}) => socket.send(JSON.stringify({ type, ...fields }));
  const speak = (id: number, frames = 10) => {
    send('output.open', { output_id:id, kind: preview ? 'preview' : 'reply' });
    send('output.part', { output_id:id, part_id:'p1', start_sample:0, ...(captions ? { text:'下午一起散步吧。' } : {}) });
    for (let n = 0; n < frames; n++) {
      const data = Buffer.alloc(16 + 960);
      data.writeUInt32BE(id,0);
      data.writeUInt32BE(n,4);
      data.writeBigUInt64BE(BigInt(n * 480),8);
      socket.send(data);
    }
    send('output.boundary', { output_id:id, part_id:'p1',end_sample:frames*480 });
    send('output.end', { output_id:id, total_samples:frames*480 });
  };
  await page.routeWebSocket('**/v1/voice-calls/media', ws => {
    socket = ws;
    ws.onMessage(raw => {
      if (typeof raw !== 'string') {
        packets.push(raw);
        if (!stall && raw.readUInt32BE(4) % 10 === 9) send('mic.ack', {
          mic_id: raw.readUInt32BE(0), received_until: (raw.readUInt32BE(4) + 1) * 320,
        });
        return;
      }
      const frame = JSON.parse(raw);
      received.push(frame);
      if (frame.type === 'bind') send('bound', { capture, captions, up_hz:16000, down_hz:24000, protocol,
        ttl_ms:30000, mic_window:16000, purpose:preview?'preview':'call' });
      if (frame.type === 'ready') {
        if (endBeforeConnect) return send('ended', { reason: endBeforeConnect });
        send('connected', { mic_id:capture ? 1 : null });
        if (preview) speak(1);
      }
      if (frame.type === 'mute') send('mic.state', { muted:frame.muted, mic_id:frame.muted?null:2 });
      if (frame.type === 'playback' && frame.state==='done') {
        send('settled', { output_id:frame.output_id, state:'completed', confirmed_until:frame.played_until });
        if (preview) { previewed = true; send('ended',{ reason:'completed' }); }
      }
      if (frame.type === 'interrupt') send('settled',{output_id:frame.output_id,state:'interrupted',confirmed_until:0});
    });
  });
  await page.route('**/v1/**', route => {
    const req=route.request();
    const path=new URL(req.url()).pathname;
    const body=req.postData() ? req.postDataJSON() : {};
    if(req.method()!=='GET') writes.push({path,body});
    const reply=(value:unknown) => route.fulfill(json(value));
    if (path==='/v1/auth/me') return reply({
      user:{id:'u',subject_id:'s',role:'owner',display_name:'用户',username:'owner'},test_mode:false,
    });
    if (path==='/v1/sessions') return reply({sessions:[{
      schema_version:'v1',session_id:'w',window_id:'w',subject_id:'s',actor_id:'a',title:'小禾',archived:false,
      message_count:0,channel:'web',peer_id:null,created_at:'2026-01-01T00:00:00Z',updated_at:'2026-01-01T00:00:00Z',
    }]});
    if (path==='/v1/sessions/w/messages') return reply({ messages:[],active_turn:null });
    if (path==='/v1/personas') return reply({
      items:[{id:'p1',persona_id:'p1',name:'example',display_name:'小禾',published:true}],
      active_persona_id:'p1',total:1,
    });
    if (path==='/v1/settings/config') return reply({
      schema_version:'v1',revision:1,test_mode:false,dialogue:{call_voices:{other:'cv2'}},
      providers:[{provider_id:'talk',kind:'dashscope_call',enabled:true,has_secret:true}],
      memory:{},life:{},profiles:[],revisions:[],known_kinds:[],known_profiles:[],slots:[],profile_resolutions:[],
    });
    if (path==='/v1/settings/draft') return reply({revision:2,validation_errors:[],state:'draft'});
    if (path==='/v1/settings/publish') return reply({revision:2,state:'published'});
    if (path===voicesPath) {
      if(req.method()==='POST') { added=true; return reply({...voice,previewed:false}); }
      return reply({voices:added?[{...voice,previewed}]:[],system_voices:[{id:'system',name:'示例'}],
        tts_model:'qwen-audio-3.1-tts-flash',asr_model:'fun-asr-realtime'});
    }
    if (path===callPath && req.method()==='GET') return reply(profile);
    if (path===callPath || path===voicesPath+'/cv1/preview') {
      capture=body.input==='pcm';
      captions=!!body.captions;
      return reply({call_id:'c1',purpose:preview?'preview':'call',media_path:mediaPath,ticket:'sample-ticket'});
    }
    return route.fulfill(json({error:{code:'not_found',message:'无此数据'}},404));
  });
  await page.goto(address + (preview ? '/settings/dialogue?tab=voice' : '/s/w'), {waitUntil:'domcontentloaded'});
  const button = (name:string) => page.getByRole('button', { name, exact:true });
  const captureScreen = async (name:string) => {
    if(process.env.LING_CALL_SCREENSHOTS) await page.screenshot({ path: process.env.LING_CALL_SCREENSHOTS + '/' + name + '.png' });
  };
  const fits = () => page.evaluate(() => {
    const element = document.querySelector('.vcall-role') ?? document.querySelector('.call-settings')!;
    return element.scrollWidth <= element.clientWidth + 1 && element.getBoundingClientRect().right <= innerWidth;
  });
  if (!preview) await button('语音通话').click();
  return {page,tracks,received,packets,writes,errors,button,send,speak,captureScreen,fits,
    disconnect: () => socket.close({code:1011})};
}

it('电话响过却未接听，不能透露她是否被叫醒或当成拒接', async () => {
  const {page, button, errors} = await open(375, false, false, 'missed');
  await button('只听和打字').click();
  await page.getByText('无人接听。', { exact:true }).waitFor();
  expect(await page.locator('.vcall-role').innerText()).not.toMatch(/睡|醒|拒接|暂不可用/);
  expect(errors).toEqual([]);
}, 15000);

it('移动端只听和打字，音频线程按输出时钟回报，打断清除未播字幕', async () => {
  const {page,tracks,received,writes,errors,button,send,speak,captureScreen,fits} = await open(340);
  await page.getByText('本次显示实时字幕').click();
  expect(await fits()).toBe(true);
  expect(writes.filter(w => w.path===callPath)).toHaveLength(0);
  await captureScreen('dial');
  await button('只听和打字').click();
  await expect.poll(()=>received.some(m=>m.type==='ready'),{timeout:5500,message:'采集关闭时仍能准备播放'}).toBe(true);
  await page.getByLabel('通话中输入文字').fill('周日下午？');
  await button('发送').click();
  await expect.poll(()=>received.find(m=>m.type==='input.text')?.text).toBe('周日下午？');
  expect(writes.find(w=>w.path===callPath)?.body).toMatchObject({profile_ref:'private-profile', input:'text', captions:true});
  speak(1);
  await expect.poll(()=>received.find(m=>m.state==='done')?.played_until,{timeout:4000}).toBe(4800);
  await page.getByText('下午一起散步吧。',{exact:false}).waitFor();
  expect(await fits()).toBe(true);
  await captureScreen('talk');
  send('output.open',{output_id:2,kind:'reply'});
  send('output.part',{output_id:2,part_id:'p1',text:'未播的文字',start_sample:0});
  await button('打断').click();
  await expect.poll(()=>received.find(m=>m.type==='interrupt')?.played_until).toBe(0);
  expect(await page.getByText('未播的文字').count()).toBe(0);
  await button('挂断').click();
  expect(await tracks()).toEqual([]);
  expect(received[0]).toEqual({type:'bind',call_id:'c1',ticket:'sample-ticket'});
  expect(errors).toEqual([]);
},30000);

it('模拟麦克风静音释放轨道，重新打开从新流的第一包开始',async()=>{
  const {page,tracks,received,packets,errors,button,send,captureScreen}=await open(1080);
  expect(await tracks()).toEqual([]);
  await button('开麦拨号').click();
  await expect.poll(()=>packets.length,{timeout:5500}).toBeGreaterThan(0);
  expect(packets[0]?.length).toBe(656);
  expect(packets[0]?.readUInt32BE(0)).toBe(1);
  send('listen.start',{listen_id:'l',mic_id:1});
  send('transcript',{listen_id:'l',utterance_id:'u',revision:1,text:'未经允许的字幕',final:false});
  await captureScreen('mic');
  expect(await page.getByText('未经允许的字幕').count()).toEqual(0);
  send('listen.end',{listen_id:'l'});
  send('output.open',{output_id:1,kind:'reply'});
  send('error',{scope:'output',code:'private_chat_required',output_id:1,retryable:false});
  send('settled',{output_id:1,state:'failed',confirmed_until:0});
  const privateHint = page.getByText(/这条指令未执行/);
  await privateHint.waitFor({timeout:3000});
  expect(await tracks()).toEqual(['live']);
  send('output.open',{output_id:2,kind:'reply'});
  send('input.accepted',{input_id:'next',source:'asr'});
  await privateHint.waitFor({state:'hidden',timeout:3000});
  send('settled',{output_id:2,state:'completed',confirmed_until:0});
  await button('静音').click();
  await expect.poll(tracks).toEqual(['ended']);
  await button('开麦').click();
  await expect.poll(()=>packets.find(b=>b.readUInt32BE(0)===2)?.readUInt32BE(4),{timeout:5000}).toBe(0);
  await button('挂断').click();
  await expect.poll(tracks).toEqual(['ended','ended']);
  await expect.poll(()=>received.some(m=>m.type==='hangup')).toBe(true);
  expect(errors).toEqual([]);
},30000);

it('导入克隆音色，完整试听后才能选用，发布保留其他人设设置',async()=>{
  const {page,tracks,writes,errors,button,captureScreen,fits}=await open(375,true);
  await page.getByLabel('声线来源').selectOption('clone');
  await page.getByLabel('百炼音色 ID').fill('sample-clone');
  await page.getByLabel('本地名称').fill('夜雨');
  expect(await button('核验并添加').isDisabled()).toBe(true);
  await page.getByText('我已确认有权使用所选声线').click();
  await captureScreen('import');
  expect(await fits()).toBe(true);
  await button('核验并添加').click();
  await button('试听').waitFor();
  expect(await button('选用此声线').isDisabled()).toBe(true);
  await button('试听').click();
  await button('选用此声线').click();
  await captureScreen('voice');
  expect(await fits()).toBe(true);
  await button('保存并发布').click();
  await expect.poll(()=>writes.find(w=>w.path==='/v1/settings/draft')?.body.dialogue)
    .toMatchObject({call_voices:{p1:'cv1',other:'cv2'}});
  expect(JSON.stringify(writes.filter(w=>w.path!==voicesPath))).not.toContain('sample-clone');
  expect(await tracks()).toEqual([]);
  expect(errors).toEqual([]);
},30000);
it('链路停滞先关闭输入，通话授权到期后结束收听',async()=>{
  const {page,tracks,received,packets,button,send,errors}=await open(390,false,true);
  await button('开麦拨号').click();
  await expect.poll(()=>received.some(m=>m.type==='mute'&&m.muted),{timeout:6500}).toBe(true);
  expect(packets).toHaveLength(50);
  await expect.poll(tracks).toEqual(['ended']);
  await page.getByLabel('通话中输入文字').fill('还能听见吗');
  await button('发送').click();
  await expect.poll(()=>received.some(m=>m.type==='input.text')).toBe(true);
  send('grant',{ttl_ms:120});
  await page.getByText(/未收到通话授权续期/).waitFor();
  expect(errors).toEqual([]);
},30000);
it('等待麦克风权限时离开页面，迟到的授权不会呼叫或留下轨道', async () => {
  const { page, tracks, writes, received, errors, button } = await open(390);
  await page.evaluate(() => {
    const original = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async constraints => {
      const stream = await original(constraints);
      await new Promise<void>(resolve => { Reflect.set(window, 'grantMic', resolve); });
      return stream;
    };
  });
  await button('开麦拨号').click();
  await page.waitForFunction(() => typeof Reflect.get(window, 'grantMic') === 'function');
  await page.evaluate(() => {
    window.dispatchEvent(new PageTransitionEvent('pagehide'));
    Reflect.get(window, 'grantMic')();
  });
  await expect.poll(tracks).toEqual(['ended']);
  await page.getByText(/离开通话页面/).waitFor();
  expect(received).toEqual([]);
  expect(writes.filter(w => w.path === callPath)).toHaveLength(0);
  expect(errors).toEqual([]);
}, 30000);

it('收到超出播放窗口的音频立即停止，关麦后不再消费积压', async () => {
  const { page, tracks, received, errors, button, speak } = await open(390);
  await button('开麦拨号').click();
  await expect.poll(() => received.some(m => m.type === 'ready'), { timeout: 6000 }).toBe(true);
  speak(1, 80);
  await page.getByText(/通话数据不连续/).waitFor();
  await expect.poll(tracks).toEqual(['ended']);
  expect(received.some(m => m.state === 'done')).toBe(false);
  expect(errors).toEqual([]);
}, 30000);

it.each([
  [375, 'dark', 'draft'], [1440, 'light', 'accepted'], [375, 'light', 'pending'], [1440, 'dark', 'rejected'],
] as const)('断线重拨保留本次草稿且不重发 %i %s %s', async (width, theme, mode) => {
  const { page, button, disconnect, received, send, fits, errors } = await open(width);
  await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
  await button('只听和打字').click();
  const field = page.getByLabel('通话中输入文字');
  const inputs = () => received.filter(frame => frame.type === 'input.text');
  if (mode !== 'draft') {
    await field.fill('已经提交的那一条');
    await field.press('Enter');
    await expect.poll(() => inputs().length).toBe(1);
    const event_id = inputs()[0]?.event_id;
    if (mode === 'accepted') send('input.accepted', { event_id, input_id: 'first', source: 'text' });
    if (mode === 'pending') send('input.accepted', { event_id: 'different', source: 'text' });
    if (mode === 'rejected') send('error', { event_id, scope:'output', code:'private_chat_required' });
    await expect.poll(() => field.inputValue()).toBe('');
  }
  await field.fill('另一条还没说完');
  await disconnect();
  await button('只听和打字').click();
  await field.waitFor();
  expect(await field.inputValue()).toBe('另一条还没说完');
  expect(inputs()).toHaveLength(mode === 'draft' ? 0 : 1);
  if (mode === 'pending' || mode === 'rejected') {
    await page.getByText(mode === 'pending' ? '接收状态待核对' : '这条未受理', { exact:true }).waitFor();
    expect(await page.getByText('已经提交的那一条', { exact:true }).isVisible()).toBe(true);
    expect(await button('放回输入框').count()).toBe(0);
    await field.fill('');
    await button('放回输入框').click();
    expect(await field.inputValue()).toBe('已经提交的那一条');
    expect(inputs()).toHaveLength(1);
  } else {
    expect(await page.getByText('已经提交的那一条', { exact:true }).count()).toBe(0);
  }
  expect(await fits()).toBe(true);
  await field.fill('🌱'.repeat(4000) + '尾');
  expect((await field.inputValue()).endsWith('尾')).toBe(true);
  expect(await button('发送').isDisabled()).toBe(true);
  await field.fill('🌱'.repeat(4000));
  expect(await button('发送').isEnabled()).toBe(true);
  expect(errors).toEqual([]);
}, 30000);
