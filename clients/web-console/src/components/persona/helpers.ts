import { personaId } from '../../api';
import { explainError } from '../../errors';
import type { Persona, PersonaSummary } from '../../types';

export const MAX_SCENARIO_CHARS = 600;
const SUMMARY_CHARS = 120;

export function scenarioPayload(drafts: Record<string, string>): Record<string, string> {
  const payload: Record<string, string> = {};
  for (const [key, value] of Object.entries(drafts)) {
    const text = value.trim();
    if (text) payload[key] = text;
  }
  return payload;
}

export function scenarioDraftsFrom(persona: Persona): Record<string, string> {
  return { ...(persona.scenario_prompts ?? {}) };
}

export function personaHasContent(persona: PersonaSummary): boolean {
  if (typeof persona.system_prompt === 'string') {
    return persona.system_prompt.trim() !== '';
  }
  if (persona.has_content !== undefined) return persona.has_content === true;
  const chars = persona.system_prompt_chars;
  if (typeof chars === 'number') return chars > 0;
  return true;
}

export function personaTitle(persona: Pick<Persona, 'display_name' | 'name'>): string {
  const display = (persona.display_name ?? '').trim();
  if (display) return display;
  const name = (persona.name ?? '').trim();
  return name || '未命名人格';
}

export function personaSummary(systemPrompt: string | null | undefined): string {
  const text = (systemPrompt ?? '').replace(/\s+/g, ' ').trim();
  if (!text) return '';
  return text.length > SUMMARY_CHARS ? `${text.slice(0, SUMMARY_CHARS)}…` : text;
}

export function formatPersonaTime(value: string | null | undefined): string {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return (
    `${date.getFullYear()}/${pad(date.getMonth() + 1)}/${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}

export function personaBadges(persona: PersonaSummary): string[] {
  const badges: string[] = [];
  const tools = persona.tool_count;
  if (typeof tools === 'number' && Number.isFinite(tools) && tools >= 0) {
    badges.push(tools === 0 ? '不开放工具' : `使用 ${tools} 个工具`);
  }
  const skills = persona.skill_count;
  if (typeof skills === 'number' && Number.isFinite(skills) && skills >= 0) {
    badges.push(skills === 0 ? '没有技能' : `${skills} 个技能`);
  }
  return badges;
}

export function activePersonaId(
  personas: readonly PersonaSummary[],
  current: Persona | null,
  listActiveId: string | null = null,
): string | null {
  for (const persona of personas) {
    if (persona.is_active === true) {
      const id = personaId(persona);
      if (id) return id;
    }
  }
  if (listActiveId) {
    return personas.some((persona) => personaId(persona) === listActiveId) ? listActiveId : null;
  }
  if (!current) return null;
  const currentId = personaId(current);
  if (!currentId) return null;
  return personas.some((persona) => personaId(persona) === currentId) ? currentId : null;
}

export function personaErrorMessage(error: unknown): string {
  const explained = explainError(error);
  const message = error instanceof Error ? error.message.trim() : '';
  if (message && message !== explained.reason) {
    return `${explained.reason}：${message}`;
  }
  return explained.reason;
}
