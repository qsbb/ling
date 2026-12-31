import type { CSSProperties } from 'react';
import { useDialogueSection } from './useDialogueSection';
import type { GroupLimit } from '../types';
import { ChoiceRow, SectionEditor } from './EditorControls';
import { describeLimit, GroupLimitInput, validLimit } from './GroupLimitInput';
import { ChatIcon, ChevronIcon, SendIcon, SlidersIcon } from './Icons';
import type { PolicyEditor, PolicyEditorProps } from './PolicyForm';
import './dialogue-rules.css';

const privateKeys = ['private_reply_preference', 'rest_may_skip', 'inbound_merge_enabled', 'reply_when_available'] as const;
const contactKeys = ['proactive_delivery_enabled', 'proactive_daily_limit', 'quiet_start_minute', 'quiet_end_minute'] as const;
const debugKeys = ['direct_inbound_debug'] as const;

export const replyRules: PolicyEditor = {
  keys: [...privateKeys, ...contactKeys, ...debugKeys],
  validate(values) {
    const issues = new Map<string, string>();
    const daily = values.proactive_daily_limit;
    if (daily !== undefined && (typeof daily !== 'number' || !Number.isInteger(daily) || daily < 0 || daily > 20)) {
      issues.set('proactive_daily_limit', '请输入 0 到 20 之间的整数。');
    }
    for (const key of ['quiet_start_minute', 'quiet_end_minute']) {
      if (values[key] === '') issues.set(key, '请填完整的起止时间。');
    }
    return issues;
  },
  Fields: ReplyRules,
};

function ReplyRules(props: PolicyEditorProps) {
  const { values, edit, saving, changed, issues, actions } = props;
  const [current, setCurrent] = useDialogueSection('replies', ['private', 'contact', 'debug']);
  function state(keys: readonly string[]) {
    return { pending: keys.some(key => changed.has(key)), error: keys.some(key => issues.has(key)) };
  }
  const preference = String(values.private_reply_preference ?? '');
  const enabled = Boolean(values.proactive_delivery_enabled);
  const direct = Boolean(values.direct_inbound_debug);
  const daily = values.proactive_daily_limit;
  const merge = Boolean(values.inbound_merge_enabled);
  const whenAvailable = Boolean(values.reply_when_available);
  return (
    <SectionEditor label="规则分区" current={current} onSelect={setCurrent} sections={[
      { key: 'private', icon: <ChatIcon />, label: '私聊回复',
        detail: preference ? '已填写私聊偏好' : '沿用人设', ...state(privateKeys) },
      { key: 'contact', icon: <SendIcon />, label: '主动联系',
        detail: !enabled ? '仅留草稿' : daily === 0 ? '每日上限为 0 次' : '每天最多 ' + daily + ' 次',
        ...state(contactKeys) },
      { key: 'debug', icon: <SlidersIcon />, label: '调试模式',
        detail: direct ? '直入处理已开启' : '已关闭', ...state(debugKeys) },
    ]}>
      {current === 'private' && (
        <section className="editor-panel" aria-label="私聊回复">
          <h2>私聊回复</h2>
          <div className="rule-preference">
            <div className="rule-heading">
              <label htmlFor="private_reply_preference">私聊偏好</label>
              <small>{preference.length} / 500</small>
            </div>
            <textarea id="private_reply_preference" rows={3} maxLength={500} value={preference} disabled={saving}
              placeholder="留空沿用人设" aria-invalid={issues.has('private_reply_preference')}
              onChange={event => edit('private_reply_preference', event.target.value)} />
            {issues.has('private_reply_preference') && <small role="alert">{issues.get('private_reply_preference')}</small>}
          </div>
          <ChoiceRow label="休息时" hint="可等休息结束后再看消息。" options={['照常判断', '稍后处理']}
            value={Boolean(values.rest_may_skip)} onChange={next => edit('rest_may_skip', Number(next))}
            disabled={saving} error={issues.get('rest_may_skip')} />
          <ChoiceRow label="QQ 连发消息" hint="短时间内连发的消息可以放在一起看。" options={['逐条处理', '合并处理']}
            value={merge} onChange={next => edit('inbound_merge_enabled', Number(next))}
            disabled={saving} error={issues.get('inbound_merge_enabled')} />
          <ChoiceRow label="忙碌时的 QQ 私聊" options={['照常判断', '有空才回']}
            hint={merge ? '她会看当下是否方便用手机或电脑，再决定要不要打开。紧急消息优先。' : whenAvailable
              ? <span className="rule-warning">连发合并已关，有空才回暂不生效。</span>
              : '开启连发合并后，有空才回才会生效。'}
            value={whenAvailable} onChange={next => edit('reply_when_available', Number(next))}
            disabled={saving} error={issues.get('reply_when_available')} />
        </section>
      )}
      {current === 'contact' && (
        <section className="editor-panel" aria-label="主动联系与免打扰">
          <h2>主动联系与免打扰</h2>
          <ChoiceRow label="主动联系我" options={['仅留草稿', '允许发送']}
            hint={!enabled ? '只保留草稿，不会主动发送。' : daily === 0
              ? <span className="rule-warning">上限为 0 次，仍不会主动联系。</span>
              : '发送仍受每日上限和免打扰时段限制。'}
            value={enabled} onChange={next => edit('proactive_delivery_enabled', Number(next))}
            disabled={saving} error={issues.get('proactive_delivery_enabled')} />
          <DailyLimit {...props} />
          <QuietHours {...props} />
        </section>
      )}
      {current === 'debug' && (
        <section className="editor-panel" aria-label="调试模式">
          <h2>调试模式</h2>
          <ChoiceRow label="直入处理" options={['关闭', '开启']}
            hint={<span className={direct ? 'rule-warning' : undefined}>跳过忙碌、睡眠和连发等待。私聊直接回复，群聊立即判断是否开口，仍遵守群聊设置。</span>}
            value={direct} onChange={next => edit('direct_inbound_debug', Number(next))}
            disabled={saving} error={issues.get('direct_inbound_debug')} />
        </section>
      )}
      {actions}
    </SectionEditor>
  );
}

function DailyLimit({ values, edit, saving, issues }: PolicyEditorProps) {
  const key = 'proactive_daily_limit';
  const value = values[key] ?? '';
  const error = issues.get(key);
  const position = typeof value === 'number' ? Math.min(20, Math.max(0, Math.round(value))) : 0;
  return (
    <div className="rule-daily">
      <div className="rule-heading">
        <label htmlFor={key}>每日上限</label>
        <div className="rule-daily__controls">
          <input type="range" aria-label="调整每日上限" aria-valuetext={position + ' 次'}
            min={0} max={20} step={1} disabled={saving} value={position}
            style={{ '--progress': position * 5 + '%' } as CSSProperties}
            onChange={e => edit(key, Number(e.target.value))} />
          <div className="rule-daily__value">
            <input id={key} type="number" required inputMode="numeric" min={0} max={20} step={1}
              value={String(value)} disabled={saving} aria-invalid={!!error} aria-describedby={error ? 'daily-error' : undefined}
              onChange={e => edit(key, e.target.value === '' ? '' : Number(e.target.value))} />
            <span>次</span>
          </div>
        </div>
      </div>
      {error && <small role="alert" id="daily-error">{error}</small>}
    </div>
  );
}

function clockTime(value: unknown) {
  if (typeof value !== 'number') return '';
  return [Math.floor(value / 60), value % 60].map(part => String(part).padStart(2, '0')).join(':');
}

function QuietHours({ values, edit, saving, issues }: PolicyEditorProps) {
  const start = Number(values.quiet_start_minute ?? 0);
  const end = Number(values.quiet_end_minute ?? 0);
  const error = issues.get('quiet_start_minute') ?? issues.get('quiet_end_minute');
  const length = (end - start + 1440) % 1440;
  const intervals: [number, number][] = start < end ? [[start, end]] : start > end ? [[0, end], [start, 1440]] : [];
  const duration = [length >= 60 && Math.floor(length / 60) + ' 小时', length % 60 > 0 && length % 60 + ' 分钟']
    .filter(Boolean).join(' ');
  function timeInput(key: 'quiet_start_minute' | 'quiet_end_minute') {
    const first = key === 'quiet_start_minute';
    return (
      <label>
        <span>{first ? '开始' : !error && end < start ? '次日结束' : '结束'}</span>
        <input id={key} type="time" required disabled={saving} aria-label={first ? '免打扰开始' : '免打扰结束'}
          aria-invalid={issues.has(key)} aria-describedby="quiet-description" value={clockTime(values[key] ?? 0)}
          onChange={event => {
            const time = event.target.value;
            edit(key, time ? Number(time.slice(0, 2)) * 60 + Number(time.slice(3, 5)) : '');
          }} />
      </label>
    );
  }
  return (
    <div className="rule-quiet" role="group" aria-label="免打扰时段">
      <div className="rule-heading">
        <span>免打扰时段</span>
        <small aria-live="polite">{error ? '' : duration || '未开启'}</small>
      </div>
      <div className="rule-quiet__inputs">
        {timeInput('quiet_start_minute')}<ChevronIcon />{timeInput('quiet_end_minute')}
      </div>
      {!error && <div className="rule-quiet__day" aria-hidden="true">
        <div className="rule-quiet__track">
          {intervals.map(([a, b]) => <i key={a} style={{ left: a / 14.4 + '%', width: (b - a) / 14.4 + '%' }} />)}
        </div>
        <div className="rule-quiet__ticks">{['00', '06', '12', '18', '24'].map(hour => <span key={hour}>{hour}</span>)}</div>
      </div>}
      <small id="quiet-description" role={error ? 'alert' : undefined}>
        {error || (length ? '按个人时区计算。期间暂停主动联系，也会影响普通群消息的处理。' : '起止相同，未开启免打扰。')}
      </small>
    </div>
  );
}

function GroupDefaults({ values, edit, saving, issues, actions }: PolicyEditorProps) {
  const limit = (values.group_turn_budget ?? 'unlimited') as GroupLimit;
  const deferred = Boolean(values.group_attention_deferred ?? true);
  return (
    <>
      <section className="editor-panel" aria-label="群聊默认设置">
        <h2>群聊默认设置</h2>
        <ChoiceRow label="群聊回复" hint="禁止后不会在群里自动发消息、贴表情或回戳。"
          options={['禁止发送', '允许发送']} value={Boolean(values.group_reply_delivery_enabled)}
          onChange={next => edit('group_reply_delivery_enabled', Number(next))} disabled={saving}
          error={issues.get('group_reply_delivery_enabled')} />
        <details className="policy-more">
          <summary>
            <span>普通消息处理</span>
            <span>{deferred ? '稍后一起看' : '即时判断'} · {validLimit(limit) ? describeLimit(limit) : '上限未填完整'}</span>
          </summary>
          <ChoiceRow label="普通消息" hint="选“稍后一起看”时，优先考虑有人 @ 她的群。她可以略过，也可以顺手看看其他群。" options={['即时判断', '稍后一起看']}
            value={deferred} onChange={next => edit('group_attention_deferred', next)} disabled={saving}
            error={issues.get('group_attention_deferred')} />
          <div className="policy-limit">
            <label htmlFor="group_turn_budget" className="memory-form__label">普通接话上限</label>
            <GroupLimitInput id="group_turn_budget" value={limit} disabled={saving}
              onChange={next => { if (next !== 'inherit') edit('group_turn_budget', next); }} />
            <small>每群单独计数，一轮可发多条。被点名时可超出上限，回复仍计入之后的轮数。</small>
            {issues.has('group_turn_budget') && validLimit(limit) && <small role="alert">{issues.get('group_turn_budget')}</small>}
          </div>
        </details>
      </section>
      {actions}
    </>
  );
}

export const groupDefaults: PolicyEditor = {
  keys: ['group_reply_delivery_enabled', 'group_attention_deferred', 'group_turn_budget'],
  validate(values) {
    return validLimit((values.group_turn_budget ?? 'unlimited') as GroupLimit)
      ? new Map() : new Map([['group_turn_budget', '请检查普通接话上限。']]);
  },
  Fields: GroupDefaults,
};
