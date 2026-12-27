import { useEffect, useMemo, useRef, useState } from 'react';
import { explainError, type ExplainedError } from '../../errors';
import {
  confidenceLabel,
  formatAbsoluteTime,
  formatRelativeTime,
  kindLabel,
  OBJECT_KIND_LABELS,
  OBJECT_KINDS,
  openRelationship,
  originLabel,
  PLAN_STATE_TEXT,
  relationshipHref,
  SOURCE_ROLE_TEXT,
  visibilityLabel,
  type MemoryHandlers,
} from '../../memory/memoryHelpers';
import type {
  ConversationMemorySource,
  MemoryActivitySource,
  MemoryObject,
  MemoryObjectAnnotation,
  MemoryObjectKind,
  MemoryRecord,
} from '../../types';
import { AlertIcon, ArrowLeftIcon, PencilIcon } from '../Icons';
import {
  buildMemoryMicroBeats,
  connectedStarEntries,
  listConnections,
  memoryOccurredAt,
  MemoryMicroscopeBeats,
  type StarChartModel,
} from '../MemoryStarMap';
import { openSourceSession, sourceSessionHref } from '../SleepReview';
import { ArchiveInspector } from './ArchiveInspector';
import { InlineError } from './MemoryFeedback';

export function historyStatus(row: MemoryRecord): string | null {
  if (row.superseded_by) return '已被纠正';
  if (row.retracted) return '已撤回';
  if (row.archived_at) return '已归档';
  return null;
}

function sourceErrorCopy(error: ExplainedError): { title: string; detail: string; retryable: boolean } {
  if (error.code === 'not_found') {
    return {
      title: '无法查看原话',
      detail: '来源发言已撤回、所属会话已归档，或已超出保留期限。',
      retryable: false,
    };
  }
  if (error.code === 'forbidden') {
    return {
      title: '无权查看原话',
      detail: '当前账号没有查看该来源会话的权限。',
      retryable: false,
    };
  }
  if (error.code === 'unauthorized') {
    return {
      title: '登录状态已失效',
      detail: '重新登录后再尝试查看来源原话。',
      retryable: false,
    };
  }
  return {
    title: '暂时读不到原话',
    detail: error.reason || '请稍后再试。',
    retryable: error.retriable,
  };
}

function ObjectAnnotationForm({
  row,
  objects,
  onSave,
}: {
  row: MemoryRecord;
  objects: MemoryObject[];
  onSave: (input: MemoryObjectAnnotation) => Promise<void>;
}): React.ReactElement {
  const [name, setName] = useState('');
  const [kind, setKind] = useState<MemoryObjectKind>('person');
  const [objectId, setObjectId] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const normalized = name.trim();
  const matches = objects.filter((object) => object.kind === kind && object.name === normalized);
  const valid = normalized.length >= 2 && row.text.includes(normalized);
  const submit = async () => {
    if (pending || !valid) return;
    setPending(true);
    setError(null);
    try {
      await onSave({ kind, name: normalized, ...(objectId ? { object_id: objectId } : {}) });
      setName('');
      setObjectId('');
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setPending(false);
    }
  };
  return (
    <details className="mem-inspector__section mem-object-annotation">
      <summary>标记对象</summary>
      <form
        className="mem-confirm mem-confirm--item"
        aria-label="标记记忆对象"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <label className="mem-field">
          <span>对象名称</span>
          <input
            value={name}
            maxLength={64}
            required
            placeholder="从这条记忆里摘取名称"
            onChange={(event) => {
              setName(event.target.value);
              setObjectId('');
            }}
            disabled={pending}
          />
        </label>
        <label className="mem-field">
          <span>对象类型</span>
          <select
            value={kind}
            onChange={(event) => {
              setKind(event.target.value as MemoryObjectKind);
              setObjectId('');
            }}
            disabled={pending}
          >
            {OBJECT_KINDS.map((value) => (
              <option key={value} value={value}>
                {OBJECT_KIND_LABELS[value]}
              </option>
            ))}
          </select>
        </label>
        {matches.length ? (
          <label className="mem-field">
            <span>关联到</span>
            <select value={objectId} onChange={(event) => setObjectId(event.target.value)} disabled={pending}>
              <option value="">新对象</option>
              {matches.map((object) => (
                <option key={object.entity_id} value={object.entity_id}>
                  {object.name} · {formatAbsoluteTime(object.last_recorded_at)}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        {error ? <p role="alert">{error.reason}</p> : null}
        <button type="submit" className="button button--small" disabled={pending || !valid}>
          保存对象
        </button>
      </form>
    </details>
  );
}

export interface CorrectionDraft {
  id: string;
  text: string;
  reason: string;
}

export interface MemoryInspectorProps {
  correctionDraft?: React.RefObject<CorrectionDraft | null>;
  relatedRows?: MemoryRecord[];
  row: MemoryRecord;
  loaded: MemoryRecord[];
  chartModel: StarChartModel | null;
  backLabel: string;
  headingRef: React.RefObject<HTMLHeadingElement | null>;
  onBack: () => void;
  onSelect: (id: string) => void;
  onSelectObject: (id: string) => void;
  onLoadHistoryAndSelect: (id: string) => void;
  onChanged: (nextSelectedId?: string | null) => void;
  handlers: MemoryHandlers;
  objects: MemoryObject[];
}

export function MemoryInspector({
  correctionDraft,
  relatedRows,
  row,
  loaded,
  chartModel,
  backLabel,
  headingRef,
  onBack,
  onSelect,
  onSelectObject,
  onLoadHistoryAndSelect,
  onChanged,
  handlers,
  objects,
}: MemoryInspectorProps): React.ReactElement {
  // A draft can be resumed only if the refreshed row still allows correction.
  const draft = correctionDraft?.current?.id === row.memory_id && row.can_edit !== false && !historyStatus(row)
    ? correctionDraft.current : null;
  const [mode, setMode] = useState<'retract' | 'supersede' | 'forget' | null>(draft ? 'supersede' : null);
  const [reason, setReason] = useState(draft?.reason ?? '');
  const [newText, setNewText] = useState(draft?.text ?? row.text);
  useEffect(() => {
    if (correctionDraft) {
      correctionDraft.current = mode === 'supersede' ? { id: row.memory_id, text: newText, reason } : null;
    }
  }, [correctionDraft, mode, row.memory_id, newText, reason]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [source, setSource] = useState<ConversationMemorySource | null>(null);
  const [activitySource, setActivitySource] = useState<MemoryActivitySource | null>(null);
  const [sourceError, setSourceError] = useState<ExplainedError | null>(null);
  const [sourcePending, setSourcePending] = useState(false);

  const toggleSource = async () => {
    if (source || activitySource) {
      setSource(null);
      setActivitySource(null);
      return;
    }
    setSourcePending(true);
    setSourceError(null);
    try {
      if (row.record_type === 'self_experience' && handlers.readActivitySource) {
        setActivitySource(await handlers.readActivitySource(row.memory_id));
      } else {
        setSource(await handlers.readSource(row.memory_id));
      }
    } catch (cause) {
      setSourceError(explainError(cause));
    } finally {
      setSourcePending(false);
    }
  };

  const status = historyStatus(row);
  const relative = formatRelativeTime(row.created_at);
  const star = chartModel?.nodeMap[row.memory_id];
  const related = useMemo(() => {
    if (chartModel && star) return { beats: star.beats, entries: connectedStarEntries(chartModel, row.memory_id) };
    if (!relatedRows) return null;
    return {
      beats: buildMemoryMicroBeats(row, kindLabel, originLabel, visibilityLabel),
      entries: listConnections(relatedRows, row),
    };
  }, [chartModel, star, row, relatedRows]);
  const occurredAt = memoryOccurredAt(row);
  const formRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (mode) formRef.current?.focus();
  }, [mode]);

  const updateMode = (next: typeof mode) => {
    setMode(next);
    setReason('');
    setNewText(row.text);
    setError(null);
  };

  const forgetting = mode === 'forget';
  const imported = Boolean(row.import_source);
  const canForget = Boolean(row.source_message_id || imported);
  const sourceLabel = row.record_type === 'material' ? '素材依据' : '原话';
  const hasSource =
    row.record_type === 'material' ||
    (row.source_message_id && ['subject_private', 'window_private'].includes(row.visibility));
  const documentUrl = /^https?:\/\//i.test(row.source_url ?? '') ? row.source_url : null;
  const canAnnotate =
    row.record_type == null || row.record_type === 'memory' || row.record_type === 'experience';
  const canPin =
    !status &&
    row.can_edit &&
    row.kind === 'assertion' &&
    row.origin === 'user_statement' &&
    row.visibility === 'subject_private' &&
    (row.source_visibility ?? row.visibility) === 'subject_private' &&
    (!row.valid_until || Date.parse(row.valid_until) > Date.now());
  const actionLabel = forgetting
    ? imported
      ? '遗忘这条导入记忆'
      : '遗忘这次发言的记忆'
    : mode === 'retract'
      ? '撤回这条记忆'
      : '纠正这条记忆';
  const isRestrictedSource = Boolean(row.source_message_id && !hasSource);
  const relatedEvidence = source?.context?.filter((item) => item.message_id !== source.message_id) ?? [];
  const valid =
    forgetting ||
    (mode === 'retract'
      ? Boolean(reason.trim())
      : Boolean(newText.trim() && newText.trim() !== row.text.trim()));

  const submit = async () => {
    if (!mode || !valid || pending || (status && !forgetting)) return;
    setPending(true);
    setError(null);
    try {
      let nextId: string | null = null;
      if (forgetting) {
        await handlers.forgetSource(row.memory_id);
      } else if (mode === 'retract') {
        await handlers.retract(row.memory_id, reason.trim());
      } else {
        const created = await handlers.supersede(row.memory_id, newText.trim(), reason.trim() || '用户纠正');
        if (typeof created === 'string' && created) nextId = created;
      }
      updateMode(null);
      onChanged(nextId);
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setPending(false);
    }
  };

  const togglePin = async () => {
    if (!handlers.setPin || pending) return;
    setPending(true);
    setError(null);
    try {
      await handlers.setPin(row.memory_id, !row.pinned);
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setPending(false);
    }
  };

  const changeLink = (id: string, label: string) => (
    <li key={id} className="mem-change-item">
      {loaded.some((item) => item.memory_id === id) ? (
        <button type="button" className="mem-text-button" disabled={pending} onClick={() => onSelect(id)}>
          {label}
        </button>
      ) : (
        <>
          <span>
            {label} <span className="mem-muted">· 不在本批</span>
          </span>
          <button
            type="button"
            className="mem-text-button mem-change-load"
            disabled={pending}
            onClick={() => onLoadHistoryAndSelect(id)}
          >
            载入历史查看
          </button>
        </>
      )}
      <code>{id}</code>
    </li>
  );

  const srcErr = sourceError ? sourceErrorCopy(sourceError) : null;
  const mentionedPersons = useMemo(() => {
    if (!objects.length || !row.text) return [];
    return objects.filter((obj) => {
      if (obj.kind !== 'person' || !obj.name) return false;
      if (row.text.includes(obj.name)) return true;
      return Array.isArray(obj.aliases) && obj.aliases.some((alias) => alias && row.text.includes(alias));
    });
  }, [objects, row.text]);

  return (
    <article className="mem-inspector" aria-labelledby="mem-detail-title" data-testid="mem-inspector">
      <button type="button" className="ghost-button mem-inspector__back" disabled={pending} onClick={onBack}>
        <ArrowLeftIcon size={15} /> {backLabel}
      </button>
      <header className="mem-inspector__head">
        <h3 id="mem-detail-title" ref={headingRef} tabIndex={-1}>
          记忆详情
        </h3>
        {status ? (
          <span className="mem-badge mem-badge--tombstone">历史记录 · 只读</span>
        ) : (
          <span className="mem-badge mem-badge--ok">现行有效</span>
        )}
      </header>
      <div className="mem-inspector__story">
        <div className="mem-inspector__tags">
          <span className="mem-badge">{kindLabel(row.kind)}</span>
          {row.pinned ? <span className="mem-badge mem-badge--pinned">手动固定</span> : null}
          {row.origin === 'model_inference' ? <span className="mem-badge mem-badge--warn">推测，不是事实</span> : null}
          {status ? <span className="mem-badge mem-badge--tombstone">{status}</span> : null}
        </div>
        <p className="mem-inspector__text">{row.text}</p>
        {mentionedPersons.length ? (
          <div className="mem-inspector__tags" aria-label="相关人物">
            {mentionedPersons.map((person) => (
              <a
                key={person.entity_id}
                className="mem-badge mem-text-button"
                href={relationshipHref(person.name)}
                data-testid="mem-open-relationship"
                onClick={(event) => openRelationship(event, person.name)}
              >
                人物 · {person.name} · 关系档案 →
              </a>
            ))}
          </div>
        ) : null}
        {(!status && row.can_edit !== false) || canForget || row.pinned ? (
          <div className="mem-inspector__actions">
            {!status && row.can_edit !== false ? (
              <>
                {row.can_correct !== false ? (
                  <button
                    type="button"
                    className="button button--small button--primary"
                    aria-expanded={mode === 'supersede'}
                    disabled={pending}
                    onClick={() => updateMode(mode === 'supersede' ? null : 'supersede')}
                  >
                    <PencilIcon size={14} /> 纠正…
                  </button>
                ) : null}
                <button
                  type="button"
                  className="button button--small mem-action--danger"
                  aria-expanded={mode === 'retract'}
                  disabled={pending}
                  onClick={() => updateMode(mode === 'retract' ? null : 'retract')}
                >
                  撤回…
                </button>
              </>
            ) : null}
            {handlers.setPin && (canPin || row.pinned) ? (
              <button type="button" className="button button--small" disabled={pending} onClick={() => void togglePin()}>
                {row.pinned ? '取消固定' : '固定为核心记忆'}
              </button>
            ) : null}
            {canForget ? (
              <button
                type="button"
                className="button button--small mem-action--danger"
                aria-expanded={forgetting}
                disabled={pending}
                onClick={() => updateMode(forgetting ? null : 'forget')}
              >
                遗忘…
              </button>
            ) : null}
          </div>
        ) : null}
      </div>

      {!mode && error ? <InlineError error={error} resource="list" /> : null}
      {!mode && !status && row.import_source && row.kind === 'episode' && row.visibility === 'subject_private' && (
        <ArchiveInspector key={row.memory_id} id={row.memory_id} text={row.text} onReload={handlers.reloadList} />
      )}
      {!status && canAnnotate && (row.source_message_id || row.import_source || row.source_event_ids.length) ? (
        <ObjectAnnotationForm
          row={row}
          objects={objects}
          onSave={(input) => handlers.annotateObject(row.memory_id, input)}
        />
      ) : null}

      {mode && (!status || forgetting) ? (
        <form
          className="mem-confirm mem-confirm--item"
          aria-label={actionLabel}
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <p className="mem-confirm__title">
            <AlertIcon size={14} /> {actionLabel}
          </p>
          {forgetting ? (
            <p className="mem-confirm__body">
              {imported
                ? '删除该来源的记忆与对象关联。再次导入同一份历史时会跳过这条来源。'
                : '删除这次发言生成的记忆和关联情节。这一轮仍保留在聊天记录中，Ling 后续不会用它作为对话上下文。'}
            </p>
          ) : mode === 'retract' ? (
            <>
              <p className="mem-confirm__body">撤回后不再参与召回，但不会删除。可在历史记录中查看。</p>
              <label className="mem-field">
                <span>撤回理由</span>
                <textarea
                  ref={formRef}
                  value={reason}
                  rows={2}
                  maxLength={500}
                  required
                  disabled={pending}
                  onChange={(event) => setReason(event.target.value)}
                />
              </label>
            </>
          ) : (
            <>
              <p className="mem-confirm__body">用新条目替代旧说法。可见范围和来源保留，旧条目退出召回。</p>
              <label className="mem-field">
                <span>新的说法</span>
                <textarea
                  ref={formRef}
                  value={newText}
                  rows={3}
                  maxLength={4000}
                  required
                  disabled={pending}
                  onChange={(event) => setNewText(event.target.value)}
                />
              </label>
              <label className="mem-field">
                <span>纠正理由（选填）</span>
                <input
                  value={reason}
                  maxLength={500}
                  placeholder="用户纠正"
                  disabled={pending}
                  onChange={(event) => setReason(event.target.value)}
                />
              </label>
            </>
          )}
          <InlineError error={error} resource="list" />
          <div className="mem-confirm__actions">
            <button
              type="submit"
              className={`button button--small ${mode === 'supersede' ? 'button--primary' : 'mem-action--danger'}`}
              disabled={!valid || pending}
            >
              {pending ? '提交中…' : forgetting ? '确认遗忘' : mode === 'retract' ? '确认撤回' : '确认纠正'}
            </button>
            <button type="button" className="button button--small" disabled={pending} onClick={() => updateMode(null)}>
              取消
            </button>
          </div>
        </form>
      ) : null}

      <section className="mem-inspector__section" aria-label="来源与可见范围">
        <h4>来源与状态</h4>
        <dl className="mem-facts">
          <div>
            <dt>来源</dt>
            <dd>{row.source_role ? SOURCE_ROLE_TEXT[row.source_role] : originLabel(row.origin)}</dd>
          </div>
          {row.plan_state ? (
            <div>
              <dt>承诺状态</dt>
              <dd>{PLAN_STATE_TEXT[row.plan_state]}</dd>
            </div>
          ) : null}
          {row.due_at ? (
            <div>
              <dt>履行期限</dt>
              <dd>{formatAbsoluteTime(row.due_at)}</dd>
            </div>
          ) : null}
          {row.valid_from ? (
            <div>
              <dt>有效期自</dt>
              <dd>{formatAbsoluteTime(row.valid_from)}</dd>
            </div>
          ) : null}
          {row.observed_at ? (
            <div>
              <dt>{row.kind === 'knowledge' ? '查阅时间' : row.kind === 'material' ? '收到时间' : '发言时间'}</dt>
              <dd>{formatAbsoluteTime(row.observed_at)}</dd>
            </div>
          ) : null}
          {row.import_source ? (
            <div className="mem-facts__wide" data-testid="mem-import-source">
              <dt>来自 AstrBot</dt>
              <dd>
                <span>{row.import_source.source === 'astrbot_livingmemory' ? 'LivingMemory' : '我会牢牢记住你'}</span>
                <span>
                  {row.import_source.owner_qq}{row.import_source.bot_qq ? ' → ' + row.import_source.bot_qq : ''}
                </span>
                <code>{row.import_source.record_id}</code>
              </dd>
            </div>
          ) : null}
          <div>
            <dt>可见范围</dt>
            <dd>{visibilityLabel(row.visibility)}</dd>
          </div>
          {row.import_source || occurredAt ? (
            <div>
              <dt>发生时间</dt>
              <dd>
                {occurredAt ? (
                  <time dateTime={occurredAt}>{formatAbsoluteTime(occurredAt)}</time>
                ) : (
                  <span>
                    未记录<small> · 原记录没有发生时间</small>
                  </span>
                )}
              </dd>
            </div>
          ) : null}
          <div>
            <dt>记下时间</dt>
            <dd>
              <time dateTime={row.created_at ?? undefined}>{formatAbsoluteTime(row.created_at)}</time>
              {relative ? <small> {relative}</small> : null}
            </dd>
          </div>
          <div>
            <dt>有效期至</dt>
            <dd>{row.valid_until ? formatAbsoluteTime(row.valid_until) : '未设置'}</dd>
          </div>
        </dl>
        {documentUrl ? (
          <a className="mem-text-button" href={documentUrl} target="_blank" rel="noreferrer">
            查看来源资料
          </a>
        ) : null}
        {row.archive_speakers?.length ? (
          <details className="mem-inspector__section" data-testid="mem-archive-speakers">
            <summary>原发言者</summary>
            <ul>
              {row.archive_speakers.map((speaker) => (
                <li key={speaker.entity_id}>
                  <button type="button" className="mem-text-button" onClick={() => onSelectObject(speaker.entity_id)}>
                    {speaker.name}
                  </button>
                  {' · '}
                  <a
                    className="mem-text-button"
                    href={relationshipHref(speaker.name)}
                    data-testid="mem-open-relationship"
                    onClick={(event) => openRelationship(event, speaker.name)}
                  >
                    关系档案 →
                  </a>
                  {' · '}
                  <code>{speaker.source_event_id}</code>
                </li>
              ))}
            </ul>
          </details>
        ) : null}
        {row.record_type === 'self_experience' && handlers.readActivitySource ? (
          <>
            <button
              type="button"
              className="mem-text-button"
              aria-expanded={Boolean(activitySource)}
              disabled={sourcePending}
              onClick={() => void toggleSource()}
            >
              {sourcePending ? '读取中…' : activitySource ? '收起活动依据' : '查看活动依据'}
            </button>
            {activitySource ? (
              <blockquote data-testid="mem-activity-source">
                <p>{activitySource.evidence}</p>
                <dl className="mem-facts">
                  <div>
                    <dt>活动</dt>
                    <dd>
                      <code>{activitySource.activity_id}</code>
                    </dd>
                  </div>
                  {activitySource.completed_at ? (
                    <div>
                      <dt>完成时间</dt>
                      <dd>{formatAbsoluteTime(activitySource.completed_at)}</dd>
                    </div>
                  ) : null}
                  {activitySource.desktop_receipt_id ? (
                    <div>
                      <dt>桌面回执</dt>
                      <dd>
                        <code>{activitySource.desktop_receipt_id}</code>
                      </dd>
                    </div>
                  ) : null}
                  {activitySource.observations.map((observation) => (
                    <div key={observation.message_id}>
                      <dt>发言时间</dt>
                      <dd>
                        {formatAbsoluteTime(observation.observed_at)} <code>{observation.message_id}</code>
                      </dd>
                    </div>
                  ))}
                </dl>
              </blockquote>
            ) : null}
            <InlineError error={sourceError} resource="list" />
          </>
        ) : hasSource ? (
          <div className="mem-source-box">
            <div className="mem-source-box__bar">
              <button
                type="button"
                className="button button--small mem-source-toggle"
                aria-expanded={Boolean(source)}
                disabled={sourcePending || pending}
                onClick={() => void toggleSource()}
              >
                {sourcePending ? '读取中…' : (source ? '收起' : '查看') + sourceLabel}
              </button>
              {source?.window_id ? (
                <a
                  className="mem-text-button mem-source-link"
                  href={sourceSessionHref(source.window_id)}
                  onClick={(event) => {
                    if (!source.window_id || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
                      return;
                    event.preventDefault();
                    openSourceSession(source.window_id);
                  }}
                >
                  打开来源会话
                </a>
              ) : null}
            </div>
            {source ? (
              <>
                <blockquote className="mem-quote" data-testid="mem-original-message">
                  <p>{source.text}</p>
                  <time dateTime={source.created_at}>{formatAbsoluteTime(source.created_at)}</time>
                </blockquote>
                {relatedEvidence.length ? (
                  <ol className="mem-change-list mem-evidence-list" aria-label="相关对话与承诺">
                    {relatedEvidence.map((item) => (
                      <li key={item.message_id ?? item.commitment_id}>
                        <small>{item.role === 'actor' ? 'Ling 已发出的回复' : item.role === 'user' ? '用户原话' : '承诺'}</small>
                        <time dateTime={item.created_at}> · {formatAbsoluteTime(item.created_at)}</time>
                        <p>{item.text}</p>
                        {item.state ? (
                          <small>
                            {({
                              active: '待履行',
                              delivered: '提醒已送达',
                              missed: '提醒未送达',
                              cancelled: '已取消',
                              undeliverable: '无法送达',
                              uncertain: '结果不确定',
                            } as Record<string, string>)[item.state] ?? item.state}
                          </small>
                        ) : null}
                      </li>
                    ))}
                  </ol>
                ) : null}
              </>
            ) : null}
            {srcErr ? (
              <div
                className="mem-source-error"
                role="alert"
                data-testid="mem-source-error"
                data-error-code={sourceError?.code}
              >
                <AlertIcon size={14} />
                <div>
                  <strong>{srcErr.title}</strong>
                  <p>{srcErr.detail}</p>
                </div>
                {srcErr.retryable ? (
                  <button
                    type="button"
                    className="button button--small"
                    disabled={sourcePending}
                    onClick={() => void toggleSource()}
                  >
                    重试
                  </button>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : isRestrictedSource ? (
          <p className="mem-source-note" data-testid="mem-source-restricted">
            来源原话仅限本人私聊或当前窗口回查；当前条目的可见范围为「{visibilityLabel(row.visibility)}」，无法直接打开原话。
          </p>
        ) : null}
      </section>

      {row.retract_reason || row.archived_at || row.supersedes || row.superseded_by ? (
        <section className="mem-inspector__section" aria-label="变更记录">
          <h4>更正与变更记录</h4>
          {row.retract_reason ? <p className="mem-change-reason">撤回理由：{row.retract_reason}</p> : null}
          {row.archived_at ? <p className="mem-change-reason">归档于 {formatAbsoluteTime(row.archived_at)}</p> : null}
          {row.superseded_by || row.supersedes ? (
            <ul className="mem-change-list">
              {row.superseded_by ? changeLink(row.superseded_by, '纠正后的条目') : null}
              {row.supersedes ? changeLink(row.supersedes, '纠正前的条目') : null}
            </ul>
          ) : null}
        </section>
      ) : null}

      {related ? (
        <MemoryMicroscopeBeats
          row={row}
          beats={related.beats}
          connectedEntries={related.entries}
          onSelectMemory={onSelect}
        />
      ) : null}

      {row.import_source ? (
        <section className="mem-inspector__section" aria-label="在 AstrBot 里的时间" data-testid="mem-import-times">
          <h4>在 AstrBot 里的时间</h4>
          <dl className="mem-facts">
            {(row.import_source.library || row.import_source.persona_id) && (
              <div className="mem-facts__wide">
                <dt>来源库与旧人格</dt>
                <dd>{row.import_source.library || '默认库'} · {row.import_source.persona_id || '原档未标注人格'}</dd>
              </div>
            )}
            {row.import_source.sayability === 'indirect' && (
              <div><dt>提及方式</dt><dd>仅可间接提及</dd></div>
            )}
            {row.import_source.occurred_at ? (
              <div>
                <dt>发生时间</dt>
                <dd>
                  <time dateTime={row.import_source.occurred_at}>
                    {formatAbsoluteTime(row.import_source.occurred_at)}
                  </time>
                </dd>
              </div>
            ) : null}
            <div>
              <dt>原创建时间</dt>
              <dd>
                <time dateTime={row.import_source.created_at}>
                  {formatAbsoluteTime(row.import_source.created_at)}
                </time>
              </dd>
            </div>
            <div>
              <dt>原更新时间</dt>
              <dd>
                <time dateTime={row.import_source.updated_at}>
                  {formatAbsoluteTime(row.import_source.updated_at)}
                </time>
              </dd>
            </div>
            {row.import_source.valid_to ? (
              <div>
                <dt>原有效期至</dt>
                <dd>
                  <time dateTime={row.import_source.valid_to}>
                    {formatAbsoluteTime(row.import_source.valid_to)}
                  </time>
                </dd>
              </div>
            ) : null}
            <div className="mem-facts__wide">
              <dt>原会话</dt>
              <dd>
                <code>{row.import_source.session_id}</code> · {row.import_source.memory_type}
              </dd>
            </div>
          </dl>
        </section>
      ) : null}

      <details className="mem-inspector__technical">
        <summary>技术字段（记录编号与来源事件）</summary>
        <dl className="mem-facts">
          <div>
            <dt>记忆编号</dt>
            <dd>
              <code>{row.memory_id}</code>
            </dd>
          </div>
          {row.confidence === null ? null : (
            <div>
              <dt>系统评分</dt>
              <dd>
                {confidenceLabel(row.confidence)}
                <small> · 不代表事实已核实</small>
              </dd>
            </div>
          )}
          <div className="mem-facts__wide">
            <dt>来源事件</dt>
            <dd>{row.source_event_ids.length ? row.source_event_ids.join('、') : '未记录'}</dd>
          </div>
        </dl>
      </details>
    </article>
  );
}
