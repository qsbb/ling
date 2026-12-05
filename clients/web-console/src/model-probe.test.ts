/**
 * 单模型探测的两条判定。
 *
 * 为什么值得单独测：`ProvidersPanel` 里有**两个**探测入口（供应商目录探测 /
 * 单模型探测），它们的门槛不同。历史上它们共用一个 `canProbe`，于是
 * 嵌入/重排供应商的单模型探测被"目录探测不支持"这个理由一起关掉了——
 * 而那正是最需要单模型探测的一类供应商。
 */
import { describe, expect, it } from 'vitest';
import { describeModelProbe, modelProbeBlocker, modelProbeLabel } from './components/model-settings/ProvidersPanel';
import type { ProbeResult } from './types';

function result(overrides: Partial<ProbeResult> = {}): ProbeResult {
  return {
    provider_id: 'p',
    ok: true,
    detail: '模型已成功响应',
    latency_ms: 320,
    models: [],
    ...overrides,
  };
}

describe('modelProbeBlocker', () => {
  it('已发布、没改动、没在探测 → 可以点', () => {
    expect(modelProbeBlocker({ published: true, dirty: false, probing: false })).toBeNull();
  });

  it('未保存的模型优先报「先保存」（它连后端清单都不在）', () => {
    expect(modelProbeBlocker({ published: false, dirty: true, probing: true })).toBe('published');
  });

  it('有未保存修改时不能测：测的是旧配置，结论会误导', () => {
    expect(modelProbeBlocker({ published: true, dirty: true, probing: false })).toBe('dirty');
  });

  it('同一模型探测中不能并发', () => {
    expect(modelProbeBlocker({ published: true, dirty: false, probing: true })).toBe('probing');
  });
});

describe('modelProbeLabel', () => {
  it('每种门槛各一句话，探测中优先', () => {
    expect(modelProbeLabel(false, 'published')).toBe('先保存');
    expect(modelProbeLabel(false, 'dirty')).toBe('先保存修改');
    // 两个来源都算"正在探测"：本地 busy 标记，或 blocker 判定为 probing。
    // 只看 busy 的实现会在刷新后丢掉服务端仍在探测的状态。
    expect(modelProbeLabel(false, 'probing')).toBe('测试中…');
    expect(modelProbeLabel(true, 'probing')).toBe('测试中…');
    expect(modelProbeLabel(false, null)).toBe('测试');
  });
});

describe('describeModelProbe', () => {
  it('HTTP 200 但 ok:false 仍然算失败，并且要说出原因', () => {
    const described = describeModelProbe(
      result({ ok: false, detail: '请配置与该语音供应商匹配的角色音色', latency_ms: 120 }),
    );
    expect(described.status).toBe('unavailable');
    expect(described.text).toContain('不可用');
    expect(described.text).toContain('角色音色');
  });

  it('成功时给耗时；0 毫秒是占位值，不显示', () => {
    expect(describeModelProbe(result()).text).toBe('可用 · 320 毫秒');
    expect(describeModelProbe(result({ latency_ms: 0 })).text).toBe('可用');
  });

  it('失败时也不显示 0 毫秒（那是没量到，不是量得很快）', () => {
    expect(describeModelProbe(result({ ok: false, detail: '供应商不存在', latency_ms: 0 })).text)
      .toBe('不可用 · 供应商不存在');
  });
});
