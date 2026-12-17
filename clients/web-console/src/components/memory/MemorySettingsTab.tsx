import { useState } from 'react';
import type { GistMode } from '../../types';
import { PolicyForm, type PolicyField } from '../PolicyForm';

const POLICY_FIELDS: PolicyField[] = [
  {
    key: 'max_injected_memories',
    label: '每轮最多带入的旧记忆',
    hint: '0 表示关闭自动召回。',
    step: 1,
    min: 0,
    max: 12,
  },
  {
    key: 'relative_score_floor',
    label: '召回相关性下限',
    hint: '只保留与最相关那条同量级的结果。调高 = 只想起最相关的，调低 = 更容易联想。',
    step: 'any',
    min: 0,
    max: 1,
  },
  {
    key: 'rerank_top_n',
    label: '精排头部条数',
    hint:
      '重排只看前 N 条。调高 = 更准但更慢更贵。' +
      '仅在服务端配置了重排模型（LING_RERANK_*）时生效；没配时这一项不生效。',
    step: 1,
    min: 1,
    max: 100,
  },
  {
    key: 'recency_half_life_days',
    label: '时间衰减半衰期（天）',
    hint: '越小越偏向近期的事。调大 = 更愿意提旧事。参与召回排序，不改变"能不能被想起"。',
    step: 'any',
    min: 1,
    max: 3650,
  },
  {
    key: 'max_retention_days',
    label: '最长保留天数',
    hint:
      '保留期的硬上限：超过这个天数的记忆不再被召回或会被归档。' +
      '调小立刻对已有记忆生效；调大只影响之后写入的记忆。' +
      '情节记忆的归档期由后台任务单独控制，不受这一项影响。',
    step: 1,
    min: 1,
    max: 3650,
  },
];

export const MEMORY_POLICY_STATUS =
  '生效状态：已接线。参数会存成草稿并发布（可在设置页版本历史中回滚）：' +
  '对话侧在下一轮开始时生效（进行中的轮次继续使用旧策略）；' +
  '记忆提炼与归档在下一个后台事件里生效，无需重启。' +
  '两点说明：' +
  '① 精排头部条数（rerank_top_n）只在服务端配置了重排模型（LING_RERANK_*）时生效，没配时这一项不生效；' +
  '② 最长保留天数（max_retention_days）是硬上限：调小立刻对已有记忆生效，调大只影响之后写入的记忆，情节记忆的归档期由后台任务单独控制。';

export const MEMORY_POLICY_PUBLISHED_MESSAGE =
  '草稿已发布。新策略会在下一轮对话起生效（进行中的轮次用旧策略；记忆提炼与归档在下一个后台事件生效）。' +
  '注意：精排头部条数需要服务端配置了重排模型（LING_RERANK_*）才会生效。';

export interface MemorySettingsTabProps {
  onBack: () => void;
}

export function MemorySettingsTab({ onBack }: MemorySettingsTabProps): React.ReactElement {
  const [mode, setMode] = useState<GistMode>('off');
  const [processing, setProcessing] = useState(true);
  const [protectedRecords, setProtectedRecords] = useState(false);
  return (
    <div className="mem-settings mem-tab-narrow" data-testid="mem-settings">
      <details className="mem-policy-status" data-testid="mem-policy-status">
        <summary className="mem-policy-status__summary">
          <span>生效时机与参数说明（已接线，下一轮对话起生效）</span>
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
        hint="修改后先保存为草稿并发布，下一轮对话与下一次后台整理生效，出错可回滚。"
        fields={POLICY_FIELDS}
        section="memory"
        onConfigLoaded={config => {
          const published = config.memory.gist_mode ?? 'off';
          setMode(published);
          setProtectedRecords(published === 'active' || published === 'records');
          setProcessing(config.memory.gist_processing ?? true);
        }}
        extraValues={() => ({ gist_mode: mode, gist_processing: processing })}
        sections={({ saving }) => (
          <>
            <label className="memory-form__row">
              <span>经历记忆</span>
              <select aria-label="经历记忆" disabled={saving} value={mode}
                onChange={event => setMode(event.target.value as GistMode)}>
                {!protectedRecords && <option value="off">关闭</option>}
                {!protectedRecords && <option value="shadow">仅后台整理</option>}
                <option value="active">在星图和对话中使用</option>
                <option value="records">仅按需查阅记录</option>
              </select>
              <small>{mode === 'records'
                ? '停止整理和使用经历大意。仍可查证原话，也会保留近期对话与有效事实。'
                : mode === 'active'
                  ? '切换后，回滚也不会恢复自动展示原句。已授权的本人账号可在连续模式接续大意，群聊只用本群共同可见的材料。'
                  : mode === 'shadow' ? '只在后台生成大意，星图和对话仍沿用原有记忆。' : '沿用原有记忆。'}</small>
            </label>
            {(mode === 'active' || mode === 'shadow') && (
              <label className="memory-form__row">
                <span>后台整理</span>
                <select aria-label="后台整理" disabled={saving} value={processing ? 'on' : 'pause'}
                  onChange={event => setProcessing(event.target.value === 'on')}>
                  <option value="on">整理新对话</option>
                  <option value="pause">暂停整理</option>
                </select>
                <small>{processing ? '旧记录可在星图中手动整理。' : '保留已有经历，暂停新增和回填。'}</small>
              </label>
            )}
          </>
        )}
        onBack={onBack}
        backLabel="返回记忆内容"
        embedded
        publishedMessage={MEMORY_POLICY_PUBLISHED_MESSAGE}
      />
    </div>
  );
}
