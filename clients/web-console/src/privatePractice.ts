export type PracticeState =
  | 'proposing' | 'proposed' | 'scheduled' | 'running' | 'verified'
  | 'skipped' | 'expired' | 'cancelled' | 'failed';

export interface PracticeSource { label: string; excerpt: string }
export interface StudyReference { id: string; artifact_sha256: string }
export interface StudyOptions {
  round_limit: number;
  previous?: StudyReference;
  problem?: string;
  expected?: string;
}

export interface StudyAttempt {
  question: string;
  tried_at: string;
  hypothesis: string;
  work: string;
  opened: string[];
  ranges: Record<string, [number, number]>;
  reviewed_at: string;
  work_quote: string;
  finding: string;
  method: string;
}

export interface StudyChallenge {
  problem: string;
  blind: string;
  applied: string | null;
  blind_matches: boolean | null;
  applied_matches: boolean | null;
  finding: string | null;
  blind_quote: string | null;
  applied_quote: string | null;
}

export const STUDY_STAGES = {
  choose: '选题和挑材料',
  trial: '阅读和试作',
  review: '回看试作',
  blind: '独立作答',
  apply: '参考做法再试',
  compare: '核对两次作答',
  done: '已保存研习成果',
};

export interface StudyView {
  round_limit: number;
  previous: StudyReference | null;
  problem_sha256: string | null;
  has_expected: boolean;
  model: string | null;
  stage: keyof typeof STUDY_STAGES | null;
  rounds_checked: number;
  next_at: string | null;
  retry_step: number | null;
  attempts: StudyAttempt[];
  challenge: StudyChallenge | null;
}

export interface PracticeProposal {
  request_id: string;
  title: string;
  timezone: string;
  begins_at: string;
  ends_at: string;
  sources: PracticeSource[];
  study?: StudyOptions;
}

export interface PracticeRecord {
  id: string;
  state: PracticeState;
  title: string;
  timezone: string;
  begins_at: string;
  ends_at: string;
  scheduled_at: string | null;
  granted_at: string | null;
  finished_at: string | null;
  source_labels_and_hashes: { id: string; label: string; sha256: string }[];
  proposal_sha256: string | null;
  artifact_text: string | null;
  artifact_sha256: string | null;
  error_code: string | null;
  study?: StudyView | null;
}

export function isActivePractice(state: PracticeState): boolean {
  return state === 'proposing' || state === 'proposed' || state === 'scheduled' || state === 'running';
}

export const PRACTICE_LABELS: Record<PracticeState, string> = {
  proposing: '正在选时间', proposed: '等待你的批准', scheduled: '已批准，等到选定时间',
  running: '正在练习', verified: '已保存私有笔记', skipped: '角色选择不做',
  expired: '窗口已过', cancelled: '已撤销', failed: '未能完成',
};

export function browserTimezone(): string {
  return new Intl.DateTimeFormat().resolvedOptions().timeZone || '';
}

function wallClock(formatter: Intl.DateTimeFormat, time: number): string {
  const parts = Object.fromEntries(formatter.formatToParts(new Date(time))
    .filter((part) => part.type !== 'literal').map((part) => [part.type, part.value]));
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
}

/** Encode an actual local minute, not a UTC instant with its zone name changed. */
export function practiceLocalMinute(wall: string, timezone: string): { iso: string; epoch: number } {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(wall)) throw new Error('请填写当地日期和时间（精确到分钟）。');
  if (!timezone) throw new Error('请填写 IANA 时区，例如 Asia/Shanghai。');
  const guess = Date.parse(`${wall}:00Z`);
  if (!Number.isFinite(guess) || new Date(guess).toISOString().slice(0, 16) !== wall) {
    throw new Error('日期或时间无效。');
  }
  let formatter: Intl.DateTimeFormat;
  try {
    formatter = new Intl.DateTimeFormat('en-GB', {
      timeZone: timezone, calendar: 'iso8601', numberingSystem: 'latn', hourCycle: 'h23',
      year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
    });
  } catch {
    throw new Error('时区无效，请使用 IANA 时区，例如 Asia/Shanghai。');
  }
  const minute = 60_000;
  const offsets = new Set<number>();
  // Observe both sides of a nearby transition; candidate conversions must roundtrip.
  for (let hours = -36; hours <= 36; hours += 6) {
    const sample = guess + hours * 60 * minute;
    const sampleLocal = Date.parse(`${wallClock(formatter, sample)}:00Z`);
    offsets.add((sampleLocal - sample) / minute);
  }
  const candidates = [...offsets].filter((offset) => wallClock(formatter, guess - offset * minute) === wall);
  if (candidates.length === 0) throw new Error(`${wall.replace('T', ' ')} 在 ${timezone} 不存在（夏令时切换），请选择另一分钟。`);
  if (candidates.length !== 1) throw new Error(`${wall.replace('T', ' ')} 在 ${timezone} 重复出现（夏令时切换），请选择不重复的时间。`);
  const [offset] = candidates;
  if (offset === undefined) throw new Error("无法确定当地时间的 UTC 偏移。");
  const pad = (n: number) => String(n).padStart(2, '0');
  const absolute = Math.abs(offset);
  return {
    iso: `${wall}:00${offset >= 0 ? '+' : '-'}${pad(Math.floor(absolute / 60))}:${pad(absolute % 60)}`,
    epoch: guess - offset * minute,
  };
}

export function validatePracticeWindow(begins: string, ends: string, timezone: string, now = Date.now()):
  Pick<PracticeProposal, 'begins_at' | 'ends_at' | 'timezone'> {
  const start = practiceLocalMinute(begins, timezone);
  const end = practiceLocalMinute(ends, timezone);
  const length = end.epoch - start.epoch;
  if (length < 5 * 60_000 || length > 8 * 3_600_000) throw new Error('练习窗口应为 5 分钟至 8 小时。');
  if (start.epoch < now + 2 * 60_000 || end.epoch > now + 7 * 86_400_000) {
    throw new Error('开始至少在两分钟后，结束最迟在七天内。');
  }
  return { begins_at: start.iso, ends_at: end.iso, timezone };
}

export function practiceRequestId(): string {
  const data = crypto.getRandomValues(new Uint8Array(16));
  data[6] = ((data[6] ?? 0) & 0x0f) | 0x40;
  data[8] = ((data[8] ?? 0) & 0x3f) | 0x80;
  const hex = Array.from(data, (n) => n.toString(16).padStart(2, '0')).join('');
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
}

export function practiceTimeLabel(value: string): string {
  return value.replace('T', ' ').replace(/:00(?=(?:[+-]\d{2}:\d{2}|Z)$)/, '');
}
