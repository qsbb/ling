import { useCallback, useState } from 'react';
import { formatLogTime } from '../../logs/model';
import { system, type RecordedCall } from './client';
import { dateText, Filters, Header, historyPath, Link, messagesPath, Notice, RecordTabs, shortId, Split, useRead } from './common';

export const callsPath = messagesPath + '&models=1';
const purposes: Record<string, string> = {
  decision: '接话判断', group_choice: '群聊选话', group_reply: '群聊回复', reply: '对话回复',
  combined: '接话判断与回复', contact_choice: '联系判断', proactive: '主动联系',
  live: '直播发言', embodiment: '具身交谈', activity: '独立活动', fresh_group: '群聊即时处理',
  reflection: '自主反思', 'memory.extract': '记忆提炼', 'memory.reflect': '记忆提炼与自主反思',
};
const allocations: Record<string, string> = {
  group: '自选分组', scene: '场景分配', speech: '说话模型', slot: '原有槽位', inherited: '跟随默认',
  explicit: '单独指定', unavailable: '不可用', legacy_fallback: '沿用原分配',
};
const results: Record<string, string> = {
  returned: '已返回', interrupted: '请求中断', unavailable: '未能选出可用模型',
  context_window_exceeded: '上下文窗口不足', tool_stream_invalid: '工具调用未正常闭合',
  circuit_open: '连续失败，暂时熔断', provider_timeout: '请求超时', provider_error: '请求出错',
  provider_unavailable: '服务不可用', unauthorized: '鉴权失败', secret_missing: '缺少凭据',
  quota_exhausted: '额度已用完', unsupported_capability: '不支持所需能力', recheck: '未通过执行前复核',
  output_limit: '达到输出上限', empty: '无正文', missing_finish: '缺少结束信号',
};
const policies: Record<string, string> = {
  pinned: '后续请求沿用原调用目标', restricted: '本次请求限制回退', tool_continuation: '已有工具交互，不能重放',
  not_configured: '未配置备用', unavailable: '备用模型不可用', tool_proposed: '已提出工具调用，不能重放',
  partial_output: '已输出部分正文，不能重放',
};
const delivery: Record<string, string> = {
  web_visible: '网页可见', confirmed: '平台已确认', delivered: '平台已确认', accepted: '平台已受理',
  played: '设备已播完', refused: '平台拒绝', blocked_after_reserve: '发送前已拦下',
  interrupted: '播放中断', partial: '部分送达', cancelled: '投递取消', send_failed: '投递失败',
  failed: '执行失败', uncertain: '回执未确认', delivery_unknown: '回执未确认', queued: '已排队',
  unsupported: '渠道不支持', sent: '已发出', rule_skip: '规则跳过', model_silence: '选择沉默',
  generation_failed: '生成失败', provider_failed: '模型调用失败',
};
const modes = { all: '全部', backup: '尝试备用', failed: '调用异常' };
const name = (call: RecordedCall) => purposes[call.purpose] ?? call.profile;
const actual = (call: RecordedCall) => call.attempts.filter(item => item.called).at(-1);
const describe = (ref: RecordedCall['primary']) => ref ? ref.model_id + ' · ' + ref.provider_id : '未知';

function CallDetail({ call }: { call: RecordedCall }) {
  const model = actual(call);
  const reason = call.attempts.find(item => !item.fallback);
  const backup = call.attempts.some(item => item.fallback);
  const allocation = allocations[call.source ?? ''] ||
    (call.follows ? '跟随 ' + (purposes[call.follows] ?? call.follows) : allocations[call.resolution]);
  const internal = ['reflection', 'memory.extract', 'memory.reflect'].includes(call.purpose);
  return <>
    <header className="sys-header"><h2>{name(call)}</h2>
      <span className="sys-tag" data-state={call.result === 'returned' ? 'ok' : 'warning'}>{results[call.result] ?? '未知'}</span>
    </header>
    <small>{dateText(call.created_at)} · {call.profile}</small>
    <dl className="sys-facts">
      {!internal && <><dt>发言入口</dt><dd>{call.endpoint || '未记录'}</dd></>}
      <dt>分配来源</dt><dd>{allocation ?? '未知'} · 修订 {call.revision}</dd>
      <dt>首选</dt><dd>{describe(call.primary)}</dd>
      <dt>最后调用</dt><dd><strong>{model ? describe(model) : '未发起'}</strong></dd>
      {!internal && <><dt>投递或播放</dt><dd>{delivery[call.delivery ?? ''] ?? '未知'}</dd></>}
    </dl>
    {backup && reason && <p className="sys-alert">首选{results[reason.result] ?? '结果未知'}，尝试备用模型。</p>}
    <section className="sys-group sys-divider" aria-label="调用顺序">
      <h3>调用顺序</h3>
      {call.attempts.map((item, i) => <div className="sys-row" key={i}>
        <span><strong>{item.fallback ? '备用' : '首选'} · {item.model_id}</strong><small>{item.provider_id}</small></span>
        <span>{item.called ? '已进入适配器' : '未请求'} · {results[item.result] ?? '未知'}</span>
        <span>
          <small>{[
            item.http_status != null && 'HTTP ' + item.http_status, item.duration_ms != null && item.duration_ms + ' ms',
            item.output_chars != null && item.output_chars + ' 字', item.retryable != null && (item.retryable ? '可重试' : '不可重试'),
          ].filter(Boolean).join(' · ')}</small>
          {item.called && <small>
            {item.tokens == null ? '用量未知' : (item.estimated ? '约 ' : '') + item.tokens + ' tokens'}
          </small>}
        </span>
      </div>)}
      {call.policy && <small>{policies[call.policy] ?? '回退策略未知'}</small>}
    </section>
    <div className="sys-actions sys-divider"><code>{call.reference}</code>
      {call.attempt != null && <small>第 {call.attempt} 次</small>}
      {call.call_id && <Link to={historyPath + '&call_id=' + encodeURIComponent(call.call_id)}>本次调用事件 →</Link>}
      <Link to={callsPath + '&reference=' + encodeURIComponent(call.reference)}>查看同一记录 →</Link>
    </div>
  </>;
}

export function ModelCalls({ params }: { params: URLSearchParams }) {
  const entry = params.get('entry') ?? '';
  const reference = params.get('reference') ?? '';
  const message = params.get('message_id') ?? '';
  const attempt = params.get('attempt') ?? '';
  const focused = !!(entry || reference || message);
  const [mode, setMode] = useState<keyof typeof modes>('all');
  const [query, setQuery] = useState('');
  const [picked, pick] = useState('');
  const read = useCallback((signal: AbortSignal) => system.modelCalls(signal, {
    entry_id: entry, reference, message_id: message, attempt,
  }), [entry, reference, message, attempt]);
  const source = useRead(read);
  const matches = (source.value?.items ?? []).filter(call =>
    (mode === 'all' || (mode === 'backup' ? call.attempts.some(item => item.fallback) :
      call.result !== 'returned' || call.attempts.some(item => item.result !== 'returned'))) &&
    [name(call), call.reference, call.profile, call.endpoint, ...call.attempts.map(describe)]
      .some(value => value?.toLowerCase().includes(query.trim().toLowerCase())));
  const active = matches.find(call => call.id === picked) ?? matches[0];
  return <>
    <Header title="调用记录" source={source}>
      {focused && <Link to={callsPath}>全部调用</Link>}
      {entry && <Link to={messagesPath + '&entry=' + encodeURIComponent(entry)}>返回这条消息</Link>}
    </Header>
    <RecordTabs current="models" />
    {!(focused && source.value?.items.length === 1) && <div className="sys-controls">
      <Filters label="调用结果" choices={modes} value={mode} set={choice => { setMode(choice); pick(''); }} />
      <input type="search" aria-label="搜索模型调用" placeholder="用途、入口、型号或编号"
        value={query} onChange={e => { setQuery(e.target.value); pick(''); }} />
    </div>}
    <Notice {...source} />
    {focused && source.value?.items.length === 1 ? <section className="panel sys-detail"><CallDetail call={source.value.items[0]!} /></section> :
     source.value && <Split focused={!!picked} back={() => pick('')} list={<>
      <small>{focused ? '关联调用' : '最近调用'} · {matches.length} 条</small>
      {matches.map(call => <button key={call.id} className="sys-row" aria-pressed={active === call}
        onClick={() => pick(call.id)}>
        <span><strong>{name(call)}</strong><time>{formatLogTime(call.created_at)}</time></span>
        <span><span>{actual(call)?.model_id || '未发起'}</span><code>{shortId(call.reference)}</code></span>
      </button>)}
      {!matches.length && <p>{source.value.items.length ? '没有匹配的调用。' : '暂无调用证据，历史型号和结果未知。'}</p>}
    </>} detail={active && <CallDetail call={active} />} />}
  </>;
}
