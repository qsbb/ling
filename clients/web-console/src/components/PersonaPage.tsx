import '../persona.css';
import { SectionHeader } from './PageTabs';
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
    <section className="page settings-view persona-page" data-testid="persona-tab-profile">
      <SectionHeader title="人设" onBack={onBack} />
      <PersonaSettings />
    </section>
  );
}
