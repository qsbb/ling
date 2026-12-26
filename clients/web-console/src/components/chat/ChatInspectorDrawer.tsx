import { useEffect, type ReactElement } from 'react';
import { ChatPointOfView } from './ChatPointOfView';
import type { SessionRecord, UserInfo } from '../../types';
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
    messages,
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
  } = props;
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
            <ChatPointOfView {...props} />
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
