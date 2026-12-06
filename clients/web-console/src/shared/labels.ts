export const ORIGIN_LABELS: Record<string, string> = {
  simulated: '模拟',
  user_statement: '用户陈述',
  external_observation: '外部观察',
  verified_source: '可靠来源',
  tool_receipt: '工具回执',
  model_inference: '模型推断',
};

export const VISIBILITY_LABELS: Record<string, string> = {
  private_only: '仅私聊可见',
  group_safe: '群聊可用',
  public_safe: '公开可用',
};

export const MEMORY_KIND_LABELS: Record<string, string> = {
  fact: '事实',
  preference: '偏好',
  relationship: '关系',
  commitment: '约定',
  episode: '片段',
};

export const CONVERSATION_SCOPE_LABELS: Record<string, string> = {
  private: '私聊',
  group: '群聊',
};

export const EMOTION_LABELS: Record<string, string> = {
  calm: '平静',
  warm: '温暖',
  tired: '疲惫',
  curious: '好奇',
  uneasy: '不安',
  content: '满足',
};

export const PROOF_STATUS_LABELS: Record<string, string> = {
  proved: '已证明',
  unverified: '待验证',
  unknown: '状态未知',
};

export function labelOf(
  map: Record<string, string>,
  value: string | null | undefined,
  fallback = '未标明',
): string {
  const key = (value ?? '').trim();
  if (!key) return fallback;
  return map[key] ?? key;
}
