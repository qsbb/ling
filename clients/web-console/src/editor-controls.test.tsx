// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { ChoiceRow, EditorPane, SectionEditor, SwitchRow } from './components/EditorControls';
import { FilePicker } from './components/FilePicker';

afterEach(cleanup);

it('分区首次进入才挂载，同一对象切回来保留草稿，并能从导航找到出错的分区', () => {
  function Example() {
    const [section, select] = useState<'profile' | 'rules'>('profile');
    const [invalid, setInvalid] = useState(false);
    return (
      <SectionEditor label="设置分区" current={section} onSelect={select} sections={[
        { key: 'profile', icon: null, label: '资料', detail: '本群', pending: true },
        { key: 'rules', icon: null, label: '规则', detail: '回复', error: invalid },
      ]}>
        <EditorPane active={section === 'profile'}>
          <textarea aria-label="本群背景" />
        </EditorPane>
        <EditorPane active={section === 'rules'}>
          <input aria-label="回复限制" onChange={() => setInvalid(true)} />
        </EditorPane>
      </SectionEditor>
    );
  }
  render(<Example />);
  const nav = within(screen.getByRole('group', { name: '设置分区' }));
  const profile = nav.getByRole('button', { name: /资料.*有未保存修改/, pressed: true });
  const background = screen.getByRole('textbox', { name: '本群背景' });
  expect(document.getElementById(profile.getAttribute('aria-controls')!)?.contains(background)).toBe(true);
  expect(screen.queryByLabelText('回复限制')).toBeNull();
  fireEvent.change(background, { target: { value: '画友群' } });
  fireEvent.click(nav.getByRole('button', { name: /规则/ }));
  expect(screen.queryByRole('textbox', { name: '本群背景' })).toBeNull();
  fireEvent.change(screen.getByLabelText('回复限制'), { target: { value: '-1' } });
  fireEvent.click(profile);
  expect(nav.getByRole('button', { name: /规则.*请检查输入/, pressed: false })).toBeTruthy();
  expect(screen.getByRole<HTMLTextAreaElement>('textbox', { name: '本群背景' }).value).toBe('画友群');
});

it('同名选项各自独立，说明和错误与正确的选项组关联', () => {
  const update = vi.fn();
  render(<>
    <ChoiceRow label="跟读" hint="仅当前群" options={['禁止', '允许']} value onChange={update} />
    <ChoiceRow label="回复" error="请检查设置" options={['禁止', '允许']} value={false} onChange={update} />
  </>);
  const read = screen.getByRole('radiogroup', { name: '跟读', description: '仅当前群' });
  const reply = screen.getByRole('radiogroup', { name: '回复', description: '请检查设置' });
  expect(reply.getAttribute('aria-invalid')).toBe('true');
  expect(within(read).getByRole('radio', { name: '允许', checked: true })).toBeTruthy();
  expect(within(reply).getByRole('radio', { name: '禁止', checked: true })).toBeTruthy();
  fireEvent.click(within(reply).getByRole('radio', { name: '允许' }));
  expect(update.mock.calls).toEqual([[true]]);
  expect(within(read).getByRole('radio', { name: '允许', checked: true })).toBeTruthy();
});

it('点击整行只发一次操作，等待回执时禁用，状态跟随调用方', () => {
  const update = vi.fn();
  const row = (value: boolean, disabled = false) => (
    <SwitchRow label="自动学习" hint="仅本群可见" value={value} disabled={disabled} onChange={update} />
  );
  const { rerender } = render(row(false));
  const toggle = screen.getByRole<HTMLInputElement>('switch', { name: '自动学习', description: '仅本群可见' });
  fireEvent.click(screen.getByText('仅本群可见'));
  expect(toggle.checked).toBe(false);
  rerender(row(false, true));
  expect(toggle.disabled).toBe(true);
  fireEvent.click(screen.getByText('自动学习'));
  expect(update.mock.calls).toEqual([[true]]);
  rerender(row(true));
  expect(toggle.checked).toBe(true);
});

it('取消选择文件不触发上传，重选同一文件仍可提交', () => {
  const pick = vi.fn();
  render(<FilePicker label="上传样本" accept="audio/*" onPick={pick} />);
  const input = screen.getByLabelText<HTMLInputElement>('上传样本');
  const file = new File(['sample'], 'clip.wav', { type: 'audio/wav' });
  fireEvent.change(input, { target: { files: [] } });
  fireEvent.change(input, { target: { files: [file] } });
  fireEvent.change(input, { target: { files: [file] } });
  expect(pick.mock.calls).toEqual([[file], [file]]);
  expect(input.value).toBe('');
});
