/**
 * 创作草稿生图的**判定**：哪些草稿能再生一次、按钮该说什么、失败该怎么说。
 *
 * 单独成文件的理由只有一条：这些判定是后端已经定死的规则，界面不该各自
 * 再写一遍。后端 `CreativeStudioStore.claim_generation` 只放行
 * `generation_state ∈ {none, rejected}` 且 `image_url` 为空的草稿，其余一律
 * 409；前端提前禁掉它们，是为了让「点了没反应」变成「看得见的原因」。
 *
 * ## 三条容易写错的边界
 *
 * 1. **有图就禁用**，哪怕状态还是 `rejected`——后端同样按 `image_url` 先判。
 * 2. **`running` 与 `uncertain` 都禁用**：前者是另一笔请求正在路上，后者是
 *    上游**可能已经出了图**（超时/断连/返回体解析不了），再发一次等于重复计费。
 * 3. **`none` 与 `rejected` 才算可开始**，但 `none` 在没有提示词时也不能开始
 *    （后端 422）。
 */
import type { CreativeDraftRecord, CreativeGenerationState } from './types';

export function generationStateOf(draft: CreativeDraftRecord): CreativeGenerationState {
  return draft.generation_state ?? 'none';
}

/** 草稿当前能不能发起一次新的生图。 */
export function canStartGeneration(draft: CreativeDraftRecord): boolean {
  if (draft.image_url) return false;
  const state = generationStateOf(draft);
  return (state === 'none' || state === 'rejected') && Boolean(draft.image_prompt.trim());
}

/** 生图按钮的文案：**状态即文案**，不再另外加一行说明。 */
export function generateActionLabel(draft: CreativeDraftRecord, busy: boolean): string {
  if (busy) return '生成中…';
  if (draft.image_url) return '已生成';
  switch (generationStateOf(draft)) {
    case 'running':
      return '生成中';
    case 'uncertain':
      return '待核对';
    case 'rejected':
      return '重新生成';
    default:
      return '生成插画';
  }
}

/**
 * 状态 → 一句话。返回 `null` 表示这张卡片不需要额外说明。
 *
 * `uncertain` 说"去上游核对"而不是"失败了"，因为后端没有、也不该替用户
 * 断定上游没出图：超时的请求可能已经计费成功。
 */
export function describeGeneration(draft: CreativeDraftRecord): string | null {
  const state = generationStateOf(draft);
  if (state === 'running') return '已提交生成，正在等上游返回；刷新可看到最新状态。';
  if (state === 'uncertain') {
    return '结果未确认：上游可能已经出图，请先到供应商后台核对，不要重复生成。';
  }
  if (state === 'rejected') {
    return draft.generation_error
      ? `生成被拒绝（${draft.generation_error}），可以换一个模型重试。`
      : '生成被拒绝，可以换一个模型重试。';
  }
  return null;
}

/** 主备两个目标必须**不同**；相同就是让备用永远打回同一个错。 */
export function targetsConflict(
  primary: { provider_id: string; model_id: string } | null,
  backup: { provider_id: string; model_id: string } | null,
): boolean {
  if (!primary || !backup) return false;
  return primary.provider_id === backup.provider_id && primary.model_id === backup.model_id;
}

/** 主模型缺失就不能发起：备用不能单独上（后端 `targets` 至少一项，且顺序即主备）。 */
export function describeTargetProblem(
  primary: { provider_id: string; model_id: string } | null,
  backup: { provider_id: string; model_id: string } | null,
): string | null {
  if (!primary) return '先选主模型';
  if (targetsConflict(primary, backup)) return '备用模型不能和主模型相同';
  return null;
}
