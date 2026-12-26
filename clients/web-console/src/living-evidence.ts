import { formatDateTime } from './format';
import type { LivingValueSource, SelfCanonRecord, UnsentDraftRecord } from './types';

export function pastWords(entry: SelfCanonRecord) {
  const verified = entry.basis === 'said' && !!entry.quote;
  const time = formatDateTime(entry.created_at);
  const revision = entry.persona_revision != null ? '人设版本 ' + entry.persona_revision : '';
  return {
    text: verified ? entry.quote : entry.statement,
    source: [time, verified ? '已核对原话' : '未核对原话', verified && revision].filter(Boolean).join(' · '),
  };
}

export function draftStatus(draft: UnsentDraftRecord): string {
  // Older servers set mentioned when selecting a prompt, before a reply existed.
  if (draft.selected_for_prompt && draft.mentioned) return '回复包含草稿原文';
  return (draft.selected_for_prompt ?? draft.mentioned) ? '已选入提示' : '未选入提示';
}

const sourceNames: Record<LivingValueSource, string> = {
  unknown: '来源不明',
  default: '默认值',
  estimated: '程序估算',
  owner: '所有者设置',
  self_assessment: '角色自评',
};

export function sourceLabel(source?: LivingValueSource): string {
  return sourceNames[source ?? 'unknown'] ?? sourceNames.unknown;
}
