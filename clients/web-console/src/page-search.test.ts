import { describe, it, expect } from 'vitest';
import { searchPages } from './components/PageSearch';
import { activeNavId, allowedPages } from './components/Navigation';
import { parseRoute, routePath } from './route';

describe('正式系统目录和搜索', () => {
  it('新旧名称都能打开平台会话，和 Ling 聊天仍使用独立入口', () => {
    for (const term of ['平台会话', '平台对话', '会话管理']) {
      expect(searchPages(false, false, term)[0]).toMatchObject({ label: '平台会话', path: '/' });
    }
    expect(searchPages(false, false, '和 Ling 聊天')[0]?.path).toBe('/chat');
  });

  it('应用中心可搜索，只有所有者能直达直播、桌面和视频筛选', () => {
    expect(searchPages(false, false, '应用中心')[0]?.path).toBe('/dashboard?view=apps');
    const bilibili = '/dashboard?view=apps&app=bilibili';
    for (const [term, path] of Object.entries({
      '直播': '/live', '桌面': '/desktop', '哔哩哔哩': bilibili, 'B站': bilibili,
      '抖音': '/dashboard?view=apps&app=douyin', '短视频': '/dashboard?view=apps&app=douyin',
      'B 站': bilibili, 'bilibili': bilibili, '视频筛选': bilibili, '选视频': bilibili,
    })) {
      expect(searchPages(true, false, term)[0]?.path, term).toBe(path);
      expect(activeNavId(parseRoute(path), false, path)).toBe('apps');
      expect(searchPages(false, false, term)).toEqual([]);
      expect(searchPages(false, true, term)).toEqual([]);
    }
    expect(searchPages(true, false, '直播间设置')[0]?.path).toBe('/extensions?tab=rooms');
    expect(searchPages(true, false, '读取字幕')[0]?.path).toBe('/extensions?tab=capabilities');
  });

  it('系统各项都可以由地址回到原分类', () => {
    const pages = allowedPages(true, false);
    expect(pages.find(p => p.id === 'dialogue')).toMatchObject({ group: 'character', access: 'owner' });
    const owner = pages.filter(p => ['inbox', 'diagnostics', 'maintenance', 'settings'].includes(p.group));
    expect(owner.map(p => p.label)).toEqual([
      '系统概览', '消息排查', '回复耗时', '事件日志', '调用记录', '后台运行记录', '系统检查', '功能测试', '维护记录',
      '备份与恢复', '版本与更新', '模型与生成', '渠道与设备', '访问权限', '工具与插件', '个人设置',
    ]);
    for (const {path, id} of owner) {
      const parsed = parseRoute(path.split('?')[0]!);
      expect(activeNavId(parsed, false, path)).toBe(id);
      expect(routePath(parsed)).toBe(path.split('?')[0]);
    }
  });
  it('按原有功能找到唯一编辑入口，成员不能搜索所有者页面', () => {
    for (const [term, target] of Object.entries({
      '群消息恢复':'/extensions', '谁能使用 Ling':'/extensions?tab=access', '合并转发':'/extensions?tab=message-tools',
      '表情包自动采集':'/settings/dialogue?tab=expressions&section=collect',
      '表情包待审池':'/settings/dialogue?tab=expressions&section=review',
    })) {
      expect(searchPages(true, false, term)[0]?.path).toBe(target);
      expect(searchPages(false, false, term)).toEqual([]);
    }
  });

  it('通用设置按作用范围搜索，并遵守角色权限', () => {
    for (const [term, path] of Object.entries({
      '对话与主动性': '/settings/dialogue', '音色': '/settings/dialogue?tab=voice',
      '群聊发言': '/settings/dialogue?tab=groups&section=defaults',
      '群背景': '/settings/dialogue?tab=groups&section=interaction',
      '跨群使用': '/settings/dialogue?tab=groups&section=terms',
      '接收账号': '/settings/dialogue?tab=groups&section=accounts',
      '免打扰时段': '/settings/dialogue?section=contact',
      '直入处理': '/settings/dialogue?section=debug',
      '表情包': '/settings/dialogue?tab=expressions',
      'QQ 授权': '/extensions?tab=qq', MCP: '/extensions?tab=mcp',
    })) {
      expect(searchPages(true, false, term)[0]?.path).toBe(path);
      expect(searchPages(false, false, term)).toEqual([]);
      expect(searchPages(false, true, term)).toEqual([]);
      expect(activeNavId(parseRoute(path), false, path)).toBe(path.startsWith('/extensions') ? 'tools' : 'dialogue');
    }
  });
  it('成员不查诊断，管理员不进入维护，所有者可按旧名与编号定位', () => {
    const entry = 'in_' + 'a'.repeat(40);
    expect(searchPages(false, false, entry)).toEqual([]);
    expect(searchPages(false, false, '日志')).toEqual([]);
    expect(searchPages(false, true, '系统检查')).toEqual([]);
    expect(searchPages(false, true, '诊断总览')[0]?.path).toBe('/logs');
    expect(searchPages(true, false, '待处理')[0]?.label).toBe('系统概览');
    expect(searchPages(true, false, '回复性能')[0]?.path).toBe('/logs?view=performance');
    expect(searchPages(true, false, '第二条才回')[0]?.path).toBe('/logs?view=messages&symptom=next');
    expect(searchPages(true, false, '数据库')[0]?.path).toBe('/logs?metrics=full');
    expect(searchPages(false, true, '数据库')).toEqual([]);
    expect(searchPages(false, false, '数据库')).toEqual([]);
    expect(searchPages(false, true, entry)[0]?.path).toBe('/logs?view=messages&entry=' + entry);
    expect(searchPages(true, false, '关于与维护')[0]?.path).toBe('/settings/about');
    expect(searchPages(true, false, '电脑配对')[0]?.path).toBe('/extensions?tab=devices');
    expect(searchPages(true, false, '扩展与接入')[0]?.path).toBe('/extensions');
  });
  it('按 API 返回的追踪号、会话号和轮次号精确排查，普通成员不显示', () => {
    const hex = 'a4'.repeat(12);
    for (const [id, key] of [
      ['f2ac'.repeat(8), 'trace_id'], ['A4'.repeat(4), 'trace_id'], ['b'.repeat(64), 'trace_id'],
      ['win_' + hex, 'session_id'], ['sess_' + hex, 'session_id'], ['turn_' + hex, 'turn_id'],
    ] as const) {
      const route = '/logs?view=events&' + key + '=' + id.toLowerCase();
      expect(searchPages(true, false, ' ' + id + ' ')[0]?.path).toBe(route);
      expect(searchPages(false, true, id)[0]?.path).toBe(route);
      expect(searchPages(false, false, id)).toEqual([]);
    }
    expect(searchPages(true, false, 'trace_Test-12')[0]?.path)
      .toBe('/logs?view=events&trace_id=trace_Test-12');
    for (const wrong of ['win_' + hex + '0', 'f'.repeat(65), 'f'.repeat(7), 'win_' + hex + '&extra=1']) {
      expect(searchPages(true, false, wrong)).toEqual([]);
    }
  });
});
