import { useRef, useState } from 'react';
import { newRequestId } from '../desktop-polling';
import { actionNames, checks, type ChangeRun, type UseRun } from '../computerUse';

export function ComputerTaskChange({ run, busy, dismiss, submit }: {
  run: UseRun;
  busy: boolean;
  dismiss?: () => void;
  submit: (data: ChangeRun) => Promise<boolean>;
}) {
  const question = dismiss ? null : run.decision;
  const [text, setText] = useState(question ? '' : run.goal);
  const [value, setValue] = useState('');
  const pending = useRef<ChangeRun | null>(null);

  const save = async () => {
    if (busy || !run.goal_rev || !text.trim()) return;
    const data: ChangeRun = {
      command_id: pending.current?.command_id ?? newRequestId(),
      expected_revision: run.revision,
      expected_goal_rev: run.goal_rev,
      ...(question ? { decision_id: question.id, answer: text.trim() }
        : { goal: text.trim(), value: value || undefined }),
    };
    if (pending.current && JSON.stringify(data) !== JSON.stringify(pending.current)) {
      data.command_id = newRequestId();
    }
    pending.current = data;
    if (await submit(data)) dismiss?.();
  };
  return <form className="cu-disclosure" onSubmit={e => { e.preventDefault(); void save(); }}>
    <label className="desktop-field">
      <strong>{question ? question.detail : '修改任务目标'}</strong>
      <textarea className="desktop-field__input" aria-label={question ? '补充回答' : '新目标'}
        placeholder={question ? '补充你希望 Ling 知道的信息' : undefined} rows={2} disabled={busy} maxLength={1024}
        value={text} onChange={e => setText(e.target.value)} />
    </label>
    {!question && run.check === 'artifact' && (run.seq > 0 || run.artifact?.output === 'ready') &&
      <span className="desktop-card__note">
        更正会保留已经发生的修改。要在当前副本上继续，请写明保留哪些内容。要从原件另做一份，请保留旧文件，停止任务后用副本引导选择两个新位置。
      </span>}
    {!question && run.check === 'value' && <label className="desktop-field">
      <span>更换稿件（留空沿用原稿）</span>
      <textarea className="desktop-field__input" rows={3} disabled={busy} maxLength={12000}
        value={value} onChange={e => setValue(e.target.value)} />
    </label>}
    <span className="desktop-card__note">{question
      ? '回答将交给本任务已授权的模型。请勿提供账号、密码或验证码。'
      : `已暂停。仍按「${checks[run.check]}」核对。保存后由你决定何时继续。`}</span>
    <div className="desktop-form__actions">
      <button type="submit" className="button button--small button--primary"
        disabled={busy || !text.trim() || (!question && run.goal === text.trim() && !value)}>
        {question ? '回答并继续' : '保存更正'}
      </button>
      {dismiss && <button type="button" className="ghost-button" disabled={busy} onClick={dismiss}>取消更正</button>}
    </div>
  </form>;
}
export function PreviousAction({ previous }: { previous: NonNullable<UseRun['previous_action']> }) {
  const effect = previous.pending ? '尚在查证，可能已经生效' : ({
    not_called: '未发出', partial: '部分生效', observed: '界面有变化', unchanged: '尚未看到变化',
    verified: '旧目标已有回读', unknown: '结果仍待查证',
  } as Record<string, string>)[previous.effect] || '结果仍待查证';
  return <div className="desktop-card__note">
    原目标第 {previous.goal_rev} 版 · 第 {previous.seq} 步{actionNames[previous.action]} · {effect}
  </div>;
}
