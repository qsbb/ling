import { useEffect, useState } from 'react';
import { api } from '../../api';
import { activityName } from '../../life/timelineModel';
import { formatDateTime } from '../../format';
import { draftStatus, pastWords, sourceLabel } from '../../living-evidence';
import type { LivingStateResponse, SelfAccount } from '../../types';
import type { ChatInspectorDrawerProps } from './ChatInspectorDrawer';

type ViewProps = Pick<ChatInspectorDrawerProps, 'session' | 'user' | 'variant' | 'messages' | 'heading'
  | 'latestActorMessage' | 'onOpenPromptForMessage'>;

type ReadState = { key: string; view: SelfAccount | null };

function useAccount(props: ViewProps) {
  const { session, user, messages, variant } = props;
  const windowId = user.role === 'owner' && session && !session.archived ? session.window_id : '';
  const [result, setResult] = useState<ReadState | null>(null);
  const [version, setVersion] = useState(0);
  const [hidden, setHidden] = useState(document.hidden);
  const group = variant === 'group';
  // A retraction or a retry can change the evidence without changing the number of messages.
  // Do not refetch for each streaming token.
  const key = JSON.stringify([
    user.id, user.subject_id, session?.actor_id, session?.session_id, windowId, group, version,
    messages.map(m => [m.messageId ?? m.key, m.attempt, m.state, m.recalledAt, m.speechDeliveryState]),
  ]);
  const refresh = () => setVersion(v => v + 1);
  useEffect(() => {
    const update = () => {
      setHidden(document.hidden);
      if (!document.hidden) refresh();
    };
    document.addEventListener('visibilitychange', update);
    return () => document.removeEventListener('visibilitychange', update);
  }, []);
  useEffect(() => {
    if (!windowId || hidden) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // The same conversation can change on another device. Recheck while the
    // inspector is open, at the same cadence as the private work reader.
    async function read() {
      try {
        const view = await api.livingSelfCanon(signal, windowId);
        if (signal.aborted) return;
        const mismatch = (view.scope === 'private' && group) || (view.scope === 'group' && !group);
        const current = view.scope && !mismatch ? view : null;
        setResult({ key, view: current });
        if (current?.scope === 'private' || current?.scope === 'group') timer = setTimeout(read, 5000);
      } catch {
        if (!signal.aborted) setResult({ key, view: null });
      }
    }
    void read();
    return () => { clearTimeout(timer); controller.abort(); };
  }, [key, windowId, group, hidden]);
  const current = !hidden && windowId && result?.key === key ? result : null;
  return { view: current?.view, loading: !!windowId && !current, refresh, canRead: !!windowId };
}

function CurrentState({ state }: { state: LivingStateResponse }) {
  const battery = Number.isFinite(state.social_battery)
    ? Math.max(0, Math.min(100, Math.round(state.social_battery * 100))) : null;
  const batteryLabel = '社交电量（' + sourceLabel(state.battery_source) + '）';
  return (
    <div className="chat-inspector__pov-block">
      <div className="chat-inspector__chips">
        <span className="chat-inspector__pill">心情（{sourceLabel(state.mood_source)}） {state.mood_label || '—'}</span>
        {battery !== null && <span className="chat-inspector__pill">{batteryLabel} {battery}%</span>}
      </div>
      {battery !== null && (
        <div className="chat-inspector__battery" role="progressbar" aria-label={batteryLabel}
          aria-valuenow={battery} aria-valuemin={0} aria-valuemax={100}>
          <span className="chat-inspector__battery-fill" style={{ width: battery + '%' }} />
        </div>
      )}
      {state.current_obsessions?.length > 0 && (
        <p className="chat-inspector__note">心头惦记 · {state.current_obsessions.slice(0, 3).map(o => o.topic).join(' · ')}</p>
      )}
    </div>
  );
}

const explanations = {
  private: '当前私聊可回看的资料。每轮实际使用的内容可能不同。',
  group: '群聊只显示公开自述。私聊、个人草稿和个人经历保持私密。',
  sealed: '当前会话已隔离，不读取跨会话资料。',
  restricted: '当前会话不提供个人资料。',
  clearing: '记忆清理中，暂时不显示过往资料。',
};

function RecentActivity({ view }: { view: SelfAccount }) {
  const experiences = view.experiences ?? [];
  const labels: Record<string, string> = {
    tool_receipt: '工具回执', user_stated: '用户确认', user_statement: '用户确认', simulated: '模拟生活',
  };
  return (
    <div className="chat-inspector__card">
      <h3 className="chat-inspector__card-title">最近一天的经历</h3>
      {experiences.map((item, i) => (
        <div key={i} className="chat-inspector__pov-block">
          <span className="chat-inspector__hint">
            {formatDateTime(item.occurred_at)} · {labels[item.origin] ?? '活动记录'}
          </span>
          <p className="chat-inspector__note">{item.summary.replace(/^([a-z_]+)：/, (_m, kind) => activityName(kind) + ' · ')}</p>
        </div>
      ))}
      {!experiences.length && <p className="chat-inspector__note">这里还没有可核对的完成记录。</p>}
      {view.simulation && (
        <p className="chat-inspector__note">
          <span className="chat-inspector__tag">模拟生活</span>{view.simulation}
        </p>
      )}
    </div>
  );
}

export function ChatPointOfView(props: ViewProps) {
  const { heading, latestActorMessage, onOpenPromptForMessage } = props;
  const latest = latestActorMessage?.recalledAt || latestActorMessage?.state !== 'completed' ? null : latestActorMessage;
  const { view, loading, refresh, canRead } = useAccount(props);
  const privateView = view?.scope === 'private' ? view : null;
  const entries = view?.scope === 'group'
    ? view.entries.filter(entry => entry.visibility === 'actor_public') : privateView?.entries;
  return (
    <section className="chat-inspector__stack" data-testid="chat-pov-panel" aria-label="Ling 的第一视角">
      <div className="chat-inspector__card">
        <div className="chat-inspector__card-head">
          <h3 className="chat-inspector__card-title">此刻的视角</h3>
          {canRead && (
            <button type="button" className="chat-inspector__inline-btn" disabled={loading} onClick={refresh}>
              {loading ? '同步中…' : '刷新'}
            </button>
          )}
        </div>
        <p className="chat-inspector__note" role="status">
          {!canRead ? '请打开一个可用会话。' : loading ? '正在核对当前会话…'
            : view?.scope ? explanations[view.scope] : '暂时无法核对当前会话，请刷新重试。'}
        </p>
        {privateView?.state && <CurrentState state={privateView.state} />}
        {latest && (
          <div className="chat-inspector__card-head">
            <span className="chat-inspector__hint">{heading?.badge || '本会话'} · 上一条回复</span>
            <button type="button" className="chat-inspector__inline-btn" data-testid="chat-pov-open-prompt"
              onClick={event => onOpenPromptForMessage(latest, event.currentTarget)}>
              查看完整视野 →
            </button>
          </div>
        )}
      </div>
      {entries && (
        <div className="chat-inspector__card">
          <h3 className="chat-inspector__card-title">她当时怎么说</h3>
          {entries.length ? entries.map(entry => {
            const { text, source } = pastWords(entry);
            return (
              <div key={entry.entry_id} className="chat-inspector__pov-block">
                <span className="chat-inspector__hint">{source}</span>
                <p className={entry.basis === 'said' ? 'chat-inspector__quote' : 'chat-inspector__note'}>{text}</p>
                {privateView && entry.progress && (
                  <p className="chat-inspector__note">关联活动 · {entry.progress}</p>
                )}
              </div>
            );
          }) : <p className="chat-inspector__note">这里还没有可回看的自述。</p>}
          {entries.length > 0 && <p className="chat-inspector__hint">过去的说法可能改变。提过的打算还需核对进展。</p>}
        </div>
      )}
      {privateView && <RecentActivity view={privateView} />}
      {privateView?.drafts?.length ? (
        <div className="chat-inspector__card">
          <h3 className="chat-inspector__card-title">私聊草稿</h3>
          {privateView.drafts.map(draft => (
            <p key={draft.draft_id} className="chat-inspector__note">
              <span className="chat-inspector__tag">{draftStatus(draft)}</span>{draft.text}
            </p>
          ))}
        </div>
      ) : null}
    </section>
  );
}
