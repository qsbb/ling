export type PersonaTab = 'persona' | 'dialogue' | 'expressions';
export type WorldTab = 'now' | 'lorebook' | 'diary' | 'rhythm';
export type ExtensionsTab = 'connectors' | 'rooms' | 'devices' | 'mcp' | 'plugins';

function splitHref(href: string): { path: string; params: URLSearchParams } {
  const [rawPath = '', rawQuery = ''] = href.split('?');
  const path = rawPath.replace(/\/+$/, '') || '/';
  return { path, params: new URLSearchParams(rawQuery) };
}

export function personaTabFromHref(href: string): PersonaTab {
  const { path, params } = splitHref(href);
  if (params.get('tab') === 'dialogue') return 'dialogue';
  if (params.get('tab') === 'expressions') return 'expressions';
  if (path === '/settings/dialogue') return 'dialogue';
  return 'persona';
}

export function personaTabHref(tab: PersonaTab): string {
  if (tab === 'dialogue') return '/persona?tab=dialogue';
  if (tab === 'expressions') return '/persona?tab=expressions';
  return '/persona';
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
  if (tab === 'mcp' || tab === 'plugins' || tab === 'rooms' || tab === 'devices') return tab;
  return 'connectors';
}

export function extensionsTabHref(tab: ExtensionsTab): string {
  return tab === 'connectors' ? '/extensions' : `/extensions?tab=${tab}`;
}
