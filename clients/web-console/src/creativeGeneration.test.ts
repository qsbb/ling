/**
 * 创作生图的界面判定（纯函数）。
 *
 * 这些规则是后端 `claim_generation` 已经定死的，界面只是提前把不能点的
 * 按钮标出来。**每一条都必须能被一个"错误实现"违反**，否则它不值得存在：
 *
 * - `canStartGeneration`：只看 `state` 会放过"已有图片"的草稿；
 * - `targetsConflict`：只比 provider 会放过"同一家两个模型"之外的漏判；
 * - `describeGeneration`：把 `uncertain` 说成"失败"会让人立刻重试 → 重复计费。
 */
import { describe, expect, it } from 'vitest';
import {
  canStartGeneration,
  describeGeneration,
  describeTargetProblem,
  generateActionLabel,
  generationStateOf,
  targetsConflict,
} from './creativeGeneration';
import type { CreativeDraftRecord } from './types';

function draft(overrides: Partial<CreativeDraftRecord> = {}): CreativeDraftRecord {
  return {
    draft_id: 'd1',
    kind: 'creative_sketch',
    caption: '散步',
    image_prompt: 'a quiet street',
    image_url: null,
    state: 'draft',
    target_channel: null,
    note: '',
    created_at: '2026-11-30T10:00:00Z',
    generation_state: 'none',
    generation_error: null,
    ...overrides,
  };
}

describe('生成状态机', () => {
  it('none 且无图且有待提示词时可以开始', () => {
    expect(canStartGeneration(draft())).toBe(true);
  });

  it('没有提示词就不能开始（后端会 422）', () => {
    expect(canStartGeneration(draft({ image_prompt: '' }))).toBe(false);
  });

  it('running / uncertain 都禁止再次生成', () => {
    expect(canStartGeneration(draft({ generation_state: 'running' }))).toBe(false);
    expect(canStartGeneration(draft({ generation_state: 'uncertain' }))).toBe(false);
  });

  it('rejected 可以重试', () => {
    expect(canStartGeneration(draft({ generation_state: 'rejected' }))).toBe(true);
  });

  it('已经有图片就禁止——哪怕状态仍是 rejected', () => {
    // 这条是区分力所在：只看 state 的实现会在这里返回 true。
    expect(
      canStartGeneration(
        draft({ generation_state: 'rejected', image_url: 'data:image/png;base64,AAAA' }),
      ),
    ).toBe(false);
  });

  it('ready 且没图（异常数据）也不放行：ready 不该被当成"可以再来一次"', () => {
    expect(canStartGeneration(draft({ generation_state: 'ready' }))).toBe(false);
  });

  it('缺 generation_state 的旧草稿按 none 理解', () => {
    const legacy = draft();
    delete (legacy as { generation_state?: unknown }).generation_state;
    expect(generationStateOf(legacy)).toBe('none');
    expect(canStartGeneration(legacy)).toBe(true);
  });
});

describe('按钮文案', () => {
  it('每种状态各一个字样，且忙碌态优先', () => {
    expect(generateActionLabel(draft({ generation_state: 'none' }), false)).toBe('生成插画');
    expect(generateActionLabel(draft({ generation_state: 'running' }), false)).toBe('生成中');
    expect(generateActionLabel(draft({ generation_state: 'uncertain' }), false)).toBe('待核对');
    expect(generateActionLabel(draft({ generation_state: 'rejected' }), false)).toBe('重新生成');
    expect(
      generateActionLabel(draft({ image_url: 'https://example.test/a.png', generation_state: 'ready' }), false),
    ).toBe('已生成');
    expect(generateActionLabel(draft(), true)).toBe('生成中…');
  });
});

describe('状态说明', () => {
  it('uncertain 说的是"去上游核对"，不是"失败"', () => {
    const text = describeGeneration(draft({ generation_state: 'uncertain' }));
    expect(text).toContain('上游');
    expect(text).toContain('不要重复生成');
    expect(text).not.toContain('失败');
  });

  it('running 说明是"已提交"，rejected 才说"被拒绝"并建议换模型', () => {
    expect(describeGeneration(draft({ generation_state: 'running' }))).toContain('已提交');
    const rejected = describeGeneration(
      draft({ generation_state: 'rejected', generation_error: 'http_429' }),
    );
    expect(rejected).toContain('被拒绝');
    expect(rejected).toContain('http_429');
  });

  it('none / ready 不需要额外说明', () => {
    expect(describeGeneration(draft())).toBeNull();
    expect(describeGeneration(draft({ generation_state: 'ready' }))).toBeNull();
  });
});

describe('主备目标', () => {
  it('同一家同一模型算重复', () => {
    expect(
      targetsConflict(
        { provider_id: 'p', model_id: 'm' },
        { provider_id: 'p', model_id: 'm' },
      ),
    ).toBe(true);
  });

  it('同一家的不同模型、不同家的同一模型都不算重复', () => {
    expect(
      targetsConflict({ provider_id: 'p', model_id: 'm1' }, { provider_id: 'p', model_id: 'm2' }),
    ).toBe(false);
    expect(
      targetsConflict({ provider_id: 'p1', model_id: 'm' }, { provider_id: 'p2', model_id: 'm' }),
    ).toBe(false);
  });

  it('没有主模型时的原因优先于"主备重复"', () => {
    expect(describeTargetProblem(null, { provider_id: 'p', model_id: 'm' })).toBe('先选主模型');
    expect(
      describeTargetProblem(
        { provider_id: 'p', model_id: 'm' },
        { provider_id: 'p', model_id: 'm' },
      ),
    ).toBe('备用模型不能和主模型相同');
    expect(
      describeTargetProblem({ provider_id: 'p', model_id: 'm' }, null),
    ).toBeNull();
  });
});
