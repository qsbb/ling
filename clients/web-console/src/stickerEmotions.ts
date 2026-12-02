/**
 * 表情包情绪标签的中文名与候选标签草稿的纯函数（图库与待审池共用）。
 *
 * 预设七类与后端 `ling/domains/media/stickers.py` 的 `EMOTION_TAGS` 一致；
 * VLM 也可能给出预设以外的自由标签，那些原样显示。
 */
import type { StickerCandidate, StickerTagOverrides } from './types';

export const EMOTION_LABELS: Readonly<Record<string, string>> = {
  happy: '开心',
  playful: '调皮 / 撒娇',
  speechless: '无语',
  confused: '疑惑',
  shy: '害羞',
  goodnight: '晚安',
  cheer: '加油 / 鼓励',
};

export const DEFAULT_EMOTION_TAGS: readonly string[] = Object.keys(EMOTION_LABELS);

/** 与后端 `StickerTagOverrides` 的上限一致。 */
export const MAX_CANDIDATE_TAGS = 16;
export const MAX_CANDIDATE_TAG_LENGTH = 64;
export const MAX_CANDIDATE_TEXT_LENGTH = 400;

export function emotionLabel(tag: string): string {
  return EMOTION_LABELS[tag] ?? tag;
}

/** 是不是七类预设之一（只有这些能参与情绪联动发送）。 */
export function isPresetEmotion(tag: string): boolean {
  return Object.prototype.hasOwnProperty.call(EMOTION_LABELS, tag);
}

/** 候选的就地编辑草稿。 */
export interface CandidateDraft {
  emotion_tags: string[];
  caption: string;
  scene_hint: string;
}

/**
 * 按后端 `_apply_tags` 的规则规范化：trim、小写、去空、去重（保序），并截到上限。
 * 前后端用同一套规则，才能正确判断"有没有改过"。
 */
export function normalizeTags(tags: readonly string[]): string[] {
  const out: string[] = [];
  for (const raw of tags) {
    const tag = raw.replace(/\0/g, '').trim().toLowerCase().slice(0, MAX_CANDIDATE_TAG_LENGTH);
    if (tag && !out.includes(tag)) out.push(tag);
    if (out.length >= MAX_CANDIDATE_TAGS) break;
  }
  return out;
}

/** 逗号 / 顿号 / 空白分隔的自由输入 → 标签数组。 */
export function parseTagInput(text: string): string[] {
  return text.split(/[,，、\s]+/).filter((part) => part !== '');
}

export function draftFromCandidate(candidate: StickerCandidate): CandidateDraft {
  return {
    emotion_tags: normalizeTags(candidate.emotion_tags ?? []),
    caption: candidate.caption ?? '',
    scene_hint: candidate.scene_hint ?? '',
  };
}

function sameTags(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((tag, index) => tag === b[index]);
}

/**
 * 草稿相对 VLM 结果的覆盖：只放改过的键（缺省的键后端沿用原值）。
 * 没有任何改动时返回 `undefined`，调用方据此走不带请求体的 approve / 批量接口。
 */
export function overridesFor(
  candidate: StickerCandidate,
  draft: CandidateDraft | undefined,
): StickerTagOverrides | undefined {
  if (!draft) return undefined;
  const base = draftFromCandidate(candidate);
  const out: StickerTagOverrides = {};
  const tags = normalizeTags(draft.emotion_tags);
  if (!sameTags(tags, base.emotion_tags)) out.emotion_tags = tags;
  const caption = draft.caption.trim().slice(0, MAX_CANDIDATE_TEXT_LENGTH);
  if (caption !== base.caption.trim()) out.caption = caption;
  const scene = draft.scene_hint.trim().slice(0, MAX_CANDIDATE_TEXT_LENGTH);
  if (scene !== base.scene_hint.trim()) out.scene_hint = scene;
  return Object.keys(out).length > 0 ? out : undefined;
}

/**
 * 收录后图库里的 `emotion` 取「第一个命中预设的标签」（`publish_candidate`）。
 * 一个都没命中时她发表情包时选不到这张——界面需要提前说。
 */
export function hasPresetEmotion(tags: readonly string[]): boolean {
  return tags.some(isPresetEmotion);
}
