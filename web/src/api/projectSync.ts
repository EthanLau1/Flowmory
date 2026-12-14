import { request } from './client';
import { ENDPOINTS } from './endpoints';

export interface SyncToolState {
  tool_id: string;
  display_name: string;
  installed: boolean;
  configured: boolean;
  pending_host_trust: boolean;
  verified_read: boolean;
  diagnostic_readback?: boolean;
  host_trust_hint: string;
}

export interface SyncProjectRow {
  project_id: string;
  project_name: string;
  project_path: string;
  synced_release_id: string | null;
  active_release_id: string | null;
  targets: string[];
  synced_at: string | null;
  status: 'not_synced' | 'up_to_date' | 'stale' | 'drifted' | 'needs_review' | 'not_approved';
  target_verified: boolean;
  verification_issues: string[];
  needs_review_reason?: string | null;
  retraction_warning: boolean;
  retraction_notice: string | null;
}

export interface ProjectSyncStatusResponse {
  active_release_id: string | null;
  projects: SyncProjectRow[];
  tools: SyncToolState[];
  allowed_targets: string[];
  default_targets: string[];
}

export interface SyncTargetPreview {
  relative_path: string;
  exists: boolean;
  before_hash: string | null;
  after_hash: string | null;
  unchanged: boolean;
  will_backup: boolean;
  managed_block_before: string;
  managed_block_after: string;
}

export interface ProjectSyncPreviewResponse {
  status: 'ready' | 'blocked';
  operation: 'sync' | 'remove';
  reason?: string;
  project_id: string;
  project_name?: string;
  release_id?: string;
  brief_bytes?: number;
  plan_hash?: string;
  expires_at?: string;
  targets?: SyncTargetPreview[];
}

export interface ProjectSyncConfirmResponse {
  status: string;
  reason?: string;
  project_id: string;
  project_path: string;
  release_id?: string;
  written_files?: string[];
  unchanged_files?: string[];
  backups_created?: string[];
  cleaned_files?: string[];
  untouched_files?: string[];
}

function auth(token: string) {
  return { headers: { Authorization: `Bearer ${token}` } };
}

export function fetchProjectSyncStatus(token: string) {
  return request<ProjectSyncStatusResponse>(ENDPOINTS.projectSyncStatus, auth(token));
}

export function previewProjectSync(token: string, projectPath: string, targets: string[]) {
  return request<ProjectSyncPreviewResponse>(ENDPOINTS.projectSyncPreview, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ project_path: projectPath, targets }),
  });
}

export function confirmProjectSync(token: string, projectPath: string, planHash: string, targets: string[]) {
  return request<ProjectSyncConfirmResponse>(ENDPOINTS.projectSyncConfirm, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ project_path: projectPath, plan_hash: planHash, targets }),
  });
}

export function previewRemoveProjectSync(token: string, projectPath: string, targets: string[]) {
  return request<ProjectSyncPreviewResponse>(ENDPOINTS.projectSyncRemovePreview, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ project_path: projectPath, targets }),
  });
}

export function confirmRemoveProjectSync(token: string, projectPath: string, planHash: string, targets: string[]) {
  return request<ProjectSyncConfirmResponse>(ENDPOINTS.projectSyncRemoveConfirm, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ project_path: projectPath, plan_hash: planHash, targets }),
  });
}
