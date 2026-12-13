import { describe, it, expect } from 'vitest';
import { searchPages } from './components/PageSearch';
import { activeNavId, allowedPages } from './components/Navigation';
import { parseRoute, routePath } from './route';

describe('正式系统目录和搜索', () => {
  it('十二项全部可以由地址回到原分类', () => {
    const owner = allowedPages(true, false).slice(9);
    expect(owner.map(p => p.label)).toEqual([
      '待处理', '消息排查', '回复性能', '事件日志', '系统检查', '维护任务',
      '备份与恢复', '版本与更新', '模型与生成', '渠道与设备', '工具与插件', '个人设置',
    ]);
    for (const {path, id} of owner) {
      const parsed = parseRoute(path.split('?')[0]!);
      expect(activeNavId(parsed, false, path)).toBe(id);
      expect(routePath(parsed)).toBe(path.split('?')[0]);
    }
  });
  it('成员不查诊断，管理员不进入维护，所有者可按旧名与编号定位', () => {
    const entry = 'in_' + 'a'.repeat(40);
    expect(searchPages(false, false, entry)).toEqual([]);
    expect(searchPages(false, false, '日志')).toEqual([]);
    expect(searchPages(false, true, '系统检查')).toEqual([]);
    expect(searchPages(false, true, '诊断总览')[0]?.path).toBe('/logs');
    expect(searchPages(true, false, '待处理')[0]?.label).toBe('待处理');
    expect(searchPages(false, true, entry)[0]?.path).toBe('/logs?view=messages&entry=' + entry);
    expect(searchPages(true, false, '关于与维护')[0]?.path).toBe('/settings/about');
    expect(searchPages(true, false, '电脑配对')[0]?.path).toBe('/extensions?tab=devices');
    expect(searchPages(true, false, '扩展与接入')[0]?.path).toBe('/extensions');
  });
});
