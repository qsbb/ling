import { useCallback, useState } from 'react';
import { formatLogTime } from '../../logs/model';
import { statuses, TraceRow } from '../InboundMessageStatus';
import { system, type Trace } from './client';
import { channelText, eventsPath, Filters, Header, Link, messagesPath, Notice, performancePath, shortId, Split, useRead } from './common';

const modes = {
  all: '全部', missed: '没回复', slow: '回复慢', next: '第二条才回', uncertain: '发送不确定',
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
    case 'uncertain': return entry.current.status === 'delivery_unknown';
    case 'all': return true;
  }
}

function MessageDetail({ entry, limit, siblings }: { entry: Trace; limit: number; siblings: Trace[] }) {
  const { previous_id, next_id, current, history } = entry;
  const ms = elapsed(entry);
  const turn = current.turn_id;
  const batch = turn ? siblings.filter((other) => other.id !== entry.id && other.current.turn_id === turn) : [];
  return <>
    <h2>{current.reason_label || statuses[current.status]}</h2>
    <p>{advice[current.status]}</p>
    {ms !== null && <p>已记录阶段跨度 <strong>{ms.toLocaleString()} ms</strong></p>}
    <ol className="logs__trace-list"><TraceRow key={entry.id} entry={entry} expanded /></ol>
    {history.length >= limit && <small>仅保留最近 {limit} 个先前阶段。</small>}
    {!current.settings?.length && !history.some((phase) => phase.settings?.length) && <small>生效设置 · 当时未记录</small>}
    {(previous_id || next_id) && <div className="sys-actions">
      {previous_id && <Link to={messagesPath + '&entry=' + encodeURIComponent(previous_id)}>← 同人上一条</Link>}
      {next_id && <Link to={messagesPath + '&entry=' + encodeURIComponent(next_id)}>同人下一条 →</Link>}
    </div>}
    {!!batch.length && <div className="sys-actions">同一轮次
      {batch.map((sibling) => <Link key={sibling.id} to={messagesPath + '&entry=' + encodeURIComponent(sibling.id)}>
        {shortId(sibling.id)}
      </Link>)}
    </div>}
    {turn && <div className="sys-actions sys-divider">
      <Link to={performancePath + '&turn_id=' + encodeURIComponent(turn)}>查看本轮耗时 →</Link>
      <Link to={eventsPath + '&turn_id=' + encodeURIComponent(turn)}>关联日志 →</Link>
    </div>}
  </>;
}

export function Messages({ entry }: { entry: string }) {
  const [mode, setMode] = useState<keyof typeof modes>('all');
  const [query, setQuery] = useState('');
  const [picked, pick] = useState('');
  const [paused, pause] = useState(false);
  const read = useCallback((signal: AbortSignal) => system.traces(signal, entry), [entry]);
  const source = useRead(read, 10000, paused);
  const items = (source.value?.items ?? []).filter((item) => !entry || item.id === entry);
  const lookup = new Map(items.map((item) => [item.id, item]));
  const search = query.trim().toLowerCase();
  const visible = items.filter((item) => matched(item, mode, lookup) &&
    [sourceName(item), item.channel, item.id, item.current.reason_label, formatLogTime(item.current.at)]
      .some((field) => field.toLowerCase().includes(search)));
  const selected = visible.find((item) => item.id === picked) ?? visible[0];
  return <>
    <Header title="消息排查" source={paused ? undefined : source}>
      {entry && <Link to={messagesPath}>返回近期消息</Link>}
      <button className="ghost-button" onClick={() => pause(!paused)}>{paused ? '继续更新' : '暂停更新'}</button>
    </Header>
    {!entry && <div className="sys-controls">
      <Filters label="按现象" choices={modes} value={mode} set={(choice) => { setMode(choice); pick(''); }} />
      <input type="search" aria-label="搜索消息记录" placeholder="渠道、时间、原因或编号"
        value={query} onChange={(e) => { setQuery(e.target.value); pick(''); }} />
    </div>}
    <Notice {...source} />
    {entry && selected && source.value ?
      <section className="panel sys-detail"><MessageDetail entry={selected} siblings={items} limit={source.value.history_limit} /></section> :
      source.value && <Split focused={!!picked} back={() => pick('')} list={<>
      <small>{entry ? '按消息编号查询' : '最近 ' + items.length + ' 条中匹配 ' + visible.length + ' 条'}</small>
      {mode === 'next' && <p>同一窗口、同一发送者的相邻记录。下一条已投递，唤醒原因仍需查看证据。</p>}
      {mode === 'slow' && <p>从最早保留阶段到投递确认至少 5 秒。记录不全时可能漏计。</p>}
      {visible.map((item) => <button key={item.id} className="sys-row" aria-pressed={selected === item}
        onClick={() => pick(item.id)}>
        <span><strong>{sourceName(item)}</strong><time>{formatLogTime(item.current.at)}</time></span>
        <span><span>{statuses[item.current.status]}</span><code>{shortId(item.id)}</code></span>
      </button>)}
      {!visible.length && <p>{items.length ? '没有匹配的记录。' : '没有找到入站记录，请核对接入状态与采集范围。'}</p>}
      {!entry && /^in_[a-f0-9]{40}$/.test(search) && !lookup.has(search) &&
        <Link to={messagesPath + '&entry=' + search}>按完整编号查找 →</Link>}
    </>} detail={selected && <MessageDetail entry={selected} siblings={items} limit={source.value.history_limit} />} />}
  </>;
}
