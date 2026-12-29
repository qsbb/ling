export const profileSections = {
  identity: '自我认同',
  values: '价值与动机',
  interests: '兴趣与偏好',
  cognition: '认知与判断',
  temperament: '气质与情绪调节',
  relationships: '人际与边界',
  action: '行动与处事',
  expression: '沟通与表达',
};

export const profilePurposes = {
  dialogue: '对话', proactive: '主动联系', media: '刷视频', agenda: '日程',
};

export type RolePurpose = keyof typeof profilePurposes;
export type RoleAudience = 'private' | 'group' | 'background' | 'author';

export interface RoleTopic {
  name: string;
  aliases: string[];
  preference: 'like' | 'neutral' | 'avoid';
}

export interface RoleEntry {
  id: string;
  text: string;
  section: keyof typeof profileSections | null;
  kind: 'narrative' | 'preference' | 'example';
  condition: string;
  purposes: RolePurpose[];
  audience: 'shared' | 'private' | 'owner';
  topic: RoleTopic | null;
  source_id?: string | null;
  source_private?: boolean;
  replaces?: string;
}

export interface RoleProfile {
  schema_version: 1;
  entries: RoleEntry[];
  inherit_interests: boolean;
}

export interface RoleDraftSummary {
  id: string;
  display_name: string;
  persona_id: string | null;
  base_revision: number | null;
  revision: number;
  published_revision: number | null;
  updated_at: string;
}

export interface RoleSuggestion {
  entry: RoleEntry;
  support: string;
  prefill: boolean;
  rewritten?: boolean;
  evidence: { line: number; quote: string }[];
}

export interface RoleDraft extends RoleDraftSummary {
  profile: RoleProfile;
  import_state: {
    focus?: string;
    needs_focus?: boolean;
    focus_options?: string[];
    focus_parts?: Record<string, { first_line: number; last_line: number; status: string }>;
    parts?: Record<string, { first_line: number; last_line: number; status: string }>;
    candidates?: Record<string, RoleSuggestion>;
  };
}

export interface RoleVersion {
  revision: number;
  display_name: string;
  created_at: string;
  source_draft_id: string | null;
}

export interface RolePreview {
  entries: RoleEntry[];
  omitted_entry_ids?: string[];
  profile_text: string;
  decision_text?: Partial<Record<'private' | 'group_unaddressed' | 'group_mentioned', string>>;
  counts?: { filtered: number; omitted: number; expression_only: number; unmatched: number };
  waiting?: boolean;
  topics: RoleTopic[];
  reply: string;
  ranking: FeedSelection['candidates'];
}

export interface RolePublication {
  persona_id: string;
  revision: number;
}

export interface FeedSelection {
  state: string;
  persona_id: string;
  revision: number | null;
  selected_video_id?: string;
  issues?: { line: number; reason: string }[];
  receipt?: { video_id: string; excerpt: string };
  candidates: { candidate: { video_id: string; title: string }; score: number; blocked: boolean }[];
}
