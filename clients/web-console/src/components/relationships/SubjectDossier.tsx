import { useEffect, useId, useMemo } from 'react';
import { summarizeSubject } from '../../relationshipSummary';
import type { SubjectRow, UserInfo } from '../../types';
import { NotesEditor } from './RelationshipSettings';
import { useTabFocus } from '../PageTabs';
import { PencilIcon } from '../Icons';
import { PersonProfile } from '../PersonProfile';
import { SubjectDetail } from '../SubjectDetail';
import {
  DOSSIER_TABS,
  mergedMembersLabel,
  trustLabel,
  trustToneClass,
  type DossierTab,
} from './helpers';

interface SubjectDossierProps {
  subject: SubjectRow;
  mergedIntoName: string | null;
  viewer?: Pick<UserInfo, 'role' | 'subject_id'> | undefined;
  dossierTab: DossierTab;
  onDossierTabChange: (tab: DossierTab) => void;
  busy: boolean;
  onRename: (subject: SubjectRow) => void;
  onMerge: (subject: SubjectRow) => void;
  onUnmerge: (subject: SubjectRow) => void;
  onOpenMemory: (subject: SubjectRow) => void;
}

export function SubjectDossier({
  subject,
  mergedIntoName,
  viewer,
  dossierTab,
  onDossierTabChange,
  busy,
  onRename,
  onMerge,
  onUnmerge,
  onOpenMemory,
}: SubjectDossierProps) {
  const summary = useMemo(() => summarizeSubject(subject), [subject]);
  const canViewProfile = Boolean(
    viewer &&
      !subject.merged_into &&
      (viewer.role === 'owner' || viewer.subject_id === subject.subject_id),
  );

  const unavailable = (dossierTab === 'notes' && viewer?.role !== 'owner') ||
    ((dossierTab === 'notes' || dossierTab === 'profile') && !canViewProfile);
  useEffect(() => {
    if (unavailable) {
      onDossierTabChange('accounts');
    }
  }, [unavailable, onDossierTabChange]);

  const effectiveTab: DossierTab =
    unavailable ? 'accounts' : dossierTab;
  const panel = useId();
  const tabFocus = useTabFocus(effectiveTab);
  const tabs = canViewProfile
    ? [
        ...(viewer?.role === 'owner' ? [{ id: 'notes' as const, label: '关系设定' }] : []),
        { id: 'profile' as const, label: '个人档案' }, ...DOSSIER_TABS,
      ]
    : DOSSIER_TABS;

  return (
    <article
      className="id-dossier"
      data-testid="subject-dossier"
      data-subject-id={subject.subject_id}
    >
      <header className="id-dossier__head">
        <div className="id-dossier__identity">
          <span
            className={subject.merged_into ? 'id-avatar id-avatar--lg id-avatar--muted' : 'id-avatar id-avatar--lg'}
            aria-hidden="true"
          >
            {Array.from(summary.displayName)[0] ?? '?'}
          </span>

          <div className="id-dossier__title-wrap">
            <div className="id-dossier__name-line">
              <h2
                className={summary.hasName ? 'id-dossier__name' : 'id-dossier__name id-dossier__name--unset'}
                data-testid="dossier-name"
              >
                {summary.displayName}
              </h2>
              <span className={trustToneClass(subject.trust_level)}>
                {trustLabel(subject.trust_level)}
              </span>
              {subject.merged_into ? (
                <span className="badge badge--muted">
                  {mergedIntoName
                    ? `已并入${mergedIntoName}`
                    : `已并入 ${subject.merged_into}`}
                </span>
              ) : (subject.merged_member_count ?? 0) > 0 ? (
                <span className="badge badge--muted">
                  {mergedMembersLabel(
                    subject.merged_member_count ?? 0,
                    subject.merged_member_account_count ?? 0,
                  )}
                </span>
              ) : null}
              {summary.accountCount > 0 && summary.hasUnverified ? (
                <span className="badge badge--warn">有未验证</span>
              ) : null}
            </div>

            <div className="id-dossier__meta">
              {summary.accountCount === 0 ? (
                <span className="page__hint">没有绑定账号</span>
              ) : (
                <>
                  <span className="id-dossier__account-count">
                    {summary.accountCount} 个账号
                  </span>
                  <span className="id-dossier__platforms">
                    {summary.platforms.map((entry) => (
                      <span className="platform-chip" key={entry.platform}>
                        <span className="platform-chip__name">{entry.platform}</span>
                        <span className="platform-chip__count" aria-label={`${entry.accounts} 个账号`}>
                          {entry.accounts}
                        </span>
                      </span>
                    ))}
                  </span>
                </>
              )}
            </div>
          </div>
        </div>

        <div className="id-dossier__actions">
          {subject.can_rename !== false ? (
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => onRename(subject)}
              data-testid="rename-open"
            >
              <PencilIcon /> 改名
            </button>
          ) : null}
          {subject.merged_into ? (
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => onUnmerge(subject)}
              data-testid="unmerge-button"
            >
              拆开合并
            </button>
          ) : (
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => onMerge(subject)}
              data-testid="merge-open"
            >
              合并到别人
            </button>
          )}
          <button
            type="button"
            className="btn btn--primary"
            onClick={() => onOpenMemory(subject)}
            data-testid="open-memory-link"
          >
            查看相关记忆
          </button>
        </div>
      </header>

      <div className="id-dossier__tabs">
        <div className="mem-tabs" role="tablist" aria-label="人物档案分区">
          {tabs.map(({ id, label }) => {
            const active = effectiveTab === id;
            return (
              <button
                key={id}
                type="button"
                role="tab"
                {...tabFocus(id)}
                id={panel + '-' + id}
                aria-controls={panel}
                aria-selected={active}
                className={active ? 'mem-tab mem-tab--active' : 'mem-tab'}
                onClick={() => onDossierTabChange(id)}
                data-testid={`dossier-tab-${id}`}
              >
                {label}
              </button>
            );
          })}
        </div>
      </div>

      <div className="id-dossier__body" id={panel} role="tabpanel" aria-labelledby={panel + '-' + effectiveTab}>
        {effectiveTab === 'notes' ? (
          <NotesEditor kind="person" key={subject.subject_id} id={subject.subject_id} name={summary.displayName} />
        ) : effectiveTab === 'profile' && viewer && canViewProfile ? (
          <PersonProfile
            key={[viewer.subject_id, viewer.role, subject.subject_id].join(':')}
            subjectId={subject.subject_id}
            own={viewer.subject_id === subject.subject_id}
          />
        ) : (
          <SubjectDetail
            key={subject.subject_id}
            subjectId={subject.subject_id}
            activeTab={effectiveTab === 'profile' ? 'accounts' : effectiveTab}
            onOpenMemory={() => onOpenMemory(subject)}
          />
        )}
      </div>
    </article>
  );
}
