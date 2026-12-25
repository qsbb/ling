// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { SystemWorkspace } from './components/SystemWorkspace';
import { searchPages } from './components/PageSearch';
import type { UserInfo } from './types';

const owner = {role:'owner'} as UserInfo;
const item = {id:'contact',name:'主动联系',group:'联系与表达',input:'目标会话',warning:'会发送',
  choices:['主账号','副账号'].map((account,i)=>({platform:'QQ',account,id:String(i),label:'同名私聊'}))};
const post = vi.fn();
beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function(){this.open=true;};
  HTMLDialogElement.prototype.close = function(){this.open=false;};
  vi.stubGlobal('fetch',vi.fn(async (url:string,opts:RequestInit) => {
    if(opts.method==='POST')return post(JSON.parse(String(opts.body)));
    if(url.includes('/results/'))return Response.json({status:'ok',summary:'平台已确认'});
    return Response.json(url.endsWith('failures') ? {contact:[{at:'2026-01-02',reason:'平台拒绝',source:'日常'}]} :
      {items:[item,{id:'vision',name:'图片理解',description:'使用内置图片。',group:'媒体理解'},{id:'tts',name:'语音合成',group:item.group,intent:'雨停了，我们出去走走吧。'}]});
  }));
});
afterEach(()=>{cleanup();sessionStorage.clear();vi.unstubAllGlobals();post.mockReset();});

it('只允许所有者进入测试页和搜索入口',()=>{
  for(const role of ['admin','user']){
    const view=render(<SystemWorkspace user={{role} as UserInfo} view="tests"/>);
    expect(screen.getByRole('alert').textContent).toContain('只有所有者');
    expect(searchPages(false,role==='admin','测试区')).toHaveLength(0);
    view.unmount();
  }
  expect(fetch).not.toHaveBeenCalled();
  expect(searchPages(true,false,'测试区')[0]?.path).toBe('/settings/maintenance?view=tests');
});

it('失败详情不启动测试，同名目标不能继承之前的账号授权',async()=>{
  render(<SystemWorkspace user={owner} view="tests"/>);
  const nav=within(await screen.findByRole('navigation',{name:'功能列表'}));
  fireEvent.click(await nav.findByRole('button',{name:/主动联系，最近 24 小时调用失败 1 次/}));
  expect(screen.getByText('平台拒绝')).toBeTruthy();
  fireEvent.click(screen.getByText('关闭'));
  fireEvent.click(nav.getByText('主动联系'));
  const pick=(label:string,value:string)=>fireEvent.change(screen.getByLabelText(label),{target:{value}});
  pick('平台','QQ');pick('连接器账号','主账号');pick('目标会话','0');
  const launch=screen.getByRole('button',{name:'核对后测试'}) as HTMLButtonElement;
  fireEvent.click(launch); fireEvent.click(screen.getByText('取消'));
  expect(post).not.toHaveBeenCalled();
  pick('连接器账号','副账号');expect(launch.disabled).toBe(true);pick('目标会话','1');
  post.mockResolvedValue(Response.json({status:'unknown',summary:'回执未知'}));
  fireEvent.click(launch);fireEvent.click(screen.getByText('确认测试并允许发送'));
  expect(post.mock.calls[0]?.[0]).toMatchObject({feature:'contact',target:'1',confirmed:true});
  await screen.findByText('回执未知');expect(launch.textContent).toBe('核对后测试');expect(launch.disabled).toBe(true);
  pick('连接器账号','主账号');pick('目标会话','0');
  expect(screen.queryByText('回执未知')).toBeNull();
  pick('连接器账号','副账号');pick('目标会话','1');
  fireEvent.click(screen.getByText('核对结果'));
  await screen.findByText('平台已确认');
  expect(launch.disabled).toBe(false);
  expect(post).toHaveBeenCalledTimes(1);
});

it('合成可反复试听，新测试失败时撤下旧音频',async()=>{
  render(<SystemWorkspace user={owner} view="tests"/>);
  const launch=await screen.findByRole('button',{name:'开始测试'});
  post.mockResolvedValueOnce(Response.json({status:'ok',audio:'data:audio/wav;base64,AAAA'}));
  fireEvent.click(launch);
  expect((await screen.findByLabelText('播放合成语音') as HTMLAudioElement).controls).toBe(true);
  post.mockResolvedValueOnce(Response.json({status:'failed',summary:'合成失败'}));
  fireEvent.click(launch);
  await screen.findByText('合成失败');
  expect(screen.queryByLabelText('播放合成语音')).toBeNull();
});

it('浏览作品能读到已保存全文，查看不会开启新的创作', async()=>{
  render(<SystemWorkspace user={owner} view="tests"/>);
  const open = await screen.findByText('浏览已有作品');
  const text = '窗外下着雨。'.repeat(20)+'全文结尾';
  vi.stubGlobal('fetch',vi.fn(async (url:string)=>Response.json(
    url.endsWith('/works') ? [{title:'夜雨',text}] : {drafts:[]}
  )));
  fireEvent.click(open);
  fireEvent.click(await screen.findByRole('button',{name:/窗外下着雨/}));
  expect(within(screen.getByRole('dialog')).getByText(text)).toBeTruthy();
  expect(post).not.toHaveBeenCalled();
});

it('内置媒体无需选择私人材料，刷新不重发，再点测试提交新请求', async()=>{
  render(<SystemWorkspace user={owner} view="tests"/>);
  const nav=within(await screen.findByRole('navigation',{name:'功能列表'}));
  fireEvent.click(nav.getByText('图片理解'));
  expect(screen.queryByLabelText('媒体材料')).toBeNull();
  post.mockResolvedValueOnce(Response.json({status:'ok',summary:'通过',output:[{label:'描述',text:'模型答案'}]}));
  fireEvent.click(screen.getByRole('button',{name:'开始测试'}));
  await screen.findByText('1 · 通过');
  expect(screen.queryByText('模型答案')).toBeNull();
  expect(post.mock.calls[0]![0]).not.toHaveProperty('target');
  fireEvent.click(screen.getByRole('button',{name:'刷新'}));
  await screen.findByText('1 · 通过');
  expect(post).toHaveBeenCalledTimes(1);
  post.mockResolvedValueOnce(Response.json({status:'failed',summary:'图片理解被限流'}));
  fireEvent.click(screen.getByRole('button',{name:'开始测试'}));
  await screen.findByText('0 · 未通过');
  expect(screen.getByText('图片理解被限流')).toBeTruthy();
  expect(post.mock.calls[0]![0].request_id).not.toBe(post.mock.calls[1]![0].request_id);
});

it.each(['blocked','unknown'])('整页刷新按所有者和会话回查 %s，不恢复正文或重复发起',async status=>{
  const summary=status==='unknown'?'还有一段待核对':'QQ 连接已断开';
  const get=vi.mocked(fetch);
  const initial=get.getMockImplementation()!;
  get.mockImplementation(async(url,opts)=>String(url).includes('/results/') ?
    Response.json({status,summary}) : initial(url,opts));
  async function open(id:string,account='副账号'){
    const view=render(<SystemWorkspace user={{...owner,id}} view="tests"/>);
    const nav=within(await screen.findByRole('navigation',{name:'功能列表'}));
    fireEvent.click(nav.getByText('主动联系'));
    const pick=(label:string,value:string)=>fireEvent.change(screen.getByLabelText(label),{target:{value}});
    pick('平台','QQ');pick('连接器账号',account);pick('目标会话',account==='副账号'?'1':'0');
    return view;
  }
  const first=await open('a');
  post.mockResolvedValue(Response.json({status,summary,output:[{label:'模型',text:'未公开的内容'}]}));
  fireEvent.click(screen.getByRole('button',{name:'核对后测试'}));
  fireEvent.click(screen.getByText('确认测试并允许发送'));
  await screen.findByText('未公开的内容');
  const requestId=post.mock.calls[0]![0].request_id;
  expect(Object.values(sessionStorage)).toEqual([requestId]);
  first.unmount();
  (await open('b')).unmount();
  (await open('a','主账号')).unmount();
  const lookups=()=>get.mock.calls.filter(([url])=>String(url).includes('/results/'));
  expect(lookups()).toHaveLength(0);
  await open('a');
  await screen.findByText(summary);
  expect(lookups().map(([url])=>url)).toEqual(['/v1/action-tests/results/'+requestId]);
  expect(screen.queryByText('未公开的内容')).toBeNull();
  expect((screen.getByRole('button',{name:'核对后测试'}) as HTMLButtonElement).disabled).toBe(status==='unknown');
  expect(!!screen.queryByText('核对结果')).toBe(status==='unknown');
  expect(post).toHaveBeenCalledTimes(1);
});
