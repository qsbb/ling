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
import { McpServersPanel } from './McpServersPanel';
import { PageTabPanel, PageTabs, SectionHeader, type PageTabSpec } from './PageTabs';
import '../connectors.css';

export interface ExtensionsPageProps {
  onBack: () => void;
  siteUrl?: string;
}

const EXT_TABS: readonly PageTabSpec<ExtensionsTab>[] = [
  { key: 'connectors', label: '消息渠道', testid: 'ext-tab-connectors' },
  { key: 'rooms', label: '直播间', testid: 'ext-tab-rooms' },
  { key: 'devices', label: '电脑配对', testid: 'ext-tab-devices' },
  { key: 'capabilities', label: '工具活动', testid: 'ext-tab-capabilities' },
  { key: 'message-tools', label: '消息工具', testid: 'ext-tab-message-tools' },
  { key: 'qq', label: 'QQ 授权', testid: 'ext-tab-qq' },
  { key: 'mcp', label: 'MCP 服务', testid: 'ext-tab-mcp' },
  { key: 'plugins', label: 'HTTP 插件', testid: 'ext-tab-plugins' },
];

/** 一级页「扩展与接入」（/extensions）：统一收纳消息渠道、标准 MCP 与外部 HTTP 插件。 */
function Rooms() {
  const rooms = useLiveRooms();
  return rooms.error ? <div role="alert">{rooms.error} <button type="button" className="button button--small" onClick={rooms.reload}>重试</button></div>
    : <LiveRoomsPanel connectors={rooms.connectors} onReload={rooms.reload} />;
}

export function ExtensionsPage({ onBack, siteUrl = '' }: ExtensionsPageProps): React.ReactElement {
  const href = useLocationHref();
  const tab = extensionsTabFromHref(href);
  const tools = isToolsTab(tab);
  const [agentDirty, setAgentDirty] = React.useState(false);
  const [messageDirty, setMessageDirty] = React.useState(false);
  React.useEffect(() => {
    if (!tools) { setAgentDirty(false); setMessageDirty(false); }
  }, [tools]);
  const access = tab === 'access';
  const openTab = (next: ExtensionsTab) => navigate(extensionsTabHref(next));
  if (tab === 'connectors') return <section className="page settings-view extensions-page" data-testid="extensions-page">
    <ConnectorsPage onBack={onBack} embedded />
  </section>;

  return (
    <section className="page settings-view extensions-page" data-testid="extensions-page">
      <SectionHeader backLabel="返回系统" title={access ? '访问权限' : tools ? '工具与插件' : '渠道与设备'} onBack={onBack}>
        {!access && <PageTabs label="扩展分区" tabs={EXT_TABS.filter(({ key }) => isToolsTab(key) === tools)
          .map(item => ({ ...item, pending: item.key === 'capabilities' ? agentDirty : item.key === 'message-tools' && messageDirty }))}
          current={tab} onSelect={openTab} />}
      </SectionHeader>
      {tools && <EmergencyStopBar compact />}

      <div className="extensions-page__body">
        {access && <ConnectorsPage onBack={onBack} embedded area="access" />}
        <PageTabPanel tab="message-tools" current={tab} keepMounted={tools && messageDirty}>
          <ConnectorsPage onBack={onBack} embedded area="tools" onDirtyChange={setMessageDirty} />
        </PageTabPanel>
        <PageTabPanel tab="rooms" current={tab}><Rooms /></PageTabPanel>
        <PageTabPanel tab="devices" current={tab}>
          <DesktopPage siteUrl={siteUrl} pairingOnly />
        </PageTabPanel>
        <PageTabPanel tab="capabilities" current={tab} keepMounted={tools && agentDirty}>
          <CapabilitiesPanel agentDirty={agentDirty} onDirtyChange={setAgentDirty} />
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
