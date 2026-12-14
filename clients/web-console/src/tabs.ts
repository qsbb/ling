export type DialogueTab = 'replies' | 'voice' | 'groups' | 'expressions';
export type WorldTab = 'now' | 'lorebook' | 'diary' | 'rhythm';
type ToolsTab = 'message-tools' | 'capabilities' | 'qq' | 'mcp' | 'plugins';
export type ExtensionsTab = 'access' | 'connectors' | 'rooms' | 'devices' | ToolsTab;

export function isToolsTab(tab: string | null): tab is ToolsTab {
  return tab === 'message-tools' || tab === 'capabilities' || tab === 'qq' || tab === 'mcp' || tab === 'plugins';
}

function splitHref(href: string): { path: string; params: URLSearchParams } {
  const [rawPath = '', rawQuery = ''] = href.split('?');
  const path = rawPath.replace(/\/+$/, '') || '/';
  return { path, params: new URLSearchParams(rawQuery) };
}

export function dialogueTabFromHref(href: string): DialogueTab {
  const tab = splitHref(href).params.get('tab');
  return tab === 'voice' || tab === 'groups' || tab === 'expressions' ? tab : 'replies';
}

export function dialogueTabHref(tab: DialogueTab): string {
  return tab === 'replies' ? '/settings/dialogue' : '/settings/dialogue?tab=' + tab;
}

export function worldTabFromHref(href: string): WorldTab {
  const { path, params } = splitHref(href);
  if (path === '/settings/life') return 'rhythm';
  const tab = params.get('tab');
  if (tab === 'lorebook' || tab === 'diary' || tab === 'rhythm') return tab;
  return 'now';
}

export function worldTabHref(tab: WorldTab, href = '/world'): string {
  const { params } = splitHref(href);
  if (tab === 'now') params.delete('tab');
  else params.set('tab', tab);
  const query = params.toString();
  return query ? `/world?${query}` : '/world';
}

export function extensionsTabFromHref(href: string): ExtensionsTab {
  const { params } = splitHref(href);
  const tab = params.get('tab');
  if (isToolsTab(tab) || tab === 'access' || tab === 'rooms' || tab === 'devices') return tab;
  return 'connectors';
}

export function extensionsTabHref(tab: ExtensionsTab): string {
  return tab === 'connectors' ? '/extensions' : `/extensions?tab=${tab}`;
}
