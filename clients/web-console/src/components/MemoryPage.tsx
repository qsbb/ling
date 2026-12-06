import { useEffect, useState } from 'react';
import {
  LIBRARY_SUBVIEWS,
  MANAGE_SUBVIEWS,
  MEMORY_PRIMARY_TABS,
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
import { PageTabPanel } from './PageTabs';
import { SubjectDetail } from './SubjectDetail';
import { MemoryContent } from './memory/MemoryContent';
import { MemorySettingsTab } from './memory/MemorySettingsTab';
import '../memory.css';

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

export function MemoryPage({
  user = null,
  forcedTab,
}: {
  user?: UserInfo | null;
  forcedTab?: MemoryTab;
} = {}): React.ReactElement {
  const href = useLocationHref();
  // Presence (including an invalid/empty ID) must never fall back to the full library.
  const subjects = new URLSearchParams(href.split('?')[1] ?? '').getAll('subject');
  const scoped = subjects.length > 0;
  const subjectId =
    subjects.length === 1 && /^[a-zA-Z0-9_-]{1,64}$/.test(subjects[0] ?? '') ? subjects[0] : null;
  const tab = scoped ? 'content' : (forcedTab ?? memoryTabFromHref(href));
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

  return (
    <section className="page mem">
      <header className="mem__head">
        <h1 className="page__title">记忆</h1>
        <p className="page__subtitle">查看她记下的事，并纠正不准确的内容。</p>
      </header>
      <div className="mem-nav-bar">
        <nav className="mem-tabs" aria-label="记忆分区">
          {MEMORY_PRIMARY_TABS.map(({ id, label, defaultTab }) => {
            const active = primarySection === id;
            return (
              <a
                key={id}
                id={`domain-tab-${defaultTab}`}
                href={memoryTabHref(defaultTab)}
                className={`mem-tab${active ? ' mem-tab--active' : ''}`}
                aria-current={active ? 'location' : undefined}
                data-testid={`mem-tab-${defaultTab}`}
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
        {subviews ? (
          <div className="mem-subswitch" role="tablist" aria-label="子视图切换">
            {subviews.map(({ id, label }) => {
              const active = tab === id;
              return (
                <a
                  key={id}
                  href={memoryTabHref(id)}
                  role="tab"
                  aria-selected={active}
                  className={`mem-subswitch__item${active ? ' mem-subswitch__item--active' : ''}`}
                  data-testid={`mem-subtab-${id}`}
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
        ) : null}
      </div>

      <div hidden={tab === 'settings' || tab === 'graph' || tab === 'debug' || tab === 'conflicts'}>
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
          <MemoryContent tab={tab} />
        )}
      </div>

      {!scoped && graphVisited ? (
        <div hidden={tab !== 'graph'}>
          <MemoryGraphWorkspace user={user} active={tab === 'graph'} />
        </div>
      ) : null}

      <PageTabPanel tab="conflicts" current={tab}>
        <MemoryConflictInbox />
      </PageTabPanel>
      <PageTabPanel tab="debug" current={tab}>
        <MemoryRecallDebugger />
      </PageTabPanel>
      <PageTabPanel tab="settings" current={tab}>
        <MemorySettingsTab onBack={() => navigate('/memory')} />
      </PageTabPanel>
    </section>
  );
}
