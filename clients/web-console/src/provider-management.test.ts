import { expect, it } from 'vitest';
import { searchPages } from './components/PageSearch';
import { modelsEqual } from './components/model-settings/shared';
import { limitErrors, outputLimit, parseLimit } from './components/model-settings/modelLimits';

const model = { model_id: 'chat', note: '', enabled: true };

it('供应商、模型库、管理连接都指向供应商管理，原分配仍可搜索', () => {
  for (const term of ['供应商', '模型库', '管理连接']) {
    expect(searchPages(true, false, term)[0]?.path).toBe('/settings/model?tab=providers');
  }
  expect(searchPages(true, false, '模型分配')[0]?.path).toBe('/settings/model');
});

it('旧值兼容空覆盖，窗口和输出变化都需要重新核对', () => {
  expect(modelsEqual([model], [{ ...model, max_output_tokens: null, context_window_tokens: null }])).toBe(true);
  expect(modelsEqual([model], [{ ...model, max_output_tokens: 8192 }])).toBe(false);
  expect(modelsEqual([model], [{ ...model, context_window_tokens: 8192 }])).toBe(false);
});

it('模型显式值等于供应商上限也不会变回继承，解除限制后按原值生效', () => {
  const fixed = { ...model, max_output_tokens: 8192 };
  expect(outputLimit(fixed, 8192).label).toBe(outputLimit(model, 8192).label);
  expect(outputLimit(fixed, 16384).label).toBe('8,192');
  expect(outputLimit(model, 16384).label).toBe('16,384');
  expect(outputLimit(fixed, 4096)).toMatchObject({ capped: true, label: '4,096' });
  expect(outputLimit(fixed, -1)).toMatchObject({ capped: false, label: '8,192' });
  expect(outputLimit({ ...model, context_window_tokens: 4096 }, 8192).windowBound).toBe(true);
});

it('单项留空恢复默认，模型值拒绝负数、零和小数，输出必须给输入留空间', () => {
  expect(parseLimit(' ')).toBeNull();
  expect(parseLimit('4096')).toBe(4096);
  for (const value of ['0', '-1', '1.5', '2e5', '9007199254740992']) {
    expect(limitErrors({ ...model, max_output_tokens: parseLimit(value) }).max_output_tokens).toBeTruthy();
  }
  expect(limitErrors({ ...model, max_output_tokens: 16, context_window_tokens: 16 }).max_output_tokens).toBeTruthy();
  expect(limitErrors({ ...model, max_output_tokens: 15, context_window_tokens: 16 })).toEqual({});
});
