import { useCallback, useEffect, useRef, useState } from 'react';
import { api, backupDownloadPath, type BackupArchive, type BackupStatus } from '../api';
import {
  describeSchedule,
  hourOptions,
  scheduleOf,
  scheduleSavingBlocked,
} from '../backupSchedule';
import { explainError } from '../errors';
import { ArrowLeftIcon } from './Icons';
import { Link } from './system/common';
import '../settings.css';
import './backup-restore.css';

const jobLabels = {
  queued: '等待执行',
  running: '正在执行',
  succeeded: '完成',
  failed: '失败',
  unknown: '结果待核对',
};

function localTime(time: string): string {
  return new Date(time).toLocaleString('zh-CN', { hour12: false });
}

function archiveTime(archive: BackupArchive): string {
  return localTime(archive.created_at);
}

function archiveType(archive: BackupArchive): string {
  if (!archive.source) return '旧版整包';
  return {git: 'Git 快照整包', image: '镜像整包', source: '源码整包'}[archive.source];
}

function archiveProof(archive: BackupArchive): string {
  return archive.verified_at
    ? `本机于 ${localTime(archive.verified_at)} 恢复并启动成功`
    : '本机暂无恢复验证记录';
}

const phaseNames: Record<string, string> = {
  preparing: '准备中', stopping: '正在停写', backing_up: '正在备份数据',
  starting: '正在恢复服务', packaging: '服务已启动，正在打包', reconciling: '正在核对撤回与回执',
  verified: '已核对恢复卷', switching: '正在切换数据卷', opening: '正在检查新服务',
  review_data: '等待核对数据缺口', held: '等待核对原任务', returning: '正在恢复原服务',
};

export function BackupRestorePage({ onBack }: { onBack: () => void }) {
  const [status, setStatus] = useState<BackupStatus | null>(null);
  const [selected, setSelected] = useState<BackupArchive | null>(null);
  const [busy, setBusy] = useState(false);
  const [networkError, setNetworkError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [scheduleBusy, setScheduleBusy] = useState(false);
  const [scheduleError, setScheduleError] = useState<string | null>(null);
  const [scheduleNotice, setScheduleNotice] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const pending = useRef<{ action: string; id: string } | null>(null);

  const scheduleRevision = useRef(0);
  const requests = useRef(0);
  const applied = useRef(0);
  const loadStatus = useCallback(async (signal?: AbortSignal) => {
    const revision = scheduleRevision.current;
    const request = ++requests.current;
    const next = await api.backupStatus(signal);
    if (!signal?.aborted && request > applied.current) {
      applied.current = request;
      // 查询发出后可能已保存新日程。仍接收任务进度，保留刚确认的开关和时间。
      setStatus((current) => current && revision !== scheduleRevision.current
        ? { ...next, schedule: current.schedule } : next);
      setNetworkError(null);
    }
    return next;
  }, []);

  const queue = async (archive?: BackupArchive) => {
    const action = archive ? 'restore' : 'create';
    if (status?.protocol !== 2) return api.queueBackup(action, archive?.name);
    const key = archive ? archive.name + archive.archive_id : action;
    if (pending.current?.action !== key) {
      const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), value =>
        value.toString(16).padStart(2, '0')).join('');
      pending.current = { action: key, id };
    }
    const id = pending.current.id;
    try {
      return await api.queueBackup(action, archive?.name, id, archive?.archive_id);
    } catch (error) {
      const latest = await loadStatus();
      const original = latest.jobs.find(job => job.id === id);
      if (!original) throw error;
      return original;
    }
  };

  const working = Boolean(
    status?.jobs.some((job) => job.status === 'queued' || job.status === 'running'),
  );

  useEffect(() => {
    const controller = new AbortController();
    const loadInitial = async () => {
      try {
        await loadStatus(controller.signal);
      } catch (cause) {
        if (!controller.signal.aborted) setNetworkError(explainError(cause).reason);
      }
    };
    void loadInitial();
    return () => controller.abort();
  }, [loadStatus]);

  useEffect(() => {
    if (!working && !status?.maintenance) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        await loadStatus(controller.signal);
      } catch (cause) {
        if (!controller.signal.aborted) setNetworkError(explainError(cause).reason);
      } finally {
        if (!controller.signal.aborted) {
          timer = setTimeout(() => {
            void poll();
          }, 2000);
        }
      }
    };
    timer = setTimeout(() => {
      void poll();
    }, 2000);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [loadStatus, working, status?.maintenance?.id]);

  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    setActionError(null);
    try {
      await action();
      await loadStatus();
      pending.current = null;
    } catch (cause) {
      setActionError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  };

  const schedule = scheduleOf(status);
  const scheduleBlock = scheduleSavingBlocked(status, scheduleBusy);
  const saveSchedule = async (next: { enabled: boolean; hour_utc: number }) => {
    setScheduleBusy(true);
    setScheduleError(null);
    setScheduleNotice(null);
    try {
      const saved = await api.saveBackupSchedule(next);
      scheduleRevision.current += 1;
      setStatus((current) => (current ? { ...current, schedule: saved.schedule } : current));
      setScheduleNotice(`已保存：${describeSchedule(saved.schedule)}。`);
    } catch (cause) {
      const explained = explainError(cause);
      const hostDown =
        explained.code === 'unsupported_capability' && cause instanceof Error && cause.message;
      setScheduleError(
        hostDown
          ? cause.message
          : `${explained.reason}${explained.hint ? `（${explained.hint}）` : ''}`,
      );
    } finally {
      setScheduleBusy(false);
    }
  };

  const last = status?.jobs[0];
  const active = status?.maintenance;
  const disabled = busy || working || !!active || !status?.available;

  return (
    <section className="page page--narrow backup-page" data-testid="backup-restore-page">
      <header className="page__head">
        <button type="button" className="back-link" onClick={onBack}>
          <ArrowLeftIcon /> 返回系统
        </button>
        <h1 className="page__title">备份与恢复</h1>
      </header>

      <div className="backup-page__body">
        <section className="card">
          <h2 className="card__title">备份状态</h2>
          {status && !status.available && !working ? (
            <p className="backup-page__status" role="status">
              备份服务暂时不可用。现在无法创建、导入或调整备份计划。
              <Link to="/settings/about">检查更新服务 →</Link>
            </p>
          ) : null}
          {status?.available && !working && <p className="backup-page__status">{status.archives.length ? '最近打包于 ' + archiveTime([...status.archives].sort((a,b) => Date.parse(b.created_at)-Date.parse(a.created_at))[0]!) : '备份服务可用。'}</p>}
          {status?.available && <div className="backup-page__actions">
            <button
              type="button"
              className="button button--primary"
              disabled={disabled}
              onClick={() => {
                void run(() => queue());
              }}
            >
              创建完整备份
            </button>
            <button
              type="button"
              className="button"
              disabled={disabled}
              onClick={() => fileInput.current?.click()}
            >
              导入备份
            </button>
            <input
              ref={fileInput}
              hidden
              type="file"
              accept=".ling-backup"
              aria-label="选择备份文件"
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = '';
                if (file) {
                  void run(async () => {
                    setSelected(await api.importBackup(file));
                  });
                }
              }}
            />
          </div>}
          {active ? (
            <p className="backup-page__status" role="status">
              {phaseNames[active.phase] ?? '正在维护'} · 任务 {active.id.slice(0, 8)} · {localTime(active.updated_at)}
            </p>
          ) : last ? (
            <p className="backup-page__status" role="status">
              {last.action === 'create' ? '备份' : '恢复'} · {jobLabels[last.status]}
              {last.error ? <> · {last.error}</> : null}
            </p>
          ) : null}
          {networkError ? (
            <p className="backup-page__status" role="status">
              {working ? '等待 Ling 重新连接' : networkError}
            </p>
          ) : null}
          {actionError ? (
            <p className="field__error" role="alert">
              {actionError}
            </p>
          ) : null}
        </section>

        <section className="card backup-page__schedule" aria-label="每日备份">
          <h2 className="card__title">每日备份</h2>
          {status?.available && <div className="backup-page__schedule-controls">
            <label className="backup-page__schedule-toggle">
              <input
                type="checkbox"
                role="switch"
                checked={schedule.enabled}
                disabled={Boolean(scheduleBlock)}
                onChange={(event) => {
                  if (!status) return;
                  void saveSchedule({ enabled: event.target.checked, hour_utc: schedule.hour_utc });
                }}
              />
              每天自动备份
            </label>
            <label className="backup-page__schedule-hour">
              时间
              <select
                value={schedule.hour_utc}
                disabled={Boolean(scheduleBlock)}
                onChange={(event) => {
                  if (!status) return;
                  void saveSchedule({ enabled: schedule.enabled, hour_utc: Number(event.target.value) });
                }}
              >
                {hourOptions().map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
          </div>}
          <p className="card__hint" role="status">
            {!status?.schedule ? '暂时无法确认备份计划。' : !status.available ? (schedule.enabled ? '原计划为' + describeSchedule(schedule) + '，请核对运行结果。' : '未启用自动备份。') :
             schedule.enabled ? '按 UTC 时间运行。更改后立即保存。' : '自动备份已关闭。可以先选时间，更改后立即保存。'}
          </p>
          {scheduleError ? (
            <p className="field__error" role="alert">
              {scheduleError}
            </p>
          ) : null}
          {scheduleNotice ? (
            <p className="field__ok" role="status">
              {scheduleNotice}
            </p>
          ) : null}
        </section>

        {selected ? (
          <section className="card backup-page__confirm" aria-label="确认恢复">
            <h2 className="card__title">恢复到 {selected.version}</h2>
            <p className="card__hint">
              {archiveType(selected)} · {archiveProof(selected)}
            </p>
            <p className="card__hint">
              {selected.data_cutoff_at
                ? <>数据截止于 <strong>{localTime(selected.data_cutoff_at)}</strong>。此后到停机前的新增消息和设置不在包内。</>
                : <>旧包没有精确的数据截止时间。{archiveTime(selected)} 是打包时间，部分更早的变更也可能不在包内。</>}
            </p>
            <p className="card__hint">
              {status?.protocol === 2
                ? '恢复时会短暂停机。切换前将核对原库的遗忘记录、授权和投递回执，原卷会保留。'
                : '恢复会替换当前数据并短暂停机。请先核对备份后的撤回、授权和投递记录。'}
            </p>
            <div className="backup-page__actions">
              <button
                className="button button--danger"
                type="button"
                disabled={disabled}
                onClick={() => {
                  void run(async () => {
                    await queue(selected);
                    setSelected(null);
                  });
                }}
              >
                确认恢复
              </button>
              <button className="button" type="button" onClick={() => setSelected(null)}>
                取消
              </button>
            </div>
          </section>
        ) : null}

        {(!!status?.archives.length || status?.available) && <section className="card" aria-label="备份归档">
          <h2 className="card__title">备份文件</h2>
          <ul className="backup-page__archives" aria-label="备份文件">
            {status?.archives.map((archive) => (
              <li key={archive.name} className="backup-page__archive">
                <div>
                  <strong>
                    {archive.version} · {archiveType(archive)}
                  </strong>
                  <small>{archive.data_cutoff_at ? '数据截止于 ' + localTime(archive.data_cutoff_at) : '数据截止时间未知'}</small>
                  <small>打包于 {archiveTime(archive)} · {(archive.bytes / (1024 * 1024)).toFixed(1)} MB</small>
                  <small>{archiveProof(archive)}</small>
                </div>
                <div className="backup-page__actions">
                  <a className="button button--small" href={backupDownloadPath(archive.name)} download>
                    下载
                  </a>
                  <button
                    type="button"
                    className="button button--small"
                    disabled={disabled}
                    onClick={() => setSelected(archive)}
                  >
                    恢复
                  </button>
                </div>
              </li>
            ))}
          </ul>
          {status?.available && status.archives.length === 0 ? <p className="card__hint">暂无备份文件</p> : null}
        </section>}
      </div>
    </section>
  );
}
