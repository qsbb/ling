import type { ConnectorView, OneBotListener, OneBotMode } from '../types';
import { buildConnectorChange, connectorFieldKey, fieldsForKeys, isFieldSet, textValueOf, type FieldDraft } from './model';

export const TRANSPORT = 'LING_ONEBOT_TRANSPORT';
export const LISTENER = 'LING_ONEBOT_WS_LISTENER';
export const ACCOUNT = 'LING_ONEBOT_SELF_ID';
const PORT = 'LING_ONEBOT_WS_PORT';
const WS_URL = 'LING_ONEBOT_WS_URL';
const API_BASE = 'LING_ONEBOT_API_BASE';

const modeLabels: Record<OneBotMode, string> = {
  reverse_ws: '反向 WebSocket',
  forward_ws: '正向 WebSocket',
  http: 'HTTP 上报',
  legacy: '兼容模式',
};

function isMode(value: unknown): value is OneBotMode {
  return typeof value === 'string' && Object.hasOwn(modeLabels, value);
}

export function savedOneBot(view: ConnectorView) {
  if (view.id !== 'onebot') return null;
  const fields = new Map(view.fields.map(field => [connectorFieldKey(field), field]));
  const mode = fields.get(TRANSPORT)?.value;
  if (!isMode(mode)) return null;
  const text = (key: string) => {
    const field = fields.get(key);
    return field ? textValueOf(field) : '';
  };
  const port = text(PORT);
  const httpSet = !!text(API_BASE);
  const forward = fields.get(WS_URL);
  const forwardSet = !!forward && isFieldSet(forward);
  const listener: OneBotListener = text(LISTENER) === 'dedicated' ? 'dedicated' : 'shared';
  const label = mode === 'legacy'
    ? [port && '反向 WS', forwardSet && '正向 WS', httpSet && 'HTTP 调用'].filter(Boolean).join(' + ')
    : modeLabels[mode];
  return { mode, listener, port, httpSet, forwardSet, account: text(ACCOUNT), label: label || modeLabels.legacy };
}

export type SavedOneBot = NonNullable<ReturnType<typeof savedOneBot>>;

// 控件和请求共用同一份字段清单。隐藏模式的输入与清除标记只留在草稿里。
export function oneBotPlan(
  view: ConnectorView, saved: SavedOneBot,
  form: {draft: Record<string, FieldDraft>; clearKeys: readonly string[]}, enabled: boolean,
) {
  const { fields, generation } = view;
  const fresh = generation === 0 && !enabled && saved.mode === 'legacy' && !saved.port && !saved.forwardSet
    && !saved.account && !saved.httpSet;
  const choice = form.draft[TRANSPORT];
  const method = choice && 'value' in choice ? choice.value : saved.mode;
  const mode = fresh && method === 'legacy' ? 'reverse_ws' : isMode(method) ? method : saved.mode;
  const migrating = enabled && saved.mode === 'legacy' && (saved.port !== '' || saved.forwardSet)
    && (mode === 'reverse_ws' || mode === 'forward_ws');
  const selection = form.draft[LISTENER];
  const selected = selection && 'value' in selection ? selection.value : null;
  const listener: OneBotListener = migrating && mode === 'reverse_ws' ? 'dedicated'
    : selected === 'dedicated' || selected === 'shared' ? selected : saved.listener;
  const dedicated = mode === 'reverse_ws' && listener === 'dedicated';
  const switching = mode !== saved.mode;
  const restoring = switching && mode === 'legacy';
  // 预检只针对已保存的端点，不能随确认顺带提交另一套地址或凭据。
  const fixed = migrating || restoring;
  const main = fieldsForKeys(fields, fixed ? [] : [
    ACCOUNT,
    ...(dedicated || mode === 'legacy' ? [PORT] : []),
    ...(mode === 'forward_ws' ? [WS_URL] : []),
    ...(mode === 'http' || mode === 'legacy' ? [API_BASE] : []),
  ]);
  const advanced = fieldsForKeys(fields, fixed ? [] : [
    ...(dedicated || mode === 'legacy' ? ['LING_ONEBOT_WS_HOST'] : []),
    ...(mode === 'reverse_ws' || mode === 'legacy' ? ['LING_ONEBOT_WS_TOKEN'] : []),
    ...(mode === 'forward_ws' ? ['LING_ONEBOT_WS_CLIENT_TOKEN'] : []),
    ...(mode === 'legacy' ? [WS_URL] : []),
    ...(mode === 'http' || mode === 'legacy' ? ['LING_ONEBOT_ACCESS_TOKEN', 'LING_ONEBOT_SECRET'] : []),
    ...(mode !== 'forward_ws' ? ['LING_ONEBOT_SOURCE_IPS'] : []),
    'LING_ONEBOT_MEDIA_HOSTS', 'LING_ONEBOT_INSTANCE_ID',
  ]);
  const { change } = buildConnectorChange([...main, ...advanced], form.draft, form.clearKeys);
  if (switching) change.set[TRANSPORT] = mode;
  if (mode === 'reverse_ws' && (switching || listener !== saved.listener)) change.set[LISTENER] = listener;
  const dirty = Object.keys(change.set).length > 0 || change.clear.length > 0;
  return { mode, listener, fresh, main, advanced, change, dirty, switching, migrating, restoring };
}

export function napcatAddress(base: string, id: string, saved: Pick<SavedOneBot, 'mode' | 'listener'>): string | null {
  const {mode, listener} = saved;
  if (mode !== 'reverse_ws' && mode !== 'http') return null;
  const input = base.trim();
  if (!/^https?:\/\/[^/]/i.test(input) || /[\\?#@\s]/.test(input)) return null;
  let url: URL;
  try { url = new URL(input); } catch { return null; }
  const host = url.hostname.toLowerCase().replace(/\.$/, '');
  if (!host || host === 'localhost' || host.endsWith('.localhost') || /^127\.|^0\./.test(host)
    || host.includes('*') || /^\[::(?:1|ffff:7f[0-9a-f]{2}:[0-9a-f]+)?\]$/.test(host)) return null;
  const path = '/v1/onebot/instances/' + encodeURIComponent(id);
  const prefix = url.pathname.replace(/\/+$/, '');
  if (mode === 'http') return url.origin + prefix + (id === 'default' ? '/v1/onebot/events' : path + '/events');
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.origin + prefix + (listener === 'shared' ? path + '/ws' : '');
}
