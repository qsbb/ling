import { useCallback, useState } from 'react';
import { ApiError } from '../../api';
import { work } from '../../work';
import { parseChannelRef } from '../SessionSidebar';
import { label, platformName, toolName } from './assemblyLabels';
import { system, type WindowAssembly } from './client';
import { dateText, denied, DiagnosticNotice, useRead } from './common';
import './assembly.css';

const states = { candidate: '候选', conditional: '有条件', blocked: '不可用', unknown: '未知' };
const reasons = {
  archived: '窗口已归档', stop_unreadable: '无法读取急停状态', global_stop: '已全局急停',
  window_stop: '本窗口已急停', target_stop: '目标窗口已急停', tools_disabled: '对话工具已停用',
  model_unavailable: '对话模型配置不可用', model_disabled: '对话职责已停用',
  tool_protocol_unavailable: '接入协议不支持原生工具', registration_error: '工具登记缺失或冲突',
  not_model_callable: '未开放给模型调用', external_paused: '本窗口已暂停联网',
  group_scope: '群聊中不开放外部查询', sealed: '受密封模式限制', no_search_source: '没有可用的搜索来源',
  first_request: '需核对本轮首个请求的输入', video_unavailable: '视频理解不可用', video_reference: '本轮需要视频引用',
  memory_disabled: '记忆注入受限', shared_events_disabled: '未开放共同经历', shared_sources: '需要获准的群体来源',
  memory_request: '需结合本轮请求判断', records_on_request: '仅在明确要求时查阅原记录',
  memory_reference: '本轮需要记忆引用', conditions_unknown: '条件尚不明确', contact_unavailable: '联系已不可用',
  connectors_disabled: '本机未启用平台接入', origin_unknown: '缺少可信的来源实例', instance_disabled: '接入实例未启用',
  connector_unobserved: '本机未观测到接入器', account_unverified: '缺少账号或窗口依据', binding_changed: '绑定与原记录不符',
  platform_recheck: '调用时需核对平台、身份和目标', no_grant: '尚未授权渠道操作', group_delivery_disabled: '群聊回复已停用',
};
const platformCapabilities = { 'platform.reply': '回复通道', 'platform.actions': '渠道操作' };

// The owner-only picker returns private conversations without message previews or contact lookups.
async function windowChoices() {
  const rows = await work.windows();
  if (!Array.isArray(rows)) throw Error();
  const names = new Map<string, number>();
  return rows.map(({ window_id, title, channel }, index) => {
    if (typeof window_id !== 'string' || !window_id.trim() || typeof title !== 'string' || typeof channel !== 'string') {
      throw Error();
    }
    const heading = title.trim();
    const name = !heading || heading === window_id || parseChannelRef(heading)
      ? platformName(channel) : heading + ' · ' + platformName(channel);
    const count = (names.get(name) ?? 0) + 1;
    names.set(name, count);
    return { id: window_id, option: String(index), name: count === 1 ? name : '（' + count + '）' + name };
  });
}

function Count({ title, count, unit = '项' }: { title: string; count: number; unit?: string }) {
  const known = Number.isSafeInteger(count) && count >= 0;
  return <div><dt>{title}</dt><dd data-pending={known && count > 0}>{known ? count + ' ' + unit : '未知'}</dd></div>;
}

function Pending({ pending }: Pick<WindowAssembly, 'pending'>) {
  return <div className="assembly-pending">
    <div>
      <h3>投递结果未知</h3>
      <dl>
        <Count title="仍在核对期" count={pending?.delivery_uncertain} unit="段" />
        <Count title="已停止自动核对" count={pending?.delivery_expired} unit="段" />
      </dl>
    </div>
    <div>
      <h3>轮次与渠道操作</h3>
      <dl>
        <Count title="轮次核对" count={pending?.turn_checking} />
        <Count title="派发中或待回执" count={pending?.action_receipts} />
        <Count title="待确认或人工处理" count={pending?.action_confirmation} />
      </dl>
    </div>
  </div>;
}

function Capabilities({ capabilities }: Pick<WindowAssembly, 'capabilities'>) {
  return <section className="panel sys-detail" aria-label="能力与条件">
    <div className="sys-header">
      <h2>能力与条件</h2>
      <small>候选能力仍需在调用时核对权限和条件。</small>
    </div>
    {capabilities.length ? <ul className="assembly-rows">
      {capabilities.map(({ id, state, reasons: codes }, i) => <li key={i}>
        <strong>{label(platformCapabilities, id, toolName(id))}</strong>
        <small>{Array.isArray(codes) && codes.length
          ? codes.map(code => label(reasons, code, '原因未知')).join('、')
          : state === 'candidate' ? '' : '未提供原因'}</small>
        <span className="sys-tag" data-state={state === 'blocked' ? 'warning' : undefined}>{label(states, state)}</span>
      </li>)}
    </ul> : <p>暂无能力记录。</p>}
  </section>;
}

type DenialHandler = { onDenied: (error: unknown) => void };

function WindowReport({ id, onDenied }: { id: string } & DenialHandler) {
  const load = useCallback(async (signal: AbortSignal) => {
    try {
      return await system.windowAssembly(signal, id);
    } catch (error) {
      if (!signal.aborted && denied(error)) onDenied(error);
      throw error;
    }
  }, [id, onDenied]);
  const { loading, value, error, refresh } = useRead(load);
  const data = !loading && !error && value;
  return <>
    <section className="panel sys-detail">
      <div className="sys-header">
        {data && <h2>待核对</h2>}
        <div className="sys-actions">
          {data && <small>检查于 {dateText(data.checked_at ?? '')}</small>}
          <button type="button" className="button button--small" disabled={loading} onClick={refresh}>刷新诊断</button>
        </div>
      </div>
      {error instanceof ApiError && error.status === 404
        ? <p className="sys-alert" role="alert">当前窗口不可访问，请刷新列表或选择其他会话。</p>
        : <DiagnosticNotice loading={loading} error={error} />}
      {data && <Pending pending={data.pending} />}
    </section>
    {data && <Capabilities capabilities={data.capabilities} />}
  </>;
}

function WindowPicker({ onDenied }: DenialHandler) {
  const { value, loading, error, refresh } = useRead(windowChoices);
  const [option, setOption] = useState('');
  const choices = !loading && !error ? value : undefined;
  const selected = choices?.find(item => item.option === option);
  return <>
    <div className="sys-controls assembly-picker">
      {!!choices?.length && <label>本人私聊
        <select value={option} onChange={event => setOption(event.target.value)}>
          <option value="">请选择会话</option>
          {choices.map(item => <option key={item.option} value={item.option}>{item.name}</option>)}
        </select>
      </label>}
      {choices?.length === 0 && <p role="status">暂无可选择的本人私聊。</p>}
      <button type="button" className="button button--small" disabled={loading} onClick={() => {
        setOption('');
        refresh();
      }}>刷新列表</button>
    </div>
    <DiagnosticNotice loading={loading} error={error} />
    {selected && <WindowReport key={selected.id} id={selected.id} onDenied={onDenied} />}
  </>;
}

export function WindowDiagnostics() {
  const [revoked, setRevoked] = useState<unknown>();
  // Drop the picker snapshot on permission loss, including before a retry's first render.
  if (revoked) return <div className="sys-controls">
    <DiagnosticNotice error={revoked} />
    <button type="button" className="button button--small" onClick={() => setRevoked(undefined)}>刷新列表</button>
  </div>;
  return <WindowPicker onDenied={setRevoked} />;
}
