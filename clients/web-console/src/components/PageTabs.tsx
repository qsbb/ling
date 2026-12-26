/** 领域页共用的受控 tab 条（与 URL `?tab=` 同步）。 */
import type { ReactElement, ReactNode } from 'react';
import { ArrowLeftIcon } from './Icons';

interface SectionHeaderProps {
  title: string;
  backLabel?: string;
  onBack: () => void;
  children?: ReactNode;
}

export function SectionHeader({ title, onBack, children, backLabel = '返回对话' }: SectionHeaderProps) {
  return (
    <header className="section-header">
      <div className="section-header__title">
        <button type="button" className="section-header__back" title={backLabel} aria-label={backLabel} onClick={onBack}>
          <ArrowLeftIcon size={18} />
        </button>
        <h1 className="page__title">{title}</h1>
      </div>
      {children}
    </header>
  );
}

export interface PageTabSpec<T extends string> {
  key: T;
  label: string;
  testid: string;
  pending?: boolean;
}

interface PageTabsProps<T extends string> {
  label: string;
  tabs: readonly PageTabSpec<T>[];
  current: T;
  onSelect: (tab: T) => void;
  variant?: 'primary' | 'sub';
}

export function PageTabs<T extends string>({
  label,
  tabs,
  current,
  onSelect,
  variant = 'primary',
}: PageTabsProps<T>): ReactElement {
  return (
    <div
      className={`domain-tabs${variant === 'sub' ? ' domain-tabs--sub' : ''}`}
      role="tablist"
      aria-label={label}
    >
      {tabs.map((tab) => (
        <button
          key={tab.key}
          type="button"
          role="tab"
          id={`domain-tab-${tab.key}`}
          aria-selected={current === tab.key}
          aria-controls={`domain-panel-${tab.key}`}
          className={`domain-tab${current === tab.key ? ' domain-tab--active' : ''}`}
          data-testid={tab.testid}
          data-pending={tab.pending}
          aria-label={tab.pending ? tab.label + '，有未保存修改' : undefined}
          onClick={() => onSelect(tab.key)}
        >
          {tab.label}
        </button>
      ))}
    </div>
  );
}

export function PageTabPanel<T extends string>({
  tab,
  current,
  keepMounted = false,
  children,
}: {
  tab: T;
  current: T;
  /** 由上层在需要保留草稿时启用。 */
  keepMounted?: boolean;
  children: ReactNode;
}): ReactElement {
  return (
    <div
      id={`domain-panel-${tab}`}
      className="domain-tabpanel"
      role="tabpanel"
      aria-labelledby={`domain-tab-${tab}`}
      hidden={current !== tab}
    >
      {current === tab || keepMounted ? children : null}
    </div>
  );
}
