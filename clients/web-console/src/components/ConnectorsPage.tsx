/**
 * 接入器配置与诊断工作台（`/extensions` 消息渠道 / `/settings/connectors`）。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { api, connectorErrorField } from '../api';
import {
  ACCESS_MODES,
  ASYNC_CADENCE_SCOPES,
  INITIAL_CADENCE,
  ONEBOT_FEATURE_KEYS,
  ONEBOT_FIELD_PRESETS,
  ONEBOT_INTERACTION_KEYS,
  ONEBOT_IPS,
  ONEBOT_METHODS,
  ONEBOT_MODE_OPTIONS,
  ONEBOT_PRIMARY,
  ONEBOT_SEND_ADDRESS,
  ONEBOT_SEND_TOKEN,
  ONEBOT_STICKER_COLLECT_KEYS,
  PLATFORM_CAPABILITIES,
  PLATFORM_NAMES,
  PLATFORM_SUMMARY,
  SELECT_UNSET,
  STICKER_COLLECT_MODES,
  buildConnectorChange,
  cadencePill,
  connectorFieldKey,
  connectorFieldState,
  describeChangeResult,
  describeConnectorStatus,
  describeResetResult,
  describeSaveError,
  describeVerifyState,
  draftFromFields,
  ensureInstanceForm,
  fieldPresetOf,
  fieldsForKeys,
  formatAsOf,
  formsOf,
  hasCapabilityRestriction,
  inactiveFieldNote,
  isFieldSet,
  isInheritedCapability,
  listValueOf,
  platformBadge,
  sourceLabel,
  switchOn,
  textValueOf,
  type AsyncCadenceState,
  type CadenceKey,
  type ConnectorStatusPresentation,
  type ConnectorTone,
  type FieldDraft,
  type FieldPreset,
  type FormState,
  type NoticeTone,
  type OneBotMethod,
  type SaveNotice,
} from '../connectors/model';
import { explainError, type ExplainedError } from '../errors';
import { navigate } from '../route';
import type {
  ConnectorAccessGroup,
  ConnectorChangeRequest,
  ConnectorField,
  ConnectorsResponse,
  ConnectorView,
} from '../types';
import { AlertIcon, ArrowLeftIcon, ChatIcon, CheckIcon, ChevronIcon, RefreshIcon, SlidersIcon } from './Icons';
import {
  connectorViewOf,
  ConnectorInstancePanel,
  DEFAULT_INSTANCE_ID,
  instanceFormKey,
} from './ConnectorInstances';
import { LiveRoomsPanel, useLiveRooms } from './LiveRooms';
import { BinaryChoice } from './EditorControls';
import { ChannelWorkspace, type ChannelArea } from './ChannelWorkspace';
import { savedOneBot, TRANSPORT } from '../connectors/onebot';
import { OneBotConnection } from './OneBotConnection';
import '../connectors.css';
import '../channels.css';

export {
  ACCESS_MODES,
  ONEBOT_FIELD_PRESETS,
  ONEBOT_INTERACTION_KEYS,
  ONEBOT_STICKER_COLLECT_KEYS,
  SELECT_UNSET,
  STICKER_COLLECT_MODES,
  buildConnectorChange,
  connectorFieldState,
  describeChangeResult,
  describeConnectorStatus,
  describeResetResult,
  describeSaveError,
  describeVerifyState,
  draftFromFields,
  ensureInstanceForm,
  fieldPresetOf,
  formatAsOf,
  formsOf,
  inactiveFieldNote,
  isFieldSet,
  sourceLabel,
  switchOn,
  type ConnectorStatusPresentation,
  type ConnectorTone,
  type FieldDraft,
  type FieldPreset,
  type FormState,
  type NoticeTone,
  type SaveNotice,
};

interface ConnectorsPageProps {
  onDirtyChange?: (dirty: boolean) => void;
  area?: ChannelArea;
  onBack: () => void;
  embedded?: boolean;
}

function AsyncPrivateCadenceSection({
  scope,
  cadence = INITIAL_CADENCE,
  canEdit = false,
  onToggle,
}: {
  scope: string;
  cadence?: AsyncCadenceState;
  canEdit?: boolean;
  onToggle?: (key: CadenceKey, nextValue: boolean) => void;
}) {
  const merge = cadencePill(cadence.status, cadence.inboundMergeEnabled);
  const available = cadencePill(cadence.status, cadence.replyWhenAvailable);
  const interactive = canEdit && cadence.status === 'ready' && typeof onToggle === 'function';

  return (
    <section
      className="connector-cadence"
      aria-labelledby={`connector-${scope}-cadence-title`}
      data-testid={`connector-${scope}-cadence`}
    >
      <div className="connector-cadence__head">
        <h3 className="connector-cadence__title" id={`connector-${scope}-cadence-title`}>
          异步私聊节律（连发合并 / 有空才回）
        </h3>
        <button
          type="button"
          className="button button--small connector-cadence__action"
          data-testid={`connector-${scope}-cadence-link`}
          onClick={() => navigate('/settings/dialogue')}
        >
          全部对话策略 →
        </button>
      </div>
      <div className="connector-cadence__items">
        <div className="connector-cadence__item">
          <div className="connector-cadence__row">
            <span className="connector-cadence__name">QQ 私聊连发合并</span>
            {interactive ? (
              <button
                type="button"
                role="switch"
                aria-checked={cadence.inboundMergeEnabled === true}
                disabled={cadence.saving}
                className={`connector-cadence__switch connector-cadence__pill connector-cadence__pill--${merge.tone}`}
                data-testid={`connector-${scope}-cadence-merge`}
                onClick={() => onToggle('inbound_merge_enabled', !(cadence.inboundMergeEnabled === true))}
              >
                <span className="connector-cadence__switch-dot" aria-hidden="true" />
                {cadence.saving ? '保存中…' : merge.label}
              </button>
            ) : (
              <span
                className={`connector-cadence__pill connector-cadence__pill--${merge.tone}`}
                data-testid={`connector-${scope}-cadence-merge`}
              >
                {merge.label}
              </span>
            )}
          </div>
          <p className="connector-cadence__desc">
            对方连发几条时等说完（约 1–3 秒）再一起看、只回一次，网页聊天不受影响。
          </p>
        </div>
        <div className="connector-cadence__item">
          <div className="connector-cadence__row">
            <span className="connector-cadence__name">QQ 私聊有空才回</span>
            {interactive ? (
              <button
                type="button"
                role="switch"
                aria-checked={cadence.replyWhenAvailable === true}
                disabled={cadence.saving}
                className={`connector-cadence__switch connector-cadence__pill connector-cadence__pill--${available.tone}`}
                data-testid={`connector-${scope}-cadence-available`}
                onClick={() => onToggle('reply_when_available', !(cadence.replyWhenAvailable === true))}
              >
                <span className="connector-cadence__switch-dot" aria-hidden="true" />
                {cadence.saving ? '保存中…' : available.label}
              </button>
            ) : (
              <span
                className={`connector-cadence__pill connector-cadence__pill--${available.tone}`}
                data-testid={`connector-${scope}-cadence-available`}
              >
                {available.label}
              </span>
            )}
          </div>
          <p className="connector-cadence__desc">
            她在忙、休息或睡觉时先放着消息，稍后再看并决定回复；紧急求助仍立即处理。开启时会自动打开连发合并。
          </p>
        </div>
      </div>
      {cadence.error ? (
        <p className="connector-cadence__status connector-cadence__status--error" role="alert">
          {cadence.error}
        </p>
      ) : cadence.feedback ? (
        <p className="connector-cadence__status" role="status">
          {cadence.feedback}
        </p>
      ) : null}
    </section>
  );
}

function PlatformCapabilities({ scope }: { scope: string }) {
  const items = PLATFORM_CAPABILITIES[scope];
  if (!items || items.length === 0) return null;
  return (
    <div
      className="connector-capabilities"
      aria-label="平台能力"
      data-testid={`connector-${scope}-capabilities`}
    >
      <span className="connector-capabilities__label">平台能力</span>
      <ul className="connector-capabilities__list">
        {items.map((cap) => (
          <li key={cap} className="connector-capability-pill">
            {cap}
          </li>
        ))}
      </ul>
    </div>
  );
}

type LoadState =
  | { status: 'loading' }
  | { status: 'ready'; body: ConnectorsResponse }
  | { status: 'error'; error: ExplainedError };

/* ------------------------------------------------------------------ 文案 */

/**
 * 把文案里反引号包起来的部分渲染成 `<code>`。
 *
 * 后端的 guidance 用反引号钉住**真实环境变量名**（`LING_QQBOT_APP_ID` 这类）。
 * 直接当纯文本显示会把反引号也画出来，读起来像 Markdown 没渲染；而整段用等宽
 * 又会让中文说明难读。这里只给变量名那一小段换字体。
 */
export function renderInlineCode(text: string): ReactNode[] {
  return text.split('`').map((part, index) =>
    index % 2 === 1 ? (
      <code key={index} className="connector-inline-code">
        {part}
      </code>
    ) : (
      part
    ),
  );
}

/* ------------------------------------------------------------------ 表单控件 */

export interface FieldControlProps {
  describedBy?: string | undefined;
  field: ConnectorField;
  draft: FieldDraft | undefined;
  cleared: boolean;
  disabled: boolean;
  invalid: boolean;
  onEdit: (value: FieldDraft) => void;
}

/** 一个字段的输入控件。密钥**只有**密码框，没有"显示原值"这条路径。 */
export function FieldControl({
  describedBy,
  field,
  draft,
  cleared,
  disabled,
  invalid,
  onEdit,
}: FieldControlProps) {
  const key = field.key || field.name;
  const id = `connector-input-${key}`;
  const common = {
    id,
    disabled,
    'aria-invalid': invalid ? true : undefined,
    'aria-describedby': invalid ? `${id}-error` : describedBy,
    'data-testid': `connector-input-${key}`,
  } as const;

  // `draft === undefined` 表示**这个实例的草案还没建好**（例如刚切到非默认实例、
  // 它的字段视图还没回来）。从前这里 `return null`，控件就**静默消失**：字段行、
  // 说明、「已设置」全在，只有一个空白的 `.connector-field__control`。
  //
  // 那正是本仓库反复要消灭的「名字比实现强」——一行长得跟正常字段一样的东西，
  // 里面什么都没有，而且不报错。改成**显式降级**：保住 `data-testid`（测试能
  // 看见它），写成 disabled，并说明为什么不能改。
  if (draft === undefined) {
    return (
      <input
        {...common}
        className="connector-input"
        type="text"
        value=""
        placeholder="这个实例的配置还没读回来，暂时不能编辑"
        disabled
        data-draft-missing="true"
      />
    );
  }
  if (cleared) {
    return (
      <p className="connector-edit__cleared" data-testid={`connector-cleared-${key}`}>
        保存后会清除这一项：删掉网页上的覆盖，回退到环境变量或默认值。
      </p>
    );
  }

  const preset = fieldPresetOf(key);

  switch (draft.kind) {
    case 'secret':
      return (
        <input
          {...common}
          type="password"
          className="connector-input"
          // **永远不回显**：值只来自用户这次输入，初始为空串。
          value={draft.value}
          placeholder={isFieldSet(field) ? '已设置（留空则不修改）' : '还没设置，填入新值后保存'}
          autoComplete="new-password"
          spellCheck={false}
          onChange={(event) => onEdit({ kind: 'secret', value: event.target.value })}
        />
      );
    case 'switch':
      return (
        <BinaryChoice id={id} testId={id} labelledBy={id + '-label'} invalid={invalid}
          describedBy={common['aria-describedby']}
          disabled={disabled} value={draft.value} options={['关闭', '开启']}
          onChange={value => onEdit({ kind: 'switch', value })} />
      );
    case 'list':
      return (
        <textarea
          {...common}
          className="connector-input connector-input--list"
          value={draft.items.join('\n')}
          rows={Math.min(6, Math.max(3, draft.items.length + 1))}
          placeholder={
            key === 'LING_ACCESS_GROUPS' ? '每行一个群标识。清空后回退到默认值。' : preset?.control === 'list' ? preset.placeholder : '每行一项（例如 QQ 号）。留空 = 回退到默认'
          }
          spellCheck={false}
          onChange={(event) =>
            onEdit({
              kind: 'list',
              items: event.target.value.split('\n').map((line) => line.trim()),
            })
          }
        />
      );
    case 'select': {
      const known = (ACCESS_MODES as readonly string[]).includes(draft.value);
      return (
        <select
          {...common}
          className="connector-input connector-input--select"
          value={known ? draft.value : SELECT_UNSET}
          onChange={(event) => onEdit({ kind: 'select', value: event.target.value })}
        >
          {ACCESS_MODES.map((mode) => (
            <option key={mode} value={mode}>
              {mode === 'off' ? '不限制' : mode === 'whitelist' ? '只允许名单内的用户和群' : '屏蔽名单内的用户和群'}
            </option>
          ))}
          <option value={SELECT_UNSET}>恢复默认设置</option>
        </select>
      );
    }
    case 'text':
    default: {
      const value = (draft as { value: string }).value;
      if (preset?.control === 'number') {
        return (
          <span className="connector-number">
            <input
              {...common}
              type="number"
              inputMode="numeric"
              className="connector-input connector-input--number"
              value={value}
              min={preset.min}
              max={preset.max}
              step={1}
              placeholder={isFieldSet(field) ? '' : '未设置'}
              onChange={(event) => onEdit({ kind: 'text', value: event.target.value.trim() })}
            />
            <span className="connector-number__unit" aria-hidden="true">{preset.unit}</span>
          </span>
        );
      }
      if (preset?.control === 'choice') {
        const known = preset.options.some((option) => option.value === value);
        const fallbackLabel =
          preset.options.find((option) => option.value === preset.fallback)?.label ?? preset.fallback;
        return (
          <select
            {...common}
            className="connector-input connector-input--select"
            value={value}
            onChange={(event) => onEdit({ kind: 'text', value: event.target.value })}
          >
            {preset.options.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
            {/* 环境变量里写了不认识的值：如实列出来，不悄悄显示成第一项。 */}
            {!known && value !== '' ? <option value={value}>当前值 {value}（无效）</option> : null}
            {/* 空串 = 走 `clear`（删掉网页覆盖），只有存在覆盖时才给这一项。 */}
            {field.source === 'db' || value === '' ? (
              <option value="">清除覆盖（回退默认：{fallbackLabel}）</option>
            ) : null}
          </select>
        );
      }
      return (
        <input
          {...common}
          type="text"
          className="connector-input"
          value={value}
          spellCheck={false}
          autoComplete="off"
          placeholder={isFieldSet(field) ? '' : '未设置'}
          onChange={(event) => onEdit({ kind: 'text', value: event.target.value })}
        />
      );
    }
  }
}

/** 字段行的附加信息：分组渲染时由 `ConnectorFields` 按草稿算出。 */
export interface FieldRowExtras {
  /** 非空 = 依赖的总开关在草稿里关着，这一项暂不生效（仍可编辑）。 */
  inactiveNote?: string | null;
}

/** 字段行：变量名 / 说明 / 来源（+ 密钥预览）/ 控件 / 密钥清除按钮。 */
export function FieldRow({
  field,
  draft,
  cleared,
  disabled,
  invalid,
  onEdit,
  onToggleClear,
  inactiveNote = null,
}: FieldControlProps & FieldRowExtras & { onToggleClear: () => void }) {
  const key = field.key || field.name;
  const id = `connector-input-${key}`;
  const set = isFieldSet(field);
  const preset = fieldPresetOf(key);
  const hint = inactiveNote ?? preset?.hint ?? null;
  const Name = cleared || draft?.kind === 'switch' ? 'span' : 'label';
  return (
    <li
      className={`connector-field${invalid ? ' connector-field--invalid' : ''}${
        inactiveNote ? ' connector-field--inactive' : ''
      }`}
      data-testid={`connector-field-${key}`}
      data-source={field.source}
      data-invalid={invalid ? 'true' : undefined}
      data-inactive={inactiveNote ? 'true' : undefined}
    >
      <Name
        className="connector-field__name"
        id={id + '-label'}
        htmlFor={Name === 'label' ? id : undefined}
        title={preset && preset.label !== field.label ? `${field.label}（${key}）` : key}
      >
        {key === 'LING_ACCESS_MODE' ? '访问方式' : key === 'LING_ACCESS_GROUPS' ? '群聊名单' : key === 'LING_ACCESS_LIST' ? '发送者名单' : preset?.label ?? field.label}
      </Name>
      {hint ? (
        <p
          className={`connector-field__hint${inactiveNote ? ' connector-field__hint--inactive' : ''}`}
          id={id + '-hint'}
          data-testid={`connector-hint-${key}`}
        >
          {hint}
        </p>
      ) : null}
      <span className="connector-field__label">
        <span className="connector-field__key">{key}</span>
        {field.kind === 'secret' && field.preview ? (
          <span className="connector-field__preview" data-testid={`connector-preview-${key}`}>
            当前值 {field.preview}
          </span>
        ) : null}
      </span>
      <span className="connector-field__meta">
        <span className="connector-field__source" data-testid={`connector-source-${key}`}>
          {sourceLabel(field.source)}
        </span>
        {field.kind !== 'switch' ? (
          <span
            className={`connector-field__state connector-field__state--${set ? 'set' : 'unset'}`}
            data-testid={`connector-state-${key}`}
          >
            {set ? '已设置' : '未设置'}
          </span>
        ) : null}
      </span>
      <div className="connector-field__control">
        <FieldControl
          describedBy={hint ? id + '-hint' : undefined}
          field={field}
          draft={draft}
          cleared={cleared}
          disabled={disabled}
          invalid={invalid}
          onEdit={onEdit}
        />
        {field.kind === 'secret' ? (
          <button
            type="button"
            className="button button--small connector-field__clear"
            disabled={disabled}
            data-testid={`connector-clear-${key}`}
            aria-pressed={cleared}
            onClick={onToggleClear}
          >
            {cleared ? '不清除了' : '清除'}
          </button>
        ) : null}
      </div>
      {invalid ? (
        <p className="connector-field__error" id={`${id}-error`} role="alert">
          这一项没通过校验：按上面的说明改好再保存。
        </p>
      ) : null}
    </li>
  );
}

/* ------------------------------------------------------------------ 通知条 */

function Notice({
  notice,
  testId,
  onReload,
}: {
  notice: SaveNotice;
  testId: string;
  onReload?: () => void;
}) {
  const ok = notice.tone === 'ok';
  return (
    <div
      className={`connector-notice connector-notice--${notice.tone}`}
      role={ok ? 'status' : 'alert'}
      aria-live={ok ? 'polite' : 'assertive'}
      data-testid={testId}
      data-tone={notice.tone}
    >
      <div className="connector-notice__body">
        <strong>{notice.text}</strong>
        {notice.detail ? <div className="connector-notice__detail">{notice.detail}</div> : null}
      </div>
      {notice.retryWithReload && onReload ? (
        <button
          type="button"
          className="button button--small"
          onClick={onReload}
          data-testid={`${testId}-reload`}
        >
          <RefreshIcon /> 刷新后重试
        </button>
      ) : null}
    </div>
  );
}

/* ------------------------------------------------------------------ 卡片 */

interface OneBotSave {
  change: ConnectorChangeRequest;
  enable?: boolean;
}

export interface ConnectorFormProps {
  draft: Record<string, FieldDraft>;
  clearKeys: readonly string[];
  onEdit: (key: string, value: FieldDraft) => void;
  onToggleClear: (key: string) => void;
  onResetDraft: () => void;
  onSave: (onebot?: OneBotSave) => void;
  saving: boolean;
  /** 提交中的一句话（"正在保存…"），期间表单只读。 */
  formNote: string | null;
  /** 当前实例视图尚未验证时禁止提交。 */
  saveDisabled?: boolean;
  notice: SaveNotice | null;
  /** 字段级错误（422 的 `error.field`）：只标对应那一行。 */
  fieldError: string | null;
  /** 「刷新状态」（409 之后要走这条）。 */
  onReload: () => void;
}

interface ConnectorCardProps extends ConnectorFormProps {
  /**
   * 这张卡片**表单**用的视图：选中的是默认实例时就是页面级视图；切到非默认
   * 实例时它的 `fields` 换成那个实例自己的（拿不到就是空数组——输入框空着，
   * 不画别人的值）。`key` 只用于重建表单子树。
   */
  connector: ConnectorView;
  /**
   * 给实例面板用的**默认实例**视图，应当始终是页面级那一次 GET 的结果。
   *
   * 切换实例时，面板仍用默认实例的基线。诊断和编辑表单则用选中实例的视图。
   */
  panelConnector?: ConnectorView;
  /**
   * 这张卡片的表单此刻属于哪个实例（`instanceFormKey` 的右半边）。
   *
   * **只用于表单子树的 `key`**，不画出来：`ConnectorView` 本身不带
   * `instance_id`（它是页面级/按实例读回来的同一张视图），实例身份只有页面
   * 知道，所以要显式给。
   */
  instanceId?: string;
  /**
   * 字段列表为空时，**为什么**空（非空字符串 = 原因）。
   *
   * 默认实例的字段列表不存在"空得可疑"这种情况（页面级 GET 一定给），所以
   * 只有切到非默认实例、视图还没到/读不到时才传。没有这一段，"空表单"与
   * "这个实例真的没配"在界面上不可区分。
   */
  emptyFieldsReason?: string | null;
  /**
   * 实例面板的上报，**原样透传**给 `ConnectorInstancePanel`。
   *
   * 卡片自己不消费这两条：它只负责把面板和页面的草案状态连起来。面板**不**
   * 在卡片里再渲染一张卡片（那会递归），所以这条链是单向的
   * 面板 → 卡片 → 页面。
   */
  onSelectInstance?: (instanceId: string) => void;
  onInstanceView?: (instanceId: string, view: ConnectorView | null) => void;
  /** 异步渠道私聊节律：支持在接入器页就地切换并发布对话策略修订。 */
  cadence?: AsyncCadenceState;
  onToggleCadence?: (key: CadenceKey, nextValue: boolean) => void;
}

function OneBotRecoveryBinding({ instanceId }: { instanceId: string }) {
  const [status, setStatus] = useState<Awaited<ReturnType<typeof api.onebotRecovery>> | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const reload = useCallback(async () => {
    try {
      setStatus(await api.onebotRecovery(instanceId));
      setError('');
    } catch {
      setStatus(null);
      setError('无法读取群消息恢复状态，请刷新后重试。');
    }
  }, [instanceId]);

  useEffect(() => { void reload(); }, [reload]);

  async function bind() {
    if (!status?.enabled || busy) return;
    setBusy(true);
    try {
      await api.bindOnebotRecovery(instanceId, status.epoch);
      setConfirming(false);
      await reload();
    } catch (cause) {
      const explained = explainError(cause);
      setError(explained.reason || '核对失败，请检查接入账号与连接状态。');
    } finally {
      setBusy(false);
    }
  }

  const paused = status?.mode === 'paused_bound' && !status.enabled;
  const ws = status?.reverse_ws;
  const lastGroup = ws?.current_binding.last_group_frame_at;
  const live = status?.normal_live_group_ingress;
  const verified = ws?.normal_group_verified;
  const [refreshing, setRefreshing] = useState(false);
  return (
    <section className={paused ? 'connector-card connector-card--warn' : 'connector-card'} aria-label="群消息恢复">
      <h2 className="connector-card__title">群消息恢复</h2>
      {status?.enabled ? (
        <>
          {live && (
            <div role="status">
              <p><strong>{verified ? '当前连接已核对接收账号'
                : !ws ? '未取得反向连接状态'
                : !ws.clients ? '等待 NapCat 反向连接'
                : !ws.current_binding.clients ? '当前连接与接收绑定尚未匹配'
                : '已连接，尚未核实常规接话权限'}</strong></p>
              <p>{lastGroup ? '当前绑定最近收到群消息帧 · ' + new Date(lastGroup).toLocaleString('zh-CN')
                : '当前连接暂无群消息记录'}</p>
              <button type="button" className="button button--small" disabled={busy || refreshing} onClick={async () => {
                setRefreshing(true);
                try { await reload(); } finally { setRefreshing(false); }
              }}>{refreshing ? '正在检查…' : '刷新连接状态'}</button>
            </div>
          )}
          <p>{live && verified === false
            ? '请核对反向连接与发送端是否使用同一个账号。连接核对通过前，不能确认群消息会进入接话流程。'
            : live
            ? '正常连接收到的新群消息按现有规则处理；直入调试时立即处理，否则由角色决定是否回复。旧档案不补回。'
            : status.epoch > 0
            ? '接收账号已绑定。群消息只存入只读会话，即使 @ 她也不会触发回复。'
            : '绑定并重新连接后，新群消息走正常接话；不能确认连接时不会发送。'}</p>
          <p>首次绑定或切换账号后，请重新连接 NapCat。私聊不受这项设置影响。</p>
          {status.epoch === 0 ? (
            <button type="button" className="button button--small" disabled={busy} onClick={() => void bind()}>
              {busy ? '正在核对账号…' : '绑定当前接收账号'}
            </button>
          ) : confirming ? (
            <>
              <p>如果账号已变，更换后旧账号待归档的消息将被丢弃。已归档的记录保留并隔离。账号未变则维持原绑定。</p>
              <button type="button" className="button button--small" disabled={busy} onClick={() => void bind()}>
                {busy ? '正在核对账号…' : '确认核对当前账号'}
              </button>
              <button type="button" className="button button--small" disabled={busy} onClick={() => setConfirming(false)}>取消</button>
            </>
          ) : (
            <button type="button" className="button button--small" onClick={() => setConfirming(true)}>重新核对当前账号</button>
          )}
        </>
      ) : paused ? (
        <>
          <p role="status"><strong>群消息接收已暂停</strong>。新群消息不会归档或回复，私聊不受影响。已有档案保持只读。</p>
          <p className="connector-card__guidance">
            如需恢复，请在 API 和 Worker 的部署配置 <code>LING_ONEBOT_RECOVERY_INSTANCES</code> 中加入
            实例 <code>{instanceId}</code>，重建两个容器并核对 NapCat 反向连接。暂停期间的消息不会自动补收。
          </p>
        </>
      ) : status ? (
        <p>{status.mode === 'ordinary'
            ? '群消息按常规接话规则处理；是否回复取决于访问权限、注意力和角色判断。'
            : '恢复接收开关已关闭；当前后端未报告关闭后的实际路由，不能据此判定群回复已恢复。'}</p>
      ) : null}
      {error ? <p role="alert">{error}</p> : null}
    </section>
  );
}

/** 平台图标里的两个字母：后端 scope 只有 onebot / qqbot，直播间是本地一项。 */

/** 页面级平台导航：只负责选择平台，不把导航误当成连接动作。 */
function ConnectorNavigation({
  connectors,
  selected,
  hasAccess,
  hasLive,
  liveStatus,
  onSelect,
}: {
  connectors: ConnectorView[];
  selected: string | undefined;
  hasAccess: boolean;
  hasLive: boolean;
  liveStatus: 'connected' | 'configured_disconnected' | null;
  onSelect: (scope: string) => void;
}) {
  return (
    <nav className="connectors-platforms" aria-label="平台">
      <div className="connectors-platforms__head">
        <ChatIcon />
        <h2>平台</h2>
      </div>
      {connectors.map((connector) => (
        <button
          key={connector.id}
          type="button"
          className={`connectors-platform${connector.id === selected ? ' connectors-platform--selected' : ''}`}
          aria-pressed={connector.id === selected}
          data-testid={`connector-platform-${connector.id}`}
          onClick={() => onSelect(connector.id)}
        >
          <span className="connectors-platform__icon" aria-hidden="true">{platformBadge(connector.id)}</span>
          <span className="connectors-platform__text">
            <span className="connectors-platform__name">{PLATFORM_NAMES[connector.id] ?? connector.label}</span>
            {PLATFORM_SUMMARY[connector.id] ? (
              <span className="connectors-platform__summary">{PLATFORM_SUMMARY[connector.id]}</span>
            ) : null}
          </span>
          <span className={`connectors-platform__dot connectors-platform__dot--${connector.status}`} aria-hidden="true" />
          <ChevronIcon />
        </button>
      ))}
      {hasLive ? (
        <button
          type="button"
          className={`connectors-platform${selected === 'live' ? ' connectors-platform--selected' : ''}`}
          aria-pressed={selected === 'live'}
          data-testid="connector-platform-live"
          onClick={() => onSelect('live')}
        >
          <span className="connectors-platform__icon" aria-hidden="true">{platformBadge('live')}</span>
          <span className="connectors-platform__text">
            <span className="connectors-platform__name">{PLATFORM_NAMES.live}</span>
            <span className="connectors-platform__summary">{PLATFORM_SUMMARY.live}</span>
          </span>
          <span
            className={`connectors-platform__dot${liveStatus ? ` connectors-platform__dot--${liveStatus}` : ''}`}
            aria-hidden="true"
          />
          <ChevronIcon />
        </button>
      ) : null}
      {hasAccess ? (
        <button
          type="button"
          className={`connectors-platform${selected === 'access' ? ' connectors-platform--selected' : ''}`}
          aria-pressed={selected === 'access'}
          data-testid="connector-platform-access"
          onClick={() => onSelect('access')}
        >
          <span className="connectors-platform__icon connectors-platform__icon--muted" aria-hidden="true">
            <SlidersIcon />
          </span>
          <span className="connectors-platform__text">
            <span className="connectors-platform__name">谁能使用 Ling</span>
            <span className="connectors-platform__summary">{PLATFORM_SUMMARY.access}</span>
          </span>
          <ChevronIcon />
        </button>
      ) : null}
    </nav>
  );
}

/**
 * OneBot 的一个功能分组（群聊互动 / 表情采集）。
 *
 * 不折叠：这两组是日常会调的行为开关，不是连接参数，藏进「高级设置」就等于没做。
 */
function OneBotFeatureGroup({ id, title, summary, fields, draft, renderField }: {
  id: string;
  title: string;
  summary: string;
  fields: ConnectorField[];
  draft: Record<string, FieldDraft>;
  renderField: (field: ConnectorField, extras?: FieldRowExtras) => ReactNode;
}) {
  if (!fields.length) return null;
  const headingId = `onebot-feature-${id}-title`;
  return (
    <section className="connector-feature" data-testid={`onebot-group-${id}`} aria-labelledby={headingId}>
      <header className="connector-feature__head">
        <h4 className="connector-feature__title" id={headingId}>{title}</h4>
        <p className="connector-feature__summary">{summary}</p>
      </header>
      <ul className="connector-fields">
        {fields.map((field) =>
          renderField(field, { inactiveNote: inactiveFieldNote(connectorFieldKey(field), draft) }),
        )}
      </ul>
    </section>
  );
}

function ConnectorFields({ connector, instanceId, form, change, renderField }: {
  connector: ConnectorView;
  instanceId?: string;
  form: ConnectorFormProps;
  change: ConnectorChangeRequest;
  renderField: (field: ConnectorField, extras?: FieldRowExtras) => ReactNode;
}) {
  // 兼容仍在接入表单返回群聊能力的旧服务。
  const protocolFields = connector.fields.filter(field => !isInheritedCapability(field));
  const has = (key: string) => protocolFields.some((field) => connectorFieldKey(field) === key && isFieldSet(field));
  const hasReverse = has('LING_ONEBOT_WS_PORT');
  const reason = connector.status_reason;
  let defaultMethod: OneBotMethod = 'reverse';
  if (reason === 'onebot_http_received') {
    defaultMethod = 'http';
  } else if (reason?.startsWith('onebot_ws_client') || (!hasReverse && has('LING_ONEBOT_WS_URL'))) {
    defaultMethod = 'direct';
  } else if (!hasReverse && (reason === 'onebot_http_only' || has('LING_ONEBOT_SECRET'))) {
    defaultMethod = 'http';
  }
  const [choice, setChoice] = useState<OneBotMethod | null>(null);
  const errorMethod = ONEBOT_METHODS.find((mode) => (
    [...ONEBOT_PRIMARY[mode], ...ONEBOT_MODE_OPTIONS[mode]].includes(form.fieldError ?? '')
  ));
  const method = choice ?? errorMethod ?? defaultMethod;
  if (!protocolFields.length) return null;
  if (connector.id === 'qqbot') {
    const keys = ['LING_QQBOT_APP_ID', 'LING_QQBOT_CLIENT_SECRET', 'LING_QQBOT_SANDBOX'];
    const main = fieldsForKeys(protocolFields, keys);
    const advanced = protocolFields.filter((field) => !keys.includes(connectorFieldKey(field)));
    return <>
      <ul className="connector-fields">{main.map((field) => renderField(field))}</ul>
      {advanced.length ? (
        <details className="connector-group" open={advanced.some((field) => connectorFieldKey(field) === form.fieldError) || undefined}>
          <summary>高级设置与 Webhook</summary>
          <ul className="connector-fields">{advanced.map((field) => renderField(field))}</ul>
        </details>
      ) : null}
    </>;
  }
  if (connector.id !== 'onebot') {
    return <ul className="connector-fields">{protocolFields.map((field) => renderField(field))}</ul>;
  }
  const eventsPath = instanceId && instanceId !== DEFAULT_INSTANCE_ID
    ? `/v1/onebot/instances/${encodeURIComponent(instanceId)}/events`
    : '/v1/onebot/events';
  const primary = fieldsForKeys(protocolFields, method === 'http'
    ? ONEBOT_PRIMARY.http : [...ONEBOT_PRIMARY[method], ONEBOT_SEND_ADDRESS]);
  const otherMethodKeys = ONEBOT_METHODS.flatMap((mode) => [...ONEBOT_PRIMARY[mode], ...ONEBOT_MODE_OPTIONS[mode]]);
  const interaction = fieldsForKeys(protocolFields, ONEBOT_INTERACTION_KEYS);
  const stickerCollect = fieldsForKeys(protocolFields, ONEBOT_STICKER_COLLECT_KEYS);
  const advanced = [
    ...fieldsForKeys(protocolFields, ONEBOT_MODE_OPTIONS[method]),
    ...fieldsForKeys(protocolFields, [ONEBOT_SEND_TOKEN, ...(method === 'direct' ? [] : [ONEBOT_IPS])]),
    ...protocolFields.filter((field) => {
      const key = connectorFieldKey(field);
      return (
        !otherMethodKeys.includes(key) && key !== ONEBOT_SEND_TOKEN && key !== ONEBOT_IPS
        && !ONEBOT_FEATURE_KEYS.includes(key)
      );
    }),
  ];
  const shown = new Set([...primary, ...interaction, ...stickerCollect, ...advanced].map(connectorFieldKey));
  const pending = fieldsForKeys(protocolFields, [...Object.keys(change.set), ...change.clear])
    .filter((field) => !shown.has(connectorFieldKey(field)));
  const invalid = (fields: ConnectorField[]) => fields.some((field) => connectorFieldKey(field) === form.fieldError);
  return (
    <div className="connector-groups">
      <label className="connector-method" htmlFor="onebot-method">
        <span>配置接法</span>
        <select id="onebot-method" className="connector-input" value={method}
          onChange={(event) => setChoice(event.target.value as OneBotMethod)}>
          <option value="reverse">反向 WebSocket</option>
          <option value="direct">正向 WebSocket</option>
          <option value="http">HTTP 上报</option>
        </select>
      </label>
      <div data-testid={`onebot-group-${method}`}>
        {method === 'reverse' ? (
          <p className="connector-group__note">OneBot 连接目标：<code>ws://&lt;Ling 地址&gt;:&lt;对外端口&gt;</code></p>
        ) : method === 'http' ? (
          <p className="connector-group__note">上报路径：<code>{eventsPath}</code></p>
        ) : null}
        <ul className="connector-fields">{primary.map((field) => renderField(field))}</ul>
      </div>
      <OneBotFeatureGroup
        id="interaction"
        title="群聊互动与消息解析"
        summary="合并转发怎么读，以及她能不能用贴表情、戳一戳这类轻互动回应。"
        fields={interaction}
        draft={form.draft}
        renderField={renderField}
      />
      <OneBotFeatureGroup
        id="sticker-collect"
        title="表情包自动采集"
        summary="从白名单群里收集反复出现的表情图，交给视觉模型识别情绪与梗。"
        fields={stickerCollect}
        draft={form.draft}
        renderField={renderField}
      />
      {advanced.length ? (
        <details key={`${method}-options`} className="connector-group" data-testid="onebot-group-advanced" open={invalid(advanced) || undefined}>
          <summary>高级设置与可选凭据</summary>
          <ul className="connector-fields">{advanced.map((field) => renderField(field))}</ul>
        </details>
      ) : null}
      {pending.length ? (
        <div className="connector-method-pending" data-testid="onebot-other-changes">
          <strong>其他接法中待保存的改动</strong>
          <ul className="connector-fields">{pending.map((field) => renderField(field))}</ul>
        </div>
      ) : null}
    </div>
  );
}

export function ConnectorCard({
  connector,
  panelConnector,
  instanceId,
  emptyFieldsReason = null,
  onSelectInstance,
  onInstanceView,
  cadence,
  onToggleCadence,
  ...form
}: ConnectorCardProps) {
  const presentation = emptyFieldsReason
    ? { label: '状态暂不可用', tone: 'neutral' }
    : describeConnectorStatus(connector.status, connector.status_reason);
  const editable = connector.editable;
  const change = useMemo(
    () => buildConnectorChange(connector.fields, form.draft, form.clearKeys),
    [connector.fields, form.draft, form.clearKeys],
  );
  /**
   * 列表上要给哪些实例画脏标。
   *
   * 卡片是**每个 scope 一张**，而它的表单此刻属于 `instanceId` 那个实例——
   * 所以这里能确定"当前这个实例有没有未保存改动"（`change.dirty` /
   * `form.clearKeys`）。别的实例的草案也存在页面里，但卡片看不到，因此这里
   * 只报自己这一份；面板会把外部给的与自算的取并集。
   *
   * 为什么必须从这里给：从前面板拿**自己**的 `forms` 算脏标，而字段输入框读写
   * 的是页面的 `forms`——于是"卡片写着有未保存改动、列表上却没有脏标"。
   */
  const dirtyInstanceIds = useMemo(() => {
    const out = new Set<string>();
    const id = instanceId ?? DEFAULT_INSTANCE_ID;
    if (change.dirty || form.clearKeys.length > 0) out.add(id);
    return out;
  }, [change.dirty, form.clearKeys, instanceId]);
  const verifyState = connector.activation?.state ?? null;
  const [settingsOpen, setSettingsOpen] = useState(true);
  const submit = () => {
    if (!form.saving) form.onSave();
  };

  return (
    <section
      className={`connector-card connector-card--${presentation.tone}`}
      data-testid={`connector-${connector.id}`}
      data-status={connector.status}
      aria-labelledby={`connector-${connector.id}-title`}
    >
      <div className="connector-card__head">
        <h2 className="connector-card__title" id={`connector-${connector.id}-title`}>
          {PLATFORM_NAMES[connector.id] ?? connector.label}
        </h2>
        <span
          className={`connector-status connector-status--${presentation.tone}`}
          data-testid={`connector-${connector.id}-status`}
        >
          {presentation.tone === 'ok' ? <CheckIcon /> : null}
          {presentation.label}
        </span>
      </div>

      {!emptyFieldsReason ? (
        <div className="connector-card__diagnosis" data-testid={`connector-${connector.id}-diagnosis`}>
          <p className="connector-card__reason" data-testid={`connector-${connector.id}-reason`}>
            {renderInlineCode(connector.status_message)}
          </p>
          {connector.guidance ? (
            <p className="connector-card__next" data-testid={`connector-${connector.id}-guidance`}>
              {renderInlineCode(connector.guidance)}
            </p>
          ) : null}
        </div>
      ) : null}

      {/*
        实例面板放在「配置项」**之前**：实例是账号级的，字段是账号内的配置。
        顺序反过来会让人以为"先改字段、再选账号"——实际保存是写进当前选中的
        那个实例的，选错了会把 A 的值存到 B 上。
      */}
      <ConnectorInstancePanel
        scope={connector.id}
        connector={panelConnector ?? connector}
        canEdit={editable}
        pageBusy={form.saving}
        onSelectInstance={onSelectInstance}
        onInstanceView={onInstanceView}
        dirtyInstanceIds={dirtyInstanceIds}
      >
          <PlatformCapabilities scope={connector.id} />
          <details
            className="connector-settings"
            open={settingsOpen}
            onToggle={(event) => setSettingsOpen(event.currentTarget.open)}
          >
            <summary><SlidersIcon /><h3 className="connector-card__subtitle">连接设置</h3></summary>
            <form
              className="connector-form"
              // `key` 带上当前实例：切实例时 React **重建**这个表单子树，任何内部
              // 残留（将来有人加一个不受控输入/useState 缓冲）都带不过来。这是防串
              // 草稿的第二道闸，第一道是 `(scope, instanceId)` 分区键。
              //
              // **只加在这里，不能加在卡片或面板上**：那会连面板一起重建，面板的
              // 选中态与列表会被打回初始值（选中态变 null、列表退回 loading），
              // 切实例时看起来像"点一下就全清空了"。
              key={`${connector.id}::${instanceId ?? ''}`}
              onSubmit={(event) => {
                event.preventDefault();
                submit();
              }}
            >
              {emptyFieldsReason ? (
                <p
                  className="connector-form__note connector-form__note--warn"
                  role="status"
                  data-testid={`connector-${connector.id}-fields-unverified`}
                >
                  {emptyFieldsReason}
                </p>
              ) : null}
              <ConnectorFields connector={connector} instanceId={instanceId} form={form} change={change.change} renderField={(field, extras) => {
                  const key = field.key || field.name;
                  return (
                    <FieldRow
                      key={key}
                      field={field}
                      draft={form.draft[key]}
                      cleared={form.clearKeys.includes(key)}
                      disabled={!editable || form.saving}
                      invalid={form.fieldError === key}
                      onEdit={(value) => form.onEdit(key, value)}
                      onToggleClear={() => form.onToggleClear(key)}
                      inactiveNote={extras?.inactiveNote ?? null}
                    />
                  );
              }} />

        <div className="connector-form__actions" role="group" aria-label="保存">
                <button
                  type="submit"
                  className="button button--primary button--small"
                  disabled={!editable || form.saving || form.saveDisabled === true}
                  data-testid={`connector-${connector.id}-save`}
                >
                  {form.saving ? '保存中…' : '保存并生效'}
                </button>
                <button
                  type="button"
                  className="button button--small"
                  disabled={!editable || form.saving}
                  data-testid={`connector-${connector.id}-revert`}
                  onClick={form.onResetDraft}
                >
                  撤销修改
                </button>
                <button
                  type="button"
                  className="button button--small"
                  disabled={form.saving}
                  data-testid={`connector-${connector.id}-reload`}
                  onClick={form.onReload}
                >
                  <RefreshIcon /> 刷新状态
                </button>
                <span className="connector-form__note" data-testid={`connector-${connector.id}-note`}>
                  {form.formNote ??
                    (editable
                      ? change.dirty
                        ? '有未保存的改动'
                        : /*
                           * 保存被**挡下**时（"没有要保存的改动"这类 `warn`）必须说一句，
                           * 否则用户点了保存却什么反应都没有。
                           *
                           * 但**只有 `warn` 走这里**：`ok`（"已生效…"）已经由上面那块
                           * 通知区显示，挤进这一行会把版本号顶掉——而版本号是"这次生效的
                           * 是哪一版"的唯一可见证据，既有浏览器测试正是拿它断言的
                           * （`connectors.browser.test.tsx`：保存后 note 含"当前版本 4"）。
                           */
                          (form.notice?.tone === 'warn' ? form.notice.text : null) ??
                          (form.saveDisabled
                            ? '实例版本暂不可用，请刷新状态'
                            : `当前版本 ${connector.generation} · ${describeVerifyState(verifyState)}`)
                      : '只有所有者可以修改')}
                </span>
              </div>
            </form>
          </details>

        {ASYNC_CADENCE_SCOPES.has(connector.id) ? (
          <AsyncPrivateCadenceSection
            scope={connector.id}
            cadence={cadence}
            canEdit={editable}
            onToggle={onToggleCadence}
          />
        ) : null}

        {form.notice ? (
          <Notice
            notice={form.notice}
            testId={`connector-${connector.id}-notice`}
            onReload={form.onReload}
          />
        ) : null}
      </ConnectorInstancePanel>
    </section>
  );
}

/* ------------------------------------------------------------------ 白名单组 */

/**
 * 「出入许可」组：`LING_ACCESS_MODE` / `LING_ACCESS_LIST`。
 *
 * 它不是一个"渠道"（后端也把它单独放在 `ConnectorsOut.access` 里，不混进
 * `connectors`），所以用一张更小的卡：没有四态、没有运行时数字，但同样参与
 * generation 与 `If-Match`，改动同样立刻生效（只是不重建长连接）。
 */
export function AccessCard({
  group,
  compact = false,
  ...form
}: ConnectorFormProps & { group: ConnectorAccessGroup; compact?: boolean }) {
  const editable = group.editable;
  const change = useMemo(
    () => buildConnectorChange(group.fields, form.draft, form.clearKeys),
    [group.fields, form.draft, form.clearKeys],
  );
  const mode = group.fields.find((field) => field.key === 'LING_ACCESS_MODE');
  const list = group.fields.find((field) => field.key === 'LING_ACCESS_LIST');
  const items = list ? listValueOf(list) : [];
  const groupsField = group.fields.find((field) => field.key === 'LING_ACCESS_GROUPS');
  const groups = groupsField ? listValueOf(groupsField) : [];
  const activeMode = mode ? textValueOf(mode) || 'off' : null;
  const draftMode = form.draft.LING_ACCESS_MODE;
  const listMode = draftMode?.kind === 'select' || draftMode?.kind === 'text' ? draftMode.value : activeMode;
  const [inspect, showLists] = useState(false);
  const listsPending = ['LING_ACCESS_LIST','LING_ACCESS_GROUPS'].some(key => Object.hasOwn(change.change.set,key) || change.change.clear.includes(key));
  const foldable = compact && listMode === 'off' && !form.fieldError && !listsPending;
  const folded = foldable && !inspect;
  return (
    <section
      className="connector-card connector-card--neutral"
      data-testid="connector-access"
      aria-labelledby="connector-access-title"
    >
      <div className="connector-card__head">
        <h2 className="connector-card__title" id="connector-access-title">
          {compact ? '谁能使用 Ling' : '出入许可（谁能跟她说话）'}
        </h2>
        <span
          className="connector-status connector-status--neutral"
          data-testid="connector-access-status"
        >
          {describeVerifyState(group.activation?.state ?? null)}
        </span>
      </div>
      <p className="connector-card__hint">
        名单供支持访问限制的渠道共用。
      </p>
      <p className="connector-card__reason" data-testid="connector-access-reason">
        <strong>当前生效：</strong>
        {activeMode === 'off' ? '不限制' : activeMode === 'whitelist' ? '白名单' : activeMode === 'blacklist' ? '黑名单' : '未确认'}
        {list ? `，发送者名单 ${items.length} 项` : ''}
        {groupsField ? `，群聊名单 ${groups.length} 项` : ''}
        {activeMode === 'whitelist' && groupsField && groups.length === 0
          ? '。没有列入任何群；只有名单内的发送者可以触发回复，其他群友即使 @ 也只旁听。'
          : ''}
        {activeMode === 'whitelist' && list && groupsField && items.length === 0 && groups.length === 0
          ? '白名单模式要求发送者或群聊名单至少填写一项。'
          : ''}
      </p>

      {!compact && <h3 className="connector-card__subtitle">配置项</h3>}
      <form
        className="connector-form"
        onSubmit={(event) => {
          event.preventDefault();
          if (!form.saving) form.onSave();
        }}
      >
        <ul className="connector-fields">
          {group.fields.map((field) => {
            const key = field.key || field.name;
            if (folded && (key==='LING_ACCESS_LIST' || key==='LING_ACCESS_GROUPS')) return null;
            return (
              <FieldRow
                key={key}
                field={field}
                draft={form.draft[key]}
                cleared={form.clearKeys.includes(key)}
                disabled={!editable || form.saving}
                invalid={form.fieldError === key}
                onEdit={(value) => form.onEdit(key, value)}
                onToggleClear={() => form.onToggleClear(key)}
              />
            );
          })}
        </ul>
        {foldable && <button className="ghost-button" type="button" aria-expanded={!folded} onClick={()=>showLists(!inspect)}>{folded?'查看未启用的名单':'收起名单'}</button>}
        <div className="connector-form__actions" role="group" aria-label="保存">
          <button
            type="submit"
            className="button button--primary button--small"
            disabled={!editable || form.saving || !change.dirty}
            data-testid="connector-access-save"
          >
            {form.saving ? '保存中…' : '保存访问范围'}
          </button>
          <button
            type="button"
            className="button button--small"
            style={{display:change.dirty?'':'none'}} disabled={!editable || form.saving}
            data-testid="connector-access-revert"
            onClick={form.onResetDraft}
          >
            撤销修改
          </button>
          <button
            type="button"
            className="button button--small"
            disabled={form.saving}
            data-testid="connector-access-reload"
            onClick={form.onReload}
          >
            <RefreshIcon /> 刷新状态
          </button>
          <span className="connector-form__note" data-testid="connector-access-note">
            {form.formNote ??
              (editable
                ? change.dirty
                  ? '有未保存的改动'
                  : `当前版本 ${group.generation}`
                : '只有所有者可以修改')}
          </span>
        </div>
      </form>

      {form.notice ? (
        <Notice notice={form.notice} testId="connector-access-notice" onReload={form.onReload} />
      ) : null}
    </section>
  );
}

/* ------------------------------------------------------------------ 页面 */

function fieldInArea(field: ConnectorField, area: ChannelArea) {
  const key = connectorFieldKey(field);
  if (isInheritedCapability(field)) return area === 'access' && hasCapabilityRestriction(field);
  if (key === 'LING_QQBOT_ACCEPT_FULL_GROUP') return area === 'access';
  if (key === 'LING_QQBOT_PROACTIVE' || key === 'LING_QQBOT_OWN_GROUP_RECALL') return area === 'access';
  if (area === 'connections') return !ONEBOT_FEATURE_KEYS.includes(key);
  if (area === 'access') return key === 'LING_ONEBOT_POKE_BYSTANDER_ENABLED';
  if (area === 'stickers') return (ONEBOT_STICKER_COLLECT_KEYS as readonly string[]).includes(key);
  return (ONEBOT_INTERACTION_KEYS as readonly string[]).includes(key) && key !== 'LING_ONEBOT_POKE_BYSTANDER_ENABLED';
}

function ConnectionFields({ connector, instanceId, form, area, enabled }: {
  connector: ConnectorView; instanceId: string; form: ConnectorFormProps; area: ChannelArea; enabled: boolean;
}) {
  const { dirty, change } = buildConnectorChange(connector.fields, form.draft, form.clearKeys);
  const editable = connector.editable && !form.saving;
  const renderField = (field: ConnectorField) => {
    const key = connectorFieldKey(field);
    if (hasCapabilityRestriction(field)) {
      const restoring = change.set[key] === true;
      const proactive = key === 'LING_ONEBOT_PROACTIVE';
      return <li key={key} className="ch-note">
        <div>{proactive
          ? (restoring ? '保存后沿用主动联系与免打扰设置。' : '旧配置限制了此账号的主动联系。')
          : (restoring ? '保存后恢复群聊支持。接收和发言权限保持原样。' : '旧配置限制了此账号的群聊功能。')}</div>
        {connector.editable && field.editable && !restoring &&
          <button className="ch-plain" type="button" disabled={!editable || form.saveDisabled}
            onClick={() => form.onEdit(key, { kind: 'switch', value: true })}>{proactive ? '恢复主动联系能力' : '恢复群聊支持'}</button>}
      </li>;
    }
    return <FieldRow key={key} field={field} draft={form.draft[key]} cleared={form.clearKeys.includes(key)}
      disabled={!editable || !field.editable || form.saveDisabled === true} invalid={form.fieldError === key} onEdit={value => form.onEdit(key, value)}
      onToggleClear={() => form.onToggleClear(key)} inactiveNote={inactiveFieldNote(key, form.draft)} />;
  };
  const notice = form.notice && <Notice notice={form.notice} testId={`connector-${connector.id}-notice`} onReload={form.onReload} />;
  if (area === 'connections' && connector.id === 'onebot' && connector.fields.some(f => connectorFieldKey(f) === TRANSPORT)) {
    const saved = savedOneBot(connector);
    if (!saved) return <p role="alert">无法识别当前 OneBot 接法，请检查服务端配置。</p>;
    return <OneBotConnection connector={connector} saved={saved} instanceId={instanceId} enabled={enabled}
      form={form} renderField={renderField} notice={notice} />;
  }
  return <form className="connection-fields connector-form" onSubmit={event => {
    event.preventDefault();
    if (dirty && editable && !form.saveDisabled) form.onSave();
  }}>
    {area === 'connections' ? <ConnectorFields connector={connector} instanceId={instanceId}
      form={form} change={change} renderField={renderField} /> :
      <ul className="connector-fields">{connector.fields.map(renderField)}</ul>}
    {notice}
    {connector.editable && <div className="ch-actions">
      {dirty && <button type="button" className="ch-text" disabled={form.saving} onClick={form.onResetDraft}>撤销修改</button>}
      <button className="ch-button" data-testid={`connector-${connector.id}-save`}
        disabled={!dirty || !editable || form.saveDisabled}>{form.saving ? '保存中…' : area === 'access' ? '保存账号权限' : '保存设置'}</button>
    </div>}
  </form>;
}

interface PendingState {
  saving: boolean;
  notice: SaveNotice | null;
  fieldError: string | null;
}

const IDLE: PendingState = { saving: false, notice: null, fieldError: null };

export function ConnectorsPage({ onBack, onDirtyChange, embedded = false, area = 'connections' }: ConnectorsPageProps) {
  const [state, setState] = useState<LoadState>({ status: 'loading' });
  const [platform, setPlatform] = useState<string | null>(null);
  const [forms, setForms] = useState<Record<string, FormState>>({});
  /**
   * 每个 scope 当前选中的实例。面板上报、页面存——保存要用它拼 `?instance_id=`，
   * 草案分区也要用它。
   *
   * 默认 `default`：面板第一帧选中后端排序第一个（默认实例排最前），在它上报
   * 之前保存只会落到默认实例上，与升级前（`PUT` 不带 `instance_id`）等价。
   */
  const [selectedInstance, setSelectedInstance] = useState<Record<string, string>>({});
  /**
   * 面板按选中实例重读到的字段视图：`scope → 该实例的字段`。
   *
   * 页面级 GET 只带默认实例的视图；非默认实例的"已保存的值"只有面板按
   * `?instance_id=` 读得到，所以由面板回灌到页面，页面再拿它给卡片当字段来源，
   * 并在切换（或视图迟到）时用**这个实例自己的值**建草案。
   */
  const [instanceViews, setInstanceViews] = useState<Record<string, ConnectorView>>({});
  /**
   * `scope → 选中实例的视图**不可得**`（读取失败，或响应没回显实例）。
   *
   * 与"这个实例确实什么都没配"是两件事，界面上也不能一样：前者要把输入框
   * 空着**并说明为什么空**，否则空表单会被读成"它真的是空的"。字段与 generation
   * 也必须一起保存，避免把实例字段和页面默认实例的并发版本拼在一起。
   */
  const [instanceUnverified, setInstanceUnverified] = useState<Record<string, boolean>>({});
  const [pending, setPending] = useState<Record<string, PendingState>>({});
  const [resetting, setResetting] = useState(false);
  const [resetNotice, setResetNotice] = useState<SaveNotice | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);
  const [cadence, setCadence] = useState<AsyncCadenceState>(INITIAL_CADENCE);
  const cadenceSaving = useRef(false);

  const body = state.status === 'ready' ? state.body : null;
  const canEdit = body?.can_edit === true;
  // 自动采集与消息工具的表单按账号分开存放。离开该分区时仍需标记其他账号的草稿。
  useEffect(() => {
    if (!onDirtyChange || !body || (area !== 'stickers' && area !== 'tools')) return;
    const primary = body.connectors.find(view => view.id === 'onebot');
    const views = { ...instanceViews, [instanceFormKey('onebot', DEFAULT_INSTANCE_ID)]: primary };
    onDirtyChange(Object.entries(views).some(([key, view]) => {
      const form = forms[key];
      if (!form || view?.id !== 'onebot') return false;
      const fields = view.fields.filter(field => fieldInArea(field, area));
      return buildConnectorChange(fields, form.draft, form.clearKeys).dirty;
    }));
  }, [area, body, forms, instanceViews, onDirtyChange]);
  /*
   * 直播间：**不是**后端 `connectors[]` 里的 scope，所以不能混进 `platforms`
   * 那份数组（那份的每一项都对应 `?instance_id=` 与字段视图）。它作为左栏的
   * 同级一项单独渲染，列表自己读。
   */
  const rooms = useLiveRooms(area === 'connections');
  // Only pre-instance servers lack the resolved per-scope identities.
  const legacy = body !== null && !body.instances && area === 'connections';
  const platforms = [...(body?.connectors.map(({ id, label }) => ({ id, label })) ?? []),
    ...(canEdit ? [{ id: 'live', label: '直播间' }] : []),
    ...(body?.access ? [{ id: 'access', label: '出入许可' }] : [])];
  const activePlatform = platforms.some(({ id }) => id === platform) ? platform
    : body?.connectors.find(({ configured }) => configured)?.id ?? platforms[0]?.id;
  /**
   * 左栏那个点：有已启用的房间 = 绿；只有停用的 = 黄；一个都没有 = 灰。
   * 不给"已连接"——舞台连接是瞬时的，把它画成常绿点会让人以为随时在推流。
   */
  const liveDot = !rooms.connectors?.length ? null
    : rooms.connectors.some((item) => item.enabled) ? 'connected' : 'configured_disconnected';

  /** 某个 scope 当前选中的实例 id（没有选中时按默认实例）。 */
  const instanceOf = useCallback(
    (scope: string) => selectedInstance[scope] ?? DEFAULT_INSTANCE_ID,
    [selectedInstance],
  );

  /**
   * 重新读一次 GET。
   *
   * `resetDrafts` 为真时丢弃默认实例的草案（刷新 = 按服务端现状重填）；为假时
   * 保留用户正在改的内容（保存失败后他还要接着改）。**notice 不动**：那条描述
   * 的是"上一次保存怎么了"，刷新不会让它过期，反而正是 409 之后要留下的信息。
   *
   * 非默认实例的草案**一律保留**：页面级 GET 不带实例，这里拿不到它们的现状，
   * 丢弃就等于悄悄替用户撤销了输入。
   */
  const reload = useCallback(async (resetDrafts: boolean, savedKey?: string) => {
    try {
      const next = await api.connectors();
      setState({ status: 'ready', body: next });
      setForms((previous) => {
        const fresh = formsOf(next);
        if (savedKey) {
          const saved = fresh[savedKey];
          return saved ? { ...previous, [savedKey]: saved } : previous;
        }
        if (resetDrafts) {
          const kept: Record<string, FormState> = {};
          for (const [key, form] of Object.entries(previous)) {
            if (!Object.prototype.hasOwnProperty.call(fresh, key)) kept[key] = form;
          }
          return { ...kept, ...fresh };
        }
        // The page response has no per-account fields for secondary connections.
        return { ...fresh, ...previous };
      });
    } catch (err) {
      if (resetDrafts) setState({ status: 'error', error: explainError(err) });
    }
  }, []);

  const load = useCallback(async () => {
    setState({ status: 'loading' });
    await reload(true);
  }, [reload]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!legacy) return;
    let active = true;
    void api
      .settingsConfig()
      .then((config) => {
        if (!active) return;
        const merge = config.dialogue?.inbound_merge_enabled;
        const available = config.dialogue?.reply_when_available;
        if (typeof merge !== 'boolean' || typeof available !== 'boolean') {
          setCadence({ ...INITIAL_CADENCE, status: 'unavailable' });
          return;
        }
        setCadence({
          ...INITIAL_CADENCE,
          status: 'ready',
          inboundMergeEnabled: merge,
          replyWhenAvailable: available,
        });
      })
      .catch(() => {
        if (!active) return;
        setCadence({ ...INITIAL_CADENCE, status: 'unavailable' });
      });
    return () => {
      active = false;
    };
  }, [legacy]);

  const toggleCadence = async (key: CadenceKey, nextValue: boolean) => {
    if (!canEdit || cadence.status !== 'ready' || cadenceSaving.current) return;
    cadenceSaving.current = true;
    setCadence((current) => ({ ...current, saving: true, feedback: null, error: null }));

    let nextMerge = cadence.inboundMergeEnabled === true;
    let nextAvailable = cadence.replyWhenAvailable === true;
    if (key === 'inbound_merge_enabled') {
      nextMerge = nextValue;
      if (!nextValue && nextAvailable) nextAvailable = false;
    } else {
      nextAvailable = nextValue;
      if (nextValue && !nextMerge) nextMerge = true;
    }

    const nextDialogue = {
      inbound_merge_enabled: nextMerge,
      reply_when_available: nextAvailable,
    };

    try {
      const draft = await api.saveDraft({ dialogue: nextDialogue });
      const blocking = draft.validation_errors.filter(
        (issue) => (issue.severity ?? 'error') === 'error',
      );
      if (blocking.length > 0) {
        setCadence((prev) => ({
          ...prev,
          saving: false,
          error: blocking.map((e) => e.message).join('；'),
        }));
        return;
      }
      await api.publish(draft.revision);
      const refreshed = await api.settingsConfig();
      const updated = refreshed.dialogue ?? nextDialogue;
      setCadence({
        status: 'ready',
        inboundMergeEnabled:
          typeof updated.inbound_merge_enabled === 'boolean'
            ? updated.inbound_merge_enabled
            : nextMerge,
        replyWhenAvailable:
          typeof updated.reply_when_available === 'boolean'
            ? updated.reply_when_available
            : nextAvailable,
        saving: false,
        feedback: '已保存并发布：下一轮异步私聊起生效。',
        error: null,
      });
    } catch (err) {
      const explained = explainError(err);
      setCadence((prev) => ({
        ...prev,
        saving: false,
        error: explained.hint ? `${explained.reason}（${explained.hint}）` : explained.reason,
      }));
    } finally {
      cadenceSaving.current = false;
    }
  };

  /**
   * 面板上报：它按实例读到了什么。
   *
   * 只报选中、不报视图的话，切换后卡片没有这个实例的字段可分。收到视图后
   * 立刻按它建草案；拿不到视图就走"不可得"那条路：输入框空着、并说明为什么
   * 空。**空着是诚实的，画出默认实例的值不是。**
   *
   * `instanceViews`（字段 + generation）与 `instanceUnverified`（能不能当真）必须成对
   * 更新：只改一份就会出现"空表单看起来像这个实例真的没配"。
   */
  const handleInstanceView = useCallback(
    (scope: string, instanceId: string, view: ConnectorView | null) => {
      if (instanceId === DEFAULT_INSTANCE_ID) return;
      /*
       * 键**必须带 instanceId**。
       *
       * 从前这里是 `instanceFields[scope]`、`instanceUnverified[scope]`——一个
       * scope 只能记住"最后一次读到的那个实例"的字段。于是：
       *
       *   alpha（已保存 …21）→ 切 beta（读到 …22，写进 instanceFields['onebot']）
       *   → 切回 alpha
       *
       * 切回时页面拿到的 `fields` 还是 **beta 的 …22**，而 `form.draft` 是
       * alpha 的。用户看到的是 B 的值，点保存就把 B 的配置写进了 A——
       * 交接书点名的那个雷的**镜像形态**（显示 B、存进 A）。
       *
       * `instanceFormKey` 早就是 `(scope, instanceId)` 分区的，只有这两份没跟上。
       */
      const viewKey = instanceFormKey(scope, instanceId);
      setInstanceViews((previous) => {
        if (view === null) {
          if (!Object.prototype.hasOwnProperty.call(previous, viewKey)) return previous;
          const next = { ...previous };
          delete next[viewKey];
          return next;
        }
        if (previous[viewKey] === view) return previous;
        return { ...previous, [viewKey]: view };
      });
      setInstanceUnverified((previous) => {
        const was = previous[viewKey] === true;
        if (view === null) {
          return was ? previous : { ...previous, [viewKey]: true };
        }
        if (!was) return previous;
        const next = { ...previous };
        delete next[viewKey];
        return next;
      });
      setForms((previous) => ensureInstanceForm(previous, scope, instanceId, view?.fields ?? []));
    },
    [],
  );

  const refreshInstanceView = useCallback(
    async (scope: string, instanceId: string) => {
      const formKey = instanceFormKey(scope, instanceId);
      const dropSavedDraft = () => {
        setForms((previous) => {
          if (!Object.prototype.hasOwnProperty.call(previous, formKey)) return previous;
          const next = { ...previous };
          delete next[formKey];
          return next;
        });
      };
      try {
        const body = await api.connectors(instanceId);
        const view = (body.instances?.[scope] ?? body.instance_id) === instanceId ? connectorViewOf(body, scope) : null;
        handleInstanceView(scope, instanceId, view);
        if (view === null) {
          dropSavedDraft();
          return;
        }
        setForms((previous) => ({
          ...previous,
          [formKey]: { draft: draftFromFields(view.fields), clearKeys: [] },
        }));
      } catch {
        handleInstanceView(scope, instanceId, null);
        dropSavedDraft();
      }
    },
    [handleInstanceView],
  );

  const selectInstance = useCallback((scope: string, instanceId: string) => {
    setSelectedInstance((previous) =>
      previous[scope] === instanceId ? previous : { ...previous, [scope]: instanceId },
    );
  }, []);

  /**
   * 编辑某个 `(scope, instanceId)` 的一项。
   *
   * `instanceId` **由调用方显式传入**（取自渲染这一帧所用的实例），不在回调里
   * 现读 `selectedInstance`：回调可能晚于一次切换执行，现读会把 A 的输入写进
   * 刚刚选中的 B——这正是要防的那个串稿。
   */
  const editField = useCallback(
    (scope: string, instanceId: string, key: string, value: FieldDraft, baseline?: FormState) => {
      setForms((previous) => {
        const current = previous[instanceFormKey(scope, instanceId)];
        const form = current?.editedGeneration === undefined && baseline ? baseline : current;
        if (!form) return previous;
        // 一旦手工编辑这一项，就不再是"待清除"。
        return {
          ...previous,
          [instanceFormKey(scope, instanceId)]: {
            ...form,
            draft: { ...form.draft, [key]: value },
            clearKeys: form.clearKeys.filter((item) => item !== key),
          },
        };
      });
      setPending((previous) => ({
        ...previous,
        [instanceFormKey(scope, instanceId)]: { ...(previous[instanceFormKey(scope, instanceId)] ?? IDLE), notice: null, fieldError: null },
      }));
    },
    [],
  );

  const toggleClear = useCallback((scope: string, instanceId: string, key: string, baseline?: FormState) => {
    const formKey = instanceFormKey(scope, instanceId);
    setForms((previous) => {
      const current = previous[formKey];
      const form = current?.editedGeneration === undefined && baseline ? baseline : current;
      if (!form) return previous;
      const on = form.clearKeys.includes(key);
      const draft = form.draft[key];
      return {
        ...previous,
        [formKey]: {
          ...form,
          // 清除密钥时把输入框里没保存的内容一起清掉：留着它会让"清除"
          // 与"我要设置新值"这两种意图混在同一个表单里。
          draft:
            draft?.kind === 'secret'
              ? { ...form.draft, [key]: { kind: 'secret', value: '' } }
              : form.draft,
          clearKeys: on ? form.clearKeys.filter((item) => item !== key) : [...form.clearKeys, key],
        },
      };
    });
    setPending((previous) => ({
      ...previous,
      [instanceFormKey(scope, instanceId)]: { ...(previous[instanceFormKey(scope, instanceId)] ?? IDLE), notice: null, fieldError: null },
    }));
  }, []);

  /**
   * 撤销某个 `(scope, instanceId)` 的改动。
   *
   * 非默认实例的"已保存的值"页面级 GET 拿不到，只有面板按实例读回的那份
   * （`instanceViews[instanceFormKey(scope, instanceId)]`）。两处都没有就退化成空表单（"撤销"不是"回填
   * 别人的值"）。
   */
  const revertDraft = useCallback(
    (scope: string, instanceId: string, fields: ConnectorField[]) => {
      setForms((previous) => ({
        ...previous,
        [instanceFormKey(scope, instanceId)]: { draft: draftFromFields(fields), clearKeys: [] },
      }));
      setPending((previous) => ({ ...previous, [instanceFormKey(scope, instanceId)]: { ...IDLE } }));
    },
    [],
  );

  /**
   * 保存一个 `(scope, instanceId)`。
   *
   * **不乐观更新**：只有 `state==='active'` 才算生效，且生效后一定要重新读 GET
   * （卡片状态来自服务端，不能本地拼）。
   *
   * `instanceId` 显式传入并原样作为 `PUT` 的 query 参数：草案分区键、请求参数、
   * 生效后重建草案用的字段，三者必须是**同一个**实例——少一处就会出现
   * "改了 A、存到 B、界面还画着 A 的草稿"。
   */
  const save = useCallback(
    async (
      scope: string,
      instanceId: string,
      fields: ConnectorField[],
      generation: number,
      onebot?: OneBotSave,
      implicit = false,
    ) => {
      const formKey = instanceFormKey(scope, instanceId);
      const form = forms[formKey];
      if (!form) return;
      const { change } = onebot ?? buildConnectorChange(fields, form.draft, form.clearKeys);
      if (Object.keys(change.set).length === 0 && change.clear.length === 0) {
        setPending((previous) => ({
          ...previous,
          [formKey]: {
            saving: false,
            fieldError: null,
            notice: {
              tone: 'warn',
              text: '没有要保存的改动。',
              detail: '填入新的值（或点「清除」）之后再来保存。',
            },
          },
        }));
        return;
      }
      setPending((previous) => ({
        ...previous,
        [formKey]: { saving: true, notice: null, fieldError: null },
      }));
      try {
        // access 没有账号选择器；“default”只是本地草稿分区，不是远端实例。
        const target = scope === 'access' || (onebot && implicit && instanceId === DEFAULT_INSTANCE_ID) ? undefined : instanceId;
        const result = await api.saveConnectorConfig(scope, change, generation, target);
        const settled = result.state === 'active' || result.state === 'unchanged';
        let notice = describeChangeResult(result);
        if (settled && onebot) {
          notice = {tone:'ok', text:'已保存连接设置。实际收发请看连接状态和发送回执。'};
          if (onebot.enable) {
            try {
              await api.setConnectorInstanceEnabled(scope, instanceId, true, result.generation);
            } catch {
              notice = {tone:'warn', text:'配置已保存，未确认启用成功。请刷新状态，若仍停用，请在「更多操作」启用连接。', retryWithReload:true};
            }
          }
        }
        // 只有真正生效（或确实什么都没变）才丢掉草案；rolled_back / degraded
        // 一律保留用户填的内容，方便他改完再存。
        if (settled) {
          if (instanceId === DEFAULT_INSTANCE_ID) {
            setForms((previous) => ({
              ...previous,
              [formKey]: { draft: draftFromFields(fields), clearKeys: [] },
            }));
          } else {
            await refreshInstanceView(scope, instanceId);
          }
        }
        await reload(false, settled ? formKey : undefined);
        setPending((previous) => ({
          ...previous,
          [formKey]: { saving: false, notice, fieldError: null },
        }));
      } catch (err) {
        const notice = describeSaveError(err);
        setPending((previous) => ({
          ...previous,
          [formKey]: {
            saving: false,
            notice,
            fieldError: notice.tone === 'error' ? connectorErrorField(err) : null,
          },
        }));
      }
    },
    [forms, refreshInstanceView, reload],
  );

  const runReset = useCallback(async () => {
    setResetting(true);
    setResetNotice(null);
    try {
      const result = await api.resetConnectorConfig();
      setResetNotice(describeResetResult(result));
      await reload(true);
    } catch (err) {
      const explained = explainError(err);
      setResetNotice({
        tone: 'error',
        text: '恢复默认失败，配置没有改动。',
        detail: explained.reason,
      });
    } finally {
      setResetting(false);
      setConfirmReset(false);
    }
  }, [reload]);

  const anySaving = resetting || Object.values(pending).some((item) => item.saving);

  /**
   * 渲染一张卡片需要的表单状态。
   *
   * `instanceId` 与 `fields` 由调用方给出**同一个实例的**两样东西：
   * 草案按 `(scope, instanceId)` 取，字段视图是同一实例的已保存值。
   * 两者错配就是"在 B 的界面上画 A 的值"，所以放在一个参数位上一起传。
   */
  const formPropsFor = (
    scope: string,
    instanceId: string,
    fields: ConnectorField[],
    generation: number | null,
    implicit = false,
  ): ConnectorFormProps => {
    const now = pending[instanceFormKey(scope, instanceId)] ?? IDLE;
    const current = forms[instanceFormKey(scope, instanceId)];
    const transport = scope === 'onebot' && generation !== null && fields.some(f => connectorFieldKey(f) === TRANSPORT);
    const baseline = transport && current?.editedGeneration === undefined
      ? { draft: draftFromFields(fields), clearKeys: [], editedGeneration: generation } : undefined;
    const form = baseline ?? current;
    const stale = transport && form?.editedGeneration !== generation;
    return {
      draft: form?.draft ?? {},
      clearKeys: form?.clearKeys ?? [],
      onEdit: (key, value) => editField(scope, instanceId, key, value, baseline),
      onToggleClear: (key) => toggleClear(scope, instanceId, key, baseline),
      onResetDraft: () => revertDraft(scope, instanceId, fields),
      onSave: (onebot) => {
        if (!stale && generation !== null) void save(scope, instanceId, fields, generation, onebot, implicit);
      },
      saving: now.saving,
      saveDisabled: generation === null || stale,
      formNote: now.saving ? '正在保存：要等服务端切换完成才算生效…' : null,
      notice: stale ? {tone:'warn', text:'此账号的配置已更新。请刷新后重新核对要保存的内容。', retryWithReload:true} : now.notice,
      fieldError: now.fieldError,
      onReload: () => {
        if (instanceId === DEFAULT_INSTANCE_ID) {
          void load();
        } else {
          void Promise.all([reload(false), refreshInstanceView(scope, instanceId)]);
        }
      },
    };
  };

  if (!legacy && body) {
    return <ChannelWorkspace area={area} embedded={embedded} onBack={onBack} body={body} rooms={rooms}
      onView={handleInstanceView} views={instanceViews} saving={anySaving} reload={() => reload(false)}
      renderAccess={() => <AccessCard compact group={body.access}
        {...formPropsFor('access', DEFAULT_INSTANCE_ID, body.access.fields, body.access.generation)} />}
      renderFields={(connector, instanceId, enabled, implicit) => {
        const fields = connector.fields.filter(field => fieldInArea(field, area));
        if (!fields.length) return <p className="panel__note">此账号没有可用的设置。</p>;
        const form = formPropsFor(connector.id, instanceId, fields, connector.generation, implicit);
        return <ConnectionFields key={instanceFormKey(connector.id, instanceId)}
          connector={{...connector, fields}} instanceId={instanceId} form={form} area={area} enabled={enabled} />;
      }} />;
  }

  const pageActions = (
    <div className="connectors-page__actions">
      <button
        type="button"
        className="button button--small"
        data-testid="connectors-refresh"
        onClick={() => void load()}
        disabled={state.status === 'loading' || anySaving}
      >
        <RefreshIcon /> 刷新
      </button>
      {state.status === 'ready' ? (
        <span className="panel__count connector-refresh-time" data-testid="connectors-as-of">
          读取于 {formatAsOf(state.body.as_of)}
        </span>
      ) : null}
      {canEdit ? (
        <details className="connector-page-options">
          <summary>管理</summary>
          <button
            type="button"
            className="button button--small"
            data-testid="connectors-reset"
            disabled={anySaving}
            onClick={() => setConfirmReset(true)}
          >恢复默认</button>
        </details>
      ) : null}
    </div>
  );

  return (
    <section className={embedded ? 'connectors-page connectors-page--embedded' : 'page connectors-page'}>
      {embedded ? (
        <div className="connectors-page__bar">{pageActions}</div>
      ) : (
        <>
          <button type="button" className="back-link" onClick={onBack}>
            <ArrowLeftIcon /> 返回系统
          </button>

          <div className="connectors-page__head">
            <div>
              <h1 className="page__title">平台接入</h1>
              <p className="page__hint">连接平台账号，让 Ling 收发消息。</p>
            </div>
            {pageActions}
          </div>
        </>
      )}

      {/*
        这里原来是一个「自定义接入器」折叠块，管的是直播间的连接参数。
        它现在整体搬到了左栏「平台」列表里的「直播间」——同一件事不该有两个
        入口，而"我接了什么平台"这个问题的答案本来就该在那一列里。
      */}
      {state.status === 'ready' && !canEdit ? (
        <p className="panel__note" data-testid="connectors-readonly">
          当前账号不是所有者：可以看，但不能改。修改接入器需要所有者账号。
        </p>
      ) : null}

      {confirmReset ? (
        <div
          className="connector-confirm"
          role="alertdialog"
          aria-labelledby="connector-reset-title"
        >
          <strong id="connector-reset-title">恢复所有接入设置的默认值？</strong>
          <p>
            会回退到环境变量或代码默认值（不是清空成空白），并立刻按回退后的配置重建连接。
            这一步不能撤销。
          </p>
          <div className="connector-confirm__actions">
            <button
              type="button"
              className="button button--small button--danger"
              data-testid="connectors-reset-confirm"
              disabled={resetting}
              onClick={() => void runReset()}
            >
              {resetting ? '正在恢复…' : '确认恢复默认'}
            </button>
            <button
              type="button"
              className="button button--small"
              data-testid="connectors-reset-cancel"
              disabled={resetting}
              onClick={() => setConfirmReset(false)}
            >
              再想想
            </button>
          </div>
        </div>
      ) : null}

      {resetNotice ? <Notice notice={resetNotice} testId="connectors-reset-notice" /> : null}

      {state.status === 'error' ? (
        <div className="banner banner--error" role="status" data-testid="connectors-error">
          <AlertIcon />
          <div>
            <strong>{state.error.reason}</strong>
            {state.error.hint ? <div className="banner__detail">{state.error.hint}</div> : null}
          </div>
        </div>
      ) : null}

      {state.status === 'loading' ? (
        <p className="panel__note" data-testid="connectors-loading">
          正在读取各渠道的配置与连接状态…
        </p>
      ) : null}

      {state.status === 'ready' && state.body.connectors.length === 0 ? (
        <p className="panel__note" data-testid="connectors-empty">
          后端没有返回任何接入器。这通常意味着服务端版本比这个页面旧，先确认版本。
        </p>
      ) : null}

      {state.status === 'ready' ? (
        <div className="connectors-workspace">
          <ConnectorNavigation
            connectors={state.body.connectors}
            selected={activePlatform ?? undefined}
            hasAccess={Boolean(state.body.access)}
            hasLive={canEdit}
            liveStatus={liveDot}
            onSelect={setPlatform}
          />
          <div className="connectors-workspace__main">
            {state.body.connectors.map((connector) => {
              const instanceId = instanceOf(connector.id);
              const instanceView =
                instanceId === DEFAULT_INSTANCE_ID
                  ? null
                  : instanceViews[instanceFormKey(connector.id, instanceId)] ?? null;
              /*
               * 卡片画哪个实例的字段：选中的是默认实例 → 页面级视图（本来就是它的）；
               * 其余 → 面板按 `?instance_id=` 读回、且**能证明**属于它的那份。
               * 还没有那份视图时用**空字段列表**，让输入框空着——画默认实例的值
               * 会让人以为 B 已经配好了，那正是"名字比实现强"。
               */
              const fields =
                instanceId === DEFAULT_INSTANCE_ID
                  ? connector.fields
                  : (instanceView?.fields ?? []);
              const generation =
                instanceId === DEFAULT_INSTANCE_ID ? connector.generation : (instanceView?.generation ?? null);
              const view: ConnectorView =
                instanceId === DEFAULT_INSTANCE_ID
                  ? connector
                  : instanceView ?? { ...connector, fields, runtime: { connections: null, received: null } };
              return (
                <div key={connector.id} className="connector-workspace" hidden={activePlatform !== connector.id}>
                  <ConnectorCard
                    /*
                     * 卡片本身**不**带 `key={instanceId}`：那会连面板一起重建，
                     * 面板的选中态和列表会被打回初始值。切实例的"物理隔离"由表单
                     * 子树自己的 `key` 负责（见卡片里 `<form>` 上那条注释）。
                     */
                    connector={view}
                    /*
                     * 面板单独使用默认实例作为基线；卡片诊断来自选中的实例。
                     */
                    panelConnector={connector}
                    instanceId={instanceId}
                    cadence={cadence}
                    onToggleCadence={(key, nextValue) => void toggleCadence(key, nextValue)}
                    onSelectInstance={(next) => selectInstance(connector.id, next)}
                    onInstanceView={(nextId, nextView) =>
                      handleInstanceView(connector.id, nextId, nextView)
                    }
                    /*
                     * 非默认实例、且它的字段视图还没读回（或读失败）：说明**为什么
                     * 空着**，而不是让一个空表单被读成"这个实例真的什么都没配"。
                     */
                    emptyFieldsReason={
                      instanceId !== DEFAULT_INSTANCE_ID && fields.length === 0
                        ? instanceUnverified[instanceFormKey(connector.id, instanceId)] === true
                          ? '无法读取该实例的配置，请刷新状态。'
                          : '正在读取该实例的配置…'
                        : null
                    }
                    {...formPropsFor(connector.id, instanceId, fields, generation)}
                  />
                  {canEdit && connector.id === 'onebot' && activePlatform === 'onebot' ? (
                    <OneBotRecoveryBinding key={instanceId} instanceId={instanceId} />
                  ) : null}
                </div>
              );
            })}

            {canEdit ? (
              <div className="connector-workspace" hidden={activePlatform !== 'live'}>
                <section className="connector-card" aria-labelledby="connector-live-title">
                  <div className="connector-card__head">
                    <h2 className="connector-card__title" id="connector-live-title">直播间</h2>
                  </div>
                  <PlatformCapabilities scope="live" />
                  <p className="connector-card__next">
                    直播电脑上的 OBS 用「舞台令牌」连到这里；房间事件从这里进来。
                  </p>
                  {rooms.error ? <p className="live-room__error" role="alert">{rooms.error}</p> : null}
                  <LiveRoomsPanel connectors={rooms.connectors} onReload={rooms.reload} />
                </section>
              </div>
            ) : null}

            {state.body.access ? (
              <div className="connector-workspace" hidden={activePlatform !== 'access'}>
                <AccessCard
                  group={state.body.access}
                  {...formPropsFor('access', DEFAULT_INSTANCE_ID, state.body.access.fields, state.body.access.generation)}
                />
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </section>
  );
}
