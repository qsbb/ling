import { describe, expect, it } from 'vitest';

import { chains, defaultRoles, textRoles } from './distribution';
import { EXTRA_ROLES, PRIMARY_ROLES, ROLE_GROUPS, visibleRoleKeys } from './shared';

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
