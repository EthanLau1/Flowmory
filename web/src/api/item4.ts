import { request } from './client';
import { ENDPOINTS } from './endpoints';

export interface AutoBackupPolicy {
  enabled: boolean;
  interval_hours: number;
  retention_count: number;
  updated_at?: string | null;
}

export interface AutoBackupStatus {
  policy: AutoBackupPolicy;
  last_run_at: string | null;
  last_result: string;
  last_reason: string | null;
  last_backup_id: string | null;
  pruned_count: number;
  next_due_at: string | null;
  scheduled_backup_count: number;
  manual_backup_count: number;
  allowed_intervals: number[];
}

export interface AutoBackupRunResult {
  status: string;
  reason?: string;
  backup_id?: string;
  byte_size?: number;
  pruned_backups?: string[];
}

export interface RelocationProjectRow {
  source_project_id: string;
  label: string;
  status: 'pending' | 'relocated';
  mapped_path: string | null;
}

export interface RelocationStatusResponse {
  restore_job_id: string;
  projects: RelocationProjectRow[];
  pending_count: number;
  relocated_count: number;
}

export interface RelocationPreviewResponse {
  status: 'ready' | 'blocked';
  reason?: string;
  restore_job_id: string;
  source_project_id: string;
  target_path: string;
  target_name?: string;
  existing_project_id?: string;
  already_mapped?: boolean;
  writes_host_files?: boolean;
  plan_hash?: string;
  expires_at?: string;
}

export interface RelocationConfirmResponse {
  status: string;
  restore_job_id: string;
  source_project_id: string;
  target_path: string;
  writes_host_files: boolean;
  next_step: string;
}

function auth(token: string) {
  return { headers: { Authorization: `Bearer ${token}` } };
}

export function fetchAutoBackupStatus(token: string) {
  return request<AutoBackupStatus>(ENDPOINTS.autoBackupStatus, auth(token));
}

export function saveAutoBackupPolicy(
  token: string,
  policy: { enabled: boolean; interval_hours: number; retention_count: number },
) {
  return request<{ policy: AutoBackupPolicy; status: AutoBackupStatus }>(ENDPOINTS.autoBackupPolicy, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify(policy),
  });
}

export function runAutoBackupNow(token: string) {
  return request<AutoBackupRunResult>(ENDPOINTS.autoBackupRun, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ force: true }),
  });
}

export function fetchRelocationStatus(token: string, restoreJobId: string) {
  return request<RelocationStatusResponse>(ENDPOINTS.restoreRelocateStatus(restoreJobId), auth(token));
}

export function previewRelocation(
  token: string,
  payload: { restore_job_id: string; source_project_id: string; target_path: string },
) {
  return request<RelocationPreviewResponse>(ENDPOINTS.restoreRelocatePreview, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify(payload),
  });
}

export function confirmRelocation(token: string, planHash: string) {
  return request<RelocationConfirmResponse>(ENDPOINTS.restoreRelocateConfirm, {
    method: 'POST',
    ...auth(token),
    body: JSON.stringify({ plan_hash: planHash }),
  });
}
