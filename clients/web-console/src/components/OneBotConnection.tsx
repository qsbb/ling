import { useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { api } from '../api';
import { copyPlainText } from '../clipboard';
import { connectorFieldKey, formatAsOf } from '../connectors/model';
import {
  ACCOUNT, LISTENER, napcatAddress, oneBotPlan, TRANSPORT, type SavedOneBot,
} from '../connectors/onebot';
import type { ConnectorField, ConnectorView, OneBotCheck, OneBotTransport } from '../types';
import type { ConnectorFormProps } from './ConnectorsPage';
import { RefreshGroupIntake } from './GroupIntakePanel';
import { RefreshIcon } from './Icons';
import { OneBotHandover } from './OneBotHandover';
import { QQIdentity } from './QQIdentity';

function NapCatTarget({ saved, id }: { saved: SavedOneBot; id: string }) {
  const dedicated = saved.mode === 'reverse_ws' && saved.listener === 'dedicated';
  const http = saved.mode === 'http';
  const [base, edit] = useState(() => !dedicated && napcatAddress(location.origin, id, saved) ? location.origin : '');
  const [copied, setCopied] = useState<string | null>(null);
  const address = napcatAddress(base, id, saved);
  const [editing, setEditing] = useState(!address);
  return <section className="ob-target">
    <strong>{http ? 'NapCat 的 HTTP 客户端上报地址' : 'NapCat 的 WebSocket 客户端地址'}</strong>
    {address && <div className="ob-url">
      <code>{address}</code>
      <button type="button" className="ch-plain" onClick={async () => {
        setCopied(await copyPlainText(address) ? address : '');
      }}>{copied === address ? '已复制' : '复制地址'}</button>
    </div>}
    {copied === '' && <p role="alert">复制失败，请选中上方地址手动复制。</p>}
    <details className="ch-steps" open={editing} onToggle={event => setEditing(event.currentTarget.open)}>
      <summary>{address ? '修改对外地址' : '填写 NapCat 能访问的地址'}</summary>
      <p>{dedicated ? '请核对独立监听端口 ' + saved.port + ' 对应的对外端口。'
        : '使用 Ling 对外的协议、主机、端口和可选路径前缀。'}只用于生成地址，请勿包含账号、令牌或查询参数。</p>
      <input className="connector-input" aria-label="Ling 对外地址" autoComplete="off" spellCheck={false} value={base}
        placeholder={dedicated ? 'http://192.0.2.10:6799' : 'https://ling.example.org'}
        onChange={event => {edit(event.target.value); setCopied(null);}}/>
      {!!base && !address && <p role="alert">请输入可达的 http:// 或 https:// 地址，不能使用回环或通配地址。</p>}
    </details>
  </section>;
}

const phases: Record<OneBotTransport['phase'], string> = {
  disabled: '已停用', listening: '等待 NapCat 连入', dialing: '正在连接 NapCat', verifying: '正在核对登录账号',
  awaiting_owner: '待所有者确认登录账号', ready: '连接就绪', disconnected: '连接已断开', blocked: '已暂停收发',
};
const workerLabels: Record<OneBotTransport['worker'], string> = {
  ready: '已就绪', unconfirmed: '尚未确认', disconnected: '连接中断', incompatible: '版本不兼容',
};
const problems: Record<string, string> = {
  account_mismatch: '请让 NapCat 登录原账号。换号请创建新连接。',
  account_offline: '请先在 NapCat 登录该账号。',
  connection_lost: '请检查网络和 NapCat 的自动重连设置。',
  event_queue_full: '待处理事件过多，请检查服务负载和消息排查记录。',
  frame_too_large: '平台返回的数据过大，请检查消息大小。',
  login_failed: '登录查询失败，请确认连接支持通用 WebSocket 接口。',
  role_unsupported: '此连接仅支持部分功能，请改用通用 WebSocket 接口。',
};
function statusTitle(state: OneBotTransport, saved: SavedOneBot, httpReceived: number) {
  if (state.identity === 'mismatch') return '登录账号不符，已暂停收发';
  if (state.phase === 'disabled' || state.phase === 'blocked') return phases[state.phase];
  if (state.mode === 'http' || (state.mode === 'legacy' && !saved.port && !saved.forwardSet)) {
    return (state.http_received ?? httpReceived) > 0 ? '已收到 HTTP 上报' : '暂无 HTTP 上报记录';
  }
  if (state.phase !== 'ready') return phases[state.phase] ?? '连接状态未知';
  if (state.mode === 'legacy') return 'WebSocket 已连入';
  if (state.identity !== 'matched') return '尚未核对登录账号';
  if (state.actions.read_probe !== 'ok') return '已连入，尚未确认能调用接口';
  if (!state.inbound.last_private_at && !state.inbound.last_group_at) return '账号已核对，等待第一条新消息';
  return '账号已核对，已收到新消息';
}

function TransportStatus({ saved, id, generation, httpReceived, clean, onConfirm }: {
  saved: SavedOneBot; id: string; generation: number; httpReceived: number; clean: boolean;
  onConfirm: (account: string) => void;
}) {
  const [state, setState] = useState<OneBotTransport>();
  const [revision, refresh] = useState(0);
  const [error, fail] = useState('');
  const [pending, setPending] = useState(true);
  const refreshIntake = useContext(RefreshGroupIntake);
  const lastConnection = useRef('');
  const manual = useRef(false);
  useEffect(() => {
    const controller = new AbortController();
    setPending(true);
    void api.onebotTransport(id, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      if (result.instance_id !== id || result.generation !== generation || result.mode !== saved.mode ||
        (saved.mode === 'reverse_ws' && result.listener !== saved.listener) || !result.inbound || !result.actions) {
        setState(undefined); fail('无法核对当前配置，请返回连接列表刷新。'); return;
      }
      setState(result); fail('');
      const connection = JSON.stringify([id, generation, result.phase, result.identity, result.account_id, result.worker]);
      if (manual.current || lastConnection.current !== connection) {
        manual.current = false;
        lastConnection.current = connection;
        refreshIntake?.();
      }
    }).catch(() => {
      if (!controller.signal.aborted) { setState(undefined); fail('暂时无法读取连接状态。'); }
    }).finally(() => { if (!controller.signal.aborted) setPending(false); });
    return () => controller.abort();
  }, [id, generation, revision, saved.mode, saved.listener, refreshIntake]);
  useEffect(() => {
    if (pending || !state || state.phase === 'disabled' || state.phase === 'blocked') return;
    const timer = window.setTimeout(() => refresh(n => n + 1), state.phase === 'ready' ? 15000 : 5000);
    return () => window.clearTimeout(timer);
  }, [state, pending]);
  const probe = state?.actions.read_probe;
  const account = state?.account_id;
  const canBind = clean && !saved.account && state?.phase === 'awaiting_owner' &&
    state.identity === 'pending' && probe === 'ok' && account && /^\d+$/.test(account);
  const singleSocket = saved.mode === 'reverse_ws' || saved.mode === 'forward_ws';
  return <section className="ob-status">
    <div className="ob-heading">
      <strong role="status">{error || (state ? statusTitle(state, saved, httpReceived) : '正在读取连接状态…')}</strong>
      <button type="button" className="ch-text" disabled={pending} onClick={() => { manual.current = true; refresh(n => n + 1); }}>
        <RefreshIcon/> 检查连接
      </button>
    </div>
    {state && <>
      {state.reason && problems[state.reason] && <p role="alert">{problems[state.reason]}</p>}
      {canBind && <div className="ch-note ob-confirm">
        <div>确认这是要绑定的机器人后，填入并保存 QQ 号。群消息权限保持原样。</div>
        <button type="button" className="ch-plain" disabled={pending} onClick={() => onConfirm(account)}>使用 QQ {account}</button>
      </div>}
      {singleSocket && <dl className="ob-evidence">
        <div><dt>登录账号</dt><dd>{account || '未知'} · {{ matched:'已核对', pending:'待确认', mismatch:'不符', unverified:'未核对' }[state.identity]}</dd></div>
        <div><dt>只读调用</dt><dd>{probe === 'ok' ? '已响应' : probe === 'failed' ? '调用失败' : '尚未确认'}</dd></div>
        <div><dt>私聊事件</dt><dd>{state.inbound.last_private_at ? formatAsOf(state.inbound.last_private_at) : '暂无新事件'}</dd></div>
        <div><dt>群聊事件</dt><dd>{state.inbound.last_group_at ? formatAsOf(state.inbound.last_group_at) : '暂无新事件'}</dd></div>
        <div><dt>后台联系</dt><dd>{workerLabels[state.worker] ?? '尚未确认'}</dd></div>
        <div><dt>发送回执</dt><dd>{state.actions.last_confirmed_send_at ? formatAsOf(state.actions.last_confirmed_send_at) : '尚无发送回执'}</dd></div>
      </dl>}
      {saved.mode === 'legacy' && saved.port && <p>接收事件使用独立端口 {saved.port}，调用接口使用原 HTTP 服务器。</p>}
      {clean && state.phase !== 'disabled' && (saved.mode === 'reverse_ws' || saved.mode === 'http') &&
        <NapCatTarget saved={saved} id={id}/>}
    </>}
  </section>;
}

function Migration({ id, saved, plan, generation, form }: {
  id: string; saved: SavedOneBot; plan: ReturnType<typeof oneBotPlan>; generation: number; form: ConnectorFormProps;
}) {
  const [busy, lock] = useState(false);
  const [error, fail] = useState('');
  const [checked, setChecked] = useState<OneBotCheck>();
  const { mode, listener, change } = plan;
  useEffect(() => {
    if (!checked?.expires_in) return;
    const timer = window.setTimeout(() => {
      setChecked(undefined); fail('检查已过期，请重新检查。');
    }, checked.expires_in * 1000);
    return () => window.clearTimeout(timer);
  }, [checked]);
  async function check() {
    if (busy || (mode !== 'reverse_ws' && mode !== 'forward_ws')) return;
    if (form.notice) form.onEdit(TRANSPORT, {kind:'text', value:mode});
    lock(true); fail(''); setChecked(undefined);
    try {
      const result = await api.checkOnebotMigration(id, mode, listener, generation);
      if (result.instance_id !== id || result.generation !== generation) {
        fail('无法核对实例或配置版本，请刷新后再检查。');
      } else if (!result.ok || !result.transport_check_id || !result.account_id || !/^\d+$/.test(result.account_id)) {
        fail(result.reason || '未通过检查。请核对原 WS 连接、HTTP 服务和后台服务，保持原接法。');
      } else if (!result.expires_in || result.expires_in <= 0) {
        fail('检查已过期，请重新检查。');
      } else if (saved.account !== result.account_id) {
        fail('登录账号与已保存的 QQ 号不符，不能切换。');
      } else setChecked(result);
    } catch { fail('暂时无法完成检查，未切换接法。请检查连接后重试。'); }
    finally { lock(false); }
  }
  function confirm() {
    if (!checked?.transport_check_id || !checked.account_id || form.saving || form.saveDisabled) return;
    setChecked(undefined);
    form.onSave({ change: { ...change, transport_check_id: checked.transport_check_id } });
  }
  return <div className="ob-migration">
    <p>{mode === 'reverse_ws' ? '保留原独立端口 ' + saved.port + ' 和客户端地址。' : '保留原 WebSocket 服务器地址。'}
      {!checked && '先检查现有连接能否同时收发，不发送测试消息。'}</p>
    {error && <p role="alert">{error}</p>}
    {checked && <p role="status">已核对 QQ {checked.account_id}。切换时可能短暂断线，Ling 将停用其他入口和 HTTP 调用。
      请先保留 NapCat 的 HTTP 服务，等实际收发验证通过并确认其他应用无需共用再关闭。</p>}
    <div className="ch-actions">
      <button type="button" className="ch-text" disabled={form.saving}
        onClick={() => form.onEdit(TRANSPORT, {kind:'text', value:saved.mode})}>取消切换</button>
      {checked
        ? <button type="button" className="ch-button" disabled={form.saving || form.saveDisabled} onClick={confirm}>确认切换为单连接</button>
        : <button type="button" className="ch-button" disabled={busy || form.saving || form.saveDisabled} onClick={() => void check()}>
            {busy ? '正在检查…' : form.saving ? '正在切换…' : '检查能否改为单连接'}
          </button>}
    </div>
  </div>;
}

export function OneBotConnection({ connector, saved, instanceId, enabled, form, renderField, notice }: {
  connector: ConnectorView; saved: SavedOneBot; instanceId: string; enabled: boolean;
  form: ConnectorFormProps; renderField: (field: ConnectorField) => ReactNode; notice: ReactNode;
}) {
  const plan = oneBotPlan(connector, saved, form, enabled);
  const { mode, listener, fresh, dirty, change, main, advanced, switching, migrating, restoring } = plan;
  const { generation, editable } = connector;
  const disabled = !editable || form.saving || form.saveDisabled;
  const reverse = mode === 'reverse_ws';
  const advancedInvalid = advanced.some(field => connectorFieldKey(field) === form.fieldError) || form.fieldError === LISTENER;
  const choose = (key: string, value: string) => form.onEdit(key, {kind:'text', value});
  const hasLegacySocket = enabled && saved.mode === 'legacy' && (saved.port || saved.forwardSet);
  const allowLegacy = !fresh && (saved.mode === 'legacy' || saved.httpSet);
  const fieldRow = (field: ConnectorField) => renderField(field.kind === 'secret' ? {...field, preview:null} : field);
  return <form className="connection-fields connector-form ob-connection" onSubmit={event => {
    event.preventDefault();
    if (!dirty || disabled || migrating) return;
    form.onSave({ change, enable: fresh });
  }}>
    {!fresh && <>
      <div className="ob-heading"><strong>当前接法</strong><span>{saved.label}{!enabled ? ' · 已停用' : ''}</span></div>
      {enabled && editable && <TransportStatus key={generation} saved={saved} id={instanceId} generation={generation}
        httpReceived={connector.runtime.http_received ?? 0} clean={!disabled && !dirty} onConfirm={account => choose(ACCOUNT, account)}/>}
      {enabled && editable && saved.account && <QQIdentity key={instanceId + generation + saved.account}
        instance={instanceId} receiver={saved.account} disabled={dirty || form.saving} />}
      {editable && saved.account && <OneBotHandover key={'switch-' + instanceId + generation + saved.account}
        instance={instanceId} receiver={saved.account} disabled={dirty || form.saving} />}
    </>}
    <div className="ob-options">
      <label className="connector-method">
        <span>连接方式</span>
        <select className="connector-input" value={mode} disabled={disabled}
          onChange={e => choose(TRANSPORT, e.target.value)}>
          <option value="reverse_ws" disabled={!!hasLegacySocket && !saved.port}>反向 WebSocket（推荐）</option>
          <option value="forward_ws" disabled={!!hasLegacySocket && !saved.forwardSet}>正向 WebSocket</option>
          <option value="http">HTTP 上报</option>
          {allowLegacy && <option value="legacy">兼容模式（原接法）</option>}
        </select>
      </label>
      {migrating ? <Migration key={generation + mode} id={instanceId} saved={saved} plan={plan} generation={generation} form={form}/>
        : restoring ? <p>请先开启原 NapCat HTTP 服务器。兼容模式将恢复原有入口并通过 HTTP 调用，切换时可能短暂断线。</p>
        : <>
          <p>{reverse ? '在 NapCat 只需一个 WebSocket 客户端。同一条连接收消息、调接口。'
            : mode === 'forward_ws' ? '在 NapCat 开启 WebSocket 服务器，填写通用连接地址。令牌请单独填写。'
            : mode === 'http' ? '在 NapCat 开启 HTTP 客户端上报事件，再开启 HTTP 服务器供 Ling 调用。'
            : '保留原有入口，通过 HTTP 调用接口。要改为单连接，请先选择已有的 WebSocket 接法。'}</p>
          {switching && !fresh && <p>保存后可能短暂断线，其他接法将停用，已保存的凭据仍保留。</p>}
          {switching && !fresh && (mode === 'forward_ws' || mode === 'http') &&
            <p>已绑定的群消息接收依赖反向连接，切换前请核对群接收设置。</p>}
          {reverse && !switching && saved.listener !== listener && <p>保存后请修改 NapCat 现有客户端的地址，无需新建第二条连接。</p>}
          <ul className="connector-fields">{main.map(fieldRow)}</ul>
          <details key={mode} className="connector-group" open={advancedInvalid || undefined}>
            <summary>高级设置与可选凭据</summary>
            {reverse && <label className="connector-method"><span>监听方式</span>
              <select className="connector-input" disabled={disabled} value={listener} onChange={e => choose(LISTENER, e.target.value)}>
                <option value="shared">共用 Ling Web 端口</option>
                <option value="dedicated">独立端口</option>
              </select>
            </label>}
            {reverse && listener === 'dedicated' && <p>跨设备使用时，请核对监听地址和对外端口映射。</p>}
            <ul className="connector-fields">{advanced.map(fieldRow)}</ul>
          </details>
        </>}
    </div>
    {notice}
    {editable && !migrating && <div className="ch-actions">
      {(dirty || form.clearKeys.length > 0) && <button type="button" className="ch-text" disabled={form.saving} onClick={form.onResetDraft}>撤销修改</button>}
      <button className="ch-button" data-testid="connector-onebot-save" disabled={!dirty || disabled}>
        {form.saving ? '保存中…' : fresh ? '保存并启用' : restoring ? '确认恢复兼容模式' : switching ? '确认切换' : '保存设置'}
      </button>
    </div>}
  </form>;
}
