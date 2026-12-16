import '../persona.css';
import { useLocationHref, navigate } from '../route';
import { Appearance } from './persona/Appearance';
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
  owner?: boolean;
  onBack: () => void;
}

export function PersonaPage({ onBack, owner = false }: PersonaPageProps) {
  const href = useLocationHref();
  const looks = owner && new URLSearchParams(href.split('?')[1]).get('tab') === 'appearance';
  return (
    <section className="page settings-view persona-page" data-testid="persona-tab-profile">
      <SectionHeader title={looks ? '人设 · 外观与衣柜' : '人设'} onBack={looks ? () => navigate('/persona') : onBack} />
      {looks ? <Appearance /> : <PersonaSettings owner={owner} />}
    </section>
  );
}
