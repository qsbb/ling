/**
 * 关于与版本：模式探测入口（镜像模式 / 源码模式）与纯逻辑/组件桶出口。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { ImageUpdateV2, UpdateJob, UpdateStatus, UserInfo, VersionInfo } from '../types';
import {
  MAX_VERIFY_POLLS,
  POLL_INTERVAL_MS,
  SUBMIT_RECOVERY_ATTEMPTS,
  buildUpdateRequest,
  describeJob,
  describeRelease,
  describeStatusNote,
  describeUpdateReason,
  explainUpdateError,
  formatPublished,
  installBlocker,
  installTarget,
  isAbortError,
  isJobRunning,
  isSubmittedJob,
  isTerminalJob,
  jobBlocksNewUpdate,
  pollDelayMs,
  sameCommit,
  shortDigest,
  shortSha,
  terminalJobIdentity,
  withAbort,
  type CheckState,
  type Connection,
  type PendingSubmission,
  type PollMode,
  type ReleasePresentation,
  type ResubmitState,
  type StatusResult,
  type UpdateErrorInfo,
  type VersionResult,
} from '../about/source';
import { AlertIcon, ArrowLeftIcon, CheckIcon, RefreshIcon } from './Icons';
import { GitUpdatePage } from './about/GitUpdatePage';
import { ImageUpdatePage } from './about/ImageUpdatePage';
import { SourceJobCard } from './about/SourceJobCard';
import { SourceResubmitPanel } from './about/SourceResubmitPanel';
import { ReleaseHeader, ReleaseImpact, ReleaseRecord } from './about/ReleaseSurface';
import '../update-card.css';

export * from '../about/source';
export * from '../about/image';
export { ImageUpdatePanel, type ImageUpdatePanelProps } from './about/ImageUpdatePanel';
export { ImageUpdatePage, type ImageUpdatePageProps } from './about/ImageUpdatePage';

export interface AboutPageProps {
  onBack: () => void;
  user?: UserInfo;
}

function SourceAboutPage({ onBack, user }: AboutPageProps) {
  const [info, setInfo] = useState<VersionInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<ExplainedError | null>(null);
  const [status, setStatus] = useState<UpdateStatus | null>(null);
  const [updateError, setUpdateError] = useState<ExplainedError | null>(null);
  const [job, setJob] = useState<UpdateJob | null>(null);
  const [connection, setConnection] = useState<Connection>('ok');
  const [check, setCheck] = useState<CheckState>({ status: 'idle' });
  const [recheckRequired, setRecheckRequired] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [confirmTag, setConfirmTag] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<UpdateErrorInfo | null>(null);
  const [pendingSubmit, setPendingSubmit] = useState<PendingSubmission | null>(null);
  const [submitUnresolved, setSubmitUnresolved] = useState(false);
  const [pollPaused, setPollPaused] = useState(false);
  const [pollNonce, setPollNonce] = useState(0);
  const [resubmit, setResubmit] = useState<ResubmitState>({ status: 'idle' });
  const [resubmitTag, setResubmitTag] = useState('');
  const [resubmitRisk, setResubmitRisk] = useState(false);

  const aliveRef = useRef(true);
  const submittingRef = useRef(false);
  const checkingRef = useRef(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const confirmBoxRef = useRef<HTMLDivElement | null>(null);

  const infoRef = useRef<VersionInfo | null>(null);
  const jobRef = useRef<UpdateJob | null>(null);
  const statusRef = useRef<UpdateStatus | null>(null);
  const pendingRef = useRef<PendingSubmission | null>(null);

  const versionSeqRef = useRef(0);
  const statusSeqRef = useRef(0);
  const reloadSeqRef = useRef(0);
  const checkSeqRef = useRef(0);
  const terminalEventRef = useRef(0);
  const previousTerminalRef = useRef<string | null>(null);
  const reloadControllerRef = useRef<AbortController | null>(null);
  const checkControllerRef = useRef<AbortController | null>(null);
  const resubmitControllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      reloadControllerRef.current?.abort();
      checkControllerRef.current?.abort();
      resubmitControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    infoRef.current = info;
  }, [info]);
  useEffect(() => {
    jobRef.current = job;
  }, [job]);
  useEffect(() => {
    statusRef.current = status;
  }, [status]);
  useEffect(() => {
    pendingRef.current = pendingSubmit;
  }, [pendingSubmit]);

  const setPending = useCallback((next: PendingSubmission | null) => {
    pendingRef.current = next;
    setPendingSubmit(next);
  }, []);

  const fetchVersion = useCallback(async (signal?: AbortSignal): Promise<VersionResult> => {
    const seq = versionSeqRef.current + 1;
    versionSeqRef.current = seq;
    try {
      const next = await withAbort(api.version(), signal);
      if (!aliveRef.current || signal?.aborted) return 'aborted';
      if (seq !== versionSeqRef.current) return 'stale';
      infoRef.current = next;
      setInfo(next);
      setLoadError(null);
      return 'ok';
    } catch (error) {
      if (!aliveRef.current || signal?.aborted || isAbortError(error)) return 'aborted';
      if (seq !== versionSeqRef.current) return 'stale';
      const explained = explainError(error);
      if (explained.code === 'network_error' || explained.retriable) {
        setConnection('waiting');
        return 'waiting';
      }
      setLoadError(explained);
      return 'error';
    }
  }, []);

  const applyStatus = useCallback((next: UpdateStatus) => {
    statusRef.current = next;
    setStatus(next);
    const nextJob = next.current_job ?? null;
    jobRef.current = nextJob;
    setJob(nextJob);
    setUpdateError(null);
  }, []);

  const fetchStatus = useCallback(
    async (signal?: AbortSignal): Promise<StatusResult> => {
      const seq = statusSeqRef.current + 1;
      statusSeqRef.current = seq;
      try {
        const next = await api.updateStatus(signal);
        if (!aliveRef.current || signal?.aborted) return { kind: 'aborted' };
        if (seq !== statusSeqRef.current) return { kind: 'stale' };
        applyStatus(next);
        return { kind: 'ok', status: next };
      } catch (error) {
        if (!aliveRef.current || signal?.aborted || isAbortError(error)) {
          return { kind: 'aborted' };
        }
        if (seq !== statusSeqRef.current) return { kind: 'stale' };
        if (error instanceof ApiError && error.status === 404) {
          setUpdateError({
            reason: '服务端还没有更新接口',
            hint: '当前版本信息仍可查看；部署带更新通道的服务端后再回来。',
            retriable: false,
            code: 'not_found',
            detail: null,
            traceId: null,
          });
          return { kind: 'fatal' };
        }
        const explained = explainError(error);
        if (explained.code === 'network_error' || explained.retriable) {
          return { kind: 'waiting' };
        }
        setUpdateError(explained);
        return { kind: 'fatal' };
      }
    },
    [applyStatus],
  );

  const reloadAll = useCallback(async () => {
    const seq = reloadSeqRef.current + 1;
    reloadSeqRef.current = seq;
    const controller = new AbortController();
    reloadControllerRef.current?.abort();
    reloadControllerRef.current = controller;
    setLoading(true);
    const [versionResult, statusResult] = await Promise.all([
      fetchVersion(controller.signal),
      fetchStatus(controller.signal),
    ]);
    if (!aliveRef.current || seq !== reloadSeqRef.current) return;
    if (versionResult === 'waiting' || statusResult.kind === 'waiting') {
      setConnection('waiting');
    } else if (versionResult === 'ok' && statusResult.kind === 'ok') {
      setConnection('ok');
    }
    setLoading(false);
  }, [fetchStatus, fetchVersion]);

  useEffect(() => {
    void reloadAll();
  }, [reloadAll]);

  const attachPending = useCallback(
    (next: UpdateStatus): boolean => {
      const pending = pendingRef.current;
      if (!pending) return false;
      const candidate = next.current_job;
      const matched = isSubmittedJob(candidate, pending.baselineRequestId, {
        tag: pending.targetTag,
        commit: pending.targetCommit,
      });
      if (!matched) return false;
      setPending(null);
      setSubmitUnresolved(false);
      setPollPaused(false);
      setSubmitError(null);
      setResubmit({ status: 'idle' });
      setResubmitTag('');
      setResubmitRisk(false);
      return true;
    },
    [setPending],
  );

  const resolvePending = useCallback(
    (next: UpdateStatus) => {
      const pending = pendingRef.current;
      if (!pending) return;
      if (attachPending(next)) return;
      const attempts = pending.attempts + 1;
      const updated: PendingSubmission = { ...pending, attempts };
      setPending(updated);
      if (attempts >= SUBMIT_RECOVERY_ATTEMPTS) {
        setSubmitUnresolved(true);
        setRecheckRequired(true);
      }
    },
    [attachPending, setPending],
  );

  const runningJob = job && isJobRunning(job) ? job : null;
  const pendingActive = pendingSubmit && !submitUnresolved ? pendingSubmit : null;
  const pollMode: PollMode | null = pollPaused
    ? null
    : runningJob
      ? 'job'
      : pendingActive || connection === 'waiting'
        ? 'recover'
        : null;
  const pollKey =
    pollMode === null
      ? null
      : pollMode === 'job'
        ? `job:${runningJob?.request_id ?? ''}:${pollNonce}`
        : `recover:${pendingActive ? pendingActive.startedAt : 'waiting'}:${pollNonce}`;

  useEffect(() => {
    if (!pollKey || !pollMode) return;
    let cancelled = false;
    let failures = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    const tick = async () => {
      const versionPromise: Promise<VersionResult | 'skipped'> =
        pollMode === 'recover'
          ? fetchVersion(controller.signal)
          : Promise.resolve<VersionResult | 'skipped'>('skipped');
      const [statusResult, versionResult] = await Promise.all([
        fetchStatus(controller.signal),
        versionPromise,
      ]);
      if (cancelled || !aliveRef.current) return;
      if (statusResult.kind === 'ok') {
        if (versionResult === 'waiting') {
          failures += 1;
          setConnection('waiting');
        } else if (versionResult === 'ok') {
          setConnection('ok');
        }
        resolvePending(statusResult.status);
      } else if (statusResult.kind === 'waiting') {
        failures += 1;
        setConnection('waiting');
      } else if (statusResult.kind === 'fatal') {
        if (pendingRef.current) {
          setSubmitUnresolved(true);
          setRecheckRequired(true);
        }
        return;
      } else if (statusResult.kind === 'aborted') {
        return;
      }
      if (cancelled) return;
      timer = setTimeout(tick, pollDelayMs(failures, pollMode));
    };
    timer = setTimeout(tick, pollMode === 'job' ? POLL_INTERVAL_MS : 0);
    return () => {
      cancelled = true;
      controller.abort();
      if (timer) clearTimeout(timer);
    };
  }, [pollKey, pollMode, fetchStatus, fetchVersion, resolvePending]);

  const currentCommit = info?.commit ?? null;
  useEffect(() => {
    if (!job || job.state !== 'succeeded') return;
    if (sameCommit(currentCommit, job.target_commit)) return;
    let cancelled = false;
    let attempts = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      attempts += 1;
      const result = await fetchVersion();
      if (cancelled) return;
      if (result === 'ok') setConnection('ok');
      else if (result === 'waiting') setConnection('waiting');
      if (!cancelled && attempts < MAX_VERIFY_POLLS) {
        timer = setTimeout(tick, POLL_INTERVAL_MS);
      }
    };
    timer = setTimeout(tick, POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [job, currentCommit, fetchVersion]);

  const terminalKey = terminalJobIdentity(job);
  useEffect(() => {
    if (!terminalKey) return;
    if (terminalKey === previousTerminalRef.current) return;
    previousTerminalRef.current = terminalKey;
    terminalEventRef.current += 1;
    versionSeqRef.current += 1;
    statusSeqRef.current += 1;
    setRecheckRequired(true);
    setCheck((previous) => (previous.status === 'done' ? { ...previous, stale: true } : previous));
    void fetchVersion();
  }, [terminalKey, fetchVersion]);

  useEffect(() => {
    if (!confirming) return;
    inputRef.current?.focus();
    confirmBoxRef.current?.scrollIntoView({ block: 'nearest' });
  }, [confirming]);

  const runCheck = async () => {
    if (checkingRef.current) return;
    checkingRef.current = true;
    const controller = new AbortController();
    checkControllerRef.current?.abort();
    checkControllerRef.current = controller;
    const checkSeq = checkSeqRef.current + 1;
    checkSeqRef.current = checkSeq;
    const terminalAtStart = terminalEventRef.current;
    const hadPending = pendingRef.current !== null;
    const wasUnresolved = submitUnresolved;
    setCheck({ status: 'checking' });
    setConfirming(false);
    setConfirmTag('');
    setSubmitError(null);
    if (!hadPending) {
      setResubmit({ status: 'idle' });
      setResubmitTag('');
      setResubmitRisk(false);
    }
    try {
      const statusPromise: Promise<StatusResult | null> = hadPending
        ? fetchStatus(controller.signal)
        : Promise.resolve<StatusResult | null>(null);
      const releasePromise = withAbort(api.checkRelease(), controller.signal).then(
        (result) => ({ kind: 'ok' as const, result }),
        (error: unknown) => ({ kind: 'error' as const, error }),
      );
      const [versionResult, statusResult, releaseOutcome] = await Promise.all([
        fetchVersion(controller.signal),
        statusPromise,
        releasePromise,
      ]);
      if (!aliveRef.current || checkSeq !== checkSeqRef.current || controller.signal.aborted) return;

      let attached = false;
      if (statusResult?.kind === 'ok') {
        attached = attachPending(statusResult.status);
      }
      if (statusResult?.kind === 'waiting') setConnection('waiting');

      if (releaseOutcome.kind === 'error') {
        if (controller.signal.aborted || isAbortError(releaseOutcome.error)) return;
        setCheck({ status: 'error', error: explainError(releaseOutcome.error) });
        if (wasUnresolved && !attached) {
          setSubmitUnresolved(true);
          setRecheckRequired(true);
        }
        return;
      }

      const stillPending = hadPending && pendingRef.current !== null;
      const stale =
        terminalEventRef.current !== terminalAtStart ||
        versionResult !== 'ok' ||
        stillPending;
      setCheck({ status: 'done', result: releaseOutcome.result, stale });
      if (stillPending) {
        if (wasUnresolved) setSubmitUnresolved(true);
        setRecheckRequired(true);
      } else if (!stale) {
        setRecheckRequired(false);
      }
      if (versionResult === 'waiting') setConnection('waiting');
      else if (versionResult === 'ok') setConnection((prev) => (prev === 'waiting' ? prev : 'ok'));
    } catch (error) {
      if (!aliveRef.current || checkSeq !== checkSeqRef.current || isAbortError(error)) return;
      setCheck({ status: 'error', error: explainError(error) });
      if (wasUnresolved) {
        setSubmitUnresolved(true);
        setRecheckRequired(true);
      }
    } finally {
      if (checkSeq === checkSeqRef.current) checkingRef.current = false;
    }
  };

  const target = check.status === 'done' ? installTarget(check.result) : null;
  const blocker = installBlocker({
    target,
    version: info,
    status,
    job,
    recheckRequired,
    connection,
  });
  const jobView = job ? describeJob(job, currentCommit, connection) : null;
  const staleReleasePresentation: ReleasePresentation = {
    tone: 'warn',
    title: 'Release 结果已过期',
    detail:
      '更新任务已经结束，目标与当前版本可能都已变化；请重新检查最新 Release 与当前运行版本后再决定是否安装。',
  };
  const presentation =
    check.status === 'done'
      ? check.stale
        ? staleReleasePresentation
        : describeRelease(check.result)
      : null;
  const published = check.status === 'done' ? formatPublished(check.result.published_at) : null;
  const tagMatches = target ? confirmTag.trim() === target.tag : false;
  const resubmitTagMatches =
    resubmit.status === 'confirm' ? resubmitTag.trim() === resubmit.target.tag : false;
  const installVisible =
    user?.role === 'owner' && !pendingSubmit &&
    (!job || job.state === 'succeeded' || job.state === 'failed' || job.state === 'needs_manual');
  const statusNote = describeStatusNote(status, job);

  const openConfirm = () => {
    if (user?.role !== 'owner') return;
    if (!target || blocker || submittingRef.current) return;
    setConfirmTag('');
    setSubmitError(null);
    setConfirming(true);
  };

  const cancelConfirm = () => {
    if (submittingRef.current) return;
    setConfirming(false);
    setConfirmTag('');
  };

  const submitUpdate = async () => {
    if (submittingRef.current) return;
    const result = check.status === 'done' ? check.result : null;
    const request = buildUpdateRequest(result, info, confirmTag);
    if (!target || !request || !tagMatches || blocker) return;
    submittingRef.current = true;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const created = await api.requestUpdate(request);
      if (!aliveRef.current) return;
      const nextStatus = statusRef.current
        ? { ...statusRef.current, current_job: created }
        : statusRef.current;
      jobRef.current = created;
      statusRef.current = nextStatus;
      setJob(created);
      setStatus(nextStatus);
      setConfirming(false);
      setConfirmTag('');
    } catch (error) {
      if (!aliveRef.current) return;
      const explained = explainUpdateError(error);
      setSubmitError(explained.connectionLost ? null : explained);
      if (explained.connectionLost) {
        const baseline =
          jobRef.current?.request_id ?? statusRef.current?.current_job?.request_id ?? null;
        setConfirming(false);
        setConfirmTag('');
        setPending({
          startedAt: new Date().toISOString(),
          baselineRequestId: baseline,
          attempts: 0,
          targetTag: target.tag,
          targetCommit: target.commit,
        });
        setSubmitUnresolved(false);
        setPollPaused(false);
        setConnection('waiting');
      } else if (explained.needsRecheck) {
        setRecheckRequired(true);
        setConfirming(false);
        setConfirmTag('');
      }
    } finally {
      submittingRef.current = false;
      if (aliveRef.current) setSubmitting(false);
    }
  };

  const startResubmit = async () => {
    if (!submitUnresolved || !pendingRef.current) return;
    if (resubmit.status === 'checking') return;
    const controller = new AbortController();
    resubmitControllerRef.current?.abort();
    resubmitControllerRef.current = controller;
    setResubmit({ status: 'checking' });
    setResubmitTag('');
    setResubmitRisk(false);
    try {
      const releasePromise = withAbort(api.checkRelease(), controller.signal).then(
        (result) => ({ kind: 'ok' as const, result }),
        (error: unknown) => ({ kind: 'error' as const, error }),
      );
      const [versionResult, statusResult, releaseOutcome] = await Promise.all([
        fetchVersion(controller.signal),
        fetchStatus(controller.signal),
        releasePromise,
      ]);
      if (!aliveRef.current || controller.signal.aborted) return;
      if (releaseOutcome.kind === 'error') {
        if (isAbortError(releaseOutcome.error)) return;
        setResubmit({
          status: 'error',
          message: `无法刷新 Release（${explainError(releaseOutcome.error).reason}）；继续保留“结果未知”，不会重发。`,
        });
        return;
      }
      if (statusResult.kind !== 'ok') {
        setResubmit({
          status: 'error',
          message: '无法确认更新状态；继续保留“结果未知”，不会重发。',
        });
        return;
      }
      if (versionResult !== 'ok') {
        setResubmit({
          status: 'error',
          message: '无法刷新当前版本；继续保留“结果未知”，不会重发。',
        });
        return;
      }
      setConnection('ok');
      const pendingNow = pendingRef.current;
      if (!pendingNow) {
        setResubmit({ status: 'idle' });
        return;
      }
      const current = statusResult.status;
      const candidate = current.current_job;
      if (
        candidate &&
        isSubmittedJob(candidate, pendingNow.baselineRequestId, {
          tag: pendingNow.targetTag,
          commit: pendingNow.targetCommit,
        })
      ) {
        attachPending(current);
        setCheck({ status: 'done', result: releaseOutcome.result, stale: false });
        setResubmit({ status: 'idle' });
        return;
      }
      if (candidate && isSubmittedJob(candidate, pendingNow.baselineRequestId)) {
        setResubmit({
          status: 'blocked',
          message: `服务端出现了一个目标不同的更新任务（${candidate.target_tag}）；本页不会把它当成本次提交，也不会重新提交。请等待该任务结束或到宿主机核实。`,
        });
        setRecheckRequired(true);
        return;
      }
      if (jobBlocksNewUpdate(current.current_job)) {
        setResubmit({
          status: 'blocked',
          message: `服务端报告有更新任务正在进行（${current.current_job?.target_tag ?? '未知目标'}）；本页不会重新提交，请等待或到宿主机核实。`,
        });
        setRecheckRequired(true);
        return;
      }
      if (!current.enabled) {
        setResubmit({
          status: 'blocked',
          message: `更新通道当前不可用（${describeUpdateReason(current.reason ?? 'disabled')}），不能重新提交。`,
        });
        return;
      }
      if (current.reason && current.reason !== 'update_in_progress') {
        setResubmit({
          status: 'blocked',
          message: `更新门禁未放行（${describeUpdateReason(current.reason)}），不能重新提交。`,
        });
        return;
      }
      if (!current.executor?.online) {
        setResubmit({
          status: 'blocked',
          message: `更新执行器不在线（${describeUpdateReason('executor_offline')}），不能重新提交。`,
        });
        return;
      }
      const freshTarget = installTarget(releaseOutcome.result);
      const freshVersion = infoRef.current;
      if (!freshTarget) {
        setResubmit({
          status: 'blocked',
          message: 'Release 里没有完整可安装目标，不能重新提交。',
        });
        return;
      }
      if (!freshVersion?.current || !freshVersion.commit) {
        setResubmit({
          status: 'blocked',
          message: '当前版本缺少版本号或构建提交，不能重新提交。',
        });
        return;
      }
      setCheck({ status: 'done', result: releaseOutcome.result, stale: false });
      setResubmit({
        status: 'confirm',
        release: releaseOutcome.result,
        target: freshTarget,
        version: freshVersion,
      });
    } catch (error) {
      if (!aliveRef.current || isAbortError(error)) return;
      setResubmit({
        status: 'error',
        message: `刷新失败（${explainError(error).reason}）；继续保留“结果未知”，不会重发。`,
      });
    }
  };

  const cancelResubmit = () => {
    if (submittingRef.current) return;
    setResubmit({ status: 'idle' });
    setResubmitTag('');
    setResubmitRisk(false);
  };

  const submitResubmit = async () => {
    if (submittingRef.current || resubmit.status !== 'confirm') return;
    if (!resubmitRisk || !resubmitTagMatches || !pendingRef.current) return;
    const request = buildUpdateRequest(resubmit.release, resubmit.version, resubmitTag);
    if (!request) return;
    submittingRef.current = true;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const created = await api.requestUpdate(request);
      if (!aliveRef.current) return;
      const nextStatus = statusRef.current
        ? { ...statusRef.current, current_job: created }
        : statusRef.current;
      jobRef.current = created;
      statusRef.current = nextStatus;
      setJob(created);
      setStatus(nextStatus);
      setPending(null);
      setSubmitUnresolved(false);
      setPollPaused(false);
      setSubmitError(null);
      setResubmit({ status: 'idle' });
      setResubmitTag('');
      setResubmitRisk(false);
      setConfirming(false);
      setConfirmTag('');
    } catch (error) {
      if (!aliveRef.current) return;
      const explained = explainUpdateError(error);
      if (explained.connectionLost) {
        const baseline =
          pendingRef.current?.baselineRequestId ??
          jobRef.current?.request_id ??
          statusRef.current?.current_job?.request_id ??
          null;
        setPending({
          startedAt: new Date().toISOString(),
          baselineRequestId: baseline,
          attempts: 0,
          targetTag: resubmit.target.tag,
          targetCommit: resubmit.target.commit,
        });
        setSubmitUnresolved(false);
        setPollPaused(false);
        setConnection('waiting');
        setResubmit({ status: 'idle' });
        setResubmitTag('');
        setResubmitRisk(false);
      } else {
        setSubmitUnresolved(true);
        setRecheckRequired(true);
        setResubmit({
          status: 'error',
          message: `${explained.reason}${explained.hint ? `：${explained.hint}` : ''}。页面仍保留“结果未知”，不会自动重发。`,
        });
      }
    } finally {
      submittingRef.current = false;
      if (aliveRef.current) setSubmitting(false);
    }
  };

  const togglePolling = () => {
    setPollPaused((prev) => !prev);
    if (pollPaused) setPollNonce((value) => value + 1);
  };

  const retryNow = () => {
    setPollPaused(false);
    if (pendingSubmit) {
      setPending({ ...pendingSubmit, attempts: 0 });
      setSubmitUnresolved(false);
      setSubmitError(null);
      setRecheckRequired(false);
      setResubmit({ status: 'idle' });
      setResubmitTag('');
      setResubmitRisk(false);
    }
    setPollNonce((value) => value + 1);
  };

  const checkDone = check.status === 'done';

  return (
    <section className="page release-page release-source">
      <ReleaseHeader onBack={onBack} source version={info?.current} commit={info?.commit} />

      <section className="panel release-source-facts">
        <div className="panel__head">
          <h2>运行详情</h2>
          <button
            type="button"
            className="button button--small"
            onClick={() => void reloadAll()}
            disabled={loading}
          >
            <RefreshIcon /> 刷新
          </button>
        </div>

        {loading ? <p className="panel__note">读取版本信息…</p> : null}

        {loadError ? (
          <div className="banner banner--error">
            <AlertIcon />
            <div>
              <strong>{loadError.reason}</strong>
              {loadError.hint ? <div className="banner__detail">{loadError.hint}</div> : null}
            </div>
          </div>
        ) : null}

        {info ? (
          <details><summary>构建提交与前端清单</summary>
          <dl className="about-facts" data-testid="about-version-facts">
            <dt>版本</dt>
            <dd>
              <code>{info.current}</code>
            </dd>
            <dt>构建提交</dt>
            <dd>
              {info.commit ? (
                <code title={info.commit}>{shortDigest(info.commit)}</code>
              ) : (
                <span className="about-facts__muted">未注入（LING_COMMIT 未设置）</span>
              )}
            </dd>
            <dt>前端清单</dt>
            <dd>
              {info.web_manifest_sha256 ? (
                <code title={info.web_manifest_sha256}>
                  {shortDigest(info.web_manifest_sha256)}
                </code>
              ) : (
                <span className="about-facts__muted">未找到发布清单</span>
              )}
            </dd>
          </dl>
          </details>
        ) : null}
      </section>

      <section className="panel release-source-check">
        <div className="panel__head">
          <h2>源码版本</h2>
        </div>
        <div className="panel__actions">
          <button
            type="button"
            className="button"
            data-testid="check-release"
            onClick={() => void runCheck()}
            disabled={check.status === 'checking'}
          >
            {check.status === 'checking' ? (
              <>检查中…</>
            ) : (
              <>
                <RefreshIcon /> 检查最新 Release
              </>
            )}
          </button>
        </div>

        {presentation && check.status === 'done' ? (
          <div
            className={`banner ${
              presentation.tone === 'ok'
                ? 'banner--ok'
                : presentation.tone === 'info'
                  ? 'banner--info'
                  : 'banner--warn'
            }`}
            data-testid="release-result"
          >
            {presentation.tone === 'ok' ? <CheckIcon /> : <AlertIcon />}
            <div>
              <strong>{presentation.title}</strong>
              <div className="banner__detail">{presentation.detail}</div>
              {published ? (
                <div className="banner__detail">发布时间：{published}</div>
              ) : null}
              {check.result.html_url ? (
                <a
                  className="about-release__link"
                  href={check.result.html_url}
                  target="_blank"
                  rel="noreferrer"
                >
                  在 GitHub 查看 Release
                </a>
              ) : null}
            </div>
          </div>
        ) : null}

        {check.status === 'error' ? (
          <div className="banner banner--error" data-testid="release-error">
            <AlertIcon />
            <div>
              <strong>{check.error.reason}</strong>
              {check.error.hint ? <div className="banner__detail">{check.error.hint}</div> : null}
            </div>
          </div>
        ) : null}
        {user?.role === 'owner' && <ReleaseImpact online={status?.executor?.online} />}
      </section>

      <section className="panel">
        <div className="panel__head">
          <h2>安装更新</h2>
          {runningJob ? <span className="panel__count">每 3 秒刷新</span> : null}
          {pollPaused && pollMode === null && (pendingSubmit || connection === 'waiting') ? (
            <span className="panel__count">自动刷新已暂停</span>
          ) : null}
        </div>

        {status ? (
          <dl className="about-facts about-facts--tight">
            <dt>更新通道</dt>
            <dd>
              {status.enabled
                ? '已启用'
                : status.reason && status.reason !== 'disabled'
                  ? `未启用：${describeUpdateReason(status.reason)}`
                  : '未启用'}
            </dd>
            <dt>执行器</dt>
            <dd>
              {status.executor?.online
                ? '在线'
                : `离线${
                    status.executor?.last_seen_at
                      ? `（最近心跳 ${formatPublished(status.executor.last_seen_at)}）`
                      : ''
                  }`}
            </dd>
            {statusNote ? (
              <>
                <dt>当前状态</dt>
                <dd data-testid="update-status-reason">{statusNote}</dd>
              </>
            ) : null}
          </dl>
        ) : null}

        {!status && loading ? <p className="panel__note">读取更新状态…</p> : null}

        {pendingSubmit ? (
          <div className="banner banner--warn" data-testid="update-pending">
            <AlertIcon />
            <div>
              <strong>
                {submitUnresolved
                  ? '没能确认这次提交是否已送达'
                  : pollPaused
                    ? '已暂停自动查询（提交结果仍未知）'
                    : '提交后没有收到响应，正在确认'}
              </strong>
              <div className="banner__detail">
                {submitUnresolved
                  ? '状态里仍然没有出现可确认的新任务。请求可能没有送达，也可能已送达但状态副本仍旧；页面不会自动重发。重新检查会同时读取更新状态、当前版本与 Release，不会解除这份风险提示。'
                  : pollPaused
                    ? '请求可能已经送达，也可能没有。恢复自动查询后会接上同一份状态，不会重复提交。'
                    : `请求可能已经送达。页面每 ${Math.round(
                        pollDelayMs(0, 'recover') / 1000,
                      )} 秒左右查询一次更新状态，恢复后自动接上，不会重复提交。`}
              </div>
              <div className="panel__actions">
                <button
                  type="button"
                  className="button button--small"
                  data-testid="update-pending-retry"
                  onClick={retryNow}
                >
                  <RefreshIcon /> 立即查询状态
                </button>
                <button
                  type="button"
                  className="button button--small"
                  data-testid="update-pending-pause"
                  onClick={togglePolling}
                  disabled={submitUnresolved}
                >
                  {pollPaused ? '继续自动查询' : '停止自动查询'}
                </button>
                {submitUnresolved ? (
                  <button
                    type="button"
                    className="button button--small"
                    data-testid="update-recheck"
                    onClick={() => void runCheck()}
                    disabled={check.status === 'checking'}
                  >
                    <RefreshIcon /> 重新检查状态、版本与 Release
                  </button>
                ) : null}
              </div>
            </div>
          </div>
        ) : connection === 'waiting' && !runningJob ? (
          <div className="banner banner--warn" data-testid="update-connection">
            <AlertIcon />
            <div>
              <strong>
                {pollPaused ? '已暂停自动重试' : '与服务端的连接已断开，正在自动重试'}
              </strong>
              <div className="banner__detail">
                这不等于更新完成或失败；恢复后会继续查询当前任务，不会重复提交。
              </div>
              <div className="panel__actions">
                <button
                  type="button"
                  className="button button--small"
                  data-testid="update-connection-retry"
                  onClick={retryNow}
                >
                  <RefreshIcon /> 立即重试
                </button>
                <button
                  type="button"
                  className="button button--small"
                  data-testid="update-connection-pause"
                  onClick={togglePolling}
                >
                  {pollPaused ? '继续自动重试' : '停止自动重试'}
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {pendingSubmit && submitUnresolved ? (
          <SourceResubmitPanel
            resubmit={resubmit}
            resubmitTag={resubmitTag}
            resubmitRisk={resubmitRisk}
            resubmitTagMatches={resubmitTagMatches}
            checking={check.status === 'checking'}
            submitting={submitting}
            onStartResubmit={() => void startResubmit()}
            onCancelResubmit={cancelResubmit}
            onSubmitResubmit={() => void submitResubmit()}
            onResubmitTagChange={setResubmitTag}
            onResubmitRiskChange={setResubmitRisk}
          />
        ) : null}

        {updateError ? (
          <div className="banner banner--warn" data-testid="update-status-error">
            <AlertIcon />
            <div>
              <strong>{updateError.reason}</strong>
              {updateError.hint ? <div className="banner__detail">{updateError.hint}</div> : null}
            </div>
          </div>
        ) : null}

        {submitError && !pendingSubmit ? (
          <div className="banner banner--error" data-testid="update-submit-error">
            <AlertIcon />
            <div>
              <strong>{submitError.reason}</strong>
              {submitError.hint ? <div className="banner__detail">{submitError.hint}</div> : null}
              {submitError.needsRecheck ? (
                <div className="panel__actions">
                  <button
                    type="button"
                    className="button button--small"
                    onClick={() => void runCheck()}
                    disabled={check.status === 'checking'}
                    data-testid="update-recheck"
                  >
                    <RefreshIcon /> 重新检查 Release 与当前版本
                  </button>
                </div>
              ) : null}
            </div>
          </div>
        ) : null}

        {job && !pendingSubmit && jobView ? (
          <SourceJobCard
            job={job}
            jobView={jobView}
            onRetryVerify={() => void fetchVersion()}
          />
        ) : null}

        {job && !pendingSubmit && isTerminalJob(job) ? (
          <p className="panel__note" data-testid="update-history">
            {job.state === 'needs_manual'
              ? '这次任务需要先在宿主机处理并 adopt-current；处理完更新状态才会刷新，本页不能忽略或取消。'
              : '这是最近一次更新的结果，不会阻止下一次安装；重新检查 Release 与当前版本后可以再次确认。'}
          </p>
        ) : null}

        {installVisible ? (
          <>
            {!checkDone ? (
              <p className="panel__note" data-testid="update-need-check">
                先检查最新 Release，拿到可安装的目标后才能确认。
              </p>
            ) : null}

            {checkDone && !target ? (
              <p className="panel__note" data-testid="update-target-none">
                {check.result.status === 'no_release'
                  ? '当前没有 Release，没有可安装的目标。'
                  : check.result.status === 'unavailable'
                    ? '暂时无法确认目标版本，不能安装。'
                    : check.result.update_eligible === false
                      ? `Release 不可安装：${describeUpdateReason(check.result.update_reason)}`
                      : check.result.is_newer === false
                        ? '当前版本已经是发布版本，不需要安装。'
                        : 'Release 缺少目标提交或发布编号，不能安装。'}
              </p>
            ) : null}

            {target && !confirming ? (
              <div className="panel__actions">
                <button
                  type="button"
                  className="button"
                  data-testid="update-install"
                  onClick={openConfirm}
                  disabled={blocker !== null || submitting}
                >
                  查看安装计划 · {target.tag}
                </button>
                {blocker ? (
                  <span className="panel__hint" data-testid="update-blocked">
                    {blocker}
                  </span>
                ) : null}
                {recheckRequired ? (
                  <button
                    type="button"
                    className="button button--small"
                    data-testid="update-recheck-inline"
                    onClick={() => void runCheck()}
                    disabled={check.status === 'checking'}
                  >
                    <RefreshIcon /> 重新检查
                  </button>
                ) : null}
              </div>
            ) : null}

            {target && confirming ? (
              <div className="update-confirm" data-testid="update-confirm" ref={confirmBoxRef}>
                <p className="update-confirm__lead">安装计划 · {target.tag}</p>
                <dl className="about-facts">
                  <dt>当前</dt>
                  <dd>
                    <code>{info?.current ?? '未知'}</code>{' '}
                    <span className="about-facts__muted">{shortSha(info?.commit ?? null)}</span>
                  </dd>
                  <dt>目标</dt>
                  <dd>
                    <code>{target.tag}</code>{' '}
                    <span className="about-facts__muted">{shortSha(target.commit)}</span>
                  </dd>
                </dl>
                <ul className="update-risk">
                  <li>更新前将创建备份。拉取并构建新版本后，服务短暂停机，正在生成的回复会中断。</li>
                  <li>如果包含数据库迁移，迁移之后失败需要人工处理；系统不会自动回滚。</li>
                  <li>数据库不会被自动恢复或回滚到安装前的状态。</li>
                </ul>
                <label className="field">
                  <span className="field__label">
                    输入完整标签 <code>{target.tag}</code> 以确认
                  </span>
                  <input
                    ref={inputRef}
                    className="field__input field__mono"
                    type="text"
                    value={confirmTag}
                    autoComplete="off"
                    spellCheck={false}
                    placeholder={target.tag}
                    data-testid="update-confirm-input"
                    aria-label={`输入完整标签 ${target.tag} 以确认`}
                    onChange={(event) => setConfirmTag(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter') {
                        event.preventDefault();
                        void submitUpdate();
                      } else if (event.key === 'Escape') {
                        event.preventDefault();
                        cancelConfirm();
                      }
                    }}
                    disabled={submitting}
                  />
                </label>
                {!tagMatches && confirmTag.length > 0 ? (
                  <p className="panel__hint" data-testid="update-tag-mismatch">
                    标签需要完全一致（区分大小写）。
                  </p>
                ) : null}
                <div className="panel__actions">
                  <button
                    type="button"
                    className="button button--small"
                    onClick={cancelConfirm}
                    disabled={submitting}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="button button--small"
                    data-testid="update-submit"
                    onClick={() => void submitUpdate()}
                    disabled={!tagMatches || submitting || blocker !== null}
                  >
                    {submitting ? '提交中…' : '确认安装并重启'}
                  </button>
                </div>
              </div>
            ) : null}
          </>
        ) : null}
      </section>
      {job && !pendingSubmit && jobView && (
        <ReleaseRecord id={job.request_id} owner={user?.role === 'owner'}>
          <p>{job.target_tag} · {jobView.title}</p>
        </ReleaseRecord>
      )}
    </section>
  );
}

type ImageModeProbe = { status: 'probing' } | { status: 'failed' } | { status: 'done'; imageView: ImageUpdateV2 | null };

function AboutProbe({ onBack }: AboutPageProps) {
  return (
    <section className="page">
      <button type="button" className="back-link" onClick={onBack}>
        <ArrowLeftIcon /> 返回系统
      </button>
      <h1 className="page__title">版本与更新</h1>
      <p className="panel__note" data-testid="about-probe">
        读取更新通道…
      </p>
    </section>
  );
}

export function AboutPage({ onBack, user }: AboutPageProps) {
  const [probe, setProbe] = useState<ImageModeProbe>({ status: 'probing' });
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let alive = true;
    const controller = new AbortController();
    void (async () => {
      let imageView: ImageUpdateV2 | null = null;
      try {
        const view = await api.imageUpdate(controller.signal);
        imageView = view.image_mode === false && !view.git_mode ? null : view;
      } catch (error) {
        if (isAbortError(error) || !alive) return;
        if (!(error instanceof ApiError && error.status === 404)) {
          setProbe({ status: 'failed' });
          return;
        }
        imageView = null;
      }
      if (!alive) return;
      setProbe({ status: 'done', imageView });
    })();
    return () => {
      alive = false;
      controller.abort();
    };
  }, [retry]);

  if (probe.status === 'failed') {
    return (
      <section className="page release-page">
        <h1 className="page__title">版本与更新</h1>
        <div className="panel" role="alert">
          <strong>暂时无法确认更新通道</strong>
          <span>请确认服务可用或重新登录。重新读取状态不会提交安装请求。</span>
          <button type="button" className="button" onClick={() => {
            setProbe({ status: 'probing' });
            setRetry((n) => n + 1);
          }}>重新连接</button>
        </div>
      </section>
    );
  }
  if (probe.status === 'probing') return <AboutProbe onBack={onBack} />;
  if (probe.imageView?.git_mode && probe.imageView.image_mode === false) {
    return <GitUpdatePage onBack={onBack} owner={user?.role === 'owner'} initial={probe.imageView.current} />;
  }
  if (probe.imageView !== null) {
    return <ImageUpdatePage onBack={onBack} initialView={probe.imageView} user={user} />;
  }
  return <SourceAboutPage onBack={onBack} user={user} />;
}
