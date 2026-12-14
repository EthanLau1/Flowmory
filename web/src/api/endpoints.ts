export const API_BASE = (import.meta.env.VITE_FLOWMORY_API_BASE as string | undefined) ?? '';

export const ENDPOINTS = {
  runtimeStatus: '/api/runtime/status',
  discover: '/api/tools/discover',
  resolve: '/api/tools/resolve',
  planTool: '/api/tools/plan',
  revokeWorkspace: '/api/workspaces/revoke',
  applyTool: '/api/tools/apply',
  collect: '/api/workflow/collect',
  candidates: '/api/workflow/candidates',
  reviewCandidate: (id: string) => `/api/workflow/candidates/${encodeURIComponent(id)}/review`,
  publish: '/api/unified/publish',
  contextPreview: '/api/workflow/context-preview',
  register: '/api/tools/register',
  workflowStatus: '/api/workflow/status',
  unifiedStatus: '/api/unified/status',
  unifiedProjects: '/api/unified/projects',
  unifiedRead: '/api/unified/read',
  recall: '/api/memory/recall',
  sourceView: '/api/source/view',
  releasesList: (projectId?: string) =>
    projectId ? `/api/releases/list?project_id=${encodeURIComponent(projectId)}` : '/api/releases/list',
  releasesDiff: (fromId: string, toId: string, projectId?: string) => {
    const q = new URLSearchParams({ from: fromId, to: toId });
    if (projectId) q.set('project_id', projectId);
    return `/api/releases/diff?${q.toString()}`;
  },
  releasesArchive: (projectId?: string) =>
    projectId ? `/api/releases/archive?project_id=${encodeURIComponent(projectId)}` : '/api/releases/archive',
  releasesChangeLedger: (projectId?: string) =>
    projectId ? `/api/releases/change-ledger?project_id=${encodeURIComponent(projectId)}` : '/api/releases/change-ledger',
  releasesRollbackPreview: '/api/releases/rollback/preview',
  releasesRollbackApply: '/api/releases/rollback/apply',
  releasesUnlock: '/api/releases/unlock',
  projectSyncStatus: '/api/project-sync/status',
  projectSyncPreview: '/api/project-sync/preview',
  projectSyncConfirm: '/api/project-sync/confirm',
  projectSyncRemovePreview: '/api/project-sync/remove/preview',
  projectSyncRemoveConfirm: '/api/project-sync/remove/confirm',
  autoBackupStatus: '/api/auto-backup/status',
  autoBackupPolicy: '/api/auto-backup/policy',
  autoBackupRun: '/api/auto-backup/run',
  restoreRelocateStatus: (jobId: string) =>
    `/api/restore/relocate/status?restore_job_id=${encodeURIComponent(jobId)}`,
  restoreRelocatePreview: '/api/restore/relocate/preview',
  restoreRelocateConfirm: '/api/restore/relocate/confirm',
  walletBackupConfig: '/api/web3-backup/config',
  walletBackupPackage: '/api/web3-backup/package',
  walletBackupAuthorizeUpload: '/api/web3-backup/authorize-upload',
  walletBackupPrepareRestore: '/api/web3-backup/prepare-restore',
  walletNonce: '/api/auth/wallet/nonce',
  walletVerify: '/api/auth/wallet/verify',
  localSession: '/api/auth/local',
  me: '/api/auth/me',
  logout: '/api/auth/logout',
  backupCreate: '/api/backup/create',
  backupJob: (id: string) => `/api/backup/jobs/${id}`,
  backupList: '/api/backup/list',
  backupIndexRepair: '/api/backup/index-repair',
  backupDownload: (id: string) => `/api/backup/download?backup_id=${encodeURIComponent(id)}`,
  backupRestore: '/api/backup/restore',
  vaultStatus: '/api/vault/status',
  vaultSetup: '/api/vault/setup',
  vaultUnlock: '/api/vault/unlock',
  vaultVerify: '/api/vault/verify-recovery',
  vaultLock: '/api/vault/lock',
  restorePrepare: '/api/restore/prepare',
  restoreActivate: '/api/restore/activate',
  restoreJobs: '/api/restore/jobs',
  restoreJob: (id: string) => `/api/restore/jobs/${encodeURIComponent(id)}`,
  restoreProjects: (id: string) => `/api/restore/projects?restore_job_id=${encodeURIComponent(id)}`,
  restoreVerify: '/api/restore/verify-readback',
} as const;


export interface NativeToolStatus {
  session_id?: string;
  task_completed?: boolean;
  test_exit_code?: number | null;
  readback_verified?: boolean;
  release_id?: string;
  host_surface?: string;
  app_context_verified?: boolean;
  app_result_verified?: boolean;
  historical_task_completed?: boolean;
  historical_test_exit_code?: number | null;
  evidence_status?: 'current' | 'stale' | 'invalid';
  native_callback_verified?: boolean;
  controller_test_exit_code?: number | null;
  context_delivery_method?: string;
}

export interface RuntimeStatus {
  instance_id: string;
  owner_id: string;
  data_root_id: string;
  ready?: boolean;
  demo: boolean;
  project: { id: string; name: string; path: string } | null;
  capabilities?: Record<string, boolean>;
  native_status?: { codex?: NativeToolStatus; codex_app?: NativeToolStatus; claude_code?: NativeToolStatus; [key: string]: unknown };
}

export function sameRuntime(a: RuntimeStatus | null, b: RuntimeStatus | null): boolean {
  return Boolean(a && b && a.instance_id && a.owner_id && a.data_root_id && b.ready !== false &&
    a.instance_id === b.instance_id && a.owner_id === b.owner_id && a.data_root_id === b.data_root_id);
}
