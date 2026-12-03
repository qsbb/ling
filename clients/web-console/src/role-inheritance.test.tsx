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
