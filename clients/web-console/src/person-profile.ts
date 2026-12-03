export type SharedPersonField = 'birthday' | 'gender' | 'aliases';

export interface PersonFacts {
  birthday: string | null;
  gender: string | null;
  aliases: string[];
  use_in_private_chat: SharedPersonField[];
}
export interface ActorPerspective {
  relationship: string | null;
  impression: string | null;
  affinity: number | null;
}
export interface OrganizedPersonFields {
  name?: string;
  birthday?: string;
  gender?: string;
  aliases?: string[];
  relationship?: string;
  impression?: string;
  affinity?: number;
}
export interface NaturalPersonProfile {
  subject_id: string;
  display_name: string;
  revision: number;
  generation: number;
  facts_source: 'self' | 'owner_note' | null;
  facts_editable: boolean;
  facts: PersonFacts;
  actor_view: ActorPerspective | null;
  observed: { familiarity: number; trust: number } | null;
  auto_organize?: boolean;
  organized?: OrganizedPersonFields;
}

export interface NaturalPersonUpdate {
  revision: number;
  generation: number;
  facts?: PersonFacts;
  actor_view?: ActorPerspective;
  auto_organize?: boolean;
}
