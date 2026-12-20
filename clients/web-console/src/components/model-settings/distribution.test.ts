import { describe, expect, it } from 'vitest';

import type { ProfileResolution } from '../../types';
import { activeFallback, chains, defaultRoles, profile, roleName, textRoles } from './distribution';
import { configuredFallback, EXTRA_ROLES, PRIMARY_ROLES, ROLE_GROUPS, roleLabel, visibleRoleKeys } from './shared';

describe('模型职责分组', () => {
  it('两种设置入口使用相同的分组，群聊选话归自主行为，每项只出现一次', () => {
    const keys = [...PRIMARY_ROLES, ...EXTRA_ROLES].map(role => role.key);
    expect(chains.map(({ title, roles }) => ({ title, keys: roles }))).toEqual(
      ROLE_GROUPS.map(({ title, keys }) => ({ title, keys })),
    );
    expect(chains.find(group => group.title === '自主行为')?.roles).toContain('dialogue.group');
    expect(new Set(keys).size).toBe(keys.length);
    expect(chains.flatMap(group => group.roles).sort()).toEqual([...keys].sort());
    expect(visibleRoleKeys(['dialogue.group', 'dialogue.deep'])).toEqual(['dialogue.group']);
  });

  it('自主反思保留独立授权，图片和专用协议不进入文本默认分配', () => {
    expect(textRoles).toContain('reflection');
    expect(defaultRoles).not.toContain('reflection');
    expect(defaultRoles).toContain('dialogue.group');
    expect(defaultRoles).toEqual(textRoles.filter(key => key !== 'reflection'));
    expect(textRoles).toEqual(['life.plan', 'life.action', 'dialogue.group', 'dialogue.fast', 'memory.extract', 'reflection']);
  });
});

describe('已发布的模型职责', () => {
  const main = { provider_id: 'p', model_id: 'main' };
  const backup = { provider_id: 'p', model_id: 'spare' };
  const choice = { ...main, fallback_provider_id: backup.provider_id, fallback_model_id: backup.model_id };
  const action = profile('life.action', 'fixed', choice);
  const group: ProfileResolution = {
    profile: 'dialogue.group', source: 'inherited', follows: 'life.action', slot: null, effective: main,
    enabled: true, reason: '', requested: null, fell_back: false,
  };

  it('行动停用时不再列出可用备用，明确跟随行动的群聊与单独指定的群聊各自取值', () => {
    const off = { ...action, enabled: false };
    expect(activeFallback([action], action.profile)).toEqual(backup);
    expect(activeFallback([off], action.profile)).toBeNull();
    expect(configuredFallback([off], action.profile)).toEqual(backup);
    expect(activeFallback([action], group.profile, group)).toEqual(backup);
    expect(activeFallback([off], group.profile, group)).toBeNull();
    expect(activeFallback([action], group.profile, { ...group, enabled: false })).toBeNull();
    const separate = profile(group.profile, 'fixed', { ...choice, fallback_model_id: 'other' });
    expect(activeFallback([action, separate], group.profile, { ...group, source: 'explicit', follows: null }))
      .toEqual({ ...backup, model_id: 'other' });
  });

  it('默认备用只传给获准的职责，独立反思保留禁用语义', () => {
    expect(activeFallback([profile(action.profile, 'default')], action.profile, undefined, backup)).toEqual(backup);
    expect(activeFallback([profile('reflection', 'default')], 'reflection', undefined, backup)).toBeNull();
    expect(activeFallback([profile('dialogue.fast', 'fixed', choice)], action.profile, undefined, backup)).toBeNull();
    expect(roleLabel('dialogue.fast')).toBe('日常对话');
    expect(roleName('dialogue.fast')).toBe('说话模型');
    expect(roleName('dialogue.group')).toBe('群聊选话');
  });
});
