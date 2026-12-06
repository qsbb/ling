import { accountTail, distinctHints, summarizePlatforms, summarizeSubject } from '../../relationshipSummary';
import type { SubjectRow } from '../../types';
import { mergedMembersLabel, trustLabel, trustToneClass } from './helpers';

interface RosterPersonRowProps {
  subject: SubjectRow;
  mergedMemberCount: number;
  mergedMemberAccountCount: number;
  mergedIntoName: string | null;
  sameNameRows: readonly SubjectRow[];
  selected: boolean;
  onSelect: (subjectId: string) => void;
}

export function RosterPersonRow({
  subject,
  mergedMemberCount,
  mergedMemberAccountCount,
  mergedIntoName,
  sameNameRows,
  selected,
  onSelect,
}: RosterPersonRowProps) {
  const accounts = subject.accounts ?? [];
  const summary = summarizeSubject(subject);
  const platforms = summarizePlatforms(accounts);
  const hints = distinctHints(subject, sameNameRows);
  const isMerged = Boolean(subject.merged_into);
  const firstTail = accounts[0] ? accountTail(accounts[0].external_account_id) : '';
  const initial = Array.from(summary.displayName)[0] ?? '?';

  return (
    <div
      className={[
        'id-person-row',
        isMerged ? 'id-person-row--merged' : '',
        selected ? 'id-person-row--selected' : '',
      ].filter(Boolean).join(' ')}
      data-testid="subject-card"
      data-subject-id={subject.subject_id}
      data-has-name={summary.hasName ? 'true' : 'false'}
      data-merged={isMerged ? 'true' : 'false'}
      data-selected={selected ? 'true' : 'false'}
    >
      <button
        type="button"
        className="id-person-row__trigger"
        aria-pressed={selected}
        aria-label={`查看${summary.displayName}的档案`}
        onClick={() => onSelect(subject.subject_id)}
        data-testid="detail-open"
      >
        <span
          className={isMerged ? 'id-avatar id-avatar--muted' : 'id-avatar'}
          aria-hidden="true"
        >
          {initial}
        </span>

        <span className="id-person-row__body">
          <span className="id-person-row__top">
            <strong
              className={summary.hasName ? 'id-person-row__name' : 'id-person-row__name id-person-row__name--unset'}
              data-testid="person-name"
            >
              {summary.displayName}
            </strong>
            <span className={trustToneClass(subject.trust_level)}>
              {trustLabel(subject.trust_level)}
            </span>
          </span>

          {isMerged || mergedMemberCount > 0 || (summary.accountCount > 0 && summary.hasUnverified) ? (
            <span className="id-person-row__badges">
              {isMerged ? (
                <span className="badge badge--muted" data-testid="merged-badge">
                  {mergedIntoName ? `已并入${mergedIntoName}` : `并入 ${subject.merged_into}`}
                </span>
              ) : mergedMemberCount > 0 ? (
                <span className="badge badge--muted" data-testid="merged-members-badge">
                  {mergedMembersLabel(mergedMemberCount, mergedMemberAccountCount)}
                </span>
              ) : null}
              {summary.accountCount > 0 && summary.hasUnverified ? (
                <span className="badge badge--warn" data-testid="unverified-badge">有未验证</span>
              ) : null}
            </span>
          ) : null}

          <span className="id-person-row__meta">
            {summary.accountCount === 0 ? (
              <span className="id-person-row__empty" data-testid="no-accounts">
                没有绑定账号
              </span>
            ) : (
              <span className="id-person-row__platforms" data-testid="person-platforms">
                {platforms.map((entry) => (
                  <span className="platform-chip platform-chip--compact" key={entry.platform}>
                    <span className="platform-chip__name">{entry.platform}</span>
                    <span className="platform-chip__count" aria-label={`${entry.accounts} 个账号`}>
                      {entry.accounts}
                    </span>
                  </span>
                ))}
                {firstTail && hints.length === 0 ? (
                  <span className="id-person-row__tail">{firstTail}</span>
                ) : null}
              </span>
            )}
            {hints.length > 0 ? (
              <span className="id-person-row__hint" data-testid="same-name-hint">
                同名区分：{hints.join(' / ')}
              </span>
            ) : null}
          </span>
        </span>
      </button>
    </div>
  );
}
