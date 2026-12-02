/**
 * 人设页「对话与主动性」tab 下的群聊部分（QQ Phase 3，后端 `/v1/group-culture/*`）。
 *
 * 后端把**群聊性格**（活跃度 / 复读意愿 / 戳一戳偏好）和**黑话开关**存在同一份
 * 「群设置」里，按群各一份。所以这里只有一个 QQ 群选择器，放在最上面；
 * 下面两张卡片都作用于当前所选的群：
 *
 * - **群聊性格**：滑块拖动时不发请求，点「保存」才 PATCH 改了的键。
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
  activityLabel,
  crossGroupEffective,
  jargonInputFrom,
  nextVisibility,
  normalizeCulture,
  normalizeTerm,
  personalityDraftFrom,
  personalityPatch,
  repeatLabel,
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

export function GroupCulturePanel(): React.ReactElement {
  const [groups, setGroups] = useState<GroupCultureSettings[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [selectedId, setSelectedId] = useState('');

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
  /** 回滚用的「改之前」要在发请求前同步拿到：setState 的 updater 可能延后执行。 */
  const groupsRef = useRef(groups);
  groupsRef.current = groups;

  /**
   * 设置的唯一写入口：两张卡片都经过这里。先乐观更新，失败回滚。
   * 返回是否成功，调用方据此决定要不要提示「已保存」。
   */
  const patchSettings = useCallback(
    async (groupId: string, patch: GroupCultureSettingsPatch): Promise<ExplainedError | null> => {
      const before = groupsRef.current.find((g) => g.group_id === groupId);
      if (before) {
        const optimistic = { ...before, ...patch };
        groupsRef.current = groupsRef.current.map((g) => (g.group_id === groupId ? optimistic : g));
        setGroups(groupsRef.current);
      }
      try {
        const saved = normalizeCulture(await api.updateGroupCultureSettings(groupId, patch));
        setGroups((current) => current.map((g) => (g.group_id === groupId ? saved : g)));
        return null;
      } catch (err) {
        if (before) setGroups((current) => current.map((g) => (g.group_id === groupId ? before : g)));
        return explainError(err);
      }
    },
    [],
  );

  return (
    <div className="gc" data-testid="group-culture-panel">
      <section className="panel gc-card gc-picker" aria-labelledby="gc-picker-title">
        <div className="gc-picker__row">
          <div className="gc-picker__text">
            <h2 id="gc-picker-title">QQ 群聊</h2>
            <p className="panel__note">群聊性格和黑话都按群分开设置。</p>
          </div>
          {groups.length > 0 ? (
            <label className="field gc-picker__select">
              <span className="field__label">当前群</span>
              <select
                className="field__input gc-select"
                value={selectedId}
                data-testid="group-culture-select"
                onChange={(e) => setSelectedId(e.target.value)}
              >
                {groups.map((g) => (
                  <option key={g.group_id} value={g.group_id}>
                    {groupLabel(g.group_id)}
                    {g.updated_at ? '' : '（默认设置）'}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
        </div>
        {error ? <ErrorBanner error={error} onRetry={() => void load()} /> : null}
        {loading && groups.length === 0 ? <p className="page__hint">正在读取 QQ 群…</p> : null}
        {!loading && !error && groups.length === 0 ? (
          <div className="gc__empty" data-testid="group-culture-no-groups">
            还没有可管理的 QQ 群。她加入群并收到群消息后，群会出现在这里。
          </div>
        ) : null}
      </section>

      {group ? (
        <>
          <GroupPersonalityCard key={`p:${group.group_id}`} group={group} onPatch={patchSettings} />
          <GroupJargonManager key={`j:${group.group_id}`} group={group} onPatch={patchSettings} />
        </>
      ) : null}
    </div>
  );
}

type PatchFn = (groupId: string, patch: GroupCultureSettingsPatch) => Promise<ExplainedError | null>;

/* ------------------------------------------------------------ 群聊性格 */

export function GroupPersonalityCard({ group, onPatch }: { group: GroupCultureSettings; onPatch: PatchFn }) {
  const [draft, setDraft] = useState<PersonalityDraft>(() => personalityDraftFrom(group));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const patch = personalityPatch(group, draft);
  const dirty = Object.keys(patch).length > 0;

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!dirty) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    const failure = await onPatch(group.group_id, patch);
    setSaving(false);
    if (failure) {
      setError(failure);
      return;
    }
    setNotice('群聊性格已保存。');
  }

  const update = (next: Partial<PersonalityDraft>) => {
    setNotice(null);
    setDraft((current) => ({ ...current, ...next }));
  };

  return (
    <section className="panel gc-card" data-testid="group-personality-card" aria-labelledby="gc-personality-title">
      <div className="panel__head">
        <div>
          <h2 id="gc-personality-title">群聊性格</h2>
          <p className="panel__note">她在{groupLabel(group.group_id)}里是什么样的人。被 @ 时总会回；安静时段和群聊轮次额度照常生效。</p>
        </div>
      </div>

      {error ? <ErrorBanner error={error} /> : null}
      {notice ? <div className="banner banner--ok" role="status">{notice}</div> : null}

      <form className="gc-personality" onSubmit={(e) => void save(e)}>
        <div className="gc-slider">
          <label className="gc-slider__label" htmlFor="gc-activity">
            群聊活跃度 <span className="gc-slider__value">{draft.activity}</span>
          </label>
          <div className="gc-slider__track">
            <span className="gc-slider__end">潜水型</span>
            <input
              id="gc-activity"
              type="range"
              min={0}
              max={100}
              step={5}
              value={draft.activity}
              data-testid="group-activity-slider"
              aria-valuetext={`${draft.activity}，${activityLabel(draft.activity)}`}
              onChange={(e) => update({ activity: Number(e.target.value) })}
            />
            <span className="gc-slider__end">话痨型</span>
          </div>
          <p className="gc-slider__hint">{activityLabel(draft.activity)}</p>
        </div>

        <div className="gc-slider">
          <label className="gc-slider__label" htmlFor="gc-repeat">
            复读机意愿 <span className="gc-slider__value">{draft.repeat}</span>
          </label>
          <div className="gc-slider__track">
            <span className="gc-slider__end">从不</span>
            <input
              id="gc-repeat"
              type="range"
              min={0}
              max={100}
              step={5}
              value={draft.repeat}
              data-testid="group-repeat-slider"
              aria-valuetext={`${draft.repeat}，${repeatLabel(draft.repeat)}`}
              onChange={(e) => update({ repeat: Number(e.target.value) })}
            />
            <span className="gc-slider__end">见就跟</span>
          </div>
          <p className="gc-slider__hint">{repeatLabel(draft.repeat)}</p>
        </div>

        <fieldset className="gc-poke">
          <legend className="gc-slider__label">被戳一戳时</legend>
          <div className="gc-segment" role="radiogroup" aria-label="被戳一戳偏好">
            {POKE_OPTIONS.map((opt) => {
              const active = draft.poke === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  title={opt.hint}
                  data-testid={`group-poke-${opt.value}`}
                  className={`gc-segment__btn${active ? ' gc-segment__btn--active' : ''}`}
                  onClick={() => update({ poke: opt.value })}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
          <p className="gc-slider__hint">{POKE_OPTIONS.find((o) => o.value === draft.poke)?.hint}</p>
        </fieldset>

        <div className="panel__actions">
          <button
            type="submit"
            className="btn btn--primary"
            disabled={!dirty || saving}
            data-testid="group-personality-save"
          >
            {saving ? '保存中…' : '保存群聊性格'}
          </button>
          {dirty ? (
            <button
              type="button"
              className="btn btn--ghost"
              disabled={saving}
              onClick={() => setDraft(personalityDraftFrom(group))}
            >
              撤销改动
            </button>
          ) : null}
        </div>
      </form>
    </section>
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

export function GroupJargonManager({ group, onPatch }: { group: GroupCultureSettings; onPatch: PatchFn }) {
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
  useEffect(() => () => {
    alive.current = false;
  }, []);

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

  const exportAllowed = group.allow_cross_group_export;

  async function toggleSetting(key: 'jargon_learning_enabled' | 'allow_cross_group_export', value: boolean) {
    setActionError(null);
    setNotice(null);
    setBusyKey(key);
    const failure = await onPatch(groupId, { [key]: value });
    if (!alive.current) return;
    setBusyKey(null);
    if (failure) setActionError(failure);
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
    if (!draft) return;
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
    <section className="panel gc-card" data-testid="group-jargon-manager" aria-labelledby="gc-jargon-title">
      <div className="panel__head">
        <div>
          <h2 id="gc-jargon-title">群黑话与梗</h2>
          <p className="panel__note">「可跨群」的梗只在她和共同群友互动时带出，且不会透露来自哪个群。</p>
        </div>
      </div>

      <div className="gc-toolbar__switches">
        <label className="switch gc-switch" title="从群聊里自动发现并记下新黑话">
          <input
            type="checkbox"
            role="switch"
            checked={group.jargon_learning_enabled}
            disabled={busyKey === 'jargon_learning_enabled'}
            data-testid="group-auto-learn-toggle"
            onChange={(e) => void toggleSetting('jargon_learning_enabled', e.target.checked)}
          />
          自动学习黑话
        </label>
        <label
          className={`switch gc-switch${exportAllowed ? ' gc-switch--on' : ''}`}
          title="允许把本群标为「可跨群」的梗，带到与共同群友的互动里"
        >
          <input
            type="checkbox"
            role="switch"
            checked={exportAllowed}
            disabled={busyKey === 'allow_cross_group_export'}
            data-testid="group-cross-export-toggle"
            onChange={(e) => void toggleSetting('allow_cross_group_export', e.target.checked)}
          />
          允许共同群友跨群带出本群梗
        </label>
      </div>

      {!exportAllowed ? (
        <p className="gc__hint" data-testid="group-cross-export-off-hint">
          跨群总开关已关闭：本群标为「可跨群」的词条暂不生效，只在本群使用。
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
          disabled={busy || draft !== null}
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
          saving={busyKey === 'form'}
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
                      title={dormant ? '已标为可跨群，但本群跨群总开关关闭，暂不生效' : `点击切换为「${target}」`}
                      disabled={busy}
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
                  <label className="switch switch--small" title={item.enabled ? '她会在群里用这个梗' : '已停用：她不会用'}>
                    <input
                      type="checkbox"
                      role="switch"
                      checked={item.enabled}
                      disabled={busy}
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
                        disabled={busyKey === `delete:${item.id}`}
                        onClick={() => void confirmDelete(item)}
                      >
                        确认删除
                      </button>
                      <button type="button" className="btn btn--ghost gc-btn-sm" onClick={() => setPendingDelete(null)}>
                        取消
                      </button>
                    </span>
                  ) : (
                    <>
                      <button
                        type="button"
                        className="btn btn--ghost gc-btn-sm"
                        data-testid={`group-jargon-edit-${item.id}`}
                        disabled={busy}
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
                        disabled={busy}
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
