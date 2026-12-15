/**
 * Pure model, formatting, and diff helpers for ConnectorsPage and ConnectorInstances.
 */
import { connectorErrorField, type ApiError } from '../api';
import { explainError } from '../errors';
import type {
  ConnectorChangeRequest,
  ConnectorChangeResult,
  ConnectorField,
  ConnectorResetResponse,
  ConnectorsResponse,
  OneBotQqFeatureFieldKey,
  OneBotStickerCollectMode,
} from '../types';

export const DEFAULT_INSTANCE_ID = 'default';

export function instanceFormKey(scope: string, instanceId: string): string {
  return `${scope}::${instanceId}`;
}

export const PLATFORM_NAMES: Record<string, string> = {
  onebot: 'OneBot',
  qqbot: 'QQ 官方机器人',
  live: '直播间',
  access: '出入许可',
};

export const PLATFORM_SUMMARY: Record<string, string> = {
  onebot: 'QQ · 表情/语音/合并',
  qqbot: '官方接口 · 纯文本',
  live: 'OBS 舞台 · 弹幕播报',
  access: '黑白名单 · 访客门禁',
};

export const PLATFORM_CAPABILITIES: Record<string, readonly string[]> = {
  onebot: ['表情包外发', '语音消息', '连发合并', '有空才回', 'QQ 分享卡片'],
  qqbot: ['纯文本降级', 'Webhook 回调', '沙箱联调'],
  live: ['弹幕与播报', 'OBS 舞台令牌'],
};

export const ASYNC_CADENCE_SCOPES = new Set(['onebot', 'qqbot', 'wechat']);

export type CadenceKey = 'inbound_merge_enabled' | 'reply_when_available';

export interface AsyncCadenceState {
  status: 'loading' | 'ready' | 'unavailable';
  inboundMergeEnabled: boolean | null;
  replyWhenAvailable: boolean | null;
  saving: boolean;
  feedback: string | null;
  error: string | null;
}

export const INITIAL_CADENCE: AsyncCadenceState = {
  status: 'loading',
  inboundMergeEnabled: null,
  replyWhenAvailable: null,
  saving: false,
  feedback: null,
  error: null,
};

export function cadencePill(
  status: AsyncCadenceState['status'],
  value: boolean | null,
): { label: string; tone: 'on' | 'off' | 'muted' } {
  if (status === 'loading') return { label: '读取中…', tone: 'muted' };
  if (value === true) return { label: '已开启', tone: 'on' };
  if (value === false) return { label: '已关闭', tone: 'off' };
  return { label: '未读取', tone: 'muted' };
}

export type ConnectorTone = 'ok' | 'warn' | 'muted' | 'neutral';

export interface ConnectorStatusPresentation {
  label: string;
  tone: ConnectorTone;
  hint: string;
}

export function describeConnectorStatus(status: string, reason?: string): ConnectorStatusPresentation {
  if (reason === 'onebot_ws_awaiting_owner') {
    return { label: '待确认 QQ 号', tone: 'warn', hint: '请核对当前登录账号。' };
  }
  if (reason === 'onebot_ws_blocked') {
    return { label: '已暂停收发', tone: 'warn', hint: '请检查登录账号和连接。' };
  }
  if (reason === 'onebot_ws_verifying') {
    return { label: '正在核对账号', tone: 'neutral', hint: '正在等待登录查询返回。' };
  }
  if (reason === 'onebot_http_only') {
    return { label: 'HTTP 上报', tone: 'neutral', hint: '按请求接收，不保持长连接。' };
  }
  if (reason === 'onebot_ws_server_waiting' || reason === 'onebot_ws_shared_waiting') {
    return { label: '等待 OneBot 连入', tone: 'neutral', hint: 'Ling 正在监听。' };
  }
  switch (status) {
    case 'not_configured':
      return {
        label: '未配置',
        tone: 'neutral',
        hint: '还没填齐配置：要先把下面没设的项补上。这时还没有任何连接可谈，不用去查网络或 NapCat。',
      };
    case 'disabled':
      return {
        label: '已配置 · 渠道已关闭',
        tone: 'muted',
        hint: '凭据齐全，但渠道开关是关的：开关打开之前不会有任何连接被建立。',
      };
    case 'configured_disconnected':
      return {
        label: '已配置 · 未连接',
        tone: 'warn',
        hint: '配置齐了但当前没连上：看下面的原因和改法，不用重新填凭据。',
      };
    case 'connected':
      return {
        label: '已连接',
        tone: 'ok',
        hint: '当前连着，不需要改任何东西。',
      };
    case 'http_received':
      return { label: 'HTTP 上报', tone: 'ok', hint: '已收到此账号的 HTTP 上报。' };
    default:
      return {
        label: '状态未知',
        tone: 'neutral',
        hint: '后端给了一个本页不认识的状态码：先刷新；仍然是它就看服务端日志。',
      };
  }
}

/** 默认渠道能力由接入器提供，旧版接口仍会随配置返回此字段。 */
export function isInheritedCapability(field: ConnectorField): boolean {
  const key = connectorFieldKey(field);
  return key === 'LING_ONEBOT_SUPPORTS_GROUP' || key === 'LING_QQBOT_SUPPORTS_GROUP' || key === 'LING_ONEBOT_PROACTIVE';
}

export function hasCapabilityRestriction(field: ConnectorField): boolean {
  return isInheritedCapability(field) && field.kind === 'switch' &&
    (field.value === false || field.value === '0' || field.value === 'false');
}

export function switchOn(field: ConnectorField): boolean {
  const raw = field.value;
  if (typeof raw === 'boolean') return raw;
  if (typeof raw === 'string') return raw === '1' || raw === 'true';
  return false;
}

export function textValueOf(field: ConnectorField): string {
  return typeof field.value === 'string' ? field.value : '';
}

export function listValueOf(field: ConnectorField): string[] {
  const raw = field.value;
  if (Array.isArray(raw)) return raw.map((item) => String(item));
  if (typeof raw === 'string' && raw !== '') return raw.split(',');
  return [];
}

export function isFieldSet(field: ConnectorField): boolean {
  return field.configured === true || field.set === true;
}

export function connectorFieldState(field: ConnectorField): string {
  if (field.kind === 'switch') return switchOn(field) ? '开' : '关';
  if (field.kind === 'secret') return isFieldSet(field) ? '已设置' : '未设置';
  if (field.kind === 'list') {
    const items = listValueOf(field);
    return items.length === 0 ? '未设置' : items.join(', ');
  }
  const value = textValueOf(field);
  return value === '' ? '未设置' : value;
}

export function sourceLabel(source: string): string {
  switch (source) {
    case 'db':
      return '网页上保存的';
    case 'env':
      return '来自环境变量';
    case 'default':
      return '默认值';
    default:
      return `来源未知（${source}）`;
  }
}

export type FieldDraft =
  | { kind: 'text'; value: string }
  | { kind: 'secret'; value: string }
  | { kind: 'switch'; value: boolean }
  | { kind: 'list'; items: string[] }
  | { kind: 'select'; value: string };

export const SELECT_UNSET = '__unset__';
export const ACCESS_MODES = ['off', 'whitelist', 'blacklist'] as const;

export function draftFromFields(fields: ConnectorField[]): Record<string, FieldDraft> {
  const draft: Record<string, FieldDraft> = {};
  for (const field of fields) {
    // 不把默认能力复制到草稿。即使服务端后来改为关闭，保存其他字段也不会顺带重新打开。
    if (isInheritedCapability(field)) continue;
    const key = field.key || field.name;
    switch (field.kind) {
      case 'secret':
        draft[key] = { kind: 'secret', value: '' };
        break;
      case 'switch':
        draft[key] = { kind: 'switch', value: switchOn(field) };
        break;
      case 'list':
        draft[key] = { kind: 'list', items: listValueOf(field) };
        break;
      case 'text':
        draft[key] =
          field.control === 'select'
            ? { kind: 'select', value: textValueOf(field) }
            : { kind: 'text', value: textValueOf(field) };
        break;
      default:
        draft[key] = { kind: 'text', value: textValueOf(field) };
    }
  }
  return draft;
}

function normalizedItems(items: readonly string[]): string[] {
  return items.map((item) => item.trim()).filter((item) => item !== '');
}

export function buildConnectorChange(
  fields: ConnectorField[],
  draft: Record<string, FieldDraft>,
  clearKeys: readonly string[] = [],
): { change: ConnectorChangeRequest; dirty: boolean } {
  const change: ConnectorChangeRequest = { set: {}, clear: [] };
  const clearSet = new Set(clearKeys);
  const initial = draftFromFields(fields);
  let dirty = false;

  const addClear = (key: string) => {
    if (!change.clear.includes(key)) change.clear.push(key);
    delete change.set[key];
    dirty = true;
  };

  for (const field of fields) {
    const key = field.key || field.name;
    const current = draft[key];
    if (isInheritedCapability(field)) {
      if (hasCapabilityRestriction(field) && field.editable && current?.kind === 'switch' && current.value) {
        change.set[key] = true;
        dirty = true;
      }
      continue;
    }
    if (clearSet.has(key)) {
      addClear(key);
      continue;
    }
    if (!current) continue;
    const before = initial[key];

    switch (current.kind) {
      case 'secret': {
        if (current.value !== '') {
          change.set[key] = current.value;
          dirty = true;
        }
        break;
      }
      case 'switch': {
        const previous = before?.kind === 'switch' ? before.value : false;
        if (current.value !== previous) {
          change.set[key] = current.value;
          dirty = true;
        }
        break;
      }
      case 'list': {
        const items = normalizedItems(current.items);
        const previous = before?.kind === 'list' ? normalizedItems(before.items) : [];
        const same =
          items.length === previous.length && items.every((item, i) => item === previous[i]);
        if (same) break;
        if (items.length === 0) addClear(key);
        else {
          change.set[key] = items;
          dirty = true;
        }
        break;
      }
      case 'select': {
        if (current.value === SELECT_UNSET) {
          addClear(key);
          break;
        }
        const previous = before?.kind === 'select' ? before.value : '';
        if (current.value !== previous) {
          change.set[key] = current.value;
          dirty = true;
        }
        break;
      }
      case 'text':
      default: {
        const value = (current as { value: string }).value;
        const previous = before && 'value' in before ? String(before.value) : '';
        if (value === previous) break;
        if (value === '') addClear(key);
        else {
          change.set[key] = value;
          dirty = true;
        }
        break;
      }
    }
  }

  return { change, dirty };
}

export type NoticeTone = 'ok' | 'warn' | 'error';

export interface SaveNotice {
  tone: NoticeTone;
  text: string;
  detail?: string;
  retryWithReload?: boolean;
}

export function describeVerifyState(state: string | null | undefined): string {
  switch (state) {
    case 'active':
      return '已生效';
    case 'unchanged':
      return '没有变化';
    case 'activating':
      return '正在切换（还没到终态）';
    case 'rolled_back':
      return '新配置没起来，已回滚';
    case 'degraded':
      return '本机生效但远端没连上，或回退本身失败';
    default:
      return '状态未知';
  }
}

export function describeChangeResult(result: ConnectorChangeResult): SaveNotice {
  const backend = result.error_safe ? `后端说明：${result.error_safe}` : '';
  switch (result.state) {
    case 'active':
      return {
        tone: 'ok',
        text: '已生效：新配置已经在运行，连接已按新配置重建。',
      };
    case 'unchanged':
      return {
        tone: 'ok',
        text: '没有变化：提交的值与当前生效的完全一致，没有重建连接。',
      };
    case 'rolled_back':
      return {
        tone: 'error',
        text: '新配置没起来，已恢复旧配置——这次保存没有生效。',
        detail: `她现在用的还是改之前那一份，旧连接也已经恢复。请按下面的原因改好再保存。${
          backend ? ` ${backend}` : ''
        }`,
      };
    case 'degraded':
      return {
        tone: 'warn',
        text: '配置已写入，但没能完全生效（远端没连上，或回退本身失败）。',
        detail: `这不等于"连上了"：看卡片上的状态与原因。${backend ? ` ${backend}` : ''}`,
      };
    case 'activating':
      return {
        tone: 'warn',
        text: '已提交，正在切换——还不算生效。',
        detail: '稍等几秒后点「刷新状态」看终态；在那之前不要说它已经生效。',
      };
    default:
      return {
        tone: 'warn',
        text: `保存返回了一个本页不认识的终态：${result.state}。`,
        detail: `不能当作成功：请刷新后用服务端日志确认。${backend ? ` ${backend}` : ''}`,
      };
  }
}

export function describeSaveError(error: unknown): SaveNotice {
  const status = (error as Partial<ApiError> | null)?.status;
  const explained = explainError(error);
  const message = (error as Error | null)?.message ?? explained.reason;
  const field = connectorErrorField(error);

  if ((status === 404 && explained.detail === 'instance_not_found') ||
      (status === 409 && explained.detail === 'instance_deleted')) {
    return {
      tone: 'error',
      text: '选择的接入器实例不存在或已删除，改动没有提交。',
      detail: message,
      retryWithReload: true,
    };
  }
  if (status === 409) {
    const detail = (error as ApiError).detail;
    if (detail === 'transport_check_required' || detail === 'account_conflict' || detail === 'account_history_conflict') {
      return { tone: 'error', text: message };
    }
    const inProgress =
      explained.detail === 'activation_in_progress' || message.includes('正在生效');
    return {
      tone: 'error',
      text: inProgress
        ? '另一处保存正在生效，这次的改动没有提交。'
        : '别处已经改过了，这次的改动没有提交。',
      detail: inProgress
        ? `${message}。等那一处完成后点「刷新状态」，再按最新配置重试。`
        : `${message}。请先点「刷新状态」拿到最新配置，再重新修改并保存——直接重试会再次撞车。`,
      retryWithReload: true,
    };
  }
  if (status === 422) {
    return {
      tone: 'error',
      text: field
        ? `配置项 ${field} 不合法，这次没有保存（一个连接都没停过）。`
        : '有配置项不合法，这次没有保存（一个连接都没停过）。',
      detail: `${message}${field ? `（${field}）` : ''}。修好这一项再保存。`,
    };
  }
  if (status === 503) {
    return {
      tone: 'error',
      text: '这个进程现在切换不了接入器，配置没有写入。',
      detail: `${message}。这不是你填错了：请确认在 API 进程上操作（worker 进程不具备切换能力）。`,
    };
  }
  if (status === 403) {
    const detail = explained.detail;
    if (detail === 'bad_origin') {
      return {
        tone: 'error',
        text: '这个请求的来源不可信（来源校验没通过），改动没有提交。',
        detail: '请用部署时配置的正式地址打开控制台，不要用别的域名或端口转发。',
      };
    }
    if (detail === 'not_owner') {
      return {
        tone: 'error',
        text: '只有所有者可以修改接入器配置。',
        detail: '当前登录的账号不是所有者；请让所有者来改。',
      };
    }
    return { tone: 'error', text: '没有权限修改接入器配置。', detail: message };
  }
  if (status === 404) {
    return {
      tone: 'error',
      text: '后端没有这个接入器（版本可能不匹配）。',
      detail: `${message}。先确认前端与后端版本一致。`,
    };
  }
  return {
    tone: 'error',
    text: `保存失败：${explained.reason}`,
    detail: explained.detail ?? explained.hint ?? message,
  };
}

export function describeResetResult(result: ConnectorResetResponse): SaveNotice {
  const failed = result.results.filter((item) => item.state === 'failed');
  const rolled = result.results.filter(
    (item) => item.state === 'rolled_back' || item.state === 'degraded',
  );
  if (result.ok && rolled.length === 0) {
    const cleared = result.results.flatMap((item) => item.cleared);
    return {
      tone: 'ok',
      text:
        cleared.length > 0
          ? '已恢复默认：网页上存过的覆盖都清掉了。'
          : '网页上没有存过覆盖，配置本来就是环境变量 / 默认值。',
      ...(cleared.length > 0
        ? { detail: `回退到环境变量或代码默认：${cleared.join('、')}` }
        : {}),
    };
  }
  const parts = [...failed, ...rolled].map((item) => {
    const reason = item.error_safe ?? item.error_code ?? item.state;
    return `${item.scope}：${reason}`;
  });
  return {
    tone: 'error',
    text: '恢复默认没有全部成功——没清干净的部分仍按旧配置运行。',
    detail: `${parts.join('；')}。这不是"部分成功"：请刷新后逐个接入器检查。`,
  };
}

export type FieldPreset =
  | { label: string; hint?: string; control?: undefined }
  | { label: string; hint?: string; control: 'number'; min: number; max?: number; unit: string }
  | {
      label: string;
      hint?: string;
      control: 'choice';
      options: readonly { value: string; label: string }[];
      fallback: string;
    }
  | { label: string; hint?: string; control: 'list'; placeholder: string };

export const STICKER_COLLECT_MODES: readonly { value: OneBotStickerCollectMode; label: string }[] = [
  { value: 'off', label: '关闭' },
  { value: 'review', label: '进入待审池' },
  { value: 'auto', label: '自动入库' },
];

export const ONEBOT_FIELD_PRESETS: Readonly<Record<OneBotQqFeatureFieldKey, FieldPreset>> = {
  LING_ONEBOT_FORWARD_PARSE_ENABLED: {
    label: '合并转发解析',
    hint: '把聊天记录卡片展开成逐条消息再交给她读。',
  },
  LING_ONEBOT_FORWARD_MAX_NODES: {
    label: '最多展开条数',
    control: 'number',
    min: 1,
    max: 999,
    unit: '条',
  },
  LING_ONEBOT_EMOJI_LIKE_ENABLED: {
    label: '主动贴表情',
    hint: '允许她给群消息贴表情回应，不必每次都开口。',
  },
  LING_ONEBOT_POKE_BYSTANDER_ENABLED: {
    label: '围观互戳',
    hint: '群友之间互戳也告诉她；关闭时只接收戳她本人的。',
  },
  LING_ONEBOT_STICKER_COLLECT_MODE: {
    label: '采集模式',
    hint: '待审池：识别后等你在「日常 → 对话设置 → 表情包」里审核；自动入库：高置信度直接收录。',
    control: 'choice',
    options: STICKER_COLLECT_MODES,
    fallback: 'review',
  },
  LING_ONEBOT_STICKER_MIN_SEEN: {
    label: '触发次数阈值',
    hint: '同一张图在群里出现满这么多次才交给视觉模型打标。',
    control: 'number',
    min: 1,
    unit: '次',
  },
  LING_ONEBOT_STICKER_DAILY_QUOTA: {
    label: '每日最大打标配额',
    hint: '每天最多新增多少张候选；0 = 暂停新增。',
    control: 'number',
    min: 0,
    unit: '张 / 天',
  },
  LING_ONEBOT_STICKER_GROUP_WHITELIST: {
    label: '群白名单',
    control: 'list',
    placeholder: '每行一个群号。留空 = 不在任何群采集',
  },
};

export function fieldPresetOf(key: string): FieldPreset | undefined {
  return (ONEBOT_FIELD_PRESETS as Readonly<Record<string, FieldPreset>>)[key];
}

export const ONEBOT_INTERACTION_KEYS = [
  'LING_ONEBOT_FORWARD_PARSE_ENABLED',
  'LING_ONEBOT_FORWARD_MAX_NODES',
  'LING_ONEBOT_EMOJI_LIKE_ENABLED',
  'LING_ONEBOT_POKE_BYSTANDER_ENABLED',
] as const satisfies readonly OneBotQqFeatureFieldKey[];

export const ONEBOT_STICKER_COLLECT_KEYS = [
  'LING_ONEBOT_STICKER_COLLECT_MODE',
  'LING_ONEBOT_STICKER_MIN_SEEN',
  'LING_ONEBOT_STICKER_DAILY_QUOTA',
  'LING_ONEBOT_STICKER_GROUP_WHITELIST',
] as const satisfies readonly OneBotQqFeatureFieldKey[];

export const ONEBOT_FEATURE_KEYS: readonly string[] = [
  ...ONEBOT_INTERACTION_KEYS,
  ...ONEBOT_STICKER_COLLECT_KEYS,
];

export function inactiveFieldNote(key: string, draft: Record<string, FieldDraft>): string | null {
  if (key === 'LING_ONEBOT_FORWARD_MAX_NODES') {
    const parent = draft.LING_ONEBOT_FORWARD_PARSE_ENABLED;
    return parent?.kind === 'switch' && !parent.value ? '合并转发解析已关闭，此项暂不生效' : null;
  }
  if (
    key === 'LING_ONEBOT_STICKER_COLLECT_MODE' ||
    !(ONEBOT_STICKER_COLLECT_KEYS as readonly string[]).includes(key)
  ) {
    return null;
  }
  const mode = draft.LING_ONEBOT_STICKER_COLLECT_MODE;
  const value = mode && 'value' in mode ? String(mode.value) : '';
  return value === 'off' ? '采集模式已关闭，此项暂不生效' : null;
}

export function platformBadge(id: string): string {
  if (id === 'onebot') return 'Ob';
  if (id === 'qqbot') return 'Q';
  return 'L';
}

export const ONEBOT_METHODS = ['reverse', 'direct', 'http'] as const;
export type OneBotMethod = (typeof ONEBOT_METHODS)[number];

export const ONEBOT_PRIMARY: Record<OneBotMethod, readonly string[]> = {
  reverse: ['LING_ONEBOT_WS_PORT'],
  direct: ['LING_ONEBOT_WS_URL'],
  http: ['LING_ONEBOT_API_BASE'],
};

export const ONEBOT_MODE_OPTIONS: Record<OneBotMethod, readonly string[]> = {
  reverse: ['LING_ONEBOT_WS_HOST', 'LING_ONEBOT_WS_TOKEN'],
  direct: [],
  http: ['LING_ONEBOT_SECRET'],
};

export const ONEBOT_SEND_ADDRESS = 'LING_ONEBOT_API_BASE';
export const ONEBOT_SEND_TOKEN = 'LING_ONEBOT_ACCESS_TOKEN';
export const ONEBOT_IPS = 'LING_ONEBOT_SOURCE_IPS';

export function connectorFieldKey(field: ConnectorField): string {
  return field.key || field.name;
}

export function fieldsForKeys(
  fields: ConnectorField[],
  keys: readonly string[],
): ConnectorField[] {
  const byKey = new Map(fields.map((field) => [connectorFieldKey(field), field]));
  return keys.flatMap((key) => byKey.get(key) ?? []);
}

export interface FormState {
  draft: Record<string, FieldDraft>;
  clearKeys: string[];
  /** 修改接法时记录起始代际，避免列表刷新把旧草稿自动套到新配置。 */
  editedGeneration?: number;
}

export function formsOf(body: ConnectorsResponse): Record<string, FormState> {
  const forms: Record<string, FormState> = {
    [instanceFormKey('access', DEFAULT_INSTANCE_ID)]: {
      draft: draftFromFields(body.access?.fields ?? []),
      clearKeys: [],
    },
  };
  for (const connector of body.connectors) {
    forms[instanceFormKey(connector.id, DEFAULT_INSTANCE_ID)] = {
      draft: draftFromFields(connector.fields),
      clearKeys: [],
    };
  }
  return forms;
}

export function ensureInstanceForm(
  forms: Record<string, FormState>,
  scope: string,
  instanceId: string,
  fields: ConnectorField[],
): Record<string, FormState> {
  const key = instanceFormKey(scope, instanceId);
  const existing = forms[key];
  if (existing !== undefined) {
    const untouched =
      existing.clearKeys.length === 0 && Object.keys(existing.draft).length === 0;
    if (!untouched || fields.length === 0) return forms;
    return { ...forms, [key]: { draft: draftFromFields(fields), clearKeys: [] } };
  }
  return {
    ...forms,
    [key]: { draft: draftFromFields(fields), clearKeys: [] },
  };
}

export function formatAsOf(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())} ${pad(
    parsed.getHours(),
  )}:${pad(parsed.getMinutes())}:${pad(parsed.getSeconds())}`;
}
