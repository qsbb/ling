import { GroupAdvice, GroupLinks } from './GroupAdvice';
import { ChoiceRow, EditorPane, SwitchRow } from './EditorControls';
/**
 * 对话设置「群聊」中的分群设置（QQ Phase 3，后端 `/v1/group-culture/*`）。
 *
 * 本群背景按接收窗口独立保存。跟读、戳一戳与词条管理仍使用旧群设置。
 * - **群黑话与梗**：「自动学习黑话」「允许共同群友跨群带出本群梗」两个开关，
 *   以及词条列表。开关类改动（群开关、词条可见性、启停）点了就存：先改界面，
 *   失败再回滚并报错。
 *
 * 词条按「群 + 归一化后的词条」upsert（后端没有按 id 更新的接口），所以：
 * 编辑时词条本身不能改（改名 = 删掉再新增）；新增同名词条会覆盖旧的，前端先拦下。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import {
  POKE_OPTIONS,
  SOURCE_LABELS,
  VISIBILITY_LABELS,
  crossGroupEffective,
  jargonInputFrom,
  nextVisibility,
  normalizeCulture,
  normalizeTerm,
  personalityDraftFrom,
  personalityPatch,
  type PersonalityDraft,
} from '../groupCulture';
import type {
  GroupCultureSettings,
  GroupCultureSettingsPatch,
  GroupJargonItem,
  GroupJargonVisibility,
} from '../types';
import { PencilIcon, PlusIcon, RefreshIcon } from './Icons';
import '../group-culture.css';

function ErrorBanner({ error, onRetry }: { error: ExplainedError; onRetry?: (() => void) | undefined }) {
  return (
    <div className="banner banner--error gc__banner" role="alert">
      <div>
        <strong>{error.reason}</strong>
        {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
      </div>
      {onRetry ? (
        <button type="button" className="button button--small" onClick={onRetry}>
          <RefreshIcon /> 重试
        </button>
      ) : null}
    </div>
  );
}

export function groupLabel(groupId: string): string {
  return `群 ${groupId}`;
}

/* ------------------------------------------------------------ 外壳：群列表 + 选择器 */

interface GroupCultureProps {
  active: 'interaction' | 'terms' | null;
  pending?: boolean;
  onInteractionChange?: (dirty: boolean) => void;
  onTermsChange?: (dirty: boolean) => void;
}

export function GroupCulturePanel({ active, pending, onInteractionChange, onTermsChange }: GroupCultureProps): React.ReactElement {
  const [groups, setGroups] = useState<GroupCultureSettings[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [selectedId, setSelectedId] = useState('');
  useEffect(() => {
    onInteractionChange?.(false);
    onTermsChange?.(false);
  }, [selectedId, onInteractionChange, onTermsChange]);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const list = (await api.listGroupCultures(signal)).map(normalizeCulture);
      if (signal?.aborted) return;
      setGroups(list);
      setSelectedId((current) =>
        current && list.some((g) => g.group_id === current) ? current : list[0]?.group_id ?? '',
      );
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const group = useMemo(() => groups.find((g) => g.group_id === selectedId) ?? null, [groups, selectedId]);
  const warnOnSwitch = pending && groups.length > 1;
  // 两个分区共用同一份群设置。只回填本次提交的键，避免晚到的回执覆盖另一次独立操作。
  const patchSettings = useCallback(
    async (groupId: string, patch: GroupCultureSettingsPatch): Promise<ExplainedError | null> => {
      try {
        const saved = normalizeCulture(await api.updateGroupCultureSettings(groupId, patch));
        const confirmed = Object.fromEntries(Object.keys(patch).map(key =>
          [key, saved[key as keyof GroupCultureSettingsPatch]]));
        setGroups(current => current.map(item => item.group_id === groupId
          ? { ...item, ...confirmed, updated_at: saved.updated_at } : item));
        return null;
      } catch (err) {
        return explainError(err);
      }
    }, [],
  );

  return (
    <section className="gc editor-panel" data-testid="group-culture-panel" aria-labelledby="gc-picker-title">
      <div className="gc-picker">
        <h2 id="gc-picker-title">{active === 'terms' ? '群黑话与梗' : '群互动'}</h2>
        {groups.length > 0 && (
          <select aria-label="当前群" aria-describedby={warnOnSwitch ? 'gc-switch-note' : undefined}
            value={selectedId} data-testid="group-culture-select"
            onChange={e => setSelectedId(e.target.value)}>
            {groups.map(g => (
              <option key={g.group_id} value={g.group_id}>{groupLabel(g.group_id)}{g.updated_at ? '' : '（默认设置）'}</option>
            ))}
          </select>
        )}
      </div>
      {warnOnSwitch && <small className="group-switch-note" id="gc-switch-note">切换群会舍弃本群未保存的修改。</small>}
      <div>
        {error ? <ErrorBanner error={error} onRetry={() => void load()} /> : null}
        {loading && groups.length === 0 ? <p className="page__hint">正在读取 QQ 群…</p> : null}
        {!loading && !error && groups.length === 0 ? (
          <div className="gc__empty" data-testid="group-culture-no-groups">
            还没有可管理的 QQ 群。她加入群并收到群消息后，群会出现在这里。
          </div>
        ) : null}
      </div>
      {group && (
        <React.Fragment key={group.group_id}>
          <EditorPane active={active === 'interaction'}>
            <GroupPersonalityCard group={group} onPatch={patchSettings} onDirtyChange={onInteractionChange} />
          </EditorPane>
          <EditorPane active={active === 'terms'}>
            <GroupJargonManager group={group} onPatch={patchSettings} onDirtyChange={onTermsChange} />
          </EditorPane>
        </React.Fragment>
      )}
    </section>
  );
}

type PatchFn = (groupId: string, patch: GroupCultureSettingsPatch) => Promise<ExplainedError | null>;

/* ------------------------------------------------------------ 群聊性格 */

interface GroupEditorProps {
  group: GroupCultureSettings;
  onPatch: PatchFn;
  onDirtyChange?: (dirty: boolean) => void;
}

function GroupPersonalityCard({ group, onPatch, onDirtyChange }: GroupEditorProps) {
  // 只保存本地修改。切群后重新打开时同一群的旧请求可能刚好返回。
  const [edited, setEdited] = useState<PersonalityDraft | null>(null);
  const draft = edited ?? personalityDraftFrom(group);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const accounts = group.accounts ?? [];
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const trackAdvice = useCallback((id: string, dirty: boolean) => {
    setPending(current => ({ ...current, [id]: dirty }));
  }, []);
  const patch = personalityPatch(group, draft);
  const dirty = Object.keys(patch).length > 0;
  const hasDraft = dirty || accounts.some(account => pending[account.session_id]);
  useEffect(() => { onDirtyChange?.(hasDraft); }, [hasDraft, onDirtyChange]);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!dirty || saving) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    const failure = await onPatch(group.group_id, patch);
    setSaving(false);
    if (failure) {
      setError(failure);
      return;
    }
    setEdited(null);
    setNotice('群互动偏好已保存。');
  }

  const update = (next: Partial<PersonalityDraft>) => {
    setNotice(null);
    setError(null);
    const updated = { ...draft, ...next };
    setEdited(Object.keys(personalityPatch(group, updated)).length ? updated : null);
  };

  return (
    <div data-testid="group-personality-card">
      {accounts.map(account => (
        <div key={account.session_id + ':' + account.instance_id} className="group-account" role="group" aria-label={'账号 ' + account.instance_id}>
          <GroupAdvice sessionId={account.session_id} instanceId={account.instance_id} onDirtyChange={trackAdvice} />
          {accounts.length > 1 && <GroupLinks sessionId={account.session_id} />}
        </div>
      ))}
      {!accounts.length && <p className="panel__note">确认接收账号后可给本群补充背景。</p>}
      <form className="gc-personality" onSubmit={e => void save(e)}>
        {group.activity_level !== 0.5 && (
          <div className="gc-legacy">
            <span>旧版活跃度为 {Math.round(group.activity_level * 100)}，未填写背景时仍作为用户建议。</span>
            <button type="button" className="button button--small" disabled={saving || draft.activity === 50}
              onClick={() => update({ activity: 50 })}>{draft.activity === 50 ? '保存后移除' : '移除旧建议'}</button>
          </div>
        )}
        <ChoiceRow label="跟读群消息" options={['不允许', '允许']} value={draft.repeat !== 0} disabled={saving}
          onChange={next => update({ repeat: next ? personalityDraftFrom(group).repeat || 20 : 0 })} />
        <ChoiceRow label="回应戳一戳" options={['不允许', '允许']} value={draft.poke !== 'ignore'} disabled={saving}
          onChange={next => update({ poke: !next ? 'ignore' : group.poke_preference === 'ignore' ? 'auto' : group.poke_preference })} />
        {(draft.poke === 'poke_back' || draft.poke === 'banter') && (
          <div className="gc-legacy">
            <span>{POKE_OPTIONS.find(o => o.value === draft.poke)?.hint}</span>
            <button type="button" className="button button--small" disabled={saving}
              onClick={() => update({ poke: 'auto' })}>移除戳一戳建议</button>
          </div>
        )}
        {error && <ErrorBanner error={error} />}
        {notice && <small role="status">{notice}</small>}
        {(dirty || saving) && (
          <div className="group-actions">
            <button type="button" className="button" disabled={saving}
              onClick={() => update(personalityDraftFrom(group))}>撤销改动</button>
            <button type="submit" className="button button--primary" disabled={saving} data-testid="group-personality-save">
              {saving ? '保存中…' : '保存互动偏好'}
            </button>
          </div>
        )}
      </form>
      {accounts.length === 1 && <GroupLinks sessionId={accounts[0]!.session_id} />}
    </div>
  );
}

/* ------------------------------------------------------------ 群黑话与梗 */

interface JargonDraft {
  /** 编辑已有词条时为它的 id；词条名此时只读。 */
  editingId: string | null;
  term: string;
  meaning: string;
  usage_example: string;
  tone: string;
  visibility: GroupJargonVisibility;
}

const EMPTY_DRAFT: JargonDraft = {
  editingId: null,
  term: '',
  meaning: '',
  usage_example: '',
  tone: '',
  visibility: 'group_only',
};

/** 与后端 `JargonInput` 的长度上限一致。 */
export const MAX_TERM_CHARS = 96;
export const MAX_MEANING_CHARS = 400;
export const MAX_EXAMPLE_CHARS = 240;
export const MAX_TONE_CHARS = 48;

function GroupJargonManager({ group, onPatch, onDirtyChange }: GroupEditorProps) {
  const groupId = group.group_id;
  const [items, setItems] = useState<GroupJargonItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<ExplainedError | null>(null);
  const [actionError, setActionError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [draft, setDraft] = useState<JargonDraft | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<string | null>(null);
  /** 卸载后（切群会换 key 重挂）晚到的响应不再写状态。 */
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  const hasDraft = draft !== null;
  useEffect(() => { onDirtyChange?.(hasDraft); }, [hasDraft, onDirtyChange]);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setLoadError(null);
    try {
      const list = await api.listGroupJargon(groupId, signal);
      if (!signal?.aborted) setItems(list);
    } catch (err) {
      if (!signal?.aborted) setLoadError(explainError(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [groupId]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const [optimistic, setOptimistic] = useState<GroupCultureSettingsPatch>({});
  const exportAllowed = optimistic.allow_cross_group_export ?? group.allow_cross_group_export;

  async function toggleSetting(key: 'jargon_learning_enabled' | 'allow_cross_group_export', value: boolean) {
    setActionError(null);
    setNotice(null);
    setBusyKey(key);
    setOptimistic({ [key]: value });
    const failure = await onPatch(groupId, { [key]: value });
    if (!alive.current) return;
    setOptimistic({});
    setBusyKey(null);
    if (failure) setActionError(failure);
    else setNotice('群设置已保存。');
  }

  async function patchItem(
    item: GroupJargonItem,
    change: Partial<Pick<GroupJargonItem, 'visibility' | 'enabled'>>,
    key: string,
  ) {
    setActionError(null);
    setNotice(null);
    setBusyKey(key);
    setItems((current) => current.map((x) => (x.id === item.id ? { ...x, ...change } : x)));
    try {
      const saved = await api.saveGroupJargon(groupId, jargonInputFrom(item, change));
      if (!alive.current) return;
      setItems((current) => current.map((x) => (x.id === item.id ? saved : x)));
    } catch (err) {
      if (!alive.current) return;
      setItems((current) => current.map((x) => (x.id === item.id ? item : x)));
      setActionError(explainError(err));
    } finally {
      if (alive.current) setBusyKey(null);
    }
  }

  async function submitDraft(event: FormEvent) {
    event.preventDefault();
    if (!draft || busyKey) return;
    const term = draft.term.trim();
    const meaning = draft.meaning.trim();
    if (!term) {
      setFormError('词条不能为空。');
      return;
    }
    if (!meaning) {
      setFormError('请写一句释义：她要知道这个梗是什么意思才会用。');
      return;
    }
    const existing = draft.editingId ? items.find((x) => x.id === draft.editingId) : undefined;
    if (!draft.editingId) {
      const key = normalizeTerm(term);
      const duplicate = items.find((x) => normalizeTerm(x.term) === key);
      if (duplicate) {
        setFormError(`本群已经有「${duplicate.term}」这个词条了，直接编辑它即可。`);
        return;
      }
    }
    setFormError(null);
    setActionError(null);
    setBusyKey('form');
    try {
      const saved = await api.saveGroupJargon(groupId, {
        term: existing?.term ?? term,
        meaning,
        usage_example: draft.usage_example.trim(),
        tone: draft.tone.trim(),
        visibility: draft.visibility,
        enabled: existing?.enabled ?? true,
        ...(existing ? { weight: existing.weight } : {}),
      });
      if (!alive.current) return;
      setItems((current) => {
        const rest = current.filter((x) => x.id !== saved.id);
        return [...rest, saved].sort((a, b) => a.term.localeCompare(b.term));
      });
      setDraft(null);
      setNotice(existing ? `已更新「${saved.term}」。` : `已添加「${saved.term}」。`);
    } catch (err) {
      if (alive.current) setFormError(explainError(err).reason);
    } finally {
      if (alive.current) setBusyKey(null);
    }
  }

  async function confirmDelete(item: GroupJargonItem) {
    setActionError(null);
    setNotice(null);
    setBusyKey(`delete:${item.id}`);
    try {
      await api.deleteGroupJargon(groupId, item.id);
      if (!alive.current) return;
      setItems((current) => current.filter((x) => x.id !== item.id));
      if (draft?.editingId === item.id) setDraft(null);
      setNotice(`已删除「${item.term}」。`);
    } catch (err) {
      if (alive.current) setActionError(explainError(err));
    } finally {
      if (alive.current) {
        setPendingDelete(null);
        setBusyKey(null);
      }
    }
  }

  const busy = busyKey !== null;

  return (
    <section data-testid="group-jargon-manager" aria-label="群黑话与梗">
      <div className="gc-toolbar__switches">
        <SwitchRow label="自动学习黑话" hint="从群聊中发现并记下新黑话。"
          value={optimistic.jargon_learning_enabled ?? group.jargon_learning_enabled}
          disabled={busy} testId="group-auto-learn-toggle"
          onChange={value => void toggleSetting('jargon_learning_enabled', value)} />
        <SwitchRow label="允许跨群使用本群梗"
          hint="仅限标为「可跨群」的词条。只在和共同群友互动时使用，不透露来源群。"
          value={exportAllowed} disabled={busy} testId="group-cross-export-toggle"
          onChange={value => void toggleSetting('allow_cross_group_export', value)} />
      </div>

      {!exportAllowed ? (
        <p className="gc__hint" data-testid="group-cross-export-off-hint">
          已关闭跨群使用。保留词条原有标记，仅在本群生效。
        </p>
      ) : null}

      {actionError ? <ErrorBanner error={actionError} /> : null}
      {notice ? <div className="banner banner--ok" role="status">{notice}</div> : null}

      <div className="gc-list__bar">
        <span className="panel__count">{loading ? '读取中…' : `${items.length} 条词条`}</span>
        <button
          type="button"
          className="btn"
          data-testid="group-jargon-add"
          disabled={busy || draft !== null || loading || !!loadError}
          onClick={() => {
            setFormError(null);
            setDraft({ ...EMPTY_DRAFT });
          }}
        >
          <PlusIcon /> 新增词条
        </button>
      </div>

      {draft ? (
        <JargonForm
          draft={draft}
          error={formError}
          saving={busy}
          onChange={setDraft}
          onCancel={() => {
            setDraft(null);
            setFormError(null);
          }}
          onSubmit={(e) => void submitDraft(e)}
        />
      ) : null}

      {loadError ? <ErrorBanner error={loadError} onRetry={() => void load()} /> : null}

      {!loading && !loadError && items.length === 0 ? (
        <div className="gc__empty" data-testid="group-jargon-empty">
          这个群还没有记下的黑话。
          {group.jargon_learning_enabled ? '自动学习已开启，聊得多了会慢慢出现。' : '可以手动新增，或打开自动学习。'}
        </div>
      ) : null}

      {items.length > 0 ? (
        <ul className="gc-list" data-testid="group-jargon-list">
          {items.map((item) => {
            const dormant = item.visibility === 'cross_group_ok' && !crossGroupEffective(item, exportAllowed);
            const target = VISIBILITY_LABELS[nextVisibility(item.visibility)];
            const editing = draft?.editingId === item.id;
            return (
              <li
                key={item.id}
                className={`gc-item${item.enabled ? '' : ' gc-item--disabled'}`}
                data-testid={`group-jargon-item-${item.id}`}
              >
                <div className="gc-item__main">
                  <div className="gc-item__head">
                    <strong className="gc-item__term">{item.term}</strong>
                    <span className={`gc-tag gc-tag--${item.source}`} data-testid={`group-jargon-source-${item.id}`}>
                      {SOURCE_LABELS[item.source as keyof typeof SOURCE_LABELS] ?? item.source}
                    </span>
                    <button
                      type="button"
                      className={`gc-pill gc-pill--${item.visibility}${dormant ? ' gc-pill--dormant' : ''}`}
                      data-testid={`group-jargon-visibility-${item.id}`}
                      aria-label={`可见性：${VISIBILITY_LABELS[item.visibility]}，点击切换为${target}`}
                      title={dormant ? (item.enabled ? '本群跨群使用已关闭' : '词条已停用') : `点击切换为「${target}」`}
                      disabled={busy || editing}
                      onClick={() => void patchItem(item, { visibility: nextVisibility(item.visibility) }, `vis:${item.id}`)}
                    >
                      {VISIBILITY_LABELS[item.visibility] ?? item.visibility}
                      {dormant ? <span className="gc-pill__note">（未生效）</span> : null}
                    </button>
                    {item.tone ? <span className="gc-tag">{item.tone}</span> : null}
                  </div>
                  <p className="gc-item__meaning">{item.meaning}</p>
                  {item.usage_example ? <p className="gc-item__example">例：{item.usage_example}</p> : null}
                </div>
                <div className="gc-item__actions">
                  <label className="gc-item__switch" title={item.enabled ? '她会在群里用这个梗' : '已停用：她不会用'}>
                    <input
                      type="checkbox"
                      role="switch"
                      aria-label={'启用「' + item.term + '」'}
                      checked={item.enabled}
                      disabled={busy || editing}
                      data-testid={`group-jargon-enabled-${item.id}`}
                      onChange={(e) => void patchItem(item, { enabled: e.target.checked }, `en:${item.id}`)}
                    />
                    {item.enabled ? '启用' : '停用'}
                  </label>
                  {pendingDelete === item.id ? (
                    <span className="gc-item__confirm">
                      <button
                        type="button"
                        className="btn btn--danger-soft gc-btn-sm"
                        data-testid={`group-jargon-confirm-delete-${item.id}`}
                        disabled={busy || editing}
                        onClick={() => void confirmDelete(item)}
                      >
                        确认删除
                      </button>
                      <button type="button" className="btn btn--ghost gc-btn-sm" disabled={busy || editing} onClick={() => setPendingDelete(null)}>
                        取消
                      </button>
                    </span>
                  ) : (
                    <>
                      <button
                        type="button"
                        className="btn btn--ghost gc-btn-sm"
                        data-testid={`group-jargon-edit-${item.id}`}
                        disabled={busy || draft !== null}
                        onClick={() => {
                          setFormError(null);
                          setDraft({
                            editingId: item.id,
                            term: item.term,
                            meaning: item.meaning,
                            usage_example: item.usage_example ?? '',
                            tone: item.tone ?? '',
                            visibility: item.visibility,
                          });
                        }}
                      >
                        <PencilIcon /> 编辑
                      </button>
                      <button
                        type="button"
                        className="btn btn--ghost gc-btn-sm gc-btn-danger"
                        data-testid={`group-jargon-delete-${item.id}`}
                        disabled={busy || editing}
                        onClick={() => setPendingDelete(item.id)}
                      >
                        删除
                      </button>
                    </>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}

interface JargonFormProps {
  draft: JargonDraft;
  error: string | null;
  saving: boolean;
  onChange: (next: JargonDraft) => void;
  onCancel: () => void;
  onSubmit: (event: FormEvent) => void;
}

function JargonForm({ draft, error, saving, onChange, onCancel, onSubmit }: JargonFormProps) {
  const editing = draft.editingId !== null;
  return (
    <form className="gc-form" data-testid="group-jargon-form" onSubmit={onSubmit}>
      <div className="gc-form__title">{editing ? `编辑「${draft.term}」` : '新增词条'}</div>
      <div className="gc-form__grid">
        <label className="field">
          <span className="field__label">词条{editing ? '（改名请删掉后重新新增）' : ''}</span>
          <input
            className="field__input"
            disabled={saving}
            value={draft.term}
            maxLength={MAX_TERM_CHARS}
            placeholder="例如：典"
            readOnly={editing}
            data-testid="group-jargon-term-input"
            onChange={(e) => onChange({ ...draft, term: e.target.value })}
          />
        </label>
        <label className="field">
          <span className="field__label">可见性</span>
          <select
            className="field__input gc-select"
            disabled={saving}
            value={draft.visibility}
            data-testid="group-jargon-visibility-input"
            onChange={(e) => onChange({ ...draft, visibility: e.target.value as GroupJargonVisibility })}
          >
            <option value="group_only">仅本群</option>
            <option value="cross_group_ok">可跨群</option>
          </select>
        </label>
        <label className="field gc-form__wide">
          <span className="field__label">释义</span>
          <input
            className="field__input"
            disabled={saving}
            value={draft.meaning}
            maxLength={MAX_MEANING_CHARS}
            placeholder="这个梗是什么意思、什么时候用"
            data-testid="group-jargon-meaning-input"
            onChange={(e) => onChange({ ...draft, meaning: e.target.value })}
          />
        </label>
        <label className="field">
          <span className="field__label">例句（可选）</span>
          <input
            className="field__input"
            disabled={saving}
            value={draft.usage_example}
            maxLength={MAX_EXAMPLE_CHARS}
            placeholder="不带群友身份的短例句"
            data-testid="group-jargon-example-input"
            onChange={(e) => onChange({ ...draft, usage_example: e.target.value })}
          />
        </label>
        <label className="field">
          <span className="field__label">语气（可选）</span>
          <input
            className="field__input"
            disabled={saving}
            value={draft.tone}
            maxLength={MAX_TONE_CHARS}
            placeholder="例如：调侃"
            data-testid="group-jargon-tone-input"
            onChange={(e) => onChange({ ...draft, tone: e.target.value })}
          />
        </label>
      </div>
      {error ? (
        <p className="gc-form__error" role="alert" data-testid="group-jargon-form-error">
          {error}
        </p>
      ) : null}
      <div className="panel__actions">
        <button type="submit" className="btn btn--primary" disabled={saving} data-testid="group-jargon-save">
          {saving ? '保存中…' : editing ? '保存修改' : '添加词条'}
        </button>
        <button type="button" className="btn btn--ghost" disabled={saving} onClick={onCancel}>
          取消
        </button>
      </div>
    </form>
  );
}
