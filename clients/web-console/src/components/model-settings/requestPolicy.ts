import type { ModelPatch, ModelRequestPolicy, ProviderDraftInput, ResolveResponse, SettingsConfig } from '../../types';

type Settings = Partial<ModelRequestPolicy>;
const cap = (value?: number | null) => value === -1 || value == null ? null : value;
const validCap = (value?: number | null) => value == null || value === -1 || (Number.isSafeInteger(value) && value > 0);
export const displayCap = (value?: number | null) => value != null && value > 0 ? value.toLocaleString('zh-CN') : '不限';

export function inheritPolicy(policy: ModelRequestPolicy) {
  // A provider never copies the shared allowance into a new per-provider allowance.
  return { ...policy, daily_token_limit: null, request_mode: 'inherit' as const };
}

export function requestIssues(policy: Settings) {
  const first = policy.first_response_seconds;
  const total = policy.timeout_seconds;
  const issues: string[] = [];
  if ([total, first].some(n => n === undefined || !Number.isFinite(n) || n < 1 || n > 600)) {
    issues.push('等待时间须在 1 到 600 秒之间');
  } else if (first! > total!) {
    issues.push('首次响应时间不能超过整体请求时间');
  }
  if (!validCap(policy.max_output_tokens)) issues.push('单次输出上限请填写正整数或留空');
  if (!validCap(policy.daily_token_limit)) issues.push('每日额度请填写正整数或留空');
  return issues;
}

export function samePolicy(a?: Settings, b?: Settings) {
  if (!a || !b) return a === b;
  return a.timeout_seconds === b.timeout_seconds && a.first_response_seconds === b.first_response_seconds &&
    cap(a.max_output_tokens) === cap(b.max_output_tokens) && cap(a.daily_token_limit) === cap(b.daily_token_limit);
}

export function outputCeiling(provider: ProviderDraftInput, policy?: ModelRequestPolicy) {
  const local = cap(provider.max_output_tokens);
  const global = cap(policy?.max_output_tokens);
  if (!provider.request_mode || !policy) return local;
  if (provider.request_mode === 'inherit' || local === null) return global;
  return global === null ? local : Math.min(local, global);
}

const hasFields = (row: Settings) => row.daily_token_limit !== undefined && row.max_output_tokens !== undefined
  && row.first_response_seconds !== undefined && row.timeout_seconds !== undefined;

type PolicyResult = Pick<ResolveResponse, 'providers' | 'request_policy'>;

export function confirmsPolicy(config: Pick<SettingsConfig, 'providers' | 'request_policy'>, patch: ModelPatch, result: PolicyResult) {
  const global = patch.request_policy ?? config.request_policy;
  const changed = patch.providers?.filter(p => p.request_mode != null) ?? [];
  if (!global) return !changed.length;
  if (!patch.request_policy && !changed.length) return true;
  if (!result.request_policy || !hasFields(result.request_policy) || !samePolicy(result.request_policy, global)) return false;
  const expected = new Map<string, ProviderDraftInput>();
  if (patch.request_policy) {
    for (const row of config.providers) expected.set(row.provider_id, row);
  }
  for (const row of changed) expected.set(row.provider_id, row);
  for (const row of expected.values()) {
    const wanted = row.request_mode === 'inherit' ? inheritPolicy(global) : row;
    const read = result.providers?.find(p => p.provider_id === row.provider_id);
    if (!read || !hasFields(read) || read.request_mode !== row.request_mode || !samePolicy(wanted, read) ||
      read.effective_max_output_tokens !== outputCeiling(row, global)) return false;
  }
  return true;
}

export function policyChanges(before: ModelRequestPolicy, value: ModelRequestPolicy) {
  const lines: string[] = [];
  if (before.first_response_seconds !== value.first_response_seconds)
    lines.push('首次有效响应 · ' + before.first_response_seconds + ' → ' + value.first_response_seconds + ' 秒');
  if (before.timeout_seconds !== value.timeout_seconds)
    lines.push('整体请求 · ' + before.timeout_seconds + ' → ' + value.timeout_seconds + ' 秒');
  if (cap(before.max_output_tokens) !== cap(value.max_output_tokens))
    lines.push('单次输出上限 · ' + displayCap(before.max_output_tokens) + ' → ' + displayCap(value.max_output_tokens));
  if (cap(before.daily_token_limit) !== cap(value.daily_token_limit))
    lines.push('每日共享额度 · ' + displayCap(before.daily_token_limit) + ' → ' + displayCap(value.daily_token_limit));
  return lines;
}
