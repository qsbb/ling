import React, { useCallback, useEffect, useState } from 'react';
import { ApiError, api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { EmergencyStopStatusResponse } from '../types';
import { AlertIcon, RefreshIcon } from './Icons';
import '../settings.css';

export interface EmergencyStopBarProps {
  compact?: boolean;
}

function isAbortError(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError';
}

function formatActivatedAt(iso: string | null): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function EmergencyStopBar({ compact = false }: EmergencyStopBarProps): React.ReactElement {
  const [status, setStatus] = useState<EmergencyStopStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [forbidden, setForbidden] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const next = await api.emergencyStopStatus(signal);
      if (signal?.aborted) return;
      setForbidden(false);
      setStatus(next);
    } catch (err) {
      if (isAbortError(err) || signal?.aborted) return;
      if (err instanceof ApiError && err.status === 403) {
        setForbidden(true);
        setStatus(null);
        return;
      }
      setError(explainError(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  if (forbidden) {
    return <></>;
  }

  const globalActive = status?.global_active === true;
  const stateUnavailable = status?.state_unavailable === true;
  const windowCount = status?.windows ? Object.keys(status.windows).length : 0;
  const activatedLabel = formatActivatedAt(status?.global_activated_at ?? null);

  const handleToggle = async () => {
    if (busy || loading || stateUnavailable || !status) return;
    setBusy(true);
    setError(null);
    try {
      const next = globalActive
        ? await api.clearEmergencyStop('global')
        : await api.activateEmergencyStop('global');
      setStatus(next);
    } catch (err) {
      if (err instanceof ApiError && err.status === 403) {
        setForbidden(true);
        return;
      }
      setError(explainError(err));
    } finally {
      setBusy(false);
    }
  };

  const statusLabel = stateUnavailable
    ? '急停状态不可读'
    : loading
      ? '检测中…'
      : error && !status
        ? '无法读取急停状态'
        : globalActive
          ? '全局工具已急停'
          : compact ? '全局急停未触发' : '工具运行正常';

  const rootClassName = [
    'estop-bar',
    globalActive ? 'estop-bar--active' : '',
    compact ? 'estop-bar--compact' : '',
    stateUnavailable ? 'estop-bar--unavailable' : '',
  ]
    .filter(Boolean)
    .join(' ');

  const toggleLabel = busy
    ? globalActive
      ? '解除中…'
      : '触发中…'
    : globalActive
      ? '解除全局急停'
      : '触发全局工具急停';

  return (
    <section
      className={rootClassName}
      aria-label="全局工具急停"
      data-testid="emergency-stop-bar"
      data-state={stateUnavailable || !status ? 'unavailable' : globalActive ? 'active' : 'normal'}
    >
      <div className="estop-bar__row">
        <div className="estop-bar__main">
          <div className="estop-bar__head">
            <span className="estop-bar__dot" aria-hidden="true" />
            {!compact && <span className="estop-bar__title">工具急停</span>}
            <span
              className={`estop-bar__pill ${globalActive ? 'estop-bar__pill--active' : 'estop-bar__pill--ok'}`}
              role="status"
            >
              {statusLabel}
            </span>
            {!compact && windowCount > 0 ? (
              <span className="estop-bar__meta">{windowCount} 个窗口单独急停</span>
            ) : null}
          </div>

          {!compact ? (
            <p className="estop-bar__desc">
              {stateUnavailable
                ? '暂时读不到急停状态，已暂停对话工具和新的电脑操作。请检查数据目录后重试。'
                : globalActive
                  ? activatedLabel
                    ? `自 ${activatedLabel} 起已阻断新工具调用和电脑操作。已开始的输入请在本机核对。`
                    : '已阻断新工具调用和电脑操作。已开始的输入请在本机核对。'
                  : '全局急停会阻止新工具调用和电脑操作。只暂停一项电脑任务，请前往桌面页。'}
            </p>
          ) : null}
        </div>

        <div className="estop-bar__actions">
          {stateUnavailable || (error && !status) ? (
            <button
              type="button"
              className="button button--small estop-bar__retry"
              disabled={loading || busy}
              onClick={() => void load()}
            >
              <RefreshIcon /> 重试
            </button>
          ) : null}
          <button
            type="button"
            className={`button button--small estop-bar__btn ${
              globalActive ? 'estop-bar__btn--release' : 'estop-bar__btn--trigger'
            }`}
            disabled={loading || busy || stateUnavailable || !status}
            data-testid="emergency-stop-toggle"
            onClick={() => void handleToggle()}
          >
            {toggleLabel}
          </button>
        </div>
      </div>

      {stateUnavailable ? (
        <div className="estop-bar__warning" role="alert">
          <AlertIcon />
          <span>急停状态不可读（fail-closed）：当前禁止自动覆盖状态文件，请恢复状态文件后点击重试。</span>
        </div>
      ) : null}

      {error ? (
        <div className="estop-bar__warning" role="status">
          <AlertIcon />
          <span>{error.reason}</span>
        </div>
      ) : null}
    </section>
  );
}
