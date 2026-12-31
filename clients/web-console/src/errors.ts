/** 把服务端错误码翻译成用户能执行的提示；不吞掉具体原因。 */
import { ApiError } from './api';
import type { ErrorPayload } from './types';

export interface ExplainedError {
  /** 一句话原因。 */
  reason: string;
  /** 可执行的建议；没有就给空串。 */
  hint: string;
  retriable: boolean;
  code: string;
  detail: string | null;
  traceId: string | null;
}

const CODE_TEXT: Record<string, { reason: string; hint: string; retriable?: boolean }> = {
  unauthorized: {
    reason: '登录已过期，需要重新登录',
    hint: '重新登录后会自动回到当前会话。',
    retriable: false,
  },
  forbidden: { reason: '当前账号权限不足', hint: '', retriable: false },
  not_found: { reason: '目标不存在或已被删除', hint: '刷新会话列表后重试。', retriable: false },
  conflict: { reason: '状态冲突', hint: '刷新后按最新状态操作。', retriable: false },
  rate_limited: { reason: '请求过于频繁，被服务端限流', hint: '稍等片刻再试。', retriable: true },
  quota_exhausted: { reason: '模型调用额度已用完', hint: '请核对供应商额度或等待额度恢复。' },
  provider_unavailable: {
    reason: '模型供应商不可用',
    hint: '检查设置页的供应商地址与密钥，或先切换到可用供应商。',
    retriable: true,
  },
  provider_timeout: {
    reason: '模型响应超时',
    hint: '供应商没有在限定时间内返回；可以直接重试，或在设置页调大超时时间。',
    retriable: true,
  },
  invalid_model_output: {
    reason: '模型输出未通过格式校验',
    hint: '请在消息处理记录中核对具体原因。',
    retriable: false,
  },
  provider_error: {
    reason: '模型供应商返回错误',
    hint: '检查密钥、额度与模型 ID；也可以稍后重试。',
    retriable: true,
  },
  cancelled: { reason: '本轮已中断', hint: '已保留中断前生成的内容；可重试。', retriable: true },
  unsupported_capability: { reason: '当前配置不支持该能力', hint: '', retriable: false },
  config_invalid: {
    reason: '模型配置校验未通过',
    hint: '到设置页修正职责绑定或供应商后再试。',
    retriable: false,
  },
  secret_missing: {
    reason: '供应商还没有保存密钥',
    hint: '到设置页为对应供应商保存密钥。',
    retriable: false,
  },
  internal: { reason: '服务端内部错误', hint: '可以重试；持续失败请查看服务端日志。', retriable: true },
  network_error: {
    reason: '无法连接服务端',
    hint: '确认后端进程与网络可用后重试。',
    retriable: true,
  },
  invalid_request: { reason: '请求参数不合法', hint: '', retriable: false },
};

export function explainError(error: unknown): ExplainedError {
  if (error instanceof ApiError) {
    const known = CODE_TEXT[error.code];
    const message = error.message === `请求失败（HTTP ${error.status}）` ? '' : error.message.trim();
    return {
      reason: message || known?.reason || error.message || '请求失败',
      hint: message || !error.retriable ? '' : known?.hint ?? '',
      retriable: error.retriable,
      code: error.code,
      detail: error.detail === 'must_change_password' ? error.detail : null,
      traceId: error.traceId,
    };
  }
  if (error && typeof error === 'object' && 'code' in error) {
    const payload = error as Partial<ErrorPayload>;
    const code = typeof payload.code === 'string' ? payload.code : 'internal';
    const known = CODE_TEXT[code];
    const message = typeof payload.message === 'string' && payload.message !== '生成失败'
      ? payload.message.trim() : '';
    const retriable = payload.retriable ?? known?.retriable === true;
    return {
      reason: message || known?.reason || '请求失败',
      hint: message || !retriable ? '' : known?.hint ?? '',
      retriable,
      code,
      detail: null,
      traceId: typeof payload.trace_id === 'string' ? payload.trace_id : null,
    };
  }
  return {
    reason: error instanceof TypeError ? '未能连接到服务，请核对网络和服务状态' : '未取得有效响应',
    hint: '',
    retriable: true,
    code: 'internal',
    detail: null,
    traceId: null,
  };
}

/** 模型拒绝凭据和用户登录失效会使用相同代码。聊天失败按模型阶段解释。 */
export function explainTurnError(error: Partial<ErrorPayload>) {
  const fallback: Record<string, string> = {
    unauthorized: '模型服务拒绝认证，请核对供应商凭据',
    quota_exhausted: '模型调用额度已用完',
    rate_limited: '模型服务限流，请稍后再试',
    internal: '生成未完成，具体原因未确认',
  };
  const message = (!error.message || error.message === '生成失败') && error.code
    ? fallback[error.code] : error.message;
  return explainError({ ...error, message });
}

/** 失败轮次的重试入口文案。 */
export function retryLabel(state: string): string {
  return state === 'stopped' ? '继续这一轮' : '重试';
}
