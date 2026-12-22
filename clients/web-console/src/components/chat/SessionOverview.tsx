import { useEffect, useState } from 'react';
import { copyPlainText } from '../../clipboard';
import { formatSessionTime } from '../../format';
import type { SessionRecord } from '../../types';
import { PencilIcon } from '../Icons';
import { avatarInitial, avatarTone } from '../MessageList';
import { PlatformAvatar } from '../PlatformAvatar';
import { unavailableLabel, type SessionHeading } from '../SessionSidebar';
import type { ChatInspectorDrawerProps } from './ChatInspectorDrawer';

type OverviewProps = Pick<ChatInspectorDrawerProps,
  | 'session' | 'heading' | 'avatarText' | 'user' | 'messages' | 'variant'
  | 'onJumpToMessage' | 'onRename' | 'onPinSession' | 'overviewActions'
  | 'density' | 'onDensityChange' | 'onArchiveSession' | 'onUnarchiveSession'
>;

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

// 群聊仅从当前已加载的发言中找人，不能用它推算群成员总数。
function RecentSpeakers({ messages, onJumpToMessage }: Pick<OverviewProps, 'messages' | 'onJumpToMessage'>) {
  const [expanded, setExpanded] = useState(false);
  const speakers = new Map<string, { name: string; avatar?: string | null; target: string }>();
  for (let index = messages.length - 1; index >= 0; index--) {
    const message = messages[index];
    if (!message) continue;
    const id = message.senderId?.trim();
    if (!id || speakers.has(id) || message.role !== 'user' || !message.messageId ||
        message.system || message.local || message.recalledAt) continue;
    speakers.set(id, {
      name: message.senderName?.trim() || id,
      avatar: message.senderAvatarUrl,
      target: message.messageId,
    });
  }
  if (!speakers.size) return null;
  const preview = 5;
  return (
    <section className="chat-inspector__card" aria-label="最近发言">
      <div className="chat-inspector__card-head">
        <h3 className="chat-inspector__card-title">最近发言</h3>
        {speakers.size > preview && (
          <button type="button" className="chat-inspector__inline-btn" aria-expanded={expanded}
            onClick={() => setExpanded(!expanded)}>
            {expanded ? '收起' : '展开'}
          </button>
        )}
      </div>
      <div className="session-overview__speakers">
        {Array.from(speakers).slice(0, expanded ? speakers.size : preview).map(([id, { name, avatar, target }]) => {
          const label = name === id ? id : `${name}（${id}）`;
          return (
            <button key={id} type="button" title={`定位到 ${label} 的最近发言`}
              aria-label={`定位到 ${label} 的最近发言`} onClick={() => onJumpToMessage(target)}>
              <span className="session-overview__avatar" data-tone={avatarTone(id)} aria-hidden="true">
                <PlatformAvatar url={avatar} fallback={avatarInitial(name)} />
              </span>
              <span>{name}</span>
            </button>
          );
        })}
      </div>
    </section>
  );
}

export function SessionOverview({
  session, heading, avatarText, user, messages, variant, onJumpToMessage,
  onRename, onPinSession, overviewActions, density, onDensityChange, onArchiveSession, onUnarchiveSession,
}: OverviewProps) {
  const [copyLabel, setCopyLabel] = useState('复制');
  const [pinBusy, setPinBusy] = useState(false);
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [archiveBusy, setArchiveBusy] = useState(false);
  const [archiveError, setArchiveError] = useState<string | null>(null);

  const sessionKey = heading?.subtitle ?? session?.session_id ?? '';
  const unavailable = session ? unavailableLabel(session) : null;
  const peer = session?.peer_id?.trim();
  const showPeer = peer && variant !== 'web' && heading?.title !== `${heading?.badge} ${peer}`;
  const peerLabel = variant === 'group' ? (session?.channel === 'onebot' ? '群号' : '群 ID') : '对方账号';

  useEffect(() => {
    if (copyLabel === '复制') return;
    const timer = window.setTimeout(() => setCopyLabel('复制'), 1800);
    return () => window.clearTimeout(timer);
  }, [copyLabel]);

  const handleCopyKey = async () => {
    if (!sessionKey) return;
    const ok = await copyPlainText(sessionKey);
    setCopyLabel(ok ? '已复制' : '复制失败');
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
    <div className="chat-inspector__stack session-overview">
      <section className="chat-inspector__card" data-testid="session-details">
        <div className="session-overview__identity">
          <span className="session-overview__avatar" aria-hidden="true">
            <PlatformAvatar url={session?.avatar_url} fallback={avatarText || avatarInitial(heading?.title)} />
          </span>
          <div>
            <h3 title={heading?.title}>{heading?.title ?? '当前会话'}</h3>
            <span>{showPeer ? `${peerLabel} ${peer}` : channelLabel(session, heading)}</span>
          </div>
          {onRename && (
            <button type="button" className="ghost-button" title="修改 Ling 中的会话名称" onClick={onRename}>
              <PencilIcon /> 改名
            </button>
          )}
        </div>
        {unavailable && <p className="chat-inspector__status chat-inspector__status--warn">{unavailable}</p>}
        {session?.archived ? (
          <p className="chat-inspector__status chat-inspector__status--warn">
            已归档 · 仅可浏览历史记录
          </p>
        ) : session?.receive_only ? (
          <p className="chat-inspector__status">
            只读观察窗口 · 不会回复外部消息
          </p>
        ) : null}
      </section>

      {variant === 'group' && <RecentSpeakers messages={messages} onJumpToMessage={onJumpToMessage} />}

      <section className="chat-inspector__card session-overview__options">
        {session && onPinSession && (
          <button type="button" role="switch" aria-checked={Boolean(session.pinned)}
            className="session-overview__row" disabled={pinBusy || archiveBusy}
            onClick={async () => {
              setPinBusy(true);
              try { await onPinSession(session.session_id, !session.pinned); }
              finally { setPinBusy(false); }
            }}>
            置顶会话
            <span className="session-overview__switch" aria-hidden="true" />
          </button>
        )}
        <div className="session-overview__row" title="适用于本机所有会话">
          消息密度
          <div className="chat-inspector__segmented" role="group" aria-label="消息密度">
            {(['comfortable', 'compact'] as const).map(value => (
              <button key={value} type="button" data-testid={`density-${value}`}
                className={`chat-inspector__seg-btn${density === value ? ' is-active' : ''}`}
                aria-pressed={density === value} onClick={() => onDensityChange(value)}>
                {value === 'comfortable' ? '舒适' : '紧凑'}
              </button>
            ))}
          </div>
        </div>
      </section>

      <div className="chat-inspector__card chat-inspector__actions">{overviewActions}</div>
      <details className="chat-inspector__card session-overview__details">
        <summary>会话详情</summary>
        <dl className="chat-inspector__dl">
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
          {session?.sending_account && (
            <div className="chat-inspector__dl-row">
              <dt>发送账号</dt>
              <dd>{session.sending_account}</dd>
            </div>
          )}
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
                  {copyLabel}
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
      </details>

      {session && (session.archived ? onUnarchiveSession : onArchiveSession) && (
        <section className="chat-inspector__card session-overview__archive" aria-label="会话管理">
          {session.archived ? (
            <button type="button" className="ghost-button" data-testid="inspector-unarchive-btn"
              disabled={archiveBusy} onClick={() => void handleArchiveAction()}>
              {archiveBusy ? '恢复中…' : '取消归档'}
            </button>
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
            <button type="button" className="ghost-button" data-testid="inspector-archive-btn"
              disabled={archiveBusy || pinBusy} onClick={() => setConfirmArchive(true)}>
              归档会话
            </button>
          )}
          {archiveError && <p className="chat-inspector__error" role="alert">{archiveError}</p>}
        </section>
      )}
    </div>
  );
}
