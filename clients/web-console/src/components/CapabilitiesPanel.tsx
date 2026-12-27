import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { computerTaskPath, purposes } from '../computerUse';
import { navigate } from '../route';
import type { LegacyLimit, ToolActivity, ToolEvent, ToolScope, ToolStep } from '../toolActivity';
import { EditorPane, SectionEditor } from './EditorControls';
import { ChevronIcon, LiveIcon, LogsIcon, RefreshIcon, SlidersIcon } from './Icons';
import { PersonaFeed } from './persona/PersonaFeed';
import { ToolStatus } from './ToolStatus';
import '../tool-activity.css';
import { AgentSettings } from './AgentSettings';

const limits: Record<LegacyLimit, string> = {
  group_reply_delivery_enabled: '群聊回复', proactive_delivery_enabled: '主动联系',
  tools_enabled: '对话工具', browser_search_enabled: '公开网页浏览', bilibili_search_enabled: 'B 站搜索',
};
const labels: Record<string, string> = {
  computer_use: '电脑操作', work_manage: '处理持续事项', 'clock.now': '查看时间', 'web.search': '查找公开资料', 'knowledge.search': '查阅本地资料',
  'web.read': '阅读网页正文', 'media.sample_frames': '理解视频采样帧',
  'memory.experience': '核对原话', 'memory.shared_arrangement': '查看本群约定',
  memory_current_fact: '核对近况', memory_source: '查阅记忆来源', 'media.watch_video': '观看视频',
  qq_send_msg: '发送消息', qqbot_c2c_reply: '发送消息', qq_delete_msg: '撤回消息', qqbot_recall_own: '撤回消息',
  unoffered: '请求未开放的工具', plugin: '调用扩展工具', mcp: '调用 MCP 工具',
};
const states: Record<string, string> = {
  queued: '已排队', running: '执行中', paused: '已暂停', stopping: '正在停止',
  already_satisfied: '原本已满足', incomplete: '未完成',
  succeeded: '已完成', failed: '未成功', empty: '没有找到结果', unknown: '结果待核实', timeout: '请求超时',
  rejected: '未执行', skipped: '已跳过', cancelled: '已取消', expired: '已过期', blocked: '受限',
  awaiting_confirmation: '待确认', denied: '已拒绝', submitted: '已提交', observed: '已读取', dispatching: '正在提交',
  needs_confirmation: '待确认', proposed: '待确认', pending: '等待回执', unsupported: '平台不支持',
  limited: '触发限流', unreadable: '页面无法读取', open: '已打开网页',
};
const sources: Record<string, string> = { browser: '网页浏览', bilibili: 'B 站搜索', brave: 'Brave 搜索' };
const channels: Record<string, string> = { onebot: 'QQ', qqbot: 'QQ 官方', web: '网页', wechat: '微信' };
const time = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });

function location(scope: ToolScope | null) {
  if (!scope) return '自主活动';
  return `${channels[scope.channel] ?? '平台'}${scope.group ? '群聊' : '私聊'}`;
}

function result(step: ToolStep) {
  if (step.recall) return step.recall === 'succeeded' ? '已撤回' : '撤回' + (states[step.recall] ?? '待核实');
  const detail = step.status === 'succeeded' || step.result === 'limited' ? step.result : undefined;
  return states[detail ?? step.status] ?? '结果待核实';
}

function description(step: ToolStep) {
  const source = step.tool === 'web.search' ? sources[step.source ?? ''] : undefined;
  const action = source ?? labels[step.tool] ?? '调用工具';
  if (step.send && step.recall) return `发送消息 · ${states[step.send] ?? '待核实'}　${result(step)}`;
  return `${action} · ${result(step)}`;
}

type Decide = (id: string, choice: 'confirm' | 'cancel', digest: string) => void;

function McpReview({ id, busy, decide }: { id: string; busy: boolean; decide: Decide }) {
  const [review, setReview] = useState<Awaited<ReturnType<typeof api.mcpReview>>>();
  const [reading, setReading] = useState(false);
  const [error, setError] = useState('');
  if (error) return <p role="alert">{error}</p>;
  if (!review) return <button type="button" disabled={busy || reading} onClick={async () => {
    setReading(true);
    try { setReview(await api.mcpReview(id)); }
    catch { setError('无法核对这个请求，请刷新查看最新状态。'); }
    finally { setReading(false); }
  }}>{reading ? '核对中…' : '核对待发送参数'}</button>;
  return <div className="tool-review">
    <strong>{review.server} · {review.name}</strong>
    <pre>{JSON.stringify(review.arguments, null, 2)}</pre>
    <button type="button" disabled={busy} onClick={() => decide(id, 'cancel', review.digest)}>放弃请求</button>
    <button type="button" disabled={busy} onClick={() => decide(id, 'confirm', review.digest)}>确认执行一次</button>
  </div>;
}

function Recent({ item, busy, change, decide }: {
  item: ToolEvent; busy: boolean; change: (scope: ToolScope) => void; decide: Decide;
}) {
  const { scope, steps } = item;
  const main = steps.find(step => step.tool === 'web.search') ?? steps[0];
  const last = steps.at(-1);
  if (!last || !main) return null;
  const title = main.recall ? '发送并撤回消息' : (labels[main.tool] ?? '调用工具');
  const mixed = steps.some(step => step.tool !== main.tool || step.status !== last.status);
  return (
    <details className="tool-event">
      <summary>
        <span className="tool-event__stamp" aria-hidden="true">{main.recall ? '撤' : title[0]}</span>
        <span className="tool-event__text">
          <strong>{title}</strong>
          <small><time dateTime={item.at}>{time.format(new Date(item.at))}</time> · {item.computer ? purposes[item.computer] : location(scope)}</small>
        </span>
        <span className="tool-event__result" data-ok={last.status === 'succeeded' && !last.result && !mixed}>
          {mixed ? '查看经过' : result(last)}
        </span>
        <ChevronIcon size={14}/>
      </summary>
      <div className="tool-event__body">
        <ol>{steps.map((step, i) => <li key={i}>{description(step)}</li>)}</ol>
        {item.computer && <footer>
          <button type="button" onClick={() => navigate(computerTaskPath(item.id))}>查看电脑任务</button>
        </footer>}
        {item.review && <McpReview id={item.id} busy={busy} decide={decide}/>}
        {scope && !scope.group && <footer>
          <span>会话 {scope.window_id.slice(-6)} · 联网搜索与第三方插件</span>
          <button type="button" disabled={busy} onClick={() => change(scope)}>
            {scope.paused ? '恢复此会话联网' : '暂停此会话联网'}
          </button>
        </footer>}
      </div>
    </details>
  );
}

type ToolSection = 'activity' | 'agents' | 'feed';

export function CapabilitiesPanel({ agentDirty, onDirtyChange }: {
  agentDirty: boolean;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const [section, setSection] = useState<ToolSection>('activity');
  const [data, setData] = useState<ToolActivity>();
  const [limited, setLimited] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [error, setError] = useState('');
  const request = useRef(0);
  const locked = useRef(false);

  const load = useCallback(async (action?: () => Promise<unknown>, message = '') => {
    if (locked.current) return;
    locked.current = !!action;
    const current = ++request.current;
    setBusy(true);
    setError('');
    setNote('');
    try {
      if (action) await action();
      const fresh = await api.toolActivity();
      if (!Array.isArray(fresh.events) || !Array.isArray(fresh.limits) || !Array.isArray(fresh.legacy)) throw Error();
      if (current === request.current) {
        setData(fresh);
        setNote(message);
      }
    } catch {
      if (current === request.current) {
        setData(undefined);
        setError(action ? '未能确认更改结果，请刷新核对。' : '暂时无法读取工具活动，请刷新或核对所有者权限。');
      }
    } finally {
      if (current === request.current) {
        locked.current = false;
        setBusy(false);
      }
    }
  }, []);
  useEffect(() => {
    void load();
    return () => { request.current++; };
  }, [load]);

  const change = (scope: ToolScope) => void load(
    () => api.setToolLimit(scope.window_id, scope.revision, !scope.paused),
    scope.paused ? '已恢复此会话联网，之前的请求不会重发。' : '已暂停此会话的联网搜索和第三方插件。',
  );
  const decide: Decide = (id, choice, digest) => void load(() => api.mcpDecision(id, choice, digest));
  const total = data ? data.legacy.length + data.limits.length : 0;
  return (
    <SectionEditor label="工具活动分区" current={section} onSelect={setSection} sections={[
      { key: 'activity', label: '工具记录', detail: '运行状态与使用限制', icon: <LogsIcon /> },
      { key: 'agents', label: '持续事项', detail: '助手、额度与探测', icon: <SlidersIcon />, pending: agentDirty },
      { key: 'feed', label: '视频筛选', detail: '按当前人设选视频', icon: <LiveIcon /> },
    ]}>
      <EditorPane active={section === 'activity'}>
        <ToolStatus canGrant revision={data?.revision ?? 0} />
        <section className="tool-activity" aria-label="工具活动" aria-busy={busy}>
          <div className="tool-activity__nav">
            <button type="button" aria-pressed={!limited} onClick={() => setLimited(false)}>最近活动</button>
            <button type="button" aria-pressed={limited} onClick={() => setLimited(true)}>使用限制{total > 0 && <span> {total}</span>}</button>
            <button type="button" disabled={busy} aria-label="刷新工具活动" title="刷新工具活动"
              onClick={() => void load()}><RefreshIcon/></button>
          </div>
          {error && <p role="alert">{error}</p>}
          {note && <p role="status">{note}</p>}
          {!data && busy && <p role="status">正在读取…</p>}
          {data && !limited && (data.events.length
            ? data.events.map(item => <Recent key={item.id} item={item} busy={busy} change={change} decide={decide}/>)
            : <p>还没有工具活动。Ling 使用工具后会在这里留下记录。</p>)}
          {data && limited && <>
            {!total && <p>没有额外限制。</p>}
            {data.legacy.map(key => <div key={key} className="tool-limit">
              <div><strong>{limits[key]}</strong><small>{key === 'group_reply_delivery_enabled' ? '全局已停发 · 恢复后仅限有权限的群'
                : key === 'proactive_delivery_enabled' ? '全局已停发 · 保留勿扰与联系人限制' : '全局已关闭'}</small></div>
              <button type="button" disabled={busy} onClick={() => void load(
                () => api.restoreTool(key, data.revision), `已解除「${limits[key]}」的全局限制。`,
              )}>解除限制</button>
            </div>)}
            {data.limits.map(scope => <div className="tool-limit" key={scope.window_id}>
              <div><strong>{location(scope)} · {scope.window_id.slice(-6)}</strong><small>联网搜索和第三方插件已暂停</small></div>
              <button type="button" disabled={busy} onClick={() => change(scope)}>恢复联网</button>
            </div>)}
          </>}
        </section>
      </EditorPane>
      <EditorPane active={section === 'agents'}>
        <AgentSettings onDirtyChange={onDirtyChange} />
      </EditorPane>
      <EditorPane active={section === 'feed'}>
        <PersonaFeed />
      </EditorPane>
    </SectionEditor>
  );
}
