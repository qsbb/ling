/**
 * 群聊性格 / 群黑话 / 参与线索的纯逻辑：文案、档位、格式化。
 *
 * 群聊设置（管理）与日志页（决策透视）用同一套文案：同一个原因码在两处说法不一样，
 * 管理员就没法把「日志里看到的」对到「群聊设置里该调的」。
 *
 * 取值与后端同源：`kernel/cadence.py::evaluate_group_interest`（动作与原因码）、
 * `api/routes/group_culture.py::CultureInput`（默认值）。
 */
import type {
  GroupCultureSettings,
  GroupCultureSettingsPatch,
  GroupInterestDecision,
  GroupJargonItem,
  GroupJargonSource,
  GroupJargonVisibility,
  GroupPokePreference,
  LogEntry,
} from './types';

/** 后端 `CultureInput` 的默认值：从没保存过设置的群就是这一份。 */
export const DEFAULT_GROUP_CULTURE: Omit<GroupCultureSettings, 'group_id' | 'updated_at'> = {
  jargon_learning_enabled: false,
  allow_cross_group_export: true,
  activity_level: 0.5,
  repeat_willingness: 0.2,
  poke_preference: 'auto',
};

export const POKE_OPTIONS: ReadonlyArray<{ value: GroupPokePreference; label: string; hint: string }> = [
  { value: 'auto', label: '随心情', hint: '看当下心情决定回不回、怎么回' },
  { value: 'poke_back', label: '戳回去', hint: '旧建议 · 被戳时可以戳回去。' },
  { value: 'banter', label: '回嘴', hint: '旧建议 · 被戳时可以开个玩笑。' },
  { value: 'ignore', label: '不理会', hint: '当没看见' },
];

export const VISIBILITY_LABELS: Record<GroupJargonVisibility, string> = {
  group_only: '仅本群',
  cross_group_ok: '可跨群',
};

export const SOURCE_LABELS: Record<GroupJargonSource, string> = {
  auto: '自动学习',
  manual: '手动',
};

/** 群聊参与和旧版兴趣度动作的中文名；界面上和英文码一起出现，方便对日志。 */
export const DECISION_ACTION_LABELS: Record<string, string> = {
  consider: '交给角色判断',
  reply: '开口回复',
  light_react: '轻互动',
  defer_and_watch: '先观望',
  ignore: '不接话',
};

/** 原因码 → 中文。认不出来的码原样显示，不吞掉。 */
export const DECISION_REASON_LABELS: Record<string, string> = {
  group_scene: '群聊动态',
  directly_addressed: '被点名或引用',
  quiet_hours: '安静时段',
  group_budget_exceeded: '群聊轮次额度用完',
  topic_interest: '话题很感兴趣',
  repeat_chain: '群友在复读',
  watch_topic: '话题有点意思，先看看',
  light_interest: '有点兴趣',
  watch_complete: '观望结束，没接话',
  low_interest: '话题兴趣低',
};

/** 0–1 的后端值 ↔ 0–100 的滑块值。 */
export function toPercent(value: unknown, fallback: number): number {
  const n = typeof value === 'number' ? value : Number(value);
  const v = Number.isFinite(n) ? n : fallback;
  return Math.round(Math.min(1, Math.max(0, v)) * 100);
}

export function fromPercent(percent: number): number {
  return Math.round(Math.min(100, Math.max(0, percent))) / 100;
}

/** 服务端缺键 / 越界 / 认不出的戳一戳偏好：一律收敛成界面能直接用的整份设置。 */
export function normalizeCulture(raw: Partial<GroupCultureSettings> & { group_id: string }): GroupCultureSettings {
  const poke = raw.poke_preference;
  return {
    group_id: raw.group_id,
    ...(raw.accounts ? { accounts: raw.accounts } : {}),
    jargon_learning_enabled:
      typeof raw.jargon_learning_enabled === 'boolean'
        ? raw.jargon_learning_enabled
        : DEFAULT_GROUP_CULTURE.jargon_learning_enabled,
    allow_cross_group_export:
      typeof raw.allow_cross_group_export === 'boolean'
        ? raw.allow_cross_group_export
        : DEFAULT_GROUP_CULTURE.allow_cross_group_export,
    activity_level: fromPercent(toPercent(raw.activity_level, DEFAULT_GROUP_CULTURE.activity_level)),
    repeat_willingness: fromPercent(toPercent(raw.repeat_willingness, DEFAULT_GROUP_CULTURE.repeat_willingness)),
    poke_preference: POKE_OPTIONS.some((o) => o.value === poke)
      ? (poke as GroupPokePreference)
      : DEFAULT_GROUP_CULTURE.poke_preference,
    updated_at: raw.updated_at ?? null,
  };
}

/** 群聊性格三项里改了哪些：PATCH 只发这些（后端 `exclude_unset`）。 */
export interface PersonalityDraft {
  activity: number;
  repeat: number;
  poke: GroupPokePreference;
}

export function personalityDraftFrom(settings: GroupCultureSettings): PersonalityDraft {
  return {
    activity: toPercent(settings.activity_level, DEFAULT_GROUP_CULTURE.activity_level),
    repeat: toPercent(settings.repeat_willingness, DEFAULT_GROUP_CULTURE.repeat_willingness),
    poke: settings.poke_preference,
  };
}

export function personalityPatch(saved: GroupCultureSettings, draft: PersonalityDraft): GroupCultureSettingsPatch {
  const base = personalityDraftFrom(saved);
  const patch: GroupCultureSettingsPatch = {};
  if (base.activity !== draft.activity) patch.activity_level = fromPercent(draft.activity);
  if (base.repeat !== draft.repeat) patch.repeat_willingness = fromPercent(draft.repeat);
  if (base.poke !== draft.poke) patch.poke_preference = draft.poke;
  return patch;
}

/** 活跃度滑块下的一句话（0–100）。 */
export function activityLabel(value: number): string {
  if (value < 20) return '潜水型：几乎只看不说';
  if (value < 45) return '偏安静：有话题才冒泡';
  if (value < 70) return '适中：常常接话';
  if (value < 90) return '活跃：爱凑热闹';
  return '话痨型：几乎每段都想插一句';
}

export function repeatLabel(value: number): string {
  if (value < 15) return '几乎不复读';
  if (value < 45) return '偶尔跟一下';
  if (value < 75) return '复读链起来就常跟';
  return '见复读就想跟';
}

export function nextVisibility(current: GroupJargonVisibility): GroupJargonVisibility {
  return current === 'cross_group_ok' ? 'group_only' : 'cross_group_ok';
}

/**
 * 词条「可跨群」是否真的生效：与后端 `_export_terms()` 同一组条件——
 * 启用、标了可跨群、且本群总开关没关。
 */
export function crossGroupEffective(item: Pick<GroupJargonItem, 'visibility' | 'enabled'>, exportAllowed: boolean): boolean {
  return item.enabled && item.visibility === 'cross_group_ok' && exportAllowed;
}

/** 与后端 `normalize_term` 一致：NFKC + 合并空白 + casefold（JS 用 toLowerCase 近似）。 */
export function normalizeTerm(text: string): string {
  return text.split(/\s+/).filter(Boolean).join(' ').normalize('NFKC').toLowerCase();
}

/** 原样回写一条词条时的请求体：`meaning` 必填，所以每次都带整条。 */
export function jargonInputFrom(
  item: GroupJargonItem,
  change: Partial<Pick<GroupJargonItem, 'visibility' | 'enabled'>> = {},
) {
  return {
    term: item.term,
    meaning: item.meaning,
    usage_example: item.usage_example ?? '',
    tone: item.tone ?? '',
    weight: item.weight,
    visibility: change.visibility ?? item.visibility,
    enabled: change.enabled ?? item.enabled,
  };
}

export function formatScore(score: unknown): string {
  const n = typeof score === 'number' ? score : Number(score);
  return Number.isFinite(n) ? n.toFixed(2) : '—';
}

/** 「群聊决策: light_react · score=0.42 · 有点兴趣」 */
export function formatGroupDecision(decision: GroupInterestDecision): string {
  const parts = decision.decision === 'consider'
    ? [DECISION_ACTION_LABELS.consider]
    : [`群聊决策: ${decision.decision || 'unknown'}`, `score=${formatScore(decision.score)}`];
  const reason = decision.reason_code ? DECISION_REASON_LABELS[decision.reason_code] ?? decision.reason_code : '';
  if (reason) parts.push(reason);
  if (typeof decision.defer_seconds === 'number' && decision.defer_seconds > 0) {
    parts.push(`观望 ${decision.defer_seconds}s`);
  }
  if (decision.repeat_candidate) parts.push('有可跟的复读');
  return parts.join(' · ');
}

export type DecisionTone = 'reply' | 'react' | 'quiet';

export function decisionTone(action: string): DecisionTone {
  if (action === 'reply') return 'reply';
  if (action === 'light_react' || action === 'defer_and_watch') return 'react';
  return 'quiet';
}

/** 「命中共同群友的跨群梗 ×2（来源群不公开）」 */
export function formatCrossGroupHint(count: number): string {
  return `命中共同群友的跨群梗 ×${count}（来源群不公开）`;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

/** 行为日志把业务属性包在 `attributes.attributes` 里：两层都看，外层优先。 */
function layers(entry: Pick<LogEntry, 'attributes'>): Record<string, unknown>[] {
  const outer = asRecord(entry.attributes);
  if (!outer) return [];
  const inner = asRecord(outer.attributes);
  return inner ? [outer, inner] : [outer];
}

export const GROUP_INTEREST_EVENT = 'group_interest_decided';

/**
 * 从 `group_interest_decided` 日志里读出决策；别的事件一律返回 null。
 *
 * 只认事件名：其它日志的属性里也可能碰巧有 `decision` / `score` 键，
 * 按键名猜会把无关日志画成群聊决策。
 */
export function decisionFromLogEntry(entry: Pick<LogEntry, 'attributes' | 'event_name'>): GroupInterestDecision | null {
  if (entry.event_name !== GROUP_INTEREST_EVENT) return null;
  for (const layer of layers(entry)) {
    if (typeof layer.decision !== 'string') continue;
    const score = typeof layer.score === 'number' ? layer.score : Number(layer.score);
    return {
      decision: layer.decision,
      score: Number.isFinite(score) ? score : Number.NaN,
      reason_code: typeof layer.reason_code === 'string' ? layer.reason_code : '',
      defer_seconds: typeof layer.defer_seconds === 'number' ? layer.defer_seconds : null,
      repeat_candidate: layer.repeat_candidate === true,
    };
  }
  return null;
}

/**
 * 本轮用到的共同群友跨群梗条数（`compiled.meta["mutual_group_jargon_count"]`）。
 *
 * 后端按设计不暴露来源群；只要日志带了这个计数且大于 0 就提示。
 */
export function crossGroupCountFromLogEntry(entry: Pick<LogEntry, 'attributes'>): number {
  for (const layer of layers(entry)) {
    const n = layer.mutual_group_jargon_count;
    if (typeof n === 'number' && Number.isFinite(n) && n > 0) return Math.floor(n);
  }
  return 0;
}
