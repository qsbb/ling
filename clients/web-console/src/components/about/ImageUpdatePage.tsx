import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import type { ImageDownloadSource, ImageUpdateV2, UserInfo } from '../../types';
import {
  applyImageUpdatePoll,
  buildImageUpdateSubmission,
  canStartImageCheck,
  explainImageSubmitError,
  imageCheckNotice,
  imageDownloadSourceSupported,
  imagePollDelayMs,
  imageUpdateMatchesConfirmation,
  initialImageCheckAttempt,
  initialImageUpdateState,
  newImageUpdateRequestId,
  runImageUpdateCheck,
  withSubmittedRequest,
  type ImageCheckAttempt,
  type ImageCheckResult,
  type ImageUpdatePanelState,
  type ImageUpdateSubmitError,
} from '../../about/image';
import { isAbortError } from '../../about/source';
import { ReleaseHeader } from './ReleaseSurface';
import { ImageUpdatePanel } from './ImageUpdatePanel';

export interface ImageUpdatePageProps {
  onBack: () => void;
  initialView?: ImageUpdateV2 | null;
  initialCanWrite?: boolean | null;
  user?: UserInfo;
}

export function ImageUpdatePage({
  onBack,
  initialView = null,
  initialCanWrite = null,
  user,
}: ImageUpdatePageProps) {
  const effectiveCanWrite =
    initialCanWrite !== null ? initialCanWrite : user ? user.role === 'owner' : null;
  const [state, setState] = useState<ImageUpdatePanelState>(() =>
    initialView === null
      ? initialImageUpdateState()
      : applyImageUpdatePoll(initialImageUpdateState(), initialView),
  );
  const [canWrite, setCanWrite] = useState(effectiveCanWrite === true);
  const [confirmation, setConfirmation] = useState<ImageUpdateV2 | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<ImageUpdateSubmitError | null>(null);
  const [downloadSource, setDownloadSource] = useState<ImageDownloadSource>('direct');
  const [checking, setChecking] = useState(false);
  const [checkNotice, setCheckNotice] = useState<string | null>(null);
  const [pollNonce, setPollNonce] = useState(0);

  const aliveRef = useRef(true);
  const stateRef = useRef(state);
  const submittingRef = useRef(false);
  const checkingRef = useRef(false);
  const attemptRef = useRef<ImageCheckAttempt>(initialImageCheckAttempt());

  useEffect(() => {
    stateRef.current = state;
  }, [state]);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (effectiveCanWrite !== null) {
      setCanWrite(effectiveCanWrite);
      return;
    }
    let alive = true;
    void (async () => {
      try {
        const me = await api.me();
        if (alive) setCanWrite(me.user.role === 'owner');
      } catch {
        if (alive) setCanWrite(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, [effectiveCanWrite]);

  useEffect(() => {
    let disposed = false;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | null = null;

    const schedule = (delay: number) => {
      if (disposed) return;
      timer = setTimeout(() => {
        void poll();
      }, delay);
    };

    const poll = async () => {
      if (disposed) return;
      let incoming: ImageUpdateV2 | null = null;
      let failed = false;
      try {
        incoming = await api.imageUpdate(controller.signal);
      } catch (error) {
        if (isAbortError(error) || disposed) return;
        failed = true;
      }
      if (disposed || !aliveRef.current) return;
      const next = applyImageUpdatePoll(stateRef.current, failed ? null : incoming);
      stateRef.current = next;
      setState(next);
      schedule(imagePollDelayMs(next));
    };

    void poll();
    return () => {
      disposed = true;
      controller.abort();
      if (timer !== null) clearTimeout(timer);
    };
  }, [pollNonce, initialView]);

  const mergeView = useCallback((incoming: ImageUpdateV2) => {
    const next = applyImageUpdatePoll(stateRef.current, incoming);
    stateRef.current = next;
    setState(next);
  }, []);

  const runCheck = useCallback(async (): Promise<ImageCheckResult> => {
    if (!canWrite) {
      return {
        status: 'skipped',
        attempt: attemptRef.current,
        view: stateRef.current.view,
        notice: imageCheckNotice(attemptRef.current),
      };
    }
    if (checkingRef.current) {
      return {
        status: 'skipped',
        attempt: attemptRef.current,
        view: stateRef.current.view,
        notice: imageCheckNotice(attemptRef.current),
      };
    }
    const nowMs = Date.now();
    if (!canStartImageCheck(attemptRef.current, nowMs)) {
      return {
        status: 'skipped',
        attempt: attemptRef.current,
        view: stateRef.current.view,
        notice: imageCheckNotice(attemptRef.current),
      };
    }
    checkingRef.current = true;
    setChecking(true);
    setCheckNotice(null);
    const baselineView = stateRef.current.view;
    const result = await runImageUpdateCheck(attemptRef.current, baselineView, {
      postCheck: (checkId) => api.imageUpdateCheck(checkId),
      readView: () => api.imageUpdate(),
    });
    attemptRef.current = result.attempt;
    if (result.view !== null && result.view !== baselineView) mergeView(result.view);
    setCheckNotice(result.notice);
    checkingRef.current = false;
    setChecking(false);
    return result;
  }, [canWrite, mergeView]);

  const beginUpdate = useCallback(() => {
    const before = stateRef.current.view;
    if (!canWrite || !imageUpdateMatchesConfirmation(before, before)) return;
    setSubmitError(null);
    setDownloadSource('direct');
    setConfirmation(before);
  }, [canWrite]);

  const submit = useCallback(async () => {
    if (submittingRef.current || !canWrite || confirmation === null) return;
    const snapshot = stateRef.current.view;
    if (!imageUpdateMatchesConfirmation(confirmation, snapshot)) {
      setConfirmation(null);
      setSubmitError({ reason: '更新目标或当前状态已变化', hint: '请重新确认更新。', refresh: true });
      return;
    }
    const targetDigest = snapshot?.target?.digest ?? null;
    let requestId: string;
    try {
      requestId = newImageUpdateRequestId();
    } catch {
      setConfirmation(null);
      setSubmitError({
        reason: '无法生成安全的请求编号',
        hint: '当前浏览器不支持安全随机数；换用受支持的浏览器后重试。',
        refresh: false,
      });
      return;
    }
    const body = buildImageUpdateSubmission(snapshot, targetDigest, requestId, downloadSource);
    if (body === null) {
      const sourceUnavailable =
        snapshot !== null && !imageDownloadSourceSupported(snapshot.details.updater, downloadSource);
      setSubmitError({
        reason: sourceUnavailable ? '所选下载线路当前不可用' : '还没有可提交的目标',
        hint: sourceUnavailable
          ? '刷新更新状态，然后选择更新器支持的线路。'
          : '先检查更新，确认目标摘要与当前摘要后再提交。',
        refresh: true,
      });
      setConfirmation(null);
      return;
    }
    submittingRef.current = true;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const ack = await api.requestImageUpdate(body);
      const next = withSubmittedRequest(stateRef.current, ack.request_id);
      stateRef.current = next;
      setState(next);
      setConfirmation(null);
      setPollNonce((value) => value + 1);
    } catch (error) {
      setSubmitError(explainImageSubmitError(error));
      setConfirmation(null);
      setPollNonce((value) => value + 1);
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  }, [canWrite, confirmation, downloadSource]);

  return (
    <section className="page release-page">
      <ReleaseHeader onBack={onBack} version={state.view?.current?.version} commit={state.view?.current?.commit} />

      <ImageUpdatePanel
        state={state}
        canWrite={canWrite}
        checking={checking}
        checkNotice={checkNotice}
        confirming={confirmation !== null}
        confirmationTarget={confirmation?.target}
        submitting={submitting}
        submitError={submitError}
        downloadSource={downloadSource}
        onDownloadSourceChange={setDownloadSource}
        onCheck={() => {
          void runCheck();
        }}
        onStartConfirm={() => {
          beginUpdate();
        }}
        onCancelConfirm={() => {
          setConfirmation(null);
        }}
        onConfirm={() => {
          void submit();
        }}
      />
    </section>
  );
}
