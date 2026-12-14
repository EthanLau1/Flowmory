import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { FlowmoryApiError, request, subscribeSessionExpiry } from './api/client';
import { openSession, type Session } from './api/session';
import { PRODUCT } from './product';
import { workspaceNavigation } from './WorkspaceNavigation';
import { createEncryptedBackup } from './api/backup';
import { ENDPOINTS, sameRuntime, type RuntimeStatus } from './api/endpoints';
import UnifiedOverview from './UnifiedOverview';
import ProjectProducts from './ProjectProducts';
import RecallSearch from './RecallSearch';
import DailyRefreshStatus from './DailyRefreshStatus';
import ReleaseVersionPanel from './ReleaseVersionPanel';
import ProjectSyncPanel from './ProjectSyncPanel';
import AutoBackupCard from './AutoBackupCard';
import RestoreRelocateWizard from './RestoreRelocateWizard';
import type { WalletStagedRestore } from './api/web3Backup';
import { downloadFile, validateSnapshot, type SnapshotFile } from './api/snapshot';
import { authorizedProjects, type AuthorizedProject, type UnifiedSnapshot } from './api/unified';
import {
  translate,
  readLanguage,
  saveLanguage,
  displayMessage,
  errorMessage,
  systemText,
  stageLabel,
  type UiMessage,
  type Language,
} from './i18n';

const ProjectDecisions = lazy(() => import('./ProjectDecisions'));
const WalletBackupPanel = lazy(() => import('./WalletBackupPanel'));

interface Tool {
  tool_id: string;
  display_name: string;
  surfaces?: string[];
  discovered: boolean;
  configured?: boolean;
  coverage_status?: string;
  capture_status?: string;
  delivery_status?: string;
  status_reason?: string;
  native_consumption?: { status: string; delivered?: boolean; context_verified: boolean; task_verified: boolean };
  host_probe?: { status?: string; locator?: string };
  bound_receipt?: Record<string, unknown>;
}

interface BindingReceipt {
  project_path?: string;
  tool_id?: string;
  status?: string;
  brief_path?: string;
  written_files?: string[];
  backup_paths?: Record<string, string>;
  requires_host_trust?: boolean;
  host_trust_hint?: string;
}

interface Registration {
  input: string;
  resolved_path?: string | null;
  matched_tools: string[];
  management_status: string;
  detail: string;
  receipts?: string[];
}

interface ResolvedLocation {
  input: string;
  resolved_path?: string | null;
  kind: string;
  location_id?: string;
  matched_tools: string[];
  reason?: string;
  can_write_config?: boolean;
  management_status?: string;
}

interface RestoreProjectOption {
  source_project_id: string;
  label: string;
}

interface BackupRecord {
  backup_id: string;
  wallet: string;
  snapshot_hash: string;
  byte_size: number;
  created_at: string;
  tx_hash?: string;
  manifest?: { total_files?: number };
}

interface BackupIndex {
  status: string;
  needs_key?: { backup_id: string }[];
  replica_backups?: string[];
  skipped_packages?: number;
}

interface VaultStatus {
  initialized: boolean;
  unlocked: boolean;
  vault_id?: string;
  recovery_verified?: boolean;
  has_backup?: boolean;
}

interface StagedRestore {
  job_id: string;
  restore_job_id?: string;
  backup_id?: string;
  staged_dir: string;
  files_count: number;
  bundle_sha256: string;
  backup_index_status?: 'repair_pending';
  status: 'staged';
}

interface RestoreEffects {
  quarantined_derived_views?: string[];
  rebuilt_release_id?: string | null;
  derived_views_rebuilt?: boolean;
}

interface RestoreJobSummary extends RestoreEffects {
  restore_job_id: string;
  backup_id?: string;
  status: string;
  stage?: string;
  files_count?: number;
  files_restored?: number;
  created_at?: string;
  activated_at?: string;
}

interface RestoreJobDetail extends RestoreJobSummary {
  staged_dir?: string;
  bundle_sha256?: string;
  evidence?: {
    manual_report?: { tool_id?: string; session_id?: string; marker?: string; reported_at?: string } | null;
    native_readback?: { verified?: boolean; evidence?: Record<string, unknown> | null };
    explicit_native_trace?: { verified?: boolean; evidence?: Record<string, unknown> | null; history?: Record<string, unknown>[] };
    history?: {
      activation_receipt?: (RestoreEffects & { type?: string; backup_id?: string; activated_at?: string; files_restored?: number }) | null;
      rollback_receipt?: { type?: string; recovered_at?: string } | null;
    };
  };
}

interface Discovery {
  tools: Tool[];
  manual_inputs: Registration[];
  automation: { status?: string; core_status?: string; checked_at?: string };
  capabilities: { manual_registration: boolean; backup: boolean; restore: boolean; wallet_login: boolean };
}

const statusLabels: Record<string, string> = {
  verified_readback: '已确认工具读取了当前版本的记录',
  verified_callbacks: '已确认工具回传了记录',
  prepared_for_host: '继续工作的信息已准备，尚未确认使用',
  verified_bidirectional: '已验证双向读写',
  verified_read: '已验证读取',
  verified_write: '已验证写入',
  observed_read_only: '仅观察到读取',
  observed_read: '观察到读取',
  observed_write: '观察到写入',
  awaiting_first_event: '等待首次采集',
  observed: '已观察到活动',
  verified: '已验证',
  supported: '支持连接',
  configured: '已保存连接设置',
  channel_unavailable: '原生阅读通道不可用',
  unverified: '尚未验证',
  unsupported: '尚未支持',
  healthy: '运行正常',
  degraded: '需要处理',
  success: '运行正常',
  unknown: '尚未确认',
  missing: '缺少配置',
  not_configured: '未配置',
  pending: '待处理',
  registered: '已登记',
  discovered: '已找到工具',
  recognized_unverified: '找到了工具，尚未确认读写',
  pending_adapter: '位置已记录，暂不支持连接',
  configured_unverified: '连接设置已完成，尚未确认读写',
  partially_supported: '部分接入，待完整验证',
  passed: '验证通过',
  reported: '工具自述',
  failed: '失败',
  busy: '已有整理任务在执行',
  staged: '等待启用',
  activating: '正在启用',
  activation_uncertain: '启用状态待复核',
  rolled_back: '已回滚',
  awaiting_host_readback: '等待确认 AI 工具读取记录',
  pending_integration: '待接入',
  awaiting_host_trust: '等待宿主原生信任授权',
  ok: '运行正常',
  available: '工具可用',
  app_present: '已发现 App',
};

export default function App() {
  const [language, setLanguage] = useState<Language>(() => readLanguage('en'));
  const t = (text: string) => translate(text, language);
  const message = errorMessage;
  const display = (value: UiMessage) => displayMessage(value, language);
  const statusLabel = (value?: string) => t(statusLabels[value ?? 'unknown'] ?? '尚未确认');
  useEffect(() => { saveLanguage(language); }, [language]);

  // 3-screen navigation: 0 = Workflow & memory, 1 = Projects & tool sync, 2 = Local & Solana backup
  const [step, setStep] = useState(0);
  const [walletPanelOpen, setWalletPanelOpen] = useState(false);
  const [docTab, setDocTab] = useState<'all' | 'workflow' | 'memory'>('all');
  const [syncRefreshCounter, setSyncRefreshCounter] = useState(0);

  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [discovering, setDiscovering] = useState(false);
  const [toolError, setToolError] = useState<UiMessage>('');
  const [input, setInput] = useState('Cursor');
  const [registering, setRegistering] = useState(false);
  const [registration, setRegistration] = useState<ResolvedLocation | null>(null);
  const [manualTool, setManualTool] = useState('');
  const operationLock = useRef(false);
  const [runtime, setRuntime] = useState<RuntimeStatus | null>(null);
  const runtimeRef = useRef(runtime);
  runtimeRef.current = runtime;
  const [projectPath, setProjectPath] = useState('');
  // null is the explicitly separate owner overview. Empty or unknown paths stay in project view.
  const [recordsPath, setRecordsPath] = useState<string | null>(null);
  const discoveryRequest = useRef(0);
  const [unified, setUnified] = useState<UnifiedSnapshot | null>(null);
  const [unifiedLoading, setUnifiedLoading] = useState(true);
  const [unifiedError, setUnifiedError] = useState<UiMessage>('');
  const unifiedRequest = useRef(0);

  // Local access session (top bar) — strictly separate from Vault unlock
  const [session, setSession] = useState<Session | null>(null);
  const sessionToken = useRef<string>();
  const [ownerAccessCode, setOwnerAccessCode] = useState('');
  const [walletBusy, setWalletBusy] = useState(false);
  const [sessionError, setSessionError] = useState<UiMessage>('');

  // Backup section state (strictly separate from Restore section state!)
  const [backups, setBackups] = useState<BackupRecord[]>([]);
  const [legacyBackupIds, setLegacyBackupIds] = useState<string[]>([]);
  const [backupIndex, setBackupIndex] = useState<BackupIndex>();
  const [backupBusy, setBackupBusy] = useState(false);
  const [backupStage, setBackupStage] = useState<string>('');
  const [backupMsg, setBackupMsg] = useState<UiMessage>('');
  const [backupError, setBackupError] = useState<UiMessage>('');
  const [backupListError, setBackupListError] = useState<UiMessage>('');
  const [vaultStatus, setVaultStatus] = useState<VaultStatus | null>(null);
  const [vaultError, setVaultError] = useState<UiMessage>('');
  const vaultRequest = useRef(0);
  const [backupRecoveryCode, setBackupRecoveryCode] = useState('');
  const [generatedRecovery, setGeneratedRecovery] = useState<{ vaultId: string; code: string } | null>(null);
  const [vaultKeyHandle, setVaultKeyHandle] = useState('');
  const [vaultKeyStorage, setVaultKeyStorage] = useState('');
  const [selectedBackupForDownload, setSelectedBackupForDownload] = useState('');
  const [exportBusy, setExportBusy] = useState(false);

  // Restore section state (never wiped by Create Backup!)
  const [restoreBusy, setRestoreBusy] = useState(false);
  const [activationUncertain, setActivationUncertain] = useState('');
  const [restoreRecoveryCode, setRestoreRecoveryCode] = useState('');
  const [importedSnapshot, setImportedSnapshot] = useState<SnapshotFile | null>(null);
  const [selectedBackupForRestore, setSelectedBackupForRestore] = useState('');
  const [stagedRestore, setStagedRestore] = useState<StagedRestore | null>(null);
  const currentStagedRestore = useRef(stagedRestore);
  currentStagedRestore.current = stagedRestore;
  const [restored, setRestored] = useState(false);
  const [restoreSummary, setRestoreSummary] = useState<(RestoreEffects & { files: number; job_id: string }) | null>(null);
  const [restoreMsg, setRestoreMsg] = useState<UiMessage>('');
  const [restoreError, setRestoreError] = useState<UiMessage>('');
  const [restoreJobs, setRestoreJobs] = useState<RestoreJobSummary[]>([]);
  const [restoreJobsBusy, setRestoreJobsBusy] = useState(false);
  const [restoreJobsError, setRestoreJobsError] = useState<UiMessage>('');
  const [selectedRestoreJobId, setSelectedRestoreJobId] = useState('');
  const [restoreJobDetail, setRestoreJobDetail] = useState<RestoreJobDetail | null>(null);
  const [restoreJobDetailBusy, setRestoreJobDetailBusy] = useState(false);
  const restoreJobsRequest = useRef(0);
  const restoreJobDetailRequest = useRef(0);
  const backupsRequest = useRef(0);
  const [restoreProjects, setRestoreProjects] = useState<RestoreProjectOption[]>([]);
  const [restoreProjectsBusy, setRestoreProjectsBusy] = useState(false);
  const [restoreProjectsError, setRestoreProjectsError] = useState<UiMessage>('');

  const fileInput = useRef<HTMLInputElement>(null);
  const [connectionMode, setConnectionMode] = useState<'auto' | 'manual'>('auto');
  const [automaticTool, setAutomaticTool] = useState('');
  const [bindingBusy, setBindingBusy] = useState(false);
  const [shareWith, setShareWith] = useState('');
  const [workspaceAuthorized, setWorkspaceAuthorized] = useState('');
  const [workspaceRevoked, setWorkspaceRevoked] = useState('');
  const [revokePending, setRevokePending] = useState('');
  const bindingVersion = useRef(0);
  const renderedVersion = bindingVersion.current;
  const [bindingPlan, setBindingPlan] = useState<{
    plan_id: string;
    plan_hash: string;
    tool_id: string;
    project_id: string;
    project_path: string;
    action_b?: { files_to_write?: string[]; backups_to_create?: string[]; event?: string };
    requires_host_trust?: boolean;
    host_trust_hint?: string;
    status?: string;
  } | null>(null);
  const [bindingReceipt, setBindingReceipt] = useState<BindingReceipt | null>(null);

  function invalidateBinding() {
    setBindingPlan(null);
    setToolError('');
    return ++bindingVersion.current;
  }

  async function checkVaultStatus(token = sessionToken.current, knownVaultId?: string) {
    const requestId = ++vaultRequest.current;
    const expected = runtimeRef.current;
    const current = () => requestId === vaultRequest.current && token === sessionToken.current
      && sameRuntime(expected, runtimeRef.current);
    setVaultError('');
    try {
      const res = await request<VaultStatus>(ENDPOINTS.vaultStatus, token ? {
        headers: { Authorization: `Bearer ${token}` },
      } : undefined);
      if (!current()) return;
      if (knownVaultId && res.vault_id !== knownVaultId) {
        throw new Error('The vault status does not match the just-confirmed vault. Reload its status before starting another operation.');
      }
      setVaultStatus(res);
    } catch (error) {
      if (current()) {
        if (!knownVaultId) {
          setVaultStatus(null);
          setVaultKeyHandle('');
          setVaultKeyStorage('');
        }
        setVaultError(message(error));
      }
    }
  }

  function clearBackend() {
    invalidateBinding();
    setBindingReceipt(null);
    setProjectPath('');
    setRecordsPath(previous => (previous === null ? null : ''));
    setRuntime(null);
    runtimeRef.current = null;
    setDiscovery(null);
    setUnified(null);
    ++unifiedRequest.current;
    setUnifiedLoading(false);
    ++restoreJobsRequest.current;
    ++restoreJobDetailRequest.current;
    ++backupsRequest.current;
    setRegistration(null);
    setManualTool('');
    setAutomaticTool('');
    setSession(null);
    sessionToken.current = undefined;
    ++vaultRequest.current;
    setVaultError('');
    setOwnerAccessCode('');
    setBackups([]);
    setLegacyBackupIds([]);
    setBackupIndex(undefined);
    setWorkspaceAuthorized('');
    setWorkspaceRevoked('');
    setShareWith('');
    setRevokePending('');
    setSelectedBackupForDownload('');
    setSelectedBackupForRestore('');
    setVaultStatus(null);
    setVaultKeyHandle('');
    setVaultKeyStorage('');
    setStagedRestore(null);
    setImportedSnapshot(null);
    setActivationUncertain('');
    setRestored(false);
    setRestoreSummary(null);
    setRestoreJobs([]);
    setRestoreJobsBusy(false);
    setRestoreJobsError('');
    setSelectedRestoreJobId('');
    setRestoreJobDetail(null);
    setRestoreJobDetailBusy(false);
    setRestoreProjects([]);
    setRestoreProjectsBusy(false);
    setRestoreProjectsError('');
    setGeneratedRecovery(null);
    setBackupRecoveryCode('');
    setRestoreRecoveryCode('');
    setBackupMsg('');
    setBackupError('');
    setBackupListError('');
    setRestoreMsg('');
    setRestoreError('');
    setSessionError('');
  }

  async function checkRuntime(connectionVersion?: number) {
    if (connectionVersion !== undefined && connectionVersion !== bindingVersion.current) return;
    const expected = runtime;
    try {
      const current = await request<RuntimeStatus>(ENDPOINTS.runtimeStatus);
      if (!sameRuntime(runtime, current)) throw new Error('运行身份发生变化，请重新识别。');
      return current;
    } catch (error) {
      if (sameRuntime(expected, runtimeRef.current)
          && (connectionVersion === undefined || connectionVersion === bindingVersion.current)) {
        clearBackend();
        setToolError(message(error));
        setUnifiedError(message(error));
      }
      throw error;
    }
  }

  async function loadUnified(offset = 0, tokenOverride?: string | null) {
    if (!runtime || discovering) return;
    const requestId = ++unifiedRequest.current;
    const activeToken = tokenOverride === undefined ? session?.token : (tokenOverride || undefined);
    setUnifiedLoading(true);
    setUnifiedError('');
    try {
      await checkRuntime();
      const result = await request<UnifiedSnapshot>(
        `${ENDPOINTS.unifiedStatus}?offset=${offset}`,
        activeToken ? { headers: { Authorization: `Bearer ${activeToken}` } } : undefined,
      );
      await checkRuntime();
      if (requestId === unifiedRequest.current) {
        if (runtime && result.owner_id && result.owner_id !== runtime.owner_id) {
          throw new Error('运行身份发生变化，请重新识别。');
        }
        if (offset > 0 && unified?.release_id && unified.release_id !== result.release_id) {
          void loadUnified(0, activeToken);
          return;
        }
        setUnified(result);
      }
    } catch (error) {
      if (requestId === unifiedRequest.current) {
        setUnified(null);
        setUnifiedError(message(error));
      }
    } finally {
      if (requestId === unifiedRequest.current) setUnifiedLoading(false);
    }
  }

  async function discover(tokenOverride?: string | null): Promise<RuntimeStatus | null> {
    invalidateBinding();
    const requestId = ++discoveryRequest.current;
    const snapshotRequestId = ++unifiedRequest.current;
    const activeToken = tokenOverride === undefined ? session?.token : (tokenOverride || undefined);
    setDiscovering(true);
    setToolError('');
    setUnifiedLoading(true);
    try {
      const current = await request<RuntimeStatus>(ENDPOINTS.runtimeStatus);
      if (!sameRuntime(current, current)) throw new Error('运行身份尚未就绪。');
      if (requestId !== discoveryRequest.current) return null;
      const identityChanged = runtimeRef.current && !sameRuntime(runtimeRef.current, current);
      if (identityChanged) clearBackend();
      runtimeRef.current = current;
      setRuntime(current);
      setProjectPath(previous => (identityChanged ? current.project?.path || '' : previous || current.project?.path || ''));
      const options = activeToken && !identityChanged ? { headers: { Authorization: `Bearer ${activeToken}` } } : undefined;
      function isCurrent() {
        return requestId === discoveryRequest.current && (!options || activeToken === sessionToken.current)
          && sameRuntime(current, runtimeRef.current);
      }
      const currentSnapshotRequest = identityChanged ? ++unifiedRequest.current : snapshotRequestId;
      async function readForCurrent<T>(endpoint: string) {
        const result = await request<T>(endpoint, options);
        const verified = await request<RuntimeStatus>(ENDPOINTS.runtimeStatus);
        if (isCurrent() && !sameRuntime(current, verified)) {
          clearBackend();
          setToolError('运行身份发生变化，请重新识别。');
          setUnifiedError('运行身份发生变化，请重新识别。');
          throw new Error('运行身份发生变化，请重新识别。');
        }
        return result;
      }
      const tools = readForCurrent<Discovery>(ENDPOINTS.discover).then(value => {
        if (isCurrent()) setDiscovery(value);
      }).catch(error => {
        if (isCurrent()) {
          setDiscovery(null);
          setToolError(message(error));
        }
      }).finally(() => { if (isCurrent()) setDiscovering(false); });
      const snapshot = readForCurrent<UnifiedSnapshot>(ENDPOINTS.unifiedStatus).then(value => {
        if (isCurrent() && currentSnapshotRequest === unifiedRequest.current) {
          if (value.owner_id && value.owner_id !== current.owner_id) throw new Error('运行身份发生变化，请重新识别。');
          setUnified(value);
          setUnifiedError('');
        }
      }).catch(error => {
        if (isCurrent() && currentSnapshotRequest === unifiedRequest.current) {
          setUnified(null);
          setUnifiedError(message(error));
        }
      }).finally(() => {
        if (isCurrent() && currentSnapshotRequest === unifiedRequest.current) setUnifiedLoading(false);
      });
      await Promise.allSettled([tools, snapshot, checkVaultStatus()]);
      return isCurrent() ? current : null;
    } catch (error) {
      if (requestId === discoveryRequest.current) {
        clearBackend();
        setToolError(message(error));
        setUnifiedError(message(error));
      }
      return null;
    } finally {
      if (requestId === discoveryRequest.current) {
        setDiscovering(false);
        if (snapshotRequestId === unifiedRequest.current || !runtimeRef.current) setUnifiedLoading(false);
      }
    }
  }

  useEffect(() => { void discover(); }, []);

  async function register(event: React.FormEvent) {
    event.preventDefault();
    if (!session || !input.trim() || !backendReady || operationLock.current || renderedVersion !== bindingVersion.current) return;
    const headers = { Authorization: `Bearer ${session.token}` };
    const version = invalidateBinding();
    operationLock.current = true;
    setRegistering(true);
    setRegistration(null);
    try {
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      const resolved = await request<ResolvedLocation>(ENDPOINTS.resolve, {
        method: 'POST',
        headers,
        body: JSON.stringify({ input: input.trim() }),
      });
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      const registered = await request<Registration>(ENDPOINTS.register, {
        method: 'POST',
        headers,
        body: JSON.stringify({ input: input.trim() }),
      });
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      setRegistration({ ...resolved, management_status: registered.management_status });
      setDiscovery(previous =>
        previous
          ? { ...previous, manual_inputs: [...previous.manual_inputs.filter(item => item.input !== registered.input), registered] }
          : previous,
      );
      setManualTool(resolved.matched_tools.length === 1 ? resolved.matched_tools[0] : '');
      if (resolved.kind === 'project' && resolved.can_write_config && resolved.resolved_path) {
        setProjectPath(resolved.resolved_path);
        if (connectionMode === 'manual') setRecordsPath(resolved.resolved_path);
      }
    } catch (error) {
      if (version === bindingVersion.current) setToolError(message(error));
    } finally {
      setRegistering(false);
      operationLock.current = false;
    }
  }

  function cancelRestoreJobRead() {
    ++restoreJobsRequest.current;
    ++restoreJobDetailRequest.current;
    setRestoreJobsBusy(false);
    setRestoreJobDetailBusy(false);
    setRestoreProjectsBusy(false);
  }

  async function loadRestoreProjects(jobId: string, token: string, requestId: number) {
    setRestoreProjectsBusy(true);
    setRestoreProjectsError('');
    try {
      await checkRuntime();
      const result = await request<{ restore_job_id: string; projects: RestoreProjectOption[] }>(
        ENDPOINTS.restoreProjects(jobId),
        { headers: { Authorization: `Bearer ${token}` } },
      );
      await checkRuntime();
      if (requestId !== restoreJobDetailRequest.current) return;
      if (result.restore_job_id !== jobId || !Array.isArray(result.projects)) {
        throw new Error('Restored project identities could not be verified.');
      }
      setRestoreProjects(result.projects);
    } catch (error) {
      if (requestId !== restoreJobDetailRequest.current) return;
      setRestoreProjects([]);
      setRestoreProjectsError(message(error));
    } finally {
      if (requestId === restoreJobDetailRequest.current) setRestoreProjectsBusy(false);
    }
  }

  async function loadRestoreJob(jobId: string, token: string, preserveActivation = false) {
    const requestId = ++restoreJobDetailRequest.current;
    setRestoreJobDetail(null);
    setRestoreJobDetailBusy(true);
    setStagedRestore(null);
    if (!preserveActivation) {
      setRestored(false);
      setRestoreSummary(null);
    }
    setRestoreProjects([]);
    setRestoreProjectsBusy(false);
    setRestoreProjectsError('');
    try {
      await checkRuntime();
      const result = await request<RestoreJobDetail>(ENDPOINTS.restoreJob(jobId), {
        headers: { Authorization: `Bearer ${token}` },
      });
      await checkRuntime();
      if (result.restore_job_id !== jobId || !result.evidence) throw new Error('恢复作业证据记录不完整。');
      if (requestId !== restoreJobDetailRequest.current) return;
      setRestoreJobDetail(result);
      if (result.status === 'staged' || result.status === 'awaiting_host_readback'
          || result.status === 'rolled_back' || result.stage === 'rolled_back') {
        setActivationUncertain(current => current === jobId ? '' : current);
      }
      if (result.status === 'staged') {
        const filesCount = result.files_count ?? 0;
        const bundleSha = result.bundle_sha256 || '';
        const shaShort = bundleSha.slice(0, 12) || '—';
        setStagedRestore({
          job_id: jobId,
          restore_job_id: jobId,
          backup_id: result.backup_id,
          status: 'staged',
          staged_dir: result.staged_dir || '',
          files_count: filesCount,
          bundle_sha256: bundleSha,
        });
        if (result.backup_id) {
          setImportedSnapshot(previous => (previous && previous.backup_id !== result.backup_id ? null : previous));
        }
        setRestoreMsg({
          zh: `备份检查通过（${result.backup_id || jobId}）：已在临时位置检查 ${filesCount} 个文件（SHA-256: ${shaShort}…），现有记录未改变。请查看结果，再点击“确认恢复”。`,
          en: `Backup check passed (${result.backup_id || jobId}): ${filesCount} files checked in a temporary location (SHA-256: ${shaShort}…). Existing records are unchanged. Review the results, then select “Confirm restore”.`,
        });
      } else if (result.status === 'awaiting_host_readback') {
        const receipt = result.evidence.history?.activation_receipt;
        const files = result.files_restored ?? receipt?.files_restored ?? 0;
        setRestored(true);
        setRestoreSummary({
          files,
          job_id: jobId,
          quarantined_derived_views: result.quarantined_derived_views ?? receipt?.quarantined_derived_views,
          rebuilt_release_id: result.rebuilt_release_id ?? receipt?.rebuilt_release_id,
          derived_views_rebuilt: result.derived_views_rebuilt ?? receipt?.derived_views_rebuilt,
        });
        await loadRestoreProjects(jobId, token, requestId);
      } else {
        setRestored(false);
        setRestoreSummary(null);
      }
      return result;
    } catch (error) {
      if (requestId === restoreJobDetailRequest.current) {
        setRestoreJobDetail(null);
        if (!preserveActivation) {
          setRestored(false);
          setRestoreSummary(null);
        }
        setRestoreJobsError(message(error));
      }
    } finally {
      if (requestId === restoreJobDetailRequest.current) setRestoreJobDetailBusy(false);
    }
  }

  async function loadRestoreJobs(token: string, preferredJobId = selectedRestoreJobId, preserveActivation = false) {
    const requestId = ++restoreJobsRequest.current;
    setRestoreJobsBusy(true);
    setRestoreJobsError('');
    try {
      await checkRuntime();
      const result = await request<{ jobs: RestoreJobSummary[]; skipped_jobs?: number }>(ENDPOINTS.restoreJobs, {
        headers: { Authorization: `Bearer ${token}` },
      });
      await checkRuntime();
      if (!Array.isArray(result.jobs) || result.jobs.some(job => !job.restore_job_id || typeof job.status !== 'string')) {
        throw new Error('恢复作业列表格式无效。');
      }
      if (requestId !== restoreJobsRequest.current) return;
      setRestoreJobs(result.jobs);
      if (result.skipped_jobs && result.skipped_jobs > 0) {
        setRestoreJobsError({
          zh: `已跳过 ${result.skipped_jobs} 条不可读的历史作业。`,
          en: `Skipped ${result.skipped_jobs} unreadable historical jobs.`,
        });
      }
      const selected = result.jobs.some(job => job.restore_job_id === preferredJobId)
        ? preferredJobId
        : result.jobs[0]?.restore_job_id || '';
      if (selected) {
        setSelectedRestoreJobId(selected);
        await loadRestoreJob(selected, token, preserveActivation);
      } else if (!preserveActivation) {
        setSelectedRestoreJobId('');
        setRestoreJobDetail(null);
        setRestoreProjects([]);
        setRestoreProjectsBusy(false);
        setRestoreProjectsError('');
        setStagedRestore(null);
        setRestored(false);
        setRestoreSummary(null);
      }
    } catch (error) {
      if (requestId === restoreJobsRequest.current) {
        setRestoreJobs([]);
        setRestoreJobsError(message(error));
      }
    } finally {
      if (requestId === restoreJobsRequest.current) setRestoreJobsBusy(false);
    }
  }

  async function loadBackups(token: string) {
    const requestId = ++backupsRequest.current;
    setBackupListError('');
    try {
      const result = await request<BackupRecord[] | {
        backups: BackupRecord[];
        index: BackupIndex;
      }>(
        ENDPOINTS.backupList + '?include_index_status=1', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (requestId !== backupsRequest.current) return;
      const list = Array.isArray(result) ? result : result.backups;
      const legacyIds = Array.isArray(result) ? [] : result.index.needs_key?.map(row => row.backup_id) ?? [];
      const restoreIds = [...list.map(row => row.backup_id), ...legacyIds];
      setBackupIndex(Array.isArray(result) ? undefined : result.index);
      setBackups(list || []);
      setLegacyBackupIds(legacyIds);
      setSelectedBackupForDownload(previous => (list?.some(record => record.backup_id === previous) ? previous : list?.[0]?.backup_id || ''));
      setSelectedBackupForRestore(previous => restoreIds.includes(previous) ? previous : restoreIds[0] || '');
    } catch (err) {
      if (requestId !== backupsRequest.current) return;
      setBackups([]);
      setLegacyBackupIds([]);
      setBackupIndex(undefined);
      setBackupListError(message(err));
      throw err;
    }
  }

  async function login() {
    if (!backendReady || operationLock.current) return;
    operationLock.current = true;
    setWalletBusy(true);
    setSessionError('');
    try {
      await checkRuntime();
      const sess = await openSession(ownerAccessCode.trim());
      setOwnerAccessCode('');
      await checkRuntime();
      sessionToken.current = sess.token;
      setSession(sess);
      void Promise.allSettled([
        loadBackups(sess.token),
        loadRestoreJobs(sess.token),
        discover(sess.token),
      ]);
    } catch (error) {
      setSessionError(message(error));
    } finally {
      setWalletBusy(false);
      operationLock.current = false;
    }
  }

  async function repairBackupIndex() {
    if (!session || operationLock.current) return;
    operationLock.current = true;
    setBackupBusy(true);
    setBackupError('');
    try {
      await checkRuntime();
      await request(ENDPOINTS.backupIndexRepair, {
        method: 'POST', headers: { Authorization: `Bearer ${session.token}` }, body: '{}',
      });
      await loadBackups(session.token);
    } catch (error) {
      setBackupError(message(error));
    } finally {
      setBackupBusy(false);
      operationLock.current = false;
    }
  }

  function clearLocalAccess() {
    sessionToken.current = undefined;
    invalidateBinding();
    setBindingReceipt(null);
    ++vaultRequest.current;
    ++discoveryRequest.current;
    setDiscovering(false);
    ++unifiedRequest.current;
    setUnifiedLoading(false);
    setUnified(null);
    setDiscovery(null);
    ++restoreJobsRequest.current;
    ++restoreJobDetailRequest.current;
    ++backupsRequest.current;
    setSession(null);
    setBackups([]);
    setLegacyBackupIds([]);
    setBackupIndex(undefined);
    setWorkspaceAuthorized('');
    setWorkspaceRevoked('');
    setShareWith('');
    setRevokePending('');
    setSelectedBackupForDownload('');
    setSelectedBackupForRestore('');
    setImportedSnapshot(null);
    setStagedRestore(null);
    setActivationUncertain('');
    setRestored(false);
    setRestoreSummary(null);
    setRestoreJobs([]);
    setRestoreJobsBusy(false);
    setRestoreJobsError('');
    setSelectedRestoreJobId('');
    setRestoreJobDetail(null);
    setRestoreJobDetailBusy(false);
    setRestoreProjects([]);
    setRestoreProjectsBusy(false);
    setRestoreProjectsError('');
    setBackupRecoveryCode('');
    setRestoreRecoveryCode('');
    setGeneratedRecovery(null);
    setVaultStatus(null);
    setVaultError('');
    setVaultKeyHandle('');
    setVaultKeyStorage('');
    setBackupMsg('');
    setBackupError('');
    setBackupListError('');
    setRestoreMsg('');
    setRestoreError('');
  }

  useEffect(() => {
    if (!session) return;
    function expire(token: string) {
      if (token !== sessionToken.current) return;
      clearLocalAccess();
      setSessionError({ zh: '本机会话已过期，请重新解锁。', en: 'Local access has expired. Unlock to continue.' });
    }
    const unsubscribe = subscribeSessionExpiry(expire);
    const timer = session.expiresAt !== undefined
      ? setTimeout(() => expire(session.token), Math.max(0, session.expiresAt - Date.now())) : undefined;
    return () => {
      unsubscribe();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [session]);

  async function logout(refresh = true) {
    if (!session || operationLock.current) return;
    const tokenToRevoke = session.token;
    const keyHandleToLock = vaultKeyHandle;
    operationLock.current = true;
    setWalletBusy(true);
    setSessionError('');
    clearLocalAccess();
    try {
      try {
        if (keyHandleToLock) {
          await request(ENDPOINTS.vaultLock, {
            method: 'POST',
            headers: { Authorization: `Bearer ${tokenToRevoke}` },
            body: JSON.stringify({ key_handle: keyHandleToLock }),
          });
        }
      } finally {
        await request(ENDPOINTS.logout, {
          method: 'POST',
          headers: { Authorization: `Bearer ${tokenToRevoke}` },
        });
      }
    } catch (error) {
      const detail = message(error);
      setSessionError({
        zh: `本地已退出；服务端会话撤销失败：${displayMessage(detail, 'zh')}`,
        en: `Logged out locally; server session revocation failed: ${displayMessage(detail, 'en')}`,
      });
    } finally {
      setWalletBusy(false);
      operationLock.current = false;
      if (refresh) void discover(null);
    }
  }

  async function handleVaultSetup() {
    if (!session || operationLock.current) return;
    operationLock.current = true;
    setWalletBusy(true);
    setBackupError('');
    try {
      await checkRuntime();
      const res = await request<{ status: string; recovery_code: string; vault_id: string }>(ENDPOINTS.vaultSetup, {
        method: 'POST',
        headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({}),
      });
      if (session.token !== sessionToken.current) return;
      await checkRuntime();
      if (session.token !== sessionToken.current) return;
      if (!res.vault_id || !res.recovery_code) throw new Error('The vault setup receipt is incomplete.');
      const knownStatus = { initialized: true, unlocked: false, vault_id: res.vault_id, recovery_verified: false };
      setGeneratedRecovery({ vaultId: res.vault_id, code: res.recovery_code });
      setVaultStatus(knownStatus);
      setBackupRecoveryCode('');
      setVaultKeyHandle('');
      setVaultKeyStorage('');
      setBackupMsg('Vault created. Save the recovery code offline, then enter it to verify.');
      await checkVaultStatus(session.token, res.vault_id);
    } catch (error) {
      if (session.token !== sessionToken.current) return;
      if (error instanceof FlowmoryApiError && error.code === 'E_VAULT_EXISTS') {
        setBackupError({ zh: '保险库已经初始化。请用已保存的恢复码解锁。', en: 'Backup protection is already set up. Unlock it with the recovery code you saved.' });
        await checkVaultStatus(session.token);
      } else {
        setBackupError(message(error));
      }
    } finally {
      setWalletBusy(false);
      operationLock.current = false;
    }
  }

  async function handleVaultUnlock() {
    const vaultId = generatedRecovery?.vaultId ?? vaultStatus?.vault_id;
    if (!session || !vaultId || !backupRecoveryCode.trim() || operationLock.current) return;
    operationLock.current = true;
    setWalletBusy(true);
    setBackupError('');
    try {
      await checkRuntime();
      const needsFirstTimeVerify = vaultStatus?.recovery_verified === false || Boolean(generatedRecovery);
      if (needsFirstTimeVerify) {
        await request(ENDPOINTS.vaultVerify, {
          method: 'POST',
          headers: { Authorization: `Bearer ${session.token}` },
          body: JSON.stringify({ vault_id: vaultId, recovery_code: backupRecoveryCode.trim() }),
        });
        if (session.token !== sessionToken.current) return;
      }
      const unlocked = await request<{ vault_id: string; key_handle: string; key_storage?: string }>(ENDPOINTS.vaultUnlock, {
        method: 'POST',
        headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({ vault_id: vaultId, recovery_code: backupRecoveryCode.trim() }),
      });
      if (!unlocked.key_handle || unlocked.vault_id !== vaultId) throw new Error('The vault did not return a valid unlock handle for the selected vault.');
      await checkRuntime();
      if (session.token !== sessionToken.current) return;
      setVaultKeyHandle(unlocked.key_handle);
      setVaultKeyStorage(unlocked.key_storage ?? '');
      const knownStatus = { initialized: true, unlocked: true, vault_id: vaultId, recovery_verified: true };
      setVaultStatus(knownStatus);
      setBackupMsg({ zh: '保险库已解锁，可以创建加密备份。', en: 'Vault unlocked. You can now create an encrypted backup.' });
      setBackupRecoveryCode('');
      setGeneratedRecovery(null);
      await checkVaultStatus(session.token, vaultId);
    } catch (error) {
      setVaultKeyHandle('');
      setVaultKeyStorage('');
      setBackupError(message(error));
    } finally {
      setWalletBusy(false);
      operationLock.current = false;
    }
  }

  async function handleCreateBackup() {
    if (!session || !backendReady || operationLock.current) return;
    operationLock.current = true;
    // IMPORTANT: Creating a backup NEVER clears stagedRestore, importedSnapshot, or restore section state!
    setBackupBusy(true);
    setBackupError('');
    setBackupMsg('');
    setBackupStage('queued');
    try {
      await checkRuntime();
      const finalRecord = await createEncryptedBackup(
        session.token,
        vaultStatus?.vault_id || '',
        vaultKeyHandle,
        stage => { if (session.token === sessionToken.current) setBackupStage(stage); },
      );
      await checkRuntime();
      if (session.token !== sessionToken.current) return;
      setSelectedBackupForDownload(finalRecord.backup_id);
      setBackupMsg({
        zh: `加密备份已保存在本机。请下载备份文件并另行保管。编号: ${finalRecord.backup_id}（${finalRecord.byte_size} 字节，${finalRecord.manifest?.total_files ?? 0} 个文件，SHA-256: ${finalRecord.snapshot_hash.slice(0, 12)}…）`,
        en: `Encrypted backup saved on this computer. Download the backup file and keep it elsewhere. ID: ${finalRecord.backup_id} (${finalRecord.byte_size} bytes, ${finalRecord.manifest?.total_files ?? 0} files, SHA-256: ${finalRecord.snapshot_hash.slice(0, 12)}…)`,
      });
      await loadBackups(session.token);
      await checkVaultStatus();
    } catch (error) {
      setBackupError(message(error));
    } finally {
      setBackupBusy(false);
      setBackupStage('');
      operationLock.current = false;
    }
  }

  function showStagedRestore(res: StagedRestore, targetId: string) {
    if (!res.job_id || res.status !== 'staged') throw new Error('Restore preparation has not passed verification.');
    const confirmedBackupId = res.backup_id || targetId;
    const confirmedFiles = res.files_count ?? 0;
    const confirmedSha = res.bundle_sha256 || '';
    setStagedRestore({
      ...res,
      backup_id: confirmedBackupId,
      files_count: confirmedFiles,
      bundle_sha256: confirmedSha,
    });
    const shaShort = confirmedSha.slice(0, 12) || '—';
    setRestoreMsg({
      zh: `备份检查通过（${confirmedBackupId}）：已在临时位置检查 ${confirmedFiles} 个文件（SHA-256: ${shaShort}…），现有记录未改变。请查看结果，再点击“确认恢复”。`,
      en: `Backup check passed (${confirmedBackupId}): ${confirmedFiles} files checked in a temporary location (SHA-256: ${shaShort}…). Existing records are unchanged. Review the results, then select “Confirm restore”.`,
    });
  }

  async function acceptWalletRestore(job: WalletStagedRestore) {
    if (!session || operationLock.current || currentStagedRestore.current) throw new Error('Finish the current restore operation, then select the staged wallet backup in restore history.');
    operationLock.current = true;
    try {
      await checkRuntime();
      if (session.token !== sessionToken.current) return;
      cancelRestoreJobRead();
      setImportedSnapshot(null);
      setRestored(false);
      setRestoreSummary(null);
      setRestoreProjects([]);
      setRestoreProjectsError('');
      setRestoreJobDetail(null);
      setSelectedRestoreJobId('');
      setRestoreRecoveryCode('');
      setRestoreError('');
      showStagedRestore({ ...job, staged_dir: job.staged_dir ?? '' }, job.backup_id);
    } finally {
      operationLock.current = false;
    }
  }

  async function handlePrepareRestore(backupId?: string) {
    if (!session || !backendReady || activationUncertain || restoreReadBusy || operationLock.current) return;
    operationLock.current = true;
    setStagedRestore(null);
    setRestored(false);
    setRestoreSummary(null);
    setRestoreProjects([]);
    setRestoreProjectsBusy(false);
    setRestoreProjectsError('');
    setRestoreBusy(true);
    setRestoreError('');
    setRestoreMsg('');
    try {
      await checkRuntime();
      const targetId = importedSnapshot?.backup_id || backupId || selectedBackupForRestore || restoreBackupIds[0];
      if (!targetId) throw new Error('未找到可用备份，请先创建一次备份。');
      const res = await request<StagedRestore>(ENDPOINTS.restorePrepare, {
        method: 'POST',
        timeoutMs: 60_000,
        headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({
          backup_id: targetId,
          recovery_code: restoreRecoveryCode.trim() || undefined,
          key_handle: restoreRecoveryCode.trim() ? undefined : vaultKeyHandle || undefined,
          encrypted_payload_b64: importedSnapshot?.encrypted_payload_b64,
        }),
      });
      await checkRuntime();
      if (session.token !== sessionToken.current) return;
      showStagedRestore(res, targetId);
    } catch (error) {
      setRestoreError(message(error));
    } finally {
      setRestoreBusy(false);
      operationLock.current = false;
    }
  }

  async function handleActivateRestore() {
    if (!session || !stagedRestore || activationUncertain === stagedRestore.job_id || restoreReadBusy || operationLock.current) return;
    const { token } = session;
    const jobId = stagedRestore.job_id;
    let submitted = false;
    operationLock.current = true;
    setRestoreBusy(true);
    setRestoreError('');
    setRestoreMsg('');
    try {
      await checkRuntime();
      submitted = true;
      const res = await request<RestoreEffects & {
        status: string;
        files_restored: number;
        tools_rebound: string[];
      }>(ENDPOINTS.restoreActivate, {
        method: 'POST',
        timeoutMs: 60_000,
        headers: { Authorization: `Bearer ${token}` },
        body: JSON.stringify({
          job_id: jobId,
          restore_job_id: jobId,
          approved: true,
        }),
      });
      if (res.status !== 'awaiting_host_readback') throw new Error('Restore activation has not been confirmed.');
      if (token !== sessionToken.current) return;
      setRestoreMsg({
        zh: `数据已启用，宿主读取待验证。已还原 ${res.files_restored} 个工作记录与设置文件。`,
        en: `Data activated; host readback pending verification. ${res.files_restored} record and settings files restored.`,
      });
      setStagedRestore(null);
      setBackups([]);
      setSelectedBackupForDownload('');
      setSelectedBackupForRestore('');
      setVaultKeyHandle('');
      setVaultKeyStorage('');
      setGeneratedRecovery(null);
      setBackupRecoveryCode('');
      setRestoreRecoveryCode('');
      setRestored(true);
      setRestoreSummary({
        files: res.files_restored,
        job_id: jobId,
        quarantined_derived_views: res.quarantined_derived_views,
        rebuilt_release_id: res.rebuilt_release_id,
        derived_views_rebuilt: res.derived_views_rebuilt,
      });
      const refreshed = await discover();
      if (!sameRuntime(runtime, refreshed)) {
        throw new Error('Restore activated, but the workspace could not be verified after refresh. Reconnect before continuing.');
      }
      await Promise.allSettled([
        loadBackups(token),
        loadRestoreJobs(token, jobId, true),
      ]);
    } catch (error) {
      if (submitted && token === sessionToken.current) {
        setActivationUncertain(jobId);
        setSelectedRestoreJobId(jobId);
        const detail = await loadRestoreJob(jobId, token);
        if (token !== sessionToken.current || detail?.status === 'awaiting_host_readback') return;
        if (!detail || !['staged', 'rolled_back'].includes(detail.status) && detail.stage !== 'rolled_back') {
          setRestoreError({
            zh: '恢复提交结果待核对。请在恢复记录中刷新同一作业。',
            en: 'The restore result is uncertain. Refresh the same job in restore history.',
          });
          return;
        }
      }
      setRestoreError(message(error));
    } finally {
      setRestoreBusy(false);
      operationLock.current = false;
    }
  }

  async function exportBackup() {
    if (!session || !backups.length || operationLock.current) return;
    operationLock.current = true;
    setExportBusy(true);
    setBackupError('');
    try {
      await checkRuntime();
      const file = await request<SnapshotFile>(ENDPOINTS.backupDownload(selectedBackupForDownload || backups[0].backup_id), {
        headers: { Authorization: `Bearer ${session.token}` },
        timeoutMs: 60_000,
      });
      await checkRuntime();
      await validateSnapshot(file);
      if (session.token !== sessionToken.current) return;
      downloadFile(JSON.stringify(file, null, 2), PRODUCT.snapshotFilename, 'application/json');
    } catch (error) {
      setBackupError(message(error));
    } finally {
      setExportBusy(false);
      operationLock.current = false;
    }
  }

  async function importBackup(file?: File) {
    if (!file || operationLock.current) return;
    operationLock.current = true;
    setExportBusy(true);
    cancelRestoreJobRead();
    setStagedRestore(null);
    setRestored(false);
    setRestoreSummary(null);
    if (restoreJobDetail?.status === 'staged') {
      setSelectedRestoreJobId('');
      setRestoreJobDetail(null);
    }
    setImportedSnapshot(null);
    setRestoreError('');
    setRestoreMsg('');
    try {
      if (file.size > 24 * 1024 * 1024) throw new Error('Snapshot exceeds 24 MB.');
      const snapshot = await validateSnapshot(JSON.parse(await file.text()));
      setImportedSnapshot(snapshot);
      setRestoreRecoveryCode('');
      setRestoreMsg('Imported encrypted file. Enter your separately saved recovery code.');
    } catch (error) {
      setRestoreError(message(error));
    } finally {
      setExportBusy(false);
      operationLock.current = false;
      if (fileInput.current) fileInput.current.value = '';
    }
  }

  const detected = discovery?.tools.filter(tool => tool.discovered || ['available', 'app_present'].includes(tool.host_probe?.status ?? '')) ?? [];
  const backendReady = Boolean(runtime);
  const runtimeIdentity = runtime ? JSON.stringify([runtime.instance_id, runtime.owner_id, runtime.data_root_id]) : undefined;
  const recordsToken = backendReady ? session?.token : undefined;
  const authenticatedRuntimeKey = JSON.stringify([runtimeIdentity, recordsToken]);
  const releaseId = !unifiedError && unified?.available && unified.owner_id === runtime?.owner_id ? unified.release_id : null;
  const [projectRefresh, setProjectRefresh] = useState(0);
  const [decisionNotice, setDecisionNotice] = useState<{ scope: string; text: string }>();
  const directoryContext = (step === 0 || step === 1 || step === 2) && recordsToken && runtimeIdentity
    ? JSON.stringify([recordsToken, runtimeIdentity, releaseId, projectRefresh])
    : '';
  const [directory, setDirectory] = useState<{ context: string; projects: AuthorizedProject[] | null } | null>(null);
  useEffect(() => {
    let current = true;
    setDirectory(null);
    if (directoryContext && recordsToken) {
      authorizedProjects(recordsToken).then(projects => {
        if (current) setDirectory({ context: directoryContext, projects });
      }).catch(() => {
        if (current) setDirectory({ context: directoryContext, projects: null });
      });
    }
    return () => { current = false; };
  }, [directoryContext, recordsToken]);

  const currentDirectory = directoryContext && directory?.context === directoryContext ? directory : null;
  const projects = currentDirectory?.projects ?? [];
  const selectedProject = projects.find(project => project.project_path === recordsPath);
  const decisionScope = JSON.stringify([authenticatedRuntimeKey, recordsPath, selectedProject?.project_id]);
  const readContext = JSON.stringify([directoryContext, recordsPath, selectedProject?.project_id]);
  const recallPath = recordsPath ?? undefined;
  const recallSearch = (
    <RecallSearch
      key={JSON.stringify([backendReady, session?.token, recallPath, runtimeIdentity, releaseId, readContext])}
      enabled={backendReady && Boolean(session)}
      token={session?.token}
      projectPath={recallPath}
      ownerOverview={recordsPath === null}
      releaseId={releaseId ?? undefined}
      requiredProjectId={recordsPath === null ? undefined : selectedProject?.project_id ?? null}
      language={language}
    />
  );

  const selectionBusy = discovering || walletBusy || backupBusy || restoreBusy || exportBusy || restoreProjectsBusy || restoreJobsBusy || restoreJobDetailBusy;
  const managementBusy = selectionBusy || registering || bindingBusy;
  const walletOperationBusy = walletBusy || backupBusy || restoreBusy || exportBusy;
  const restoreReadBusy = restoreProjectsBusy || restoreJobsBusy || restoreJobDetailBusy;
  const stagedSavedBackup = backups.find(backup => backup.backup_id === stagedRestore?.backup_id);
  const restoreBackupIds = [...backups.map(backup => backup.backup_id), ...legacyBackupIds];
  const quarantinedViewCount = restoreSummary?.quarantined_derived_views?.length ?? 0;

  const titles = [
    display({ zh: '工作流与记忆体', en: 'Workflow & memory' }),
    display({ zh: '项目与工具同步', en: 'Projects & tool sync' }),
    display({ zh: '本地与 Solana 备份', en: 'Local & Solana backup' }),
  ];
  const subtitles = [
    display({ zh: '双文档、版本对比与整版回退', en: 'Dual docs, diffs & rollback' }),
    display({ zh: '工具接入与三步同步闸门', en: 'Tool binding & 3-step sync' }),
    display({ zh: '本地快照与 Devnet 恢复', en: 'Local snapshots & Devnet recovery' }),
  ];
  const captions = [
    display({ zh: '查看严格分离的工作流与记忆体主文档，按条目对比变动并安全回退整版发布。', en: 'Inspect separate workflow and memory documents, compare entry changes, and safely roll back whole releases.' }),
    display({ zh: '定位工具、显式授权项目，并通过“预览 → 确认”安全同步或受控撤回项目文件。', en: 'Locate tools, authorize projects, and run Preview -> Confirm sync or controlled remove.' }),
    display({ zh: '本地文件支持离线恢复。小型加密快照可选 Solana Devnet。', en: 'Recover a local file offline or use Solana Devnet for small encrypted snapshots.' }),
  ];

  const selectedTool = connectionMode === 'auto'
    ? (detected.some(tool => tool.tool_id === automaticTool) ? automaticTool : '')
    : (registration ? manualTool : '');

  async function authorizeWorkspace(sharing: boolean) {
    if (!session || !backendReady || !projectPath.trim() || operationLock.current) return;
    const version = invalidateBinding();
    setWorkspaceAuthorized('');
    setWorkspaceRevoked('');
    setRevokePending('');
    operationLock.current = true;
    setBindingBusy(true);
    try {
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      const project = await request<AuthorizedProject>('/api/workspaces/authorize', {
        method: 'POST',
        headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({
          project_path: projectPath.trim(),
          ...(sharing ? { share_with: shareWith.trim() } : {}),
        }),
      });
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      setProjectPath(project.project_path);
      setRecordsPath(project.project_path);
      setWorkspaceAuthorized(project.project_path);
      setShareWith('');
      setProjectRefresh(value => value + 1);
      setSyncRefreshCounter(value => value + 1);
    } catch (error) {
      if (version === bindingVersion.current) setToolError(message(error));
    } finally {
      setBindingBusy(false);
      operationLock.current = false;
    }
  }

  async function revokeWorkspace(path: string) {
    if (!session || session.kind !== 'local' || path !== projectPath.trim() || operationLock.current) return;
    const { token } = session;
    operationLock.current = true;
    setBindingBusy(true);
    invalidateBinding();
    try {
      await checkRuntime();
      const revoked = await request<{ status: string; project_path: string }>(ENDPOINTS.revokeWorkspace, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}` },
        body: JSON.stringify({ project_path: path, confirm: true }),
      });
      if (token !== sessionToken.current) return;
      if (revoked.project_path !== path || !['revoked', 'already_revoked'].includes(revoked.status)) {
        throw new Error('Cannot confirm the collection status for this workspace.');
      }
      setRevokePending('');
      setWorkspaceAuthorized('');
      setWorkspaceRevoked(path);
      setRecordsPath(previous => previous === path ? '' : previous);
      setUnified(null);
      setProjectRefresh(value => value + 1);
      setSyncRefreshCounter(value => value + 1);
      await loadUnified(0, token);
    } catch (error) {
      if (token === sessionToken.current) setToolError(message(error));
    } finally {
      setBindingBusy(false);
      operationLock.current = false;
    }
  }

  async function previewDualBinding(perPrompt = false) {
    if (!session || !backendReady || !selectedTool || !projectPath.trim() || operationLock.current || renderedVersion !== bindingVersion.current) return;
    const version = invalidateBinding();
    operationLock.current = true;
    setBindingBusy(true);
    try {
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      const plan = await request<NonNullable<typeof bindingPlan>>(ENDPOINTS.planTool, {
        method: 'POST',
        ...(session?.token ? { headers: { Authorization: `Bearer ${session.token}` } } : {}),
        body: JSON.stringify({
          tool_id: selectedTool,
          project_path: projectPath.trim(),
          ...(perPrompt ? { per_prompt: true } : {}),
          location_id: connectionMode === 'manual' ? registration?.location_id || '' : '',
        }),
      });
      if (perPrompt && plan.action_b?.event !== 'UserPromptSubmit') {
        throw new Error(display({ zh: '当前服务未生成按任务读取的计划。', en: 'The service did not prepare per-prompt reading.' }));
      }
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      setBindingPlan(plan);
    } catch (error) {
      if (version === bindingVersion.current) setToolError(message(error));
    } finally {
      setBindingBusy(false);
      operationLock.current = false;
    }
  }

  async function confirmDualBinding() {
    if (!session || !backendReady || !bindingPlan?.plan_hash || operationLock.current || renderedVersion !== bindingVersion.current) return;
    const version = invalidateBinding();
    const { token } = session;
    const { project_path, tool_id, plan_hash } = bindingPlan;
    operationLock.current = true;
    setBindingBusy(true);
    try {
      await checkRuntime(version);
      if (version !== bindingVersion.current) return;
      const receipt = await request<NonNullable<typeof bindingReceipt>>(ENDPOINTS.applyTool, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}` },
        body: JSON.stringify({ plan_hash }),
      });
      await checkRuntime();
      if (token !== sessionToken.current) return;
      setBindingReceipt({ ...receipt, project_path, tool_id });
      await discover(token);
      setSyncRefreshCounter(n => n + 1);
    } catch (error) {
      if (version === bindingVersion.current) setToolError(message(error));
    } finally {
      setBindingBusy(false);
      operationLock.current = false;
    }
  }

  function selectConnectionMode(mode: 'auto' | 'manual') {
    if (mode === connectionMode) return;
    invalidateBinding();
    setConnectionMode(mode);
  }

  useEffect(() => {
    document.querySelectorAll?.('.unified-details').forEach(detail => { (detail as HTMLDetailsElement).open = false; });
  }, [step]);

  const heading = (title: string, sub: string, badge: string) => (
    <>
      <div className="headline"><h1>{title}</h1><span className="badge">{badge}</span></div>
      <p className="sub">{sub}</p>
    </>
  );

  function nativeReading(tool?: Tool) {
    const evidence = tool?.native_consumption;
    const status = evidence?.status || 'unverified';
    const label = Object.prototype.hasOwnProperty.call(statusLabels, status) ? statusLabel(status) : status;
    return (
      <>
        <small data-native-consumption-status={status}>{t('Current automatic reading')} · {label}</small>
        {evidence && (
          <small>
            {typeof evidence.delivered === 'boolean' && <>{t(evidence.delivered ? '已交付正文' : '未交付正文')} · </>}
            {t('会话读回')} · {statusLabel(evidence.context_verified ? 'verified' : 'unverified')}
            {' · '}{t('任务使用')} · {statusLabel(evidence.task_verified ? 'verified' : 'unverified')}
          </small>
        )}
      </>
    );
  }

  const recoveryDownload = (
    <a href={`/${PRODUCT.recoveryFilename}`} download={PRODUCT.recoveryFilename}>{t('Download offline recovery tool')}</a>
  );

  const languageSwitch = (
    <button
      id="language-toggle"
      className="language-toggle"
      type="button"
      onClick={() => setLanguage(language === 'en' ? 'zh' : 'en')}
      aria-label={language === 'en' ? '切换为中文' : 'Switch to English'}
      title={language === 'en' ? '切换为中文' : 'Switch to English'}
    >
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
        <circle cx="12" cy="12" r="9" />
        <ellipse cx="12" cy="12" rx="4" ry="9" />
        <path d="M3 12h18M5 7h14M5 17h14" />
      </svg>
      <span>{language === 'en' ? '中文' : 'EN'}</span>
    </button>
  );

  const localAccessTopBar = (
    <div className="top-actions" data-local-access={session ? 'unlocked' : 'locked'}>
      <span className="badge" id="local-access-status">
        {display(session
          ? { zh: '本机访问：已解锁', en: 'Local access: unlocked' }
          : { zh: '本机访问：未解锁', en: 'Local access: locked' })}
      </span>
      {!session && (
        <label>
          {display({ zh: '所有者访问码', en: 'Owner access code' })}
          <input id="local-access-code" type="password" autoComplete="off" disabled={!backendReady || walletBusy}
            value={ownerAccessCode} onChange={event => setOwnerAccessCode(event.target.value)}
            title={display({ zh: '复制 Flowmory 启动终端所示文件中的访问码', en: 'Copy the code from the file shown in the Flowmory terminal' })} />
        </label>
      )}
      <button
        id="connect"
        type="button"
        onClick={() => void (session ? logout() : login())}
        disabled={!backendReady || walletOperationBusy || (!session && !ownerAccessCode.trim())}
      >
        {walletBusy
          ? t('Please wait…')
          : session
            ? t('Lock local access')
            : t('Unlock local access')}
      </button>
      {languageSwitch}
    </div>
  );

  const collectionScope = (
    <div className="connection-setup" aria-label={t('Project scope')}>
      <h2>{t('Project scope')}</h2>
      <label htmlFor="binding-project">{t('Project folder')}</label>
      <input
        id="binding-project"
        value={projectPath}
        disabled={!backendReady || selectionBusy}
        onChange={event => {
          invalidateBinding();
          setRevokePending('');
          setWorkspaceAuthorized('');
          setProjectPath(event.target.value);
          setRecordsPath(event.target.value);
        }}
      />
      <p className="small-copy">
        {display({
          zh: '先授权 Flowmory 采集此目录。工具连接需要另外预览并确认。',
          en: 'Authorize Flowmory to collect this folder. Preview and confirm tool configuration separately.',
        })}
      </p>
      <div className="demo-actions">
        <button type="button" disabled={!session || !backendReady || managementBusy || !projectPath.trim()} onClick={() => void authorizeWorkspace(false)}>
          {display({ zh: '授权独立采集', en: 'Authorize independent collection' })}
        </button>
        <button
          id="preview-dual-binding"
          type="button"
          className="button-secondary"
          disabled={!session || !backendReady || managementBusy || !selectedTool || !projectPath.trim()}
          onClick={() => void previewDualBinding()}
        >
          {display({ zh: '预览工具连接', en: 'Preview tool connection' })}
        </button>
        {selectedTool === 'claude-code' && <button type="button" className="button-secondary"
          disabled={!session || !backendReady || managementBusy || !projectPath.trim()}
          onClick={() => void previewDualBinding(true)}>
          {display({ zh: '预览按任务读取', en: 'Preview per-prompt reading' })}
        </button>}
      </div>
      {workspaceAuthorized === projectPath && workspaceAuthorized && (
        <p role="status">{display({ zh: '该工作区的采集已授权。', en: 'Collection authorized for this workspace.' })}</p>
      )}
      {workspaceRevoked && <p role="status">{display({ zh: `已停止采集：${workspaceRevoked}`, en: `Collection stopped: ${workspaceRevoked}` })}</p>}
      {session?.kind === 'local' && (workspaceAuthorized === projectPath.trim() && workspaceAuthorized
        || projects.some(project => project.project_path === projectPath.trim())) && (
        revokePending === projectPath.trim() ? <div className="notice">
          <p>{display({
            zh: `停止采集 ${revokePending} 并撤销该路径未来的发布读取权限。若要由 Flowmory 清理同步区块，请先取消，在项目同步中用“预览撤回”确认移除，再停止采集。`,
            en: `Stop collecting ${revokePending} and revoke future reads for this path. For Flowmory-assisted cleanup, cancel, use Preview remove in Project sync and confirm, then stop collection.`,
          })}</p>
          <button type="button" disabled={managementBusy} onClick={() => void revokeWorkspace(revokePending)}>
            {display({ zh: '确认停止采集', en: 'Confirm stop collection' })}
          </button>
          <button type="button" disabled={managementBusy} onClick={() => setRevokePending('')}>{t('Cancel')}</button>
        </div> : <button type="button" disabled={managementBusy} onClick={() => setRevokePending(projectPath.trim())}>
          {display({ zh: '停止此工作区采集', en: 'Stop collecting this workspace' })}
        </button>
      )}
      <details>
        <summary>{display({ zh: '与同仓库工作区共享', en: 'Share with another workspace of this repository' })}</summary>
        <label htmlFor="workspace-share-with">{display({ zh: '已授权的另一个工作区路径', en: 'Other authorized workspace path' })}</label>
        <input id="workspace-share-with" value={shareWith} disabled={!session || managementBusy}
          onChange={event => setShareWith(event.target.value)} />
        <p>{display({ zh: '确认后，两个工作区会共享今后采集的工作流和记忆。', en: 'Confirmation shares subsequently collected workflow and memory between these workspaces.' })}</p>
        <button type="button" disabled={!session || !backendReady || managementBusy || !projectPath.trim() || !shareWith.trim()}
          onClick={() => void authorizeWorkspace(true)}>
          {display({ zh: '确认共享采集', en: 'Confirm shared collection' })}
        </button>
      </details>
      {bindingPlan && (
        <div className="demo-evidence" id="binding-plan-preview">
          <strong>{display({ zh: `待确认计划（${bindingPlan.tool_id}）`, en: `Pending plan (${bindingPlan.tool_id})` })}</strong>
          <p className="path-text">{t('Project folder')} · {bindingPlan.project_path}</p>
          {bindingPlan.action_b?.event === 'SessionStart' && <p>{display({
            zh: '会话启动时读取项目简报，不按每次提示重新排序。',
            en: 'Reads the project brief at session start without reordering it for each prompt.',
          })}</p>}
          {bindingPlan.action_b?.event === 'UserPromptSubmit' && <p>{display({
            zh: '每次提交提示时在本机匹配工作阶段。此入口不保存提示内容，只向已授权的工作区提供简报。',
            en: 'This hook matches each prompt locally without saving it. Only authorized workspaces receive a brief.',
          })}</p>}
          <p className="small-copy">
            {display({
              zh: `动作 B（宿主只读入口）：增量写入 ${(bindingPlan.action_b?.files_to_write || []).join(', ')}${bindingPlan.action_b?.backups_to_create?.length ? `（自动创建 .before 备份：${bindingPlan.action_b.backups_to_create.join(', ')}）` : ''}`,
              en: `Action B (Host read-only entry): incrementally write ${(bindingPlan.action_b?.files_to_write || []).join(', ')}${bindingPlan.action_b?.backups_to_create?.length ? ` (.before backup: ${bindingPlan.action_b.backups_to_create.join(', ')})` : ''}`,
            })}
          </p>
          {bindingPlan.requires_host_trust && (
            <p className="notice">{display({ zh: `宿主信任门禁：${bindingPlan.host_trust_hint || ''}`, en: `Host trust gate: ${bindingPlan.host_trust_hint || ''}` })}</p>
          )}
          <button
            id="confirm-dual-binding"
            type="button"
            className="button-primary"
            disabled={!backendReady || managementBusy}
            onClick={() => void confirmDualBinding()}
          >
            {display({ zh: '确认工具连接', en: 'Confirm tool connection' })}
          </button>
        </div>
      )}
      {bindingReceipt && (
        <div className="notice success" id="binding-receipt" role="status">
          <strong>{statusLabel(bindingReceipt.status)}</strong>
          <p className="path-text">{bindingReceipt.tool_id} · {bindingReceipt.project_path}</p>
          <p className="small-copy">
            {display({
              zh: `只读简报：${bindingReceipt.brief_path || '—'} · 已写入：${(bindingReceipt.written_files || []).join(', ') || '无'}`,
              en: `Read-only brief: ${bindingReceipt.brief_path || '—'} · Written: ${(bindingReceipt.written_files || []).join(', ') || 'none'}`,
            })}
          </p>
          {bindingReceipt.status === 'awaiting_host_trust' && bindingReceipt.host_trust_hint && <p>{bindingReceipt.host_trust_hint}</p>}
        </div>
      )}
      <details className="advanced">
        <summary>{t('Project & service details')}</summary>
        <p className="small-copy">
          {runtime
            ? `${t(runtime.demo ? 'Isolated workspace' : 'Local workspace')} · ${runtime.instance_id} · ${runtime.data_root_id}`
            : t('Cannot connect to Flowmory on this computer. Make sure it is running. Actions are currently unavailable.')}
        </p>
      </details>
    </div>
  );

  return (
    <>
      <main className="shell" data-workspace-shell="connected">
        <header className="top">
          <div className="brand">
            <div className="mark" aria-hidden="true">{t('F')}</div>
            <div>
              <strong>{t('Flowmory')}</strong>
              <small>{t('Pick up where you left off, across AI tools.')}</small>
            </div>
          </div>
          {localAccessTopBar}
        </header>
        {sessionError && <div className="notice error-message" role="alert">{display(sessionError)}</div>}

        <div className="stage">
          <aside className="sidebar">
            <p className="eyebrow">{t('CONNECTED WORKSPACE')}</p>
            {workspaceNavigation({
              items: titles.map((label, index) => ({ label, hint: subtitles[index] })),
              currentStep: step,
              onSelect: setStep,
              label: t('功能导航'),
            })}
            <div className="sidebar-note">{t('Your tools change.')}<br />{t('Your context stays.')}</div>
          </aside>

          <div className="content" id="content" aria-label={t('Workspace functionality')}>
            {/* Screen 1: Workflow & Memory + Version Rollback */}
            <section id="step-0" hidden={step !== 0} aria-label={titles[0]}>
              {heading(
                display({ zh: '工作流与记忆体', en: 'My workflow & memory' }),
                display({ zh: '严格分离展示两份主文档，保留来源、项目范围与整版回退保护。', en: 'View separate workflow and memory master documents with provenance, project scope, and whole-release rollback.' }),
                '01 / RECORDS',
              )}

              <div className="connection-methods" role="tablist" aria-label={display({ zh: '主文档视图切换', en: 'Master document view' })}>
                <button type="button" role="tab" aria-selected={docTab === 'all'} onClick={() => setDocTab('all')}>
                  {display({ zh: '双文档总览', en: 'Both documents' })}
                </button>
                <button type="button" role="tab" aria-selected={docTab === 'workflow'} onClick={() => setDocTab('workflow')}>
                  {display({ zh: '工作流主文档', en: 'Workflow document' })}
                </button>
                <button type="button" role="tab" aria-selected={docTab === 'memory'} onClick={() => setDocTab('memory')}>
                  {display({ zh: '记忆体主文档', en: 'Memory document' })}
                </button>
              </div>

              <label htmlFor="records-project">{t('查看范围')}</label>
              <select
                id="records-project"
                value={recordsPath ?? 'owner'}
                onChange={event => {
                  const path = event.target.value;
                  setRecordsPath(path === 'owner' ? null : path);
                }}
              >
                <option value="owner">{t('所有项目总览')}</option>
                {recordsPath !== null && !selectedProject && <option value={recordsPath}>{recordsPath || t('请选择已授权项目')}</option>}
                {projects.map(project => <option key={project.project_path} value={project.project_path}>{project.project_path}</option>)}
              </select>
              {recordsPath === null && !recordsToken && (
                <p className="small-copy">{display({ zh: '请在顶栏解锁本机访问以筛选已授权项目。', en: 'Unlock local access in the top bar to filter by authorized project.' })}</p>
              )}
              {currentDirectory?.projects === null && <p role="alert">{t('无法加载已授权项目目录。')}</p>}

              <div data-doc-tab={docTab}>
                {recordsPath === null ? (
                  <UnifiedOverview
                    language={language}
                    snapshot={unified}
                    loading={unifiedLoading}
                    error={display(unifiedError)}
                    onPage={offset => void loadUnified(offset)}
                    active={step === 0}
                    documentTab={docTab}
                    token={recordsToken}
                    runtimeIdentity={runtimeIdentity}
                  />
                ) : (
                  <section aria-label={t('项目工作流与记忆')}>
                    {decisionNotice?.scope === decisionScope && <p role="status">{decisionNotice.text}</p>}
                    {selectedProject && recordsToken && session?.kind === 'local' && (
                      <Suspense fallback={null}>
                        <ProjectDecisions key={readContext + authenticatedRuntimeKey} token={recordsToken}
                          pid={selectedProject.project_id} zh={language === 'zh'}
                          refresh={text => {
                            setDecisionNotice({ scope: decisionScope, text });
                            setProjectRefresh(n => n + 1);
                            void loadUnified();
                          }} />
                      </Suspense>
                    )}
                    {selectedProject && recordsToken && releaseId ? (
                      <ProjectProducts
                        key={readContext}
                        projectPath={selectedProject.project_path}
                        projectId={selectedProject.project_id}
                        releaseId={releaseId}
                        token={recordsToken}
                        language={language}
                        documentTab={docTab}
                      />
                    ) : (
                      <p role="status">
                        {!recordsToken
                          ? t('请先解锁本机访问以读取项目文档。')
                          : !currentDirectory
                            ? t('正在加载项目…')
                            : !selectedProject
                              ? t('当前目录没有可核验的授权项目。')
                              : t('当前没有可读取的发布版本。')}
                      </p>
                    )}
                    {recallSearch}
                  </section>
                )}
              </div>

              {(recordsPath !== null || currentDirectory?.projects === null) && (
                <button
                  type="button"
                  disabled={!backendReady || unifiedLoading}
                  onClick={() => {
                    setProjectRefresh(n => n + 1);
                    void loadUnified();
                  }}
                >
                  {t('刷新项目')}
                </button>
              )}

              {recordsPath === null && recallSearch}

              <ReleaseVersionPanel
                key={JSON.stringify([authenticatedRuntimeKey, recordsPath, selectedProject?.project_id])}
                language={language}
                token={recordsPath === null || selectedProject ? recordsToken : undefined}
                projectId={selectedProject?.project_id}
                activeReleaseId={releaseId}
                onRollbackApplied={() => {
                  void loadUnified(0);
                  setSyncRefreshCounter(n => n + 1);
                }}
              />

              {recordsPath === null && (
                <DailyRefreshStatus
                  key={JSON.stringify([session?.token, runtime?.instance_id, runtime?.owner_id, runtime?.data_root_id])}
                  language={language}
                  token={backendReady ? session?.token : undefined}
                  runtimeIdentity={runtime ? JSON.stringify([runtime.instance_id, runtime.owner_id, runtime.data_root_id]) : undefined}
                />
              )}
            </section>

            {/* Screen 2: Projects & Tool Sync */}
            <section id="step-1" hidden={step !== 1} aria-label={titles[1]}>
              {heading(
                display({ zh: '项目与工具同步', en: 'Projects & tool sync' }),
                display({ zh: '自动发现或手动定位工具、显式授权项目，并通过三步安全闸门同步或受控撤回。', en: 'Discover or manually locate tools, authorize projects, and run the 3-step sync and remove safety gate.' }),
                '02 / SYNC',
              )}

              <div className="connection-methods" role="group" aria-label={t('Connection method')}>
                <button type="button" aria-pressed={connectionMode === 'auto'} aria-controls="tool-auto" disabled={selectionBusy} onClick={() => selectConnectionMode('auto')}>
                  {t('Find automatically')}
                </button>
                <button type="button" aria-pressed={connectionMode === 'manual'} aria-controls="tool-manual" disabled={selectionBusy} onClick={() => selectConnectionMode('manual')}>
                  {t('Add manually')}
                </button>
              </div>

              <div id="tool-auto" hidden={connectionMode !== 'auto'}>
                <p className="small-copy">{t('Look for supported tools on this computer and select the one you want to connect.')}</p>
                <div className="toolbar">
                  <span>
                    <span className="dot inline-dot" />
                    {discovering
                      ? t('Checking local tools…')
                      : discovery
                        ? `${detected.length} ${t('tools discovered in the local workspace')}`
                        : runtime
                          ? display({ zh: '工具发现当前不可用', en: 'Tool discovery is currently unavailable' })
                          : t('Cannot connect to Flowmory on this computer')}
                  </span>
                  <button id="scan" className="primary" disabled={managementBusy || walletOperationBusy} onClick={() => { void discover(); }}>
                    {discovering ? t('Scanning…') : t('Find tools')}
                  </button>
                </div>
                <div id="tool-list">
                  {discovering ? (
                    <div className="empty">{t('Looking for supported AI tools…')}<div className="scan-bar"><div /></div></div>
                  ) : !detected.length ? (
                    <div className="empty">{t('AI tools on this computer')}<br /><br />{t('Find your tools, then choose a project to connect.')}</div>
                  ) : (
                    detected.map(tool => (
                      <div className="row" key={tool.tool_id}>
                        <div className="tool-icon">{tool.display_name.slice(0, 2)}</div>
                        <div className="tool-copy">
                          <strong>{tool.display_name}</strong>
                          <small>{t('Found on this computer')}</small>
                          {nativeReading(tool)}
                        </div>
                        <span className="badge">{statusLabel(tool.coverage_status || 'discovered')}</span>
                        <button
                          type="button"
                          aria-label={`${t('Select tool')}: ${tool.display_name}`}
                          aria-pressed={automaticTool === tool.tool_id}
                          disabled={!backendReady || selectionBusy}
                          onClick={() => {
                            if (automaticTool !== tool.tool_id) invalidateBinding();
                            setAutomaticTool(tool.tool_id);
                            document.getElementById?.('binding-project')?.focus();
                          }}
                        >
                          {automaticTool === tool.tool_id ? t('Selected') : t('Select')}
                        </button>
                      </div>
                    ))
                  )}
                </div>
                <div className="notice" id="native-channel-status">
                  {t('Discovering a source does not verify native automatic reading.')} {t('查找工具时不会安装 Hook 或修改配置。')}
                </div>
                <details className="advanced">
                  <summary>{t('Tool connection details')}</summary>
                  <p className="small-copy">{t('Automation:')} {statusLabel(discovery?.automation.status || discovery?.automation.core_status)}</p>
                  {detected.map(tool => (
                    <div className="detail" key={tool.tool_id}>
                      <strong>{tool.display_name}</strong>
                      <small className="path-text">{tool.host_probe?.locator || t('Known local configuration')}</small>
                      <p>{t('Location:')} {statusLabel(tool.host_probe?.status || 'discovered')} · {t('Configuration:')} {statusLabel(tool.configured ? 'configured_unverified' : 'not_configured')}</p>
                      <p className="small-copy">{display({ zh: '历史接入观测，不代表当前自动阅读已验收。', en: 'Historical integration observations do not verify current automatic reading.' })}</p>
                      <p>{t('Work record collection:')} {statusLabel(tool.capture_status)} · {t('Information for continuing work:')} {statusLabel(tool.delivery_status)}</p>
                      {tool.status_reason && <p>{systemText(tool.status_reason, language)}</p>}
                    </div>
                  ))}
                </details>
                <button type="button" className="connection-fallback" disabled={selectionBusy} onClick={() => selectConnectionMode('manual')}>
                  {t('Tool not found? Add it manually')}
                </button>
              </div>

              <div id="tool-manual" hidden={connectionMode !== 'manual'}>
                <p className="small-copy">{t('Enter a tool name or its location to check whether it can be connected.')}</p>
                <form id="manual-form" className="form" onSubmit={event => void register(event)}>
                  <input
                    id="tool-input"
                    aria-label={t('App name or local path')}
                    placeholder={t('App name or local path, e.g. Cursor')}
                    value={input}
                    maxLength={2048}
                    required
                    disabled={!backendReady || selectionBusy}
                    onChange={event => {
                      invalidateBinding();
                      setInput(event.target.value);
                      setRegistration(null);
                      setManualTool('');
                    }}
                  />
                  <button id="register-tool" className="primary" type="submit" disabled={!session || !backendReady || managementBusy || !input.trim()}>
                    {registering ? t('Registering…') : t('Save tool location')}
                  </button>
                </form>
                <p className="sub">{t('Example: Cursor · /Applications/Cursor.app')}</p>
                <div id="manual-result">
                  {registration ? (
                    <>
                      <div className="row">
                        <div className="tool-icon">{registration.input.slice(0, 2)}</div>
                        <div className="tool-copy">
                          <strong>{registration.input}</strong>
                          <small>{registration.resolved_path || systemText(registration.reason || 'Registered input', language)}</small>
                          {manualTool && nativeReading(discovery?.tools.find(tool => tool.tool_id === manualTool))}
                        </div>
                        <span className="badge">
                          {registration.management_status === 'pending_adapter' || !registration.matched_tools.length
                            ? t('Location saved · connection not yet supported')
                            : t('Location saved · connection supported')}
                        </span>
                      </div>
                      {registration.management_status === 'pending_adapter' && <p className="small-copy">{display({
                        zh: '该位置已登记，等待配套适配器。项目采集和工具入口可在下方另行管理。',
                        en: 'The saved location is waiting for an adapter. Manage workspace collection and tool entry separately below.',
                      })}</p>}
                      <div className="manual-tool-choice">
                        <label htmlFor="manual-tool">{t('Choose the matching AI tool')}</label>
                        <select
                          id="manual-tool"
                          value={manualTool}
                          disabled={!backendReady || selectionBusy}
                          onChange={event => {
                            invalidateBinding();
                            setManualTool(event.target.value);
                          }}
                        >
                          <option value="">{t('Choose a tool')}</option>
                          {discovery?.tools.map(tool => <option key={tool.tool_id} value={tool.tool_id}>{tool.display_name}</option>)}
                        </select>
                      </div>
                    </>
                  ) : null}
                </div>
                <div className="notice">{t('This saves a source location inside Flowmory. Tool configuration is not modified.')}</div>
                {!!discovery?.manual_inputs.length && (
                  <details className="advanced">
                    <summary>{t('Saved tool locations')} ({discovery.manual_inputs.length})</summary>
                    {discovery.manual_inputs.map((item, index) => (
                      <div className="detail" key={`${item.input}-${index}`}>
                        <strong>{item.input}</strong>
                        <small>{statusLabel(item.management_status)} · {systemText(item.detail, language)}</small>
                      </div>
                    ))}
                  </details>
                )}
              </div>

              {collectionScope}
              {toolError && <div className="notice error-message" role="alert">{display(toolError)}</div>}

              <ProjectSyncPanel
                key={authenticatedRuntimeKey}
                language={language}
                token={recordsToken}
                refreshTrigger={syncRefreshCounter}
              />
            </section>

            {/* Screen 3: Local Encrypted Backup & Restore (Merged with strictly independent states) */}
            <section id="step-2" hidden={step !== 2} aria-label={titles[2]}>
              {heading(
                display({ zh: '备份与恢复', en: 'Backup & restore' }),
                display({ zh: '本地备份无需钱包。Solana Devnet 仅用于演示，请使用合成数据。', en: 'Local backup works without a wallet. Use synthetic data only on Solana Devnet.' }),
                '03 / VAULT',
              )}

              <details className="advanced" onToggle={event => setWalletPanelOpen(event.currentTarget.open)}>
                <summary>{display({ zh: 'Solana Devnet · 钱包备份与恢复', en: 'Solana Devnet · Wallet backup & restore' })}</summary>
                <ol className="small-copy">
                  <li>{display({ zh: '本机用钱包签名和独立恢复码加密快照。完整密文包超过 32 KiB 时请用本地备份。', en: 'Encrypt locally using a wallet signature and a separate recovery code. Use local backup if the encrypted package exceeds 32 KiB.' })}</li>
                  <li>{display({ zh: '核对费用与押金后签名上传。链上程序核对分片和摘要，钱包地址与密文公开。', en: 'Review fees and deposit before signing. The program checks chunks and digest. Wallet address and ciphertext are public.' })}</li>
                  <li>{display({ zh: '用原钱包和恢复码在本地恢复，确认前先检查暂存内容。Devnet 可能重置，请另存本地备份。', en: 'Recover locally with the original wallet and code. Inspect staged files before activation. Keep a local backup in case Devnet resets.' })}</li>
                </ol>
                {step === 2 && walletPanelOpen && (recordsToken && runtimeIdentity ? (
                  <Suspense fallback={<p role="status">{display({ zh: '正在打开钱包备份…', en: 'Opening wallet backup…' })}</p>}>
                    <WalletBackupPanel projects={projects} initialProject={selectedProject} key={authenticatedRuntimeKey + readContext} language={language} token={recordsToken} workspace={runtimeIdentity}
                      restoreBlocked={walletOperationBusy || restoreReadBusy || Boolean(stagedRestore)}
                      checkRuntime={checkRuntime} onStaged={acceptWalletRestore} />
                  </Suspense>
                ) : <p>{display({ zh: '请先在顶栏解锁本机访问。', en: 'Unlock local access in the top bar first.' })}</p>)}
              </details>

              {/* Upper Section: Vault Unlock & Create Encrypted Backup */}
              <div data-section="backup">
                {vaultError && <div>
                  <p role="alert">{display(vaultError)}</p>
                  <button type="button" onClick={() => void checkVaultStatus()}>
                    {display({ zh: '重试读取保险库状态', en: 'Retry loading vault status' })}
                  </button>
                </div>}
                <div className="toolbar" id="vault-unlock-status-bar">
                  <span>
                    {display(vaultKeyHandle
                      ? { zh: '保险库解锁：已解锁（可创建本地加密备份）', en: 'Vault unlock: unlocked (ready to create local encrypted backups)' }
                      : vaultStatus?.initialized
                        ? { zh: '保险库解锁：已锁定（输入恢复码解锁后可创建备份）', en: 'Vault unlock: locked (enter recovery code to unlock backup creation)' }
                        : { zh: '保险库解锁：尚未初始化（仅创建备份时需要初始化；导入旧备份可直接下方恢复）', en: 'Vault unlock: not initialized (only needed to create backups; you can still restore an imported snapshot below)' })}
                  </span>
                </div>
                <p className="small-copy">{t('备份保护用于加密保存记录。首次设置后，请单独保存恢复码，再创建并下载备份文件。')}</p>

                <div className="two">
                  <article className="card">
                    <h2>{t('Encrypted backup')}</h2>
                    <p>{t('Save a copy of your workflow and memory.')}</p>
                    <div className="kv"><span>{t('Encryption')}</span><strong>{t('AES-256-GCM')}</strong></div>
                    <div className="kv"><span>{t('Active memory entries')}</span><strong>{unified?.available ? unified.memory.total_count ?? '—' : '—'}</strong></div>
                    <div className="kv"><span>{t('Destination')}</span><strong>{t('Downloadable local file')}</strong></div>

                    {session && vaultStatus && !vaultStatus.initialized && !generatedRecovery && (
                      <div className="actions">
                        <button disabled={walletOperationBusy || !backendReady} onClick={() => void handleVaultSetup()}>
                          {t('Set up backup protection')}
                        </button>
                      </div>
                    )}
                    {session && (generatedRecovery || vaultStatus?.initialized) && !vaultKeyHandle && (
                      <div className="unlock">
                        <label htmlFor="unlock-code">{t('Backup recovery code')}</label>
                        <input
                          id="unlock-code"
                          type="password"
                          autoComplete="off"
                          value={backupRecoveryCode}
                          onChange={event => setBackupRecoveryCode(event.target.value)}
                        />
                        <button disabled={walletOperationBusy || !backupRecoveryCode.trim()} onClick={() => void handleVaultUnlock()}>
                          {t('Unlock backup protection')}
                        </button>
                      </div>
                    )}
                    {vaultKeyHandle && vaultKeyStorage === 'macos-keychain' && (
                      <p role="status">{t('加密密钥由 macOS“钥匙串”（系统密码管理器）保管。')}</p>
                    )}
                    {vaultKeyHandle && vaultKeyStorage === 'session-only' && (
                      <p className="notice" role="status">{t('本次仅在内存中解锁。系统密钥存储不可用；锁定或重启后需要再次输入恢复码。')}</p>
                    )}

                    <div className="actions">
                      <button
                        id="backup"
                        className="primary"
                        disabled={!backendReady || !session || !vaultKeyHandle || walletOperationBusy || discovery?.capabilities.backup === false}
                        onClick={() => void handleCreateBackup()}
                      >
                        {backupBusy && backupStage ? `${t('Encrypting…')} (${stageLabel(backupStage, language)})` : t('Create encrypted backup')}
                      </button>
                      {backups.length > 0 && (
                        <button id="download" disabled={walletOperationBusy || !session} onClick={() => void exportBackup()}>
                          {t('Download backup file')}
                        </button>
                      )}
                    </div>
                  </article>

                  <article className="card">
                    <h2>{t('Keep your recovery code safe')}</h2>
                    <p>{t('Save this recovery code separately from the encrypted file.')}</p>
                    {generatedRecovery ? (
                      <>
                        <div className="recover-code" id="recovery-code">{generatedRecovery.code}</div>
                        <span className="badge">{t('Keep offline')}</span>
                      </>
                    ) : (
                      <div className="empty recovery-empty">
                        {t('Your recovery code appears after you set up backup protection. You will need it to restore a backup.')}
                      </div>
                    )}
                  </article>
                </div>

                {backupError && <div className="notice error-message" id="backup-error" role="alert">{display(backupError)}</div>}
                {backupListError && <div className="notice error-message" id="backup-list-error" role="alert">
                  <p>{display(backupListError)}</p>
                  {session && <button type="button" disabled={walletOperationBusy} onClick={() => { void loadBackups(session.token).catch(() => {}); }}>
                    {display({ zh: '重试读取备份列表', en: 'Retry loading backups' })}
                  </button>}
                </div>}
                {backupIndex?.status === 'unavailable' && (
                  <p className="notice error-message" role="alert">
                    {display({ zh: '备份目录不可用，请检查本地目录后重试。', en: 'The backup directory is unavailable. Check the local directory and try again.' })}
                  </p>
                )}
                {backupIndex?.status === 'reconstructed' && (
                  <div className="notice" role="status">
                    <p>{display({ zh: '备份索引损坏。下方列表已从可校验的备份文件重建。', en: 'The backup index is damaged. The list was reconstructed from verified backup files.' })}</p>
                    <button type="button" disabled={!session || walletOperationBusy} onClick={() => void repairBackupIndex()}>
                      {display({ zh: '保存重建的索引', en: 'Save reconstructed index' })}
                    </button>
                  </div>
                )}
                {!!backupIndex?.replica_backups?.length && (
                  <p className="notice" role="status">
                    {display({ zh: '以下备份的主文件不可用，下载和恢复将使用已校验的副本。', en: 'These backups have unavailable primary files. Download and restore will use verified copies.' })}
                    {' '}{backupIndex.replica_backups.join(', ')}
                  </p>
                )}
                {!!backupIndex?.skipped_packages && (
                  <p className="notice error-message" role="alert">
                    {display({ zh: '无法校验的备份数量', en: 'Backups that could not be verified' })} {backupIndex.skipped_packages}
                  </p>
                )}
                {backupMsg && (
                  <div className={`notice ${backups.length && !backupError ? 'success' : ''}`} id={backups.length ? 'backup-success' : undefined} role="status">
                    {display(backupMsg)}
                  </div>
                )}

                {!!backups.length && (
                  <details className="advanced">
                    <summary>{t('Saved backups')} ({backups.length})</summary>
                    {backups.map(backup => (
                      <div className="kv" key={backup.backup_id}>
                        <code>{backup.backup_id}</code>
                        <span>{backup.byte_size} {t('bytes')} · {new Date(backup.created_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN')}</span>
                      </div>
                    ))}
                  </details>
                )}

                <div className="notice">
                  <p>{t('Keep the backup file, recovery code, and offline recovery tool. Store the code separately from the backup file.')}</p>
                  {recoveryDownload}
                  <p>{t('Without internet access, open the saved recovery page in Chrome or Edge. Select your backup and enter the recovery code to export the checked files as a .tar.gz archive.')}</p>
                  <p>{t('Backups contain Flowmory working data, not your whole computer. Encrypted snapshots are limited to 16 MB.')}</p>
                </div>

                <AutoBackupCard
                  key={authenticatedRuntimeKey}
                  language={language}
                  token={recordsToken}
                  vaultReady={Boolean(vaultStatus?.initialized && vaultStatus?.recovery_verified)}
                  onBackupCreated={recordsToken ? () => loadBackups(recordsToken) : undefined}
                />
              </div>



              {/* Lower Section: Staged Check & Restore Backup (Strictly independent state!) */}
              <div data-section="restore" style={{ marginTop: '24px' }}>
                <div className="two">
                  <article className="card">
                    <h2>{t('Backup source')}</h2>
                    <p>{importedSnapshot || restoreBackupIds.length || stagedRestore?.backup_id ? t('Encrypted backup found') : t('Create a backup first, or choose a backup file you downloaded earlier.')}</p>
                    <div className="kv">
                      <span>{t('Backup file')}</span>
                      <strong>{stagedRestore?.backup_id || importedSnapshot?.backup_id || selectedBackupForRestore || restoreBackupIds[0] || t('No backup yet')}</strong>
                    </div>
                    {stagedRestore?.bundle_sha256 && (
                      <div className="kv"><span>SHA-256</span><code>{stagedRestore.bundle_sha256.slice(0, 12)}…</code></div>
                    )}
                    <div className="kv">
                      <span>{t('Verification')}</span>
                      <strong>{stagedRestore || restored ? t('Passed · SHA-256 + AES-GCM') : t('Awaiting verification')}</strong>
                    </div>

                    {legacyBackupIds.length > 0 && !importedSnapshot && (
                      <p>{display({ zh: '旧备份需要用原恢复码或保险库密钥校验后才能重新加入索引。', en: 'Verify legacy backups with the original recovery code or vault key to add them back to the index.' })}</p>
                    )}
                    {stagedRestore?.backup_index_status === 'repair_pending' && (
                      <p role="status">{display({ zh: '已校验备份，索引仍待修复。', en: 'Backup verified. Index repair is still pending.' })}</p>
                    )}
                    {restoreBackupIds.length > 1 && !importedSnapshot && (
                      <select
                        aria-label={t('Choose a saved backup')}
                        value={stagedSavedBackup?.backup_id || selectedBackupForRestore || restoreBackupIds[0]}
                        disabled={walletOperationBusy}
                        onChange={event => {
                          cancelRestoreJobRead();
                          setSelectedBackupForRestore(event.target.value);
                          setStagedRestore(null);
                          setRestored(false);
                          setRestoreSummary(null);
                          if (restoreJobDetail?.status === 'staged') {
                            setSelectedRestoreJobId('');
                            setRestoreJobDetail(null);
                          }
                          setRestoreMsg('');
                        }}
                      >
                        {restoreBackupIds.map(id => <option key={id} value={id}>{id}</option>)}
                      </select>
                    )}

                    <div className="actions">
                      <button
                        id="prepare"
                        className="primary"
                        disabled={!backendReady || !session || walletOperationBusy || restoreReadBusy || Boolean(stagedRestore) || Boolean(activationUncertain) || restored || (!restoreBackupIds.length && !importedSnapshot) || (!restoreRecoveryCode.trim() && !vaultKeyHandle) || discovery?.capabilities.restore === false}
                        onClick={() => void handlePrepareRestore()}
                      >
                        {restoreBusy ? t('Verifying…') : t('Check backup')}
                      </button>
                      <button id="import" disabled={walletOperationBusy} onClick={() => fileInput.current?.click()}>
                        {t('Choose backup file')}
                      </button>
                      <input type="file" accept=".json,application/json" id="file" ref={fileInput} hidden onChange={event => void importBackup(event.target.files?.[0])} />
                    </div>

                    <label htmlFor="restore-code" className="restore-code-label">{t('Backup recovery code')}</label>
                    <input
                      id="restore-code"
                      type="password"
                      autoComplete="off"
                      value={restoreRecoveryCode}
                      disabled={walletOperationBusy}
                      placeholder={t('Enter the recovery code you stored separately')}
                      onChange={event => {
                        cancelRestoreJobRead();
                        setRestoreRecoveryCode(event.target.value);
                        setStagedRestore(null);
                        setRestored(false);
                        setRestoreSummary(null);
                        if (restoreJobDetail?.status === 'staged') {
                          setSelectedRestoreJobId('');
                          setRestoreJobDetail(null);
                        }
                        setRestoreMsg('');
                      }}
                    />
                  </article>

                  <article className="card">
                    <h2>{t('Restore results')}</h2>
                    <p>{t('Files are checked in a temporary location. Existing records are not replaced until you confirm the restore.')}</p>
                    <p className="small-copy">{t('确认恢复会替换当前工作区中由 Flowmory 管理的数据，并保留恢复前的副本，以便回退。')}</p>
                    {stagedRestore && (
                      <>
                        <div className="kv"><span>{t('备份 ID')}</span><code>{stagedRestore.backup_id || '—'}</code></div>
                        <div className="kv"><span>SHA-256</span><code>{stagedRestore.bundle_sha256 ? `${stagedRestore.bundle_sha256.slice(0, 12)}…` : '—'}</code></div>
                      </>
                    )}
                    <div className="kv"><span>{t('Workflow')}</span><strong>{restored ? t('Restored') : '0'}</strong></div>
                    <div className="kv"><span>{t('Memory')}</span><strong>{restored ? t('Restored') : '0'}</strong></div>
                    <div className="kv"><span>{t('Files')}</span><strong>{stagedRestore ? stagedRestore.files_count : (restoreSummary?.files || 0)}</strong></div>
                    <div className="actions">
                      <button
                        id="activate"
                        className="primary"
                        disabled={!backendReady || !session || !stagedRestore || activationUncertain === stagedRestore?.job_id || walletOperationBusy || restoreReadBusy || restored}
                        onClick={() => void handleActivateRestore()}
                      >
                        {restored ? t('Restore applied') : t('Confirm restore')}
                      </button>
                    </div>
                  </article>
                </div>

                {restoreError && <div className="notice error-message" id="restore-error" role="alert">{display(restoreError)}</div>}
                {restoreMsg && <div className="notice success" id="restore-msg" role="status">{display(restoreMsg)}</div>}

                <div id="restore-status" className={`notice ${stagedRestore || restored ? 'success' : ''}`}>
                  {restored
                    ? display({ zh: '数据已启用，宿主读取待验证。', en: 'Data activated; host readback pending verification.' })
                    : stagedRestore
                      ? t('✓ Backup integrity and decryption checks passed. Ready for you to confirm the restore.')
                      : t('Your original workspace stays intact during verification.')}
                </div>

                {restored && quarantinedViewCount > 0 && (
                  <div className="notice" data-restore-quarantine="true" role="status">
                    <p>{display({ zh: `${quarantinedViewCount} 个派生视图因来源无法核实而被隔离。`, en: `${quarantinedViewCount} generated views were set aside because their sources could not be verified.` })}</p>
                    <p>{display(restoreSummary?.derived_views_rebuilt === true
                      ? { zh: '已根据当前可用的授权来源重建派生视图。', en: 'Generated views were rebuilt from the currently available authorized sources.' }
                      : { zh: '派生视图仍需重建后才能使用。', en: 'Generated views still need rebuilding before use.' })}</p>
                    {restoreSummary?.rebuilt_release_id && <p className="path-text">{t('版本：')}{restoreSummary.rebuilt_release_id}</p>}
                  </div>
                )}

                {restored && restoreSummary && (
                  <article className="card" id="restored-projects">
                    <h2>{t('恢复来源项目')}</h2>
                    <p>{display({ zh: '恢复保留来源身份与历史授权证明；宿主配置写入已退役。', en: 'Restore preserves source identities and historical authorization evidence. Native configuration writes are retired.' })}</p>
                    {restoreProjectsError && <p className="error-message" role="alert">{display(restoreProjectsError)}</p>}
                    {restoreProjectsBusy ? <p>{t('正在读取已恢复项目…')}</p> : (
                      <ul>{restoreProjects.map(source => <li key={source.source_project_id}>{source.label} · {source.source_project_id}</li>)}</ul>
                    )}
                  </article>
                )}

                {restored && restoreSummary && (
                  <RestoreRelocateWizard
                    key={JSON.stringify([authenticatedRuntimeKey, restoreSummary.job_id])}
                    language={language}
                    token={recordsToken}
                    restoreJobId={restoreSummary.job_id}
                    onRelocated={() => setSyncRefreshCounter(n => n + 1)}
                    onGoToSyncScreen={() => {
                      setSyncRefreshCounter(n => n + 1);
                      setStep(1);
                    }}
                  />
                )}

                {session && (
                  <article className="card" id="restore-jobs">
                    <div className="toolbar">
                      <h2>{t('恢复记录与工具读取检查')}</h2>
                      <button type="button" disabled={!backendReady || walletOperationBusy || restoreReadBusy} onClick={() => void loadRestoreJobs(session.token)}>
                        {restoreJobsBusy ? t('正在读取…') : t('刷新恢复作业')}
                      </button>
                    </div>
                    <p className="small-copy">{display({ zh: '支持续接暂存恢复作业，并只读查看历史证据记录。', en: 'Resume staged restore jobs and inspect read-only evidence history.' })}</p>
                    <label htmlFor="restore-job-select">{t('选择恢复作业')}</label>
                    <select
                      id="restore-job-select"
                      value={selectedRestoreJobId}
                      disabled={walletOperationBusy || restoreJobsBusy || !restoreJobs.length}
                      onChange={event => {
                        const jobId = event.target.value;
                        setSelectedRestoreJobId(jobId);
                        setRestoreJobsError('');
                        setRestoreMsg('');
                        if (jobId) void loadRestoreJob(jobId, session.token);
                        else {
                          cancelRestoreJobRead();
                          setRestoreJobDetail(null);
                          setStagedRestore(null);
                          setRestored(false);
                          setRestoreSummary(null);
                        }
                      }}
                    >
                      <option value="">{restoreJobsBusy ? t('正在读取…') : t('没有已保存的恢复作业')}</option>
                      {restoreJobs.map(job => (
                        <option key={job.restore_job_id} value={job.restore_job_id}>
                          {job.restore_job_id} · {statusLabel(job.status)}
                        </option>
                      ))}
                    </select>
                    {restoreJobsError && <p className="error-message" role="alert">{display(restoreJobsError)}</p>}
                    {restoreJobDetailBusy && <p role="status">{t('正在读取恢复作业证据…')}</p>}

                    {restoreJobDetail && (
                      <>
                        <div className="kv"><span>{t('恢复状态')}</span><strong>{statusLabel(restoreJobDetail.status)}</strong></div>
                        {restoreJobDetail.status === 'awaiting_host_readback' && (
                          <p className="notice" data-awaiting-readback="true">
                            {display({ zh: '数据已启用，宿主读取待验证。', en: 'Data activated; host readback pending verification.' })}
                          </p>
                        )}
                        <div className="kv"><span>{t('备份 ID')}</span><code>{restoreJobDetail.backup_id || '—'}</code></div>
                        {restoreJobDetail.created_at && <p className="small-copy">{t('作业创建时间：')}{restoreJobDetail.created_at}</p>}

                        <div className="demo-evidence" aria-label={t('工具自动回传的读取记录')}>
                          <h3>{t('工具自动回传的读取记录')}</h3>
                          <p>{restoreJobDetail.evidence?.native_readback?.verified === true ? t('已通过原生证据核验') : t('无可信原生读回证据，仍待验证。')}</p>
                          {restoreJobDetail.evidence?.native_readback?.evidence && (
                            <details><summary>{t('原生证据详情')}</summary><pre>{JSON.stringify(restoreJobDetail.evidence.native_readback.evidence, null, 2)}</pre></details>
                          )}
                        </div>

                        {restoreJobDetail.evidence?.manual_report && (
                          <div className="demo-evidence" aria-label={t('人工报告')}>
                            <h3>{t('人工报告')}</h3>
                            <p>{t('已记录；这是人工陈述，不是原生读回证明。')}</p>
                            <p className="small-copy">
                              {restoreJobDetail.evidence.manual_report.tool_id || '—'} · {restoreJobDetail.evidence.manual_report.session_id || '—'} · {restoreJobDetail.evidence.manual_report.reported_at || '—'}
                            </p>
                          </div>
                        )}

                        {restoreJobDetail.evidence?.explicit_native_trace && (
                          <div className="demo-evidence">
                            <h3>{display({ zh: '显式宿主诊断', en: 'Explicit host diagnostics' })}</h3>
                            <p>{display({ zh: '这项证据来自显式诊断。自动读取使用单独记录。', en: 'This evidence comes from an explicit diagnostic. Automatic readback has its own record.' })}</p>
                            {restoreJobDetail.evidence.explicit_native_trace.evidence && (
                              <details><summary>{t('原生证据详情')}</summary><pre>{JSON.stringify(restoreJobDetail.evidence.explicit_native_trace.evidence, null, 2)}</pre></details>
                            )}
                          </div>
                        )}

                        <div className="demo-evidence" aria-label={t('事务历史')}>
                          <h3>{t('事务历史')}</h3>
                          {restoreJobDetail.evidence?.history?.activation_receipt ? (
                            <p>
                              {t('存在激活收据（历史记录）；它不证明宿主读取了恢复内容。')} · {restoreJobDetail.evidence.history.activation_receipt.activated_at || '—'} · {restoreJobDetail.evidence.history.activation_receipt.files_restored ?? '—'} {t('个文件')}
                            </p>
                          ) : (
                            <p>{t('没有激活收据。')}</p>
                          )}
                          {restoreJobDetail.evidence?.history?.rollback_receipt && (
                            <p>{t('存在回滚收据：')}{restoreJobDetail.evidence.history.rollback_receipt.recovered_at || '—'}</p>
                          )}
                        </div>
                      </>
                    )}
                  </article>
                )}

                <details className="advanced">
                  <summary>{t('How to restore')}</summary>
                  <ol>
                    <li>{t('Unlock local access, then choose your downloaded backup file.')}</li>
                    <li>{t('Enter the recovery code for that backup. You do not need to set up backup protection again.')}</li>
                    <li>{t('Select “Check backup”, review the results, then select “Confirm restore”.')}</li>
                    <li>{display({ zh: '恢复后，请在“项目与工具同步”中检查并确认当前项目的设置，再打开 AI 工具读取恢复的内容。', en: 'After restoring, check and confirm your project settings in Projects & tool sync before opening your AI tool.' })}</li>
                  </ol>
                  <p>{t('Without Flowmory, use the offline recovery tool to export ordinary files. It does not activate a workspace.')}</p>
                  {recoveryDownload}
                </details>
                {restored && <div className="end">{t('Different tools. The same working context.')}</div>}
              </div>
            </section>
          </div>
        </div>

        <footer className="footer">
          <span>{t('Records stored locally · Backups encrypted locally')}</span>
        </footer>
      </main>
      <div className="caption local-recovery-caption" aria-live="polite">
        <span className="caption-number hidden" aria-hidden="true" id="time">0{step + 1} / 03</span>
        <div className="caption-text" id="caption">{captions[step]}</div>
      </div>
    </>
  );
}
