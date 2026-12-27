/** 领域页共用的受控 tab 条（与 URL `?tab=` 同步）。 */
import { useEffect, useState, type KeyboardEvent, type ReactElement, type ReactNode } from 'react';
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

/** 页签手动激活。方向键只移动焦点，避免沿途读取数据、改写历史或卸载表单。 */
function moveTabFocus(event: KeyboardEvent<HTMLElement>) {
  if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey || event.defaultPrevented) return;
  const tab = event.currentTarget;
  if (event.key === ' ' && tab.tagName === 'A') {
    event.preventDefault();
    tab.click();
    return;
  }
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  const tabs = Array.from(tab.parentElement?.querySelectorAll<HTMLElement>(':scope > [role="tab"]:not(:disabled)') ?? []);
  const index = tabs.indexOf(tab);
  if (index < 0) return;
  event.preventDefault();
  const step = event.key === 'ArrowLeft' ? -1 : 1;
  const target = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
    : (index + step + tabs.length) % tabs.length;
  tabs[target]?.focus();
}

export function useTabFocus(current: string) {
  const [focused, setFocused] = useState<string | null>(null);
  // 页面切换可能把整组页签移到另一个容器，原焦点元素移除时不会发出 blur。
  useEffect(() => { setFocused(null); }, [current]);
  return (key: string) => ({
    tabIndex: (focused ?? current) === key ? 0 : -1,
    onFocus: () => setFocused(key),
    onBlur: () => setFocused(null),
    onKeyDown: moveTabFocus,
  });
}

export function PageTabs<T extends string>({
  label,
  tabs,
  current,
  onSelect,
  variant = 'primary',
}: PageTabsProps<T>): ReactElement {
  const tabFocus = useTabFocus(current);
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
          {...tabFocus(tab.key)}
          id={`domain-tab-${tab.key}`}
          aria-selected={current === tab.key}
          aria-controls={`domain-panel-${tab.key}`}
          className={`domain-tab${current === tab.key ? ' domain-tab--active' : ''}`}
          data-testid={tab.testid}
          data-pending={tab.pending}
          aria-label={tab.pending ? tab.label + '，有未保存修改' : undefined}
          onClick={() => { if (current !== tab.key) onSelect(tab.key); }}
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
