// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RoleInheritancePanel } from './components/RoleInheritancePanel';
import { inheritanceApi, type ArchiveBatch } from './roleInheritanceApi';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const model = {
  model_ref: 'model-rev', model_id: 'draft-model', provider_id: 'example-provider',
  destination: 'example.invalid', transfer_requires_confirmation: true,
};

describe('role inheritance', () => {
  it('opens the file picker, shows the selected text and removes stale filenames after edits', async () => {
    vi.spyOn(inheritanceApi, 'list').mockResolvedValue({ items: [] });
    const analyze = vi.spyOn(inheritanceApi, 'analyze');
    const { container } = render(<RoleInheritancePanel bases={[{ id: 'base', label: '基础' }]}
      defaultBase="base" onCommitted={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: '角色蒸馏与继承' }));
    await waitFor(() => expect(screen.queryByText('正在处理，请稍候…')).toBeNull());
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    const open = vi.spyOn(input, 'click');
    fireEvent.click(screen.getByRole('button', { name: '选择文件', description: /先脱敏/ }));
    expect(open).toHaveBeenCalledOnce();
    const file = (name: string, text: string) => {
      const bytes = new TextEncoder().encode(text);
      return { name, size: bytes.length, arrayBuffer: async () => bytes.buffer };
    };
    expect(input.multiple).toBe(true);
    fireEvent.change(input, { target: { files: [file('甲.txt', '第一行'), file('乙.md', '第二行')] } });
    await screen.findByText(/甲.txt、乙.md/);
    const source = screen.getByLabelText('资料内容') as HTMLTextAreaElement;
    expect(source.value).toBe('第一行\n第二行');
    fireEvent.change(source, { target: { value: '修改原文' } });
    expect(screen.queryByText(/甲.txt/)).toBeNull();
    fireEvent.change(screen.getByLabelText('素材类型'), { target: { value: 'novel' } });
    expect(input.multiple).toBe(false);
    fireEvent.change(input, { target: { files: [file('小说.txt', '章节')] } });
    await screen.findByText(/小说.txt/);
    expect(source.value).toBe('章节');
    const invalid = { name: '旧资料.txt', size: 1, arrayBuffer: async () => new Uint8Array([0xff]).buffer };
    fireEvent.change(input, { target: { files: [invalid] } });
    expect((await screen.findByRole('alert')).textContent).toContain('旧资料.txt」无法按 UTF-8 解码');
    expect(source.value).toBe('章节');
    expect(screen.getByText(/已读取 小说.txt/)).toBeDefined();
    expect(analyze).not.toHaveBeenCalled();
  });

  it('keeps transfer consent, preview revision, import and trial separate', async () => {
    const original: ArchiveBatch = {
      id: 'batch', state: 'review_ready', display_name: '档案人物', focus: '甲',
      source_kind: 'novel', base_persona_id: 'base', persona_id: null,
      revision: 1, review_ref: 'review-one', expires_at: null, draft: {
        people: [{
          id: 'p1', label: '甲', role: 'focus',
          evidence: [{ line: 1, span_id: 's1', quote: '甲在等' }],
        }],
        claims: [{
          id: 'c1', kind: 'style', text: '原先的提议', people: ['p1'],
          awareness: 'witnessed', strength: 'inferred', review: 'model_proposed',
          accepted: false, evidence: [{ line: 1, span_id: 's1', quote: '甲在等' }],
        }],
      },
    };
    const updated: ArchiveBatch = {
      ...original, revision: 2, review_ref: 'review-two', draft: {
        people: original.draft!.people,
        claims: [{ ...original.draft!.claims[0]!, accepted: true, text: '编辑后的提议' }],
      },
    };
    vi.spyOn(inheritanceApi, 'model').mockResolvedValue(model);
    vi.spyOn(inheritanceApi, 'list').mockResolvedValue({ items: [] });
    const analyze = vi.spyOn(inheritanceApi, 'analyze').mockResolvedValue(original);
    vi.spyOn(inheritanceApi, 'review').mockResolvedValue(updated);
    const commit = vi.spyOn(inheritanceApi, 'commit').mockResolvedValue({
      ...updated, state: 'committed', review_ref: null, persona_id: 'new-persona',
    });
    const trial = vi.spyOn(inheritanceApi, 'trial').mockResolvedValue({ reply: '我再等一小会儿' });
    const onCommitted = vi.fn();
    render(<RoleInheritancePanel bases={[{ id: 'base', label: '既有人格' }]}
      defaultBase="base" onCommitted={onCommitted} />);
    fireEvent.click(screen.getByRole('button', { name: '角色蒸馏与继承' }));
    await waitFor(() => expect(screen.queryByText('正在处理，请稍候…')).toBeNull());
    fireEvent.change(screen.getByLabelText('素材类型'), { target: { value: 'novel' } });
    fireEvent.change(screen.getByLabelText('要继承哪位角色（可写别名或章节）'), { target: { value: '甲' } });
    fireEvent.change(screen.getByLabelText('新人格名称'), { target: { value: '档案人物' } });
    fireEvent.change(screen.getByLabelText('资料内容'), { target: { value: '甲在等' } });
    fireEvent.click(screen.getByRole('button', { name: '核对用于分析的模型' }));
    const preview = await screen.findByRole('button', { name: '分析并生成预览' }) as HTMLButtonElement;
    expect(preview.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText(/同意将本次已脱敏资料/));
    fireEvent.click(preview);
    await screen.findByText('当前分析对象：甲。要换角色，先用同一份原文重新分析。');
    expect(analyze.mock.calls[0]?.[0]).toMatchObject({ source_kind: 'novel', allow_model_transfer: true });
    expect(commit).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('checkbox', { name: /说话风格/ }));
    fireEvent.change(screen.getByRole('textbox', { name: '说话风格' }), { target: { value: '编辑后的提议' } });
    const confirm = screen.getByRole('button', { name: '确认导入为未激活人格' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '保存审核改动' }));
    await screen.findByText('已保存这版审核，还没有导入。');
    fireEvent.click(confirm);
    await screen.findByText(/已创建未激活的人格/);
    expect(commit).toHaveBeenCalledWith('batch', { revision: 2, review_ref: 'review-two' });
    expect(onCommitted).toHaveBeenCalledOnce();
    expect(trial).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('给一个原作之外的新场景'), { target: { value: '还等吗？' } });
    fireEvent.click(screen.getByRole('button', { name: '核对用于试聊的模型' }));
    const send = await screen.findByRole('button', { name: '试聊一次' }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText(/同意发送当前问题/));
    fireEvent.click(send);
    await screen.findByText('我再等一小会儿');
  });
});

it('accepts untyped material, makes partial review explicit, and offers read-only shelf search', async () => {
  const preview: ArchiveBatch = {
    id: 'mixed-1', state: 'review_ready', display_name: '混合资料册', focus: '从资料判断',
    source_kind: 'mixed', base_persona_id: 'base', persona_id: null,
    revision: 1, review_ref: 'r1', expires_at: null, draft: {
      people: [], parts: [
        { first: 's1_0', last: 's1_0', status: 'ok' },
        { first: 's2_0', last: 's2_400', status: 'invalid' },
      ], claims: [{
        id: 'x', kind: 'plot', text: '想象周末带星绘出门，但没有约定', people: [],
        awareness: 'narrator_only', strength: 'inferred', review: 'model_proposed',
        accepted: false, evidence: [{ span_id: 's1_0', quote: '如果周末', line: 1 }],
      }],
    },
  };
  const revised = { ...preview, revision: 2, review_ref: 'r2', draft: { ...preview.draft!,
    claims: [{ ...preview.draft!.claims[0]!, accepted: true }] } };
  vi.spyOn(inheritanceApi, 'list').mockResolvedValue({ items: [] });
  vi.spyOn(inheritanceApi, 'model').mockResolvedValue({ ...model, transfer_requires_confirmation: false });
  const analyze = vi.spyOn(inheritanceApi, 'analyze').mockResolvedValue(preview);
  vi.spyOn(inheritanceApi, 'review').mockResolvedValue(revised);
  const commit = vi.spyOn(inheritanceApi, 'commit').mockResolvedValue({ ...revised, state: 'committed' });
  const lookup = vi.spyOn(inheritanceApi, 'lookup').mockResolvedValue({
    worldline: 'mixed-1', items: [{ id: 'x', text: '周末只是设想', hypothetical: true,
      sources: ['s1_0'], people: [], keys: [] }],
  });
  render(<RoleInheritancePanel bases={[{ id: 'base', label: '基础' }]} defaultBase="base" onCommitted={() => {}} />);
  fireEvent.click(screen.getByRole('button', { name: '角色蒸馏与继承' }));
  await waitFor(() => expect(screen.queryByText('正在处理，请稍候…')).toBeNull());
  fireEvent.change(screen.getByLabelText('资料内容'), { target: { value: '如果周末带星绘出门' } });
  fireEvent.click(screen.getByRole('button', { name: '核对用于分析的模型' }));
  fireEvent.click(await screen.findByRole('button', { name: '分析并生成预览' }));
  await screen.findByText('处理范围：1/2 段完成');
  expect(analyze.mock.calls[0]?.[0]).toMatchObject({ source_kind: 'mixed', focus: '从资料判断' });
  fireEvent.click(screen.getByRole('button', { name: '模拟剧情：选择／取消' }));
  fireEvent.click(screen.getByRole('button', { name: '保存审核改动' }));
  await screen.findByText('已保存这版审核，还没有导入。');
  const ok = screen.getByRole('button', { name: '确认导入所选分类（不激活）' }) as HTMLButtonElement;
  expect(ok.disabled).toBe(true);
  fireEvent.click(screen.getByLabelText(/仅导入成功分段/));
  fireEvent.click(ok);
  await screen.findByText('已私下保存选中的资料，未创建或启用人格。');
  expect(commit).toHaveBeenCalledWith('mixed-1', { revision: 2, review_ref: 'r2', accept_partial: true });
  fireEvent.change(screen.getByLabelText('资料分类'), { target: { value: 'plot' } });
  fireEvent.change(screen.getByLabelText(/作者检索/), { target: { value: '周末' } });
  fireEvent.click(screen.getByRole('button', { name: '查本世界线资料' }));
  expect(await screen.findByText(/假设 · 周末只是设想/)).toBeDefined();
  expect(lookup).toHaveBeenCalledWith('mixed-1', 'plot', '周末');
});
