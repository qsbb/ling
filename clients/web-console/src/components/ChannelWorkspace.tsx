import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { ExtensionsIcon } from './Icons';
import { linkState, transports, UniversalPanel, useUniversal } from './UniversalPanel';
import { api } from '../api';
import { describeConnectorStatus } from '../connectors/model';
import { savedOneBot } from '../connectors/onebot';
import type { DesktopDevice } from '../desktop';
import { explainError } from '../errors';
import { navigate, useLocationHref } from '../route';
import type { ConnectorInstance, ConnectorsResponse, ConnectorView } from '../types';
import { connectorViewOf, CreateInstanceForm, DEFAULT_INSTANCE_ID, instanceFormKey } from './ConnectorInstances';
import { GroupIntakePanel, GroupNotice, groupStage, participationLabel, RefreshGroupIntake, useIntake, useProgressRefresh } from './GroupIntakePanel';
import { ArrowLeftIcon, ChatIcon, ChevronIcon, DesktopIcon, LiveIcon, PlusIcon, RefreshIcon, SlidersIcon } from './Icons';
import { LiveRoomsPanel, type useLiveRooms } from './LiveRooms';
import { messagesPath } from './system/common';

export type ChannelArea = 'connections' | 'access' | 'stickers' | 'tools';
interface Props {
  body: ConnectorsResponse;
  rooms: ReturnType<typeof useLiveRooms>;
  area: ChannelArea;
  embedded: boolean;
  onBack: () => void;
  onView: (scope: string, instance: string, view: ConnectorView | null) => void;
  views: Record<string, ConnectorView>;
  renderFields: (view: ConnectorView, id: string, enabled: boolean, implicit: boolean) => ReactNode;
  renderAccess: () => ReactNode;
  saving: boolean;
  reload: () => Promise<void>;
}
type Account = Pick<ConnectorInstance, 'scope' | 'instance_id' | 'enabled' | 'display_name' | 'deletable'> & { implicit?: boolean };
type Screen = {task:'list'} | {task:'add'; scope?: string} | {task:'room' | 'universal'; id: string} |
  {task:'edit' | 'intake'; key: string};
const label = { onebot: 'QQ · OneBot', qqbot: 'QQ 官方机器人' } as Record<string, string>;
const heading = { access: '单个账号的权限', stickers: '表情包自动采集', tools: '按账号设置' };
const keyOf = (a: Account) => instanceFormKey(a.scope, a.instance_id);
const platform = (scope: string) => label[scope] ?? scope;

function Item({ name, detail, status, ok, icon, open, children }: {
  name: string; detail: string; status: string; ok: boolean; icon: ReactNode; open: () => void; children?: ReactNode;
}) {
  return <article className="ch-item">
    <button className="ch-row" onClick={open} aria-label={`${name} · 连接设置`}>
      <span className={`ch-icon ${ok ? 'is-green' : ''}`}>{icon}</span>
      <span className="ch-name"><strong>{name}</strong><small>{detail}</small></span>
      <span className={`ch-state ${ok ? 'is-online' : ''}`}>{status}</span><SlidersIcon size={17}/>
    </button>
    {children}
  </article>;
}

function AccountActions({ account, saved, saving, generation }: {
  account: Account; saved: (removed: boolean) => void; saving: boolean; generation?: number;
}) {
  const {scope, instance_id: id, enabled, deletable, display_name: name} = account;
  const [operation, set] = useState<'name' | 'enable' | 'remove'>();
  const [draft, edit] = useState(name);
  const [busy, lock] = useState(false);
  const [error, fail] = useState('');
  async function apply() {
    if (!operation || saving || busy) return;
    lock(true); fail('');
    try {
      if (operation === 'name') await api.renameConnectorInstance(scope, id, draft.trim());
      else if (operation === 'enable') await api.setConnectorInstanceEnabled(scope, id, !enabled, generation);
      else await api.deleteConnectorInstance(scope, id, generation);
      set(undefined); saved(operation === 'remove');
    } catch (e) { fail(explainError(e).reason); }
    finally { lock(false); }
  }
  const toggle = enabled ? '停用连接' : '启用连接';
  return <details className="ch-steps ch-part">
    <summary>更多操作</summary>
    {!operation ? <div className="ch-actions">
      <button className="ch-text" onClick={() => {edit(name); set('name');}}>修改名称</button>
      <button className="ch-text" onClick={() => set('enable')}>{toggle}</button>
      {deletable && <button className="ch-text danger" onClick={() => set('remove')}>删除连接</button>}
    </div> : <form onSubmit={e => { e.preventDefault(); void apply(); }}>
      {operation === 'name' ? <input maxLength={64} className="connector-input" aria-label="账号名称"
        value={draft} onChange={e => edit(e.target.value)} /> :
        <p>{operation === 'remove' ? '该连接将停止运行并从列表移除，历史修订记录保留。'
          : enabled ? '此账号将停止收发消息，已保存的配置不变。' : '将按已保存的配置启动这条连接。'}</p>}
      {error && <p role="alert">{error}</p>}
      <div className="ch-actions">
        <button className="ch-text" type="button" disabled={busy} onClick={() => {set(undefined); fail('');}}>取消</button>
        <button className="ch-button" disabled={busy || saving || (operation === 'name' && (!draft.trim() || draft.trim() === name))}>
          {busy ? '执行中…' : operation === 'name' ? '保存名称' : operation === 'enable' ? '确认' + toggle : '确认删除'}</button>
      </div>
    </form>}
  </details>;
}

function WithGroupIntake({id, open, children}: {id:string; open:()=>void; children:ReactNode}) {
  const {state, error, refresh} = useIntake(id);
  useProgressRefresh(state?.intake?.state, refresh);
  function link() {
    if (error) return <button className="ch-text" onClick={() => void refresh()}>无法核对群消息，重新检查</button>;
    if (!state || (!state.epoch && !state.enabled && !state.participation)) return null;
    const stage = state.intake?.state;
    const status = stage === 'paused' ? '已暂停' : stage === 'locked' ? '部署方已停用'
      : stage ? groupStage[stage] : state.mode === 'paused_bound' ? '已暂停' : !state.epoch ? '核对接收账号' : '查看状态';
    return <button className="ch-link" onClick={open}><span>群消息接收</span>
      <small>{participationLabel(state) || status}</small><ChevronIcon size={15}/></button>;
  }
  return <RefreshGroupIntake.Provider value={refresh}>{link()}{children}</RefreshGroupIntake.Provider>;
}

export function ChannelWorkspace({ body, rooms, area, embedded, onBack, onView, views, renderFields,
  renderAccess, saving, reload }: Props) {
  const home = area === 'connections';
  const href = useLocationHref();
  const params = new URLSearchParams(href.split('?')[1]);
  const target = params.get('intake');
  const [screen, show] = useState<Screen>(() => target && home
    ? {task:'intake', key:instanceFormKey('onebot',target)} : {task:'list'});
  useEffect(() => {
    if (target && home) show({task:'intake', key:instanceFormKey('onebot', target)});
  }, [target, home]);
  const [accounts, assign] = useState<Account[]>();
  const [issues, report] = useState<string[]>([]);
  const [failed, mark] = useState<string[]>([]);
  const [device, pair] = useState<DesktopDevice | null>();
  const [deviceFailed, setDeviceFailed] = useState(false);
  const [selection, select] = useState('');
  const [revision, tick] = useState(0);
  const links = useUniversal(home && body.can_edit, revision, screen.task==='universal');
  const devices = links.data?.instances ?? [];
  const root = useRef<HTMLDivElement>(null);
  const position = useRef(0);
  const pendingMove = useRef<Screen | null>(null);
  const move = (next: Screen) => {
    const parent = root.current?.closest('.page') ?? document.scrollingElement;
    if (parent && screen.task === 'list') position.current = parent.scrollTop;
    pendingMove.current = next;
    show(next);
  };
  // 在切换完成时同步定位，下一帧用户可能已经选中了新页面上的控件。
  useLayoutEffect(() => {
    if (pendingMove.current !== screen) return;
    pendingMove.current = null;
    const parent = root.current?.closest('.page') ?? document.scrollingElement;
    if (parent) parent.scrollTop = screen.task === 'list' ? position.current : 0;
    root.current?.focus({preventScroll:true});
  }, [screen]);
  const back = () => {
    if (target) navigate('/extensions', {replace:true});
    move({task:'list'});
  };
  const refresh = useCallback(() => { tick(r => r + 1); void reload(); }, [reload]);
  useEffect(() => {
    let stale = false;
    const failures: string[] = [];
    const scopes = body.connectors.filter(view => area !== 'stickers' || view.id === 'onebot');
    async function list(view: ConnectorView): Promise<Account[]> {
      const scope = view.id;
      let rows: Account[] = [];
      try {
        const response = await api.connectorInstances(scope);
        if (response.scope !== scope) throw new Error();
        rows = response.items.filter(row => row.scope === scope && !row.deleted_at);
      } catch { failures.push(platform(scope)); }
      // A deployment can supply credentials before the first settings write materializes a row.
      if ((view.configured || (target === DEFAULT_INSTANCE_ID && scope === 'onebot')) && !rows.some(row => row.instance_id === DEFAULT_INSTANCE_ID)) {
        rows.unshift({scope, instance_id: DEFAULT_INSTANCE_ID, display_name: view.label, enabled:view.enabled,
          implicit:true, deletable:false});
      }
      return rows;
    }
    void Promise.all(scopes.map(list)).then(groups => {
      if (stale) return;
      const rows = groups.flat();
      assign(rows); report(failures); mark([]);
      const ids = new Set(rows.map(a => a.instance_id));
      for (const id of ids) {
        if (id === DEFAULT_INSTANCE_ID) continue;
        void api.connectors(id).catch(() => null).then(details => {
          if (stale) return;
          for (const account of rows.filter(a => a.instance_id === id)) {
            const scope = account.scope;
            const view = details?.instances?.[scope] === id ? connectorViewOf(details, scope) : null;
            if (!view) mark(previous => [...previous, keyOf(account)]);
            onView(scope, id, view);
          }
        });
      }
    });
    return () => {stale = true;};
  }, [area, body, onView, revision, target]);
  useEffect(() => {
    if (!home) return;
    const controller = new AbortController();
    void api.desktopStatus(controller.signal).then(result => {
      if (!controller.signal.aborted) { pair(result.device); setDeviceFailed(false); }
    }).catch(() => { if (!controller.signal.aborted) { pair(null); setDeviceFailed(true); } });
    return () => controller.abort();
  }, [home, revision]);
  const viewOf = (row: Account) => row.instance_id === DEFAULT_INSTANCE_ID
    ? body.connectors.find(item => item.id === row.scope) : views[keyOf(row)];
  const selected = 'key' in screen ? accounts?.find(a => keyOf(a) === screen.key)
    : accounts?.find(a => keyOf(a) === selection || (!selection && a.instance_id === params.get('account'))) ?? accounts?.[0];
  const fields = (row: Account) => {
    const view = viewOf(row);
    return failed.includes(keyOf(row)) ? <button className="ch-text" onClick={refresh}>无法核对账号配置，重新读取</button>
      : view ? renderFields(view, row.instance_id, row.enabled, !!row.implicit) : <p>正在读取配置…</p>;
  };
  const notice = issues.length ? <div className="ch-note" role="alert">无法读取{issues.join('、')}的账号。
    <button className="ch-text" onClick={refresh}>重试</button></div> : null;
  if (!home) return <section className="channels ch-options">
    {area === 'access' && renderAccess()}
    {notice}
    {selected && <div className="ch-panel">
      <header className="ch-option-title"><h3>{heading[area]}</h3>
        {accounts && accounts.length > 1 ? <select aria-label="选择连接" className="connector-input"
          value={keyOf(selected)} disabled={saving} onChange={e => select(e.target.value)}>
          {accounts.map(row => <option key={keyOf(row)} value={keyOf(row)}>{row.display_name} · {platform(row.scope)}</option>)}
        </select> : <small>{selected.display_name} · {platform(selected.scope)}</small>}</header>
      {fields(selected)}
    </div>}
    {!selected && accounts && (area === 'tools' || area === 'stickers') && !issues.length && (
      <div className="ch-panel">
        <p>{area === 'stickers' ? '还没有可自动采集表情包的 OneBot 账号。' : '暂无支持这些消息工具的账号。'}</p>
        <button type="button" className="ch-text" onClick={() => navigate('/extensions')}>接入账号 →</button>
      </div>
    )}
  </section>;

  const adding = screen.task === 'add';
  const supportsTransport = body.connectors.some(view => savedOneBot(view));
  const listing = screen.task === 'list';
  const roomList = rooms.connectors ?? [];
  const empty = !accounts?.length && !roomList.length && !device && !devices.length;
  const connect = <button className="ch-button" onClick={() => move({task:'add'})}><PlusIcon size={16}/>接入</button>;
  const inner = <div className="channels" ref={root} tabIndex={-1}>
    <header className="ch-title">
      {!listing && <button className="ch-plain" aria-label="返回连接列表" disabled={saving} onClick={back}><ArrowLeftIcon size={17}/></button>}
      {listing && <button className="ch-plain" aria-label="返回系统" onClick={onBack}><ArrowLeftIcon size={17}/></button>}
      <h2 className="page__title">{listing ? '渠道与设备' : adding ? '接入新账号或设备' : screen.task==='universal' ? '通用接入器' : screen.task === 'room' ?
        '直播间连接' : (selected?.display_name ?? '账号') + (screen.task === 'intake' ? ' · 群消息' : ' · 连接设置')}</h2>
      {listing && <>
        <button className="ch-icon-button" title="刷新连接状态" aria-label="刷新连接状态" onClick={() => {refresh(); rooms.reload();}}><RefreshIcon size={16}/></button>
        {body.can_edit && !empty && connect}
      </>}
    </header>
    {notice}
    {links.error && <div className="ch-note" role="alert">{links.error}<button className="ch-text" onClick={refresh}>刷新</button></div>}
    {screen.task==='universal' && <UniversalPanel key={screen.id} id={screen.id} links={links}
      open={id=>move({task:'universal',id})} back={back}/>}
    {listing && <>
      {!accounts ? <p>正在读取连接…</p> : empty ? <div className="ch-panel ch-empty"><p>还没有接入账号或设备</p>{body.can_edit && connect}</div> :
        <div className="ch-panel ch-list">
          {accounts.map(row => {
            const view = viewOf(row);
            const status = view && describeConnectorStatus(view.status, view.status_reason);
            const transport = view && savedOneBot(view);
            const detail = transport ? platform(row.scope) + ' · ' + transport.label
              : row.scope === 'onebot' && view?.status_reason?.includes('ws_server') ? 'QQ · OneBot · 反向连接' : platform(row.scope);
            return <Item key={keyOf(row)} name={row.display_name} detail={detail} icon={<ChatIcon size={18}/>}
              status={!row.enabled ? '已停用' : failed.includes(keyOf(row)) ? '待检查' : status?.label ?? '读取中'}
              ok={row.enabled && status?.tone === 'ok'} open={() => move({task:'edit', key:keyOf(row)})}>
              {row.enabled && row.scope === 'onebot' && body.can_edit &&
                <GroupNotice key={revision} instance={row.instance_id} open={() => move({task:'intake', key:keyOf(row)})}/>}
            </Item>;
          })}
          {roomList.map(room => <Item key={'live:'+room.id} name={room.display_name} detail={room.feature === 'bilibili' ? '哔哩哔哩 · 直播间' : '自定义 HTTP'}
            icon={<LiveIcon size={18}/>} status={room.enabled ? '已启用' : '已停用'} ok={false}
            open={() => move({task:'room', id:room.id})}/>)}
          {devices.map(row=><Item key={'uc:'+row.id} name={row.name} detail={'通用 · '+transports[row.transport]}
            icon={<ExtensionsIcon size={18}/>} ok={row.ready} status={linkState(row)}
            open={()=>move({task:'universal',id:row.id})}/>)}
          {device && <Item name={device.name} detail="电脑配对" icon={<DesktopIcon size={18}/>} ok={device.state === 'ready'}
            status={device.state === 'ready' ? '在线' : device.state === 'offline' ? '离线' : '不可用'}
            open={() => navigate('/extensions?tab=devices')}/>}
        </div>}
      {deviceFailed && <div className="ch-note">无法读取电脑配对状态<button className="ch-text" onClick={refresh}>重试</button></div>}
      {rooms.error && <div className="ch-note">无法读取直播间连接<button className="ch-text" onClick={rooms.reload}>重试</button></div>}
      <button className="ch-text" onClick={() => navigate(messagesPath)}>查看所有渠道的消息 →</button>
    </>}
    {adding && <div className="ch-panel">
      {!screen.scope ? <>
        {body.connectors.map(item => <button key={item.id} className="ch-link" onClick={() => move({task:'add',scope:item.id})}>
          <ChatIcon size={17}/>{platform(item.id)}<ChevronIcon size={15}/></button>)}
        <button className="ch-link" onClick={() => move({task:'room',id:''})}><LiveIcon size={17}/>直播间<ChevronIcon size={15}/></button>
        <button className="ch-link" onClick={() => navigate('/extensions?tab=devices')}><DesktopIcon size={17}/>电脑配对<ChevronIcon size={15}/></button>
        <button className="ch-link" onClick={()=>move({task:'universal',id:''})}><ExtensionsIcon size={17}/>通用接入器<ChevronIcon size={15}/></button>
      </> : <>
        <h3>{platform(screen.scope)}</h3>
        {screen.scope === 'onebot' && supportsTransport && <p>为这个 QQ 号创建一条连接。下一步选择接法，保存后再启用。</p>}
        <CreateInstanceForm scope={screen.scope} busy={saving} startDisabled={screen.scope === 'onebot' && supportsTransport} onCreated={item => {
          assign(prev => [...(prev ?? []), item]); refresh(); move({task:'edit', key:keyOf(item)});
        }}/>
        <button className="ch-text" onClick={() => show({task:'add'})}>重选平台</button>
      </>}
    </div>}
    {screen.task === 'room' && <div className="ch-panel">
      <LiveRoomsPanel initialId={screen.id} connectors={rooms.connectors} onReload={rooms.reload}/>
    </div>}
    {'key' in screen && (!selected ? <p>{accounts ? '找不到这条连接，请返回列表重新选择。' : '正在读取连接…'}</p>
      : screen.task === 'intake' ? <GroupIntakePanel key={screen.key} instance={selected.instance_id} back={back}/> :
        <div className="ch-panel" key={screen.key}>
          <header className="ch-option-title"><h3>{platform(selected.scope)}</h3><small>{selected.instance_id}</small></header>
          {selected.enabled && selected.scope === 'onebot'
            ? <WithGroupIntake id={selected.instance_id} open={() => move({task:'intake',key:screen.key})}>
                {fields(selected)}
              </WithGroupIntake>
            : fields(selected)}
          {selected.scope === 'onebot' && <button className="ch-link ch-part"
            onClick={() => navigate(messagesPath + '&onebot=' + encodeURIComponent(selected.instance_id))}>排查这条连接的消息 <ChevronIcon size={15}/></button>}
          {!selected.implicit && body.can_edit && <AccountActions account={selected}
            saving={saving || !viewOf(selected) || failed.includes(screen.key)}
            generation={selected.scope === 'onebot' && supportsTransport ? viewOf(selected)?.generation : undefined}
            saved={removed => {refresh(); if (removed) back();}}/>}
        </div>)}
  </div>;
  return embedded ? inner : <section className="page settings-view">{inner}</section>;
}
