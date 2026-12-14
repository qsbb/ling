import { describe, expect, it } from 'vitest';
import {
  worldTabFromHref,
  worldTabHref,
  dialogueTabFromHref,
  dialogueTabHref,
  extensionsTabFromHref,
  extensionsTabHref,
  isToolsTab,
  type WorldTab,
} from './tabs';

describe('对话设置与工具分区', () => {
  it('对话设置保留分区深链，拼错参数时展示回复设置', () => {
    for (const tab of ['replies', 'voice', 'groups', 'expressions'] as const) {
      expect(dialogueTabFromHref(dialogueTabHref(tab))).toBe(tab);
    }
    expect(dialogueTabHref('replies')).toBe('/settings/dialogue');
    expect(dialogueTabFromHref('/settings/dialogue?x=1&tab=voice')).toBe('voice');
    expect(dialogueTabFromHref('/settings/dialogue?tab=unknown')).toBe('replies');
  });

  it('工具与渠道共用扩展路径，各自显示对应的页签', () => {
    for (const tab of ['capabilities', 'qq', 'mcp', 'plugins'] as const) {
      expect(extensionsTabFromHref(extensionsTabHref(tab))).toBe(tab);
      expect(isToolsTab(tab)).toBe(true);
    }
    for (const tab of ['connectors', 'devices', 'rooms', 'unknown']) {
      expect(isToolsTab(tab)).toBe(false);
    }
  });
});

describe('世界页 tab：?tab=rhythm ↔ 生活节奏', () => {
  it('?tab=rhythm 深链开在调参 tab', () => {
    expect(worldTabFromHref('/world?tab=rhythm')).toBe('rhythm');
    expect(worldTabFromHref('/world?foo=1&tab=rhythm')).toBe('rhythm');
  });

  it('没有参数时停在默认 tab（它现在在干嘛），不是调参页', () => {
    expect(worldTabFromHref('/world')).toBe('now');
    expect(worldTabFromHref('/')).toBe('now');
    expect(worldTabFromHref('')).toBe('now');
  });

  it('未知的 tab 值回到默认 tab，且不抛异常', () => {
    expect(worldTabFromHref('/world?tab=rhyth')).toBe('now');
    expect(worldTabFromHref('/world?tab=')).toBe('now');
    expect(worldTabFromHref('/world?tab=now')).toBe('now');
    expect(() => worldTabFromHref('/world?tab=%E0%A4%A')).not.toThrow();
    expect(() => worldTabFromHref(':::not-a-url')).not.toThrow();
  });

  it('日记和世界书都能深链', () => {
    expect(worldTabFromHref('/world?tab=diary')).toBe('diary');
    expect(worldTabFromHref('/world?tab=lorebook')).toBe('lorebook');
  });

  it('worldTabHref 与 worldTabFromHref 往返一致', () => {
    const tabs: WorldTab[] = ['now', 'lorebook', 'diary', 'rhythm'];
    for (const tab of tabs) {
      expect(worldTabFromHref(worldTabHref(tab)), `${tab} 往返不一致`).toBe(tab);
    }
    expect(worldTabHref('rhythm')).toBe('/world?tab=rhythm');
    expect(worldTabHref('now')).toBe('/world');
  });
});

/* -------------------------------------------------------------- 交叉不变式 */

describe('两页的 tab 推导互不串味', () => {
  it('一页的调参值不会被另一页认领（/world?tab=dialogue 仍是默认 tab）', () => {
    expect(worldTabFromHref('/world?tab=dialogue')).toBe('now');
    expect(dialogueTabFromHref('/settings/dialogue?tab=rhythm')).toBe('replies');
  });

  it('两条深链都只用 query、不用 hash 路由（DESIGN §1）', () => {
    expect(dialogueTabHref('voice')).not.toContain('#');
    expect(worldTabHref('rhythm')).not.toContain('#');
    expect(dialogueTabFromHref('/settings/dialogue#voice')).toBe('replies');
    expect(worldTabFromHref('/world#rhythm')).toBe('now');
  });
});
