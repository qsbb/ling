import '../persona.css';
import { ArrowLeftIcon } from './Icons';
import { PersonaSettings } from './persona/PersonaSettings';

export { DeleteConfirm, PersonaCard, PersonaEmptyState } from './persona/PersonaCard';
export { ScenarioEditor } from './persona/ScenarioEditor';
export {
  activePersonaId,
  formatPersonaTime,
  personaErrorMessage,
  personaHasContent,
  personaSummary,
  personaTitle,
  scenarioDraftsFrom,
  scenarioPayload,
} from './persona/helpers';

interface PersonaPageProps {
  onBack: () => void;
}

export function PersonaPage({ onBack }: PersonaPageProps) {
  return (
    <section className="page" data-testid="persona-tab-profile">
      <button type="button" className="back-link" onClick={onBack}>
        <ArrowLeftIcon /> 返回对话
      </button>
      <h1 className="page__title">人设</h1>
      <PersonaSettings />
    </section>
  );
}
