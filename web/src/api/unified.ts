export interface PublishedItem {
  id: string; text: string; tool: string; source: string; line?: number;
  scope: string | string[]; section: string[];
  provenance?: Array<{ tool: string; source_label?: string; event_id?: string; candidate_id?: string }>;
}

export interface InternalWorkflow {
  id: string; title?: string; summary?: string; steps?: string[];
  scope?: string | string[]; status?: string; sources?: PublishedItem[];
  trigger?: string; exceptions?: string[]; verification?: string[];
}

export interface ObservedWorkflowRecord {
  id: string; state: 'observed'; project_id: string; tool: string; task: string; task_id: string;
  session_ids: string[]; evidence_ids: string[]; steps: string[];
  step_variants: Array<{ steps: string[]; evidence_ids: string[] }>;
  decisions: string[]; changes: string[]; verification: string[]; risks: string[]; open_questions: string[];
}

export interface UnifiedSnapshot {
  available: boolean; release_id: string | null; generated_at: string | null;
  owner_id?: string;
  coverage: { published_sources: string[]; captured_sources: string[]; unmerged_sources: string[] };
  workflow: {
    id: 'workflow'; basis: 'published_rules' | 'fused_evidence'; steps: string[]; loop_source: PublishedItem | null;
    ambiguous_loop: boolean; rule_count: number; rules: PublishedItem[];
    workflows?: InternalWorkflow[];
    records?: ObservedWorkflowRecord[];
    owner_id?: string;
  };
  memory: {
    id: 'memory'; total_count: number | null;
    scope_counts: { global: number; project: number; unknown: number };
    conflict_count: number; offset: number; page_size: number; items: PublishedItem[];
    owner_id?: string;
  };
}
