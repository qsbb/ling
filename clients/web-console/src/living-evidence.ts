import type { UnsentDraftRecord } from './types';

export function draftStatus(draft: UnsentDraftRecord): string {
  // Older servers set mentioned when selecting a prompt, before a reply existed.
  if (draft.selected_for_prompt && draft.mentioned) return '回复包含草稿原文';
  return (draft.selected_for_prompt ?? draft.mentioned) ? '已选入提示' : '未选入提示';
}
