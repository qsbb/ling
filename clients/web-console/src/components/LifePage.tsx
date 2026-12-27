import { PolicyForm } from './PolicyForm';
import { numericPolicy } from './NumericPolicy';

interface LifePageProps {
  onBack: () => void;
  backLabel?: string;
  embedded?: boolean;
  onDirtyChange?: (dirty: boolean) => void;
}

const rhythm = numericPolicy([
  {
    title: '当前场景与安排',
    fields: [
      {
        key: 'scene_ttl_minutes', label: '场景有效期（分钟）', min: 1, max: 1440, step: 1,
        hint: '超过这段时间后，当前场景会变为未知。',
      },
      {
        key: 'max_live_plans', label: '同时最多几件小事', min: 1, max: 20, step: 1,
        hint: '限制同时进行的计划数量。',
      },
    ],
  },
  {
    title: '精力与社交',
    fields: [
      {
        key: 'energy_decay_per_hour', label: '精力每小时消耗', min: 0, max: 100, step: 'any',
        hint: '数值越大，精力消耗越快。',
      },
      {
        key: 'social_load_per_turn', label: '每轮对话的社交负担', min: 0, max: 100, step: 'any',
        hint: '每轮对话增加的负担，数值越大越容易感到疲惫。',
      },
      {
        key: 'social_load_decay_per_hour', label: '社交负担每小时恢复', min: 0, max: 100, step: 'any',
        hint: '数值越大，社交负担减轻得越快。',
      },
    ],
  },
]);

export function LifePage({ onBack, backLabel, embedded = false, onDirtyChange }: LifePageProps) {
  return (
    <PolicyForm
      title="生活与活动"
      hint="每天的作息由各角色单独设置。"
      editor={rhythm}
      section="life"
      onBack={onBack}
      embedded={embedded}
      publishedMessage="生活节奏已发布。"
      {...(onDirtyChange && { onDirtyChange })}
      {...(backLabel ? { backLabel } : {})}
    />
  );
}
