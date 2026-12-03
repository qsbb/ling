/**
 * 关系：谁是谁，以及「这几个号是不是同一个人」。
 *
 * 书房通讯录双栏工作台（Layout 1 / Scheme A Warm Editorial）：
 *
 * - **左栏（320px 通讯录名册）**：服务端搜索 + 快捷筛选（全部 / 主人与认识 / 已合并）
 *   + 紧凑自然人条目（暖色首字头像、姓名、信任等级、平台概况与尾号），选中即在右栏展开。
 * - **右栏（1fr 统一人物档案卡）**：大号首字头像、姓名与信任/合并徽标、账号概况、
 *   操作栏（改名 / 合并到别人 / 拆开合并 / 在记忆页查看 →），以及分段标签
 *   （关联账号 / 关系事件 / 可见记忆）。
 * - **URL 深链**：支持 `/relationships?subject=<id>` 与 `/relationships?q=<name>`，
 *   从记忆页跳转过来时自动筛选并选中对应的人。
 *
 * ## 合并不搬数据
 *
 * 合并只写 `subjects.merged_into` 一个字段。账号和记忆**都留在原处**，
 * 解析时跟随指针、召回时展开集合。所以合并错了 → 拆开就还原，拆开时还会按
 * `source_account` 把合并期间写在别人名下的记忆送回原主。
 *
 * ## 防卡死设计
 *
 * 服务端一页 50 条、按 `offset` 续取；候选只在打开确认面板时才取，
 * 且走服务端 `q` 搜索；整页零 `<select>` / `<option>`。
 */

import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { accountTail, distinctHints, summarizePlatforms, summarizeSubject } from '../relationshipSummary';
import { navigate } from '../route';
import type { SubjectRow, UserInfo } from '../types';
import { AlertIcon, ArrowLeftIcon, PencilIcon, RefreshIcon } from './Icons';
import { CandidateSearch, MergeConfirmDialog, type MergeParty } from './MergeConfirmDialog';
import { SubjectDetail, type SubjectDetailTab } from './SubjectDetail';
import { PersonProfile } from './PersonProfile';
import '../identity.css';

interface IdentityPageProps {
  onBack: () => void;
  viewer?: Pick<UserInfo, 'role' | 'subject_id'>;
}

type RosterFilter = 'all' | 'trusted' | 'merged';
type DossierTab = Exclude<SubjectDetailTab, 'all'> | 'profile';

interface IdentityNotice {
  tone: 'ok' | 'error';
  text: string;
  memoryQuery?: string;
}

const TRUST_LABELS: Record<string, string> = {
  owner: '主人',
  known: '认识',
  stranger: '第一次见',
};

const DOSSIER_TABS: ReadonlyArray<{ id: DossierTab; label: string }> = [
  { id: 'accounts', label: '关联账号' },
  { id: 'events', label: '关系事件' },
  { id: 'memories', label: '可见记忆' },
];

/** 每页条数。与后端默认值（50）一致：首屏就是一个"人眼能看完"的列表。 */
export const SUBJECTS_PAGE_SIZE = 50;

/**
 * 候选 = 当前**已加载**的、未被合并的其他 subject。
 *
 * 只用于"打开确认面板时先给一批候选"，不承担跨分页找人——那是搜索的事。
 * 保留这个导出是因为它是纯函数、可单测，且旧调用方（测试）还在用它。
 */
export function mergeCandidates(
  subjects: SubjectRow[],
  selfId: string,
  query: string,
): Array<{ subject_id: string; display_name: string | null }> {
  const needle = query.trim().toLowerCase();
  const out: Array<{ subject_id: string; display_name: string | null }> = [];
  for (const row of subjects) {
    if (row.subject_id === selfId) continue;
    if (row.merged_into) continue;
    if (needle) {
      const hay = [row.display_name, row.subject_id, ...(row.accounts ?? []).map((a) => a.external_account_id)]
        .join('\n')
        .toLowerCase();
      if (!hay.includes(needle)) continue;
    }
    out.push({ subject_id: row.subject_id, display_name: row.display_name });
  }
  out.sort((a, b) => {
    const left = a.display_name || a.subject_id;
    const right = b.display_name || b.subject_id;
    return left.localeCompare(right, 'zh-Hans-CN');
  });
  return out;
}

function readInitialDeepLink(): { subjectId: string | null; query: string } {
  if (typeof window === 'undefined') return { subjectId: null, query: '' };
  const params = new URLSearchParams(window.location.search);
  const subjectId = (params.get('subject') ?? '').trim() || null;
  const query = (params.get('q') ?? '').trim();
  return { subjectId, query };
}

function memoryHrefFor(displayName: string | null | undefined, fallbackId?: string): string {
  const query = (displayName ?? '').trim() || (fallbackId ?? '').trim();
  return query ? `/memory?tab=list&q=${encodeURIComponent(query)}` : '/memory?tab=list';
}

function trustLabel(trustLevel: string): string {
  return TRUST_LABELS[trustLevel] ?? '第一次见';
}

function trustToneClass(trustLevel: string): string {
  if (trustLevel === 'owner') return 'id-trust-pill id-trust-pill--owner';
  if (trustLevel === 'known') return 'id-trust-pill id-trust-pill--known';
  return 'id-trust-pill id-trust-pill--stranger';
}

function mergedMembersLabel(memberCount: number, accountCount: number): string {
  return accountCount === memberCount
    ? `已并入 ${memberCount} 个身份`
    : `已并入 ${memberCount} 个身份 · ${accountCount} 个账号`;
}

function matchesRosterFilter(row: SubjectRow, filter: RosterFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'trusted') return row.trust_level === 'owner' || row.trust_level === 'known';
  return Boolean(row.merged_into) || (row.merged_member_count ?? 0) > 0;
}

function pickInitialSelection(
  rows: readonly SubjectRow[],
  preferredId: string | null,
  currentId: string | null,
): string | null {
  if (preferredId && rows.some((row) => row.subject_id === preferredId)) {
    return preferredId;
  }
  if (currentId && rows.some((row) => row.subject_id === currentId)) {
    return currentId;
  }
  const firstStandalone = rows.find((row) => !row.merged_into);
  return firstStandalone?.subject_id ?? rows[0]?.subject_id ?? null;
}

/**
 * 左栏紧凑自然人条目。
 *
 * 整行通过 `<button data-testid="detail-open">` 选中并在右栏展示档案，
 * 保持极低 DOM 节点数（50 条一页）同时保留完整的扫读信息与键盘可达性。
 */
function RosterPersonRow({
  subject,
  mergedMemberCount,
  mergedMemberAccountCount,
  mergedIntoName,
  sameNameRows,
  selected,
  onSelect,
}: {
  subject: SubjectRow;
  mergedMemberCount: number;
  mergedMemberAccountCount: number;
  mergedIntoName: string | null;
  sameNameRows: readonly SubjectRow[];
  selected: boolean;
  onSelect: (subjectId: string) => void;
}) {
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

export function IdentityPage({ onBack, viewer }: IdentityPageProps) {
  const initialDeepLink = useMemo(() => readInitialDeepLink(), []);
  const [subjects, setSubjects] = useState<SubjectRow[]>([]);
  const [loading, setLoading] = useState(true);
  /** 「加载更多」单独一个 loading：不能把整页打回"加载中…"（那会让列表跳走）。 */
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  /** 操作反馈：{语气, 文本, 记忆页核对查询词}。 */
  const [notice, setNotice] = useState<IdentityNotice | null>(null);
  const [busy, setBusy] = useState(false);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [search, setSearch] = useState(initialDeepLink.query);
  const [appliedSearch, setAppliedSearch] = useState('');
  const [rosterFilter, setRosterFilter] = useState<RosterFilter>('all');
  const [selectedId, setSelectedId] = useState<string | null>(initialDeepLink.subjectId);
  const [dossierTab, setDossierTab] = useState<DossierTab>('accounts');
  /** 正在改名的自然人；`null` = 没有在改名。 */
  const [rename, setRename] = useState<{ subjectId: string; name: string } | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);
  /** 改名失败的原因：显示在弹层里，弹层不关。 */
  const [renameError, setRenameError] = useState<ExplainedError | null>(null);
  /** 正在确认合并的源。`null` = 没有合并面板。 */
  const [mergeSource, setMergeSource] = useState<MergeParty | null>(null);
  const [mergeTarget, setMergeTarget] = useState<MergeParty | null>(null);
  const [mergeError, setMergeError] = useState<ExplainedError | null>(null);
  /** 关闭弹层后要回到的那条记录（按 subject_id 定位，不受列表重排影响）。 */
  const [returnTo, setReturnTo] = useState<string | null>(null);

  const load = useCallback(async (
    query: string,
    options: { preferredSubjectId?: string | null; fallbackSearchSubject?: boolean } = {},
  ) => {
    setLoading(true);
    setError(null);
    setMergeSource(null);
    setMergeTarget(null);
    setMergeError(null);
    setRename(null);
    try {
      let data = await api.subjects({ limit: SUBJECTS_PAGE_SIZE, offset: 0, q: query });
      const preferred = options.preferredSubjectId ?? null;
      if (
        options.fallbackSearchSubject
        && preferred
        && !query
        && !data.subjects.some((row) => row.subject_id === preferred)
      ) {
        const direct = await api.subjects({ limit: SUBJECTS_PAGE_SIZE, offset: 0, q: preferred });
        if (direct.subjects.some((row) => row.subject_id === preferred)) {
          data = direct;
          setSearch(preferred);
        }
      }
      setSubjects(data.subjects);
      setTotal(data.total);
      setHasMore(data.has_more);
      setAppliedSearch(data.q ?? '');
      setSelectedId((current) => pickInitialSelection(data.subjects, preferred, current));
    } catch (err) {
      setError(explainError(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(initialDeepLink.query, {
      preferredSubjectId: initialDeepLink.subjectId,
      fallbackSearchSubject: Boolean(initialDeepLink.subjectId),
    });
  }, [initialDeepLink.query, initialDeepLink.subjectId, load]);

  /** 关闭弹层后把视线与焦点带回原记录。 */
  useEffect(() => {
    if (!returnTo) return;
    const selector = `[data-testid="subject-card"][data-subject-id="${CSS.escape(returnTo)}"]`;
    const row = document.querySelector<HTMLElement>(selector);
    if (row) {
      row.scrollIntoView({ block: 'center', behavior: 'instant' });
      const focusTarget = row.querySelector<HTMLElement>('[data-testid="detail-open"]');
      focusTarget?.focus({ preventScroll: true });
    }
    setReturnTo(null);
  }, [returnTo, subjects]);

  const loadMore = async () => {
    setLoadingMore(true);
    setError(null);
    try {
      const data = await api.subjects({
        limit: SUBJECTS_PAGE_SIZE,
        offset: subjects.length,
        q: appliedSearch,
      });
      setSubjects((prev) => {
        const seen = new Set(prev.map((row) => row.subject_id));
        return [...prev, ...data.subjects.filter((row) => !seen.has(row.subject_id))];
      });
      setTotal(data.total);
      setHasMore(data.has_more);
    } catch (err) {
      setError(explainError(err));
    } finally {
      setLoadingMore(false);
    }
  };

  const submitSearch = (event: FormEvent) => {
    event.preventDefault();
    void load(search.trim());
  };

  const openRename = (person: SubjectRow) => {
    setMergeSource(null);
    setNotice(null);
    setRenameError(null);
    setRename({ subjectId: person.subject_id, name: person.display_name ?? '' });
  };

  const saveName = async (event: FormEvent) => {
    event.preventDefault();
    if (!rename || !rename.name.trim() || renameBusy) return;
    setRenameBusy(true);
    setNotice(null);
    const subjectId = rename.subjectId;
    const nextName = rename.name.trim();
    try {
      await api.renameSubject(subjectId, nextName);
      setNotice({ tone: 'ok', text: `姓名已保存为「${nextName}」。` });
      setRenameError(null);
      setRename(null);
      await load(appliedSearch, { preferredSubjectId: subjectId });
      setReturnTo(subjectId);
    } catch (err) {
      // 失败留在弹层里（`rename` 不清空）：关掉再报错，用户会以为已经存了。
      setRenameError(explainError(err));
    } finally {
      setRenameBusy(false);
    }
  };

  const openMerge = (person: SubjectRow) => {
    setRename(null);
    setMergeError(null);
    setMergeTarget(null);
    setMergeSource({
      subjectId: person.subject_id,
      displayName: (person.display_name ?? '').trim(),
      accounts: person.accounts ?? [],
      trustLevel: person.trust_level,
    });
  };

  const merge = async () => {
    if (!mergeSource || !mergeTarget) return;
    setBusy(true);
    setMergeError(null);
    try {
      const result = await api.mergeSubjects({
        source_id: mergeSource.subjectId,
        target_id: mergeTarget.subjectId,
      });
      const targetLabel = mergeTarget.displayName || '未命名';
      setNotice({
        tone: 'ok',
        text: result.moved === 0
          ? `已把「${mergeSource.displayName || '未命名'}」认成「${targetLabel}」。数据没有搬动，随时可以拆开。`
          : `已合并，但有 ${result.moved} 条数据被搬动了——这不该发生，请检查实现。`,
        memoryQuery: mergeTarget.displayName || mergeTarget.subjectId,
      });
      const targetId = mergeTarget.subjectId;
      setMergeSource(null);
      setMergeTarget(null);
      await load(appliedSearch, { preferredSubjectId: targetId });
      setReturnTo(targetId);
    } catch (err) {
      // 失败**留在面板里**：关掉面板再报错，用户会以为已经合并了。
      setMergeError(explainError(err));
    } finally {
      setBusy(false);
    }
  };

  const unmerge = async (source: SubjectRow) => {
    setBusy(true);
    setNotice(null);
    try {
      const result = await api.unmergeSubject(source.subject_id);
      const sourceName = (source.display_name ?? '').trim();
      setNotice({
        tone: 'ok',
        text: result.restored_memories > 0
          ? `已拆开「${sourceName || '未命名记录'}」，并把合并期间写的 ${result.restored_memories} 条记忆归还原主。`
          : `已拆开「${sourceName || '未命名记录'}」。`,
        memoryQuery: sourceName || source.subject_id,
      });
      await load(appliedSearch, { preferredSubjectId: source.subject_id });
      setReturnTo(source.subject_id);
    } catch (err) {
      setNotice({ tone: 'error', text: explainError(err).reason });
    } finally {
      setBusy(false);
    }
  };

  const subjectsById = useMemo(
    () => new Map(subjects.map((row) => [row.subject_id, row])),
    [subjects],
  );

  const filterCounts = useMemo(() => {
    let trusted = 0;
    let merged = 0;
    for (const row of subjects) {
      if (row.trust_level === 'owner' || row.trust_level === 'known') trusted += 1;
      if (row.merged_into || (row.merged_member_count ?? 0) > 0) merged += 1;
    }
    return { all: subjects.length, trusted, merged };
  }, [subjects]);

  /*
   * 全量未合并主体仍传给 CandidateSearch 作为初始候选；
   * 通讯录左栏则按当前快捷筛选芯片切分成 standalone / mergedHere / orphans 三段。
   */
  const allStandalone = useMemo(
    () => subjects.filter((row) => !row.merged_into),
    [subjects],
  );

  const { standalone, mergedHere, orphans, visibleCount } = useMemo(() => {
    const standaloneRows: SubjectRow[] = [];
    const mergedRows: Array<{ row: SubjectRow; targetName: string }> = [];
    const orphanRows: SubjectRow[] = [];
    for (const row of subjects) {
      if (!matchesRosterFilter(row, rosterFilter)) continue;
      if (!row.merged_into) {
        standaloneRows.push(row);
        continue;
      }
      const target = subjectsById.get(row.merged_into);
      if (target) {
        mergedRows.push({ row, targetName: (target.display_name ?? '').trim() || '未命名' });
      } else {
        orphanRows.push(row);
      }
    }
    return {
      standalone: standaloneRows,
      mergedHere: mergedRows,
      orphans: orphanRows,
      visibleCount: standaloneRows.length + mergedRows.length + orphanRows.length,
    };
  }, [subjects, subjectsById, rosterFilter]);

  const handleFilterChange = (nextFilter: RosterFilter) => {
    setRosterFilter(nextFilter);
    const matching = subjects.filter((row) => matchesRosterFilter(row, nextFilter));
    if (matching.length > 0 && (!selectedId || !matching.some((row) => row.subject_id === selectedId))) {
      const firstStandalone = matching.find((row) => !row.merged_into);
      setSelectedId(firstStandalone?.subject_id ?? matching[0]?.subject_id ?? null);
    }
  };

  const selectedSubject = useMemo(() => {
    if (selectedId && subjectsById.has(selectedId)) {
      return subjectsById.get(selectedId) ?? null;
    }
    return standalone[0] ?? mergedHere[0]?.row ?? orphans[0] ?? subjects[0] ?? null;
  }, [selectedId, subjectsById, standalone, mergedHere, orphans, subjects]);

  const selectedMergedIntoName = useMemo(() => {
    if (!selectedSubject?.merged_into) return null;
    const target = subjectsById.get(selectedSubject.merged_into);
    return target ? ((target.display_name ?? '').trim() || '未命名') : null;
  }, [selectedSubject, subjectsById]);

  const selectedSummary = useMemo(
    () => (selectedSubject ? summarizeSubject(selectedSubject) : null),
    [selectedSubject],
  );

  const openSubjectMemory = (person: SubjectRow) => {
    navigate(memoryHrefFor(person.display_name, person.subject_id));
  };

  const noneAtAll = !loading && !error && subjects.length === 0;
  const nothingMatched = noneAtAll && appliedSearch !== '';
  const filteredOut = !loading && !error && subjects.length > 0 && visibleCount === 0;

  return (
    <section className="page identity-page">
      <button type="button" className="back-link" onClick={onBack}>
        <ArrowLeftIcon /> 返回聊天
      </button>

      <header className="identity-heading">
        <div>
          <h1 className="page__title">关系</h1>
        </div>
        {total > 0 ? (
          <p className="identity-heading__count" data-testid="subjects-count">
            {appliedSearch ? `匹配 ${total} 人` : `${total} 人`}
            {subjects.length < total ? ` · 已加载 ${subjects.length}` : ''}
          </p>
        ) : null}
      </header>

      {error ? (
        <div className="banner banner--error" role="alert">
          <AlertIcon />
          <div>
            <strong>{error.reason}</strong>
            {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
          </div>
          <button type="button" className="btn" onClick={() => void load(appliedSearch)}>
            <RefreshIcon /> 重试
          </button>
        </div>
      ) : null}

      {notice ? (
        <div
          className={notice.tone === 'ok' ? 'banner banner--ok id-notice' : 'banner banner--error id-notice'}
          role={notice.tone === 'ok' ? 'status' : 'alert'}
          data-testid="identity-message"
        >
          <span className="id-notice__text">{notice.text}</span>
          {notice.tone === 'ok' && notice.memoryQuery ? (
            <button
              type="button"
              className="btn id-notice__action"
              onClick={() => navigate(memoryHrefFor(notice.memoryQuery))}
              data-testid="notice-check-memory"
            >
              去记忆页核对归属 →
            </button>
          ) : null}
        </div>
      ) : null}

      <div className="id-layout">
        {/* -------------------------------------------- 左栏：书房通讯录名册 */}
        <aside className="id-roster" aria-label="联系人名册">
          {/* 搜索在**服务端**做（`q`）：只在当前页里过滤会把"人在第 3 页"说成"没这个人"。 */}
          <form className="identity-search" onSubmit={submitSearch} role="search">
            <input
              className="input input--small"
              type="search"
              value={search}
              placeholder="搜姓名、ID 或账号"
              aria-label="搜姓名、ID 或账号"
              onChange={(event) => setSearch(event.target.value)}
              data-testid="subjects-search"
            />
            <button type="submit" className="btn id-search__submit" disabled={loading}>
              搜索
            </button>
            {appliedSearch ? (
              <button
                type="button"
                className="btn btn--ghost id-search__clear"
                onClick={() => {
                  setSearch('');
                  void load('');
                }}
                data-testid="search-clear"
              >
                清除
              </button>
            ) : null}
          </form>

          <div className="id-filter-chips" role="group" aria-label="快速筛选">
            {(
              [
                ['all', '全部', filterCounts.all],
                ['trusted', '主人与认识', filterCounts.trusted],
                ['merged', '已合并', filterCounts.merged],
              ] as const
            ).map(([key, label, count]) => {
              const active = rosterFilter === key;
              return (
                <button
                  key={key}
                  type="button"
                  className={active ? 'id-filter-chip id-filter-chip--active' : 'id-filter-chip'}
                  aria-pressed={active}
                  onClick={() => handleFilterChange(key)}
                  data-testid={`roster-filter-${key}`}
                >
                  <span>{label}</span>
                  {subjects.length > 0 ? <span className="id-filter-chip__count">{count}</span> : null}
                </button>
              );
            })}
          </div>

          {loading ? <p className="page__hint id-roster__hint" data-testid="subjects-loading">加载中…</p> : null}

          {noneAtAll ? (
            <p className="page__hint id-roster__hint" data-testid="subjects-empty">
              {nothingMatched
                ? `没有匹配「${appliedSearch}」的人。`
                : '还没有认识任何人。群里见到新账号时会自动建档。'}
            </p>
          ) : null}

          {filteredOut ? (
            <div className="id-roster__empty-filter">
              <p className="page__hint">当前筛选条件下没有已加载的联系人。</p>
              <button
                type="button"
                className="btn btn--ghost"
                onClick={() => handleFilterChange('all')}
              >
                查看全部
              </button>
            </div>
          ) : null}

          {standalone.length > 0 ? (
            <div className="identity-list id-roster__list" data-testid="person-list">
              {standalone.map((subject) => (
                <RosterPersonRow
                  key={subject.subject_id}
                  subject={subject}
                  mergedMemberCount={subject.merged_member_count ?? 0}
                  mergedMemberAccountCount={subject.merged_member_account_count ?? 0}
                  mergedIntoName={null}
                  sameNameRows={subjects}
                  selected={selectedSubject?.subject_id === subject.subject_id}
                  onSelect={(subjectId) => setSelectedId(subjectId)}
                />
              ))}
            </div>
          ) : null}

          {mergedHere.length > 0 ? (
            <section className="identity-merged" aria-label="已并入的身份">
              <h2 className="identity-section-title">已并入 <span>{mergedHere.length}</span></h2>
              <div className="identity-list id-roster__list">
                {mergedHere.map(({ row, targetName }) => (
                  <RosterPersonRow
                    key={row.subject_id}
                    subject={row}
                    mergedMemberCount={0}
                    mergedMemberAccountCount={0}
                    mergedIntoName={targetName}
                    sameNameRows={subjects}
                    selected={selectedSubject?.subject_id === row.subject_id}
                    onSelect={(subjectId) => setSelectedId(subjectId)}
                  />
                ))}
              </div>
            </section>
          ) : null}

          {orphans.length > 0 ? (
            <section className="identity-orphans" aria-label="目标不在本次结果中的并入记录">
              <h2 className="identity-section-title">已并入 <span>{orphans.length}</span></h2>
              <p className="page__hint">
                目标这次没有出现在结果里。按目标姓名或账号搜索就能看到它，或在这里直接拆开。
              </p>
              <div className="identity-list id-roster__list">
                {orphans.map((row) => (
                  <RosterPersonRow
                    key={row.subject_id}
                    subject={row}
                    mergedMemberCount={0}
                    mergedMemberAccountCount={0}
                    mergedIntoName={null}
                    sameNameRows={subjects}
                    selected={selectedSubject?.subject_id === row.subject_id}
                    onSelect={(subjectId) => setSelectedId(subjectId)}
                  />
                ))}
              </div>
            </section>
          ) : null}

          {subjects.length > 0 ? (
            <div className="identity-more">
              {hasMore ? (
                <button
                  type="button"
                  className="btn"
                  disabled={loadingMore || busy}
                  onClick={() => void loadMore()}
                  data-testid="load-more"
                >
                  {loadingMore ? '加载中…' : '加载更多'}
                </button>
              ) : (
                <span className="page__hint" data-testid="no-more">没有更多了</span>
              )}
            </div>
          ) : null}
        </aside>

        {/* -------------------------------------------- 右栏：统一人物档案卡 */}
        <div className="id-dossier-pane">
          {selectedSubject && selectedSummary ? (
            <article
              className="id-dossier"
              data-testid="subject-dossier"
              data-subject-id={selectedSubject.subject_id}
            >
              <header className="id-dossier__head">
                <div className="id-dossier__identity">
                  <span
                    className={selectedSubject.merged_into ? 'id-avatar id-avatar--lg id-avatar--muted' : 'id-avatar id-avatar--lg'}
                    aria-hidden="true"
                  >
                    {Array.from(selectedSummary.displayName)[0] ?? '?'}
                  </span>

                  <div className="id-dossier__title-wrap">
                    <div className="id-dossier__name-line">
                      <h2
                        className={selectedSummary.hasName ? 'id-dossier__name' : 'id-dossier__name id-dossier__name--unset'}
                        data-testid="dossier-name"
                      >
                        {selectedSummary.displayName}
                      </h2>
                      <span className={trustToneClass(selectedSubject.trust_level)}>
                        {trustLabel(selectedSubject.trust_level)}
                      </span>
                      {selectedSubject.merged_into ? (
                        <span className="badge badge--muted">
                          {selectedMergedIntoName
                            ? `已并入${selectedMergedIntoName}`
                            : `已并入 ${selectedSubject.merged_into}`}
                        </span>
                      ) : (selectedSubject.merged_member_count ?? 0) > 0 ? (
                        <span className="badge badge--muted">
                          {mergedMembersLabel(
                            selectedSubject.merged_member_count ?? 0,
                            selectedSubject.merged_member_account_count ?? 0,
                          )}
                        </span>
                      ) : null}
                      {selectedSummary.accountCount > 0 && selectedSummary.hasUnverified ? (
                        <span className="badge badge--warn">有未验证</span>
                      ) : null}
                    </div>

                    <div className="id-dossier__meta">
                      {selectedSummary.accountCount === 0 ? (
                        <span className="page__hint">没有绑定账号</span>
                      ) : (
                        <>
                          <span className="id-dossier__account-count">
                            {selectedSummary.accountCount} 个账号
                          </span>
                          <span className="id-dossier__platforms">
                            {selectedSummary.platforms.map((entry) => (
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
                  {/* 改名只对保留的一方开放：已合并的记录改名会被服务端拒绝（409）。 */}
                  {selectedSubject.can_rename !== false ? (
                    <button
                      type="button"
                      className="btn"
                      disabled={busy || renameBusy}
                      onClick={() => openRename(selectedSubject)}
                      data-testid="rename-open"
                    >
                      <PencilIcon /> 改名
                    </button>
                  ) : null}
                  {selectedSubject.merged_into ? (
                    <button
                      type="button"
                      className="btn"
                      disabled={busy || renameBusy}
                      onClick={() => void unmerge(selectedSubject)}
                      data-testid="unmerge-button"
                    >
                      拆开合并
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="btn"
                      disabled={busy || renameBusy}
                      onClick={() => openMerge(selectedSubject)}
                      data-testid="merge-open"
                    >
                      合并到别人
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn btn--primary"
                    onClick={() => openSubjectMemory(selectedSubject)}
                    data-testid="open-memory-link"
                  >
                    在记忆页查看 →
                  </button>
                </div>
              </header>

              <div className="id-dossier__tabs">
                <div className="mem-tabs" role="tablist" aria-label="人物档案分区">
                  {(viewer && !selectedSubject.merged_into &&
                    (viewer.role === 'owner' || viewer.subject_id === selectedSubject.subject_id)
                    ? [{ id: 'profile' as const, label: '个人档案' }, ...DOSSIER_TABS]
                    : DOSSIER_TABS).map(({ id, label }) => {
                    const active = dossierTab === id;
                    return (
                      <button
                        key={id}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        className={active ? 'mem-tab mem-tab--active' : 'mem-tab'}
                        onClick={() => setDossierTab(id)}
                        data-testid={`dossier-tab-${id}`}
                      >
                        {label}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="id-dossier__body">
                {dossierTab === 'profile' && viewer && !selectedSubject.merged_into &&
                  (viewer.role === 'owner' || viewer.subject_id === selectedSubject.subject_id) ? (
                  <PersonProfile key={[viewer.subject_id, viewer.role, selectedSubject.subject_id].join(':')}
                    subjectId={selectedSubject.subject_id}
                    own={viewer.subject_id === selectedSubject.subject_id} owner={viewer.role === 'owner'} />
                ) : (
                  <SubjectDetail
                    key={selectedSubject.subject_id}
                    subjectId={selectedSubject.subject_id}
                    activeTab={dossierTab === 'profile' ? 'accounts' : dossierTab}
                    onOpenMemory={() => openSubjectMemory(selectedSubject)}
                  />
                )}
              </div>
            </article>
          ) : (
            <div className="id-dossier id-dossier--empty" data-testid="subject-dossier-empty">
              <p className="page__hint">
                {loading
                  ? '正在读取联系人档案…'
                  : '从左侧选择一位联系人，查看关联账号、关系事件与可见记忆。'}
              </p>
            </div>
          )}
        </div>
      </div>

      {/* 改名：放弹层里，关闭后回到原记录。 */}
      {rename ? (
        <dialog
          className="rename-dialog"
          open
          data-testid="rename-dialog"
          aria-labelledby="rename-dialog-title"
          onCancel={(event) => {
            event.preventDefault();
            if (renameBusy) return;
            setReturnTo(rename.subjectId);
            setRename(null);
          }}
        >
          <form onSubmit={(event) => void saveName(event)}>
            <h3 className="rename-dialog__title" id="rename-dialog-title">改姓名</h3>
            <label className="rename-dialog__label" htmlFor="rename-input">自然人姓名</label>
            <input
              id="rename-input"
              className="input"
              aria-label="自然人姓名"
              value={rename.name}
              maxLength={128}
              autoFocus
              disabled={renameBusy}
              onChange={(event) => setRename({ subjectId: rename.subjectId, name: event.target.value })}
              data-testid="rename-input"
            />
            <p className="page__hint">
              姓名只是标签；合并与拆开依据的是账号，不是名字。
            </p>
            {renameError ? (
              <div className="banner banner--error" role="alert" data-testid="rename-error">
                <AlertIcon />
                <div>
                  <strong>{renameError.reason}</strong>
                  {renameError.hint ? <div className="banner__detail">{renameError.hint}</div> : null}
                </div>
              </div>
            ) : null}
            <div className="rename-dialog__actions">
              <button
                type="button"
                className="btn"
                disabled={renameBusy}
                onClick={() => {
                  setReturnTo(rename.subjectId);
                  setRename(null);
                }}
              >
                取消
              </button>
              <button
                type="submit"
                className="btn btn--primary"
                disabled={renameBusy || !rename.name.trim()}
                data-testid="rename-save"
              >
                {renameBusy ? '保存中…' : '保存'}
              </button>
            </div>
          </form>
        </dialog>
      ) : null}

      {mergeSource ? (
        <MergeConfirmDialog
          source={mergeSource}
          target={mergeTarget}
          busy={busy}
          error={mergeError}
          onCancel={() => {
            setReturnTo(mergeSource.subjectId);
            setMergeSource(null);
            setMergeTarget(null);
            setMergeError(null);
          }}
          onConfirm={() => void merge()}
        >
          <CandidateSearch
            sourceId={mergeSource.subjectId}
            selected={mergeTarget}
            onSelect={setMergeTarget}
            initialCandidates={allStandalone}
            disabled={busy}
          />
        </MergeConfirmDialog>
      ) : null}
    </section>
  );
}
