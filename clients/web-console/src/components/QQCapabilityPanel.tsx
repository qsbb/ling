import { useEffect, useRef, useState } from 'react';
import { QQDeviceGrantPanel } from './QQDeviceGrantPanel';
import { api, type QQCapabilityOverview, type QQGrant, type QQOperation } from '../api';

const STATES: Record<string,string> = {awaiting_confirmation:'待人工确认，尚未派发', reserved:'已登记，尚未派发',
  dispatching:'已派发，结果未知（不可重发）', observed:'已观察', succeeded:'已取得操作成功证据',
  submitted:'已提交，等待平台处理（不表示已入群）', waiting_human:'需要本人处理', unsupported:'当前路由不支持',
  denied:'未获许可', failed:'失败', unknown:'结果未知，不重发', cancelled:'已在派发前取消'};
const label = (state:string) => STATES[state] || state;

const dailyTools = [
  { id: 'qq_send_msg', label: '额外发送文字' },
  { id: 'qq_delete_msg', label: '撤回工具刚发的消息' },
];

export function QQCapabilityPanel() {
  const [overview,setOverview]=useState<QQCapabilityOverview|null>(null), [opened,setOpened]=useState(false);
  const [source,setSource]=useState(''), [grant,setGrant]=useState<QQGrant|null>(null);
  const [target,setTarget]=useState(''), [chosen,setChosen]=useState<string[]>([]), [search,setSearch]=useState('');
  const [automatic,setAutomatic]=useState<string[]>([]);
  const [detail,setDetail]=useState<QQOperation|null>(null), [busy,setBusy]=useState(false), [note,setNote]=useState('');
  const sequence=useRef(0), sourceSeq=useRef(0), opSeq=useRef(0);
  const refresh=async () => { const n=++sequence.current; try {const v=await api.qqCapabilities();
    if (sequence.current===n) setOverview(v);
  } catch {if(sequence.current===n)setNote('无法读取 QQ 能力目录，请检查管理员权限。');} };
  useEffect(()=>{if(opened)void refresh();},[opened]);
  useEffect(()=>{const n=++sourceSeq.current; setGrant(null);setChosen([]);setAutomatic([]);setTarget('');
    if(!source)return;
    void api.qqGrant(source).then(v=>{if(n!==sourceSeq.current)return;setGrant(v);setTarget(v.target_window_id || source);setChosen(v.tools);setAutomatic(v.automatic ?? []);})
      .catch(()=>{if(n===sourceSeq.current)setNote('无法读取窗口授权。');});},[source]);
  const origin=overview?.windows.find(w=>w.id===source);
  const targets=overview?.windows.filter(w=>w.bound && (w.id===source || (origin?.channel==='web' &&
    origin.visibility==='subject_private' && w.visibility===origin.visibility && origin.subject_id===w.subject_id))) || [];
  const destination=targets.find(w=>w.id===target);
  const daily = destination?.id === source && destination?.channel === 'onebot' && destination.visibility === 'subject_private';
  const changeMode = (id:string, mode:string) => {
    setChosen(prev => [...prev.filter(k => k !== id), ...(mode === 'off' ? [] : [id])]);
    setAutomatic(prev => [
      ...prev.filter(k => k !== id && !(id === 'qq_send_msg' && mode !== 'auto' && k === 'qq_delete_msg')),
      ...(mode === 'auto' ? [id] : []),
    ]);
  };
  const rows=(overview?.catalog||[]).filter(c=>!(daily && dailyTools.some(t=>t.id===c.grant_key)) && (!destination || c.channel===destination.channel) &&
    [c.action,c.tool_id,c.label,c.category,c.channel,c.route].join(' ').toLowerCase().includes(search.toLowerCase()));
  const view=async(id:string)=>{const n=++opSeq.current;setDetail(null);try{const d=await api.qqOperation(id);if(n===opSeq.current)setDetail(d);}
    catch{if(n===opSeq.current)setNote('操作详情不可用。');}};
  const save=async()=>{if(!source||!grant||busy)return;setBusy(true);setNote('');
    try{const v=await api.setQQGrant(source,{revision:grant.revision,tools:chosen,automatic,target_window_id:destination?.id||null});
      setGrant(v);setChosen(v.tools);setAutomatic(v.automatic??[]);setNote('已保存，将从下一轮对话生效。');await refresh();}
    catch{setNote('未保存：绑定不可用、权限不足或版本冲突。请重新选择窗口读取最新设置。');}
    finally{setBusy(false);}};
  const decide=async(d:'confirm'|'cancel')=>{if(!detail||busy)return;setBusy(true);setNote('');
    try{const value=await api.qqDecision(detail.id,d,detail.digest);setDetail(value);await refresh();await view(value.id);}
    catch{setDetail(null);setNote('结果尚未确认。请刷新操作详情核查原回执，不要重新提交。');}finally{setBusy(false);}};
  return <details onToggle={e=>setOpened(e.currentTarget.open)}><summary>QQ 能力、窗口授权与操作回执</summary>
    <p>协议收录不代表账号获准，更不代表模型选择或平台执行。OneBot 与官方 QQ 机器人不共用账号或权限。通过客户端处理时，仍需单独授权设备。</p>
    {note&&<p role="status">{note}</p>}
    <button type="button" onClick={()=>void refresh()}>刷新目录与回执</button>
    {overview&&<><p>协议映射 {overview.catalog.length} 条（含别名、管理面及不可调用项）。</p>
    <label>来源窗口 <select value={source} disabled={busy} onChange={e=>{setSource(e.target.value);setNote('');}}>
      <option value="">仅浏览目录</option>{overview.windows.map(w=><option key={w.id} value={w.id}>{w.title} · {w.channel} · {w.id}</option>)}</select></label>
    {source&&grant&&<><label>授权目标 <select value={target} disabled={busy} onChange={e=>{setTarget(e.target.value);setChosen([]);setAutomatic([]);}}>
      <option value="">未绑定</option>{targets.map(w=><option key={w.id} value={w.id}>{w.title} · {w.channel} · {w.id}</option>)}</select></label>
      <p>仅允许本窗口，或同一人的 Web 私聊明确绑定其 QQ 私窗；不会按同名合并。更换目标后请重新勾选。当前授权版本 {grant.revision}。</p></>}
    {daily && grant && <fieldset className="qq-daily-grants">
      <legend>当前私聊的额外操作</legend>
      {dailyTools.map(({id,label}) => <label key={id}>{label}
        <select disabled={busy} value={automatic.includes(id) ? 'auto' : chosen.includes(id) ? 'ask' : 'off'}
          onChange={event => changeMode(id,event.target.value)}>
          <option value="off">禁止使用</option>
          <option value="ask">每次确认</option>
          <option value="auto" disabled={id === 'qq_delete_msg' && !automatic.includes('qq_send_msg')}>允许自主使用</option>
        </select>
      </label>)}
      <small>两项都允许自主使用后，她可以在本轮发出文字并撤回。普通聊天回复不受这里的开关影响。</small>
    </fieldset>}
    {grant&&<button type="button" className="button button--small" disabled={busy||(!destination&&chosen.length>0)} onClick={()=>void save()}>保存 {chosen.length} 项授权</button>}
    <details><summary>完整能力目录</summary>
    <label>筛选能力 <input type="search" value={search} onChange={e=>setSearch(e.target.value)} placeholder="域、动作名或协议"/></label>
    <ul style={{maxHeight:'24rem',overflowY:'auto'}}>{rows.map((c,i)=><li key={c.channel+':'+(c.action??c.capability_id)+':'+i}>
      <label><input type="checkbox" aria-label={c.label} checked={chosen.includes(c.grant_key)} disabled={!grant||!destination||!c.model_callable||busy}
        onChange={e=>setChosen(v=>e.target.checked?[...new Set([...v,c.grant_key])]:v.filter(k=>k!==c.grant_key))}/>
        {c.label} · {c.channel} · {c.category}</label><small> {c.model_callable?'可按窗口授权':'不向模型开放'} / {c.route}
          {grant?.last_projection&&c.model_callable&&<> / 上一轮实际请求：{grant.last_projection.forwarded.includes(c.tool_id)?'已列入（不代表调用）':grant.last_projection.has_wire&&grant.last_projection.names_complete?'未列入':'无完整名单证据'}</>}
          {c.requires_confirmation?' / 操作前需确认':''} / {c.live_verified?'已实机核验':'未证实当前账号可用'}。{c.evidence}</small></li>)}</ul>
    </details>
    <QQDeviceGrantPanel windows={overview.windows} operation={detail} onRefresh={()=>void refresh()} />
    <h4>最近操作</h4>{!overview.operations.length?<p>暂无操作记录。</p>:<ul>{overview.operations.map(o=><li key={o.id}>
      <button disabled={busy} type="button" onClick={()=>void view(o.id)}>{o.tool_id} · {label(o.state)}</button></li>)}</ul>}
    {detail&&<section aria-label="操作详情"><p>{detail.tool_id} · {label(detail.state)}。{detail.summary}</p>
      <p>来源 {detail.window_id} → 目标 {detail.target_window_id}。回执 {detail.evidence_type||'暂无'} {detail.evidence_ref||''}</p>
      {detail.state==='awaiting_confirmation'&&detail.arguments&&<>
        <p>核对以下目标、内容和动作后才确认。确认可能联系外部人员或改变账号状态。</p>
        <pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{JSON.stringify(detail.arguments,null,2)}</pre>
        <ul>{Object.entries(detail.objects||{}).map(([key,text])=><li key={key}>{text}</li>)}</ul>
        <button type="button" disabled={busy || !detail.can_confirm} onClick={()=>void decide('confirm')}>确认这次操作</button>
        <button type="button" disabled={busy} onClick={()=>void decide('cancel')}>取消这次操作</button></>}
      <ol>{detail.receipts?.map((r,i)=><li key={i}>{r.observed_at} {label(r.state)} {r.evidence_type} {r.evidence_ref}</li>)}</ol></section>}</>}
    </details>;
}
