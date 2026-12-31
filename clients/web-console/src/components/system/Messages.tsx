import { useCallback, useEffect, useState } from 'react';
import type { UserInfo } from '../../types';
import { formatLogTime } from '../../logs/model';
import { failureCode, statuses, TraceRow } from '../InboundMessageStatus';
import { connectionReason, groupStage } from '../GroupIntakePanel';
import { callsPath } from './ModelCalls';
import { system, type Trace } from './client';
import { channelText, eventsPath, Filters, Header, historyPath, Link, messagesPath, Notice, performancePath, shortId, Split, useRead } from './common';

const modes = {
  all: '全部', missed: '没回复', slow: '回复慢', next: '第二条才回', uncertain: '发送不确定', tools: '工具异常',
};

const advice: Record<Trace['current']['status'], string> = {
  waiting: '先核对计划检查时间，等待中不代表处理失败。',
  processing: '此消息还在处理中，稍后刷新查看结果。',
  model_silence: '模型选择了沉默。可查看当时的设置和处理阶段。',
  rule_skip: '当时的规则跳过了回复，请核对规则与生效范围。',
  processing_failed: '处理环节出错。请从关联日志核对中断位置。',
  provider_failed: '请求模型失败。请检查提供商连接与错误记录。',
  generation_failed: '未能完成内容生成。请核对关联日志。',
  send_failed: '发送遇到错误。请先确认已有的分段回执。',
  delivery_unknown: '平台回执尚未确认。请先核对发送结果，避免重复发送。',
  delivered: '平台已确认投递。',
  unknown: '当前证据不足，无法判断是否已回复。',
};

function sourceName(entry: Trace) {
  return channelText(entry.channel) + (entry.is_group == null ? '' : entry.is_group ? ' · 群聊' : ' · 私聊');
}

function elapsed(entry: Trace) {
  const first = entry.history[0];
  if (!first || entry.current.status !== 'delivered') return null;
  const duration = Date.parse(entry.current.at) - Date.parse(first.at);
  return duration >= 0 ? duration : null;
}

const reactionResults = {
  accepted: '接口已受理，客户端是否显示尚未核实',
  rejected: '平台已拒绝',
  uncertain: '结果未确认，请先核对原消息',
  failed: '执行失败',
};

function reactions(entry: Trace) {
  return (entry.emoji_likes ?? []).map(like =>
    '贴表情 · ' + reactionResults[like.status] + (like.code == null ? '' : '（错误码 ' + like.code + '）'));
}

function reactionIssue(entry: Trace) {
  const likes = entry.emoji_likes;
  if (likes?.some(like => like.status === 'uncertain')) return '贴表情结果未确认';
  if (likes?.some(like => like.status === 'rejected')) return '贴表情被拒绝';
  if (likes?.some(like => like.status === 'failed')) return '贴表情失败';
}

function matched(entry: Trace, mode: keyof typeof modes, records: Map<string, Trace>) {
  switch (mode) {
    case 'missed':
      return ['model_silence', 'rule_skip', 'processing_failed', 'provider_failed', 'generation_failed',
        'send_failed', 'waiting', 'processing'].includes(entry.current.status);
    case 'slow': return (elapsed(entry) ?? 0) >= 5000;
    case 'next': {
      const next = entry.next_id && records.get(entry.next_id);
      return !!next && next.current.status === 'delivered' &&
        (entry.current.status !== 'delivered' || entry.history.some((phase) => phase.status === 'waiting'));
    }
    case 'uncertain': return entry.current.status === 'delivery_unknown' ||
      entry.emoji_likes?.some(like => like.status === 'uncertain');
    case 'tools': return entry.tools?.rejected || entry.tools?.executed.some(
      run => run.search_state === 'unreadable' ||
        ['failed', 'timeout', 'denied', 'unknown', 'unsupported'].includes(run.outcome)) || false;
    case 'all': return true;
  }
}

const toolNames: Record<string, string> = {
  'web.search': '联网搜索', 'knowledge.search': '本地知识库', 'clock.now': '查看时间',
  'qq_send_msg': '额外发送文字', 'qq_delete_msg': '撤回工具消息', 'message.recall': '撤回消息',
  'media.watch_video': '查看视频', brave: 'Brave 搜索', browser: '公开网页', bilibili: 'B 站视频',
};
const outcomes: Record<string, string> = {
  succeeded: '成功', failed: '失败', timeout: '超时', denied: '未获授权', unsupported: '不支持',
  unknown: '结果未确认', observed: '已观察到', submitted: '已提交',
  awaiting_confirmation: '等待确认', needs_confirmation: '需要确认',
};

const gateNames: Record<string, string> = {
  switch_off: '当时未开启对话工具', emergency_stop: '当时已暂停工具调用',
  no_registry: '没有加载工具', no_model_tools: '这轮没有可用工具',
  profile_not_wired: '当前对话职责不支持工具', kind_has_no_native_tools: '模型接入协议不支持工具',
  adapter_not_implemented: '当前模型适配器不支持工具',
};

function ToolDetail({ tools }: { tools: NonNullable<Trace['tools']> }) {
  return <section className="sys-divider" aria-label="本轮工具">
    <h3>本轮工具</h3>
    {tools.gate && <p>{gateNames[tools.gate]}</p>}
    {!!tools.offered.length && <small>提供给模型 · {tools.offered.map(t => toolNames[t]).filter(Boolean).join('、')}</small>}
    {!!tools.executed.length && <ol>{tools.executed.map((run, i) => (
      <li key={i}>
        {toolNames[run.source ?? run.tool_id] ?? '其他工具'}{run.search_state === 'open' && ' · 读取正文'}
        {' · '}{run.send && run.recall
          ? '发送' + outcomes[run.send] + '，撤回' + outcomes[run.recall]
          : run.search_state === 'limited' ? '来源限流' : run.search_state === 'unreadable' ? '正文未能读取'
          : run.search_state === 'empty' ? '没有结果' : outcomes[run.outcome] ?? '结果未确认'}
      </li>
    ))}</ol>}
    {tools.rejected && <p>有调用被拦截，未交给工具执行。</p>}
    {tools.truncated ? <small>记录不完整</small>
      : !tools.gate && !tools.executed.length && !tools.rejected && <p>本轮没有执行工具。</p>}
  </section>;
}

function MessageDetail({ entry, limit, siblings, path }: { entry: Trace; limit: number; siblings: Trace[]; path: string }) {
  const { previous_id, next_id, current, history } = entry;
  const ms = elapsed(entry);
  const turn = current.turn_id;
  const code = failureCode(current);
  const retry = turn && history.find((phase) => phase.turn_id === turn &&
    (phase.reason === 'private_action_retry' || phase.reason === 'group_action_retry'));
  const batch = turn ? siblings.filter((other) => other.id !== entry.id && other.current.turn_id === turn) : [];
  return <>
    <h2>{current.reason_label || statuses[current.status]}</h2>
    {code && <p>错误码 <code>{code}</code></p>}
    {retry && <p>{retry.reason === 'group_action_retry' ? '首次群聊动作格式无效' : '首次私聊动作声明无效'}，本轮已请求重新生成 1 次。</p>}
    <p>{current.reason === 'group_observe_only' ? '本条群消息仅允许观察，不进入待回复队列。' : advice[current.status]}</p>
    {reactions(entry).map((result, i) => <p key={i}>{result}</p>)}
    {ms !== null && <p>已记录阶段跨度 <strong>{ms.toLocaleString()} ms</strong></p>}
    {current.parts_total != null && current.parts_sent != null && <p>渠道已确认 {current.parts_sent} / {current.parts_total} 段</p>}
    <div className="sys-actions">
      {turn && <Link to={performancePath + '&turn_id=' + encodeURIComponent(turn)}>本轮耗时 →</Link>}
      <Link to={callsPath + '&entry=' + encodeURIComponent(entry.id)}>模型选择 →</Link>
      <Link to={historyPath + '&entry_id=' + encodeURIComponent(entry.id)}>本条事件 →</Link>
    </div>
    <details key={entry.id} className="sys-trace"><summary>处理步骤与技术编号</summary>
      <ol className="logs__trace-list"><TraceRow key={entry.id} entry={entry} expanded /></ol>
      {turn && <Link to={eventsPath + '&turn_id=' + encodeURIComponent(turn)}>本轮实时日志 →</Link>}
    </details>
    {entry.tools && <ToolDetail tools={entry.tools} />}
    {history.length >= limit && <small>仅保留最近 {limit} 个先前阶段。</small>}
    {!current.settings?.length && !history.some((phase) => phase.settings?.length) && <small>生效设置 · 当时未记录</small>}
    {(previous_id || next_id) && <div className="sys-actions">
      {previous_id && <Link to={path + '&entry=' + encodeURIComponent(previous_id)}>← 同人上一条</Link>}
      {next_id && <Link to={path + '&entry=' + encodeURIComponent(next_id)}>同人下一条 →</Link>}
    </div>}
    {!!batch.length && <div className="sys-actions">同一轮次
      {batch.map((sibling) => <Link key={sibling.id} to={path + '&entry=' + encodeURIComponent(sibling.id)}>
        {shortId(sibling.id)}
      </Link>)}
    </div>}
  </>;
}

function ConnectionEvidence({ value, id, owner }: { owner: boolean; value: Awaited<ReturnType<typeof system.traces>>; id: string }) {
  if (value.onebot !== id) return <p role="status">服务未确认这条连接，无法显示账号记录。</p>;
  const { intake, last_private_frame_at, last_group_frame_at, last_reason, last_rejection_at } = value;
  return <section className="panel sys-detail">
    <div className="sys-actions"><strong>QQ · {id}</strong>{intake && <span>{groupStage[intake.state]}</span>}
      {owner && <Link to={'/settings/connectors?intake=' + encodeURIComponent(id)}>检查连接 →</Link>}</div>
    <small>最近私聊上报　{last_private_frame_at ? formatLogTime(last_private_frame_at) : '暂无记录'}　·　最近群聊上报　{
      last_group_frame_at ? formatLogTime(last_group_frame_at) : '暂无记录'}</small>
    {!!intake?.paused_count && intake.paused_at && <p>暂停期间拦下 {intake.paused_count} 次群上报，最近一次在 {formatLogTime(intake.paused_at)}。没有保存正文。</p>}
    {last_rejection_at && last_reason && <p>最近一次未接收　{formatLogTime(last_rejection_at)} · {connectionReason[last_reason] ?? '原因未确认'}</p>}
    {intake?.received_at && <p>最近接收　{formatLogTime(intake.received_at)}{intake.state === 'archived' ? ' · 仅归档，未进入普通对话' : ''}</p>}
  </section>;
}

export function Messages({ viewer, entry, messageId = '', onebot = '', symptom = '' }: { viewer: UserInfo; entry: string; messageId?: string; onebot?: string; symptom?: string }) {
  const focused = !!(entry || messageId);
  const path = onebot ? messagesPath + '&onebot=' + encodeURIComponent(onebot) : messagesPath;
  const previous = typeof window === 'undefined' ? undefined : window.history.state?.messageSelection;
  const saved = previous?.viewer === viewer.id && previous?.role === viewer.role ? previous : undefined;
  const initial = saved?.mode ?? symptom;
  const [mode, setMode] = useState<keyof typeof modes>(
    !focused && Object.hasOwn(modes, initial) ? initial as keyof typeof modes : 'all',
  );
  const [query, setQuery] = useState('');
  const [picked, pick] = useState<string>(saved?.picked ?? '');
  useEffect(() => {
    window.history.replaceState({ ...window.history.state, messageSelection: { viewer: viewer.id, role: viewer.role, mode, picked } }, '');
  }, [viewer.id, viewer.role, mode, picked]);
  const [paused, pause] = useState(false);
  const read = useCallback((signal: AbortSignal) => system.traces(signal, entry, messageId, onebot), [entry, messageId, onebot]);
  const source = useRead(read, 10000, paused);
  const items = (onebot && source.value?.onebot !== onebot ? [] : source.value?.items ?? []).filter((item) => !entry || item.id === entry);
  const lookup = new Map(items.map((item) => [item.id, item]));
  const search = query.trim().toLowerCase();
  const visible = items.filter((item) => matched(item, mode, lookup) &&
    [sourceName(item), item.channel, item.id, item.current.reason_label, failureCode(item.current) ?? '',
      formatLogTime(item.current.at), ...reactions(item)]
      .some((field) => field.toLowerCase().includes(search)));
  const selected = visible.find((item) => item.id === picked) ?? visible[0];
  return <>
    <Header title="消息排查" source={paused ? undefined : source}>
      {messageId && <Link to={callsPath + '&message_id=' + encodeURIComponent(messageId)}>关联模型调用 →</Link>}
      {focused ? <Link to={path}>{onebot ? '返回该账号的消息' : '返回近期消息'}</Link>
        : onebot && <Link to={messagesPath}>查看全部账号</Link>}
      <button className="ghost-button" onClick={() => pause(!paused)}>{paused ? '继续更新' : '暂停更新'}</button>
    </Header>
    {onebot && source.value && <ConnectionEvidence owner={viewer.role === 'owner'} value={source.value} id={onebot}/>}
    {!focused && <div className="sys-controls">
      <Filters label="按现象" choices={modes} value={mode} set={(choice) => { setMode(choice); pick(''); }} />
      <input type="search" aria-label="搜索消息记录" placeholder="渠道、时间、原因、错误码或编号"
        value={query} onChange={(e) => { setQuery(e.target.value); pick(''); }} />
    </div>}
    <Notice {...source} />
    {focused && selected && source.value && (entry || items.length === 1) ?
      <section className="panel sys-detail"><MessageDetail path={path} entry={selected} siblings={items} limit={source.value.history_limit} /></section> :
      source.value && <Split focused={!!picked} back={() => pick('')} list={<>
      <small>{focused ? (items.length > 1 ? '这条回复对应 ' + items.length + ' 条来信' : '按消息编号查询') : '最近 ' + items.length + ' 条中匹配 ' + visible.length + ' 条'}</small>
      {mode === 'missed' && <p>等待处理、选择沉默和处理失败都可能出现在这里。</p>}
      {mode === 'uncertain' && <p>这里只查近期来信，主动发送和更早的记录可能不在这里。<Link to={eventsPath}>查看事件日志 →</Link></p>}
      {mode === 'next' && <p>同一窗口、同一发送者的相邻记录。下一条已投递，唤醒原因仍需查看证据。</p>}
      {mode === 'slow' && <p>从最早保留阶段到投递确认至少 5 秒。未确认送达的来信不会列入。<Link to={performancePath}>查看耗时趋势 →</Link></p>}
      {visible.map((item) => <button key={item.id} className="sys-row" aria-pressed={selected === item}
        onClick={() => pick(item.id)}>
        <span><strong>{sourceName(item)}</strong><time>{formatLogTime(item.current.at)}</time></span>
        <span><span>{item.current.reason === 'group_observe_only' ? '仅观察' : statuses[item.current.status]}</span>{mode==='slow' && elapsed(item) != null ? <strong>{(elapsed(item)!/1000).toFixed(1)} 秒</strong> : <code title={item.id}>{shortId(item.id)}</code>}</span>
        {reactionIssue(item) && <small>{reactionIssue(item)}</small>}
      </button>)}
      {!visible.length && <p>{items.length ? '没有匹配的记录。' : focused ? '在当前范围内没有找到这条记录。' : onebot ? '这条连接还没有可核实的普通对话记录。' : '没有找到入站记录，请核对接入状态与采集范围。'}
        {viewer.role === 'owner' && !items.length && !focused && !onebot && <Link to="/settings/connectors">查看渠道与设备 →</Link>}</p>}
      {!entry && /^in_[a-f0-9]{40}$/.test(search) && !lookup.has(search) &&
        <Link to={path + '&entry=' + search}>按完整编号查找 →</Link>}
    </>} detail={selected && <MessageDetail path={path} entry={selected} siblings={items} limit={source.value.history_limit} />} />}
  </>;
}
