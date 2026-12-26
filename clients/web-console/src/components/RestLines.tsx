import type { RestPeriod } from '../types';
import { restTimes, restTitle } from '../life/restModel';

/** 额外的小休和同一计划中的多次入睡，各保留自己的起止。 */
export function RestLines({periods, now, zone, day, earlier}: {
  periods: readonly RestPeriod[]; earlier?: boolean; now: Date; zone: string; day: string;
}) {
  return periods.map(p => <p key={p.kind + p.started_at} className="life-plan-detail">
    {earlier && '此前 · '}{restTitle(p, now)} · {restTimes(p, now, zone, day).range}
  </p>);
}
