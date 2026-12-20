import { useCallback, useEffect, useState, type ReactElement } from 'react';
import { api } from '../../api';
import { copyPlainText } from '../../clipboard';
import { formatSessionTime } from '../../format';
import { draftStatus, sourceLabel } from '../../living-evidence';
import type {
  LivingStateResponse,
  SelfCanonRecord,
  SessionRecord,
  UnsentDraftRecord,
  UserInfo,
} from '../../types';
import type { UiMessage } from '../../useChat';
import type { DialogueVariant } from '../MessageList';
import { PromptDrawer } from '../PromptDrawer';
import { unavailableLabel, type SessionHeading } from '../SessionSidebar';
import { WindowPolicy } from '../WindowPolicy';
import { InChatSearchPanel } from './InChatSearchPanel';
import './chat-inspector.css';

export type InspectorTab = 'overview' | 'pov' | 'settings' | 'search' | 'prompt';

export interface ChatInspectorDrawerProps {
  tab: InspectorTab | null;
  onTabChange: (tab: InspectorTab | null) => void;
  onClose: () => void;
  session: SessionRecord | null;
  heading: SessionHeading | null;
  variant: DialogueVariant;
  user: UserInfo;
  messages: UiMessage[];
  latestActorMessage: UiMessage | null;
  hasMoreHistory: boolean;
  loadingOlder: boolean;
  onLoadOlder: () => void;
  onJumpToMessage: (messageId: string) => void;
  canEditPolicy: boolean;
  groupReplyLimit?: number | null;
  onebotDeferred: boolean;
  allowWorldbook: boolean;
  accessTarget?: { kind: 'group' | 'private'; id: string };
  onGroupReplyLimitSaved: () => void;
  promptEnabled: boolean;
  promptMessageId: string | null;
  onOpenPromptForMessage: (message: UiMessage, trigger: HTMLElement) => void;
  density: 'comfortable' | 'compact';
  onDensityChange: (density: 'comfortable' | 'compact') => void;
  onArchiveSession?: (sessionId: string) => Promise<void>;
  onUnarchiveSession?: (sessionId: string) => Promise<void>;
}

function roleLabel(role: string): string {
  if (role === 'owner') return '所有者';
  if (role === 'admin') return '管理员';
  return '成员';
}

function channelLabel(session: SessionRecord | null, heading: SessionHeading | null): string {
  const badge = heading?.badge ?? '对话';
  const channel = (session?.channel ?? '').trim();
  if (!channel || channel === 'web') return badge;
  return `${badge} · ${channel}`;
}

export function ChatInspectorDrawer({
  tab,
  onTabChange,
  onClose,
  session,
  heading,
  variant,
  user,
  messages,
  latestActorMessage,
  hasMoreHistory,
  loadingOlder,
  onLoadOlder,
  onJumpToMessage,
  canEditPolicy,
  groupReplyLimit,
  onebotDeferred,
  allowWorldbook,
  accessTarget,
  onGroupReplyLimitSaved,
  promptEnabled,
  promptMessageId,
  onOpenPromptForMessage,
  density,
  onDensityChange,
  onArchiveSession,
  onUnarchiveSession,
}: ChatInspectorDrawerProps): ReactElement | null {
  const [povLoading, setPovLoading] = useState(false);
  const [povState, setPovState] = useState<LivingStateResponse | null>(null);
  const [povCanon, setPovCanon] = useState<SelfCanonRecord[]>([]);
  const [povDrafts, setPovDrafts] = useState<UnsentDraftRecord[]>([]);
  const [copiedKey, setCopiedKey] = useState(false);
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [archiveBusy, setArchiveBusy] = useState(false);
  const [archiveError, setArchiveError] = useState<string | null>(null);

  const loadPov = useCallback(async () => {
    if (!promptEnabled) return;
    setPovLoading(true);
    const [stateRes, canonRes, draftsRes] = await Promise.allSettled([
      api.livingState(),
      api.livingSelfCanon(),
      api.livingUnsentDrafts(),
    ]);
    if (stateRes.status === 'fulfilled') setPovState(stateRes.value);
    if (canonRes.status === 'fulfilled') setPovCanon(canonRes.value.entries ?? []);
    if (draftsRes.status === 'fulfilled') setPovDrafts(draftsRes.value.drafts ?? []);
    setPovLoading(false);
  }, [promptEnabled]);

  useEffect(() => {
    if (tab !== 'pov' || !promptEnabled) return;
    void loadPov();
  }, [tab, promptEnabled, loadPov, messages.length]);

  useEffect(() => {
    setConfirmArchive(false);
    setArchiveError(null);
    setCopiedKey(false);
  }, [session?.session_id]);

  useEffect(() => {
    if (tab === null || tab === 'prompt') return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
      }
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [tab, onClose]);

  const promptDrawer = promptEnabled ? (
    <PromptDrawer open={tab === 'prompt'} messageId={promptMessageId} onClose={onClose} />
  ) : null;

  if (tab === null || tab === 'prompt') {
    if (!promptDrawer) return null;
    return (
      <>
        {null}
        {promptDrawer}
      </>
    );
  }

  const effectiveTab: Exclude<InspectorTab, 'prompt'> =
    tab === 'pov' && !promptEnabled
      ? 'overview'
      : tab === 'settings' && !canEditPolicy
        ? 'overview'
        : tab;

  const sessionKey = heading?.subtitle ?? session?.session_id ?? '';
  const unavailable = session ? unavailableLabel(session) : null;
  const batteryPercent =
    povState && Number.isFinite(povState.social_battery)
      ? Math.max(0, Math.min(100, Math.round(povState.social_battery * 100)))
      : null;

  const handleCopyKey = async () => {
    if (!sessionKey) return;
    const ok = await copyPlainText(sessionKey);
    if (ok) {
      setCopiedKey(true);
      window.setTimeout(() => setCopiedKey(false), 1800);
    }
  };

  const handleArchiveAction = async () => {
    if (!session || archiveBusy) return;
    setArchiveBusy(true);
    setArchiveError(null);
    try {
      if (session.archived) {
        if (onUnarchiveSession) await onUnarchiveSession(session.session_id);
      } else {
        if (onArchiveSession) await onArchiveSession(session.session_id);
      }
      setConfirmArchive(false);
    } catch (error) {
      setArchiveError(error instanceof Error ? error.message : '操作失败，请稍后重试');
    } finally {
      setArchiveBusy(false);
    }
  };

  return (
    <>
      <div
        className="chat-inspector"
        data-testid="chat-inspector"
        data-tab={effectiveTab}
      >
      <button
        type="button"
        className="chat-inspector__scrim"
        aria-label="收起检查器"
        onClick={onClose}
      />
      <aside
        className="chat-inspector__panel"
        role="complementary"
        aria-label="会话检查器"
        data-testid="chat-inspector-panel"
      >
        <header className="chat-inspector__head">
          <div className="chat-inspector__tabs" role="tablist" aria-label="会话工具切换">
            <button
              type="button"
              role="tab"
              aria-selected={effectiveTab === 'overview'}
              className={`chat-inspector__tab${effectiveTab === 'overview' ? ' is-active' : ''}`}
              data-testid="inspector-tab-overview"
              onClick={() => onTabChange('overview')}
            >
              概览
            </button>
            {promptEnabled ? (
              <button
                type="button"
                role="tab"
                aria-selected={effectiveTab === 'pov'}
                className={`chat-inspector__tab${effectiveTab === 'pov' ? ' is-active' : ''}`}
                data-testid="inspector-tab-pov"
                onClick={() => onTabChange('pov')}
              >
                她的视角
              </button>
            ) : null}
            {canEditPolicy ? (
              <button
                type="button"
                role="tab"
                aria-selected={effectiveTab === 'settings'}
                className={`chat-inspector__tab${effectiveTab === 'settings' ? ' is-active' : ''}`}
                data-testid="inspector-tab-settings"
                onClick={() => onTabChange('settings')}
              >
                设置
              </button>
            ) : null}
            <button
              type="button"
              role="tab"
              aria-selected={effectiveTab === 'search'}
              className={`chat-inspector__tab${effectiveTab === 'search' ? ' is-active' : ''}`}
              data-testid="inspector-tab-search"
              onClick={() => onTabChange('search')}
            >
              搜索
            </button>
          </div>
          <button
            type="button"
            className="chat-inspector__close"
            aria-label="收起面板"
            data-testid="chat-inspector-close"
            onClick={onClose}
          >
            ×
          </button>
        </header>

        <div className="chat-inspector__body">
          {effectiveTab === 'overview' ? (
            <div className="chat-inspector__stack">
              <section className="chat-inspector__card" aria-label="会话信息">
                <div className="chat-inspector__card-head">
                  <h3 className="chat-inspector__card-title">
                    {heading?.title ?? '当前会话'}
                  </h3>
                  <span className="chat-inspector__badge">
                    {unavailable ?? heading?.badge ?? '对话'}
                  </span>
                </div>
                {session?.archived ? (
                  <p className="chat-inspector__status chat-inspector__status--warn">
                    已归档 · 仅可浏览历史记录
                  </p>
                ) : session?.receive_only ? (
                  <p className="chat-inspector__status">
                    只读观察窗口 · 不会回复外部消息
                  </p>
                ) : null}

                <dl className="chat-inspector__dl" data-testid="session-details">
                  <div className="chat-inspector__dl-row">
                    <dt>类型</dt>
                    <dd>{channelLabel(session, heading)}</dd>
                  </div>
                  <div className="chat-inspector__dl-row">
                    <dt>消息数</dt>
                    <dd>{session ? `${session.message_count} 条` : `${messages.length} 条`}</dd>
                  </div>
                  {session?.updated_at ? (
                    <div className="chat-inspector__dl-row">
                      <dt>最近活跃</dt>
                      <dd>{formatSessionTime(session.updated_at)}</dd>
                    </div>
                  ) : null}
                  {sessionKey ? (
                    <div className="chat-inspector__dl-row chat-inspector__dl-row--key">
                      <dt>会话键</dt>
                      <dd>
                        <code className="chat-inspector__code" title={sessionKey}>
                          {sessionKey}
                        </code>
                        <button
                          type="button"
                          className="chat-inspector__inline-btn"
                          onClick={() => void handleCopyKey()}
                        >
                          {copiedKey ? '已复制' : '复制'}
                        </button>
                      </dd>
                    </div>
                  ) : null}
                  <div className="chat-inspector__dl-row">
                    <dt>当前账号</dt>
                    <dd>
                      {user.display_name || user.username}（{roleLabel(user.role)}）
                    </dd>
                  </div>
                </dl>
              </section>

              <section className="chat-inspector__card" aria-label="阅读外观">
                <div className="chat-inspector__card-head">
                  <h3 className="chat-inspector__card-title">消息密度</h3>
                </div>
                <p className="chat-inspector__hint">
                  切换对话气泡间距与留白，立即生效并保存在本地。
                </p>
                <div className="chat-inspector__segmented" role="group" aria-label="消息密度">
                  <button
                    type="button"
                    className={`chat-inspector__seg-btn${density === 'comfortable' ? ' is-active' : ''}`}
                    aria-pressed={density === 'comfortable'}
                    data-testid="density-comfortable"
                    onClick={() => onDensityChange('comfortable')}
                  >
                    舒适
                  </button>
                  <button
                    type="button"
                    className={`chat-inspector__seg-btn${density === 'compact' ? ' is-active' : ''}`}
                    aria-pressed={density === 'compact'}
                    data-testid="density-compact"
                    onClick={() => onDensityChange('compact')}
                  >
                    紧凑
                  </button>
                </div>
              </section>

              {session &&
              ((session.archived && onUnarchiveSession) ||
                (!session.archived && onArchiveSession)) ? (
                <section className="chat-inspector__card" aria-label="会话管理">
                  <div className="chat-inspector__card-head">
                    <h3 className="chat-inspector__card-title">会话管理</h3>
                  </div>
                  {session.archived ? (
                    <>
                      <p className="chat-inspector__hint">
                        恢复后可重新在对话栏中继续发送消息。
                      </p>
                      <button
                        type="button"
                        className="button button--small"
                        data-testid="inspector-unarchive-btn"
                        disabled={archiveBusy}
                        onClick={() => void handleArchiveAction()}
                      >
                        {archiveBusy ? '恢复中…' : '取消归档'}
                      </button>
                    </>
                  ) : confirmArchive ? (
                    <div className="chat-inspector__confirm">
                      <p className="chat-inspector__hint">
                        归档后将从常用列表收起，历史记录仍会保留。确认归档？
                      </p>
                      <div className="chat-inspector__confirm-actions">
                        <button
                          type="button"
                          className="button button--small chat-inspector__danger-btn"
                          data-testid="inspector-archive-confirm"
                          disabled={archiveBusy}
                          onClick={() => void handleArchiveAction()}
                        >
                          {archiveBusy ? '归档中…' : '确认归档'}
                        </button>
                        <button
                          type="button"
                          className="button button--small"
                          disabled={archiveBusy}
                          onClick={() => setConfirmArchive(false)}
                        >
                          取消
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <p className="chat-inspector__hint">
                        将不再活跃的对话归档收纳，不删除任何消息。
                      </p>
                      <button
                        type="button"
                        className="button button--small"
                        data-testid="inspector-archive-btn"
                        disabled={archiveBusy}
                        onClick={() => setConfirmArchive(true)}
                      >
                        归档会话
                      </button>
                    </>
                  )}
                  {archiveError ? (
                    <p className="chat-inspector__error" role="alert">
                      {archiveError}
                    </p>
                  ) : null}
                </section>
              ) : null}
            </div>
          ) : null}

          {effectiveTab === 'pov' && promptEnabled ? (
            <section
              className="chat-inspector__stack"
              data-testid="chat-pov-panel"
              aria-label="Ling 的第一视角"
            >
              <div className="chat-inspector__card">
                <div className="chat-inspector__card-head">
                  <h3 className="chat-inspector__card-title">此刻状态</h3>
                  <button
                    type="button"
                    className="chat-inspector__inline-btn"
                    disabled={povLoading}
                    onClick={() => void loadPov()}
                  >
                    {povLoading ? '同步中…' : '刷新'}
                  </button>
                </div>
                {povState ? (
                  <div className="chat-inspector__pov-block">
                    <div className="chat-inspector__chips">
                      <span className="chat-inspector__pill">
                        心情（{sourceLabel(povState.mood_source)}） {povState.mood_label || '—'}
                      </span>
                      {batteryPercent !== null ? (
                        <span className="chat-inspector__pill">
                          社交电量（{sourceLabel(povState.battery_source)}） {batteryPercent}%
                        </span>
                      ) : null}
                    </div>
                    {batteryPercent !== null ? (
                      <div
                        className="chat-inspector__battery"
                        role="progressbar"
                        aria-label={`社交电量（${sourceLabel(povState.battery_source)}）`}
                        aria-valuenow={batteryPercent}
                        aria-valuemin={0}
                        aria-valuemax={100}
                      >
                        <span
                          className="chat-inspector__battery-fill"
                          style={{ width: `${batteryPercent}%` }}
                        />
                      </div>
                    ) : null}
                    {povState.current_obsessions?.length ? (
                      <p className="chat-inspector__note">
                        心头惦记：
                        {povState.current_obsessions
                          .slice(0, 3)
                          .map((item) => item.topic)
                          .join(' · ')}
                      </p>
                    ) : (
                      <p className="chat-inspector__note">
                        此刻没有额外分心的念头，正专注看着当前对话。
                      </p>
                    )}
                  </div>
                ) : (
                  <p className="chat-inspector__note">
                    {povLoading ? '正在读取她的此刻状态…' : '暂未读取到动态状态。'}
                  </p>
                )}
              </div>

              <div className="chat-inspector__card">
                <div className="chat-inspector__card-head">
                  <h3 className="chat-inspector__card-title">我刚才看到了什么</h3>
                  {latestActorMessage ? (
                    <button
                      type="button"
                      className="chat-inspector__inline-btn"
                      data-testid="chat-pov-open-prompt"
                      onClick={(event) =>
                        onOpenPromptForMessage(latestActorMessage, event.currentTarget)
                      }
                    >
                      查看完整视野 →
                    </button>
                  ) : null}
                </div>
                <div className="chat-inspector__chips">
                  <span className="chat-inspector__pill">
                    {heading?.badge ? `${heading.badge}窗口` : '当前窗口'}
                  </span>
                  <span className="chat-inspector__pill">
                    {variant === 'group'
                      ? '仅公开记忆（不泄私聊）'
                      : '私聊视野（含私聊隔离记忆）'}
                  </span>
                </div>
                {latestActorMessage ? (
                  <p className="chat-inspector__quote">
                    「{latestActorMessage.text.trim().slice(0, 72)}
                    {latestActorMessage.text.trim().length > 72 ? '…' : ''}」
                  </p>
                ) : (
                  <p className="chat-inspector__note">
                    本会话还没有她的回复，发一句话后即可查看她的完整输入视野。
                  </p>
                )}
                <p className="chat-inspector__hint">
                  点「查看完整视野」可核对她这一轮看到的记忆召回、仅作语气参考与工具结果。
                </p>
              </div>

              <div className="chat-inspector__card">
                <div className="chat-inspector__card-head">
                  <h3 className="chat-inspector__card-title">草稿与自述</h3>
                  <span className="chat-inspector__count">
                    台账 {povCanon.length} · 草稿 {povDrafts.length}
                  </span>
                </div>
                {povDrafts.length > 0 ? (
                  <div className="chat-inspector__pov-list">
                    {povDrafts.slice(0, 3).map((draft) => (
                      <p key={draft.draft_id} className="chat-inspector__note">
                        <span className="chat-inspector__tag">{draftStatus(draft)}</span>
                        {draft.text.slice(0, 64)}
                        {draft.text.length > 64 ? '…' : ''}
                      </p>
                    ))}
                  </div>
                ) : null}
                {povCanon.length > 0 ? (
                  <div className="chat-inspector__pov-list">
                    {povCanon.slice(0, 4).map((entry) => (
                      <p key={entry.entry_id} className="chat-inspector__note">
                        <span className="chat-inspector__tag">
                          {entry.visibility === 'subject_private' ? '私聊自述' : '公开自述'}
                        </span>
                        {entry.statement.slice(0, 64)}
                        {entry.statement.length > 64 ? '…' : ''}
                      </p>
                    ))}
                  </div>
                ) : povDrafts.length === 0 ? (
                  <p className="chat-inspector__note">暂无草稿或近期自述记录。</p>
                ) : null}
              </div>
            </section>
          ) : null}

          {effectiveTab === 'settings' && canEditPolicy && session ? (
            <div
              className="chat-inspector__settings"
              id="active-window-policy"
              data-testid="session-settings"
            >
              <WindowPolicy
                key={session.session_id}
                sessionId={session.session_id}
                groupReplyLimit={groupReplyLimit}
                onebotDeferred={onebotDeferred}
                allowWorldbook={allowWorldbook}
                accessTarget={accessTarget}
                onGroupReplyLimitSaved={onGroupReplyLimitSaved}
                onClose={onClose}
              />
            </div>
          ) : null}

          {effectiveTab === 'search' ? (
            <InChatSearchPanel
              sessionId={session?.session_id ?? null}
              messages={messages}
              hasMoreHistory={hasMoreHistory}
              loadingOlder={loadingOlder}
              onLoadOlder={onLoadOlder}
              onJumpToMessage={onJumpToMessage}
            />
          ) : null}
        </div>
      </aside>
      </div>
      {promptDrawer}
    </>
  );
}
