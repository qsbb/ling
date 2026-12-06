import React from 'react';
import { navigate, useLocationHref } from '../route';
import { extensionsTabFromHref, extensionsTabHref, type ExtensionsTab } from '../tabs';
import { ConnectorsPage } from './ConnectorsPage';
import { EmergencyStopBar } from './EmergencyStopBar';
import { ExternalPluginsPage } from './ExternalPluginsPage';
import { ArrowLeftIcon } from './Icons';
import { McpServersPanel } from './McpServersPanel';
import { PageTabPanel, PageTabs, type PageTabSpec } from './PageTabs';
import '../connectors.css';

export interface ExtensionsPageProps {
  onBack: () => void;
}

const EXT_TABS: readonly PageTabSpec<ExtensionsTab>[] = [
  { key: 'connectors', label: '消息渠道', testid: 'ext-tab-connectors' },
  { key: 'mcp', label: '标准 MCP', testid: 'ext-tab-mcp' },
  { key: 'plugins', label: '外部插件', testid: 'ext-tab-plugins' },
];

/** 一级页「扩展与接入」（/extensions）：统一收纳消息渠道、标准 MCP 与外部 HTTP 插件。 */
export function ExtensionsPage({ onBack }: ExtensionsPageProps): React.ReactElement {
  const href = useLocationHref();
  const tab = extensionsTabFromHref(href);
  const openTab = (next: ExtensionsTab) => navigate(extensionsTabHref(next));

  return (
    <section className="page extensions-page" data-testid="extensions-page">
      <header className="extensions-page__head mem__head">
        <button type="button" className="back-link" onClick={onBack}>
          <ArrowLeftIcon /> 返回对话
        </button>
        <div className="extensions-page__title-row">
          <div className="extensions-page__heading">
            <h1 className="page__title">扩展与接入</h1>
            <p className="page__subtitle">她从哪些平台收发消息，以及可调用的标准 MCP 与第三方插件。</p>
          </div>
          <PageTabs label="扩展分区" tabs={EXT_TABS} current={tab} onSelect={openTab} />
        </div>
      </header>

      <EmergencyStopBar compact />

      <div className="extensions-page__body">
        <PageTabPanel tab="connectors" current={tab}>
          <ConnectorsPage onBack={onBack} embedded />
        </PageTabPanel>
        <PageTabPanel tab="mcp" current={tab}>
          <McpServersPanel />
        </PageTabPanel>
        <PageTabPanel tab="plugins" current={tab}>
          <ExternalPluginsPage onBack={onBack} embedded />
        </PageTabPanel>
      </div>
    </section>
  );
}
