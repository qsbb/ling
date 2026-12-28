import { ChoiceRow } from './EditorControls';
import { useCallback, useEffect, useRef, useState } from 'react';
import { callApi, type Grant } from '../calls/api';
import { request } from '../api';
import { explainError } from '../errors';

const root = '/v1/universal/instances';
export const transports = {
  reverse_ws:'反向 WebSocket · 设备连入', forward_ws:'正向 WebSocket · Ling 连出',
  http:'HTTP · Ling 调用服务', poll:'HTTP · 设备领取',
};
type Transport = keyof typeof transports;
const kindLabel:Record<string,string> = {action:'动作',speech:'朗读',display:'显示',input:'输入',tool:'工具',message:'私信'};
const modes:Record<string,string> = {exact:'独立指定',intent:'由前端编排',mirror:'同步回复正文'};
const policies:Record<string,string> = {off:'关闭',confirm:'每次确认',allow:'长期允许',allow_activity:'允许对话及后台活动'};
const states:Record<string,string> = {queued:'已排队',confirm:'等待确认',sent:'已发出',accepted:'已受理',started:'执行中',
  completed:'对端报告完成',unknown:'结果未知，未重发',rejected:'已拒绝',failed:'失败',cancelled:'已取消',cancelling:'请求取消中',expired:'已过期'};
type Capability = { id:string; kind:string; modes:string[]; supports?:string[]; description:string };
type Form = { name:string; device:string; transport:Transport; url:string; ips:string; enabled:boolean; version:number };
type Endpoint = Form & { id:string; ready:boolean; online:boolean; token_set:boolean; snapshot:string;
  catalog:{items?:Record<string,Capability>; revision?:string; resource?:string} };
type Rule = {id:string;endpoint:string;source:string;capability:string;mode:string;policy:string;version:number;available:boolean};
type Call = {id:string;endpoint:string;source:string;capability:string;state:string;expires:string;created_at:string;args?:object;evidence?:object};
type Data = {instances:Endpoint[]; rules:Rule[]; calls:Call[]; sources:{id:string;channel:string;name:string}[]};
type Run = (path:string,method:string,value?:object,done?:(row:Endpoint)=>void)=>Promise<void>;

export function useUniversal(active:boolean, revision:number, watching:boolean) {
  const [data,set]=useState<Data>();
  const [error,report]=useState('');
  const [busy,mark]=useState(false);
  const serial=useRef(0);
  const load=useCallback(async()=>{
    const n=++serial.current;
    try{
      const value=await request<Data>(root);
      if(n===serial.current && Array.isArray(value.instances)) set(value);
    }catch{if(n===serial.current)report('无法读取通用接入器，请刷新重试。');}
  },[]);
  useEffect(()=>{
    if(!active)return;
    report('');
    void load();
    const interval=watching ? window.setInterval(()=>void load(),3000) : undefined;
    return ()=>{++serial.current;window.clearInterval(interval);};
  },[active,revision,watching,load]);
  const run:Run=async(path,method,value,done)=>{
    mark(true); report('');
    try{
      const reply=await request<Endpoint>(root+path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(value)});
      await load();
      done?.(reply);
    }catch(e){report(explainError(e).reason);await load();}
    finally{mark(false);}
  };
  return {data,error,busy,run,load};
}

export function linkState(e:Endpoint) {
  return !e.enabled?'已停用': e.ready?'在线': e.online?'读取能力中':'等待连接';
}

function Permission({item,rule,ready,save}:{item:Capability;rule?:Rule;ready:boolean;save:(mode:string,policy:string)=>void}) {
  const allowed = [...item.modes];
  if(['speech','display'].includes(item.kind))allowed.push('mirror');
  const [mode,setMode]=useState(rule && allowed.includes(rule.mode)?rule.mode:allowed[0] ?? 'exact');
  const [policy,setPolicy]=useState(rule?.policy ?? 'off');
  function policyOptions(nextMode:string) {
    return Object.keys(policies).filter(key =>
      !(item.kind==='input' && key==='confirm') &&
      (key!=='allow_activity' || (!['input','tool'].includes(item.kind) && nextMode!=='mirror')));
  }
  function changeMode(next:string) {
    setMode(next);
    if (!policyOptions(next).includes(policy)) setPolicy('off');
  }
  return <div className="uc-row">
    <div><strong>{kindLabel[item.kind]} · {item.id}</strong>
      <small>{rule?.policy && rule.policy!=='off' ? policies[rule.policy]+(rule.available?' · 可用':' · 暂不可用'):'未授权'}</small>
      {item.kind==='input' && <small>可代表本人向此会话发言并打断播放。仅授予本人使用的设备。</small>}
      {item.kind==='action' && <small>只接收动作参数</small>}
      {item.kind==='message' && <small>可接收角色单独拟定的私信</small>}
      {item.kind==='tool' && <small>可接收这次输入中选取的参数</small>}
      {item.kind==='speech' || item.kind==='display' ? <small>{mode==='mirror'?(item.supports?.includes('audio')?'接收完整回复及可用的合成语音':'接收完整回复正文'):'只接收单独指定的台词'}</small>:null}
      <details><summary>查看设备声明</summary><pre>{JSON.stringify(item,null,2)}</pre></details>
    </div>
    <div className="uc-controls">
      {allowed.length>1 && <select aria-label={item.id+' 表达方式'} value={mode} onChange={e=>changeMode(e.target.value)}>
        {allowed.map(k=><option key={k} value={k}>{modes[k]}</option>)}</select>}
      <select aria-label={item.id+' 权限'} value={policy} onChange={e=>setPolicy(e.target.value)}>
        {policyOptions(mode).map(k=><option key={k} value={k}>{policies[k]}</option>)}</select>
      <button className="ch-button" disabled={policy==='off'?!rule||rule.policy==='off':!ready}
        onClick={()=>save(mode,policy)}>{policy==='off'?'撤销':'保存'}</button>
    </div>
  </div>;
}

function Connection({ep,run,open}:{ep?:Endpoint;run:Run;open:(id:string)=>void}){
  const [form,set]=useState<Form>({name:ep?.name??'',device:ep?.device??'',url:ep?.url??'',transport:ep?.transport??'reverse_ws',
    ips:ep?.ips??'',enabled:ep?.enabled??false,version:ep?.version??0});
  const [token,change]=useState('');
  const [clear,toggle]=useState(false);
  const outbound=['forward_ws','http'].includes(form.transport);
  const field=(label:string,key:'name'|'device'|'url'|'ips')=><label>{label}
    <input value={form[key]} required={key!=='ips'} pattern={key==='device'?'[A-Za-z0-9_.:\\-]{1,96}':undefined}
      onChange={e=>set({...form,[key]:e.target.value})}/></label>;
  return <form className="uc-form" onSubmit={e=>{e.preventDefault();void run(ep?'/'+ep.id:'',ep?'PUT':'POST',
    {...form,token:clear?'':token||null},row=>open(row.id));}}>
    {field('连接名称','name')}{field('设备标识','device')}
    <label>连接方式<select value={form.transport} onChange={e=>set({...form,transport:e.target.value as Transport,url:'',ips:''})}>
      {Object.entries(transports).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>
    {outbound?field('服务地址','url'):field('来源 IP 白名单（可选，逗号分隔）','ips')}
    <label>令牌（可选）<input type="password" autoComplete="new-password" value={token} disabled={clear}
      placeholder={ep?.token_set?'已设置，留空保留':''} onChange={e=>change(e.target.value)}/></label>
    {ep?.token_set && <label><input type="checkbox" checked={clear} onChange={e=>toggle(e.target.checked)}/>清除令牌</label>}
    <ChoiceRow label="连接状态" options={['停用', '启用']} value={form.enabled}
      hint="无令牌仅适合受信直连。更换设备、地址或校验配置后需重新授权。"
      onChange={enabled => set({ ...form, enabled })} />
    <div><button className="ch-button">保存连接</button></div>
  </form>;
}

export function UniversalPanel({id,links,open,back}:{id:string;links:ReturnType<typeof useUniversal>;open:(id:string)=>void;back:()=>void}){
  const {data,run,busy}=links;
  const ep=data?.instances.find(e=>e.id===id);
  // 列表按最近活动排序。只在首次有来源时默认选择，之后由用户切换。
  const first=data?.sources[0]?.id;
  const [selected,select]=useState(first);
  const source=data?.sources.find(row=>row.id===selected)?.id ?? '';
  useEffect(()=>{
    if (selected===undefined && first) select(first);
    else if (selected && !source) select('');
  },[first,selected,source]);
  const [remove,ask]=useState(false);
  if(id&&!ep)return <p>{data?'找不到此设备，请返回重新选择。':'读取中…'}</p>;
  const rules=data?.rules.filter(r=>r.endpoint===id)??[];
  const lookup=(key:string)=>data?.sources.find(s=>s.id===key)?.name||key;
  const save=(capability:string,mode:string,policy:string,r?:Rule)=>void run('/'+id+'/grant','PUT',
    {capability,mode,policy,source:r?.source||source,version:r?.version??0,revision:ep?.catalog.revision,snapshot:ep?.snapshot});
  const calls=data?.calls.filter(c=>c.endpoint===id)??[];
  const inbound=ep && ['reverse_ws','poll'].includes(ep.transport);
  const path='/v1/universal/'+id+(ep?.transport==='poll'?'/frames':'/ws');
  const form=<Connection key={ep?.version} ep={ep} run={run} open={open}/>;
  return <fieldset className="uc" disabled={busy}>
    {!ep?<section className="ch-panel">{form}</section>:<>
      <section className="ch-panel">
        <div className="uc-controls"><h3>{ep.name}</h3><span>{linkState(ep)}</span>
          <button className="ch-text" disabled={!ep.online} onClick={()=>void run('/'+id+'/refresh','POST')}>重新发现</button></div>
        {inbound&&<label>设备连接地址<input readOnly onFocus={e=>e.target.select()}
          value={(ep.transport==='poll'?location.origin:location.origin.replace(/^http/,'ws'))+path}/></label>}
        <details><summary>编辑连接与启停</summary>{form}</details>
      </section>
      <section className="ch-panel">
        <h3>分配能力{ep.catalog.resource?' · '+ep.catalog.resource:''}</h3>
        <label>来源会话或场次<select value={source} onChange={e=>select(e.target.value)}>
          {!source && <option value="" disabled>{data?.sources.length?'请重新选择来源':'先创建本人对话或开启直播场次'}</option>}
          {data?.sources.map(w=><option key={w.id} value={w.id}>{w.name} · {w.channel} · {w.id.slice(-6)}</option>)}</select></label>
        {inbound && <CallPermission key={[ep.id,ep.version,ep.ready,ep.catalog.resource,source].join('/')}
          ep={ep} source={source} web={data?.sources.some(s=>s.id===source&&s.channel==='web')??false} lookup={lookup} />}
        {!ep.ready && <p>连接后可核对设备声明。已有授权可随时撤销。</p>}
        {ep.ready&&!Object.keys(ep.catalog.items??{}).length&&<p>对端尚未声明能力。</p>}
        {Object.values(ep.catalog.items??{}).map(item=>{
          const r=rules.find(row=>row.source===source&&row.capability===item.id);
          return <Permission key={[source,item.id,r?.version,ep.snapshot].join('/')} item={item} rule={r}
            ready={!!source&&ep.ready} save={(mode,policy)=>save(item.id,mode,policy,r)}/>;
        })}
        {rules.filter(r=>r.policy!=='off'&&(r.source!==source||!ep.catalog.items?.[r.capability])).map(r=>
          <div key={r.id} className="uc-row">{lookup(r.source)} · {r.capability} · {policies[r.policy]}
            <button className="ch-text" onClick={()=>save(r.capability,r.mode,'off',r)}>撤销</button></div>)}
      </section>
      {!!calls.length&&<section className="ch-panel"><h3>确认与执行记录</h3>
        {calls.map(c=><div key={c.id} className="uc-row">
          <div>{c.capability} · {states[c.state]}<small>{lookup(c.source)} · {new Date(c.created_at).toLocaleString()}</small>
            {(c.args||c.evidence)&&<pre>{JSON.stringify(c.args||c.evidence,null,2)}</pre>}</div>
          <div className="uc-controls">{c.state==='confirm'&&c.args&&<button className="ch-button"
            onClick={()=>void run('/'+id+'/calls/'+c.id,'POST',{allow:true})}>允许这一次</button>}
          {['confirm','queued','sent','accepted','started'].includes(c.state)&&<button className="ch-text"
            onClick={()=>void run('/'+id+'/calls/'+c.id,'POST',{allow:false})}>{c.state==='confirm'?'拒绝':'请求取消'}</button>}</div>
        </div>)}
      </section>}
      <div className="uc-controls">{remove?<><button className="ch-button" onClick={()=>void run('/'+id+'?version='+ep.version,'DELETE',undefined,back)}>确认删除连接</button>
        <button className="ch-text" onClick={()=>ask(false)}>保留</button></>:<button className="ch-text" onClick={()=>ask(true)}>删除连接</button>}</div>
    </>}
  </fieldset>;
}

function CallPermission({ ep, source, web, lookup }: {
  ep: Endpoint; source: string; web: boolean; lookup: (key: string) => string;
}) {
  const [view, setView] = useState<Grant>();
  const [captions, setCaptions] = useState(false);
  const [note, setNote] = useState('');
  const [saving, setSaving] = useState(false);
  const [revision, refresh] = useState(0);
  useEffect(() => {
    const ac = new AbortController();
    void callApi.grant(ep.id, web ? source : '', ac.signal).then(result => {
      if (ac.signal.aborted || typeof result?.revision !== 'number') return;
      setView(result);
      setCaptions(result.enabled && result.source === source && result.captions);
      setNote('');
    }).catch(e => {
      if (!ac.signal.aborted) setNote(e instanceof Error ? e.message : '读取权限失败。');
    });
    return () => ac.abort();
  }, [ep.id, source, web, revision]);

  const update = async (enable: boolean) => {
    if (saving || !view) return;
    setSaving(true);
    try {
      await callApi.setGrant(ep.id, view, enable ? { source, resource: ep.catalog.resource!, captions } : undefined);
      setView(undefined);
      refresh(v => v + 1);
    } catch (e) {
      setNote(e instanceof Error ? e.message : '更新通话权限失败。');
    } finally { setSaving(false); }
  };
  const profile = web ? view?.profile : undefined;
  const same = view?.enabled && source === view.source;
  return <div className="uc-row" data-testid="universal-call-grant">
    <div>
      <strong>角色语音通话</strong>
      <small>{view?.enabled && view.source ? '已授权 · ' + lookup(view.source) + (view.captions ? ' · 含字幕' : ' · 不含字幕') :
        view ? '未授权' : '正在核对通话权限'}</small>
      {!web && <small>请选择本人的网页私聊。授权后设备可拨号、发送语音或文字并接收回复。</small>}
      {profile?.available ? <>
        <small>允许此设备使用「{lookup(source)}」的私聊上下文向 {profile.recipient_label} 拨号，接收「{profile.voice_alias}」语音。
          动作和表情需另行授权。</small>
        <small>{profile.destinations.join('。')}。{profile.retention}</small>
        <label><input type="checkbox" checked={captions} disabled={saving}
          onChange={e => setCaptions(e.target.checked)} /> 允许设备请求实时字幕</label>
      </> : <small>{profile?.reason}</small>}
      {note && <small role="alert">{note}</small>}
    </div>
    <div className="uc-controls">
      {profile?.available && ep.ready && ep.catalog.resource &&
        <button type="button" className="ch-button"
          disabled={saving || (same && view?.valid && captions === view.captions)}
          onClick={() => void update(true)}>{view?.enabled ? same ? '更新通话授权' : '改用此私聊' : '允许通话'}</button>}
      {view?.enabled && <button type="button" className="ch-text" disabled={saving}
        onClick={() => void update(false)}>撤销通话</button>}
      {note && <button type="button" className="ch-text" onClick={() => refresh(v => v + 1)}>重新读取</button>}
    </div>
  </div>;
}
