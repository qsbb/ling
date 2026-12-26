// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ChatInspectorDrawer } from './components/chat/ChatInspectorDrawer';
import { LivingSoulOpsPanel } from './components/LivingSoulOpsPanel';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function install(drafts: unknown[], state: unknown = null) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const records: Record<string, unknown> = {
      '/v1/living/state': state,
      '/v1/living/open-loops': { loops: [] },
      '/v1/living/strata': { stance: 'new', shared_symbols: [], milestones: [] },
      '/v1/living/unsent-drafts': { drafts },
      '/v1/living/self-canon': { entries: [] },
      '/v1/living/self-canon?window_id=window': { scope: 'private', entries: [], drafts, state },
    };
    return Response.json(records[String(input)]);
  }));
}

it.each([
  [{ mentioned: true }, '已选入提示'],
  [{ mentioned: false, selected_for_prompt: false }, '未选入提示'],
  [{ mentioned: false, selected_for_prompt: true }, '已选入提示'],
  [{ mentioned: true, selected_for_prompt: true }, '回复包含草稿原文'],
])('按草稿证据显示状态 %j', async (evidence, label) => {
  install([{ ...evidence, draft_id: 'sample', text: '周末一起看展吗？', reason_unsent: '暂存' }]);
  render(<LivingSoulOpsPanel />);
  const item = (await screen.findByText('周末一起看展吗？')).closest('li');
  expect(item?.textContent).toContain(label);
  expect(item?.textContent).not.toContain('已自然提起');
});

it.each([
  [{ mood_source: 'estimated', battery_source: 'estimated' }, '心情（程序估算）', '社交电量（程序估算）'],
  [{ mood_source: 'self_assessment', battery_source: 'estimated' }, '心情（角色自评）', '社交电量（程序估算）'],
  [{ mood_source: 'owner', battery_source: 'default' }, '心情（所有者设置）', '社交电量（默认值）'],
  [{}, '心情（来源不明）', '社交电量（来源不明）'],
])('相同数值按各自的来源展示 %j', async (source, mood, battery) => {
  install([], {
    ...source, valence: 0.2, arousal: 0.3, updated_at: '', actor_id: 'actor',
    mood_label: '平静', social_battery: 0.2, current_obsessions: [], soft_catchphrases: [],
  });
  render(<LivingSoulOpsPanel />);
  const label = await screen.findByText('平静');
  expect(label.parentElement?.textContent).toContain(mood);
  expect(screen.getByText('20%').parentElement?.textContent).toContain(battery);
});

it('聊天视角保留草稿和状态的来源，不将缺失的心情补作平静', async () => {
  install([{ draft_id: 'one', text: '说说看展的事', mentioned: true }], {
    mood_label: '', social_battery: 0.2, battery_source: 'estimated',
    current_obsessions: [], soft_catchphrases: [],
  });
  render(<ChatInspectorDrawer
    tab="pov" onClose={vi.fn()} session={{
      schema_version: 'v1', actor_id: 'ling', session_id: 's', window_id: 'window', subject_id: 'member',
      message_count: 0, title: '对话', created_at: '', updated_at: '', archived: false,
    }} heading={null} variant="web"
    user={{ id: 'user', username: 'sample', role: 'owner', subject_id: 'member', display_name: '甲' }}
    messages={[]} latestActorMessage={null} hasMoreHistory={false} loadingOlder={false}
    onLoadOlder={vi.fn()} onJumpToMessage={vi.fn()} canEditPolicy={false} onebotDeferred={false}
    allowWorldbook={false} onGroupReplyLimitSaved={vi.fn()} promptEnabled promptMessageId={null}
    onOpenPromptForMessage={vi.fn()} density="comfortable" onDensityChange={vi.fn()}
  />);
  expect(await screen.findByText('已选入提示')).toBeTruthy();
  expect(screen.getByText('社交电量（程序估算） 20%')).toBeTruthy();
  expect(screen.getByText('心情（来源不明） —')).toBeTruthy();
  expect(screen.queryByText(/平静/)).toBeNull();
});
