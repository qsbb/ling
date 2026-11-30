/**
 * 备份页面里"什么时候能做"的判定，以及每日备份日程的小工具。
 *
 * 单独成文件的理由：这两条都是**后端已经定死**的事实，界面只做翻译。
 *
 * 1. `available` 是宿主备份程序的健康（worker.json 15 秒内有心跳），不是
 *    "这台机器能不能跑 docker"。保存日程要写宿主上的文件，所以它不可用
 *    时后端直接 503——界面提前禁用，比让人点了才看到失败清楚。
 * 2. `hour_utc` 是**整点 UTC 小时**，不是"晚 3 点"这种本地说法。默认关闭、
 *    默认 03:00 UTC；这组默认值在后端 `backup_schedule()` 里，界面照抄一份
 *    只是为了旧服务端没回 `schedule` 时有个合理的显示值。
 */
import type { BackupSchedule, BackupStatus } from './api';

export const DEFAULT_BACKUP_SCHEDULE: BackupSchedule = { enabled: false, hour_utc: 3 };

/** 状态里没有 `schedule`（旧宿主程序）时按默认值显示，不假装知道现状。 */
export function scheduleOf(status: BackupStatus | null): BackupSchedule {
  const raw = status?.schedule;
  if (!raw) return DEFAULT_BACKUP_SCHEDULE;
  const hour = Number.isInteger(raw.hour_utc) && raw.hour_utc >= 0 && raw.hour_utc <= 23
    ? raw.hour_utc
    : DEFAULT_BACKUP_SCHEDULE.hour_utc;
  return { enabled: raw.enabled === true, hour_utc: hour };
}

/** 日程保存按钮什么时候能点：宿主不可用时一律不能点（后端会 503）。 */
export function scheduleSavingBlocked(
  status: BackupStatus | null,
  busy: boolean,
): string | null {
  if (busy) return '正在保存…';
  if (!status) return '还没读到宿主状态';
  if (!status.available) return '宿主备份程序未运行';
  return null;
}

/**
 * 某一天**会不会**因为日程产生一个任务，以及那个任务的 ID。
 *
 * `queue_scheduled_backup` 只在 `现在的小时 == hour_utc` 且没有在途任务时写
 * `scheduled-YYYY-MM-DD`。这里只算"标识应该长什么样"，判不判是后端的事。
 */
export function scheduledJobId(date: string): string {
  return `scheduled-${date}`;
}

/** 下拉选项：0–23 的 UTC 整点。**只标 UTC**——换成本地时刻会随浏览器时区变。 */
export function hourOptions(): Array<{ value: number; label: string }> {
  return Array.from({ length: 24 }, (_, hour) => ({
    value: hour,
    label: `${String(hour).padStart(2, '0')}:00 UTC`,
  }));
}

/** 一句话概括当前日程；关闭时也要说清"下一次不会自动备份"。 */
export function describeSchedule(schedule: BackupSchedule): string {
  const hour = `${String(schedule.hour_utc).padStart(2, '0')}:00 UTC`;
  return schedule.enabled ? `每天 ${hour} 自动备份一次` : `未启用（${hour} 不会自动备份）`;
}
