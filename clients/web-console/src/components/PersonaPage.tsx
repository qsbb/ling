import { navigate, useLocationHref } from '../route';
import { personaTabFromHref, personaTabHref, type PersonaTab } from '../tabs';
import '../persona.css';
import { DialoguePage } from './DialoguePage';
import { GroupCulturePanel } from './GroupCulturePanel';
import { ArrowLeftIcon } from './Icons';
import { PageTabPanel, PageTabs, type PageTabSpec } from './PageTabs';
import { StickerExpressionPanel } from './StickerExpressionPanel';
import { PersonaSettings } from './persona/PersonaSettings';

export { DeleteConfirm, PersonaCard, PersonaEmptyState } from './persona/PersonaCard';
export { ScenarioEditor } from './persona/ScenarioEditor';
export {
  activePersonaId,
  formatPersonaTime,
  personaBadges,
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

export const PERSONA_TABS: readonly PageTabSpec<PersonaTab>[] = [
  { key: 'persona', label: '角色设定', testid: 'persona-tab-profile' },
  { key: 'dialogue', label: '对话与主动性', testid: 'persona-tab-dialogue' },
  { key: 'expressions', label: '表情与形象', testid: 'persona-tab-expressions' },
];

export function PersonaPage({ onBack }: PersonaPageProps) {
  const href = useLocationHref();
  const tab = personaTabFromHref(href);
  const openTab = (next: PersonaTab) => navigate(personaTabHref(next));

  return (
    <section className="page">
      <button type="button" className="back-link" onClick={onBack}>
        <ArrowLeftIcon /> 返回对话
      </button>

      <h1 className="page__title">人设</h1>
      <p className="page__hint">
        她是谁、怎么说话、什么时候开口。记忆内容在
        <button type="button" className="link-button" onClick={() => navigate('/memory')}>
          记忆页
        </button>
        。
      </p>

      <PageTabs label="人设页分区" tabs={PERSONA_TABS} current={tab} onSelect={openTab} />

      <PageTabPanel tab="persona" current={tab}>
        <PersonaSettings />
      </PageTabPanel>
      <PageTabPanel tab="dialogue" current={tab}>
        <DialoguePage embedded onBack={() => openTab('persona')} backLabel="返回角色设定" />
        <GroupCulturePanel />
      </PageTabPanel>
      <PageTabPanel tab="expressions" current={tab}>
        <StickerExpressionPanel />
      </PageTabPanel>
    </section>
  );
}
