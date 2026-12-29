import type { ModelRequestPolicy, ProviderDraftInput, ProviderModel, ProviderView } from '../../types';
import { modelsEqual, providerEquals, toProviderDraft } from './shared';
import type { ProviderUse } from './distribution';
import { displayCap, outputCeiling } from './requestPolicy';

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

export function outputLimit(m: ProviderModel, cap: number | null, scope = '供应商') {
  const custom = m.max_output_tokens;
  const ceiling = cap && cap > 0 ? cap : null;
  const capped = !!(custom && ceiling && custom > ceiling);
  const effective = capped ? ceiling : custom ?? ceiling;
  const windowBound = !!(m.context_window_tokens && effective && effective >= m.context_window_tokens);
  const label = windowBound ? '按剩余窗口' : tokenLabel(effective);
  const hint = capped ? '受' + scope + '限制，最多 ' + label : windowBound ? '继承值过大，按剩余窗口计算' :
    custom ? '自定义 · 单次生成上限' : ceiling ? '继承' + scope + ' · ' + label : '沿用调用设置';
  return { label, hint, capped, windowBound };
}

export function providerChanges(draft: ProviderDraftInput, saved: ProviderView | undefined, uses: ProviderUse[], chat: boolean, policy?: ModelRequestPolicy) {
  const lines: string[] = [];
  const cap = outputCeiling(draft, policy);
  const previousCap = saved && outputCeiling(saved, policy);
  const whole = !saved || !providerEquals({ ...draft, models: saved.models }, toProviderDraft(saved));
  const affected = new Set<string>();
  if (saved && draft.request_mode !== saved.request_mode)
    lines.push(draft.request_mode === 'inherit' ? '请求设置 · 跟随全局' : '请求设置 · 单独设置');
  if (saved && cap !== previousCap) lines.push('供应商输出上限 · ' + displayCap(previousCap) + ' → ' + displayCap(cap));
  if (saved && draft.max_output_tokens !== saved.max_output_tokens && cap === previousCap)
    lines.push('单次输出 · ' + displayCap(draft.max_output_tokens) + '，当前生效 ' + displayCap(cap));
  if (saved && draft.first_response_seconds !== saved.first_response_seconds)
    lines.push('首次有效响应 · ' + draft.first_response_seconds + ' 秒');
  if (saved && saved.kind !== draft.kind) lines.push('协议 · ' + saved.kind + ' → ' + draft.kind);
  if (saved && saved.base_url !== draft.base_url) lines.push('更改服务地址');
  if (saved && saved.timeout_seconds !== draft.timeout_seconds) lines.push('整体请求 · ' + draft.timeout_seconds + ' 秒');
  if (saved && saved.daily_token_limit !== draft.daily_token_limit) lines.push('本供应商每日额度 · ' + displayCap(draft.daily_token_limit));
  for (const model of draft.models ?? []) {
    const prev = saved?.models.find(m => m.model_id === model.model_id);
    const limit = outputLimit(model, cap);
    if (prev && modelsEqual([prev], [model]) && !(chat && previousCap !== cap)) continue;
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
