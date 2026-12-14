import {useEffect,useState} from 'react';
import { api,type QQOperation,type QQWindow } from '../api';

const SEARCH = ['qq.client.find_groups_by_name','qq.client.find_contacts_by_name'];
const ACTIONS:Record<string,string> = {'qq.membership.apply':'按群号提出申请','qq.client.find_group':'查找群','qq.client.find_contact':'查找联系人',
  'qq.client.find_groups_by_name':'按名称查群（只读）','qq.client.find_contacts_by_name':'按名称查联系人（只读）',
  'qq.call.inspect':'查看当前来电或通话','qq.call.answer':'接听已核实的来电','qq.call.decline':'拒接已核实的来电','qq.call.hang_up':'挂断已核实的通话','qq.client.add_contact':'发好友申请','qq.client.voice_call':'发起语音通话','qq.client.video_call':'发起视频通话',
  'qq.client.read_setting':'读取已授权设置','qq.client.set_setting':'更改已授权设置'};
export function QQDeviceGrantPanel({windows,operation,onRefresh}:{windows:QQWindow[];operation:QQOperation|null;onRefresh:()=>void}) {
  const [open,setOpen]=useState(false), [id,setID]=useState(''),[actions,setActions]=useState<string[]>([]),
    [targets,setTargets]=useState(''),[names,setNames]=useState(''),[available,setAvailable]=useState<string[]>([]),[group,setGroup]=useState(''),
    [message,setMessage]=useState(''),[busy,setBusy]=useState(false);
  const [kind,setKind]=useState<'windows_uia'|'android_uiautomator2'>('windows_uia'), [binding,setBinding]=useState('');
  const load=async()=>{try{const value=await api.qqDevice();setAvailable(value.available);setID(value.grant?.window_id||'');
    setNames((value.grant?.search_names||[]).join('\n'));setKind(value.grant?.client_kind||'windows_uia');setBinding(value.grant?.host_binding||'');setActions(value.grant?.actions||[]);setTargets((value.grant?.targets||[]).join('\n'));}catch{setMessage('未能读取设备授权。');}};
  useEffect(()=>{if(open)void load();},[open]);
  const win=windows.find(w=>w.id===id),choices=windows.filter(w=>w.channel==='onebot'&&w.visibility==='subject_private'&&w.bound);
  const save=async()=>{if(!win?.instance_id||!win.receiver)return;setBusy(true);
    try{await api.saveQQDevice({...(kind==='android_uiautomator2'?{client_kind:kind,host_binding:binding}:{}),instance_id:win.instance_id,receiver:win.receiver,subject_id:win.subject_id,window_id:id,actions,
      ...(actions.some(x=>SEARCH.includes(x))?{search_names:names.split(/\n/).map(x=>x.trim()).filter(Boolean)}:{}),targets:targets.split(/[\s,，]+/).filter(Boolean)});setMessage('已授权给此设备范围。请以心跳实际回报为准。');await load();onRefresh();}
    catch{setMessage('未保存。请先配对设备，核对目标和授权窗口。');}finally{setBusy(false);}};
  const revoke=async()=>{setBusy(true);try{await api.revokeQQDevice();await load();setMessage('已撤销当前 QQ 设备授权。');onRefresh();}
    catch{setMessage('未能确认撤权，请刷新核对。');}finally{setBusy(false);}};
  const reconcile=async()=>{if(!operation)return;setBusy(true);try{const v=await api.reconcileQQDevice(operation.id,group);
    setMessage(v.can_submit===false?'已请求只读核对原申请。未重新申请；请稍后刷新原操作回执。':'没有取得只读回执。');}
    catch{setMessage('无法核对。原账号、群号、设备或授权可能不再匹配；未重新申请。');}finally{setBusy(false);}};
  return <details className="qq-device-grants" onToggle={e=>setOpen(e.currentTarget.open)}><summary>授权 QQ 客户端设备或只读核对申请</summary>
    <p>电脑配对不等于 QQ 授权。仅在有匹配的 QQ 版本界面合同、已登录账号和在线驱动回读时才可操作；不代过登录、验证码或风险提示。</p>
    <p>当前驱动就绪的操作：{available.length?available.map(k=>ACTIONS[k]||k).join('、'):'无（未授权、未连接、暂停或版本未核实）'}</p>
    <label>设备要操作的原账号/窗口 <select value={id} disabled={busy} onChange={e=>{setID(e.target.value);setTargets('');setNames('');setActions([]);}}>
      <option value="">选一个已绑定的 OneBot 私窗</option>{choices.map(w=><option key={w.id} value={w.id}>{w.title} · {w.instance_id} · 账号 {w.receiver}</option>)}</select></label>
    <label>授权的设备驱动 <select disabled={busy} value={kind} onChange={e=>{setKind(e.target.value as typeof kind);setBinding('');setActions([]);}}>
      <option value="windows_uia">Windows 桌面 UIA</option><option value="android_uiautomator2">Android 已授权的 UIAutomator2 设备</option></select></label>
    {kind==='android_uiautomator2'&&<label>已核准设备与 QQ 版本控件合同的 SHA256（不是设备序列号）
      <input value={binding} maxLength={64} onChange={e=>setBinding(e.target.value)} disabled={busy}/></label>}
    <fieldset disabled={busy||!win}><legend>允许的设备动作</legend>{Object.entries(ACTIONS).map(([k,text])=>
      <label key={k}><input type="checkbox" checked={actions.includes(k)} onChange={e=>setActions(v=>e.target.checked?[...v,k]:v.filter(x=>x!==k))}/>{text} </label>)}</fieldset>
    <label>确切目标（每行一个 QQ 号、群号或设置键）<textarea value={targets} onChange={e=>setTargets(e.target.value)} disabled={busy}/></label>
    {actions.some(x=>SEARCH.includes(x))&&<label>可查询的精确名称（每行一个，不授予添加好友或申请进群）
      <textarea value={names} onChange={e=>setNames(e.target.value)} disabled={busy}/></label>}
    <button type="button" disabled={busy||!win||!actions.length||(actions.some(x=>!SEARCH.includes(x))&&!targets.trim())||(actions.some(x=>SEARCH.includes(x))&&!names.trim())||(kind==='android_uiautomator2'&&!/^[a-f0-9]{64}$/.test(binding))} onClick={()=>void save()}>保存设备授权</button>
    <button type="button" disabled={busy} onClick={()=>void revoke()}>撤销设备 QQ 授权</button>
    {operation?.tool_id==='qq_membership_apply'&&['submitted','unknown'].includes(operation.state)&&<>
      <label>原申请群号 <input value={group} onChange={e=>setGroup(e.target.value)} inputMode="numeric"/></label>
      <button disabled={busy||!/^\d{4,20}$/.test(group)} type="button" onClick={()=>void reconcile()}>只读核对原申请（不重新提交）</button></>}
    <button type="button" onClick={()=>void load()}>刷新设备状态</button>{message&&<p role="status">{message}</p>}</details>;
}
