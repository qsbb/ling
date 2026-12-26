import { STUDY_STAGES, practiceTimeLabel, type PracticeRecord, type StudyView } from '../privatePractice';

export const emptyStudy = { limit: '2', previous: '', problem: '', expected: '' };

export function priorKey(row: PracticeRecord) {
  return row.study?.attempts.length && row.artifact_sha256 && row.state === 'verified'
    ? `${row.id}:${row.artifact_sha256}` : '';
}

type StudyForm = typeof emptyStudy;
export function StudyFields({ form, rows, onChange }: {
  form: StudyForm;
  rows: PracticeRecord[];
  onChange: (next: StudyForm) => void;
}) {
  const available = rows.filter(priorKey);
  const prior = form.previous && available.find((row) => priorKey(row) === form.previous);
  return <div className="private-practice__study-fields">
    <p className="panel__note">她自己选题、挑材料、动手试，再回看实际写下的内容。可以换方法、稍后继续，也可以放下。</p>
    <div className="mem-core-form__grid">
      <label className="mem-field">最多试作几轮
        <input type="number" min={1} max={8} step={1} required value={form.limit}
          onChange={(e) => onChange({ ...form, limit: e.target.value })} />
      </label>
      {available.length || form.previous ? <label className="mem-field">接着上次的做法练习
        <select value={form.previous} onChange={(e) => onChange({ ...form, previous: e.target.value })}>
          <option value="">这次从头开始</option>
          {form.previous && !prior ? <option disabled value={form.previous}>这份成果已变化，请重新选择</option> : null}
          {available.map((row) => <option key={row.id} value={priorKey(row)}>
            {row.title} · {practiceTimeLabel(row.scheduled_at ?? row.begins_at)}
          </option>)}
        </select>
      </label> : null}
    </div>
    {prior ? <div className="private-practice__method">
      <strong>这次可供她选择的做法</strong>
      <p>{prior.study?.attempts.at(-1)?.method}</p>
      <small>只带入这一段。没有新材料时，下方公开摘录可以留空。</small>
    </div> : null}
    <details>
      <summary>{form.problem.trim() ? '已留一道新题' : '留一道新题做对照（可选）'}</summary>
      <p className="panel__note">她完成试作并决定试新题后才会看到题目。两次分别作答，第二次可以参考刚核对过的做法。已作答的题目随作品保留。</p>
      <label className="mem-field">新题
        <textarea rows={2} maxLength={900} value={form.problem}
          onChange={(e) => onChange({ ...form, problem: e.target.value })} />
      </label>
      <label className="mem-field">标准答案（可选）
        <textarea rows={1} maxLength={900} value={form.expected}
          onChange={(e) => onChange({ ...form, expected: e.target.value })} />
      </label>
      <p className="panel__note">开放题留空。填写后只保存校验值，除去首尾空白逐字比对，标准答案不会发给模型。</p>
    </details>
  </div>;
}

const ERRORS: Record<string, string> = {
  model_unavailable: '行动模型暂时不可用。请检查模型设置和额度。',
  invalid_model_output: '模型回答不完整，或原文、试作未能核对。',
  authorization_withdrawn: '授权已失效或全局急停已开启。',
  source_changed: '材料、上次成果或其所属角色已变化，请重新选择。',
  model_changed: '行动模型已变化或停用，请检查配置并重新提议。',
  persona_changed: '角色设定已变化，请重新提议。',
  proposal_changed: '这项提议已经变化，请重新核对。',
  receipt_changed: '保存的成果与校验值不一致，无法展示或沿用。',
  backup_restored: '恢复备份后，旧的执行许可已停止。',
  owner_revoked: '已停止这次研习，并清除了待处理材料。',
};

export function StudyProgress({ row, study, disabled, onRetry }: {
  row: PracticeRecord;
  study: StudyView;
  disabled: boolean;
  onRetry: (step: number) => void;
}) {
  const retry = study.retry_step;
  const active = row.state === 'running' || row.state === 'scheduled';
  const proposed = row.state === 'proposed';
  return <div className="private-practice__progress">
    {proposed || active ? <>
      <p>自主研习 · 最多 {study.round_limit} 轮试作 · {study.model}</p>
      {proposed ? <>
        <p>她可从{row.source_labels_and_hashes.map((source) => `「${source.label}」`).join('、')}中选择。</p>
        {study.problem_sha256 ? <p>含一道{study.has_expected ? '可核对答案的题' : '开放题'}，作答后题目随成果保留。</p> : null}
        <p className="panel__note">按步骤多次调用模型，崩溃恢复时可能重复计费。许可仅对本次时间范围有效。</p>
      </> : null}
      {active && study.stage ? <p>已核对 {study.rounds_checked} 轮 · {STUDY_STAGES[study.stage]}</p> : null}
      {row.state === 'scheduled' && retry == null && study.next_at && study.next_at !== row.scheduled_at
        ? <p>下一步可开始于 <time dateTime={study.next_at}>{practiceTimeLabel(study.next_at)}</time></p> : null}
    </> : null}
    {row.error_code ? <p>{ERRORS[row.error_code] ?? '请查看回执中的结果原因。'}</p> : null}
    {active && retry != null ? <button type="button" className="button button--small" disabled={disabled}
      onClick={() => onRetry(retry)}>重试这一步</button> : null}
  </div>;
}

function Answer({ title, text, matches }: { title: string; text: string; matches: boolean | null }) {
  return <div>
    <strong>{title}</strong>
    <p className="private-practice__artifact">{text}</p>
    {matches != null ? <small>{matches ? '与预填答案逐字相符' : '与预填答案不同'}</small> : null}
  </div>;
}

export function StudyResult({ row, study }: { row: PracticeRecord; study: StudyView }) {
  const challenge = study.challenge;
  return <section className="private-practice__results" aria-label="研习成果">
    {study.attempts.map((item, index) => <article key={index}>
      <small>第 {index + 1} 轮 · <time dateTime={item.tried_at}>{item.tried_at.slice(0, 16).replace('T', ' ')}</time> · {row.timezone}</small>
      <h4>{item.question}</h4>
      <p>{item.hypothesis}</p>
      <p className="private-practice__artifact" aria-label={`第 ${index + 1} 轮试作`}>{item.work}</p>
      <strong>{item.work_quote === item.work ? '回看试作' : `回看「${item.work_quote}」`}</strong>
      <p>{item.finding}</p>
      <strong>做法与局限</strong>
      <p>{item.method}</p>
      <small>打开了{item.opened.map(id => `「${row.source_labels_and_hashes.find(s => s.id === id)?.label ?? id}」`).join('、')}</small>
      <br />
      <small>已核对{Object.entries(item.ranges).map(([ref, [from, to]]) => {
        const [id] = ref.split('.');
        const source = row.source_labels_and_hashes.find((source) => source.id === id);
        return `「${source?.label ?? id}」第 ${from + 1}–${to} 字`;
      }).join('、')}</small>
    </article>)}
    {challenge ? <article>
      <h4>换一道题</h4>
      <p>{challenge.problem}</p>
      <div className="private-practice__comparison">
        <Answer title="独立作答" text={challenge.blind} matches={challenge.blind_matches} />
        {challenge.applied ? <Answer title="可参考做法时" text={challenge.applied}
          matches={challenge.applied_matches} /> : null}
      </div>
      {challenge.finding ? <>
        <strong>她的看法</strong>
        {challenge.blind_quote !== challenge.blind || challenge.applied_quote !== challenge.applied
          ? <p>「{challenge.blind_quote}」与「{challenge.applied_quote}」</p> : null}
        <p>{challenge.finding}</p>
      </> : <p>她决定先放下，没有完成对照。</p>}
      <small>{study.has_expected ? '逐字核对只说明这道题是否相符。' : '这道题没有预填答案，作品留在这里供你判断。'}</small>
    </article> : null}
  </section>;
}
