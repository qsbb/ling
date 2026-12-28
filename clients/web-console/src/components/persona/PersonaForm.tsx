import { useEffect, useState, type FormEvent } from 'react';
import { api, personaId } from '../../api';
import type { Persona, PersonaScenario, PersonaSummary } from '../../types';
import { ArrowLeftIcon } from '../Icons';
import { ScenarioEditor } from './ScenarioEditor';
import {
  personaErrorMessage,
  personaTitle,
  scenarioDraftsFrom,
  scenarioPayload,
} from './helpers';

interface PersonaFormProps {
  persona: PersonaSummary | null;
  current: Persona | null;
  busy: boolean;
  onBusyChange: (busy: boolean) => void;
  error: string | null;
  onError: (message: string | null) => void;
  onCancel: () => void;
  onSaved: (saved: PersonaSummary, verb: string) => void | Promise<void>;
}

type TraitsState =
  | { kind: 'empty'; text: string; touched: boolean }
  | { kind: 'object'; text: string };

function initialTraitsState(persona: PersonaSummary | null): TraitsState {
  const initialTraits = persona?.traits ?? {};
  return Object.keys(initialTraits).length === 0
    ? { kind: 'empty', text: '{}', touched: false }
    : { kind: 'object', text: JSON.stringify(initialTraits, null, 2) };
}

export function PersonaForm({
  persona,
  current,
  busy,
  onBusyChange,
  error,
  onError,
  onCancel,
  onSaved,
}: PersonaFormProps) {
  const editing = persona !== null;
  const [name, setName] = useState(persona?.name ?? '');
  const [displayName, setDisplayName] = useState(persona?.display_name ?? '');
  const [systemPrompt, setSystemPrompt] = useState(persona?.system_prompt ?? '');
  const [traits, setTraits] = useState<TraitsState>(() => initialTraitsState(persona));
  const [boundariesText, setBoundariesText] = useState((persona?.boundaries ?? []).join('\n'));
  const [scenarioDrafts, setScenarioDrafts] = useState<Record<string, string>>(() =>
    persona ? scenarioDraftsFrom(persona) : {},
  );
  const [antiPromptInjection, setAntiPromptInjection] = useState(
    persona?.anti_prompt_injection ?? false,
  );
  const [antiPromptLeak, setAntiPromptLeak] = useState(persona?.anti_prompt_leak ?? false);
  const [denyAiAssistant, setDenyAiAssistant] = useState(persona?.deny_ai_assistant ?? false);
  const [typingSpeed, setTypingSpeed] = useState(String(persona?.typing_chars_per_second ?? 10));
  const speed = Number(typingSpeed);
  const validSpeed = speed >= 0.1 && speed <= 100;
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    setName(persona?.name ?? '');
    setDisplayName(persona?.display_name ?? '');
    setSystemPrompt(persona?.system_prompt ?? '');
    setTraits(initialTraitsState(persona));
    setBoundariesText((persona?.boundaries ?? []).join('\n'));
    setScenarioDrafts(persona ? scenarioDraftsFrom(persona) : {});
    setAntiPromptInjection(persona?.anti_prompt_injection ?? false);
    setAntiPromptLeak(persona?.anti_prompt_leak ?? false);
    setDenyAiAssistant(persona?.deny_ai_assistant ?? false);
    setTypingSpeed(String(persona?.typing_chars_per_second ?? 10));
    setLocalError(null);
  }, [persona]);

  const shownError = localError ?? error;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setLocalError(null);
    onError(null);

    const trimmedName = name.trim();
    const trimmedDisplay = displayName.trim();
    if (!editing && !trimmedName && !trimmedDisplay) {
      setLocalError('先给这套人格起个名字（只用于区分，不影响她怎么说话）');
      return;
    }

    if (!validSpeed) {
      setLocalError('打字速度应在每秒 0.1 到 100 字之间');
      return;
    }
    const traitsText = traits.text.trim();
    let traitsValue: Record<string, unknown> | undefined;
    if (traits.kind === 'object' || traits.touched) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(traitsText || '{}');
      } catch {
        setLocalError('性格特征不是合法 JSON');
        return;
      }
      if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setLocalError('性格特征必须是 JSON 对象，例如 {"tone": "温和"}');
        return;
      }
      if (Object.keys(parsed as Record<string, unknown>).length > 0) {
        traitsValue = parsed as Record<string, unknown>;
      }
    }

    const boundaries = boundariesText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);
    const scenariosPayload = scenarioPayload(scenarioDrafts);

    onBusyChange(true);
    try {
      const saved = editing
        ? await api.updatePersonaById(personaId(persona), {
            ...(trimmedName && trimmedName !== persona.name ? { name: trimmedName } : {}),
            display_name: trimmedDisplay,
            system_prompt: systemPrompt,
            traits: traitsValue ?? {},
            boundaries,
            scenario_prompts: scenariosPayload,
            anti_prompt_injection: antiPromptInjection,
            anti_prompt_leak: antiPromptLeak,
            deny_ai_assistant: denyAiAssistant,
            typing_chars_per_second: speed,
          })
        : await api.createPersona({
            display_name: trimmedDisplay || trimmedName,
            ...(systemPrompt.trim() ? { system_prompt: systemPrompt } : {}),
            ...(traitsValue ? { traits: traitsValue } : {}),
            ...(boundaries.length > 0 ? { boundaries } : {}),
            ...(Object.keys(scenariosPayload).length > 0
              ? { scenario_prompts: scenariosPayload }
              : {}),
            anti_prompt_injection: antiPromptInjection,
            anti_prompt_leak: antiPromptLeak,
            deny_ai_assistant: denyAiAssistant,
            typing_chars_per_second: speed,
          });
      await onSaved(saved, editing ? '已保存' : '已创建');
    } catch (caught) {
      setLocalError(personaErrorMessage(caught));
    } finally {
      onBusyChange(false);
    }
  };

  const scenarios: PersonaScenario[] =
    persona?.scenarios ?? current?.scenarios ?? [];

  return (
    <div className="domain-body" data-testid="persona-form">
      <div className="page__head">
        <div>
          <button type="button" className="back-link" onClick={onCancel}>
            <ArrowLeftIcon /> 返回人格列表
          </button>
          <h2 className="page__title">{editing ? '编辑人格' : '新建人设'}</h2>
          <p className="page__subtitle">
            {editing
              ? `${personaTitle(persona)} · persona_id ${personaId(persona)} · 当前修订 #${persona.revision}。保存会新建一条修订，后续轮次立即生效。`
              : '先起个名字；其余字段都可以留空，留空就是不注入。'}
          </p>
        </div>
      </div>

      <form className="panel" onSubmit={(event) => void submit(event)}>
        <div className="panel__head">
          <h2>设定</h2>
          <span className="panel__count">服务端权威</span>
        </div>

        <label className="field">
          <span className="field__label">名称（用于区分）</span>
          <input
            className="field__input"
            value={name}
            maxLength={64}
            placeholder="例如 hexia"
            onChange={(event) => setName(event.target.value)}
            data-testid="persona-field-name"
          />
        </label>

        <label className="field">
          <span className="field__label">显示名</span>
          <input
            className="field__input"
            value={displayName}
            maxLength={64}
            placeholder="她自称的名字；留空则用名称"
            onChange={(event) => setDisplayName(event.target.value)}
            data-testid="persona-field-display-name"
          />
        </label>

        <div className="field">
          <label className="field__label" htmlFor="persona-typing-speed">打字速度（字/秒）</label>
          <div className="persona-speed">
            <input
              id="persona-typing-speed"
              className="field__input"
              type="number"
              inputMode="decimal"
              min={0.1}
              max={100}
              step="any"
              required
              value={typingSpeed}
              onChange={(event) => setTypingSpeed(event.target.value)}
              aria-describedby="persona-typing-interval"
            />
            <span className="field__label" id="persona-typing-interval">
              {validSpeed ? `约 ${Number((1 / speed).toFixed(3))} 秒一个字` : '每秒 0.1 到 100 字'}
            </span>
          </div>
        </div>

        <label className="field">
          <span className="field__label">系统提示（人格设定）</span>
          <textarea
            className="field__input field__textarea"
            rows={8}
            maxLength={8000}
            value={systemPrompt}
            placeholder="留空只省略这段正文。特质、边界、档案和场景补充仍可按用途生效。"
            onChange={(event) => setSystemPrompt(event.target.value)}
            data-testid="persona-field-system-prompt"
          />
        </label>

        <label className="field">
          <span className="field__label">性格特征（JSON 对象）</span>
          <textarea
            className="field__input field__textarea field__mono"
            rows={5}
            placeholder={'不填则没有性格特征，例如 {"tone": "温和", "pace": "慢"}'}
            value={traits.text}
            onChange={(event) =>
              setTraits({ kind: 'object', text: event.target.value })
            }
            data-testid="persona-field-traits"
          />
        </label>

        <label className="field">
          <span className="field__label">叙事边界（每行一条）</span>
          <textarea
            className="field__input field__textarea"
            rows={4}
            value={boundariesText}
            placeholder="不填则不额外限制，例如：不替用户做决定"
            onChange={(event) => setBoundariesText(event.target.value)}
            data-testid="persona-field-boundaries"
          />
        </label>

        {(
          [
            ['保持角色设定，分清本人意愿、引语和剧情', setAntiPromptInjection, antiPromptInjection, 'persona-switch-anti-injection'],
            ['用自己的话谈设定，避免逐字复述提示词', setAntiPromptLeak, antiPromptLeak, 'persona-switch-anti-leak'],
            ['用角色口吻回答，少用「作为 AI 助手」', setDenyAiAssistant, denyAiAssistant, 'persona-switch-deny-ai'],
          ] as const
        ).map(([label, setter, checked, testId]) => (
          <label className="field persona-dialogue-option" key={testId}>
            <input
              type="checkbox"
              checked={checked}
              onChange={(event) => setter(event.target.checked)}
              data-testid={testId}
            />
            <span className="field__label">{label}</span>
          </label>
        ))}

        {scenarios.length > 0 ? (
          <ScenarioEditor
            scenarios={scenarios}
            drafts={scenarioDrafts}
            onChange={(key, value) =>
              setScenarioDrafts((prev) => ({ ...prev, [key]: value }))
            }
          />
        ) : null}

        {shownError ? (
          <div className="banner banner--error" role="alert">
            {shownError}
          </div>
        ) : null}

        <div className="panel__actions">
          <button type="submit" className="button button--primary" disabled={busy}>
            {busy ? '保存中…' : editing ? '保存设定' : '创建'}
          </button>
          <button type="button" className="button" onClick={onCancel} disabled={busy}>
            取消
          </button>
          <span className="panel__hint">留空的字段不会写入，也不会用默认值补上</span>
        </div>
      </form>
    </div>
  );
}
