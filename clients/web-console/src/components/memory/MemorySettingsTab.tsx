import { PolicyForm } from '../PolicyForm';
import { numericPolicy } from '../NumericPolicy';

const learning = numericPolicy([
  {
    title: '对话召回',
    fields: [
      {
        key: 'max_injected_memories', label: '每轮最多带入的旧记忆', min: 0, max: 12, step: 1,
        hint: '设为 0 时关闭自动召回。',
      },
      {
        key: 'relative_score_floor', label: '召回相关性下限', min: 0, max: 1, step: 'any',
        hint: '数值越高，保留的记忆与话题越相关。调低可以扩大联想范围。',
      },
      {
        key: 'rerank_top_n', label: '精排头部条数', min: 1, max: 100, step: 1,
        hint: '配置重排模型后才生效。参与精排的记忆越多，耗时和成本越高。',
      },
    ],
  },
  {
    title: '时间与保留',
    fields: [
      {
        key: 'recency_half_life_days', label: '时间衰减半衰期（天）', min: 1, max: 3650, step: 'any',
        hint: '影响记忆的排序。数值越小，近期发生的事越靠前。',
      },
      {
        key: 'max_retention_days', label: '最长保留天数', min: 1, max: 3650, step: 1,
        hint: '缩短会立即影响已有记忆，延长只影响之后写入的记忆。情节记忆的归档期单独计算。',
      },
    ],
  },
], {
  keys: ['gist_mode', 'gist_processing'],
  Fields({ values, initial, saving, edit, issues }) {
    const mode = values.gist_mode;
    const processing = values.gist_processing;
    const protectedRecords = initial.gist_mode === 'active' || initial.gist_mode === 'records';
    return (
      <section className="editor-panel" aria-label="经历记忆">
        <h2>经历记忆</h2>
        <div className="policy-mode">
          <label htmlFor="gist-mode">使用方式</label>
          <select id="gist-mode" aria-label="经历记忆" aria-describedby="gist-mode-hint" disabled={saving}
            value={String(mode)} onChange={event => edit('gist_mode', event.target.value)}>
            {!protectedRecords && <option value="off">关闭</option>}
            {!protectedRecords && <option value="shadow">仅后台整理</option>}
            <option value="active">在星图和对话中使用</option>
            <option value="records">仅按需查阅记录</option>
          </select>
          <small id="gist-mode-hint">{mode === 'records'
            ? '停止整理和使用经历大意。仍可查证原话，也会保留近期对话与有效事实。'
            : mode === 'active'
              ? '切换后，回滚也不会恢复自动展示原句。已授权的本人账号可在连续模式接续大意，群聊只用本群共同可见的材料。'
              : mode === 'shadow' ? '只在后台生成大意，星图和对话仍沿用原有记忆。' : '沿用原有记忆。'}</small>
          {issues.has('gist_mode') && <small role="alert">{issues.get('gist_mode')}</small>}
        </div>
        {(mode === 'active' || mode === 'shadow') && (
          <div className="policy-mode">
            <label htmlFor="gist-processing">后台整理</label>
            <select id="gist-processing" disabled={saving} value={processing ? 'on' : 'pause'}
              aria-describedby="gist-processing-hint" onChange={event => edit('gist_processing', event.target.value === 'on')}>
              <option value="on">整理新对话</option>
              <option value="pause">暂停整理</option>
            </select>
            <small id="gist-processing-hint">{processing ? '旧记录可在星图中手动整理。' : '保留已有经历，暂停新增和回填。'}</small>
            {issues.has('gist_processing') && <small role="alert">{issues.get('gist_processing')}</small>}
          </div>
        )}
      </section>
    );
  },
});

export const MEMORY_POLICY_STATUS =
  '生效状态：已接线。参数会存成草稿并发布（可在设置页版本历史中回滚）：' +
  '对话侧在下一轮开始时生效（进行中的轮次继续使用旧策略）；' +
  '记忆提炼与归档在下一个后台事件里生效，无需重启。' +
  '两点说明：' +
  '① 精排头部条数（rerank_top_n）只在服务端配置了重排模型（LING_RERANK_*）时生效，没配时这一项不生效；' +
  '② 最长保留天数（max_retention_days）是硬上限：调小立刻对已有记忆生效，调大只影响之后写入的记忆，情节记忆的归档期由后台任务单独控制。';

export const MEMORY_POLICY_PUBLISHED_MESSAGE =
  '已发布。下一轮对话起生效，记忆整理在下次后台处理时生效。精排需配置 LING_RERANK_*。';

export interface MemorySettingsTabProps {
  onBack: () => void;
  onDirtyChange?: (dirty: boolean) => void;
}

export function MemorySettingsTab({ onBack, onDirtyChange }: MemorySettingsTabProps): React.ReactElement {
  return (
    <div className="mem-settings mem-tab-narrow" data-testid="mem-settings">
      <details className="mem-policy-status" data-testid="mem-policy-status">
        <summary className="mem-policy-status__summary">
          <span>发布后的生效时间与参数说明</span>
        </summary>
        <div className="mem-policy-status__body" role="status">
          <p>{MEMORY_POLICY_STATUS}</p>
          <ul className="mem-policy-status__list">
            <li>
              <code>relative_score_floor</code> 召回相关性下限
            </li>
            <li>
              <code>rerank_top_n</code> 精排头部条数
            </li>
            <li>
              <code>recency_half_life_days</code> 时间衰减半衰期
            </li>
            <li>
              <code>max_retention_days</code> 最长保留天数
            </li>
          </ul>
          <p className="mem-policy-status__foot">
            修改会保存为草稿并发布为新版本，与设置页中的配置修订机制一致。
          </p>
        </div>
      </details>

      <PolicyForm
        title="记忆与学习"
        hint=""
        section="memory"
        editor={learning}
        {...(onDirtyChange && { onDirtyChange })}
        onBack={onBack}
        backLabel="返回记忆内容"
        embedded
        publishedMessage={MEMORY_POLICY_PUBLISHED_MESSAGE}
      />
    </div>
  );
}
