export type LegacyLimit = 'tools_enabled' | 'browser_search_enabled' | 'bilibili_search_enabled';

export interface ToolScope {
  window_id: string;
  channel: string;
  group: boolean;
  revision: number;
  paused: boolean;
}

export interface ToolStep {
  tool: string;
  status: string;
  source?: string;
  result?: string;
  send?: string;
  recall?: string;
}

export interface ToolEvent {
  id: string;
  at: string;
  scope: ToolScope | null;
  steps: ToolStep[];
  review?: boolean;
}

export interface ToolActivity {
  events: ToolEvent[];
  limits: ToolScope[];
  legacy: LegacyLimit[];
  revision: number;
}
