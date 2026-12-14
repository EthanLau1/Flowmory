import { request } from './client';
import { ENDPOINTS } from './endpoints';

export interface ReleaseRow {
  release_id: string;
  generated_at: string | null;
  content_sha256: string | null;
  active: boolean;
  cold_archived: boolean;
  comparable: boolean;
  workflow_count: number | null;
  memory_count: number | null;
  rollback_eligible: boolean;
  rollback_reason: string | null;
}

export interface VersionLockStatus {
  locked: boolean;
  locked_release_id?: string | null;
  rejected_release_id?: string | null;
  locked_at?: string | null;
  source_changed?: boolean;
  pending_content_sha256?: string | null;
}

export interface ReleasesListResponse {
  active_release_id: string | null;
  releases: ReleaseRow[];
  version_lock: VersionLockStatus;
}

export interface DiffEntry {
  claim_id: string;
  statement?: string;
  before?: string;
  after?: string;
  tools: string[];
}

export interface DiffBucket {
  added: DiffEntry[];
  removed: DiffEntry[];
  modified: DiffEntry[];
}

export interface ReleaseDiffResponse {
  diff_mode: 'entry_changes';
  from_release_id: string;
  to_release_id: string;
  project_id?: string | null;
  workflow: DiffBucket;
  memory: DiffBucket;
  summary?: {
    workflow: { added: number; removed: number; modified: number };
    memory: { added: number; removed: number; modified: number };
  };
}

export interface AffectedProjectRow {
  project_id: string;
  project_name?: string;
  project_path: string;
  synced_release_id: string | null;
  status: string;
}

export interface RollbackPreviewResponse {
  status: 'ready' | 'blocked';
  scope: 'whole_release';
  reason?: string;
  affected_documents?: string[];
  current_release_id: string | null;
  target_release_id: string;
  target_sha256?: string;
  entry_changes?: ReleaseDiffResponse | null;
  diff?: ReleaseDiffResponse | null;
  projects_needing_resync?: AffectedProjectRow[];
}

export interface RollbackApplyResponse {
  status: string;
  release_id: string;
  scope: 'whole_release';
  affected_documents?: string[];
  locked: boolean;
  rejected_release_id?: string | null;
  projects_needing_resync?: AffectedProjectRow[];
}

export interface ArchiveItem {
  claim_id: string;
  category: string;
  statement: string;
  reason: string;
  tool: string;
}

export interface ChangeLedgerEntry {
  timestamp: string;
  action: string;
  scope: string;
  category: string;
  before: string;
  after: string;
  reason: string;
  tools: string[];
}

function auth(token: string) {
  return { headers: { Authorization: `Bearer ${token}` } };
}

export function fetchReleases(token: string, projectId?: string) {
  return request<ReleasesListResponse>(ENDPOINTS.releasesList(projectId), auth(token));
}

export function fetchReleaseDiff(token: string, fromId: string, toId: string, projectId?: string) {
  return request<ReleaseDiffResponse>(ENDPOINTS.releasesDiff(fromId, toId, projectId), auth(token));
}

export function fetchFilteredArchive(token: string, projectId?: string) {
  return request<{ release_id: string | null; items: ArchiveItem[] }>(ENDPOINTS.releasesArchive(projectId), auth(token));
}

export function fetchFilteredChangeLedger(token: string, projectId?: string) {
  return request<{ release_id: string | null; entries: ChangeLedgerEntry[] }>(ENDPOINTS.releasesChangeLedger(projectId), auth(token));
}

export function previewRollback(token: string, targetReleaseId: string) {
  return request<RollbackPreviewResponse>(ENDPOINTS.releasesRollbackPreview, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ target_release_id: targetReleaseId }),
  });
}

export function applyRollback(
  token: string,
  targetReleaseId: string,
  expectedCurrentReleaseId: string | null,
  lock = true,
  expectedTargetSha256?: string,
) {
  return request<RollbackApplyResponse>(ENDPOINTS.releasesRollbackApply, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({
      target_release_id: targetReleaseId,
      expected_current_release_id: expectedCurrentReleaseId,
      expected_target_sha256: expectedTargetSha256,
      lock,
    }),
  });
}

export function unlockVersionLock(token: string) {
  return request<{ status: string; locked: boolean }>(ENDPOINTS.releasesUnlock, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({}),
  });
}
