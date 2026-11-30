/**
 * 衣橱表单的纯逻辑。
 *
 * 关键在「新增还是覆盖」：`PUT /v1/world/wardrobe/{outfit_id}` 的路径段决定
 * 这次保存是新增还是改一条已有的。标识生成错一次，用户就会看到"新增了一条，
 * 原来那条不见了"。
 */
import { describe, expect, it } from 'vitest';
import {
  EMPTY_OUTFIT_DRAFT,
  draftFromItem,
  nextOutfitId,
  outfitPayload,
  toggleWeather,
} from './wardrobe';
import type { WardrobeItem } from './types';

const ITEM: WardrobeItem = {
  outfit_id: 'outfit-1',
  name: '亚麻外套',
  description_zh: '浅色亚麻外套配白鞋',
  prompt_tags_en: 'linen coat, white sneakers',
  weather_suitability: ['sunny', 'any'],
  formality: 'casual',
};

describe('nextOutfitId', () => {
  it('正常情况下就是时间戳', () => {
    expect(nextOutfitId([], 1733011200000)).toBe('outfit-1733011200000');
  });

  it('同一毫秒连点两次不会撞号', () => {
    const now = 1733011200000;
    const first = nextOutfitId([], now);
    const second = nextOutfitId([first], now);
    expect(second).not.toBe(first);
    expect(second).toBe('outfit-1733011200000-1');
  });

  it('连续三次也不撞', () => {
    const now = 1733011200000;
    const ids = ['outfit-1733011200000', 'outfit-1733011200000-1'];
    expect(nextOutfitId(ids, now)).toBe('outfit-1733011200000-2');
  });
});

describe('outfitPayload', () => {
  it('去掉首尾空白后提交', () => {
    const result = outfitPayload({
      ...EMPTY_OUTFIT_DRAFT,
      name: '  外套  ',
      description_zh: '  浅色  ',
      prompt_tags_en: '  linen coat  ',
    });
    expect(result).toEqual({
      body: {
        name: '外套',
        description_zh: '浅色',
        prompt_tags_en: 'linen coat',
        weather_suitability: ['any'],
        formality: 'casual',
      },
    });
  });

  it.each([
    ['name', { name: '   ' }],
    ['description_zh', { description_zh: '' }],
    ['prompt_tags_en', { prompt_tags_en: '  ' }],
  ] as const)('%s 为空时不发请求', (_field, override) => {
    const result = outfitPayload({ ...EMPTY_OUTFIT_DRAFT, name: 'a', description_zh: 'b', prompt_tags_en: 'c', ...override });
    expect(result).toHaveProperty('error');
  });

  it('天气被清空时退回 any：空列表在后端没有意义', () => {
    const result = outfitPayload({
      ...EMPTY_OUTFIT_DRAFT,
      name: 'a',
      description_zh: 'b',
      prompt_tags_en: 'c',
      weather_suitability: [],
    });
    expect(result).toEqual({ body: expect.objectContaining({ weather_suitability: ['any'] }) });
  });
});

describe('toggleWeather', () => {
  it('勾选具体天气会摘掉 any', () => {
    expect(toggleWeather(['any'], 'sunny')).toEqual(['sunny']);
  });

  it('勾选 any 会清掉所有具体天气', () => {
    expect(toggleWeather(['sunny', 'cold'], 'any')).toEqual(['any']);
  });

  it('再点一次同项是取消', () => {
    expect(toggleWeather(['sunny'], 'sunny')).toEqual([]);
    expect(toggleWeather(['any'], 'any')).toEqual([]);
  });
});

describe('draftFromItem', () => {
  it('原样抄进来，不补默认值', () => {
    expect(draftFromItem(ITEM)).toEqual({
      outfit_id: 'outfit-1',
      name: '亚麻外套',
      description_zh: '浅色亚麻外套配白鞋',
      prompt_tags_en: 'linen coat, white sneakers',
      weather_suitability: ['sunny', 'any'],
      formality: 'casual',
    });
  });

  it('复制出来的数组不是同一个引用（编辑不会改到原条目）', () => {
    const draft = draftFromItem(ITEM);
    expect(draft.weather_suitability).not.toBe(ITEM.weather_suitability);
  });
});
