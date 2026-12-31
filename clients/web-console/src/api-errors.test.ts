import { describe, expect, it } from 'vitest';

import { ApiError, parseErrorResponse } from './api';
import { failure } from './components/system/common';
import { explainError, explainTurnError } from './errors';

describe('API error formats', () => {
  it('保留同一 HTTP 状态下的不同阻断原因与明确的不可重试标记', async () => {
    for (const message of ['当前账号没有所选知识库的读取权限', '当前实例没有主动推送权限']) {
      const error = await parseErrorResponse(Response.json(
        { error: { code: 'forbidden', message, detail: 'private upstream' } }, { status: 403 },
      ));
      expect(failure(error)).toBe(message);
      expect(explainError(error)).toMatchObject({ reason: message, detail: null, retriable: false });
    }
    const uncertain = new ApiError(504, 'provider_timeout', '投递结果待核对', false);
    expect(explainError(uncertain)).toMatchObject({ reason: '投递结果待核对', retriable: false, hint: '' });
  });

  it('模型鉴权不提示重新登录，非公开的原始异常不显示', () => {
    expect(explainTurnError({ code: 'unauthorized' }).reason).toContain('模型服务');
    expect(explainTurnError({ code: 'quota_exhausted' }).reason).toContain('额度');
    expect(explainTurnError({ code: 'invalid_model_output' })).toMatchObject({
      reason: '模型输出未通过格式校验', retriable: false,
    });
    expect(explainTurnError({ code: 'provider_timeout', message: '等待图片理解超时' }).reason).toBe('等待图片理解超时');
    expect(explainError(new Error('private upstream')).reason).not.toContain('private upstream');
  });
  it.each([
    [400, 'invalid_request', false],
    [401, 'unauthorized', false],
    [403, 'forbidden', false],
    [404, 'not_found', false],
    [405, 'invalid_request', false],
    [409, 'conflict', false],
    [422, 'invalid_request', false],
    [429, 'rate_limited', true],
    [502, 'internal', true],
  ] as const)('classifies unstructured HTTP %i errors', async (status, code, retriable) => {
    const error = await parseErrorResponse(new Response('{"detail":"synthetic internal data"}', { status }));
    expect(error).toMatchObject({ status, code, retriable });
    expect(error.message).not.toContain('synthetic internal data');
    if (status === 422) {
      expect(explainError(error)).toMatchObject({ reason: '请求参数不合法', retriable: false });
    }
  });

  it('prefers the v1 error over the status fallback', async () => {
    const response = Response.json(
      { schema_version: 'v1', error: { code: 'config_invalid', message: '配置不合法', detail: 'provider' } },
      { status: 422, headers: { 'X-Trace-Id': 'tr_synthetic' } },
    );
    expect(await parseErrorResponse(response)).toMatchObject({
      code: 'config_invalid', message: '配置不合法', detail: 'provider', traceId: 'tr_synthetic',
    });
  });
});
