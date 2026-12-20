import type { InboundTracePhase } from './types';

/** A positive overall receipt may predate counts. A partial plan cannot certify the whole reply. */
export function displayPhase(phase: InboundTracePhase): InboundTracePhase {
  const { parts_sent: sent, parts_total: total } = phase;
  if (sent == null && total == null) return phase;
  const valid = typeof sent === 'number' && Number.isSafeInteger(sent) && sent >= 0
    && typeof total === 'number' && Number.isSafeInteger(total) && total > 0 && total <= 10_000
    && sent <= total;
  const conflict = phase.status === 'delivered' && (!valid || sent !== total);
  return {
    ...phase,
    ...(!valid && { parts_sent: undefined, parts_total: undefined }),
    ...(conflict && { status: 'delivery_unknown', reason: 'delivery_uncertain', reason_label: '' }),
  };
}
