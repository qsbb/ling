import { describe, expect, it } from 'vitest';
import type { ModelRequestPolicy, ProviderView } from '../../types';
import { newProviderDraft, toProviderDraft } from './shared';
import { confirmsPolicy, inheritPolicy, outputCeiling, requestIssues, samePolicy } from './requestPolicy';
import { outputLimit } from './modelLimits';

const policy: ModelRequestPolicy = {
  first_response_seconds: 45.5, timeout_seconds: 100, max_output_tokens: 4096, daily_token_limit: 60000,
};
const studio: ProviderView = {
  ...inheritPolicy(policy), provider_id: 'studio', kind: 'local', enabled: true, base_url: null,
  has_secret: false, secret_last4: '', secret_fingerprint: '', extra: {}, models: [],
  effective_max_output_tokens: 4096,
};
const config = { providers: [studio], request_policy: policy };

describe('模型请求设置', () => {
  it('新连接继承时间与上限，不能复制出第二份每日额度，老接口仍可使用', () => {
    const draft = newProviderDraft('local', true, policy);
    expect(draft).toMatchObject({ ...policy, request_mode: 'inherit', daily_token_limit: null });
    expect(toProviderDraft(studio)).toEqual(expect.objectContaining({ ...draft, provider_id: 'studio' }));
    const legacy = newProviderDraft('local', true);
    expect(legacy.request_mode).toBeUndefined();
    expect(legacy.timeout_seconds).toBe(60);
    expect(confirmsPolicy({ providers: [] }, { providers: [legacy] }, {})).toBe(true);
    expect(confirmsPolicy({ providers: [] }, { providers: [draft] }, {})).toBe(false);
  });

  it('只接受有效时间和安全整数，-1 与清空的含义一致', () => {
    expect(requestIssues(policy)).toEqual([]);
    expect(requestIssues({ ...policy, timeout_seconds: 45.5 })).toEqual([]);
    expect(requestIssues({ ...policy, timeout_seconds: 45 })).toHaveLength(1);
    for (const n of [Number.NaN, 0, -2, Number.POSITIVE_INFINITY, Number.MAX_SAFE_INTEGER + 1, 2.5]) {
      expect(requestIssues({ ...policy, max_output_tokens: n, daily_token_limit: n })).toHaveLength(2);
    }
    expect(samePolicy({ ...policy, daily_token_limit: -1 }, { ...policy, daily_token_limit: null })).toBe(true);
    for (const n of [0.01, Number.NaN, 601]) expect(requestIssues({ ...policy, first_response_seconds: n })).toHaveLength(1);
  });

  it('取全局、单家与型号的有效最小上限，去掉共享上限后恢复单家设置', () => {
    const draft = { ...toProviderDraft(studio), request_mode: 'custom' as const, max_output_tokens: 8192 };
    expect(outputCeiling(draft, policy)).toBe(4096);
    expect(outputCeiling(draft, { ...policy, max_output_tokens: null })).toBe(8192);
    expect(outputCeiling({ ...draft, max_output_tokens: 1024 }, policy)).toBe(1024);
    const model = { model_id: 'm', enabled: true, note: '', max_output_tokens: 5000 };
    expect(outputLimit(model, outputCeiling(draft, policy), '全局').hint).toContain('受全局限制');
    expect(outputLimit({ ...model, max_output_tokens: 512 }, outputCeiling(draft, policy)).capped).toBe(false);
  });

  it('全局和单家预览必须逐家核对有效值，缺字段与明确留空有区别', () => {
    const request_policy = { ...policy, max_output_tokens: null };
    const row = { ...studio, ...inheritPolicy(request_policy), effective_max_output_tokens: null };
    const patch = { request_policy };
    const result = { ...patch, providers: [row] };
    expect(confirmsPolicy(config, patch, result)).toBe(true);
    expect(confirmsPolicy(config, patch, { ...patch, providers: [] })).toBe(false);
    for (const edit of [{ daily_token_limit: undefined }, { request_mode: 'custom' as const },
      { effective_max_output_tokens: undefined }, { first_response_seconds: 35 }]) {
      expect(confirmsPolicy(config, patch, { ...patch, providers: [{ ...row, ...edit }] })).toBe(false);
    }
    const custom = { ...studio, request_mode: 'custom' as const, max_output_tokens: 8192 };
    const local = { providers: [toProviderDraft(custom)] };
    expect(confirmsPolicy(config, local, { ...config, providers: [custom] })).toBe(true);
    expect(confirmsPolicy(config, local, { ...config, providers: [{ ...custom, effective_max_output_tokens: 8192 }] })).toBe(false);
  });
});
