import { useCallback, useEffect, useState, type ReactElement } from 'react';
import { api } from '../../api';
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
import { CloseIcon } from '../Icons';
import { PromptDrawer } from '../PromptDrawer';
import type { SessionHeading } from '../SessionSidebar';
import { WindowPolicy } from '../WindowPolicy';
import { InChatSearchPanel } from './InChatSearchPanel';
import { SessionOverview } from './SessionOverview';
import './chat-inspector.css';

export const inspectorTitles = {
  overview: '会话信息',
  pov: '她的视角',
  settings: '会话设置',
  search: '搜索消息',
};
export type InspectorTab = keyof typeof inspectorTitles | 'prompt';

export interface ChatInspectorDrawerProps {
  tab: InspectorTab | null;
  avatarText?: string;
  onRename?: () => void;
  onPinSession?: (sessionId: string, pinned: boolean) => Promise<void>;
  overviewActions?: React.ReactNode;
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

export function ChatInspectorDrawer(props: ChatInspectorDrawerProps): ReactElement | null {
  const {
    tab,
    onClose,
    session,
    heading,
    variant,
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
  } = props;
  const [povLoading, setPovLoading] = useState(false);
  const [povState, setPovState] = useState<LivingStateResponse | null>(null);
  const [povCanon, setPovCanon] = useState<SelfCanonRecord[]>([]);
  const [povDrafts, setPovDrafts] = useState<UnsentDraftRecord[]>([]);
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
    if (tab === null || tab === 'prompt') return;
    const onKeyDown = (event: KeyboardEvent) => {
      // 取阅作品等原生对话框应先处理自己的 Escape。
      if (event.key === 'Escape' && !document.querySelector('dialog[open]')) {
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

  const batteryPercent =
    povState && Number.isFinite(povState.social_battery)
      ? Math.max(0, Math.min(100, Math.round(povState.social_battery * 100)))
      : null;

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
        id="chat-inspector-panel"
        aria-labelledby="chat-inspector-title"
        data-testid="chat-inspector-panel"
      >
        <header className="chat-inspector__head">
          <h2 id="chat-inspector-title">{inspectorTitles[effectiveTab]}</h2>
          <button
            type="button"
            className="chat-inspector__close"
            aria-label="关闭面板"
            data-testid="chat-inspector-close"
            onClick={onClose}
          >
            <CloseIcon />
          </button>
        </header>

        <div key={effectiveTab} className="chat-inspector__body">
          {effectiveTab === 'overview' && (
            <SessionOverview key={session?.session_id} {...props} />
          )}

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
