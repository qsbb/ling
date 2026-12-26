import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, api } from '../api';
import { emptyStudy, priorKey, StudyFields, StudyProgress, StudyResult } from './PrivateStudy';
import {
  PRACTICE_LABELS, browserTimezone, isActivePractice, practiceRequestId, practiceTimeLabel,
  validatePracticeWindow, type PracticeProposal, type PracticeRecord, type PracticeSource,
} from '../privatePractice';
import '../private-practice.css';

const emptySource = () => ({ label: '', excerpt: '' });
const POLL_MS = 8000;

function errorText(cause: unknown) {
  return cause instanceof Error ? cause.message : '操作失败，请刷新后再试。';
}

function approvalKeyOf(rows: readonly PracticeRecord[] | null | undefined): string | null {
  const active = rows?.find((row) => isActivePractice(row.state));
  return active?.state === 'proposed' && active.proposal_sha256
    ? `${active.id}:${active.proposal_sha256}`
    : null;
}

export function PrivatePracticeDisclosure() {
  const [opened, setOpened] = useState(false);
  return (
    <details className="panel mem-section private-practice" onToggle={(e) => setOpened(e.currentTarget.open)}>
      <summary><h2>私下练习</h2></summary>
      <PrivatePracticePanel active={opened} />
    </details>
  );
}

export function PrivatePracticePanel({ active = true }: { active?: boolean }) {
  const [rows, setRows] = useState<PracticeRecord[] | null>(null);
  const [ready, setReady] = useState(false);
  const [title, setTitle] = useState('');
  const [timezone, setTimezone] = useState(browserTimezone);
  const [begins, setBegins] = useState('');
  const [ends, setEnds] = useState('');
  const [sources, setSources] = useState<PracticeSource[]>([emptySource()]);
  const [study, setStudy] = useState(false);
  const [studyForm, setStudyForm] = useState(emptyStudy);
  const [checkedDigest, setCheckedDigest] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const writing = useRef(false);
  const revision = useRef(0);
  const reading = useRef<AbortController | null>(null);
  const previousSubmission = useRef<{ body: string; id: string } | null>(null);

  const refresh = useCallback(async (manual = false) => {
    if (reading.current || writing.current) return;
    const control = new AbortController();
    reading.current = control;
    const version = revision.current;
    if (manual) setError(null);
    try {
      const current = await api.listPrivatePractices(control.signal);
      if (!control.signal.aborted && version === revision.current) {
        const nextKey = approvalKeyOf(current);
        setRows(current);
        setCheckedDigest((prev) => (prev === nextKey ? prev : null));
        setReady(true);
        setUnavailable(false);
      }
    } catch (cause) {
      if (control.signal.aborted || version !== revision.current) return;
      if (cause instanceof ApiError && [401, 403, 404, 405].includes(cause.status)) {
        setUnavailable(true);
        setRows(null);
        setReady(false);
        setCheckedDigest(null);
      }
      if (manual) setError(errorText(cause));
    } finally {
      if (reading.current === control) reading.current = null;
    }
  }, []);

  useEffect(() => {
    if (!active) return;
    void refresh(true);
    const resume = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', resume);
    return () => {
      document.removeEventListener('visibilitychange', resume);
      reading.current?.abort();
      reading.current = null;
    };
  }, [active, refresh]);

  const outstanding = rows?.find((row) => isActivePractice(row.state));
  useEffect(() => {
    if (!outstanding || !active) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh();
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [outstanding?.id, outstanding?.state, active, refresh]);

  const changeSource = (index: number, key: keyof PracticeSource, value: string) => {
    setSources((current) => current.map((source, i) => i === index ? { ...source, [key]: value } : source));
  };

  const saveRow = (row: PracticeRecord) => {
    setRows((current) => [row, ...(current ?? []).filter((old) => old.id !== row.id)].slice(0, 20));
    setCheckedDigest(null);
  };

  const write = async (operation: () => Promise<PracticeRecord>, onSuccess?: () => void) => {
    if (writing.current || !ready || unavailable) return;
    writing.current = true;
    revision.current += 1;
    setBusy(true);
    setError(null);
    reading.current?.abort();
    reading.current = null;
    let resync = false;
    try {
      saveRow(await operation());
      onSuccess?.();
    } catch (cause) {
      setError(errorText(cause));
      if (cause instanceof ApiError && cause.status !== 0) {
        setCheckedDigest(null);
        resync = true;
      }
    } finally {
      writing.current = false;
      setBusy(false);
      if (resync) void refresh();
    }
  };

  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (writing.current || outstanding || !ready || unavailable) return;
    try {
      const safeTitle = title.trim() || (study ? '由她自选问题' : '');
      const previous = study && studyForm.previous && rows?.find((item) => priorKey(item) === studyForm.previous);
      if (study && studyForm.previous && !previous) throw new Error('上次的成果已变化，请重新选择。');
      const safeSources = sources.map((source) => ({ label: source.label.trim(), excerpt: source.excerpt.trim() }))
        .filter((source) => !previous || source.label || source.excerpt);
      if (!safeTitle || safeSources.some((source) => !source.label || !source.excerpt)) {
        throw new Error('请填写练习目标和每份材料的名称与节选。');
      }
      const proposal: Omit<PracticeProposal, 'request_id'> = {
        title: safeTitle, ...validatePracticeWindow(begins, ends, timezone.trim()), sources: safeSources,
      };
      if (study) {
        const problem = studyForm.problem.trim();
        const expected = studyForm.expected.trim();
        if (expected && !problem) throw new Error('填写标准答案后，请同时填写新题。');
        proposal.study = {
          round_limit: Number(studyForm.limit),
          ...(previous && previous.artifact_sha256
            ? { previous: { id: previous.id, artifact_sha256: previous.artifact_sha256 } } : {}),
          ...(problem ? { problem } : {}),
          ...(expected ? { expected } : {}),
        };
      }
      const key = JSON.stringify(proposal);
      if (previousSubmission.current?.body !== key) {
        previousSubmission.current = { body: key, id: practiceRequestId() };
      }
      const requestId = previousSubmission.current.id;
      void write(() => api.proposePrivatePractice({ request_id: requestId, ...proposal }), () => {
        previousSubmission.current = null;
        setTitle('');
        setBegins('');
        setEnds('');
        setSources([emptySource()]);
        setStudy(false);
        setStudyForm(emptyStudy);
      });
    } catch (cause) {
      setError(errorText(cause));
    }
  };

  const proposeDigest = outstanding?.state === 'proposed' ? outstanding.proposal_sha256 : null;
  const approvalKey = proposeDigest && outstanding ? `${outstanding.id}:${proposeDigest}` : null;
  return (
    <section aria-label="私下练习工作区">
      <p className="panel__note">她可以挑时间，也可以不做。先请她选时间，再由你批准这一次的材料和用途。成果仅在这里查看，不写入人设、记忆或聊天。</p>
      {error ? <p className="kb__error" role="alert">{error}</p> : null}
      {unavailable ? (
        <p>当前服务未开放私下练习。请使用所有者账号，并确认 API 与 worker 已更新。</p>
      ) : null}
      <div className="private-practice__actions">
        <button className="button button--small button--ghost" disabled={busy} type="button"
          onClick={() => void refresh(true)}>刷新练习</button>
      </div>
      {ready && !outstanding && !unavailable ? (
        <form className="mem-core-form" onSubmit={onSubmit}>
          <fieldset disabled={busy}>
            <div className="mem-core-form__grid">
              <label className="mem-field">练习方式
                <select value={study ? 'study' : 'note'} onChange={(e) => setStudy(e.target.value === 'study')}>
                  <option value="note">单次笔记</option>
                  <option value="study">自主研习</option>
                </select>
              </label>
              <label className="mem-field">{study ? '研习方向（可选）' : '练习目标'}
                <input required={!study} maxLength={80} value={title} onChange={(e) => setTitle(e.target.value)}
                  placeholder={study ? '留空由她自选问题' : undefined} />
              </label>
              <label className="mem-field">当地时区
                <input required maxLength={64} spellCheck={false} value={timezone}
                  placeholder="Asia/Shanghai" onChange={(e) => setTimezone(e.target.value)} />
              </label>
              <label className="mem-field">最早开始
                <input required type="datetime-local" step={60} value={begins}
                  onChange={(e) => setBegins(e.target.value)} />
              </label>
              <label className="mem-field">最晚结束
                <input required type="datetime-local" step={60} value={ends}
                  onChange={(e) => setEnds(e.target.value)} />
              </label>
            </div>
            <p className="panel__note">窗口 5 分钟至 8 小时，至少两分钟后开始，最迟七天内结束。只提供获准使用的公开材料和题目，请勿填写私聊、密码或私密信息。</p>
            {study ? <StudyFields form={studyForm} rows={rows ?? []} onChange={setStudyForm} /> : null}
            {sources.map((source, index) => (
              <div className="private-practice__source" key={index}>
                <label className="mem-field">材料 {index + 1} 名称
                  <input required={!study || !studyForm.previous} maxLength={80} value={source.label}
                    onChange={(e) => changeSource(index, 'label', e.target.value)} />
                </label>
                <label className="mem-field">材料 {index + 1} 公开摘录
                  <textarea required={!study || !studyForm.previous} rows={3} maxLength={3000} value={source.excerpt}
                    onChange={(e) => changeSource(index, 'excerpt', e.target.value)} />
                </label>
              </div>
            ))}
            <div className="private-practice__actions">
              {sources.length === 1 ? (
                <button className="button button--small button--ghost" type="button"
                  onClick={() => setSources((items) => [...items, emptySource()])}>加一份材料</button>
              ) : (
                <button className="button button--small button--ghost" type="button"
                  onClick={() => setSources((items) => items.slice(0, 1))}>移除第二份材料</button>
              )}
              <button className="button button--small" type="submit">请她提议时间</button>
            </div>
          </fieldset>
        </form>
      ) : null}
      {rows && rows.length > 0 ? (
        <ul className="mem-core-list">
          {rows.map((row) => (
            <li className="mem-core-item private-practice__record" key={row.id}>
              <h3>{row.title}</h3>
              <p role={row.id === outstanding?.id ? 'status' : undefined}>
                {row.study?.retry_step != null ? '研习已暂停' : row.study && row.state === 'verified'
                  ? '已保存研习成果' : row.study && row.state === 'scheduled' && row.study.stage !== 'choose'
                    ? '下一步已安排' : PRACTICE_LABELS[row.state] ?? '未知状态'}
              </p>
              {row.study ? <StudyProgress row={row} study={row.study} disabled={busy}
                onRetry={(step) => void write(() => api.retryPrivateStudy(row.id, step))} /> : null}
              <p className="panel__note">时间范围：{practiceTimeLabel(row.begins_at)} 至 {practiceTimeLabel(row.ends_at)}（{row.timezone}）</p>
              {row.scheduled_at ? <p>角色选定：<time dateTime={row.scheduled_at}>{practiceTimeLabel(row.scheduled_at)}</time></p> : null}
              <details>
                <summary>核对材料与回执</summary>
                <ul>{row.source_labels_and_hashes.map((source) => (
                  <li key={source.id}>{source.label} <code>{source.sha256}</code></li>
                ))}</ul>
                {row.study?.problem_sha256 ? <p>新题校验值 <code>{row.study.problem_sha256}</code></p> : null}
                {row.study?.previous ? <p>上次成果校验值 <code>{row.study.previous.artifact_sha256}</code></p> : null}
                {row.study?.model && row.finished_at ? <p>研习模型 {row.study.model}</p> : null}
                {row.proposal_sha256 ? <p>提案校验：<code>{row.proposal_sha256}</code></p> : null}
                {row.granted_at ? <p>批准时间：{practiceTimeLabel(row.granted_at)}</p> : null}
                {row.finished_at ? <p>结束时间：{practiceTimeLabel(row.finished_at)}</p> : null}
                {row.artifact_sha256 ? <p>笔记校验：<code>{row.artifact_sha256}</code></p> : null}
                {row.error_code ? <p>结果原因：<code>{row.error_code}</code></p> : null}
              </details>
              {row.state === 'verified' && row.artifact_text && row.artifact_sha256 ? (
                row.study ? <StudyResult row={row} study={row.study} /> :
                  <pre className="private-practice__artifact" aria-label="私下练习笔记">{row.artifact_text}</pre>
              ) : null}
              {row.id === outstanding?.id ? (
                <div className="private-practice__actions">
                  {proposeDigest ? (
                    <>
                      <label><input type="checkbox" checked={checkedDigest === approvalKey}
                        disabled={busy} onChange={(e) => setCheckedDigest(e.target.checked ? approvalKey : null)} />
                        {row.study
                          ? '我确认有权提供上述材料，批准此模型在本次窗口内按所列范围自选、阅读、试作和核对'
                          : '我确认有权提供这些公开摘录，批准模型在选定时间读取它们'}</label>
                      <button className="button button--small" type="button" disabled={busy || checkedDigest !== approvalKey}
                        onClick={() => {
                          if (checkedDigest === approvalKey) {
                            void write(() => api.approvePrivatePractice(row.id, proposeDigest, !!row.study));
                          }
                        }}>批准这项练习</button>
                    </>
                  ) : null}
                  <button className="button button--small button--ghost" type="button" disabled={busy}
                    onClick={() => void write(() => api.revokePrivatePractice(row.id))}>撤销这项练习</button>
                </div>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
