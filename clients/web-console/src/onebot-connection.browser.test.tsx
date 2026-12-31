import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, expect, it } from 'vitest';
import { chromium, type Browser, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import { makeConnector, makeField, makeResponse, onebotFields } from './connectors.fixtures.test-helpers';
import { draftFromFields } from './connectors/model';
import { ACCOUNT, LISTENER, napcatAddress, oneBotPlan, savedOneBot, TRANSPORT } from './connectors/onebot';
import type { ConnectorChangeRequest, OneBotListener, OneBotMode, OneBotTransport } from './types';
import type { Choices } from './onebotHandover';

const ws = { mode:'reverse_ws', listener:'shared' } as const;
it('地址按实例和协议生成，不把通配、回环、登录信息或令牌放进客户端', () => {
  expect(napcatAddress('https://ling.example.org/proxy/', 'default', ws)).toBe('wss://ling.example.org/proxy/v1/onebot/instances/default/ws');
  expect(napcatAddress('http://192.0.2.10:6799', 'daily', {...ws, listener:'dedicated'})).toBe('ws://192.0.2.10:6799');
  expect(napcatAddress('https://ling.example.org', 'daily', {...ws, mode:'http'})).toBe('https://ling.example.org/v1/onebot/instances/daily/events');
  expect(napcatAddress('https://ling.example.org', 'default', {...ws, mode:'http'})).toBe('https://ling.example.org/v1/onebot/events');
  for (const bad of ['127.1','0.0.0.0','localhost.','[::]','[::1]','[::ffff:127.0.0.1]',
    'example.org#secret','example.org?token=x','a:b@example.org','example.org\\path']) {
    expect(napcatAddress('http://' + bad, 'default', ws)).toBeNull();
  }
});

const key = (name: string) => 'LING_ONEBOT_' + name;
const root = '/v1/settings/connectors';
const transport = '/v1/onebot/instances/daily/transport';
function fields(mode: OneBotMode, listener: OneBotListener, fresh: boolean) {
  return [
    makeField({key:TRANSPORT, control:'select', value:mode}),
    makeField({key:LISTENER, control:'select', value:listener}),
    makeField({key:key('WS_CLIENT_TOKEN'), kind:'secret', label:'正向 WebSocket Token（可选）', configured:false}),
    ...onebotFields().map(field => {
      const name = field.key.slice('LING_ONEBOT_'.length);
      const labels: Record<string,string> = {
        WS_PORT:'Ling 监听端口', WS_HOST:'Ling 监听地址', WS_URL:'OneBot 服务端地址（ws:// 或 wss://）',
        WS_TOKEN:'反向 WebSocket Token（可选）', SELF_ID:'机器人 QQ 号（可选）', API_BASE:'OneBot HTTP API 地址',
        ACCESS_TOKEN:'HTTP API 访问令牌（可选）', SECRET:'HTTP 上报签名密钥（可选）', SOURCE_IPS:'来源 IP 白名单（可选）',
        INSTANCE_ID:'实例标识（账号绑定按它隔离）', MEDIA_HOSTS:'媒体下载域名白名单（留空使用内置默认）',
      };
      const label = labels[name] ?? field.label;
      if (name === 'INSTANCE_ID') return {...field, label, value:'onebot-daily'};
      if (fresh && (field.kind === 'secret' || ['WS_PORT','SELF_ID','API_BASE'].includes(name))) {
        return {...field, label, value:null, configured:false, set:false, preview:null};
      }
      return {...field, label};
    }),
  ];
}

it('独立端口已有草稿或尚未初始化时都不会退到共享端口', () => {
  const view = makeConnector({fields:fields('reverse_ws','dedicated',false)});
  const saved = savedOneBot(view)!;
  expect(view.fields).toHaveLength(24);
  for (const draft of [{},draftFromFields(view.fields)]) {
    const plan = oneBotPlan(view, saved, {draft, clearKeys:[]}, true);
    expect(plan.listener).toBe('dedicated');
    expect(plan.dirty).toBe(false);
    expect(plan.main.map(f => f.key)).toContain(key('WS_PORT'));
  }
});

let browser: Browser;
let server: ViteDevServer;
let origin: string;
let launchError = '';
beforeAll(async () => {
  server = await createServer({root:fileURLToPath(new URL('..',import.meta.url)), configFile:false,
    plugins:[react()], logLevel:'silent', server:{host:'127.0.0.1',port:0}});
  await server.listen();
  const address = server.httpServer?.address();
  if (!address || typeof address === 'string') throw new Error('没有监听地址');
  origin = 'http://127.0.0.1:' + address.port;
  try { browser = await chromium.launch(); }
  catch (err) { launchError = String(err); }
}, 60000);
afterEach(async () => { await Promise.all((browser?.contexts() ?? []).map(ctx => ctx.close())); });
afterAll(async () => { await browser?.close(); await server?.close(); });

async function open(options: { fresh?: boolean; mode?: OneBotMode; width?: number; participation?: string;
  dark?: boolean; identity?: () => unknown } = {}) {
  const context = await browser.newContext({viewport:{width:options.width ?? 1200,height:900}, permissions:['clipboard-read','clipboard-write']});
  const page = await context.newPage();
  if (options.dark) await page.addInitScript(() => localStorage.setItem('ling.theme', 'dark'));
  page.setDefaultTimeout(7000);
  const errors: string[] = [];
  page.on('pageerror', err => errors.push(err.message));
  const writes: {url:string; method:string; match?:string; payload:unknown}[] = [];
  const account = {scope:'onebot', instance_id:'daily', display_name:'日常 QQ', enabled:!options.fresh, deletable:true};
  let exists = !options.fresh;
  let generation = options.fresh ? 0 : 7;
  const config = fields(options.mode ?? 'legacy','shared',!!options.fresh);
  const value = (name:string) => config.find(f => f.key === name)?.value;
  const state: Partial<OneBotTransport> = {};
  let failure = '';
  let checkId = 'daily';
  let conflict = false;
  let failEnable = false;
  let participation = options.participation;
  await page.route('**/v1/**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const respond = (json:unknown,status = 200) => route.fulfill({json,status});
    const method = request.method();
    if (path === '/v1/onebot/private-identity') return respond(options.identity?.() ??
      {endpoints:[],accounts:[],subject:'小鹿',subject_id:'owner'});
    if (method !== 'GET') {
      const payload = request.postDataJSON();
      writes.push({url:path + url.search,method,match:request.headers()['if-match'],payload});
      if (path === root + '/onebot/instances' && method === 'POST') {
        exists = true;
        return respond({item:account});
      }
      if (path === transport + '/check') return respond({ok:!failure, reason:failure, transport_check_id:failure ? null : 'check-ok',
        instance_id:checkId, generation, expires_in:15, account_id:'100200300'});
      if (path === root + '/onebot' && method === 'PUT') {
        if (conflict) return respond({error:{code:'conflict',detail:'transport_check_required',message:'检查已过期，请重新检查。'}},409);
        const {set} = payload as ConnectorChangeRequest;
        for (const field of config) {
          const next = set[field.key];
          if (next === undefined) continue;
          field.configured = field.set = true;
          field.value = field.kind === 'secret' ? null : next;
        }
        return respond({state:'active',generation:++generation,scope:'onebot'},202);
      }
      if (path === root + '/onebot/instances/daily/enabled') {
        if (failEnable) return respond({error:{code:'conflict',message:'账号冲突'}},409);
        account.enabled = payload.enabled;
        return respond({item:account});
      }
      return respond({},404);
    }
    if (path === '/v1/auth/me') return respond({user:{id:'demo',username:'demo',role:'owner',subject_id:'owner',display_name:'主人',must_change_password:false},csrf_token:'test'});
    if (path === '/v1/persona') return respond({name:'灵',display_name:'灵'});
    if (path === '/v1/version') return respond({current:'0.0.1'});
    if (path === '/v1/sessions') return respond({sessions:[]});
    if (path === root) {
      const named = url.searchParams.get('instance_id') === 'daily';
      const view = makeConnector({fields:named ? config : fields('legacy','shared',true),
        generation:named ? generation : 10, configured:named && !!generation,enabled:named && account.enabled});
      return respond({...makeResponse({connectors:[view]}), instances:{onebot:named ? 'daily' : 'default'}});
    }
    if (path === root + '/onebot/instances') return respond({scope:'onebot',items:exists ? [account] : []});
    if (path === transport) return respond({
      instance_id:'daily', generation, mode:value(TRANSPORT), listener:value(LISTENER),
      phase:value(TRANSPORT) === 'legacy' ? 'ready' : 'listening', identity:'unverified',
      account_id:null, inbound:{last_private_at:null,last_group_at:null},actions:{read_probe:'unknown',last_confirmed_send_at:null},
      worker:'unconfirmed', reason:null, ...state,
    });
    if (path.endsWith('/recovery')) {
      if (participation && participation !== 'paused') return respond({
        mode:'ordinary',epoch:0,enabled:false,intake:null,participation:{mode:participation,last:null},
      });
      return respond({mode:'paused_bound',epoch:2,enabled:false,intake:{state:'paused'},
        participation:participation ? {mode:participation,last:null} : undefined});
    }
    if (path.endsWith('/desktop')) return respond({device:null});
    return respond({connectors:[]});
  });
  // 首次导航包含 Vite 按需编译，表单交互和状态更新仍用各自的时限。
  await page.goto(origin + '/settings/connectors', {timeout:30000});
  const button = (name:string) => page.getByRole('button',{name,exact:true});
  if (!options.fresh) await button('日常 QQ · 连接设置').click();
  return {page, button, mode:page.getByLabel('连接方式'), writes, state, errors,
    groupMode:(mode:string) => {participation = mode;},
    input:(name:string) => page.getByTestId('connector-input-' + key(name)),
    reject:(reason:string) => {failure = reason;}, expire:(value:boolean) => {conflict = value;},
    blockEnable:() => {failEnable = true;}, wrongCheck:(id:string) => {checkId = id;}, bump:() => { generation++; }};
}

it('同页连入和断线刷新群接收，手动检查照实显示暂停，不因核号授予参与权限', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,state,groupMode,writes,errors} = await open({mode:'reverse_ws',participation:'offline'});
  const summary = (label:string) => page.locator('.ch-link').getByText(label,{exact:true}).waitFor({timeout:9500});
  await summary('账号未接入');
  await page.getByText('等待 NapCat 连入',{exact:true}).waitFor();
  Object.assign(state, {phase:'ready', identity:'matched', account_id:'100200300', actions:{read_probe:'ok'}});
  groupMode('choice');
  // 等连接状态自行刷新，不能通过重新打开页面纠正旧摘要。
  await page.getByText('账号已核对，等待第一条新消息').waitFor({timeout:9500});
  await summary('授权范围内自主参与');
  groupMode('paused');
  await button('检查连接').click();
  await summary('已停收');
  expect(await page.getByText('账号已核对，等待第一条新消息').count()).toBe(1);
  groupMode('offline');
  Object.assign(state, {phase:'disconnected',identity:'unverified',account_id:null});
  await button('检查连接').click();
  await page.getByText('连接已断开',{exact:true}).waitFor();
  await summary('账号未接入');
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
},40000);

async function checkLayout(page:Page, scene:string) {
  for (const width of [320,390,736,1200]) {
    await page.setViewportSize({width,height:860});
    const excess = await page.locator('.ob-connection').evaluate(el =>
      Math.max(el.scrollWidth - el.clientWidth, document.documentElement.scrollWidth - window.innerWidth));
    expect(excess, 'width=' + width).toBeLessThanOrEqual(1);
    if (process.env.LING_WEB_SCREENSHOTS) {
      await page.setViewportSize({width,height:1800});
      await page.locator('.channels').screenshot({path:process.env.LING_WEB_SCREENSHOTS + '/' + scene + '-' + width + '.png'});
    }
  }
}

it('新建停用账号，先存后启；复制的路径不含令牌，核对登录后才保存账号', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,mode,writes,input,state,errors} = await open({fresh:true,width:390});
  await button('接入').click();
  await button('QQ · OneBot').click();
  await page.getByLabel('账号名称').fill('日常 QQ');
  await button('创建并配置').click();
  expect(await mode.inputValue()).toBe('reverse_ws');
  expect(await input('API_BASE').count()).toBe(0);
  expect(await input('WS_PORT').count()).toBe(0);
  await page.getByText('高级设置与可选凭据').click();
  await input('WS_TOKEN').fill('sample-token');
  await checkLayout(page, 'create');
  expect(await button('复制地址').count()).toBe(0);
  await button('保存并启用').click();
  await page.getByText('等待 NapCat 连入').waitFor();
  expect(writes).toEqual([
    {url:root+'/onebot/instances',method:'POST',payload:{display_name:'日常 QQ',enabled:false}},
    {url:root+'/onebot?instance_id=daily',method:'PUT',match:'0',payload:{set:{[TRANSPORT]:'reverse_ws',[LISTENER]:'shared',[key('WS_TOKEN')]:'sample-token'},clear:[]}},
    {url:root+'/onebot/instances/daily/enabled',method:'PUT',match:'1',payload:{enabled:true}},
  ]);
  await page.getByLabel('Ling 对外地址').fill('https://ling.example.org/proxy/');
  await button('复制地址').click();
  await button('已复制').waitFor();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('wss://ling.example.org/proxy/v1/onebot/instances/daily/ws');
  expect(await page.getByText('尚无发送回执').count()).toBe(1);
  await checkLayout(page, 'saved');
  Object.assign(state,{phase:'awaiting_owner',identity:'pending',account_id:'100200300',actions:{read_probe:'ok',last_confirmed_send_at:null}});
  await button('检查连接').click();
  await button('使用 QQ 100200300').click();
  expect(await input('SELF_ID').inputValue()).toBe('100200300');
  expect(writes).toHaveLength(3);
  await button('保存设置').click();
  await expect.poll(() => writes.at(-1)?.match).toBe('1');
  expect(writes.at(-1)?.payload).toEqual({set:{[ACCOUNT]:'100200300'},clear:[]});
  expect(errors).toEqual([]);
},30000);

it('旧端口迁移必须先预检；失败与过期都不切换，成功保留原地址，可恢复兼容模式', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,mode,writes,reject,expire,errors,wrongCheck} = await open({width:390});
  expect(await mode.inputValue()).toBe('legacy');
  await mode.selectOption('reverse_ws');
  const check = button('检查能否改为单连接');
  const confirm = button('确认切换为单连接');
  reject('请先启动后台服务。');
  await check.click();
  await page.getByText('请先启动后台服务。').waitFor();
  expect(await confirm.count()).toBe(0);
  expect(writes).toEqual([{url:transport+'/check',method:'POST',payload:{target_mode:'reverse_ws',listener:'dedicated',expected_generation:7}}]);
  reject('');
  wrongCheck('other');
  await check.click();
  await page.getByText('无法核对实例或配置版本，请刷新后再检查。').waitFor();
  expect(await confirm.count()).toBe(0);
  wrongCheck('daily');
  await check.click();
  await confirm.waitFor();
  await checkLayout(page, 'migrate');
  await mode.selectOption('http');
  await mode.selectOption('reverse_ws');
  expect(await confirm.count()).toBe(0);
  await check.click();
  expire(true);
  await confirm.click();
  await page.getByText('检查已过期，请重新检查。').waitFor();
  expect(await confirm.count()).toBe(0);
  expire(false);
  await check.click();
  await confirm.click();
  await page.getByText('NapCat 的 WebSocket 客户端地址').waitFor();
  expect(writes.at(-1)).toEqual({url:root+'/onebot?instance_id=daily',method:'PUT',match:'7',
    payload:{set:{[TRANSPORT]:'reverse_ws',[LISTENER]:'dedicated'},clear:[],transport_check_id:'check-ok'}});
  expect(await page.getByLabel('监听方式').inputValue()).toBe('dedicated');
  expect(await button('保存设置').isDisabled()).toBe(true);
  await page.getByLabel('Ling 对外地址').fill('http://192.0.2.10:6700');
  await page.getByText('ws://192.0.2.10:6700',{exact:true}).waitFor();
  await mode.selectOption('legacy');
  await button('确认恢复兼容模式').click();
  await expect.poll(() => writes.at(-1)?.match).toBe('8');
  expect(writes.at(-1)?.payload).toEqual({set:{[TRANSPORT]:'legacy'},clear:[]});
  expect(errors).toEqual([]);
},30000);

it('隐藏的地址和清除标记留在原草稿，正向连接只提交 WS 地址和专用令牌', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,mode,writes,input,errors} = await open({mode:'reverse_ws'});
  await mode.selectOption('http');
  await input('API_BASE').fill('http://192.0.2.8:3000');
  await page.getByText('高级设置与可选凭据').click();
  await page.getByTestId('connector-clear-' + key('ACCESS_TOKEN')).click();
  await mode.selectOption('forward_ws');
  expect(await input('API_BASE').count()).toBe(0);
  await mode.selectOption('http');
  expect(await input('API_BASE').inputValue()).toBe('http://192.0.2.8:3000');
  expect(await page.getByTestId('connector-cleared-' + key('ACCESS_TOKEN')).count()).toBe(1);
  await mode.selectOption('forward_ws');
  await input('WS_URL').fill('ws://192.0.2.9:3001');
  await page.getByText('高级设置与可选凭据').click();
  await input('WS_CLIENT_TOKEN').fill('sample-client');
  await button('确认切换').click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0]?.payload).toEqual({set:{[TRANSPORT]:'forward_ws',[key('WS_URL')]:'ws://192.0.2.9:3001',[key('WS_CLIENT_TOKEN')]:'sample-client'},clear:[]});
  expect(errors).toEqual([]);
},30000);

it('停用实例保存成功而启用失败时保留配置，不显示可用地址', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,mode,writes,blockEnable} = await open({fresh:true});
  blockEnable();
  await button('接入').click();
  await button('QQ · OneBot').click();
  await page.getByLabel('账号名称').fill('日常 QQ');
  await button('创建并配置').click();
  await button('保存并启用').click();
  await page.getByText(/配置已保存，未确认启用成功/).waitFor();
  expect(await mode.inputValue()).toBe('reverse_ws');
  expect(await button('复制地址').count()).toBe(0);
  expect(await page.getByLabel('Ling 对外地址').count()).toBe(0);
  expect(writes).toHaveLength(3);
},30000);

it('连接状态按实例与代际核对，区分账号、入站、回执、群暂停和后台', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,state,writes} = await open({mode:'reverse_ws'});
  const check = button('检查连接');
  await page.getByText('等待 NapCat 连入').waitFor();
  Object.assign(state,{phase:'blocked',identity:'mismatch',reason:'account_mismatch'});
  await check.click();
  await page.getByText('登录账号不符，已暂停收发').waitFor();
  expect(await page.getByText('尚无发送回执').count()).toBe(1);
  Object.assign(state,{phase:'ready',identity:'matched',reason:null,account_id:'100200300',
    actions:{read_probe:'ok',last_confirmed_send_at:'2026-12-15T08:30:00Z'},
    inbound:{last_private_at:'2026-12-15T08:22:00Z',last_group_at:null},worker:'disconnected'});
  await check.click();
  await page.getByText('账号已核对，已收到新消息').waitFor();
  expect(await page.getByText('已暂停',{exact:true}).count()).toBe(1);
  expect(await page.getByText('连接中断',{exact:true}).count()).toBe(1);
  expect(await page.getByText('尚无发送回执').count()).toBe(0);
  expect(await page.getByText('发送回执').locator('..').textContent()).toMatch(/:30:00/);
  for (const [instance_id,generation] of [['other',7],['daily',2]]) {
    Object.assign(state,{instance_id,generation,phase:'awaiting_owner',identity:'pending'});
    await check.click();
    await page.getByText('无法核对当前配置，请返回连接列表刷新。').waitFor();
    expect(await page.getByText('使用 QQ 100200300').count()).toBe(0);
    expect(await page.getByLabel('Ling 对外地址').count()).toBe(0);
  }
  expect(writes).toEqual([]);
},30000);

it('返回列表刷新后不能用新代际静默覆盖旧草稿', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,mode,writes,bump} = await open({mode:'reverse_ws'});
  await mode.selectOption('http');
  await button('返回连接列表').click();
  bump();
  const refreshed = page.waitForResponse(res => res.url().endsWith(root + '?instance_id=daily'));
  await button('刷新连接状态').click();
  await refreshed;
  await button('日常 QQ · 连接设置').click();
  await page.getByText(/此账号的配置已更新/).waitFor();
  expect(await button('确认切换').isDisabled()).toBe(true);
  await button('刷新后重试').click();
  await expect.poll(() => mode.inputValue()).toBe('reverse_ws');
  expect(writes).toEqual([]);
},30000);

it('HTTP 上报使用固定实例路径，按实际观察的上报数量更新，不显示常驻连接', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page,button,mode,input,state,writes} = await open({mode:'reverse_ws'});
  await mode.selectOption('http');
  await input('API_BASE').fill('http://192.0.2.10:3000');
  await button('确认切换').click();
  await page.getByText('暂无 HTTP 上报记录').waitFor();
  expect(writes[0]?.payload).toEqual({set:{[TRANSPORT]:'http',[key('API_BASE')]:'http://192.0.2.10:3000'},clear:[]});
  expect(await input('WS_TOKEN').count()).toBe(0);
  await page.getByLabel('Ling 对外地址').fill('https://ling.example.org');
  await page.getByText('https://ling.example.org/v1/onebot/instances/daily/events',{exact:true}).waitFor();
  state.http_received = 1;
  await button('检查连接').click();
  await page.getByText('已收到 HTTP 上报').waitFor();
  expect(await page.getByText('连接就绪').count()).toBe(0);
},30000);


it.each([[375,true],[1280,false],[375,false],[1280,true]] as const)(
  '本人验证、取消、恢复和定向接续（宽 %i 深色 %s）', async (width, dark) => {
    const claims = '/v1/onebot/instances/daily/private-claims';
    const home = {id:'old', channel:'onebot', receiver:'100200100', instance:'old', title:'上次'};
    const target = {id:'new', channel:'onebot', receiver:'100200300', instance:'daily', title:'今天'};
    const sender = '200300400';
    let current = '';
    let counter = 0;
    const account = {account:sender, namespace:'first', receiver:home.receiver, instance:'old', id:'a',
      proof:'proven', revoked:false, window:'old'};
    const body = () => ({id:'check-' + counter, instance_id:'daily', status:current, account:sender,
      receiver:target.receiver, expires_at:'2032-01-02T14:00:00Z', subject_id:'owner', existing:true});
    const identity = () => ({
      endpoints:[{id:'daily', name:'日常 QQ', namespace:'onebot-daily', receiver:target.receiver,
        pending:['waiting','received'].includes(current) ? body() : null}],
      subject:'小鹿', subject_id:'owner',
      accounts:[account, ...(current === 'confirmed' ?
        [{...account,id:'b',instance:'daily',receiver:target.receiver,namespace:'onebot-daily',window:null}] : [])],
    });
    const {page, button, errors} = await open({mode:'reverse_ws',width,dark,identity});
    const submitted: unknown[] = [];
    const cmd = 'Ling验证-' + 'z'.repeat(24);
    await page.route('**/v1/onebot/instances/daily/private-claims**', async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path === claims) {
        expect(request.postDataJSON()).toEqual({account:sender});
        current = 'waiting'; counter++;
        return route.fulfill({json:{...body(),command:cmd}});
      }
      expect(path.startsWith(claims + '/check-' + counter)).toBe(true);
      if (request.method() === 'DELETE') current = 'cancelled';
      else if (path.endsWith('/confirm')) { expect(current).toBe('received'); current = 'confirmed'; }
      else current = 'received';
      return route.fulfill({json:body()});
    });
    await page.route('**/v1/consents**', async route => {
      const req = route.request();
      if (new URL(req.url()).pathname === '/v1/consents') return route.fulfill({json:{
        known_scopes:['memory.cross_device'],consents:[{scope:'memory.cross_device',granted:true,revision:1}],
      }});
      if (req.method() === 'PUT') {
        submitted.push(req.postDataJSON());
        return route.fulfill({json:{enabled:true,revision:1}});
      }
      return route.fulfill({json:{targets:[home,target],active:true,grant:true,mode:'continuous',
        sources:[{...home,preview:'proof-v' + submitted.length, enabled:!!submitted.length, selected:[],
          experiences:4,batches:[{id:'sample-batch',originals:3,statements:1,exporter:'100200100',
            first_at:'2026-01-01', last_at:'2026-03-09'}]}],
      }});
    });
    const layout = async (name: string) => {
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
      const overflow = await page.locator('.qq-identity:visible,.qq-proof:visible').evaluateAll(
        els => els.some(el => el.scrollWidth > el.clientWidth + 1));
      expect(overflow, name).toBe(false);
      if (process.env.LING_WEB_SCREENSHOTS) await page.screenshot({
        path:process.env.LING_WEB_SCREENSHOTS + '/' + name + '-' + width + '-' + dark + '.png'});
    };
    await button('验证本人 QQ').click();
    await page.getByText(/普通私聊默认无需验证/).waitFor();
    expect(await page.getByRole('dialog').getByRole('textbox').inputValue()).toBe(sender);
    await button('生成验证指令').press('Enter');
    await page.getByText(cmd).waitFor();
    await layout('verify');
    await button('取消本次验证').click();
    await button('生成验证指令').click();
    await page.getByText(cmd).waitFor();
    await page.keyboard.press('Escape');
    await page.goto(origin + '/settings/account');
    await button('继续验证').click();
    expect(await page.getByText(cmd).count()).toBe(0);
    await button('已发送，检查收件').click();
    await button('确认关联').click();
    await page.getByText('已确认本人 QQ ' + sender).waitFor();
    await page.getByText(/新私聊将使用已验证的身份/).waitFor();
    expect(submitted).toEqual([]);
    await button('管理接续').click();
    await page.getByLabel('接续到哪里').selectOption('new');
    await page.getByRole('radio',{name:'接续到这里'}).check();
    await page.getByLabel(/含 1 条明确陈述/).check();
    await layout('continuity');
    await button('确认这个方向').click();
    await page.getByText(/已保存这个方向/).waitFor();
    expect(submitted).toEqual([{source:'old',target:'new',preview:'proof-v0',enabled:true,
      batches:['sample-batch'],until:null}]);
    expect(errors).toEqual([]);
  },40000,
);


it.each([[375,true],[1280,false],[375,false],[1280,true]] as const)(
  '原账号解绑后分开确认旧档的出处和使用窗口（宽 %i 深色 %s）', async (width, dark) => {
    const identity = () => ({
      endpoints:[],subject:'小鹿',subject_id:'owner',
      accounts:[{account:'200300400',namespace:'first',receiver:'100200100',instance:'old',id:'former',
        proof:'proven',revoked:true,window:'old',archive:true}],
    });
    const {page,button,errors} = await open({width,dark,identity});
    const selection = {batch:'batch-first',proof:'live',target:'new'};
    const result = {...selection,receiver:'100200300',exporter:'100200100',originals:184,statements:1,
      segments:329,pending:0,protected:0};
    let approved = false;
    await page.route('**/v1/onebot/private-identity/former/archive**',async route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.pathname.endsWith('/preview')) {
        expect(req.postDataJSON()).toEqual(selection);
        return route.fulfill({json:{...result,preview:'ok-one'}});
      }
      if (url.pathname.endsWith('/confirm')) {
        expect(req.postDataJSON()).toEqual({...selection,preview:'ok-one'});
        approved = true;
        return route.fulfill({json:result});
      }
      if (req.method() === 'DELETE') {
        approved = false;
        return route.fulfill({json:{revoked:true}});
      }
      return route.fulfill({json:{
        account:'200300400',proofs:[{id:'live',receiver:'100200300',instance:'daily'}],
        batches:[{id:'batch-first',originals:184,statements:1,first_at:'2026-01-01',last_at:'2026-03-09',
          persona:'everyday',exporter:'100200100'}],
        targets:[{id:'new',channel:'onebot',title:'今天',instance:'daily',receiver:'100200300',persona:'everyday'},
          {id:'wrong',channel:'onebot',title:'其他',receiver:'400500600',instance:'third',persona:'another'}],
        reviews:approved ? [{...result,id:'rev',valid:true,sharing:true}] : [],
      }});
    });
    await page.goto(origin + '/settings/account');
    await button('核对旧导入').press('Enter');
    await page.getByLabel('导入批次').selectOption(selection.batch);
    await page.getByLabel('新的本人证明').selectOption(selection.proof);
    const use = page.getByLabel('这批资料的用途');
    expect(await use.inputValue()).toBe('');
    expect(await use.locator('option').count()).toBe(2);
    await use.selectOption(selection.target);
    await button('预览复核范围').click();
    await page.getByText(/可重建 329 段经历/).waitFor();
    expect(approved).toBe(false);
    await use.selectOption('');
    expect(await button('确认复核并接续').count()).toBe(0);
    await use.selectOption(selection.target);
    await button('预览复核范围').click();
    const save = button('确认复核并接续');
    await save.focus();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
    if (process.env.LING_WEB_SCREENSHOTS) await page.screenshot({
      path:process.env.LING_WEB_SCREENSHOTS + '/archive-' + width + '-' + dark + '.png'});
    await save.press('Enter');
    await page.getByText(/已复核 184 条导入原件/).waitFor();
    expect(approved).toBe(true);
    await button('撤回复核').click();
    await page.getByText(/已撤回复核/).waitFor();
    expect(approved).toBe(false);
    expect(errors).toEqual([]);
  },40000,
);


it.each([[375,true],[1280,false],[375,false],[1280,true]] as const)(
  '核对换接保留原号和单群边界，冲突重查，区分候选与可补原件（宽 %i 深色 %s）', async (width, dark) => {
    const {page, button, errors} = await open({mode:'reverse_ws', width, dark});
    const base = '/v1/onebot/instances/daily/handover';
    const now = '2025-06-01T11:12:23Z';
    const identity = {group:'grp_1',number:'97888'};
    const from = {instance:'daily', receiver:'100200300',namespace:'onebot-daily'};
    const to = {instance:'new', receiver:'100200301',namespace:'second'};
    const activity = {connections:[{generation:7,opened_at:now,closed_at:now,reason:'event_queue_full',unprocessed:4}],
      first_received:now, last_received:now, last_occurred:now, last_send:now, lag_seconds:89, unread:3,
      read_through:10, pending:['op-1']};
    const common = {...activity, mode:'reverse_ws',generation:7, enabled_at:now, opened_at:now, ready:true,
      login:true, worker:'ready', queue:0, stale_inputs:2};
    let checks = 0;
    let prepared = false;
    let activated = false;
    let previewed = false;
    const writes:string[] = [];
    const transition = () => prepared ? {from,to,state:activated ? 'active' : 'preparing',began:now} : null;
    await page.route('**' + base + '**',async r => {
      const req = r.request();
      const path = new URL(req.url()).pathname;
      const answer = (json:unknown,status=200) => r.fulfill({json,status});
      if (path === base) return answer({instances:[{instance:'daily',name:'原',enabled:true},
        {instance:'new',name:'新账号',enabled:true}],groups:[{id:'grp_1',number:'97888',state:transition()?.state ?? null}]});
      if (path === base + '/grp_1/records') return answer({...identity,...from,activity,records:[],transition:transition()});
      const body = req.postDataJSON();
      if (path === base + '/grp_1/inspect' && body.target === 'new') {
        checks++;
        return answer({...identity, token:'proof' + checks, source:{...common,...from,private_verified:true},
          target:{...common,...to, ready:prepared,issue:prepared ? null : 'waiting', last_send:null, pending:[]},
          transition:transition(), policy:'listed_only'});
      }
      if (req.method() === 'PUT' && path === base + '/grp_1' && body.target === 'new') {
        writes.push(body.action + '-' + body.token);
        if (checks === 1) return answer({error:{code:'conflict',message:'群来源已变化，请重新核对'}},409);
        prepared = true;
        activated = body.action === 'activate';
        return answer({...identity, transition:transition(), at:now, boundaries:[{...common, ...from}]});
      }
      if (path.startsWith(base + '/grp_1/history/') && body.candidates === 18) {
        const info = {...identity, ...from, period:[body.start,body.end,body.candidates],cutoff:now,
          native:2, counts:{missing:2}, eligible:2,local:{stored:0,late:0,archived:0},coverage:'partial'};
        if (path.endsWith('/preview')) {
          previewed = true;
          return answer({...info,token:'gap-token',expires:now});
        }
        if (previewed && path.endsWith('/archive') && body.token === 'gap-token') {
          writes.push('archive');
          return answer({...info,state:'archived',added:1,skipped:1});
        }
      }
      return answer({error:{code:'invalid_request',message:'unexpected path'}},400);
    });
    const layout = async (key:string) => {
      const overflow = await page.locator('.handover,.handover *:visible').evaluateAll(els => els.filter(el =>
        el instanceof HTMLElement && el.clientWidth && el.scrollWidth > el.clientWidth + 1 &&
        !['INPUT','SELECT'].includes(el.nodeName)).map(el => el.className));
      expect(overflow).toEqual([]);
      if (process.env.LING_WEB_SCREENSHOTS) await page.screenshot({
        path:process.env.LING_WEB_SCREENSHOTS + '/' + key + '-' + width + '-' + dark + '.png'});
    };
    await button('核对换接').press('Enter');
    const sheet = page.getByRole('dialog');
    await button('检查两端').click();
    await sheet.getByText('等待本群首条入站').waitFor();
    await sheet.getByText(/尚无发件回执/).waitFor();
    await sheet.locator('summary').first().click();
    await sheet.getByText(/未处理帧 4/).first().waitFor();
    await sheet.locator('summary').first().click();
    await layout('handover');
    await button('开始并行准备').click();
    await button('确认开始并行准备').press('Enter');
    await sheet.getByRole('alert').waitFor();
    expect(await button('确认开始并行准备').count()).toBe(0);
    await button('检查两端').click();
    await button('开始并行准备').click();
    await button('确认开始并行准备').click();
    await sheet.getByText(/连接完成并收到/).waitFor();
    const selectedGroup = sheet.getByLabel('核对的群').locator('option:checked');
    expect(await selectedGroup.textContent()).toContain('原号工作，新号只留档');
    await page.keyboard.press('Escape');
    await button('核对换接').click();
    await sheet.locator('.handover__summary strong').filter({hasText:'原号工作，新号只留档'}).waitFor();
    await button('检查两端').click();
    await button('交给新号').click();
    await button('确认交给新号').click();
    await sheet.getByRole('status').filter({hasText:'已由新号接管'}).waitFor();
    expect(await selectedGroup.textContent()).toContain('已由新号接管');
    expect(await sheet.getByText(/原号工作，新号只留档/).count()).toBe(0);
    await sheet.getByRole('radio',{name:'参与换接'}).press('ArrowRight');
    await sheet.getByLabel('开始时间').fill('2025-06-01T13:10');
    await sheet.getByLabel('结束时间').fill('2025-06-01T13:11:33');
    await sheet.getByLabel(/日志候选数/).fill('18');
    await button('核对原件').click();
    await sheet.getByText(/日志候选 18 · 可核实原件 2/).waitFor();
    await layout('handover-gap');
    await sheet.getByLabel(/日志候选数/).fill('19');
    expect(await button('确认补档 2 条').count()).toBe(0);
    await sheet.getByLabel(/日志候选数/).fill('18');
    await button('核对原件').click();
    await button('确认补档 2 条').press('Enter');
    await sheet.getByText('已补入 1 条，跳过 1 条').waitFor();
    expect(writes).toEqual(['prepare-proof1','prepare-proof2','activate-proof3','archive']);
    expect(errors).toEqual([]);
  },40000,
);


it('解绑影响不可用或绑定变化时先重新核对，确认只提交最新版本',async () => {
  let revoked = false;
  const identity = () => ({endpoints:[],subject:'小鹿',subject_id:'owner',
    accounts:[{account:'200300400',namespace:'first',receiver:'100200100',instance:'old',id:'first',
      proof:'proven',revoked,window:'old',archive:false}]});
  const {page,button,errors} = await open({width:375,dark:true,identity});
  const writes: string[] = [];
  let read = 0;
  await page.route('**/v1/onebot/private-identity/first/impact',route => {
    if (++read === 1) return route.fulfill({status:503,json:{error:{code:'internal',message:'暂时无法核对'}}});
    return route.fulfill({json:{personal:184,groups:87,statements:1,segments:329,windows:1,
      directions:read,revision:'preview-' + read}});
  });
  await page.route('**/v1/accounts/first',route => {
    expect(route.request().method()).toBe('DELETE');
    writes.push(route.request().headers()['if-match'] ?? '');
    if (writes.length === 1) return route.fulfill({status:409,json:{
      error:{code:'conflict',message:'绑定已变化，请重新核对解绑影响'}}});
    revoked = true;
    return route.fulfill({json:{revoked:true}});
  });
  await page.goto(origin + '/settings/account');
  await button('查看解绑影响').press('Enter');
  await button('重新核对解绑影响').waitFor();
  expect(await button('确认解绑').count()).toBe(0);
  await button('重新核对解绑影响').click();
  await page.getByText(/2 条接续设置/).waitFor();
  await button('确认解绑').click();
  await button('重新核对解绑影响').waitFor();
  expect(await button('确认解绑').count()).toBe(0);
  expect(writes).toEqual(['"preview-2"']);
  await button('重新核对解绑影响').click();
  await page.getByText(/3 条接续设置/).waitFor();
  await button('确认解绑').click();
  await page.getByText(/200300400.*已解绑/).waitFor();
  expect(writes).toEqual(['"preview-2"','"preview-3"']);
  expect(errors).toEqual([]);
},30000);


it.each([[375,true],[1280,false],[375,false],[1280,true]] as const)(
  '统计无法读取时仍可单独撤销核对过的绑定，保留或冲突都不会自动解绑（宽 %i 深色 %s）',
  async (width,dark) => {
    let revoked = false;
    const identity = () => ({endpoints:[],subject:'小鹿',subject_id:'owner',
      accounts:[{account:'200300400',namespace:'first',receiver:'100200100',instance:'old',id:'first',
        binding_revision:'binding-one',proof:'proven',revoked,window:'old',archive:false}]});
    const {page,button,errors} = await open({width,dark,identity});
    const writes: string[] = [];
    await page.route('**/v1/onebot/private-identity/first/impact',route =>
      route.fulfill({status:503,json:{error:{code:'internal',message:'暂时无法统计'}}}));
    await page.route('**/v1/accounts/first',route => {
      expect(route.request().method()).toBe('DELETE');
      writes.push(route.request().headers()['if-match'] ?? '');
      if (!dark) return route.fulfill({status:409,json:{
        error:{code:'conflict',message:'绑定已变化，请刷新本人账号后重新核对'}}});
      revoked = true;
      return route.fulfill({json:{revoked:true}});
    });
    await page.goto(origin + '/settings/account');
    await button('查看解绑影响').press('Enter');
    await button('仍要解绑').waitFor({timeout:5000});
    await button('仍要解绑').press('Enter');
    await page.getByText(/无法统计受影响的旧档/).waitFor();
    await page.getByText(/普通私聊仍按出入许可处理/).waitFor();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await button('保留绑定').press('Enter');
    expect(writes).toEqual([]);
    await button('查看解绑影响').click();
    await button('仍要解绑').click();
    await button('确认停止使用这份证明').press('Enter');
    if (dark) await page.getByText(/200300400.*已解绑/).waitFor();
    else {
      await button('重新核对解绑影响').waitFor();
      expect(await button('仍要解绑').count()).toBe(0);
      expect(await button('确认停止使用这份证明').count()).toBe(0);
      expect(await page.getByText(/200300400.*已解绑/).count()).toBe(0);
    }
    expect(writes).toEqual(['"binding-one"']);
    expect(errors).toEqual([]);
  },30000,
);


it('进入连接设置后，新的键盘焦点能停在换接按钮', async ctx => {
  if (launchError) ctx.skip(launchError);
  const {page, button, errors} = await open({ mode: 'reverse_ws', width: 1280 });
  const choices: Choices = { instances: [{ instance: 'daily', name: '日常 QQ', enabled: true }], groups: [] };
  await page.route('**/v1/onebot/instances/daily/handover', route => route.fulfill({ json: choices }));
  await button('返回连接列表').click();
  await button('日常 QQ · 连接设置').waitFor();
  // 模拟键盘辅助工具在控件出现时立刻移入焦点。
  await page.evaluate(() => {
    const watcher = new MutationObserver(() => {
      const action = Array.from(document.querySelectorAll<HTMLButtonElement>('.channels button'))
        .find(el => el.textContent === '核对换接');
      if (action) {
        watcher.disconnect();
        action.focus();
      }
    });
    watcher.observe(document.body, { childList: true, subtree: true });
  });
  await button('日常 QQ · 连接设置').click();
  await button('核对换接').waitFor();
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => resolve())));
  expect(await button('核对换接').evaluate(el => el === document.activeElement)).toBe(true);
  await page.keyboard.press('Enter');
  const sheet = page.getByRole('dialog', {name: '核对换接'});
  await sheet.getByText('此接入还没有可以核对的群收件记录。').waitFor();
  expect(errors).toEqual([]);
}, 30000);
