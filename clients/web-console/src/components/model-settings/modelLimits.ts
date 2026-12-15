import type { ProviderDraftInput, ProviderModel, ProviderView } from '../../types';
import { modelsEqual, providerEquals, toProviderDraft } from './shared';
import type { ProviderUse } from './distribution';

export type Limit = 'context_window_tokens' | 'max_output_tokens';
export type InputValues = Partial<Record<Limit, string>>;
export const tokenLabel = (n?: number | null) => n && n > 0 ? n.toLocaleString('zh-CN') : '自动';

export function parseLimit(raw: string) {
  const value = raw.trim();
  if (!value) return null;
  return /^\d+$/.test(value) && Number.isSafeInteger(+value) && +value > 0 ? +value : NaN;
}

export function limitErrors(m: ProviderModel) {
  const context = m.context_window_tokens;
  const output = m.max_output_tokens;
  const invalid = '请填写正整数或留空';
  const errors: InputValues = {};
  if (Number.isNaN(context)) errors.context_window_tokens = invalid;
  else if (context === 1) errors.context_window_tokens = '窗口需容纳输入与输出';
  if (Number.isNaN(output)) errors.max_output_tokens = invalid;
  else if (output && context && output >= context) errors.max_output_tokens = '输出上限必须小于上下文窗口';
  return errors;
}

export function outputLimit(m: ProviderModel, cap: number | null) {
  const custom = m.max_output_tokens;
  const ceiling = cap && cap > 0 ? cap : null;
  const capped = !!(custom && ceiling && custom > ceiling);
  const effective = capped ? ceiling : custom ?? ceiling;
  const windowBound = !!(m.context_window_tokens && effective && effective >= m.context_window_tokens);
  const label = windowBound ? '按剩余窗口' : tokenLabel(effective);
  const hint = capped ? '受供应商限制，最多 ' + label : windowBound ? '继承值过大，按剩余窗口计算' :
    custom ? '自定义 · 单次生成上限' : ceiling ? '继承供应商 · ' + label : '沿用调用设置';
  return { label, hint, capped, windowBound };
}

export function providerChanges(draft: ProviderDraftInput, saved: ProviderView | undefined, uses: ProviderUse[], chat: boolean) {
  const lines: string[] = [];
  const cap = draft.max_output_tokens;
  const whole = !saved || !providerEquals({ ...draft, models: saved.models }, toProviderDraft(saved));
  const affected = new Set<string>();
  if (saved && cap !== saved.max_output_tokens) lines.push('供应商输出上限 · ' + tokenLabel(saved.max_output_tokens) + ' → ' + tokenLabel(cap));
  if (saved && saved.kind !== draft.kind) lines.push('协议 · ' + saved.kind + ' → ' + draft.kind);
  if (saved && saved.base_url !== draft.base_url) lines.push('更改服务地址');
  if (saved && saved.timeout_seconds !== draft.timeout_seconds) lines.push('超时 · ' + draft.timeout_seconds + ' 秒');
  if (saved && saved.daily_token_limit !== draft.daily_token_limit) lines.push('日限额 · ' + tokenLabel(draft.daily_token_limit));
  for (const model of draft.models ?? []) {
    const prev = saved?.models.find(m => m.model_id === model.model_id);
    const limit = outputLimit(model, cap);
    if (prev && modelsEqual([prev], [model]) && !(chat && saved?.max_output_tokens !== cap)) continue;
    affected.add(model.model_id);
    const state = (prev ? '' : '新增 · ') + (model.enabled ? '启用' : '停用');
    const info = ['上下文 ' + tokenLabel(model.context_window_tokens),
      model.max_output_tokens ? '输出 ' + tokenLabel(model.max_output_tokens) : '输出继承 · ' + limit.label];
    if (limit.capped || limit.windowBound) info.push(limit.hint);
    lines.push([model.model_id, state, ...(chat ? info : [])].join(' · '));
  }
  for (const m of saved?.models ?? []) {
    if (!draft.models?.some(item => item.model_id === m.model_id)) lines.push('移出清单 · ' + m.model_id);
  }
  const related = uses.filter(u => whole || affected.has(u.model));
  return { lines, related };
}
