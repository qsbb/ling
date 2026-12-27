/**
 * 偷图待审池：OneBot 从白名单群里收集的表情候选，在这里收录 / 忽略 / 拉黑。
 *
 * 后端：`GET /v1/stickers/candidates`、`POST .../{id}/approve|reject`、`POST .../batch`
 * （`ling/api/routes/stickers.py`）。三条约束决定了这里的写法：
 *
 * 1. **列表没有总数**：角标只能靠「拉一页待审核」数出来，拿满一页就显示 `99+`。
 * 2. **就地编辑没有单独的保存接口**：情绪标签 / 梗文案改了只存在本地草稿里，
 *    随「收录」一起作为 `StickerTagOverrides` 提交；卡片上要写明「收录时生效」。
 * 3. **批量收录不接受标签覆盖**：改过标签的候选必须逐条 approve，其余才走 batch。
 *    批量接口逐条独立提交，部分失败要逐张标出来，不能报成整体成功或整体失败。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, ApiError } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { navigate } from '../route';
import {
  DEFAULT_EMOTION_TAGS,
  MAX_CANDIDATE_TAG_LENGTH,
  MAX_CANDIDATE_TEXT_LENGTH,
  draftFromCandidate,
  emotionLabel,
  hasPresetEmotion,
  isPresetEmotion,
  normalizeTags,
  overridesFor,
  parseTagInput,
  type CandidateDraft,
} from '../stickerEmotions';
import type { StickerCandidate, StickerCandidateBatchAction } from '../types';

export type CandidatePoolFilter = 'pending_review' | 'pending_tag' | 'rejected';

/** 每页条数 = 后端 `limit` 上限，也是角标能数到的上限。 */
export const CANDIDATE_PAGE_SIZE = 100;
/** 批量接口单次最多 100 个 id。 */
export const CANDIDATE_BATCH_LIMIT = 100;

export const CANDIDATE_FILTERS: readonly { value: CandidatePoolFilter; label: string }[] = [
  { value: 'pending_review', label: '待审核' },
  { value: 'pending_tag', label: '识别中' },
  { value: 'rejected', label: '已忽略' },
];

/** 待审数量角标：0 / 未知不显示；拿满一页说明可能更多，显示 `99+`。 */
export function formatPendingBadge(count: number | null): string | null {
  if (count === null || count <= 0) return null;
  return count >= CANDIDATE_PAGE_SIZE ? '99+' : String(count);
}

export function candidateName(candidate: StickerCandidate): string {
  const tags = (candidate.emotion_tags ?? []).map(emotionLabel).join(' / ');
  return candidate.caption.trim() || candidate.scene_hint.trim() || tags || '表情';
}

/** 404 / 409 的后端原文更具体（"该表情包已永久拉黑"），比通用文案有用。 */
function moderationError(error: unknown): string {
  if (error instanceof ApiError && (error.status === 404 || error.status === 409) && error.message) {
    return error.message;
  }
  return explainError(error).reason;
}

function chunked<T>(values: readonly T[], size: number): T[][] {
  const out: T[][] = [];
  for (let index = 0; index < values.length; index += size) out.push(values.slice(index, index + size));
  return out;
}

const DONE_TEXT: Record<StickerCandidateBatchAction, (count: number) => string> = {
  approve: (count) => `已收录 ${count} 张，可在「表情图库」里查看。`,
  reject: (count) => `已忽略 ${count} 张。`,
  block: (count) => `已拉黑 ${count} 张，同一张图之后不会再进池。`,
};

const BATCH_CONFIRM = '__batch__';

interface PoolNotice {
  tone: 'ok' | 'warn';
  text: string;
}

export interface StickerCandidatePoolProps {
  onDirtyChange?: (dirty: boolean) => void;
  /** 待审核数量（`null` = 还没读到）。 */
  onPendingCountChange?: (count: number | null) => void;
  /** 有候选被收录进正式图库：调用方据此刷新图库。 */
  onApproved?: () => void;
}

export function StickerCandidatePool({
  onDirtyChange,
  onPendingCountChange,
  onApproved,
}: StickerCandidatePoolProps): React.ReactElement {
  const [filter, setFilter] = useState<CandidatePoolFilter>('pending_review');
  const [items, setItems] = useState<StickerCandidate[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<PoolNotice | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set());
  const [drafts, setDrafts] = useState<Record<string, CandidateDraft & { changed: boolean }>>({});
  const [editingId, setEditingId] = useState<string | null>(null);
  const [busyIds, setBusyIds] = useState<ReadonlySet<string>>(() => new Set());
  const [batchBusy, setBatchBusy] = useState(false);
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [confirmBlock, setConfirmBlock] = useState<string | null>(null);
  const [brokenImages, setBrokenImages] = useState<ReadonlySet<string>>(() => new Set());

  const countRef = useRef(onPendingCountChange);
  countRef.current = onPendingCountChange;
  const approvedRef = useRef(onApproved);
  approvedRef.current = onApproved;

  const refreshPendingCount = useCallback(async () => {
    try {
      const rows = await api.listStickerCandidates({ status: 'pending_review', limit: CANDIDATE_PAGE_SIZE });
      countRef.current?.(rows.length);
    } catch {
      // 角标读不到不影响审核本身；列表区自己会报错。
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setItems([]);
    setSelected(new Set());
    setEditingId(null);
    setRowErrors({});
    setConfirmBlock(null);
    api
      .listStickerCandidates({ status: filter, limit: CANDIDATE_PAGE_SIZE, offset: 0 }, controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return;
        setItems(rows);
        setHasMore(rows.length >= CANDIDATE_PAGE_SIZE);
        if (filter === 'pending_review') countRef.current?.(rows.length);
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setError(explainError(err));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [filter]);

  // 「拉黑」是两步确认：第一下变成「确认拉黑」，4 秒内不点第二下就复原。
  useEffect(() => {
    if (!confirmBlock) return undefined;
    const timer = window.setTimeout(() => setConfirmBlock(null), 4000);
    return () => window.clearTimeout(timer);
  }, [confirmBlock]);

  async function loadMore(): Promise<void> {
    setLoadingMore(true);
    try {
      // 已处理的候选离开了当前筛选，服务端集合同步缩小，所以偏移就是当前条数。
      const rows = await api.listStickerCandidates({
        status: filter,
        limit: CANDIDATE_PAGE_SIZE,
        offset: items.length,
      });
      setItems((prev) => {
        const seen = new Set(prev.map((item) => item.id));
        return [...prev, ...rows.filter((row) => !seen.has(row.id))];
      });
      setHasMore(rows.length >= CANDIDATE_PAGE_SIZE);
    } catch (err) {
      setError(explainError(err));
    } finally {
      setLoadingMore(false);
    }
  }

  /** 成功的移出列表（它们已不属于当前筛选），失败的留下并标出原因。 */
  function settle(succeeded: readonly string[], failures: Record<string, string>): void {
    const done = new Set(succeeded);
    const keep = <V,>(record: Record<string, V>): Record<string, V> =>
      Object.fromEntries(Object.entries(record).filter(([id]) => !done.has(id)));
    setItems((prev) => prev.filter((item) => !done.has(item.id)));
    setSelected((prev) => new Set([...prev].filter((id) => !done.has(id))));
    setDrafts((prev) => keep(prev));
    setRowErrors((prev) => ({ ...keep(prev), ...failures }));
    setEditingId((current) => (current && done.has(current) ? null : current));
  }

  function afterModeration(action: StickerCandidateBatchAction, succeeded: number): void {
    if (succeeded === 0) return;
    if (action === 'approve') approvedRef.current?.();
    void refreshPendingCount();
  }

  async function moderate(candidate: StickerCandidate, action: StickerCandidateBatchAction): Promise<void> {
    const id = candidate.id;
    setBusyIds((prev) => new Set(prev).add(id));
    setRowErrors((prev) => {
      const { [id]: _drop, ...rest } = prev;
      return rest;
    });
    setNotice(null);
    setConfirmBlock(null);
    try {
      if (action === 'approve') {
        await api.approveStickerCandidate(id, overridesFor(candidate, drafts[id]));
      } else {
        await api.rejectStickerCandidate(id, action === 'block');
      }
      settle([id], {});
      setNotice({ tone: 'ok', text: DONE_TEXT[action](1) });
      afterModeration(action, 1);
    } catch (err) {
      setRowErrors((prev) => ({ ...prev, [id]: moderationError(err) }));
    } finally {
      setBusyIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
    }
  }

  async function runBatch(action: StickerCandidateBatchAction): Promise<void> {
    const targets = items.filter((item) => selected.has(item.id));
    if (targets.length === 0) return;
    setBatchBusy(true);
    setNotice(null);
    setConfirmBlock(null);
    const succeeded: string[] = [];
    const failures: Record<string, string> = {};
    let plain = targets;
    if (action === 'approve') {
      // 批量接口不收标签覆盖：改过的逐条提交，才不会把用户的修改悄悄丢掉。
      const edited = targets.filter((item) => overridesFor(item, drafts[item.id]));
      plain = targets.filter((item) => !overridesFor(item, drafts[item.id]));
      for (const item of edited) {
        try {
          await api.approveStickerCandidate(item.id, overridesFor(item, drafts[item.id]));
          succeeded.push(item.id);
        } catch (err) {
          failures[item.id] = moderationError(err);
        }
      }
    }
    for (const chunk of chunked(plain.map((item) => item.id), CANDIDATE_BATCH_LIMIT)) {
      try {
        const result = await api.batchStickerCandidates(action, chunk);
        succeeded.push(...result.items.map((item) => item.id));
        for (const failure of result.errors) {
          failures[failure.id] = failure.message || `处理失败（HTTP ${failure.status_code}）`;
        }
      } catch (err) {
        const reason = moderationError(err);
        for (const id of chunk) failures[id] = reason;
      }
    }
    settle(succeeded, failures);
    const failed = Object.keys(failures).length;
    if (failed === 0) {
      setNotice({ tone: 'ok', text: DONE_TEXT[action](succeeded.length) });
    } else {
      const head = succeeded.length > 0 ? DONE_TEXT[action](succeeded.length) : '';
      setNotice({ tone: 'warn', text: `${head}${failed} 张没有处理成功，原因标在对应卡片上。` });
    }
    setBatchBusy(false);
    afterModeration(action, succeeded.length);
  }

  function toggleSelected(id: string): void {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  const selectedCount = items.filter((item) => selected.has(item.id)).length;
  const allSelected = selectedCount > 0 && selectedCount === items.length;
  const partial = selectedCount > 0 && !allSelected;
  // 筛选只改变可见列表，其他状态下编辑过的候选仍有草稿。
  const hasEdits = Object.values(drafts).some(draft => draft.changed);
  useEffect(() => { onDirtyChange?.(hasEdits); }, [onDirtyChange, hasEdits]);
  const actionsLocked = batchBusy || loading;

  function toggleAll(): void {
    setSelected(allSelected ? new Set() : new Set(items.map((item) => item.id)));
  }

  function updateDraft(candidate: StickerCandidate, draft: CandidateDraft): void {
    const changed = !!overridesFor(candidate, draft);
    setDrafts((prev) => ({ ...prev, [candidate.id]: { ...draft, changed } }));
  }

  function resetDraft(candidate: StickerCandidate): void {
    setDrafts((prev) => {
      const { [candidate.id]: _drop, ...rest } = prev;
      return rest;
    });
  }

  function requestBlock(key: string, run: () => void): void {
    if (confirmBlock === key) run();
    else setConfirmBlock(key);
  }

  const emptyText = useMemo(() => {
    if (filter === 'pending_tag') return '没有正在识别的候选。';
    if (filter === 'rejected') return '没有被忽略的候选。';
    return '待审池是空的。';
  }, [filter]);

  return (
    <section className="panel stk-pool" data-testid="sticker-candidate-pool" aria-label="表情包待审池">
      <h2>表情包待审池</h2>
      <div className="stk-pool__toolbar">
        <div className="stk-pool__filters" role="group" aria-label="候选状态">
          {CANDIDATE_FILTERS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`stk__freq-btn${filter === option.value ? ' stk__freq-btn--active' : ''}`}
              aria-pressed={filter === option.value}
              data-testid={`candidate-filter-${option.value}`}
              disabled={loadingMore}
              onClick={() => setFilter(option.value)}
            >
              {option.label}
            </button>
          ))}
        </div>
        {items.length > 0 ? (
          <label className="stk-pool__select-all">
            <input
              type="checkbox"
              checked={allSelected}
              ref={input => { if (input) input.indeterminate = partial; }}
              disabled={actionsLocked}
              onChange={toggleAll}
              data-testid="candidate-select-all"
            />
            全选本页（{items.length}）
          </label>
        ) : null}
      </div>

      {selectedCount > 0 ? (
        <div className="stk-pool__batch" role="toolbar" aria-label="批量操作" data-testid="candidate-batch-bar">
          <strong className="stk-pool__batch-count">已选 {selectedCount} 张</strong>
          <div className="stk-pool__batch-actions">
            <button
              type="button"
              className="btn btn--primary"
              disabled={batchBusy}
              data-testid="candidate-batch-approve"
              onClick={() => void runBatch('approve')}
            >
              批量收录
            </button>
            {filter !== 'rejected' ? (
              <button
                type="button"
                className="btn"
                disabled={batchBusy}
                data-testid="candidate-batch-reject"
                onClick={() => void runBatch('reject')}
              >
                批量忽略
              </button>
            ) : null}
            <button
              type="button"
              className={`btn stk-btn--danger${confirmBlock === BATCH_CONFIRM ? ' stk-btn--confirm' : ''}`}
              disabled={batchBusy}
              data-testid="candidate-batch-block"
              onClick={() => requestBlock(BATCH_CONFIRM, () => void runBatch('block'))}
            >
              {confirmBlock === BATCH_CONFIRM ? `确认拉黑 ${selectedCount} 张` : '批量拉黑'}
            </button>
            <button
              type="button"
              className="btn btn--ghost"
              disabled={batchBusy}
              onClick={() => setSelected(new Set())}
            >
              取消选择
            </button>
          </div>
          {batchBusy ? <span className="stk-pool__batch-note" role="status">处理中…</span> : null}
        </div>
      ) : null}

      {notice ? (
        <div
          className={notice.tone === 'ok' ? 'stk__notice' : 'stk__notice stk__notice--warn'}
          role="status"
          data-testid="candidate-notice"
        >
          {notice.text}
        </div>
      ) : null}
      {error ? (
        <div className="stk__error" role="alert">
          <strong>{error.reason}</strong>
          {error.hint ? <p>{error.hint}</p> : null}
        </div>
      ) : null}

      {loading ? (
        <div className="stk__empty" role="status">正在读取候选…</div>
      ) : items.length === 0 && !error ? (
        <div className="stk__empty" data-testid="candidate-empty">
          <p className="stk-pool__empty-title">{emptyText}</p>
          {filter === 'pending_review' ? (
            <p className="stk-pool__empty-hint">
              白名单群里反复出现的表情，识别后会出现在这里。
              <button type="button" className="link-button" onClick={() => navigate('/extensions')}>
                去扩展页设置采集
              </button>
            </p>
          ) : null}
        </div>
      ) : (
        <ul className="stk-pool__grid">
          {items.map((candidate) => (
            <CandidateCard
              key={candidate.id}
              candidate={candidate}
              filter={filter}
              draft={drafts[candidate.id]}
              selected={selected.has(candidate.id)}
              editing={editingId === candidate.id}
              busy={busyIds.has(candidate.id) || batchBusy}
              error={rowErrors[candidate.id] ?? null}
              confirmingBlock={confirmBlock === candidate.id}
              imageBroken={brokenImages.has(candidate.id)}
              onToggleSelected={() => toggleSelected(candidate.id)}
              onEdit={() => setEditingId(candidate.id)}
              onCloseEditor={() => setEditingId(null)}
              onDraft={(draft) => updateDraft(candidate, draft)}
              onResetDraft={() => resetDraft(candidate)}
              onApprove={() => void moderate(candidate, 'approve')}
              onReject={() => void moderate(candidate, 'reject')}
              onBlock={() => requestBlock(candidate.id, () => void moderate(candidate, 'block'))}
              onImageError={() => setBrokenImages((prev) => new Set(prev).add(candidate.id))}
            />
          ))}
        </ul>
      )}

      {hasMore && !loading ? (
        <button
          type="button"
          className="btn stk-pool__more"
          disabled={loadingMore}
          onClick={() => void loadMore()}
        >
          {loadingMore ? '读取中…' : '加载更多'}
        </button>
      ) : null}
    </section>
  );
}

interface CandidateCardProps {
  candidate: StickerCandidate;
  filter: CandidatePoolFilter;
  draft: CandidateDraft | undefined;
  selected: boolean;
  editing: boolean;
  busy: boolean;
  error: string | null;
  confirmingBlock: boolean;
  imageBroken: boolean;
  onToggleSelected: () => void;
  onEdit: () => void;
  onCloseEditor: () => void;
  onDraft: (draft: CandidateDraft) => void;
  onResetDraft: () => void;
  onApprove: () => void;
  onReject: () => void;
  onBlock: () => void;
  onImageError: () => void;
}

function CandidateCard({
  candidate,
  filter,
  draft,
  selected,
  editing,
  busy,
  error,
  confirmingBlock,
  imageBroken,
  onToggleSelected,
  onEdit,
  onCloseEditor,
  onDraft,
  onResetDraft,
  onApprove,
  onReject,
  onBlock,
  onImageError,
}: CandidateCardProps): React.ReactElement {
  const current = draft ?? draftFromCandidate(candidate);
  const edited = overridesFor(candidate, draft) !== undefined;
  const name = candidateName(candidate);
  const tags = normalizeTags(current.emotion_tags);
  const awaitingVlm = candidate.status === 'pending_tag' && tags.length === 0 && !edited;
  const confidence =
    typeof candidate.confidence === 'number' ? `${Math.round(candidate.confidence * 100)}%` : null;

  return (
    <li
      className={`stk-cand${selected ? ' stk-cand--selected' : ''}${error ? ' stk-cand--error' : ''}`}
      data-testid={`candidate-card-${candidate.id}`}
    >
      <div className="stk-cand__media">
        <label className="stk-cand__check">
          <input
            type="checkbox"
            checked={selected}
            disabled={busy}
            onChange={onToggleSelected}
            aria-label={`选择 ${name}`}
          />
        </label>
        {confidence ? (
          <span className="stk-cand__confidence" title="视觉模型识别置信度">
            {confidence}
          </span>
        ) : null}
        {imageBroken ? (
          <div className="stk-cand__img stk-cand__img--broken">预览不可用</div>
        ) : (
          <img
            className="stk-cand__img"
            src={api.stickerCandidateImageUrl(candidate.id)}
            alt={name}
            loading="lazy"
            onError={onImageError}
          />
        )}
      </div>

      <div className="stk-cand__body">
        <div className="stk-cand__meta" title={`首次出现 ${candidate.created_at}`}>
          <span>
            来源群 <span className="stk-cand__mono">{candidate.source_group_id || '未知'}</span>
          </span>
          <span>出现 {candidate.seen_count} 次</span>
        </div>

        {editing ? (
          <CandidateEditor
            candidate={candidate}
            draft={current}
            edited={edited}
            onChange={onDraft}
            onReset={onResetDraft}
            onClose={onCloseEditor}
          />
        ) : (
          <button
            type="button"
            className="stk-cand__tags-view"
            onClick={onEdit}
            disabled={busy}
            aria-label={`编辑 ${name} 的情绪标签与梗文案`}
            data-testid={`candidate-edit-${candidate.id}`}
          >
            {awaitingVlm ? (
              <span className="stk-cand__pending">等待视觉模型识别</span>
            ) : (
              <span className="stk-cand__chips">
                {tags.length > 0 ? (
                  tags.map((tag) => (
                    <span
                      key={tag}
                      className={`stk-chip${isPresetEmotion(tag) ? ' stk-chip--emotion' : ''}`}
                    >
                      {emotionLabel(tag)}
                    </span>
                  ))
                ) : (
                  <span className="stk-cand__muted">无情绪标签</span>
                )}
              </span>
            )}
            {current.caption.trim() ? (
              <span className="stk-cand__caption">「{current.caption.trim()}」</span>
            ) : null}
            {current.scene_hint.trim() ? (
              <span className="stk-cand__scene">{current.scene_hint.trim()}</span>
            ) : null}
            <span className="stk-cand__edit-hint" aria-hidden="true">编辑</span>
          </button>
        )}

        {!editing && edited ? (
          <p className="stk-cand__flag" data-testid={`candidate-edited-${candidate.id}`}>
            已修改 · 收录时生效
          </p>
        ) : null}
        {!awaitingVlm && !hasPresetEmotion(tags) ? (
          <p className="stk-cand__warn">未命中情绪分类，收录后她暂时不会主动发这张。</p>
        ) : null}
        {error ? (
          <p className="stk-cand__error" role="alert">
            {error}
          </p>
        ) : null}
      </div>

      <div className="stk-cand__actions">
        <button
          type="button"
          className="btn btn--primary"
          disabled={busy}
          onClick={onApprove}
          data-testid={`candidate-approve-${candidate.id}`}
        >
          收录
        </button>
        {filter !== 'rejected' ? (
          <button
            type="button"
            className="btn"
            disabled={busy}
            onClick={onReject}
            data-testid={`candidate-reject-${candidate.id}`}
          >
            忽略
          </button>
        ) : null}
        <button
          type="button"
          className={`btn stk-btn--danger${confirmingBlock ? ' stk-btn--confirm' : ''}`}
          disabled={busy}
          onClick={onBlock}
          data-testid={`candidate-block-${candidate.id}`}
        >
          {confirmingBlock ? '确认拉黑' : '拉黑'}
        </button>
      </div>
    </li>
  );
}


function CandidateEditor({
  candidate,
  draft,
  edited,
  onChange,
  onReset,
  onClose,
}: {
  candidate: StickerCandidate;
  draft: CandidateDraft;
  edited: boolean;
  onChange: (draft: CandidateDraft) => void;
  onReset: () => void;
  onClose: () => void;
}): React.ReactElement {
  const presets = draft.emotion_tags.filter(isPresetEmotion);
  // 自由标签的输入框需要自己的文本状态：每敲一个逗号就规范化，会把逗号吞掉。
  const [customText, setCustomText] = useState(() =>
    draft.emotion_tags.filter((tag) => !isPresetEmotion(tag)).join('，'),
  );
  const idBase = `candidate-${candidate.id}`;

  function commit(nextPresets: readonly string[], nextCustom: string): void {
    onChange({ ...draft, emotion_tags: normalizeTags([...nextPresets, ...parseTagInput(nextCustom)]) });
  }

  function togglePreset(tag: string): void {
    const next = presets.includes(tag) ? presets.filter((item) => item !== tag) : [...presets, tag];
    commit(next, customText);
  }

  return (
    <div className="stk-cand__editor" data-testid={`candidate-editor-${candidate.id}`}>
      <div className="stk-cand__presets" role="group" aria-label="情绪分类">
        {DEFAULT_EMOTION_TAGS.map((tag) => (
          <button
            key={tag}
            type="button"
            className={`stk-chip stk-chip--toggle${presets.includes(tag) ? ' stk-chip--on' : ''}`}
            aria-pressed={presets.includes(tag)}
            onClick={() => togglePreset(tag)}
          >
            {emotionLabel(tag)}
          </button>
        ))}
      </div>
      <label className="stk-cand__field" htmlFor={`${idBase}-tags`}>
        <span>其他标签</span>
        <input
          id={`${idBase}-tags`}
          className="stk__input"
          value={customText}
          maxLength={MAX_CANDIDATE_TAG_LENGTH * 4}
          placeholder="逗号分隔，例如：摸鱼，震惊"
          onChange={(event) => {
            setCustomText(event.target.value);
            commit(presets, event.target.value);
          }}
        />
      </label>
      <label className="stk-cand__field" htmlFor={`${idBase}-caption`}>
        <span>梗文案</span>
        <textarea
          id={`${idBase}-caption`}
          className="stk__input stk-cand__textarea"
          rows={2}
          value={draft.caption}
          maxLength={MAX_CANDIDATE_TEXT_LENGTH}
          onChange={(event) => onChange({ ...draft, caption: event.target.value })}
        />
      </label>
      <label className="stk-cand__field" htmlFor={`${idBase}-scene`}>
        <span>使用场景</span>
        <input
          id={`${idBase}-scene`}
          className="stk__input"
          value={draft.scene_hint}
          maxLength={MAX_CANDIDATE_TEXT_LENGTH}
          onChange={(event) => onChange({ ...draft, scene_hint: event.target.value })}
        />
      </label>
      <div className="stk-cand__editor-actions">
        <button type="button" className="btn btn--ghost" onClick={onClose}>
          完成
        </button>
        {edited ? (
          <button
            type="button"
            className="btn btn--ghost"
            onClick={() => {
              setCustomText(
                normalizeTags(candidate.emotion_tags ?? [])
                  .filter((tag) => !isPresetEmotion(tag))
                  .join('，'),
              );
              onReset();
            }}
          >
            还原识别结果
          </button>
        ) : null}
        <span className="stk-cand__editor-note">改动在点「收录」时提交</span>
      </div>
    </div>
  );
}
