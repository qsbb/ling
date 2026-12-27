import { useEffect, useRef, useState } from 'react';
import { ChatIcon, LogsIcon, RefreshIcon } from './Icons';
import { ChoiceRow } from './EditorControls';
import { QQCapabilityCatalog } from './QQCapabilityCatalog';
import { QQDeviceGrantPanel } from './QQDeviceGrantPanel';
import { api, type QQCapabilityOverview, type QQGrant, type QQOperation } from '../api';

const STATES: Record<string,string> = {awaiting_confirmation:'待人工确认，尚未派发', reserved:'已登记，尚未派发',
  dispatching:'已派发，结果未知（不可重发）', observed:'已观察', succeeded:'已取得操作成功证据',
  submitted:'已提交，等待平台处理（不表示已入群）', waiting_human:'需要本人处理', unsupported:'当前路由不支持',
  denied:'未获许可', failed:'失败', unknown:'结果未知，不重发', cancelled:'已在派发前取消'};
const label = (state:string) => STATES[state] || state;

const oneBotTools = [
  { id: 'qq_send_msg', label: '额外发送文字' },
  { id: 'qq_delete_msg', label: '撤回工具刚发的消息' },
] as const;
const officialTools = [
  { id: 'qqbot_c2c_reply', label: '补发私聊文字' },
  { id: 'qqbot_recall_own', label: '撤回刚补发的文字' },
] as const;
const hasListing = (tools: string[]) => tools.includes('qq_get_qun_album_list') || tools.includes('qq_get_group_root_files');
const privateTools = [...oneBotTools,...officialTools];
const sameSelection = (a: string[], b: string[]) => a.length === b.length && a.every(item => b.includes(item));

export function QQCapabilityPanel() {
  const [overview,setOverview]=useState<QQCapabilityOverview|null>(null);
  const [source,setSource]=useState(''), [grant,setGrant]=useState<QQGrant|null>(null);
  const [target,setTarget]=useState(''), [chosen,setChosen]=useState<string[]>([]);
  const [automatic,setAutomatic]=useState<string[]>([]);
  const [visitLabel, setVisitLabel] = useState('');
  const [visits, setVisits] = useState(false);
  const loadVisit = (grant?: QQGrant) => {
    setVisitLabel(grant?.independent_browse_label ?? '');
    setVisits(!!grant?.independent_browse_label);
  };
  const [detail,setDetail]=useState<QQOperation|null>(null), [busy,setBusy]=useState(false), [note,setNote]=useState('');
  const sequence=useRef(0), sourceSeq=useRef(0), opSeq=useRef(0);
  const refresh=async () => { const n=++sequence.current; try {const v=await api.qqCapabilities();
    if (sequence.current===n) setOverview(v);
  } catch {if(sequence.current===n)setNote('无法读取 QQ 能力目录，请检查管理员权限。');} };
  useEffect(()=>{void refresh();},[]);
  useEffect(()=>{const n=++sourceSeq.current; setGrant(null);loadVisit();setChosen([]);setAutomatic([]);setTarget('');
    if(!source)return;
    void api.qqGrant(source).then(v=>{if(n!==sourceSeq.current)return;setGrant(v);loadVisit(v);setTarget(v.target_window_id || source);setChosen(v.tools);setAutomatic(v.automatic ?? []);})
      .catch(()=>{if(n===sourceSeq.current)setNote('无法读取窗口授权。');});},[source]);
  const origin=overview?.windows.find(w=>w.id===source);
  const targets=overview?.windows.filter(w=>w.bound && (w.id===source || (origin?.channel==='web' &&
    origin.visibility==='subject_private' && w.visibility===origin.visibility && origin.subject_id===w.subject_id))) || [];
  const destination=targets.find(w=>w.id===target);
  const cross = origin?.channel==='web' && !!destination && destination.id!==source;
  const group = destination?.channel === 'onebot' && destination.id === source && destination.visibility === 'group_scope';
  const opensLists = group && visits && hasListing(chosen);
  const missingLabel = opensLists && !visitLabel.trim();
  const lists = [
    chosen.includes('qq_get_qun_album_list') &&
      (chosen.includes('qq_get_group_album_media_list') ? '相册和照片清单' : '相册目录'),
    chosen.includes('qq_get_group_root_files') &&
      (chosen.includes('qq_get_group_files_by_folder') ? '群文件和子文件夹清单' : '群文件根目录'),
  ].filter(Boolean).join('、');
  const daily = !!destination && (destination.id === source || cross) && (destination.channel === 'onebot' || destination.channel === 'qqbot')
    && destination.visibility === 'subject_private';
  const dailyTools = destination?.channel === 'qqbot' ? officialTools : oneBotTools;
  const [send,recall] = dailyTools;
  const changeMode = (id:string, mode:string) => {
    setChosen(prev => [...prev.filter(k => k !== id), ...(mode === 'off' ? [] : [id])]);
    setAutomatic(prev => [
      ...prev.filter(k => k !== id && !(id === send.id && mode !== 'auto' && k === recall.id)),
      ...(mode === 'auto' ? [id] : []),
    ]);
  };
  const rows=(overview?.catalog || []).filter(c =>
    !(daily && dailyTools.some(t => t.id === c.grant_key && (!cross || t.id === send.id)))
    && (!destination || c.channel === destination.channel));
  const view=async(id:string)=>{const n=++opSeq.current;setDetail(null);try{const d=await api.qqOperation(id);if(n===opSeq.current)setDetail(d);}
    catch{if(n===opSeq.current)setNote('操作详情不可用。');}};
  const save=async()=>{if(!source||!grant||busy||missingLabel)return;setBusy(true);setNote('');
    try{const v=await api.setQQGrant(source,{revision:grant.revision,tools:chosen,automatic,target_window_id:destination?.id||null,
      ...(opensLists ? {independent_browse_label:visitLabel.trim()} : {})});
      loadVisit(v);
      setGrant(v);setChosen(v.tools);setAutomatic(v.automatic??[]);setNote(group ? (v.independent_browse_label
        ? '已保存本群授权。独处浏览将在符合条件的空闲时段可用。'
        : '已保存本群授权，独处浏览已关闭。') : '已保存，将从下一轮对话生效。');await refresh();}
    catch{setNote('未保存：绑定不可用、权限不足或版本冲突。请重新选择窗口读取最新设置。');}
    finally{setBusy(false);}};
  const decide=async(d:'confirm'|'cancel')=>{if(!detail||busy)return;setBusy(true);setNote('');
    try{const value=await api.qqDecision(detail.id,d,detail.digest);setDetail(value);await refresh();await view(value.id);}
    catch{setDetail(null);setNote('结果尚未确认。请刷新操作详情核查原回执，不要重新提交。');}finally{setBusy(false);}};
  return <section className="qq-capabilities" aria-label="QQ 能力、窗口授权与操作回执">
    <section className="qq-capabilities__grants">
      <header className="qq-capabilities__head">
        <h2><ChatIcon /> 窗口授权</h2>
        <button type="button" className="button button--small" aria-label="刷新目录与回执" title="刷新目录与回执"
          onClick={()=>void refresh()}><RefreshIcon /> 刷新</button>
      </header>
    <p>{origin?.visibility === 'group_scope'
      ? '授权只对所选群生效。聊天时可用的操作和独处时可浏览的内容分开设置。'
      : '私聊可以按当前账号的权限处理日常操作。需要限制操作或扩大范围时再调整。'}</p>
    {note&&<p className="qq-capabilities__notice" role="status">{note}</p>}
    {!overview && !note && <p role="status">正在读取窗口和授权目录…</p>}
    {overview&&<>
    <div className="qq-capabilities__windows">
    <label>来源窗口 <select value={source} disabled={busy} onChange={e=>{setSource(e.target.value);setNote('');}}>
      <option value="">选择窗口或仅浏览目录</option>{overview.windows.map(w=><option key={w.id} value={w.id}>{w.title} · {w.channel} · {w.id}</option>)}</select></label>
    {source&&grant&&<label>授权目标 <select value={target} disabled={busy} onChange={e=>{setTarget(e.target.value);loadVisit();setChosen([]);setAutomatic([]);}}>
      <option value="">未绑定</option>{targets.map(w=><option key={w.id} value={w.id}>{w.title} · {w.channel} · {w.id}</option>)}</select></label>}
    </div>
    {source && grant && origin?.channel === 'web' &&
      <p>网页私聊只能绑定同一人的 QQ 私聊，更换目标后需重新勾选。</p>}
    {source && !grant && !note && <p role="status">正在读取窗口权限…</p>}
    {daily && grant && <details key={source} open={grant.revision > 0}>
      <summary>{cross?'向本人已绑定的 QQ 发消息':'当前私聊的操作限制'}</summary>
      <fieldset className="qq-daily-grants">
      <legend>{cross?'仅限本人已验证的目标私聊':'仅限本轮、本窗口'}</legend>
      {dailyTools.filter(t=>!cross||t.id===send.id).map(({id,label}) => <label key={id}>{label}
        <select disabled={busy} value={automatic.includes(id) ? 'auto' : chosen.includes(id) ? 'ask' : 'off'}
          onChange={event => changeMode(id,event.target.value)}>
          <option value="off">禁止使用</option>
          <option value="ask">每次确认</option>
          <option value="auto" disabled={id === recall.id && !automatic.includes(send.id)}>允许自主使用</option>
        </select>
      </label>)}
      <small>{destination?.channel === 'qqbot'
        ? '发送受官方回复时限和次数限制，仅能撤回两分钟内本人发送且有回执的消息，以 QQ 确认为准。'
        : '仅能撤回本轮工具发出且有回执的消息。'}普通回复不受影响。</small>
    </fieldset></details>}
    {group && grant && <div className="qq-visit">
      <ChoiceRow label="独处时浏览本群" options={['关闭', '允许']} value={opensLists}
        disabled={busy || !hasListing(chosen)} onChange={setVisits}
        hint={hasListing(chosen)
          ? `无人发消息时，她也能自己选择查看${lists}。仅查看列表，不下载、不发言。`
          : '先在下方勾选「浏览群相册」或「浏览根目录」。取消最后一项后，保存会同时关闭独处浏览。'} />
      {opensLists && <>
        <label>她选择本群时看到的称呼
          <input value={visitLabel} maxLength={60} placeholder="例如，周末影社" disabled={busy}
            onChange={e=>setVisitLabel(e.target.value)} required aria-invalid={missingLabel} />
        </label>
        {missingLabel && <small>请填写一个方便她辨认的称呼。这个称呼不会发送到群里。</small>}
        {overview.autonomous_life_enabled === false &&
          <small>当前未开启自主生活。保存授权后，她仍需等自主生活开启才能浏览。</small>}
      </>}
    </div>}
    <QQCapabilityCatalog key={destination?.channel ?? 'all'} catalog={rows} grant={grant}
      chosen={chosen} disabled={!destination || busy}
      onChange={(id, checked) => {
        const next = checked ? [...new Set([...chosen, id])] : chosen.filter(k => k !== id);
        if (!hasListing(next)) setVisits(false);
        setChosen(next);
      }}/>
    {grant && (!daily || !sameSelection(chosen, grant.tools) ||
      !sameSelection(automatic, grant.automatic ?? [])) && <div className="qq-capabilities__save">
      <small>授权版本 {grant.revision}</small>
      <button type="button" className="button button--primary" disabled={busy||missingLabel||(!destination&&chosen.length>0)}
        onClick={()=>void save()}>保存 {chosen.length} 项授权</button>
    </div>}
    </>}
    </section>
    {overview && <div className="qq-capabilities__activity">
      <section className="qq-receipts">
        <h2><LogsIcon /> 最近操作</h2>
        {!overview.operations.length ? <p className="qq-receipts__empty">暂无操作记录</p> :
          <ul className="qq-receipts__list">{overview.operations.map(o => (
            <li key={o.id}>
              <button disabled={busy} type="button" aria-expanded={detail?.id === o.id} onClick={() => {
                if (detail?.id === o.id) setDetail(null);
                else void view(o.id);
              }}>
                <span>{privateTools.find(tool => tool.id === o.tool_id)?.label ?? o.tool_id}</span>
                <small>{label(o.state)}</small>
              </button>
            </li>
          ))}</ul>}
    {detail&&<section aria-label="操作详情"><p>{detail.tool_id} · {label(detail.state)}。{detail.summary}</p>
      <p>来源 {detail.window_id} → 目标 {detail.target_window_id}。回执 {detail.evidence_type||'暂无'} {detail.evidence_ref||''}</p>
      {detail.state==='awaiting_confirmation'&&detail.arguments&&<>
        <p>核对以下目标、内容和动作后才确认。确认可能联系外部人员或改变账号状态。</p>
        <pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{JSON.stringify(detail.arguments,null,2)}</pre>
        <ul>{Object.entries(detail.objects||{}).map(([key,text])=><li key={key}>{text}</li>)}</ul>
        <button type="button" className="button" disabled={busy || !detail.can_confirm} onClick={()=>void decide('confirm')}>确认这次操作</button>
        <button type="button" className="button" disabled={busy} onClick={()=>void decide('cancel')}>取消这次操作</button></>}
      <ol>{detail.receipts?.map((r,i)=><li key={i}>{r.observed_at} {label(r.state)} {r.evidence_type} {r.evidence_ref}</li>)}</ol></section>}
      </section>
      <QQDeviceGrantPanel windows={overview.windows} operation={detail} onRefresh={()=>void refresh()} />
    </div>}
    </section>;
}
