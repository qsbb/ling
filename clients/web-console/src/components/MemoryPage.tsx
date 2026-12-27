import { useEffect, useState } from 'react';
import {
  LIBRARY_SUBVIEWS,
  MANAGE_SUBVIEWS,
  MEMORY_PRIMARY_TABS,
  memoryParams,
  memoryPrimarySectionOf,
  memoryTabFromHref,
  memoryTabHref,
  type MemoryTab,
} from '../memory/memoryHelpers';
import { navigate, useLocationHref } from '../route';
import type { UserInfo } from '../types';
import { MemoryConflictInbox } from './MemoryConflictInbox';
import { MemoryGraphWorkspace } from './MemoryGraphWorkspace';
import { MemoryRecallDebugger } from './MemoryRecallDebugger';
import { PageTabPanel, useTabFocus } from './PageTabs';
import { SubjectDetail } from './SubjectDetail';
import { MemoryContent } from './memory/MemoryContent';
import { MemorySettingsTab } from './memory/MemorySettingsTab';
import '../memory.css';
import '../memory-library.css';

export {
  canRetryForget,
  canSubmitForget,
  decidePurgePoll,
  describePurgeCounts,
  forgetButtonLabel,
  forgetReducer,
  INITIAL_FORGET,
  isForgetAccepted,
  isForgetPolling,
  pollForgetProgress,
  PURGE_POLL_INTERVAL_MS,
  PURGE_POLL_MAX_ATTEMPTS,
  purgeCountsOf,
  type ForgetAcceptedResponse,
  type ForgetAction,
  type ForgetResponse,
  type ForgetState,
  type ForgetStep,
  type PurgeCounts,
  type PurgePollDecision,
  type PurgeStatusItem,
  type PurgeStatusResponse,
} from '../memory/forgetMachine';

export {
  ACCOUNT_GATE_COPY,
  ACCOUNT_SETTINGS_HREF,
  AWARENESS_TERM,
  confidenceLabel,
  coreOriginLabel,
  DEFAULT_FILTERS,
  filterMemories,
  formatAbsoluteTime,
  formatRelativeTime,
  includeMode,
  kindLabel,
  LIMIT_OPTIONS,
  loadingSection,
  memoryErrorCopy,
  memoryPrimarySectionOf,
  memoryQueryFromHref,
  memoryTabFromHref,
  memoryTabHref,
  originLabel,
  scopeLabel,
  SEARCH_DEBOUNCE_MS,
  SEARCH_MAX_LENGTH,
  searchLoadedMemories,
  sortByCreatedDesc,
  SOURCE_OPTIONS,
  sourceLabel,
  visibilityLabel,
  type MemoryErrorCopy,
  type MemoryFilters,
  type MemoryHandlers,
  type MemoryPrimarySection,
  type MemoryResource,
  type MemoryTab,
  type Notice,
  type SectionState,
  type SectionStatus,
  type TombstoneFlags,
} from '../memory/memoryHelpers';

export { CoreMemorySection, type CoreMemorySectionProps } from './memory/CoreMemorySection';
export { MemoryContent, MemoryContentBody, type MemoryContentBodyProps } from './memory/MemoryContent';
export { MemoryDangerZone, type MemoryDangerZoneProps } from './memory/MemoryDangerZone';
export { MemoryListSection, type MemoryListSectionProps } from './memory/MemoryListSection';
export {
  MEMORY_POLICY_PUBLISHED_MESSAGE,
  MEMORY_POLICY_STATUS,
  MemorySettingsTab,
  type MemorySettingsTabProps,
} from './memory/MemorySettingsTab';

export function MemoryPage(props: { user?: UserInfo | null; forcedTab?: MemoryTab } = {}): React.ReactElement {
  const { user } = props;
  // Drop every pending request, selection, import and preview on an identity change.
  const identity = JSON.stringify([user?.id, user?.subject_id, user?.role, user?.must_change_password]);
  return <MemoryWorkspace key={identity} {...props} />;
}

function MemoryWorkspace({
  user = null,
  forcedTab,
}: {
  user?: UserInfo | null;
  forcedTab?: MemoryTab;
} = {}): React.ReactElement {
  const href = useLocationHref();
  // Presence (including an invalid/empty ID) must never fall back to the full library.
  const params = memoryParams(href);
  const subjects = params.getAll('subject');
  const scoped = subjects.length > 0;
  const records = params.getAll('memory_id');
  const sourceId = records.length === 1 && /^[a-zA-Z0-9_-]{1,64}$/.test(records[0] ?? '') ? records[0] : null;
  const subjectId =
    subjects.length === 1 && /^[a-zA-Z0-9_-]{1,64}$/.test(subjects[0] ?? '') ? subjects[0] : null;
  const tab = scoped || records.length ? 'content' : (forcedTab ?? memoryTabFromHref(href));
  // Only an explicit full-library search starts a fresh list, including its local filters.
  const [searchSession, setSearchSession] = useState(0);
  const [importOpen, setImportOpen] = useState(false);
  const [learningDirty, setLearningDirty] = useState(false);
  const [graphVisited, setGraphVisited] = useState(tab === 'graph');

  useEffect(() => {
    if (tab === 'graph') setGraphVisited(true);
  }, [tab]);

  const primarySection = memoryPrimarySectionOf(tab);
  const subviews =
    primarySection === 'library'
      ? LIBRARY_SUBVIEWS
      : primarySection === 'manage'
        ? MANAGE_SUBVIEWS
        : null;

  const tabFocus = useTabFocus(tab);
  const switcher = subviews ? (
    <div className="mem-subswitch" role="tablist" aria-label="子视图切换">
      {subviews.map(({ id, label }) => {
        const active = tab === id;
        return (
          <a
            key={id}
            href={memoryTabHref(id)}
            role="tab"
            {...tabFocus(id)}
            id={`domain-tab-${id}`}
            aria-controls={id === 'graph' || id === 'settings' ? `domain-panel-${id}` : 'mem-content'}
            aria-selected={active}
            className={`mem-subswitch__item${active ? ' mem-subswitch__item--active' : ''}`}
            data-testid={`mem-subtab-${id}`}
            data-pending={id === 'settings' && learningDirty ? true : undefined}
            aria-label={id === 'settings' && learningDirty ? label + '，有未保存修改' : undefined}
            onClick={(event) => {
              if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              if (!active) navigate(memoryTabHref(id));
            }}
          >
            {label}
          </a>
        );
      })}
    </div>
  ) : null;

  return (
    <section className="page mem">
      <header className="mem__head">
        <h1 className="page__title">记忆</h1>
        {primarySection === 'library' && !scoped && !records.length && (
          <button
            type="button"
            className="button mem-import-action"
            data-testid="mem-import-entry"
            aria-expanded={tab === 'content' && importOpen}
            onClick={() => {
              setImportOpen(tab !== 'content' || !importOpen);
              if (tab !== 'content') navigate(memoryTabHref('content'));
            }}
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
              strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M12 16V3M7 8l5-5 5 5M4 14v6h16v-6" />
            </svg>
            导入旧记忆
          </button>
        )}
      </header>
      <div className="mem-nav-bar">
        <nav className="mem-tabs" aria-label="记忆分区">
          {MEMORY_PRIMARY_TABS.map(({ id, label, defaultTab }) => {
            const active = primarySection === id;
            return (
              <a
                key={id}
                id={id === 'library' || id === 'manage' ? undefined : `domain-tab-${defaultTab}`}
                href={memoryTabHref(defaultTab)}
                className={`mem-tab${active ? ' mem-tab--active' : ''}`}
                aria-current={active ? 'location' : undefined}
                data-testid={`mem-tab-${defaultTab}`}
                data-pending={id === 'manage' && learningDirty && !active ? true : undefined}
                aria-label={id === 'manage' && learningDirty && !active ? label + '，有未保存修改' : undefined}
                onClick={(event) => {
                  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                  event.preventDefault();
                  if (!active) navigate(memoryTabHref(defaultTab));
                }}
              >
                {label}
              </a>
            );
          })}
        </nav>
        {tab !== 'graph' && switcher}
      </div>

      <div id="mem-content" role="tabpanel" aria-labelledby={`domain-tab-${tab}`}
        hidden={tab === 'settings' || tab === 'graph' || tab === 'debug' || tab === 'conflicts'}>
        {scoped ? (
          subjectId ? (
            <section className="panel mem-tab-narrow" aria-label="相关记忆">
              <SubjectDetail
                key={`${user?.subject_id ?? ''}:${subjectId}`}
                subjectId={subjectId}
                activeTab="memories"
                onClearMemoryFilter={() => navigate(memoryTabHref('content'))}
              />
            </section>
          ) : (
            <div role="alert" className="panel">
              无效的自然人筛选。
              <button type="button" className="btn" onClick={() => navigate(memoryTabHref('content'))}>
                清除自然人筛选
              </button>
            </div>
          )
        ) : (
          records.length && !sourceId ? (
            <div role="alert" className="panel">
              无效的记忆编号。
              <button type="button" className="btn" onClick={() => navigate(memoryTabHref('content'))}>返回列表</button>
            </div>
          ) : (
            <MemoryContent
              key={sourceId ? 'source' : searchSession}
              sourceId={sourceId}
              tab={tab}
              importControl={{ open: !sourceId && importOpen, setOpen: setImportOpen }}
            />
          )
        )}
      </div>

      <div hidden={tab !== 'graph'} id="domain-panel-graph" role="tabpanel" aria-labelledby="domain-tab-graph">
        {!scoped && graphVisited && (
          <MemoryGraphWorkspace
            user={user}
            active={tab === 'graph'}
            switcher={tab === 'graph' ? switcher : null}
            onSearchAll={() => {
              setImportOpen(false);
              setSearchSession(n => n + 1);
            }}
            onFindRecord={id => {
              setImportOpen(false);
              navigate(`/memory?tab=content&memory_id=${encodeURIComponent(id)}`);
            }}
          />
        )}
      </div>

      <PageTabPanel tab="conflicts" current={tab}>
        <MemoryConflictInbox />
      </PageTabPanel>
      <PageTabPanel tab="debug" current={tab}>
        <MemoryRecallDebugger />
      </PageTabPanel>
      <PageTabPanel tab="settings" current={tab} keepMounted={learningDirty}>
        <MemorySettingsTab onDirtyChange={setLearningDirty} onBack={() => navigate('/memory')} />
      </PageTabPanel>
    </section>
  );
}
