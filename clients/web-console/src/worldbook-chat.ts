export interface WorldbookRef {
  batch_id: string;
  claim_id: string;
  revision: number;
  enabled: boolean;
}
export interface WorldbookEntry extends WorldbookRef {
  source_revision: number;
  worldline: string;
  text: string;
  keys: string[];
  awareness: 'told' | 'witnessed';
}
export interface OrdinaryWorldbook {
  window_id: string;
  target: { model_ref: string; provider: string; model: string; destination: string } | null;
  items: WorldbookEntry[];
  grants: (WorldbookRef & { expires_at: string })[];
  reason: string | null;
}
export interface WorldbookChange {
  batch_id: string;
  claim_id: string;
  expected_revision: number;
  enabled: boolean;
  source_revision?: number;
  model_ref?: string;
  expires_at?: string;
}
