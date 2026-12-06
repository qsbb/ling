/** Pure log formatting, light-interaction extraction, polling, and filter helpers. */
import { explainError, type ExplainedError } from '../errors';
import { emotionLabel } from '../stickerEmotions';
import type { LogEntry, LogKind, LogLevel, LogQuery, LogsResponse } from '../types';

export const LOG_POLL_MS = 2000;
export const LOG_SEARCH_DEBOUNCE_MS = 300;
export const LOG_LIMIT = 200;
export const STICK_THRESHOLD_PX = 24;

export type LevelTone = 'error' | 'warning' | 'info' | 'debug';

export function levelTone(level: string): LevelTone {
  switch (level.toLowerCase()) {
    case 'critical':
    case 'fatal':
    case 'error':
      return 'error';
    case 'warning':
    case 'warn':
      return 'warning';
    case 'debug':
    case 'trace':
      return 'debug';
    default:
      return 'info';
  }
}

export function levelRank(level: string): number {
  switch (level.toLowerCase()) {
    case 'debug':
    case 'trace':
      return 10;
    case 'info':
      return 20;
    case 'warning':
    case 'warn':
      return 30;
    case 'critical':
    case 'fatal':
    case 'error':
      return 40;
    default:
      return 20;
  }
}

const ACCESS_PATH_LABELS: Record<string, string> = {
  '/v1/version/image-update': '读取镜像更新状态',
  '/v1/version': '读取当前版本',
  '/v1/health': '检查服务健康状态',
  '/readyz': '检查服务就绪状态',
};

export function displayLogMessage(message: string): string {
  const match = message.match(/^(GET|POST|PUT|PATCH|DELETE) (\/[^ ]*) → (\d{3})(?: \(([^)]+)\))?$/);
  if (!match || match[1] !== 'GET') return message;
  const path = match[2];
  const status = match[3];
  const duration = match[4];
  if (!path || !status) return message;
  const action = ACCESS_PATH_LABELS[path];
  if (!action) return message;
  const code = Number(status);
  const result = code >= 400 ? '失败' : code >= 200 && code < 300 ? '成功' : '';
  return `${action}${result}（${status}${duration ? `，${duration}` : ''}）`;
}

function pad(value: number, width = 2): string {
  return String(value).padStart(width, '0');
}

export function formatLogTime(timestamp: string, withMillis = true): string {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return timestamp;
  const clock = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  return withMillis ? `${clock}.${pad(date.getMilliseconds(), 3)}` : clock;
}

export function formatLogTimestampFull(timestamp: string): string {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return timestamp;
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`;
}

export function isNearBottom(
  metrics: { scrollTop: number; scrollHeight: number; clientHeight: number },
  threshold = STICK_THRESHOLD_PX,
): boolean {
  const distance = metrics.scrollHeight - metrics.scrollTop - metrics.clientHeight;
  return distance <= threshold;
}

export function describeCounts(shown: number, buffered: number, capacity: number): string {
  const head = `已显示 ${shown} 条`;
  if (buffered <= 0) return `${head} · 缓冲为空`;
  const tail =
    buffered >= capacity
      ? `缓冲已满（${buffered}/${capacity}，更早的已被覆盖）`
      : `缓冲 ${buffered}/${capacity}`;
  return `${head} · ${tail}`;
}

export function describeDenials(deniedTotal: number): string {
  if (deniedTotal <= 0) return '本进程还没有拒绝过入站消息';
  return `本进程已拒绝 ${deniedTotal} 条入站消息（白名单/出入许可）`;
}

export function logLineParts(
  entry: LogEntry,
  withMillis = true,
): {
  time: string;
  level: string;
  logger: string;
  message: string;
} {
  return {
    time: formatLogTime(entry.timestamp, withMillis),
    level: entry.level.toUpperCase(),
    logger: entry.logger || '(未命名 logger)',
    message: displayLogMessage(entry.message),
  };
}

export type LightInteractionKind = 'emoji_like' | 'poke' | 'sticker' | 'generic';

export interface LightInteractionTag {
  kind: LightInteractionKind;
  text: string;
}

export const QQ_EMOJI_GLYPHS: Readonly<Record<string, string>> = {
  '76': '👍',
  '66': '❤',
  '63': '😂',
  '109': '😮',
  '5': '😭',
  '99': '👏',
};

export function emojiGlyph(emojiId: unknown, emojiLabel: unknown): string {
  const label = typeof emojiLabel === 'string' ? emojiLabel.trim() : '';
  if (label) return label;
  const id = typeof emojiId === 'number' ? String(emojiId) : typeof emojiId === 'string' ? emojiId.trim() : '';
  if (!id) return '';
  if (/^\d+$/.test(id)) return QQ_EMOJI_GLYPHS[id] ?? `#${id}`;
  return id;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

function attributeLayers(entry: LogEntry): Record<string, unknown>[] {
  const outer = asRecord(entry.attributes);
  if (!outer) return [];
  const inner = asRecord(outer.attributes);
  return inner ? [outer, inner] : [outer];
}

const STICKER_EVENT_NOTES: Readonly<Record<string, string>> = {
  sticker_skipped: '未发送',
  sticker_not_delivered: '未送达',
};

export function lightInteractionTags(entry: LogEntry): LightInteractionTag[] {
  const tags: LightInteractionTag[] = [];
  const push = (tag: LightInteractionTag) => {
    if (!tags.some((item) => item.kind === tag.kind && item.text === tag.text)) tags.push(tag);
  };
  let actionCount = 0;
  for (const layer of attributeLayers(entry)) {
    if (Array.isArray(layer.actions)) {
      for (const raw of layer.actions) {
        const action = asRecord(raw);
        if (!action) continue;
        const declared = typeof action.type === 'string' ? action.type : typeof action.kind === 'string' ? action.kind : '';
        if (declared === 'emoji_like' || 'emoji_id' in action) {
          const glyph = emojiGlyph(action.emoji_id, action.emoji_label);
          push({ kind: 'emoji_like', text: glyph ? `贴表情 ${glyph}` : '贴表情' });
        } else if (declared === 'poke' || 'target_user_ref' in action) {
          push({ kind: 'poke', text: '戳一戳' });
        }
      }
    }
    const expression = asRecord(layer.expression);
    const pokes = expression?.poke;
    if (Array.isArray(pokes) && pokes.length > 0) push({ kind: 'poke', text: '戳一戳' });
    const sticker = expression?.sticker ?? layer.sticker;
    const note = entry.event_name ? STICKER_EVENT_NOTES[entry.event_name] : undefined;
    const emotion = typeof sticker === 'string' && sticker.trim()
      ? sticker.trim()
      : note && typeof layer.emotion === 'string' && layer.emotion.trim()
        ? layer.emotion.trim()
        : '';
    if (emotion) push({ kind: 'sticker', text: `表情包「${emotionLabel(emotion)}」${note ?? ''}` });
    const count = Number(layer.action_count);
    if (Number.isFinite(count) && count > actionCount) actionCount = count;
  }
  if (tags.length === 0 && entry.event_name === 'turn_light_interactions' && actionCount > 0) {
    push({ kind: 'generic', text: `${actionCount} 项` });
  }
  return tags;
}

function turnIdOf(entry: LogEntry): string | null {
  if (entry.turn_id) return entry.turn_id;
  for (const layer of attributeLayers(entry)) {
    if (typeof layer.turn_id === 'string' && layer.turn_id) return layer.turn_id;
  }
  return null;
}

export function lightInteractionsByTurn(items: readonly LogEntry[]): Map<string, LightInteractionTag[]> {
  const byTurn = new Map<string, LightInteractionTag[]>();
  for (const entry of items) {
    const turnId = turnIdOf(entry);
    if (!turnId) continue;
    const tags = lightInteractionTags(entry);
    if (tags.length === 0) continue;
    const merged = [...(byTurn.get(turnId) ?? [])];
    for (const tag of tags) {
      if (!merged.some((item) => item.kind === tag.kind && item.text === tag.text)) merged.push(tag);
    }
    const specific = merged.filter((tag) => tag.kind !== 'generic');
    byTurn.set(turnId, specific.length > 0 ? specific : merged);
  }
  return byTurn;
}

const TURN_SUMMARY_EVENTS = new Set(['turn_completed', 'inbound_received']);

export function rowLightInteractions(
  entry: LogEntry,
  byTurn: ReadonlyMap<string, LightInteractionTag[]>,
): LightInteractionTag[] {
  const own = lightInteractionTags(entry);
  if (own.some((tag) => tag.kind !== 'generic')) return own;
  const turnId = turnIdOf(entry);
  const borrowed = turnId ? byTurn.get(turnId) ?? [] : [];
  const blank = !entry.message.trim();
  if (borrowed.length > 0 && (own.length > 0 || blank || TURN_SUMMARY_EVENTS.has(entry.event_name ?? ''))) {
    return borrowed;
  }
  return own;
}

export function formatLightInteractions(tags: readonly LightInteractionTag[]): string {
  return ['轻互动', ...tags.map((tag) => tag.text)].join(' · ');
}

export interface LogPollOptions {
  fetchOnce: (signal: AbortSignal) => Promise<LogsResponse>;
  onResult: (response: LogsResponse) => void;
  onError: (error: unknown) => void;
  isPaused: () => boolean;
  intervalMs?: number;
}

export function startLogPolling(options: LogPollOptions): () => void {
  const interval = options.intervalMs ?? LOG_POLL_MS;
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let controller: AbortController | null = null;

  const schedule = () => {
    if (stopped) return;
    timer = setTimeout(() => {
      void tick();
    }, interval);
  };

  const tick = async () => {
    if (stopped) return;
    if (options.isPaused()) {
      schedule();
      return;
    }
    controller = new AbortController();
    try {
      const response = await options.fetchOnce(controller.signal);
      if (stopped) return;
      options.onResult(response);
    } catch (error) {
      if (stopped) return;
      if (error instanceof DOMException && error.name === 'AbortError') {
        schedule();
        return;
      }
      options.onError(error);
    }
    schedule();
  };

  void tick();

  return () => {
    stopped = true;
    if (timer !== null) clearTimeout(timer);
    controller?.abort();
  };
}

export type LogsView =
  | { status: 'loading' }
  | { status: 'ready'; data: LogsResponse }
  | { status: 'error'; error: ExplainedError };

export type LogLevelFilter = LogLevel | 'all';
export type LogKindFilter = LogKind | 'all';

export const DEFAULT_LOG_KIND: LogKindFilter = 'behavior';

export const KIND_LABELS: Record<LogKindFilter, string> = {
  all: '全部',
  runtime: '运行',
  behavior: '处理',
  audit: '审计',
  security: '安全',
};

export function describeKindFilter(kind: LogKindFilter): string {
  if (kind === 'all') return '当前分类：全部。';
  if (kind === 'behavior') return `当前只看她的处理过程（分类＝${KIND_LABELS.behavior}）。`;
  return `当前只看「${KIND_LABELS[kind]}」类日志。`;
}

export function logsRequestParams(
  kind: LogKindFilter,
  level: LogLevelFilter,
  search: string,
): LogQuery {
  return {
    limit: LOG_LIMIT,
    kind: kind === 'all' ? null : kind,
    level: level === 'all' ? null : level,
    q: search.trim() || null,
  };
}

export interface LogSettings {
  showLogger: boolean;
  followLatest: boolean;
  showMillis: boolean;
}

export const DEFAULT_LOG_SETTINGS: LogSettings = {
  showLogger: false,
  followLatest: true,
  showMillis: true,
};

export type LogSettingKey = keyof LogSettings;

export function toggleLogSetting(settings: LogSettings, key: LogSettingKey): LogSettings {
  return { ...settings, [key]: !settings[key] };
}

export function isDefaultLogSettings(settings: LogSettings): boolean {
  return (Object.keys(DEFAULT_LOG_SETTINGS) as LogSettingKey[]).every(
    (key) => settings[key] === DEFAULT_LOG_SETTINGS[key],
  );
}

export function shouldAutoScroll(followLatest: boolean, nearBottom: boolean): boolean {
  return followLatest && nearBottom;
}

export function settingsDismissAction(event: {
  type: string;
  key?: string;
  inside: boolean;
}): boolean {
  if (event.type === 'keydown') return event.key === 'Escape';
  if (event.type === 'mousedown' || event.type === 'touchstart') return !event.inside;
  return false;
}

export function logsErrorCopy(error: unknown): ExplainedError {
  const explained = explainError(error);
  if (explained.code === 'forbidden') {
    return {
      ...explained,
      reason: '只有所有者或管理员可以查看运行日志',
      hint: '这一页会暴露内部路径与账号标识，所以只对运维身份开放。',
    };
  }
  return explained;
}

export function formatEntryForCopy(entry: LogEntry): string {
  const head = `[${formatLogTimestampFull(entry.timestamp)}] ${entry.level.toUpperCase()} ${entry.logger} ${entry.message}`;
  const meta: string[] = [];
  if (entry.event_name) meta.push(`event=${entry.event_name}`);
  if (entry.trace_id) meta.push(`trace_id=${entry.trace_id}`);
  if (entry.turn_id) meta.push(`turn_id=${entry.turn_id}`);
  if (entry.session_id) meta.push(`session_id=${entry.session_id}`);
  const lines = [head];
  if (meta.length > 0) lines.push(meta.join(' '));
  if (entry.attributes && Object.keys(entry.attributes).length > 0) {
    lines.push(JSON.stringify(entry.attributes, null, 2));
  }
  return lines.join('\n');
}
