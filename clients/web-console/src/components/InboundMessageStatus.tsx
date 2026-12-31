import { describeLimit } from './GroupLimitInput';
import { useEffect, useState } from 'react';
import { api, ApiError } from '../api';
import { displayPhase } from '../inboundContract';
import type { InboundTraceEntry, InboundTracePhase, InboundTraceResponse } from '../types';

const POLL_MS = 2000;
const timeFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium', hourCycle: 'h23' });

function showTime(timestamp: string): string {
  const date = new Date(timestamp);
  return Number.isNaN(date.valueOf()) ? timestamp : timeFormat.format(date);
}

function readError(error: unknown): string {
  if (error instanceof ApiError && error.status === 403) return '只有所有者或管理员可以查看消息处理状态。';
  return '暂时无法读取消息处理状态。';
}

function showBoolean(value: boolean | null | undefined): string {
  return value == null ? '未记录' : value ? '是' : '否';
}

export const statuses: Record<InboundTracePhase['status'], string> = {
  waiting: '等待处理',
  processing: '正在处理',
  model_silence: '未回复 · 模型选择',
  rule_skip: '未回复 · 规则跳过',
  processing_failed: '失败 · 处理',
  provider_failed: '失败 · 模型提供商',
  generation_failed: '失败 · 生成',
  send_failed: '失败 · 发送',
  delivery_unknown: '投递未确认',
  delivered: '已回复',
  unknown: '处理状态未确认',
};

const settingLabels: Record<string, string> = {
  'dialogue.direct_inbound_debug': '调试模式 · 直入处理',
  onebot_defer_enabled: '允许晚点回',
  'dialogue.rest_may_skip': '休息时稍后处理',
  'dialogue.reply_when_available': 'QQ 私聊有空才回',
  'dialogue.inbound_merge_enabled': '连发合并',
  'dialogue.group_attention_deferred': '普通群消息稍后查看',
  'dialogue.group_reply_delivery_enabled': '群聊回复投递',
  'dialogue.group_turn_budget': '普通接话上限',
};

const scopeLabels: Record<string, string> = {
  global: '全局',
  window: '当前会话',
  session: '当前会话',
  instance: '接入器实例',
  default: '默认值',
  fallback: '配置读取失败时的默认值',
  connector: '接入器',
};

const channels: Record<string, string> = {
  onebot: 'QQ · OneBot',
  qqbot: 'QQ 官方机器人',
  web: '网页',
};

function phaseReason(phase: InboundTracePhase): string {
  return typeof phase.reason_label === 'string' ? phase.reason_label : '';
}

export function failureCode(phase: InboundTracePhase) {
  return phase.status?.endsWith('_failed') && phase.reason !== 'unknown' ? phase.reason : undefined;
}

function PhaseFacts({ phase, groupEvidence = false, historical = false }: { phase: InboundTracePhase; groupEvidence?: boolean; historical?: boolean }) {
  const showMentions = groupEvidence && (
    phase.platform_has_at != null || phase.platform_at_self != null ||
    phase.mentions_actor != null || phase.directed != null
  );
  return (
    <>
      {phase.turn_id ? <><dt>轮次</dt><dd>{phase.turn_id}</dd></> : null}
      {historical && failureCode(phase) && <><dt>错误码</dt><dd><code>{phase.reason}</code></dd></>}
      {phase.status === 'waiting' && phase.next_check_at ? (
        <><dt>{historical ? '当时计划检查' : '下次检查'}</dt><dd><time dateTime={phase.next_check_at}>{showTime(phase.next_check_at)}</time></dd></>
      ) : null}
      {phase.status === 'rule_skip' && phase.hard_rule != null ? <><dt>判断类型</dt><dd>{phase.hard_rule ? '硬规则' : '策略判断'}</dd></> : null}
      {phase.settings?.map(({ key, source, value }) => (
        <div className="logs__trace-fact" key={key}>
          <dt>生效设置</dt>
          <dd>{settingLabels[key] ?? key}（<code>{key}</code>） · {scopeLabels[source] ?? source} · {typeof value === 'boolean' ? (value ? '开启' : '关闭')
            : key === 'dialogue.group_turn_budget' ? describeLimit(value) : String(value)}</dd>
        </div>
      ))}
      {showMentions ? (
        <>
          <dt>平台消息带 @</dt><dd>{showBoolean(phase.platform_has_at)}</dd>
          <dt>平台解析 @ 她</dt><dd>{showBoolean(phase.platform_at_self)}</dd>
          <dt>向处理层标记 @ 她</dt><dd>{showBoolean(phase.mentions_actor)}</dd>
          <dt>判定是对她说</dt><dd>{showBoolean(phase.directed)}</dd>
        </>
      ) : null}
      {phase.parts_sent != null && phase.parts_total != null ? (
        <><dt>渠道回执</dt><dd>{phase.parts_sent} / {phase.parts_total} 段获渠道确认</dd></>
      ) : null}
    </>
  );
}

export function TraceRow({ entry, expanded }: { entry: InboundTraceEntry; expanded?: boolean }) {
  const { id, channel, is_group: isGroup } = entry;
  if (!entry.current || typeof entry.current !== 'object') {
    return <li className="logs__trace-row">处理状态未确认</li>;
  }
  const current = displayPhase(entry.current);
  const history = Array.isArray(entry.history) ? entry.history.filter(Boolean).map(displayPhase) : [];
  const groupEvidence = channel === 'onebot' && isGroup === true;
  return (
    <li className="logs__trace-row" data-testid="inbound-trace-row" data-message-id={id}>
      <details open={expanded}>
        <summary>
          <span className="logs__trace-status" data-status={current.status}>{statuses[current.status] ?? '处理状态未记录'}</span>
          <span className="logs__trace-time">
            {channels[channel] ?? channel}{isGroup == null ? '' : isGroup ? ' · 群聊' : ' · 私聊'}{' · '}
            <time dateTime={current.at} title={current.at}>{showTime(current.at)}</time>
          </span>
          {phaseReason(current) ? <span className="logs__trace-reason">{phaseReason(current)}</span> : null}
        </summary>
        <dl className="logs__trace-facts">
          <dt>关联消息</dt><dd><code>{id}</code></dd>
          {!expanded && failureCode(current) && <><dt>错误码</dt><dd><code>{current.reason}</code></dd></>}
          <PhaseFacts phase={current} groupEvidence={groupEvidence} />
        </dl>
        {history.length > 0 ? (
          <details className="logs__trace-history" data-testid="inbound-trace-history">
            <summary>先前阶段（{history.length}）</summary>
            <ol>{history.map((phase, index) => (
              <li key={`${phase.at}:${index}`}>
                <time dateTime={phase.at}>{showTime(phase.at)}</time>
                {' · '}{statuses[phase.status] ?? '处理状态未记录'}
                {phaseReason(phase) ? ` · ${phaseReason(phase)}` : ''}
                <dl className="logs__trace-facts"><PhaseFacts phase={phase} groupEvidence={groupEvidence} historical /></dl>
              </li>
            ))}</ol>
          </details>
        ) : null}
      </details>
    </li>
  );
}

export function InboundMessageStatus({
  entryId, onClearSelection,
}: { entryId?: string; onClearSelection: () => void }) {
  const [data, setData] = useState<InboundTraceResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [paused, setPaused] = useState(false);
  const [revision, refresh] = useState(0);

  useEffect(() => {
    if (paused) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const updated = await api.getInboundTraces(abort.signal, entryId);
        if (abort.signal.aborted) return;
        if (!Array.isArray(updated?.items) || updated.items.some(item => !item || typeof item.id !== 'string')) {
          throw new Error('缺少入站记录');
        }
        setData(updated);
        setError(null);
      } catch (cause) {
        if (abort.signal.aborted) return;
        setData(null);
        setError(readError(cause));
      }
      if (!abort.signal.aborted) timer = setTimeout(() => void poll(), POLL_MS);
    };
    void poll();
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [paused, revision, entryId]);

  return (
    <>
      <div className="logs__trace-controls">
        {entryId ? (
          <button type="button" className="button button--small button--ghost" onClick={onClearSelection}>返回近期消息</button>
        ) : null}
        <button type="button" className="button button--small button--ghost" onClick={() => setPaused((value) => !value)}>{paused ? '继续' : '暂停'}</button>
        <button type="button" className="button button--small button--ghost" disabled={paused} onClick={() => refresh((value) => value + 1)}>刷新</button>
        <span className={`logs__live-pill${paused ? ' logs__live-pill--paused' : ''}`}>{paused ? '已暂停' : '自动更新'}</span>
      </div>
      <div className="logs__viewport" data-testid="inbound-trace-viewport">
        {error ? <p className="logs__empty" role="alert">{error}</p> :
          data === null ? <p className="logs__empty">正在读取消息处理状态…</p> :
          data.items.length === 0 ? <p className="logs__empty">{entryId
            ? '未找到这条消息的处理记录。'
            : '暂无近期处理记录。'}</p> :
          <ol className="logs__trace-list">{data.items.map((entry) => <TraceRow key={entry.id} entry={entry} />)}</ol>}
      </div>
      <p className="logs__boundary logs__boundary--footer">仅显示处理记录，隐藏消息正文。</p>
    </>
  );
}
