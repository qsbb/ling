import { explainError } from '../../errors';
import {
  canRetryForget,
  canSubmitForget,
  describePurgeCounts,
  forgetButtonLabel,
  isForgetAccepted,
  PURGE_POLL_INTERVAL_MS,
  PURGE_POLL_MAX_ATTEMPTS,
  purgeCountsOf,
  type ForgetAction,
  type ForgetState,
} from '../../memory/forgetMachine';
import { AWARENESS_TERM, type MemoryHandlers } from '../../memory/memoryHelpers';
import { AlertIcon } from '../Icons';
import { InlineError } from './MemoryFeedback';

export interface MemoryDangerZoneProps {
  state: ForgetState;
  dispatch: (action: ForgetAction) => void;
  handlers: Pick<MemoryHandlers, 'forget' | 'purgeStatus'>;
}

export function MemoryDangerZone({
  state,
  dispatch,
  handlers,
}: MemoryDangerZoneProps): React.ReactElement {
  const submitForget = async (actionType: 'submit' | 'retry') => {
    const allowed = actionType === 'submit' ? canSubmitForget(state) : canRetryForget(state);
    if (!allowed) return;
    dispatch({ type: actionType });
    try {
      const response = await handlers.forget();
      if (isForgetAccepted(response)) {
        dispatch({ type: 'accepted', accepted: response });
      } else {
        dispatch({ type: 'legacy', retracted: Number(response?.retracted ?? 0) });
      }
    } catch (cause) {
      dispatch({ type: 'failed', error: explainError(cause) });
    }
  };

  return (
    <section className="mem-danger" aria-labelledby="mem-danger-title" data-testid="mem-danger">
      <h2 id="mem-danger-title" className="mem-danger__title">
        <AlertIcon size={14} /> 危险操作
      </h2>

      {state.step === 'idle' ? (
        <>
          <p className="mem-danger__body" data-testid="mem-danger-scope">
            「遗忘全部」会<strong>从数据库里真正删除</strong>当前账号的记忆与派生数据：
            记忆、情节、核心记忆、{AWARENESS_TERM}、向量、实体关联、检索记录，
            连同处理中的原文任务一起清掉。
          </p>
          <p className="mem-danger__body" data-testid="mem-danger-background">
            删除在后台完成，可能需要几秒到几分钟；提交后页面会显示清理进度和真实计数。
          </p>
          <p className="mem-danger__body" data-testid="mem-danger-tombstone">
            清完之后只留下来一条<strong>不含任何内容</strong>的删除记录（什么时候删的、删了几条），
            用来防止备份恢复后内容复活——它不存原文，也不存被删的条目。
          </p>
          <p className="mem-danger__irreversible">
            ⚠ 无法撤销：没有恢复入口，删掉的内容不会再出现在列表里，也不会重新参与召回。
          </p>
          <button
            type="button"
            className="button mem-action mem-danger__start"
            onClick={() => dispatch({ type: 'begin' })}
          >
            遗忘全部记忆…
          </button>
        </>
      ) : null}

      {state.step === 'confirm' ? (
        <div className="mem-danger__confirm" role="group" aria-labelledby="mem-danger-confirm-title">
          <h3 id="mem-danger-confirm-title" className="mem-confirm__title">
            二次确认：遗忘全部记忆
          </h3>
          <ul className="mem-danger__list" data-testid="mem-danger-confirm-list">
            <li>记忆行（情节 / 断言 / 程序三类都有，不按类型过滤）→ <strong>从库里删除</strong></li>
            <li>情节片段 → <strong>从库里删除</strong></li>
            <li>核心记忆 → <strong>从库里删除</strong>（不再带入对话）</li>
            <li>{AWARENESS_TERM} → <strong>从库里删除</strong></li>
            <li>向量、实体关联、检索记录 → <strong>从库里删除</strong>（含曾匹配到的原话）</li>
            <li>进行中的记忆提炼任务 → 取消，并擦除其中携带的原文</li>
            <li>只留下一条不含任何内容的删除记录，用于防止备份恢复后内容复活</li>
          </ul>
          <p className="mem-danger__body">
            删除在后台完成，可能需要几秒到几分钟。提交后页面会显示清理进度与真实计数。
          </p>
          <p className="mem-danger__irreversible">
            ⚠ 该操作不可撤销。请先确认这些记忆确实不再需要。
          </p>
          <label className="mem-check mem-check--strong">
            <input
              type="checkbox"
              checked={state.ack}
              onChange={(event) => dispatch({ type: 'ack', value: event.target.checked })}
              disabled={state.pending}
            />
            <span>我明白这会从数据库里永久删除当前账号的记忆，且无法撤销</span>
          </label>

          <InlineError error={state.error} resource="list" />

          <div className="mem-confirm__actions">
            <button
              type="button"
              className="button mem-action mem-action--danger mem-danger__confirm-button"
              disabled={!canSubmitForget(state)}
              onClick={() => void submitForget('submit')}
            >
              {forgetButtonLabel(state)}
            </button>
            <button
              type="button"
              className="button mem-action"
              onClick={() => dispatch({ type: 'cancel' })}
              disabled={state.pending}
            >
              取消
            </button>
          </div>
        </div>
      ) : null}

      {state.step === 'purging' ? (
        <div className="mem-danger__result" role="status" data-testid="mem-forget-purging">
          <p className="mem-danger__count">
            <span className="spinner" aria-hidden="true" /> 已提交删除，正在后台清理…
          </p>
          <p className="mem-danger__body">
            请求已受理{state.eventsCancelled !== null ? `，已取消并清理 ${state.eventsCancelled} 条进行中的任务` : ''}。
            清理在后台逐步执行，完成后这里会显示真实删除条数。可以先去别的页面，清理本身不受当前页面影响。
          </p>
          <p className="mem-danger__body">
            进度查询：第 {state.polls} / {PURGE_POLL_MAX_ATTEMPTS} 次
            （最多等待 {(PURGE_POLL_INTERVAL_MS * PURGE_POLL_MAX_ATTEMPTS) / 1000} 秒）。
          </p>
        </div>
      ) : null}

      {state.step === 'done' ? (
        <div className="mem-danger__result" role="status" data-testid="mem-forget-result">
          <p className="mem-danger__count" data-testid="mem-forget-count-line">
            {describePurgeCounts(state.counts ?? purgeCountsOf(null))}
          </p>
          <p className="mem-danger__body">
            以上为后台实际完成删除的条目统计；未产生删除的分类不单独列出。
          </p>
          <p className="mem-danger__irreversible">
            ⚠ 无法撤销（没有恢复入口）。列表与核心记忆现在应为空，仅保留一条不含内容的删除记录。
          </p>
          <button type="button" className="button mem-action" onClick={() => dispatch({ type: 'reset' })}>
            知道了
          </button>
        </div>
      ) : null}

      {state.step === 'failed' ? (
        <div className="mem-danger__result" role="alert" data-testid="mem-forget-failed">
          <p className="mem-danger__count">清理失败：后台删除没有跑完。</p>
          <p className="mem-danger__body">
            原因码 <code data-testid="mem-forget-error-code">{state.errorCode ?? 'purge_failed'}</code>
            （不含任何被删内容）。删除指令已经生效——列表里已不再显示这些记忆，后台任务也会自动重试。
          </p>
          <div className="mem-confirm__actions">
            <button
              type="button"
              className="button mem-action mem-action--danger"
              onClick={() => void submitForget('retry')}
              disabled={state.pending}
            >
              {state.pending ? '正在重新提交…' : '重试删除'}
            </button>
            <button type="button" className="button mem-action" onClick={() => dispatch({ type: 'reset' })}>
              关闭
            </button>
          </div>
        </div>
      ) : null}

      {state.step === 'timeout' ? (
        <div className="mem-danger__result" role="status" data-testid="mem-forget-pending">
          <p className="mem-danger__count">清理仍在进行，稍后刷新查看。</p>
          <p className="mem-danger__body">
            页面已停止轮询（最多查询 {PURGE_POLL_MAX_ATTEMPTS} 次），暂未拿到最终结果。
            后台清理仍在继续，下次打开本页会重新查询；若长期停留在此状态，请联系管理员排查后台任务。
          </p>
          <button type="button" className="button mem-action" onClick={() => dispatch({ type: 'reset' })}>
            知道了
          </button>
        </div>
      ) : null}

      {state.step === 'unsupported' ? (
        <div className="mem-danger__result" role="alert" data-testid="mem-forget-unsupported">
          <p className="mem-danger__count">服务端还是旧版：这次只做了软清除。</p>
          <p className="mem-danger__body">
            当前服务端仅返回了旧版的软清除计数（本次 {state.legacyRetracted ?? 0} 条），
            原文还留在库里，且无法追踪后台删除进度。升级服务端后再执行一次「遗忘全部」即可彻底删除。
          </p>
          <button type="button" className="button mem-action" onClick={() => dispatch({ type: 'reset' })}>
            知道了
          </button>
        </div>
      ) : null}
    </section>
  );
}
