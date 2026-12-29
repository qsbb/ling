import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { useNarrowLayout } from '../shell';
import { GroupsPanel } from './relationships/GroupsPanel';
import { RelationshipDrafts } from './relationships/RelationshipSettings';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { navigate, useLocationHref } from '../route';
import type { SubjectRow, UserInfo } from '../types';
import { AlertIcon, ArrowLeftIcon, RefreshIcon } from './Icons';
import {
  CandidateSearch,
  MergeConfirmDialog,
  type MergeParty,
} from './relationships/MergeConfirmDialog';
import { PageTabs, PageTabPanel } from './PageTabs';
import { RelationshipViews } from './relationships/RelationshipViews';
import { RenameDialog } from './relationships/RenameDialog';
import { RosterPersonRow } from './relationships/RosterPersonRow';
import { SubjectDossier } from './relationships/SubjectDossier';
import {
  SUBJECTS_PAGE_SIZE,
  groupRosterSubjects,
  matchesRosterFilter,
  memoryHrefFor,
  mergeCandidates,
  pickInitialSelection,
  readInitialDeepLink,
  type DossierTab,
  type RosterFilter,
} from './relationships/helpers';
import '../settings.css';
import '../identity.css';
import '../relationship-settings.css';

export { SUBJECTS_PAGE_SIZE, mergeCandidates };

const SECTIONS = [
  { key: 'people', label: '人物名册', testid: 'relationships-people' },
  { key: 'groups', label: '群聊', testid: 'relationships-groups' },
  { key: 'views', label: 'Ling 的看法', testid: 'relationships-views' },
] as const;

interface IdentityPageProps {
  onBack: () => void;
  viewer?: Pick<UserInfo, 'role' | 'subject_id'>;
}

interface IdentityNotice {
  tone: 'ok' | 'error';
  text: string;
  memorySubjectId?: string;
}

export function IdentityPage(props: IdentityPageProps) {
  return (
    <RelationshipDrafts key={JSON.stringify([props.viewer?.subject_id, props.viewer?.role])}>
      <RelationshipRoster {...props} />
    </RelationshipDrafts>
  );
}

function RelationshipRoster({ onBack, viewer }: IdentityPageProps) {
  const params = new URLSearchParams(useLocationHref().split('?')[1]);
  const section = params.get('tab');
  const tab = viewer?.role === 'owner' && (section === 'views' || section === 'groups') ? section : 'people';
  const narrow = useNarrowLayout();
  const [groupOpen, openGroup] = useState(params.has('group'));
  const [groupId, selectGroup] = useState(params.get('group'));
  const [focus, setFocus] = useState<{ kind: 'group' | 'person'; id: string } | null>(() => {
    const id = params.get('group') ?? params.get('subject');
    return id ? { kind: params.has('group') ? 'group' : 'person', id } : null;
  });
  const [personOpen, openPerson] = useState(params.has('subject'));
  const [rosterVisited, setRosterVisited] = useState(tab === 'people');
  const initialDeepLink = useMemo(() => readInitialDeepLink(), []);
  const [subjects, setSubjects] = useState<SubjectRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<IdentityNotice | null>(null);
  const [busy, setBusy] = useState(false);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [search, setSearch] = useState(initialDeepLink.query);
  const [appliedSearch, setAppliedSearch] = useState('');
  const [rosterFilter, setRosterFilter] = useState<RosterFilter>('all');
  const [selectedId, setSelectedId] = useState<string | null>(initialDeepLink.subjectId);
  const [dossierTab, setDossierTab] = useState<DossierTab>(viewer?.role === 'owner' ? 'notes' : 'accounts');
  const [rename, setRename] = useState<{ subjectId: string; name: string } | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);
  const [renameError, setRenameError] = useState<ExplainedError | null>(null);
  const [mergeSource, setMergeSource] = useState<MergeParty | null>(null);
  const [splitSource, setSplitSource] = useState<SubjectRow | null>(null);
  const [mergeTarget, setMergeTarget] = useState<MergeParty | null>(null);
  const [mergeError, setMergeError] = useState<ExplainedError | null>(null);
  const [returnTo, setReturnTo] = useState<string | null>(null);

  const rosterRequest = useRef(0);
  const load = useCallback(async (
    query: string,
    options: { preferredSubjectId?: string | null; fallbackSearchSubject?: boolean } = {},
  ) => {
    const request = ++rosterRequest.current;
    setLoading(true);
    setLoadingMore(false);
    setError(null);
    setSplitSource(null);
    setMergeSource(null);
    setMergeTarget(null);
    setMergeError(null);
    setRename(null);
    try {
      let data = await api.subjects({ limit: SUBJECTS_PAGE_SIZE, offset: 0, q: query });
      if (request !== rosterRequest.current) return;
      const preferred = options.preferredSubjectId ?? null;
      if (
        options.fallbackSearchSubject
        && preferred
        && !query
        && !data.subjects.some((row) => row.subject_id === preferred)
      ) {
        const direct = await api.subjects({ limit: SUBJECTS_PAGE_SIZE, offset: 0, q: preferred });
        if (request !== rosterRequest.current) return;
        if (direct.subjects.some((row) => row.subject_id === preferred)) {
          data = direct;
          setSearch(preferred);
        }
      }
      setSubjects(data.subjects);
      setTotal(data.total);
      setHasMore(data.has_more);
      setAppliedSearch(data.q ?? '');
      setSelectedId(current => options.fallbackSearchSubject && preferred
        ? preferred : pickInitialSelection(data.subjects, preferred, current));
    } catch (err) {
      if (request === rosterRequest.current) setError(explainError(err));
    } finally {
      if (request === rosterRequest.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (tab === 'people') setRosterVisited(true);
  }, [tab]);

  useEffect(() => {
    if (!rosterVisited) return;
    void load(initialDeepLink.query, {
      preferredSubjectId: initialDeepLink.subjectId,
      fallbackSearchSubject: Boolean(initialDeepLink.subjectId),
    });
  }, [initialDeepLink.query, initialDeepLink.subjectId, load, rosterVisited]);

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
    const request = rosterRequest.current;
    setLoadingMore(true);
    setError(null);
    try {
      const data = await api.subjects({
        limit: SUBJECTS_PAGE_SIZE,
        offset: subjects.length,
        q: appliedSearch,
      });
      if (request !== rosterRequest.current) return;
      setSubjects((prev) => {
        const seen = new Set(prev.map((row) => row.subject_id));
        return [...prev, ...data.subjects.filter((row) => !seen.has(row.subject_id))];
      });
      setTotal(data.total);
      setHasMore(data.has_more);
    } catch (err) {
      if (request === rosterRequest.current) setError(explainError(err));
    } finally {
      if (request === rosterRequest.current) setLoadingMore(false);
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
      setRenameError(explainError(err));
    } finally {
      setRenameBusy(false);
    }
  };

  const openMerge = (person: SubjectRow) => {
    setRename(null);
    setSplitSource(person.merged_into ? person : null);
    setMergeError(null);
    setMergeTarget(null);
    setMergeSource({
      subjectId: person.subject_id,
      displayName: (person.display_name ?? '').trim(),
      accounts: person.accounts ?? [],
      trustLevel: person.trust_level,
    });
  };

  const merge = async (revision: string) => {
    if (!mergeSource || !mergeTarget) return;
    setBusy(true);
    setMergeError(null);
    try {
      const result = await api.mergeSubjects({
        source_id: mergeSource.subjectId,
        target_id: mergeTarget.subjectId,
      }, revision);
      const targetLabel = mergeTarget.displayName || '未命名';
      setNotice({
        tone: 'ok',
        text: result.moved === 0
          ? `已把「${mergeSource.displayName || '未命名'}」认成「${targetLabel}」。数据没有搬动，随时可以拆开。`
          : `已合并，但有 ${result.moved} 条数据被搬动了——这不该发生，请检查实现。`,
        memorySubjectId: mergeTarget.subjectId,
      });
      const targetId = mergeTarget.subjectId;
      setMergeSource(null);
      setMergeTarget(null);
      await load(appliedSearch, { preferredSubjectId: targetId });
      setReturnTo(targetId);
    } catch (err) {
      setMergeError(explainError(err));
    } finally {
      setBusy(false);
    }
  };

  const unmerge = async (source: SubjectRow, revision: string) => {
    setBusy(true);
    setNotice(null);
    try {
      const result = await api.unmergeSubject(source.subject_id, revision);
      const sourceName = (source.display_name ?? '').trim();
      setNotice({
        tone: 'ok',
        text: result.restored_memories > 0
          ? `已拆开「${sourceName || '未命名记录'}」，并把合并期间写的 ${result.restored_memories} 条记忆归还原主。`
          : `已拆开「${sourceName || '未命名记录'}」。`,
        memorySubjectId: source.subject_id,
      });
      await load(appliedSearch, { preferredSubjectId: source.subject_id });
      setReturnTo(source.subject_id);
    } catch (err) {
      setMergeError(explainError(err));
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

  const allStandalone = useMemo(
    () => subjects.filter((row) => !row.merged_into),
    [subjects],
  );

  const { standalone, mergedHere, orphans, visibleCount } = useMemo(
    () => groupRosterSubjects(subjects, subjectsById, rosterFilter),
    [subjects, subjectsById, rosterFilter],
  );

  const handleFilterChange = (nextFilter: RosterFilter) => {
    setRosterFilter(nextFilter);
    const matching = subjects.filter((row) => matchesRosterFilter(row, nextFilter));
    if (matching.length > 0 && (!selectedId || !matching.some((row) => row.subject_id === selectedId))) {
      const firstStandalone = matching.find((row) => !row.merged_into);
      setSelectedId(firstStandalone?.subject_id ?? matching[0]?.subject_id ?? null);
    }
  };

  const selectedSubject = useMemo(() => {
    if (selectedId) {
      const selected = subjectsById.get(selectedId);
      if (!selected) return null;
      if (matchesRosterFilter(selected, rosterFilter)) return selected;
    }
    return standalone[0] ?? mergedHere[0]?.row ?? orphans[0] ?? null;
  }, [selectedId, subjectsById, standalone, mergedHere, orphans, rosterFilter]);

  const selectedMergedIntoName = useMemo(() => {
    if (!selectedSubject?.merged_into) return null;
    const target = subjectsById.get(selectedSubject.merged_into);
    return target ? ((target.display_name ?? '').trim() || '未命名') : null;
  }, [selectedSubject, subjectsById]);

  const openSubjectMemory = (person: SubjectRow) => {
    navigate(memoryHrefFor(person.subject_id));
  };

  const noneAtAll = !loading && !error && subjects.length === 0;
  const nothingMatched = noneAtAll && appliedSearch !== '';
  const filteredOut = !loading && !error && subjects.length > 0 && visibleCount === 0;

  function selectPerson(id: string) {
    setSelectedId(id);
    openPerson(true);
    if (narrow && viewer?.role === 'owner') setDossierTab('notes');
  }

  const inDetail = narrow && ((tab === 'people' && personOpen && selectedSubject) ||
    (tab === 'groups' && groupOpen && groupId));
  function back() {
    if (!inDetail) onBack();
    else if (tab === 'groups') openGroup(false);
    else openPerson(false);
  }

  const roster = (
    <>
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
          {notice.tone === 'ok' && notice.memorySubjectId ? (
            <button
              type="button"
              className="btn id-notice__action"
              onClick={() => { if (notice.memorySubjectId) navigate(memoryHrefFor(notice.memorySubjectId)); }}
              data-testid="notice-check-memory"
            >
              去记忆页核对归属 →
            </button>
          ) : null}
        </div>
      ) : null}

      <div className={'id-layout relationship-roster' + (personOpen && selectedSubject ? ' show-detail' : '')}>
        <aside className="id-roster" aria-label="联系人名册">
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

          {!loading && selectedId && !subjectsById.has(selectedId) &&
            <p role="alert">指定人物已不可用，请重新选择。</p>}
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
                  onSelect={selectPerson}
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
                    onSelect={selectPerson}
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
                    onSelect={selectPerson}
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

        <div className="id-dossier-pane">
          {selectedSubject ? (
            <SubjectDossier
              subject={selectedSubject}
              mergedIntoName={selectedMergedIntoName}
              viewer={viewer}
              dossierTab={dossierTab}
              onDossierTabChange={setDossierTab}
              busy={busy || renameBusy}
              onRename={openRename}
              onMerge={openMerge}
              onUnmerge={openMerge}
              onOpenMemory={openSubjectMemory}
            />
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

      {rename ? (
        <RenameDialog
          name={rename.name}
          busy={renameBusy}
          error={renameError}
          onNameChange={(name) => setRename({ subjectId: rename.subjectId, name })}
          onCancel={() => {
            setReturnTo(rename.subjectId);
            setRename(null);
          }}
          onSubmit={(event) => void saveName(event)}
        />
      ) : null}

      {mergeSource ? (
        <MergeConfirmDialog
          source={mergeSource}
          splitParent={splitSource?.merged_into ?? null}
          target={mergeTarget}
          onRefresh={() => setMergeError(null)}
          busy={busy}
          error={mergeError}
          onCancel={() => {
            setReturnTo(mergeSource.subjectId);
            setMergeSource(null);
            setMergeTarget(null);
            setMergeError(null);
          }}
          onConfirm={revision => void (splitSource ? unmerge(splitSource, revision) : merge(revision))}
        >
          {!splitSource && <CandidateSearch
            sourceId={mergeSource.subjectId}
            selected={mergeTarget}
            onSelect={party => { setMergeTarget(party); setMergeError(null); }}
            initialCandidates={allStandalone}
            disabled={busy}
          />}
        </MergeConfirmDialog>
      ) : null}
    </>
  );

  return (
    <section className="page identity-page">
      <button type="button" className="back-link" onClick={back}>
        <ArrowLeftIcon /> {inDetail ? '返回名册' : '返回聊天'}
      </button>

      <header className="identity-heading">
        <div>
          <h1 className="page__title">关系</h1>
        </div>
        {tab === 'people' && total > 0 ? (
          <p className="identity-heading__count" data-testid="subjects-count">
            {appliedSearch ? `匹配 ${total} 人` : `${total} 人`}
            {subjects.length < total ? ` · 已加载 ${subjects.length}` : ''}
          </p>
        ) : null}
      </header>

      {viewer?.role === 'owner' && (
        <PageTabs label="关系分区" tabs={SECTIONS} current={tab} onSelect={(next) => {
          if (next === tab) return;
          if (next === 'views') {
            const id = tab === 'groups' ? groupId ?? params.get('group') : selectedSubject?.subject_id ?? selectedId;
            setFocus(id ? { kind: tab === 'groups' ? 'group' : 'person', id } : null);
          }
          params.delete('group');
          params.delete('subject');
          if (next !== 'people') params.set('tab', next);
          else params.delete('tab');
          navigate(`/relationships${params.size ? `?${params}` : ''}`);
        }} />
      )}
      {viewer?.role === 'owner' && (
        <div hidden={tab !== 'groups'} id="domain-panel-groups" role="tabpanel" aria-labelledby="domain-tab-groups">
          <GroupsPanel open={groupOpen} expand={openGroup} onSelect={selectGroup}
            active={tab === 'groups'} initialId={params.get('group')} />
        </div>
      )}
      {viewer?.role === 'owner' && (
        <PageTabPanel tab="views" current={tab}>
          <RelationshipViews key={viewer.subject_id} focus={focus} />
        </PageTabPanel>
      )}

      {/* 保留名册里尚未保存的本人档案，离开看法页则卸载私密证据。 */}
      <div className="identity-people" hidden={tab !== 'people'} id="domain-panel-people"
        role={viewer?.role === 'owner' ? 'tabpanel' : undefined}
        aria-labelledby={viewer?.role === 'owner' ? 'domain-tab-people' : undefined}>
        {roster}
      </div>
    </section>
  );
}
