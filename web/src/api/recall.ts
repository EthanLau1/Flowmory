import { request } from './client';
import { ENDPOINTS } from './endpoints';

export interface RecallHit {
  path: string;
  score: number;
  excerpt: string;
  fact_id: string;
  state: string;
  task_id?: string;
  session_id?: string;
}

export interface RecallEvidence extends RecallHit {
  statement?: string;
  source_event_ids?: string[];
  verification?: string[];
}

export interface AvailableRecall {
  status: 'ok';
  release_id?: string;
  question: string;
  project_path: string | null;
  project_id: string | null;
  scope: string;
  coverage: string;
  hits: RecallHit[];
  notes: string[];
  packet: {
    summary: string;
    evidence: RecallEvidence[];
    conflicts: RecallEvidence[];
    missing: string[];
    warnings: string[];
  };
}

export type RecallResult = AvailableRecall | {
  status: 'paused' | 'unavailable' | 'scope_unavailable';
  reason?: string;
};

export async function recallMemory(options: {
  question: string;
  projectPath?: string;
  token: string;
  ownerOverview?: boolean;
  releaseId?: string;
  mode?: 'compact' | 'deep';
  limit?: number;
}): Promise<RecallResult> {
  const question = options.question.trim();
  if (!question) throw new Error('Enter a question to search.');
  if (!options.token) throw new Error('Unlock local access in the top bar, then return here to search.');

  const response = await request<RecallResult | Omit<AvailableRecall, 'status'>>(ENDPOINTS.recall, {
    method: 'POST',
    headers: { Authorization: `Bearer ${options.token}` },
    body: JSON.stringify({
      question,
      project_path: options.projectPath?.trim() || undefined,
      scope: options.ownerOverview ? 'owner' : undefined,
      release_id: options.releaseId,
      limit: options.limit ?? 6,
      mode: options.mode ?? 'compact',
    }),
    timeoutMs: 30_000,
  });
  if ('status' in response) return response;
  // Older local gateways did not mark a successful packet explicitly.
  if (response.packet && Array.isArray(response.hits)) return { ...response, status: 'ok' };
  return { status: 'unavailable' };
}
