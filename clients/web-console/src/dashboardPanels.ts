import type { DashboardData, DashboardPayload, DashboardScope, DashboardSection } from './types';

type Row = Record<string, unknown>;
type Panel = keyof DashboardData;
const current = ['activity', 'affect', 'presence', 'media'] as const;
const calendar = ['today_outline', 'intent_teaser', 'agenda', 'phone'] as const;
const recent = ['proactive', 'timeline'] as const;
const other = ['relationship', 'memories', 'connectivity'] as const;

export function panelNames(scope?: DashboardScope, layout?: 'overview'): readonly Panel[] {
  if (scope === 'core') return [...current, ...(layout === 'overview' ? recent : calendar)];
  if (scope === 'details') return [...other, ...(layout === 'overview' ? calendar : recent)];
  return [...current, ...calendar, ...recent, ...other];
}

function object(value: unknown): value is Row {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function text(value: unknown): value is string {
  return typeof value === 'string';
}

function list(value: unknown, valid: (item: Row) => boolean) {
  return Array.isArray(value) && value.every(item => object(item) && valid(item));
}

// Check the fields the cards render before trusting legacy or remote JSON.
// A malformed list or omitted score invalidates just its own panel.
const readable: Record<Panel, (d: Row) => boolean> = {
  activity: d => text(d.kind) && text(d.state),
  affect: d => text(d.emotion) && Number.isFinite(d.intensity),
  presence: d => (d.availability === 'available' || d.availability === 'low' || d.availability === 'resting')
    && Number.isFinite(d.social_load) && (d.sleep_summary == null || text(d.sleep_summary))
    && (d.scene == null || (object(d.scene) && text(d.scene.state) && typeof d.scene.expired === 'boolean')),
  proactive: d => typeof d.pending_count === 'number' && Number.isInteger(d.pending_count) && d.pending_count >= 0
    && typeof d.delivery_enabled === 'boolean' && (d.top == null || object(d.top)),
  timeline: d => list(d.items, item => text(item.summary) && text(item.origin) && text(item.experience_id)),
  media: d => text(d.kind) && typeof d.in_my_session === 'boolean'
    && (d.in_my_session || !('activity_id' in d)) && (d.started_at == null || text(d.started_at)),
  today_outline: d => text(d.state) && (d.actor_timezone == null || text(d.actor_timezone))
    && list(d.items, item => text(item.title) && text(item.relation)),
  intent_teaser: d => list(d.items, item => text(item.title) && text(item.state)
    && text(item.target_start_day) && text(item.target_end_day)),
  agenda: d => (d.appointments === undefined || list(d.appointments, item => text(item.title)))
    && list(d.plans, item => text(item.title)) && list(d.goals, item => text(item.title))
    && list(d.commitments, item => text(item.text)),
  phone: d => text(d.state),
  relationship: d => Number.isFinite(d.familiarity) && Number.isFinite(d.trust),
  memories: d => list(d.items, item => text(item.text) && text(item.memory_id)),
  connectivity: d => (d.channels === undefined || list(d.channels, item =>
    text(item.channel) && typeof item.configured === 'boolean'))
    && Array.isArray(d.bound_model_roles) && d.bound_model_roles.every(text),
};

function readPanel(name: Panel, raw: unknown): DashboardSection {
  const as_of = object(raw) && text(raw.as_of) ? raw.as_of : '';
  if (object(raw)) {
    const data = raw.data;
    if (raw.status === 'ok' && object(data) && readable[name](data)) {
      if (name === 'media') {
        const { kind, started_at, in_my_session, activity_id } = data;
        return { status: 'ok', as_of, data: { kind, started_at, in_my_session, ...(in_my_session ? { activity_id } : {}) } };
      }
      return { status: 'ok', as_of, data };
    }
    if (raw.status === 'empty') {
      // Only these empty states carry meaningful data. Do not surface stale facts.
      if (name === 'phone') return { status: 'empty', as_of, data: object(data)
        ? { next_look_interval_minutes: data.next_look_interval_minutes, fallback: data.fallback } : null };
      if (name === 'proactive') return { status: 'empty', as_of, data: object(data)
        ? { delivery_enabled: data.delivery_enabled, gate_reason: data.gate_reason } : null };
      if ((name !== 'today_outline' && name !== 'intent_teaser') || data == null) {
        return { status: 'empty', as_of, data: null };
      }
      if (object(data) && Array.isArray(data.items) && !data.items.length
        && (data.actor_timezone == null || text(data.actor_timezone))) {
        return { status: 'empty', as_of, data };
      }
    }
    if (raw.status === 'unavailable' && raw.reason === 'forbidden') {
      return { status: 'unavailable', as_of, reason: 'forbidden', data: null };
    }
  }
  return { status: 'unavailable', as_of, data: null };
}

export function readDashboard(raw: unknown): DashboardPayload {
  if (!object(raw) || !object(raw.sections) || raw.schema_version !== 'v1'
    || !text(raw.generated_at) || !text(raw.timezone)
    || (raw.scope !== undefined && raw.scope !== 'core' && raw.scope !== 'details')
    || (raw.layout !== undefined && (raw.layout !== 'overview' || raw.scope === undefined))) {
    throw new Error('无法识别总览数据');
  }
  const sections: DashboardPayload['sections'] = {};
  for (const key of panelNames(raw.scope, raw.layout)) {
    if (Object.hasOwn(raw.sections, key)) sections[key] = readPanel(key, raw.sections[key]);
  }
  return {
    schema_version: raw.schema_version, generated_at: raw.generated_at, timezone: raw.timezone,
    scope: raw.scope, layout: raw.layout, sections,
    timezone_source: text(raw.timezone_source) ? raw.timezone_source : undefined,
  };
}
