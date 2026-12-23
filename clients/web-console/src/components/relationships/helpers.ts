import type { SubjectRow } from '../../types';
import type { SubjectDetailTab } from '../SubjectDetail';

export type RosterFilter = 'all' | 'trusted' | 'merged';
export type DossierTab = Exclude<SubjectDetailTab, 'all'> | 'profile' | 'notes';

export const SUBJECTS_PAGE_SIZE = 50;

export const DOSSIER_TABS: ReadonlyArray<{ id: DossierTab; label: string }> = [
  { id: 'accounts', label: '关联账号' },
  { id: 'events', label: '关系事件' },
  { id: 'memories', label: '可见记忆' },
];

const TRUST_LABELS: Record<string, string> = {
  owner: '主人',
  known: '认识',
  stranger: '第一次见',
};

export function mergeCandidates(
  subjects: SubjectRow[],
  selfId: string,
  query: string,
): Array<{ subject_id: string; display_name: string | null }> {
  const needle = query.trim().toLowerCase();
  return subjects
    .filter((row) => {
      if (row.subject_id === selfId || row.merged_into) return false;
      if (!needle) return true;
      const hay = [
        row.display_name,
        row.subject_id,
        ...(row.accounts ?? []).map((a) => a.external_account_id),
      ]
        .join('\n')
        .toLowerCase();
      return hay.includes(needle);
    })
    .map((row) => ({ subject_id: row.subject_id, display_name: row.display_name }))
    .sort((a, b) =>
      (a.display_name || a.subject_id).localeCompare(
        b.display_name || b.subject_id,
        'zh-Hans-CN',
      ),
    );
}

export function readInitialDeepLink(): { subjectId: string | null; query: string } {
  if (typeof window === 'undefined') return { subjectId: null, query: '' };
  const params = new URLSearchParams(window.location.search);
  const subjectId = (params.get('subject') ?? '').trim() || null;
  const query = (params.get('q') ?? '').trim();
  return { subjectId, query };
}

export function memoryHrefFor(subjectId: string): string {
  return `/memory?tab=list&subject=${encodeURIComponent(subjectId)}`;
}

export function trustLabel(trustLevel: string): string {
  return TRUST_LABELS[trustLevel] ?? '第一次见';
}

export function trustToneClass(trustLevel: string): string {
  if (trustLevel === 'owner') return 'id-trust-pill id-trust-pill--owner';
  if (trustLevel === 'known') return 'id-trust-pill id-trust-pill--known';
  return 'id-trust-pill id-trust-pill--stranger';
}

export function mergedMembersLabel(memberCount: number, accountCount: number): string {
  return accountCount === memberCount
    ? `已并入 ${memberCount} 个身份`
    : `已并入 ${memberCount} 个身份 · ${accountCount} 个账号`;
}

export function matchesRosterFilter(row: SubjectRow, filter: RosterFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'trusted') return row.trust_level === 'owner' || row.trust_level === 'known';
  return Boolean(row.merged_into) || (row.merged_member_count ?? 0) > 0;
}

export function pickInitialSelection(
  rows: readonly SubjectRow[],
  preferredId: string | null,
  currentId: string | null,
): string | null {
  if (preferredId && rows.some((row) => row.subject_id === preferredId)) return preferredId;
  if (currentId && rows.some((row) => row.subject_id === currentId)) return currentId;
  return (rows.find((row) => !row.merged_into) ?? rows[0])?.subject_id ?? null;
}

export interface RosterGroups {
  standalone: SubjectRow[];
  mergedHere: Array<{ row: SubjectRow; targetName: string }>;
  orphans: SubjectRow[];
  visibleCount: number;
}

export function groupRosterSubjects(
  subjects: readonly SubjectRow[],
  subjectsById: ReadonlyMap<string, SubjectRow>,
  rosterFilter: RosterFilter,
): RosterGroups {
  const standalone: SubjectRow[] = [];
  const mergedHere: Array<{ row: SubjectRow; targetName: string }> = [];
  const orphans: SubjectRow[] = [];

  for (const row of subjects) {
    if (!matchesRosterFilter(row, rosterFilter)) continue;
    if (!row.merged_into) {
      standalone.push(row);
      continue;
    }
    const target = subjectsById.get(row.merged_into);
    if (target) {
      mergedHere.push({ row, targetName: (target.display_name ?? '').trim() || '未命名' });
    } else {
      orphans.push(row);
    }
  }

  return {
    standalone,
    mergedHere,
    orphans,
    visibleCount: standalone.length + mergedHere.length + orphans.length,
  };
}
