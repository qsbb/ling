import React from 'react';
import { navigate, useLocationHref } from '../route';
import { extensionsTabFromHref, extensionsTabHref, isToolsTab, type ExtensionsTab } from '../tabs';
import { CapabilitiesPanel } from './CapabilitiesPanel';
import { QQCapabilityPanel } from './QQCapabilityPanel';
import { DesktopPage } from './DesktopPage';
import { LiveRoomsPanel, useLiveRooms } from './LiveRooms';
import { ConnectorsPage } from './ConnectorsPage';
import { EmergencyStopBar } from './EmergencyStopBar';
import { ExternalPluginsPage } from './ExternalPluginsPage';
import { ArrowLeftIcon } from './Icons';
import { McpServersPanel } from './McpServersPanel';
import { PageTabPanel, PageTabs, type PageTabSpec } from './PageTabs';
import '../connectors.css';

export interface ExtensionsPageProps {
  onBack: () => void;
  siteUrl?: string;
}

const EXT_TABS: readonly PageTabSpec<ExtensionsTab>[] = [
  { key: 'connectors', label: '消息渠道', testid: 'ext-tab-connectors' },
  { key: 'rooms', label: '直播间', testid: 'ext-tab-rooms' },
  { key: 'devices', label: '电脑配对', testid: 'ext-tab-devices' },
  { key: 'capabilities', label: '通用能力', testid: 'ext-tab-capabilities' },
  { key: 'qq', label: 'QQ 授权', testid: 'ext-tab-qq' },
  { key: 'mcp', label: '标准 MCP', testid: 'ext-tab-mcp' },
  { key: 'plugins', label: '外部插件', testid: 'ext-tab-plugins' },
];

/** 一级页「扩展与接入」（/extensions）：统一收纳消息渠道、标准 MCP 与外部 HTTP 插件。 */
function Rooms() {
  const rooms = useLiveRooms();
  return rooms.error ? <div role="alert">{rooms.error} <button onClick={rooms.reload}>重试</button></div>
    : <LiveRoomsPanel connectors={rooms.connectors} onReload={rooms.reload} />;
}

export function ExtensionsPage({ onBack, siteUrl = '' }: ExtensionsPageProps): React.ReactElement {
  const href = useLocationHref();
  const tab = extensionsTabFromHref(href);
  const tools = isToolsTab(tab);
  const openTab = (next: ExtensionsTab) => navigate(extensionsTabHref(next));

  return (
    <section className="page extensions-page" data-testid="extensions-page">
      <header className="extensions-page__head mem__head">
        <button type="button" className="back-link" onClick={onBack}>
          <ArrowLeftIcon /> 返回对话
        </button>
        <div className="extensions-page__title-row">
          <div className="extensions-page__heading">
            <h1 className="page__title">{tools ? '工具与插件' : '渠道与设备'}</h1>
          </div>
          <PageTabs label="扩展分区" tabs={EXT_TABS.filter(({ key }) => isToolsTab(key) === tools)} current={tab} onSelect={openTab} />
        </div>
      </header>

      <EmergencyStopBar compact />

      <div className="extensions-page__body">
        <PageTabPanel tab="connectors" current={tab}>
          <ConnectorsPage onBack={onBack} embedded />
        </PageTabPanel>
        <PageTabPanel tab="rooms" current={tab}><Rooms /></PageTabPanel>
        <PageTabPanel tab="devices" current={tab}>
          <DesktopPage siteUrl={siteUrl} pairingOnly />
        </PageTabPanel>
        <PageTabPanel tab="capabilities" current={tab}>
          <CapabilitiesPanel onBack={onBack} />
        </PageTabPanel>
        <PageTabPanel tab="qq" current={tab}>
          <QQCapabilityPanel />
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
