/**
 * 备份日程的显示与提交门禁。
 *
 * 两个"看起来是小事、错了很难发现"的点：
 *
 * 1. 旧宿主程序不回 `schedule`。这时界面**不能**把"关闭"当成用户的现状去显示
 *    成"已关闭"之外的东西，也不能在保存时把 `enabled` 猜成 `true`。
 * 2. 宿主不可用（`available: false`）时保存按钮必须禁用——后端写宿主文件，
 *    这条路必然 503，让人点了才看到失败是把一件已知的事做成意外。
 */
import { describe, expect, it } from 'vitest';
import {
  DEFAULT_BACKUP_SCHEDULE,
  describeSchedule,
  hourOptions,
  scheduleOf,
  scheduleSavingBlocked,
  scheduledJobId,
} from './backupSchedule';
import type { BackupStatus } from './api';

function status(overrides: Partial<BackupStatus> = {}): BackupStatus {
  return {
    available: true,
    archives: [],
    jobs: [],
    schedule: { enabled: false, hour_utc: 3 },
    ...overrides,
  };
}

describe('scheduleOf', () => {
  it('后端给了 schedule 就照抄', () => {
    expect(scheduleOf(status({ schedule: { enabled: true, hour_utc: 23 } }))).toEqual({
      enabled: true,
      hour_utc: 23,
    });
  });

  it('旧服务端没有 schedule 时回默认值（关闭 + 03:00 UTC）', () => {
    const legacy = status();
    delete (legacy as { schedule?: unknown }).schedule;
    expect(scheduleOf(legacy)).toEqual(DEFAULT_BACKUP_SCHEDULE);
  });

  it('小时越界或非整数时退回 3，但保留 enabled', () => {
    expect(scheduleOf(status({ schedule: { enabled: true, hour_utc: 24 } }))).toEqual({
      enabled: true,
      hour_utc: 3,
    });
    expect(scheduleOf(status({ schedule: { enabled: true, hour_utc: 2.5 } }))).toEqual({
      enabled: true,
      hour_utc: 3,
    });
  });

  it('0 点与 23 点都能原样保留（边界值不是"非法值"）', () => {
    expect(scheduleOf(status({ schedule: { enabled: true, hour_utc: 0 } })).hour_utc).toBe(0);
    expect(scheduleOf(status({ schedule: { enabled: true, hour_utc: 23 } })).hour_utc).toBe(23);
  });

  it('null 状态按默认值', () => {
    expect(scheduleOf(null)).toEqual(DEFAULT_BACKUP_SCHEDULE);
  });
});

describe('scheduleSavingBlocked', () => {
  it('宿主可用、不在保存中 → 不挡', () => {
    expect(scheduleSavingBlocked(status(), false)).toBeNull();
  });

  it('宿主不可用 → 挡住，并说清原因', () => {
    expect(scheduleSavingBlocked(status({ available: false }), false)).toBe('宿主备份程序未运行');
  });

  it('保存中优先说明"正在保存"，而不是宿主不可用', () => {
    expect(scheduleSavingBlocked(status({ available: false }), true)).toBe('正在保存…');
  });

  it('还没读到状态时也不能点', () => {
    expect(scheduleSavingBlocked(null, false)).toBe('还没读到宿主状态');
  });
});

describe('hourOptions / describeSchedule / scheduledJobId', () => {
  it('恰好 24 个整点，第一个是 00:00 UTC，最后是 23:00 UTC', () => {
    const options = hourOptions();
    expect(options).toHaveLength(24);
    expect(options[0]).toEqual({ value: 0, label: '00:00 UTC' });
    expect(options[23]).toEqual({ value: 23, label: '23:00 UTC' });
  });

  it('关闭时明说"不会自动备份"', () => {
    expect(describeSchedule({ enabled: false, hour_utc: 3 })).toBe('未启用（03:00 UTC 不会自动备份）');
  });

  it('启用时给出整点', () => {
    expect(describeSchedule({ enabled: true, hour_utc: 0 })).toBe('每天 00:00 UTC 自动备份一次');
  });

  it('每日任务标识固定为 scheduled-YYYY-MM-DD', () => {
    expect(scheduledJobId('2026-11-30')).toBe('scheduled-2026-11-30');
  });
});
