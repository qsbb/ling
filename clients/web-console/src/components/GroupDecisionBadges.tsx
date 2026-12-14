/**
 * 群聊兴趣度门控的决策胶囊（日志行用）。
 *
 * 文案与群聊设置同源（`groupCulture.ts`）：日志里看到「话题兴趣低」，
 * 管理员能直接对到群聊设置那个群的活跃度滑块上去调。
 */
import React from 'react';
import { decisionTone, formatCrossGroupHint, formatGroupDecision } from '../groupCulture';
import type { GroupInterestDecision } from '../types';
import '../group-culture.css';

interface GroupDecisionBadgesProps {
  decision: GroupInterestDecision | null;
  /** 本轮用到的共同群友跨群梗条数；0 = 不提示。 */
  crossGroupCount?: number;
  testid?: string;
}

export function GroupDecisionBadges({
  decision,
  crossGroupCount = 0,
  testid = 'group-decision',
}: GroupDecisionBadgesProps): React.ReactElement | null {
  if (!decision && crossGroupCount <= 0) return null;
  return (
    <span className="gc-decision" data-testid={testid}>
      {decision ? (
        <span
          className={`gc-decision__chip gc-decision__chip--${decisionTone(String(decision.decision))}`}
          data-testid={`${testid}-chip`}
        >
          {formatGroupDecision(decision)}
        </span>
      ) : null}
      {crossGroupCount > 0 ? (
        <span className="gc-decision__cross" data-testid={`${testid}-cross`}>
          {formatCrossGroupHint(crossGroupCount)}
        </span>
      ) : null}
    </span>
  );
}
