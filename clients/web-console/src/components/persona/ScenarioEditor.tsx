import type { PersonaScenario } from '../../types';
import { MAX_SCENARIO_CHARS } from './helpers';

interface ScenarioEditorProps {
  scenarios: PersonaScenario[];
  drafts: Record<string, string>;
  onChange: (key: string, value: string) => void;
}

export function ScenarioEditor({ scenarios, drafts, onChange }: ScenarioEditorProps) {
  const customCount = scenarios.filter(
    (s) => (drafts[s.key] ?? '').trim().length > 0,
  ).length;

  return (
    <div className="scenario-block">
      <div className="scenario-block__head">
        <h3>场景处理</h3>
        <span className="panel__count">
          {customCount > 0 ? `${customCount} 条自己写的` : '全部跟随人设'}
        </span>
      </div>
      <p className="panel__note">
        只补充这个场景特有的偏好。留空时跟随人设，灰字是示例，选用并保存后才生效。
      </p>
      <div className="scenarios">
        {scenarios.map((scenario) => {
          const draft = drafts[scenario.key] ?? '';
          const custom = draft.trim().length > 0;
          return (
            <div className="scenario" key={scenario.key}>
              <div className="scenario__head">
                <span className="scenario__label">{scenario.label}</span>
                <span
                  className={`scenario__state${custom ? ' scenario__state--custom' : ''}`}
                >
                  {custom ? '自己写的' : '跟随人设'}
                </span>
                {custom ? (
                  <button
                    type="button"
                    className="button button--small scenario__reset"
                    onClick={() => onChange(scenario.key, '')}
                    data-testid={`scenario-reset-${scenario.key}`}
                  >
                    恢复跟随
                  </button>
                ) : (
                  <button type="button" className="button button--small scenario__reset"
                    onClick={() => onChange(scenario.key, scenario.default_text)}
                    data-testid={`scenario-example-${scenario.key}`}>采用示例</button>
                )}
              </div>
              <p className="scenario__when">{scenario.when}</p>
              <textarea
                className="field__input field__textarea scenario__input"
                rows={3}
                maxLength={MAX_SCENARIO_CHARS}
                aria-label={`${scenario.label}的处理方式`}
                placeholder={scenario.default_text}
                value={draft}
                onChange={(event) => onChange(scenario.key, event.target.value)}
                data-testid={`scenario-input-${scenario.key}`}
              />
            </div>
          );
        })}
      </div>
    </div>
  );
}
