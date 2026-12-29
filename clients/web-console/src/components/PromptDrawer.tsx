/** 对话页右侧抽屉：「她这次看到了什么」。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { api, ApiError } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { formatSessionTime } from '../format';
import { useFocusTrap } from '../shell';
import type {
  PromptItem,
  PromptModelInfo,
  PromptSection,
  PromptSnapshotOut,
  PromptSnapshotState,
} from '../types';
import '../prompt-drawer.css';

export const PROMPT_ENTRY_LABEL = '她这次看到了什么';
export const PROMPT_DRAWER_TITLE = PROMPT_ENTRY_LABEL;
export const PROMPT_DRAWER_ID = 'prompt-drawer-panel';
export const PROMPT_DRAWER_TITLE_ID = 'prompt-drawer-title';

/** 折叠时先露出的条数。0 条会让人以为这一段是空的。 */
export const PROMPT_COLLAPSED_PREVIEW = 2;
/** 超过这个条数的分区默认折叠（`history` 无论多少都折叠）。 */
export const PROMPT_COLLAPSE_ITEM_THRESHOLD = 12;

/** 三态的人话。`available` 没有提示语，正常渲染内容。 */
export const PROMPT_STATE_NOTICE: Record<PromptSnapshotState, string | null> = {
  available: null,
  expired: '这次记录已经过期（保留 7 天）',
  unavailable: '这次没有保存下来',
};

/** 404 的落点文案：消息不存在、已归档、或不是你的消息都归到这里。 */
export const PROMPT_MISSING_TEXT = '这次没有记录';

const ROLE_LABELS: Record<string, string> = {
  system: '系统',
  user: '用户',
  actor: '她',
};

/**
 * 只有部署所有者能看完整提示词（后端对其他人一律 404）。
 * 角色名与后端 `users.role`（owner / member）一致，不做模糊匹配。
 */
export function canOpenPromptSnapshot(role: string | null | undefined): boolean {
  return role === 'owner';
}

/**
 * 同一个入口再点一次是收起，不是重新打开。
 * 抽成纯函数是因为仓库没有 jsdom，真实点击留给浏览器测试。
 */
export function promptEntryAction(
  openMessageKey: string | null,
  messageKey: string,
): 'open' | 'close' {
  return openMessageKey === messageKey ? 'close' : 'open';
}

/**
 * 分区里的条目。契约保证是数组，但旧服务端/半上线期间缺字段时不要整页白屏：
 * 缺了就按空数组渲染，下面会显示「这一段没有内容」，而不是崩掉。
 */
function sectionItems(section: PromptSection): PromptItem[] {
  return Array.isArray(section.items) ? section.items : [];
}

/** `history`、后端建议折叠、或条数超过阈值 —— 三者任一即默认折叠。 */
export function sectionCollapsedByDefault(section: PromptSection): boolean {
  if (section.collapsed === true) return true;
  if (section.key === 'history') return true;
  return sectionItems(section).length > PROMPT_COLLAPSE_ITEM_THRESHOLD;
}

/** 折叠时只给开头几条；展开时全给。 */
export function visiblePromptItems(section: PromptSection, expanded: boolean): PromptItem[] {
  const items = sectionItems(section);
  return expanded ? items : items.slice(0, PROMPT_COLLAPSED_PREVIEW);
}

/**
 * 一条注入项的"谁在说"。
 *
 * 有 `sender` 就用它（群聊里真正的发言人）；否则按 `role` 翻成人话。
 * 两者都没有就返回 null——宁可只显示内容，也不编一个发言人。
 */
export function promptItemSpeaker(item: PromptItem): string | null {
  const sender = (item.sender ?? '').trim();
  if (sender) return sender;
  const role = (item.role ?? '').trim();
  if (!role) return null;
  return ROLE_LABELS[role] ?? role;
}

/**
 * 未知的 state 不吞：落到"没有保存下来"，而不是一块空白。
 *
 * `available` 的提示语就是 `null`（正常渲染内容），所以这里**不能**用
 * `??`——那会把 `null` 当成"没有这个键"，让所有正常快照都显示成
 * 「这次没有保存下来」。用 `hasOwnProperty` 判断键是否存在。
 */
export function promptStateNotice(state: PromptSnapshotState): string | null {
  if (state && Object.prototype.hasOwnProperty.call(PROMPT_STATE_NOTICE, state)) {
    return PROMPT_STATE_NOTICE[state] ?? null;
  }
  return PROMPT_STATE_NOTICE.unavailable;
}

/** 模型标识：`provider/model`；缺一半就只给有的那一半；全缺给 null。 */
export function promptModelLabel(model: PromptModelInfo | null): string | null {
  if (!model) return null;
  const provider = (model.provider_id ?? '').trim();
  const modelId = (model.model_id ?? '').trim();
  if (provider && modelId) return `${provider}/${modelId}`;
  return modelId || provider || null;
}

/** 千分位：token 数是要被"看一眼估大小"的数字，不该数零。 */
export function formatTokenCount(value: number): string {
  return new Intl.NumberFormat('zh-CN').format(value);
}

/* ------------------------------------------------------------ 加载与状态 */

export type PromptView =
  | { kind: 'loading' }
  | { kind: 'missing' }
  | { kind: 'error'; error: ExplainedError }
  | { kind: 'snapshot'; snapshot: PromptSnapshotOut };

/**
 * 取快照并把它折成界面的四态。
 *
 * 404 = 「这次没有记录」（消息不存在/已归档/不是你的）。**不能**把 404 当成
 * "读取失败"去劝人重试——重试一百次也还是没有。
 */
export async function loadPromptSnapshot(
  messageId: string | null,
  fetcher: (id: string) => Promise<PromptSnapshotOut> = (id) => api.messagePrompt(id),
): Promise<PromptView> {
  if (!messageId) return { kind: 'missing' };
  try {
    const snapshot = await fetcher(messageId);
    return { kind: 'snapshot', snapshot };
  } catch (error) {
    if (error instanceof ApiError && (error.status === 404 || error.code === 'not_found')) {
      return { kind: 'missing' };
    }
    return { kind: 'error', error: explainError(error) };
  }
}

/* ------------------------------------------------------------ 渲染 */

function PromptItemRow({ item }: { item: PromptItem }) {
  const speaker = promptItemSpeaker(item);
  return (
    <p
      className="prompt-drawer__item"
      data-testid="prompt-item"
      title={item.at ? formatSessionTime(item.at) : undefined}
    >
      {speaker ? <span className="prompt-drawer__item-speaker">{speaker}：</span> : null}
      <span className="prompt-drawer__item-content">{item.content}</span>
    </p>
  );
}

export interface PromptSectionBlockProps {
  section: PromptSection;
  expanded: boolean;
  onToggle: () => void;
}

/**
 * 一个分区。`expanded` 是**生效值**（默认折叠由父组件算），这样测试能直接
 * 渲染"折叠/展开"两态，不必模拟点击。
 */
export function PromptSectionBlock({ section, expanded, onToggle }: PromptSectionBlockProps) {
  const allItems = sectionItems(section);
  const collapsible = allItems.length > PROMPT_COLLAPSED_PREVIEW;
  const shown = collapsible ? visiblePromptItems(section, expanded) : allItems;
  const label = (section.label ?? '').trim() || section.key;
  const tokens = section.tokens;
  return (
    <section
      className="prompt-drawer__section"
      data-testid="prompt-section"
      data-key={section.key}
      data-collapsed={collapsible && !expanded ? 'true' : 'false'}
    >
      <header className="prompt-drawer__section-head">
        <h3 className="prompt-drawer__section-title">{label}</h3>
        {typeof tokens === 'number' && Number.isFinite(tokens) ? (
          <span className="prompt-drawer__section-tokens" data-testid="prompt-section-tokens">
            约 {formatTokenCount(tokens)} tokens
          </span>
        ) : null}
      </header>
      {shown.length > 0 ? (
        shown.map((item, index) => (
          <PromptItemRow key={`${section.key}-${index}`} item={item} />
        ))
      ) : (
        <p className="prompt-drawer__empty-section">这一段没有内容</p>
      )}
      {collapsible ? (
        <button
          type="button"
          className="prompt-drawer__more"
          data-testid="prompt-section-toggle"
          aria-expanded={expanded}
          onClick={onToggle}
        >
          {expanded ? '收起' : `展开全部（${allItems.length} 条）`}
        </button>
      ) : null}
    </section>
  );
}

function PromptSummary({ snapshot }: { snapshot: PromptSnapshotOut }) {
  const modelLabel = promptModelLabel(snapshot.model);
  const profile = (snapshot.model?.profile ?? '').trim();
  return (
    <dl className="prompt-drawer__summary" data-testid="prompt-summary">
      {modelLabel ? (
        <div className="prompt-drawer__summary-item">
          <dt>配置模型</dt>
          <dd className="prompt-drawer__summary-model" title={modelLabel}>
            {modelLabel}
          </dd>
        </div>
      ) : null}
      {profile ? (
        <div className="prompt-drawer__summary-item">
          <dt>职责</dt>
          <dd>{profile}</dd>
        </div>
      ) : null}
      {typeof snapshot.token_total === 'number' && Number.isFinite(snapshot.token_total) ? (
        <div className="prompt-drawer__summary-item">
          <dt>编译稿总 token</dt>
          <dd data-testid="prompt-token-total">约 {formatTokenCount(snapshot.token_total)} tokens</dd>
        </div>
      ) : null}
      {snapshot.created_at ? (
        <div className="prompt-drawer__summary-item">
          <dt>创建于</dt>
          <dd>{formatSessionTime(snapshot.created_at)}</dd>
        </div>
      ) : null}
    </dl>
  );
}

export interface PromptDrawerViewProps {
  view: PromptView;
  /** 分区展开状态：键是 `index:section.key`。缺省 = 按默认折叠规则。 */
  expanded?: Record<string, boolean>;
  onToggleSection?: (key: string, defaultExpanded: boolean) => void;
  onRetry?: () => void;
}

/** 分区在展开表里的键：`key` 可能重复，带上下标才稳定。 */
export function promptSectionKey(index: number, section: PromptSection): string {
  return `${index}:${section.key}`;
}

export function PromptDrawerView({
  view,
  expanded = {},
  onToggleSection,
  onRetry,
}: PromptDrawerViewProps) {
  if (view.kind === 'loading') {
    return (
      <p className="prompt-drawer__loading" data-testid="prompt-loading">
        <span className="spinner" aria-hidden="true" />
        正在读取这次的内容…
      </p>
    );
  }

  if (view.kind === 'missing') {
    return (
      <div className="prompt-drawer__notice" data-testid="prompt-missing">
        <p className="prompt-drawer__notice-title">{PROMPT_MISSING_TEXT}</p>
        <p className="prompt-drawer__notice-hint">
          可能这条消息已经被清理，或它不属于你。
        </p>
      </div>
    );
  }

  if (view.kind === 'error') {
    return (
      <div className="prompt-drawer__notice prompt-drawer__notice--error" data-testid="prompt-error">
        <p className="prompt-drawer__notice-title">{view.error.reason}</p>
        {view.error.hint ? (
          <p className="prompt-drawer__notice-hint">{view.error.hint}</p>
        ) : null}
        {view.error.detail ? (
          <p className="prompt-drawer__notice-detail">{view.error.detail}</p>
        ) : null}
        {onRetry ? (
          <button type="button" className="button button--small" onClick={onRetry}>
            重新读取
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <PromptSnapshotBody
      snapshot={view.snapshot}
      expanded={expanded}
      {...(onToggleSection ? { onToggleSection } : {})}
    />
  );
}

export interface PromptSnapshotBodyProps {
  snapshot: PromptSnapshotOut;
  expanded?: Record<string, boolean>;
  onToggleSection?: (key: string, defaultExpanded: boolean) => void;
}

/**
 * 快照正文。三态在这里分叉：`available` 才渲染分区，另外两态只给一句人话。
 * 单独导出是为了让 SSR 测试能直接喂三态，而不必等异步加载。
 */
export function PromptSnapshotBody({
  snapshot,
  expanded = {},
  onToggleSection,
}: PromptSnapshotBodyProps) {
  const notice = promptStateNotice(snapshot.state);
  if (notice) {
    return (
      <div
        className="prompt-drawer__notice"
        data-testid={`prompt-state-${snapshot.state}`}
        data-state={snapshot.state}
      >
        <p className="prompt-drawer__notice-title">{notice}</p>
        {snapshot.state === 'expired' && snapshot.expires_at ? (
          <p className="prompt-drawer__notice-hint">
            记录保留至 {formatSessionTime(snapshot.expires_at)}。
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <div className="prompt-drawer__snapshot" data-testid="prompt-snapshot">
      <PromptSummary snapshot={snapshot} />
      {snapshot.note && !!snapshot.sections?.length && <p>{snapshot.note}</p>}
      {snapshot.memory_recall ? (
        <details>
          <summary>原话回查</summary>
          <p>{({
            not_extracted: '相关对话尚未提炼',
            not_visible: '当前窗口无法查看这段证据',
            no_match: '可见记录中没有命中',
            not_injected: '命中的证据未进入本轮上下文',
            injected: '证据已进入本轮上下文',
            used_source: '回复直接采用了来源记录',
          })[snapshot.memory_recall.state]}</p>
          {snapshot.memory_recall.expression ? <p>{snapshot.memory_recall.expression === 'quoted'
            ? '生成的回复引用了原话' : '生成的回复未逐字引用原话'}</p> : null}
          {snapshot.memory_recall.source_message_ids.length
            ? <p>消息来源 <code>{snapshot.memory_recall.source_message_ids.join('、')}</code></p>
            : null}
        </details>
      ) : null}
      {snapshot.truncated ? (
        <p className="prompt-drawer__truncated" data-testid="prompt-truncated">
          这次内容太长，只保留了开头和最后几条
        </p>
      ) : null}
      {!Array.isArray(snapshot.sections) || snapshot.sections.length === 0 ? (
        <p className="prompt-drawer__empty-section">{snapshot.note ?? '这次没有可展示的上下文'}</p>
      ) : (
        snapshot.sections.map((section, index) => {
          const key = promptSectionKey(index, section);
          const defaultExpanded = !sectionCollapsedByDefault(section);
          const isExpanded = expanded[key] ?? defaultExpanded;
          return (
            <PromptSectionBlock
              key={key}
              section={section}
              expanded={isExpanded}
              onToggle={() => onToggleSection?.(key, defaultExpanded)}
            />
          );
        })
      )}
      {snapshot.tool_evidence ? <section aria-label="工具请求证据">
        <h3>工具请求证据</h3>
        <p>本轮候选：{snapshot.tool_evidence.eligible?.join('、') || snapshot.tool_evidence.gate || '无记录'}</p>
        {snapshot.tool_evidence.requests?.map((r, i) => <p key={i}>{r.provider}/{r.model}：请求含 {r.tool_count} 项工具 · {r.state} · {r.model_selection==='selected'?'模型提出调用':r.model_selection==='not_selected'?'模型未选择工具':'尚无选择证据'} {r.names?.join('、')}</p>)}
        <p>执行：{snapshot.tool_evidence.executed?.map(x => x.tool_id + '：' + x.outcome).join('；') || '未记录到执行'}</p>
      </section> : null}
      {snapshot.tool_transcript?.length || snapshot.tool_transcript_truncated ? (
        <section className="prompt-drawer__section" aria-label="工具回灌">
          <header className="prompt-drawer__section-head">
            <h3 className="prompt-drawer__section-title">工具回灌</h3>
          </header>
          {snapshot.tool_transcript?.map((result) => (
            <details
              className="prompt-drawer__item"
              key={`${result.step}-${result.provider_call_id}`}
            >
              <summary>
                第 {result.step} 步 · {result.tool_id} · {result.outcome}
              </summary>
              <div className="prompt-drawer__item-content">{result.content}</div>
            </details>
          ))}
          {snapshot.tool_transcript_truncated ? (
            <p className="prompt-drawer__truncated">部分工具结果超过快照容量，未保留。</p>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}

/* ------------------------------------------------------------ 抽屉 */

export interface PromptDrawerProps {
  open: boolean;
  /** 要查快照的消息 id。本地尚未落库的消息是 null → 直接「这次没有记录」。 */
  messageId: string | null;
  onClose: () => void;
}

export function PromptDrawer({ open, messageId, onClose }: PromptDrawerProps) {
  const [view, setView] = useState<PromptView>({ kind: 'loading' });
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [reloadToken, setReloadToken] = useState(0);
  const panelRef = useRef<HTMLElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useFocusTrap(panelRef, open);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setView({ kind: 'loading' });
    setExpanded({});
    void loadPromptSnapshot(messageId).then((next) => {
      if (!cancelled) setView(next);
    });
    return () => {
      cancelled = true;
    };
  }, [open, messageId, reloadToken]);

  useEffect(() => {
    if (!open) return;
    closeRef.current?.focus();

    const onDocumentClick = (event: MouseEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (panelRef.current?.contains(target)) return;
      if (
        target instanceof Element
        && (target.closest('[data-testid="prompt-entry"]') || target.closest('[data-testid="chat-pov-open-prompt"]'))
      ) {
        return;
      }
      event.stopPropagation();
      event.preventDefault();
      onClose();
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
      }
    };

    document.addEventListener('keydown', onKeyDown, true);
    document.addEventListener('click', onDocumentClick, true);
    return () => {
      document.removeEventListener('keydown', onKeyDown, true);
      document.removeEventListener('click', onDocumentClick, true);
    };
  }, [open, onClose]);

  const toggleSection = useCallback((key: string, defaultExpanded: boolean) => {
    setExpanded((current) => ({
      ...current,
      [key]: !(current[key] ?? defaultExpanded),
    }));
  }, []);

  if (!open) return null;

  const drawer = (
    <div className="prompt-drawer" data-testid="prompt-drawer-overlay">
      <div className="prompt-drawer__scrim" data-testid="prompt-scrim" aria-hidden="true" />
      <aside
        className="prompt-drawer__panel"
        id={PROMPT_DRAWER_ID}
        role="dialog"
        aria-modal="true"
        aria-labelledby={PROMPT_DRAWER_TITLE_ID}
        data-testid="prompt-drawer"
        ref={panelRef}
        tabIndex={-1}
      >
        <header className="prompt-drawer__head">
          <div className="prompt-drawer__head-text">
            <h2 className="prompt-drawer__title" id={PROMPT_DRAWER_TITLE_ID}>
              {PROMPT_DRAWER_TITLE}
            </h2>
            <p className="prompt-drawer__sub">生成前的上下文编译稿。隐私内容已隐藏，模型窗口可能进一步裁剪。</p>
          </div>
          <button
            type="button"
            className="prompt-drawer__close"
            data-testid="prompt-drawer-close"
            aria-label="收起"
            ref={closeRef}
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <div className="prompt-drawer__body" data-testid="prompt-drawer-body">
          <PromptDrawerView
            view={view}
            expanded={expanded}
            onToggleSection={toggleSection}
            onRetry={() => setReloadToken((value) => value + 1)}
          />
        </div>
      </aside>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(drawer, document.body) : drawer;
}
