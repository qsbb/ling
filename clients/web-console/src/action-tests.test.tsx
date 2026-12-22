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
      {items:[item,{id:'tts',name:'语音合成',group:item.group,intent:'雨停了，我们出去走走吧。'}]});
  }));
});
afterEach(()=>{cleanup();vi.unstubAllGlobals();post.mockReset();});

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
  const launch=screen.getByRole('button',{name:'测试'}) as HTMLButtonElement;
  fireEvent.click(launch); fireEvent.click(screen.getByText('取消'));
  expect(post).not.toHaveBeenCalled();
  pick('连接器账号','副账号');expect(launch.disabled).toBe(true);pick('目标会话','1');
  post.mockResolvedValue(Response.json({status:'unknown',summary:'回执未知'}));
  fireEvent.click(launch);fireEvent.click(screen.getByText('确认测试并允许发送'));
  expect(post.mock.calls[0]?.[0]).toMatchObject({feature:'contact',target:'1',confirmed:true});
  await screen.findByText('回执未知');expect(launch.textContent).toBe('测试');expect(launch.disabled).toBe(true);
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
  const launch=await screen.findByRole('button',{name:'测试'});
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
  const open = await screen.findByRole('button',{name:'浏览作品'});
  const text = '窗外下着雨。'.repeat(20)+'全文结尾';
  vi.stubGlobal('fetch',vi.fn(async (url:string)=>Response.json(
    url.endsWith('/works') ? [{title:'夜雨',text}] : {drafts:[]}
  )));
  fireEvent.click(open);
  fireEvent.click(await screen.findByRole('button',{name:/窗外下着雨/}));
  expect(within(screen.getByRole('dialog')).getByText(text)).toBeTruthy();
  expect(post).not.toHaveBeenCalled();
});
