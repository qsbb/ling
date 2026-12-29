import { useEffect, useMemo, useRef, useState } from 'react';
import { explainError, type ExplainedError } from '../../errors';
import {
  coreOriginLabel,
  formatAbsoluteTime,
  scopeLabel,
  type MemoryHandlers,
  type SectionState,
} from '../../memory/memoryHelpers';
import type { CoreMemoryItem, CoreMemoryListResponse } from '../../types';
import { AlertIcon, PencilIcon, RefreshIcon } from '../Icons';
import { InlineError, LoadingLines, SectionError } from './MemoryFeedback';

export interface CoreMemorySectionProps {
  state: SectionState<CoreMemoryListResponse>;
  handlers: MemoryHandlers;
  onReload: () => void;
}

const EMPTY_CORE_FORM = { label: '', text: '', priority: '100', scope: 'private' as const };

export function CoreMemorySection({
  state,
  handlers,
  onReload,
}: CoreMemorySectionProps): React.ReactElement {
  const items = state.data?.items ?? [];
  const limit = state.data?.limit;
  const budget = state.data?.char_budget;
  const tooLarge = (label: string, text: string) =>
    budget != null && Array.from(label).length + Array.from(text).length + '- [] '.length > budget;
  const [form, setForm] = useState<{
    label: string;
    text: string;
    priority: string;
    scope: 'private' | 'group' | 'global';
  }>(EMPTY_CORE_FORM);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const editorRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (editorOpen) editorRef.current?.focus();
  }, [editorOpen, editingId]);

  const trimmedLabel = form.label.trim();
  const conflict = useMemo(
    () => items.find((item) => item.label === trimmedLabel) ?? null,
    [items, trimmedLabel],
  );
  const atLimit = limit != null && limit > 0 && items.length >= limit;
  const blockedByLimit = atLimit && !conflict;
  const invalidSize = Array.from(trimmedLabel).length > 64 || Array.from(form.text.trim()).length > 2000;
  const canSubmit =
    !invalidSize && trimmedLabel.length > 0 &&
    form.text.trim().length > 0 &&
    !pending &&
    !blockedByLimit &&
    state.status === 'ok';

  const resetForm = () => {
    setForm(EMPTY_CORE_FORM);
    setEditingId(null);
    setEditorOpen(false);
  };

  const startEdit = (item: CoreMemoryItem) => {
    setForm({
      label: item.label,
      text: item.text,
      priority: String(item.priority),
      scope: item.scope === 'group' || item.scope === 'global' ? item.scope : 'private',
    });
    setEditingId(item.core_id);
    setError(null);
    setEditorOpen(true);
  };

  const submit = async () => {
    if (!canSubmit) return;
    setPending(true);
    setError(null);
    try {
      const parsed = Number(form.priority);
      const priority = Number.isFinite(parsed) ? Math.min(999, Math.max(1, Math.round(parsed))) : 100;
      await handlers.saveCore(
        { label: trimmedLabel, text: form.text.trim(), priority, scope: form.scope },
        { overwrote: conflict !== null },
      );
      resetForm();
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setPending(false);
    }
  };

  const remove = async (item: CoreMemoryItem) => {
    setPending(true);
    setError(null);
    try {
      await handlers.deleteCore(item);
      setConfirmDeleteId(null);
      if (editingId === item.core_id) resetForm();
    } catch (cause) {
      setError(explainError(cause));
    } finally {
      setPending(false);
    }
  };

  return (
    <section className="panel mem-section" aria-labelledby="mem-core-title" data-testid="mem-core">
      <header className="mem-core-head">
        <div>
          <h2 id="mem-core-title">核心记忆</h2>
          <p>适合放称呼、约定等希望她经常记得的事。</p>
        </div>
        <div className="mem-core-head__actions">
          {state.status === 'ok' ? (
            <>
              <span className="mem-muted" data-testid="mem-core-count">
                {items.length}{limit != null && limit > 0 ? ' / ' + limit : ''} 条
              </span>
              <button type="button" className="ghost-button" onClick={onReload} aria-label="刷新核心记忆">
                <RefreshIcon size={15} />
              </button>
              <button
                type="button"
                className="button button--primary"
                aria-expanded={editorOpen && !editingId}
                disabled={atLimit || pending}
                onClick={() => {
                  if (editorOpen && !editingId) {
                    resetForm();
                    return;
                  }
                  setForm(EMPTY_CORE_FORM);
                  setEditingId(null);
                  setError(null);
                  setEditorOpen(true);
                }}
              >
                添加条目
              </button>
            </>
          ) : null}
        </div>
      </header>
      <details className="mem-core-rules">
        <summary>什么时候会用到这些条目？</summary>
        <p>
          核心记忆无需检索，按优先级选取。群聊里只使用「群聊」或「全局」条目。完全隔离时不使用核心记忆。
          {budget == null
            ? '这一轮能带入多少，取决于所选模型的可用上下文。'
            : <>本轮最多 {budget} 字符，放不下的条目会整条跳过。</>}
        </p>
        <p>保存同名标签会覆盖原条目。删除是软删除，停用后原文仍保留，页面没有恢复入口。</p>
      </details>
      {atLimit ? <p className="mem-note">已达 {limit} 条上限，可编辑或停用已有条目。</p> : null}

      {state.status === 'loading' ? <LoadingLines label="正在读取核心记忆…" /> : null}

      {state.status === 'error' ? (
        <SectionError title="核心记忆" resource="core" error={state.error} onRetry={onReload} />
      ) : null}

      {state.status === 'ok' && items.length === 0 ? (
        <p className="mem-empty" data-testid="mem-core-empty">
          还没有核心记忆。可以先写一条「称呼」或「边界」，比如标签填「称呼」、内容填「叫我小林」。
        </p>
      ) : null}

      {editorOpen && state.status === 'ok' ? (
        <div className="mem-core-form" data-testid="mem-core-form">
          <h3 className="mem-core-form__title">
            {editingId ? '编辑 / 覆盖核心记忆' : '新增核心记忆'}
            {atLimit ? <span className="mem-badge mem-badge--warn">已满 {limit} 条</span> : null}
          </h3>

          {editingId ? (
            <p className="mem-note">更换标签会新建另一条记忆，不会重命名原条目。</p>
          ) : null}

          <div className="mem-core-form__grid">
            <label className="mem-field">
              <span>标签（同名覆盖）</span>
              <input
                ref={editorRef}
                type="text"
                value={form.label}
                placeholder="例如 称呼 / 边界 / 重要约定"
                onChange={(event) => setForm((current) => ({ ...current, label: event.target.value }))}
              />
            </label>
            <label className="mem-field">
              <span>优先级（1..999，越小越靠前）</span>
              <input
                type="number"
                min={1}
                max={999}
                step={1}
                value={form.priority}
                onChange={(event) => setForm((current) => ({ ...current, priority: event.target.value }))}
              />
            </label>
            <label className="mem-field">
              <span>作用域</span>
              <select
                value={form.scope}
                onChange={(event) =>
                  setForm((current) => ({
                    ...current,
                    scope:
                      event.target.value === 'group'
                        ? 'group'
                        : event.target.value === 'global'
                          ? 'global'
                          : 'private',
                  }))
                }
              >
                <option value="private">私聊</option>
                <option value="group">群聊</option>
                <option value="global">全局</option>
              </select>
            </label>
          </div>

          <label className="mem-field mem-field--wide">
            <span>内容（1..2000 字）</span>
            <textarea
              value={form.text}
              rows={3}
              placeholder="一句她每轮都该记得的话"
              onChange={(event) => setForm((current) => ({ ...current, text: event.target.value }))}
            />
          </label>

          {invalidSize ? (
            <p className="mem-note mem-note--warn" role="status">标签最多 64 字，内容最多 2000 字。请缩短后保存。</p>
          ) : tooLarge(trimmedLabel, form.text.trim()) ? (
            <p className="mem-note mem-note--warn" role="status">
              含标签和格式已超过 {budget} 字符。可以保存，整条无法放进每轮的核心记忆。
            </p>
          ) : null}
          {conflict ? (
            <p className="mem-note mem-note--warn" role="status" data-testid="mem-core-overwrite-warning">
              同名标签「{conflict.label}」已存在：保存会<strong>覆盖</strong>它的内容
              （不会新增第二条），创建时间保持 {formatAbsoluteTime(conflict.created_at)}，
              更新时间和内容会变。
            </p>
          ) : null}

          <InlineError error={error} resource="core" />

          <div className="mem-form-actions">
            <button
              type="button"
              className="button button--primary mem-action"
              disabled={!canSubmit}
              onClick={() => void submit()}
            >
              {pending ? '保存中…' : conflict ? '保存并覆盖' : '保存核心记忆'}
            </button>
            <button
              type="button"
              className="button button--small mem-action"
              onClick={resetForm}
              disabled={pending}
            >
              取消
            </button>
          </div>
        </div>
      ) : null}

      {state.status === 'ok' && items.length > 0 ? (
        <ul className="mem-core-list" data-testid="mem-core-list">
          {items.map((item) => (
            <li key={item.core_id} className="mem-core-item" data-core-id={item.core_id}>
              <div className="mem-core-item__head">
                <span className="mem-core-item__label">{item.label}</span>
                <span className="mem-core-item__meta">
                  优先级 {item.priority} · {scopeLabel(item.scope)} · 来源 {coreOriginLabel(item.origin_kind)}
                </span>
              </div>
              <p className="mem-core-item__text">{item.text}</p>
              {tooLarge(item.label, item.text) && (
                <p className="mem-note mem-note--warn">这条已超过 {budget} 字符的单轮预算，无法作为核心记忆带入。</p>
              )}
              <p className="mem-core-item__time">
                创建 <time dateTime={item.created_at ?? undefined}>{formatAbsoluteTime(item.created_at)}</time>
                {' · '}更新{' '}
                <time dateTime={item.updated_at ?? undefined}>{formatAbsoluteTime(item.updated_at)}</time>
              </p>
              <div className="mem-core-item__actions">
                {item.source_memory_id ? null : (
                  <button
                    type="button"
                    className="button button--small mem-action"
                    disabled={pending}
                    onClick={() => startEdit(item)}
                  >
                    <PencilIcon size={13} /> 编辑
                  </button>
                )}
                <button
                  type="button"
                  className="button button--small mem-action mem-action--danger"
                  aria-expanded={confirmDeleteId === item.core_id}
                  disabled={pending}
                  onClick={() => {
                    setError(null);
                    setConfirmDeleteId(confirmDeleteId === item.core_id ? null : item.core_id);
                  }}
                >
                  停用…
                </button>
              </div>
              {confirmDeleteId === item.core_id ? (
                <div className="mem-confirm" role="group" aria-label={`停用核心记忆 ${item.label}`}>
                  <p className="mem-confirm__title">
                    <AlertIcon size={13} /> 确认停用核心记忆「{item.label}」？
                  </p>
                  <p className="mem-confirm__body">
                    这是<strong>软删除</strong>：停用后不再带入对话，系统内部仍会保留原文记录。
                    <strong>页面没有恢复入口</strong>，如需恢复可重新保存一条同名标签的条目。
                  </p>
                  <InlineError error={error} resource="core" />
                  <div className="mem-confirm__actions">
                    <button
                      type="button"
                      className="button button--small mem-action mem-action--danger"
                      disabled={pending}
                      onClick={() => void remove(item)}
                    >
                      {pending ? '停用中…' : '确认停用'}
                    </button>
                    <button
                      type="button"
                      className="button button--small"
                      disabled={pending}
                      onClick={() => setConfirmDeleteId(null)}
                    >
                      取消
                    </button>
                  </div>
                </div>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
