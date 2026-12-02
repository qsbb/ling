/**
 * 日志页的「轻互动」微标签：零正文回合（只贴表情 / 戳一戳 / 发表情包）不能显示成空白。
 *
 * 日志形状取自后端真实事件：
 * - `turn_light_interactions`（`kernel/turn.py`）：只有 `action_count`，没有明细；
 * - `turn_completed`（`kernel/bridge.py`）：「轮次完成」，没有动作字段；
 * - `sticker_skipped` / `sticker_not_delivered`：`emotion` + `turn_id`；
 * - 行为日志（`audit.behavior_event`）把业务属性再包一层 `attributes`；
 * - `actions` 与 `contracts/v1.py` 的 `EmojiLikeAction` / `PokeAction` 同形（无判别字段）。
 */
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  LogsList,
  emojiGlyph,
  formatLightInteractions,
  lightInteractionTags,
  lightInteractionsByTurn,
  rowLightInteractions,
} from './components/LogsPage';
import type { LogEntry } from './types';

function entry(patch: Partial<LogEntry>): LogEntry {
  return {
    timestamp: '2026-12-02T08:00:00.000+00:00',
    level: 'info',
    logger: 'ling.kernel.turn',
    message: '',
    kind: 'behavior',
    ...patch,
  };
}

const EMOJI = { message_ref: '100200300:42', emoji_id: '76', emoji_label: '' };
const POKE = { target_user_ref: '100200301', group_id: '100200400' };

describe('lightInteractionTags：按真实字段识别', () => {
  it('actions 里的贴表情（数字 ID 反查成 emoji）与戳一戳', () => {
    const tags = lightInteractionTags(entry({ attributes: { actions: [EMOJI, POKE] } }));
    expect(tags).toEqual([
      { kind: 'emoji_like', text: '贴表情 👍' },
      { kind: 'poke', text: '戳一戳' },
    ]);
  });

  it('行为日志嵌套的 attributes.attributes 也要看', () => {
    const tags = lightInteractionTags(entry({ attributes: { log_kind: 'behavior', attributes: { actions: [POKE] } } }));
    expect(tags).toEqual([{ kind: 'poke', text: '戳一戳' }]);
  });

  it('表情包：expression.sticker 与 sticker_skipped 事件（带状态）', () => {
    expect(lightInteractionTags(entry({ attributes: { expression: { sticker: 'happy' } } }))).toEqual([
      { kind: 'sticker', text: '表情包「开心」' },
    ]);
    expect(
      lightInteractionTags(entry({ event_name: 'sticker_skipped', attributes: { emotion: 'shy', turn_id: 't1' } })),
    ).toEqual([{ kind: 'sticker', text: '表情包「害羞」未发送' }]);
    // 不是表情包事件的 `emotion`（比如情绪状态日志）不能被当成发了表情包。
    expect(lightInteractionTags(entry({ event_name: 'mood_updated', attributes: { emotion: 'happy' } }))).toEqual([]);
  });

  it('turn_light_interactions 只有计数：退回「N 项」，不编具体动作', () => {
    const counted = entry({ event_name: 'turn_light_interactions', attributes: { turn_id: 't1', action_count: 2 } });
    expect(lightInteractionTags(counted)).toEqual([{ kind: 'generic', text: '2 项' }]);
    const zero = entry({ event_name: 'turn_light_interactions', attributes: { turn_id: 't1', action_count: 0 } });
    expect(lightInteractionTags(zero)).toEqual([]);
  });

  it('普通日志没有轻互动', () => {
    expect(lightInteractionTags(entry({ message: '轮次完成', attributes: { parts_total: 1 } }))).toEqual([]);
  });

  it('emojiGlyph：label 优先，已知数字 ID 反查，未知 ID 原样带 #', () => {
    expect(emojiGlyph('76', '')).toBe('👍');
    expect(emojiGlyph('👏', '👏')).toBe('👏');
    expect(emojiGlyph('😮', '')).toBe('😮');
    expect(emojiGlyph('424', '')).toBe('#424');
    expect(emojiGlyph(undefined, undefined)).toBe('');
  });
});

describe('按回合借用：汇总行没有明细时用同回合的证据', () => {
  const items: LogEntry[] = [
    entry({ event_name: 'turn_light_interactions', message: '轮次已解析轻互动', turn_id: 't1', attributes: { turn_id: 't1', action_count: 1 } }),
    entry({ event_name: 'turn_delivered', message: '投递回执', turn_id: 't1', attributes: { actions: [EMOJI] } }),
    entry({ event_name: 'turn_completed', message: '轮次完成', turn_id: 't1', attributes: { parts_total: 1, parts_sent: 1 } }),
    entry({ event_name: 'turn_completed', message: '轮次完成', turn_id: 't2', attributes: { parts_total: 2, parts_sent: 2 } }),
    entry({ event_name: 'reply_decision_made', message: '决定回复', turn_id: 't1' }),
  ];

  it('同回合有具体动作时，「N 项」被具体动作取代', () => {
    expect(lightInteractionsByTurn(items).get('t1')).toEqual([{ kind: 'emoji_like', text: '贴表情 👍' }]);
    expect(lightInteractionsByTurn(items).has('t2')).toBe(false);
  });

  it('「轮次完成」借到标签；别的回合与非汇总行不借', () => {
    const byTurn = lightInteractionsByTurn(items);
    expect(rowLightInteractions(items[2]!, byTurn)).toEqual([{ kind: 'emoji_like', text: '贴表情 👍' }]);
    expect(rowLightInteractions(items[3]!, byTurn)).toEqual([]);
    expect(rowLightInteractions(items[4]!, byTurn)).toEqual([]);
    // 只有计数的那一行也换成具体动作。
    expect(rowLightInteractions(items[0]!, byTurn)).toEqual([{ kind: 'emoji_like', text: '贴表情 👍' }]);
  });

  it('formatLightInteractions 拼成「轻互动 · …」', () => {
    expect(formatLightInteractions([{ kind: 'emoji_like', text: '贴表情 👍' }, { kind: 'poke', text: '戳一戳' }]))
      .toBe('轻互动 · 贴表情 👍 · 戳一戳');
  });
});

describe('LogsList：零正文不显示成空白', () => {
  function renderList(items: LogEntry[]): string {
    return renderToStaticMarkup(h(LogsList, { items, level: 'all', showLogger: true }));
  }

  it('零正文 + 轻互动：消息位只显示微标签', () => {
    const markup = renderList([entry({ message: '', turn_id: 't9', attributes: { chars: 0, actions: [EMOJI] } })]);
    expect(markup).toContain('data-testid="logs-light-tag"');
    expect(markup).toMatch(/logs__light logs__light--solo[^>]*>轻互动 · 贴表情 👍</);
    expect(markup).not.toContain('（无正文）');
  });

  it('有正文的汇总行：正文照旧，后面挂同回合借来的微标签', () => {
    const markup = renderList([
      entry({ event_name: 'sticker_not_delivered', message: '表情包没有确认送达', turn_id: 't3', attributes: { emotion: 'cheer', turn_id: 't3' } }),
      entry({ event_name: 'inbound_received', message: 'QQ 群里有人发来文字消息 · 已回复', turn_id: 't3', attributes: { log_kind: 'behavior', attributes: { delivered: true } } }),
    ]);
    expect(markup).toContain('QQ 群里有人发来文字消息 · 已回复');
    expect(markup.match(/data-testid="logs-light-tag"/g)).toHaveLength(2);
    expect(markup).toContain('轻互动 · 表情包「加油 / 鼓励」未送达');
    expect(markup).not.toContain('logs__light--solo');
  });

  it('零正文且没有任何轻互动：写「无正文」，不留空白', () => {
    const markup = renderList([entry({ message: '   ' })]);
    expect(markup).toContain('（无正文）');
    expect(markup).not.toContain('data-testid="logs-light-tag"');
  });

  it('普通日志不挂标签', () => {
    const markup = renderList([entry({ message: '轮次完成', turn_id: 't4', event_name: 'turn_completed' })]);
    expect(markup).not.toContain('logs-light-tag');
    expect(markup).not.toContain('（无正文）');
  });
});
