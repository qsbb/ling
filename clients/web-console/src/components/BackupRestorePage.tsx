import { useEffect, useRef, useState } from 'react';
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
};

function archiveTime(archive: BackupArchive): string {
  return new Date(archive.created_at).toLocaleString('zh-CN', { hour12: false });
}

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

  const working = Boolean(
    status?.jobs.some((job) => job.status === 'queued' || job.status === 'running'),
  );

  useEffect(() => {
    const controller = new AbortController();
    const loadInitial = async () => {
      try {
        const state = await api.backupStatus(controller.signal);
        if (!controller.signal.aborted) {
          setStatus(state);
          setNetworkError(null);
        }
      } catch (cause) {
        if (!controller.signal.aborted) setNetworkError(explainError(cause).reason);
      }
    };
    void loadInitial();
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!working) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const state = await api.backupStatus(controller.signal);
        if (!controller.signal.aborted) {
          setStatus(state);
          setNetworkError(null);
        }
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
  }, [working]);

  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    setActionError(null);
    try {
      await action();
      setStatus(await api.backupStatus());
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
  const disabled = busy || working || !status?.available;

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
          {status?.available && !working && <p className="backup-page__status">{status.archives.length ? '最近备份于 ' + archiveTime([...status.archives].sort((a,b) => Date.parse(b.created_at)-Date.parse(a.created_at))[0]!) : '备份服务可用。'}</p>}
          {status?.available && <div className="backup-page__actions">
            <button
              type="button"
              className="button button--primary"
              disabled={disabled}
              onClick={() => {
                void run(() => api.queueBackup('create'));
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
          {last ? (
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
                disabled={Boolean(scheduleBlock) || !schedule.enabled}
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
             schedule.enabled ? '按 UTC 时间运行。更改后立即保存。' : '自动备份已关闭。更改后立即保存。'}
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
              {archiveTime(selected)} 的数据会替换当前数据。恢复期间 Ling 会短暂停机。
            </p>
            <div className="backup-page__actions">
              <button
                className="button button--danger"
                type="button"
                disabled={disabled}
                onClick={() => {
                  void run(async () => {
                    await api.queueBackup('restore', selected.name);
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
                    {archive.version} · {archiveTime(archive)}
                  </strong>
                  <small>{(archive.bytes / (1024 * 1024)).toFixed(1)} MB</small>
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
