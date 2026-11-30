/**
 * 衣橱条目的纯逻辑：新建时生成标识、把表单收成请求体、校验必填项。
 *
 * 与 `api.ts` 分开的原因：`outfit_id` 是 **URL 路径段**，它决定这次 PUT 是
 * "新增"还是"覆盖"。生成规则写在这里，测试才能直接钉住它（而不是渲染
 * 一遍再猜）。
 */
import type { OutfitFormality, OutfitWeather, WardrobeItem, WardrobeItemInput } from './types';

export const OUTFIT_WEATHER_OPTIONS: Array<{ value: OutfitWeather; label: string }> = [
  { value: 'sunny', label: '晴天' },
  { value: 'rainy', label: '雨天' },
  { value: 'cold', label: '寒冷' },
  { value: 'hot', label: '炎热' },
  { value: 'indoor', label: '室内' },
  { value: 'any', label: '不限' },
];

export const OUTFIT_FORMALITY_OPTIONS: Array<{ value: OutfitFormality; label: string }> = [
  { value: 'home', label: '居家' },
  { value: 'casual', label: '休闲' },
  { value: 'outing', label: '外出' },
];

export interface OutfitDraft {
  outfit_id: string;
  name: string;
  description_zh: string;
  prompt_tags_en: string;
  weather_suitability: OutfitWeather[];
  formality: OutfitFormality;
}

export const EMPTY_OUTFIT_DRAFT: OutfitDraft = {
  outfit_id: '',
  name: '',
  description_zh: '',
  prompt_tags_en: '',
  weather_suitability: ['any'],
  formality: 'casual',
};

/** 编辑一套已有条目：原样抄进来，**不补默认值**（否则一保存就改了人家的数据）。 */
export function draftFromItem(item: WardrobeItem): OutfitDraft {
  return {
    outfit_id: item.outfit_id,
    name: item.name,
    description_zh: item.description_zh,
    prompt_tags_en: item.prompt_tags_en,
    weather_suitability: [...item.weather_suitability],
    formality: item.formality,
  };
}

/**
 * 新建条目的标识：`outfit-<毫秒时间戳>`。
 *
 * 不做成随机串是为了**可读**：出问题时能一眼看出是哪次点的。同一毫秒内
 * 连点两次会撞号——所以调用方在拿到结果后要检查 `items` 里是否已有这个 id，
 * 撞了就等下一次（`nextOutfitId` 自带这一步）。
 */
export function nextOutfitId(existing: readonly string[], now: number): string {
  let candidate = `outfit-${now}`;
  let suffix = 1;
  while (existing.includes(candidate)) {
    candidate = `outfit-${now}-${suffix}`;
    suffix += 1;
  }
  return candidate;
}

/** 表单 → 请求体。必填项为空时**不发请求**，返回人话原因。 */
export function outfitPayload(draft: OutfitDraft): { body: WardrobeItemInput } | { error: string } {
  const name = draft.name.trim();
  const description = draft.description_zh.trim();
  const tags = draft.prompt_tags_en.trim();
  if (!name) return { error: '名称不能为空' };
  if (!description) return { error: '中文描述不能为空' };
  if (!tags) return { error: '英文生图标签不能为空' };
  const weather = draft.weather_suitability.length > 0 ? draft.weather_suitability : (['any'] as OutfitWeather[]);
  return {
    body: {
      name,
      description_zh: description,
      prompt_tags_en: tags,
      weather_suitability: weather,
      formality: draft.formality,
    },
  };
}

/**
 * `any` 与具体天气是**互斥**的：后端按列表整体判定，同时出现两者时，
 * 「不限」会变得毫无意义（用户会以为它在兜底，其实只是多了一个标签）。
 * 勾上 `any` 就清掉其它项；勾上任何具体项就摘掉 `any`。
 */
export function toggleWeather(current: readonly OutfitWeather[], value: OutfitWeather): OutfitWeather[] {
  if (value === 'any') return current.includes('any') ? [] : ['any'];
  const rest = current.filter((item) => item !== 'any');
  return rest.includes(value) ? rest.filter((item) => item !== value) : [...rest, value];
}
