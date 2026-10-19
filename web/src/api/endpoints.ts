export const API_BASE = (import.meta.env.VITE_FLOWMORY_API_BASE as string | undefined) ?? '';

export const ENDPOINTS = {
  runtimeStatus: '/api/runtime/status',
  discover: '/api/tools/discover',
  resolve: '/api/tools/resolve',
  plan: '/api/tools/plan',
  apply: '/api/tools/apply',
  collect: '/api/workflow/collect',
  candidates: '/api/workflow/candidates',
  reviewCandidate: (id: string) => `/api/workflow/candidates/${encodeURIComponent(id)}/review`,
  publish: '/api/unified/publish',
  contextPreview: '/api/workflow/context-preview',
  register: '/api/tools/register',
  bind: '/api/tools/bind',
  workflowStatus: '/api/workflow/status',
  unifiedStatus: '/api/unified/status',
  recall: '/api/memory/recall',
  walletNonce: '/api/auth/wallet/nonce',
  walletVerify: '/api/auth/wallet/verify',
  localSession: '/api/auth/local',
  me: '/api/auth/me',
  logout: '/api/auth/logout',
  backupCreate: '/api/backup/create',
  backupJob: (id: string) => `/api/backup/jobs/${id}`,
  backupList: '/api/backup/list',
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
  return Boolean(a?.instance_id && a.owner_id && a.data_root_id && b?.ready !== false &&
    a.instance_id === b?.instance_id && a.owner_id === b?.owner_id && a.data_root_id === b?.data_root_id);
}
