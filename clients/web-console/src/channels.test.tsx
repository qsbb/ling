// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ConnectorsPage } from './components/ConnectorsPage';
import { makeField, makeResponse, onebotFields } from './connectors.fixtures.test-helpers';
import { ONEBOT_FEATURE_KEYS } from './connectors/model';
import type { ChannelArea } from './components/ChannelWorkspace';

const recovery = '/v1/onebot/instances/default/recovery';
const base = '/v1/settings/connectors';
const input = (key: string) => 'connector-input-LING_ONEBOT_' + key;
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function mount(area: ChannelArea = 'connections', old = false, mismatch = false, restricted?: 'onebot' | 'qqbot' | 'proactive', wantsLive?: boolean) {
  window.history.replaceState(null,'','/extensions');
  const records: Array<{ url: string; payload: unknown }> = [];
  let stage = 'paused';
  let revision = 2;
  let ambiguous = false;
  let failRead = false;
  let changeState = '';
  const reply = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
  const get = vi.fn(async (url: string, init: RequestInit) => {
    if (init.method === 'PUT') {
      records.push({url, payload:JSON.parse(String(init.body))});
      if (url === recovery + '/intake') {
        revision++; stage = 'syncing';
        if (ambiguous) throw new TypeError('response lost');
        return reply({epoch: 9, revision, requested: true});
      }
      if (changeState) return reply({state:changeState,scope:'onebot'},202);
      return reply({error:{code:'conflict',message:'版本已变化'}},409);
    }
    if (url === base || url.startsWith(base+'?')) {
      const body = makeResponse();
      body.instances = {onebot:url === base || mismatch ? 'default' : 'other',qqbot:'default'};
      body.connectors[0]!.fields = onebotFields();
      if ((restricted === 'onebot' || restricted === 'proactive') && url === base+'?instance_id=other') {
        const key = restricted === 'onebot' ? 'LING_ONEBOT_SUPPORTS_GROUP' : 'LING_ONEBOT_PROACTIVE';
        const support = body.connectors[0]!.fields.find(f=>f.key===key)!;
        support.value = false;
        support.source = 'db';
      }
      if (restricted === 'qqbot') {
        const fields = body.connectors.find(c => c.id === 'qqbot')!.fields;
        const support = fields.find(f => f.key === 'LING_QQBOT_SUPPORTS_GROUP')!;
        support.value = false;
        support.source = 'db';
        fields.push(makeField({key: 'LING_QQBOT_ACCEPT_FULL_GROUP', scope: 'qqbot', kind: 'switch', value: false}));
      }
      return reply(body);
    }
    if (url.endsWith('/instances')) {
      const scope = url.endsWith('onebot/instances') ? 'onebot' : 'qqbot';
      return reply({scope, items:scope === 'qqbot'
        ? (restricted === 'qqbot' ? [{scope, instance_id:'default', enabled:true, display_name:'官方号', deletable:false}] : [])
        : ['default','other'].map(instance_id => ({
        instance_id, scope, enabled:true, display_name:instance_id === 'default' ? '主号' : '小号', deletable:instance_id !== 'default',
      }))});
    }
    if (url === recovery && failRead && revision > 2) return reply({ error:{code:'unavailable'} },503);
    if (url === recovery) return reply({epoch:9, enabled:!['paused','syncing'].includes(stage), mode:['paused','syncing'].includes(stage)?'paused_bound':'receive_only',
      intake:old ? undefined : { revision, state: stage, can_change:stage!=='syncing', api_applied:true,
        worker_applied:stage!=='syncing', requested:stage!=='paused', live:false, wants_live:wantsLive, group_reply_enabled:false, issue:null, managed:true,
        verified:stage==='archived', received_at:stage==='archived'?'2026-12-14T03:24:54Z':null }});
    if (url.endsWith('/recovery')) return reply({mode:'ordinary',epoch:0,enabled:false});
    if (url.endsWith('/desktop')) return reply({device:null});
    return reply({connectors:[]});
  });
  vi.stubGlobal('fetch',get);
  render(<ConnectorsPage area={area} onBack={() => undefined} embedded/>);
  return {records, get, replyWith:(value:string) => {changeState=value;}, blockReads:(block:boolean) => {failRead=block;}, setStage:(next:string) => {stage=next;}, loseResponse:() => {ambiguous = true;}};
}

it('一行一个账号，暂停只显示在主号。编辑连接时不出现其他分区的开关', async () => {
  mount();
  const repair = await screen.findByText('检查并恢复');
  expect(repair.closest('article')?.textContent).toContain('主号');
  expect(screen.getByText('小号').closest('article')?.textContent).not.toContain('暂停');
  expect(screen.queryByTestId(input('API_BASE'))).toBeNull();
  fireEvent.click(screen.getByText('主号'));
  expect(await screen.findByTestId(input('API_BASE'))).toBeTruthy();
  expect(screen.queryByTestId(input('SUPPORTS_GROUP'))).toBeNull();
  expect(screen.queryByTestId(input('PROACTIVE'))).toBeNull();
  expect(screen.queryByText('恢复群聊支持')).toBeNull();
  for (const key of ONEBOT_FEATURE_KEYS) expect(screen.queryByTestId('connector-input-'+key)).toBeNull();
  expect(screen.queryByText('删除连接')).toBeNull();
});

it('旧配置明确关闭时，修改连接地址仍保留该限制', async () => {
  const env = mount('connections', false, false, 'onebot');
  fireEvent.click(await screen.findByText('小号'));
  await screen.findByTestId(input('API_BASE'));
  expect(screen.queryByText('恢复群聊支持')).toBeNull();
  expect(screen.queryByTestId(input('SUPPORTS_GROUP'))).toBeNull();
  fireEvent.change(screen.getByTestId(input('API_BASE')), {target:{value:'http://192.0.2.6:3000'}});
  fireEvent.click(screen.getByText('保存设置'));
  await screen.findByText(/别处已经改过了/);
  expect(env.records).toEqual([{url:base+'/onebot?instance_id=other',payload:{set:{LING_ONEBOT_API_BASE:'http://192.0.2.6:3000'},clear:[]}}]);
});

it('显式关闭的账号只能在访问权限里主动恢复，不替其他账号设置或解除暂停', async () => {
  const env = mount('access', false, false, 'onebot');
  const chooser = await screen.findByLabelText('选择连接') as HTMLSelectElement;
  expect(screen.queryByText('恢复群聊支持')).toBeNull();
  fireEvent.change(chooser, {target:{value:chooser.options[1]!.value}});
  const restore = await screen.findByText('恢复群聊支持');
  fireEvent.click(restore);
  expect(screen.getByText(/保存后恢复群聊支持/)).toBeTruthy();
  expect(env.records).toHaveLength(0);
  fireEvent.click(screen.getByText('保存账号权限'));
  await waitFor(() => expect(env.records).toHaveLength(1));
  expect(env.records[0]).toEqual({url:base+'/onebot?instance_id=other',payload:{set:{LING_ONEBOT_SUPPORTS_GROUP:true},clear:[]}});
});

it('仅在曾限制主动联系的账号上提供恢复入口，保存不改变群聊权限', async () => {
  const env = mount('access', false, false, 'proactive');
  const chooser = await screen.findByLabelText('选择连接') as HTMLSelectElement;
  expect(screen.queryByText('恢复主动联系能力')).toBeNull();
  fireEvent.change(chooser, {target:{value:chooser.options[1]!.value}});
  fireEvent.click(await screen.findByText('恢复主动联系能力'));
  expect(screen.queryByText('恢复群聊支持')).toBeNull();
  fireEvent.click(screen.getByText('保存账号权限'));
  await waitFor(() => expect(env.records).toHaveLength(1));
  expect(env.records[0]).toEqual({url:base+'/onebot?instance_id=other',payload:{set:{LING_ONEBOT_PROACTIVE:true},clear:[]}});
});

it('恢复 QQ 官方账号群聊时不修改全量群消息订阅', async () => {
  const env = mount('access', false, false, 'qqbot');
  const chooser = await screen.findByLabelText('选择连接');
  fireEvent.change(chooser, {target: {value: 'qqbot::default'}});
  const choices = await screen.findByTestId('connector-input-LING_QQBOT_ACCEPT_FULL_GROUP');
  const subscription = within(choices).getByRole('radio', { name: '开启' }) as HTMLInputElement;
  expect(subscription.checked).toBe(false);
  fireEvent.click(screen.getByText('恢复群聊支持'));
  expect(subscription.checked).toBe(false);
  expect(env.records).toHaveLength(0);
  fireEvent.click(screen.getByText('保存账号权限'));
  await waitFor(() => expect(env.records).toHaveLength(1));
  expect(env.records).toEqual([{
    url: base + '/qqbot?instance_id=default', payload: {set: {LING_QQBOT_SUPPORTS_GROUP: true}, clear: []},
  }]);
});

it('写入回包丢失后按账号回读，不重提、不把单端确认或等待消息当成功', async () => {
  const pending = mount(); pending.loseResponse();
  fireEvent.click(await screen.findByText('检查并恢复'));
  fireEvent.click(await screen.findByText('恢复接收'));
  await screen.findByText('等待接收服务同步');
  expect(pending.records).toEqual([{url:recovery+'/intake',payload:{expected_epoch:9,expected_revision:2,action:'resume'}}]);
  for (const [stage, title] of [['reconnect','等待账号重新连接'],['waiting','等待第一条新群消息'],['archived','已收到群消息 · 仅归档']] as const) {
    pending.setStage(stage); fireEvent.click(screen.getByLabelText('重新检查'));
    expect(await screen.findByText(title)).toBeTruthy();
    expect(Boolean(screen.queryByText('允许参与群聊'))).toBe(stage==='archived');
    expect(Boolean(screen.queryByText('查看群聊设置'))).toBe(stage==='archived');
  }
  expect(pending.records).toHaveLength(1);
});

it('旧服务只给出部署步骤和状态检查，不构造写入', async () => {
  const result = mount('connections',true);
  fireEvent.click(await screen.findByText('检查并恢复'));
  await screen.findByText('LING_ONEBOT_RECOVERY_INSTANCES');
  expect(screen.queryByText('恢复接收')).toBeNull();
  expect(result.records).toEqual([]);
});

it.each([
  ['tools', ['FORWARD_PARSE_ENABLED','FORWARD_MAX_NODES','EMOJI_LIKE_ENABLED']],
  ['access', ['POKE_BYSTANDER_ENABLED']],
  ['stickers', ['STICKER_COLLECT_MODE','STICKER_DAILY_QUOTA','STICKER_MIN_SEEN','STICKER_GROUP_WHITELIST']],
] as const)('%s 只开放本分区字段，保留连接级作用域', async (area, keys) => {
  mount(area);
  await screen.findByTestId(input(keys[0]));
  for (const key of ONEBOT_FEATURE_KEYS) {
    expect(!!screen.queryByTestId('connector-input-'+key)).toBe(keys.some(k => 'LING_ONEBOT_'+k === key));
  }
  expect(!!screen.queryByTestId('connector-input-LING_ACCESS_MODE')).toBe(area==='access');
  expect(screen.queryByTestId(input('API_BASE'))).toBeNull();
  if (area==='stickers') {
    const modes = [...(screen.getByTestId(input('STICKER_COLLECT_MODE')) as HTMLSelectElement).options];
    expect(modes.map(o=>o.value).filter(Boolean).length).toBeGreaterThanOrEqual(3);
  }
});

it('消息工具的选择先预览依赖，支持撤销，保存只带当前账号修改的字段', async () => {
  const { records } = mount('tools');
  const choices = await screen.findByRole('radiogroup', { name: '合并转发解析' });
  const disabled = within(choices).getByRole('radio', { name: '关闭' });
  fireEvent.click(disabled);
  const count = screen.getByTestId(input('FORWARD_MAX_NODES'));
  const note = document.getElementById(count.getAttribute('aria-describedby')!);
  expect(note?.textContent).toContain('暂不生效');
  expect((count as HTMLInputElement).disabled).toBe(false);
  fireEvent.click(screen.getByText('撤销修改'));
  expect(within(choices).getByRole('radio', { name: '开启', checked: true })).toBeTruthy();
  expect(records).toHaveLength(0);
  fireEvent.click(disabled);
  fireEvent.click(screen.getByText('保存设置'));
  await waitFor(() => expect(records).toHaveLength(1));
  expect(records[0]).toEqual({url: base+'/onebot?instance_id=default', payload: { set: { LING_ONEBOT_FORWARD_PARSE_ENABLED: false }, clear: [] }});
});

it('非默认账号保存失败仍保留输入，明确带上实例且只提交单项', async () => {
  const {records} = mount('tools');
  await screen.findByLabelText('选择连接');
  expect(screen.queryByTestId(input('PROACTIVE'))).toBeNull();
  const chooser = await screen.findByLabelText('选择连接') as HTMLSelectElement;
  fireEvent.change(chooser,{target:{value:chooser.options[1]!.value}});
  const field = await screen.findByTestId(input('FORWARD_MAX_NODES')) as HTMLInputElement;
  fireEvent.change(field,{target:{value:'29'}});
  fireEvent.click(screen.getByText('保存设置'));
  await waitFor(() => expect(records).toHaveLength(1));
  expect(records[0]).toEqual({url:base+'/onebot?instance_id=other', payload:{set:{LING_ONEBOT_FORWARD_MAX_NODES:'29'},clear:[]}});
  expect(field.value).toBe('29');
});

it('服务回退默认账号时，不展示小号字段也不能写入', async () => {
  const result = mount('connections',false,true);
  fireEvent.click(await screen.findByText('小号'));
  await screen.findByText('无法核对账号配置，重新读取');
  expect(screen.queryByText('保存设置')).toBeNull();
  expect(result.records).toHaveLength(0);
});

it('账号详情和列表按同一份进度显示，后台未同步时不写成已暂停', async () => {
  const env = mount();
  env.setStage('syncing');
  await screen.findByText('等待接收服务同步');
  fireEvent.click(screen.getByText('主号'));
  await screen.findByText('群消息接收');
  expect(screen.getByText('等待接收服务同步')).toBeTruthy();
  expect(screen.queryByText('已暂停')).toBeNull();
});

it('已绑定的旧服务即使开启接收也只能诊断，不能重新绑定', async () => {
  const env = mount('connections', true);
  env.setStage('received');
  fireEvent.click(await screen.findByText('主号'));
  fireEvent.click(await screen.findByText('群消息接收'));
  expect(await screen.findByText('当前服务未提供网页接收设置。')).toBeTruthy();
  expect(screen.queryByRole('button',{name:'核对接收账号'})).toBeNull();
  expect(env.records).toHaveLength(0);
});

it('暂停已提交但回读失败时清除旧成功状态，直到手动核实才能继续', async () => {
  const env = mount();
  env.setStage('received');
  fireEvent.click(await screen.findByText('主号'));
  fireEvent.click(await screen.findByText('群消息接收'));
  await screen.findByText('已收到新群消息');
  env.blockReads(true);
  fireEvent.click(screen.getByText('暂停接收'));
  fireEvent.click(screen.getByText('确认暂停接收'));
  await screen.findByRole('alert');
  expect(screen.queryByText('已收到新群消息')).toBeNull();
  expect(screen.queryByText('暂停接收')).toBeNull();
  expect(screen.getByText(/提交结果未确认/)).toBeTruthy();
  env.blockReads(false);
  env.setStage('paused');
  fireEvent.click(screen.getByLabelText('重新检查'));
  expect(await screen.findByText('恢复接收')).toBeTruthy();
  expect(env.records).toHaveLength(1);
});

it.each([
  ['rolled_back', /这次保存没有生效/],
  ['degraded', /没能完全生效/],
  ['activating', /正在切换/],
] as const)('小号提交后状态为 %s 时，刷新不丢两个账号各自的输入', async (result, expected) => {
  const env = mount('tools');
  env.replyWith(result);
  const chooser = await screen.findByLabelText('选择连接') as HTMLSelectElement;
  const choose = (i: number) => fireEvent.change(chooser, {target:{value:chooser.options[i]!.value}});
  const field = () => screen.getByTestId(input('FORWARD_MAX_NODES')) as HTMLInputElement;
  fireEvent.change(field(), {target:{value:'27'}});
  choose(1);
  await screen.findByTestId(input('FORWARD_MAX_NODES'));
  fireEvent.change(field(), {target:{value:'29'}});
  fireEvent.click(screen.getByText('保存设置'));
  await screen.findByText(expected);
  await waitFor(() => expect(env.get.mock.calls.filter(([url]) => url === base+'?instance_id=other').length).toBeGreaterThan(1));
  expect(field().value).toBe('29');
  choose(0);
  expect(field().value).toBe('27');
  expect(screen.queryByText(expected)).toBeNull();
  choose(1);
  expect(field().value).toBe('29');
  expect(env.records).toHaveLength(1);
});

it.each([true, false])('恢复前按账号显示核验后的参与意愿 %s', async wantsLive => {
  mount('connections', false, false, undefined, wantsLive);
  fireEvent.click(await screen.findByText('检查并恢复'));
  await screen.findByText('恢复后会发生什么');
  expect(screen.queryByText(/核验通过后按群访问和发言规则自主参与/)!==null).toBe(wantsLive);
  expect(screen.queryByText(/仅归档，不启用模型读取和发言/)!==null).toBe(!wantsLive);
});

it('保留四个预设并列出通用接入器，新增连接默认停用且无需附加凭据', async()=>{
  mount();
  fireEvent.click(await screen.findByRole('button',{name:'接入'}));
  for (const name of ['QQ · OneBot','QQ 官方机器人','直播间','电脑配对','通用接入器']) {
    expect(screen.getByRole('button',{name})).toBeTruthy();
  }
  fireEvent.click(screen.getByRole('button',{name:'通用接入器'}));
  const connection = screen.getByRole('radiogroup', { name: '连接状态' });
  expect(within(connection).getByRole('radio', { name: '停用', checked: true })).toBeTruthy();
  expect((screen.getByLabelText('令牌（可选）') as HTMLInputElement).value).toBe('');
  expect((screen.getByLabelText(/来源 IP/) as HTMLInputElement).value).toBe('');
  fireEvent.change(screen.getByLabelText('连接方式'),{target:{value:'forward_ws'}});
  expect(screen.getByLabelText('服务地址')).toBeTruthy();
  expect(screen.queryByLabelText(/来源 IP/)).toBeNull();
});

it('离线时允许单独撤销，保留来源和授权版本', async()=>{
  const {get}=mount();
  const path='/v1/universal/instances';
  const mockData={
    instances:[{id:'ep',name:'形象屏',enabled:true,online:false,ready:false,transport:'poll',device:'face',version:1,
      snapshot:'current',catalog:{revision:'r1',resource:'desk',items:{motion:{id:'motion',kind:'action',modes:['exact','intent']}}}}],
    sources:[{id:'w',name:'桌面',channel:'web'}],calls:[],
    rules:[{id:'r',source:'w',endpoint:'ep',capability:'motion',mode:'intent',policy:'allow',version:2,available:false}],
  };
  const original=get.getMockImplementation()!;
  get.mockImplementation((url,init)=>url===path||url.startsWith(path+'/')?
    Promise.resolve(new Response(JSON.stringify(mockData))):original(url,init));
  fireEvent.click(await screen.findByText('形象屏'));
  fireEvent.change(screen.getByLabelText('motion 权限'),{target:{value:'off'}});
  fireEvent.click(screen.getByRole('button',{name:'撤销'}));
  await waitFor(()=>expect(get.mock.calls.some(([url,init])=>url===path+'/ep/grant'&&init.method==='PUT'&&
    JSON.stringify(JSON.parse(String(init.body)))===JSON.stringify({capability:'motion',mode:'intent',policy:'off',source:'w',version:2,revision:'r1',snapshot:'current'}))).toBeTruthy());
});

async function openDisplay(grantedSource?: string) {
  const {get} = mount();
  const path = '/v1/universal/instances';
  const data = {
    instances: [{id:'ep', name:'形象屏', enabled:true, online:true, ready:true, transport:'poll', device:'face',
      version:1, snapshot:'current', catalog:{revision:'r1', resource:'desk',
        items:{screen:{id:'screen', kind:'display', modes:['exact']}}}}],
    sources: [{id:'a', name:'会话一', channel:'web'}, {id:'b', name:'会话二', channel:'web'}],
    calls: [],
    rules: grantedSource ? [{id:'r', source:grantedSource, endpoint:'ep', capability:'screen', mode:'exact',
      policy:'allow_activity', version:2, available:true}] : [],
  };
  const grants: unknown[] = [];
  const original = get.getMockImplementation()!;
  get.mockImplementation(async (url, init) => {
    if (url === path + '/ep/grant' && init.method === 'PUT') grants.push(JSON.parse(String(init.body)));
    if (url === path || url.startsWith(path + '/')) return new Response(JSON.stringify(data));
    return original(url, init);
  });
  fireEvent.click(await screen.findByText('形象屏'));
  const source = screen.getByLabelText('来源会话或场次') as HTMLSelectElement;
  const mode = () => screen.getByLabelText('screen 表达方式') as HTMLSelectElement;
  const policy = () => screen.getByLabelText('screen 权限') as HTMLSelectElement;
  return {data, grants, source, mode, policy};
}

it('从后台活动切到同步正文，按显示的关闭状态撤销已有授权', async () => {
  const {mode, policy, grants} = await openDisplay('a');
  expect(policy().value).toBe('allow_activity');
  fireEvent.change(mode(), {target:{value:'mirror'}});
  expect(policy().value).toBe('off');
  expect(grants).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', {name:'撤销'}));
  await waitFor(() => expect(grants).toEqual([
    expect.objectContaining({mode:'mirror', policy:'off', source:'a', version:2}),
  ]));
});

it('切回独立指定不会恢复不兼容的草稿，主动选择的每次确认可用于同步正文', async () => {
  const {mode, policy, grants} = await openDisplay();
  fireEvent.change(policy(), {target:{value:'allow_activity'}});
  fireEvent.change(mode(), {target:{value:'mirror'}});
  expect((screen.getByRole('button', {name:'撤销'}) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(mode(), {target:{value:'exact'}});
  expect(policy().value).toBe('off');
  fireEvent.change(policy(), {target:{value:'confirm'}});
  fireEvent.change(mode(), {target:{value:'mirror'}});
  expect(policy().value).toBe('confirm');
  fireEvent.click(screen.getByRole('button', {name:'保存'}));
  await waitFor(() => expect(grants).toEqual([
    expect.objectContaining({mode:'mirror', policy:'confirm', source:'a', version:0}),
  ]));
});

it('来源列表刷新重排后保留首次选中的会话和正在编辑的权限', async () => {
  const {data, grants, source, policy} = await openDisplay('a');
  expect(source.value).toBe('a');
  fireEvent.change(policy(), {target:{value:'confirm'}});
  data.sources.reverse();
  fireEvent.click(screen.getByRole('button', {name:'重新发现'}));
  await waitFor(() => expect(source.options[0]?.value).toBe('b'));
  expect(source.value).toBe('a');
  expect(policy().value).toBe('confirm');
  fireEvent.click(screen.getByRole('button', {name:'保存'}));
  await waitFor(() => expect(grants).toEqual([
    expect.objectContaining({source:'a', policy:'confirm', version:2}),
  ]));
});

it('当前来源消失时暂停授权，旧授权可单独撤销，重选后只提交给新来源', async () => {
  const {data, grants, source, policy} = await openDisplay('b');
  fireEvent.change(source, {target:{value:'b'}});
  expect(policy().value).toBe('allow_activity');
  data.sources.pop();
  fireEvent.click(screen.getByRole('button', {name:'重新发现'}));
  await waitFor(() => expect(source.querySelector('option[value="b"]')).toBeNull());
  expect(source.value).toBe('');
  fireEvent.change(policy(), {target:{value:'allow'}});
  const save = screen.getByRole('button', {name:'保存'}) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  fireEvent.click(save);
  expect(grants).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', {name:'撤销'}));
  await waitFor(() => expect(source.matches(':disabled')).toBe(false));
  expect(grants).toEqual([expect.objectContaining({source:'b', policy:'off', version:2})]);
  fireEvent.change(source, {target:{value:'a'}});
  expect(policy().value).toBe('off');
  fireEvent.change(policy(), {target:{value:'allow'}});
  fireEvent.click(screen.getByRole('button', {name:'保存'}));
  await waitFor(() => expect(grants[1]).toMatchObject({source:'a', policy:'allow', version:0}));
});
