import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { request } from './api/client';
import { openSession, type Session } from './api/session';
import { PRODUCT } from './product';
import { workspaceNavigation } from './WorkspaceNavigation';
import { createEncryptedBackup } from './api/backup';
import { ENDPOINTS, sameRuntime, type RuntimeStatus } from './api/endpoints';
import UnifiedOverview from './UnifiedOverview';
import RecallSearch from './RecallSearch';
import { downloadFile, validateSnapshot, type SnapshotFile } from './api/snapshot';
import type { UnifiedSnapshot } from './api/unified';
import { translate, readLanguage, saveLanguage, displayMessage, errorMessage, systemText, stageLabel, type UiMessage, type Language } from './i18n';

const Walkthrough = lazy(() => import('./Walkthrough'));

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
  host_probe?: { status?: string; locator?: string };
  bound_receipt?: Record<string, unknown>;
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
  input: string; resolved_path?: string | null; kind: string;
  location_id?: string; matched_tools: string[]; reason?: string; can_write_config?: boolean;
}

interface BindingPlan {
  plan_hash: string; tool_id: string; project_path: string; expires_at?: string;
  restore_job_id?: string; source_project_id?: string; target_project_path?: string;
  files_to_write: string[];
  changes?: Array<{ path: string; action: string; before?: string; after?: string }>;
}

interface RestoreProjectOption { project_id: string; label: string }

interface Candidate {
  id: string; kind: string; state: string; statement: string;
  evidence_ids: string[]; project_ids: string[]; can_review: boolean;
}

interface Candidates {
  items: Candidate[]; reason?: string; gaps?: string[];
}

interface WorkflowSummary {
  current_project?: { id?: string; name?: string; path?: string };
  recent_results?: Array<{
    event_id: string;
    tool: string;
    timestamp?: string;
    task: string;
    changes?: string[];
    verification?: string[];
    risks?: string[];
    open_questions?: string[];
    verification_status?: string;
    project_id?: string;
    session_id?: string;
    source_path?: string;
    evidence_path?: string;
    task_id?: string;
    source?: string | {
      kind?: string; path?: string; timestamp_basis?: string; collected_at?: string;
      host_proof?: Record<string, string>; delivery?: Record<string, string>;
    };
  }>;
  pending_risks?: string[];
  last_capture_at?: string | null;
  last_capture_error?: string | null;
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

interface VaultStatus {
  initialized: boolean;
  unlocked: boolean;
  vault_id?: string;
  has_backup?: boolean;
}

interface StagedRestore {
  job_id: string;
  staged_dir: string;
  files_count: number;
  bundle_sha256: string;
  status: 'staged';
}

interface RestoreJobSummary {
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
  evidence?: {
    manual_report?: { tool_id?: string; session_id?: string; marker?: string; reported_at?: string } | null;
    native_readback?: { verified?: boolean; evidence?: Record<string, unknown> | null };
    history?: {
      activation_receipt?: { type?: string; backup_id?: string; activated_at?: string; files_restored?: number } | null;
      rollback_receipt?: { type?: string; recovered_at?: string } | null;
    };
  };
}

interface Discovery {
  tools: Tool[];
  manual_inputs: Registration[];
  automation: { status?: string; core_status?: string; checked_at?: string };
  workflow?: WorkflowSummary;
  capabilities: { manual_registration: boolean; backup: boolean; restore: boolean; wallet_login: boolean };
}



const statusLabels: Record<string, string> = {
  verified_readback: '已验证当前版本读回', verified_callbacks: '已验证宿主回调', prepared_for_host: '上下文已准备，使用待验证',
  verified_bidirectional: '已验证双向读写', verified_read: '已验证读取', verified_write: '已验证写入',
  observed_read_only: '仅观察到读取', observed_read: '观察到读取', observed_write: '观察到写入',
  awaiting_first_event: '等待首次采集', observed: '已观察到活动',
  verified: '已验证', supported: '已验证', configured: '已配置并绑定',
  unverified: '尚未验证', unsupported: '尚未支持', healthy: '运行正常',
  degraded: '需要处理', success: '运行正常', unknown: '尚未确认', missing: '缺少配置',
  not_configured: '未配置', pending: '待处理', registered: '已登记', discovered: '已发现',
  recognized_unverified: '已识别，待读写验证', pending_adapter: '已登记，待适配',
  configured_unverified: '已配置，待读写验证', partially_supported: '部分接入，待完整验证',
  passed: '验证通过', reported: '工具自述',
  failed: '失败', busy: '已有整理任务在执行', collected: '已整理', accepted: '已接受', rejected: '已拒绝', prepared: '已准备',
  staged: '等待启用', activating: '正在启用', activation_uncertain: '启用状态待复核', rolled_back: '已回滚', awaiting_host_readback: '等待原生读回',
  pending_integration: '待接入', ok: '运行正常', available: '工具可用', app_present: '已发现 App',
};



export default function App() {
  const [language, setLanguage] = useState<Language>(() => readLanguage('en'));
  const t = (text: string) => translate(text, language);
  const message = errorMessage;
  const display = (value: UiMessage) => displayMessage(value, language);
  const statusLabel = (value?: string) => t(statusLabels[value ?? 'unknown'] ?? '尚未确认');
  useEffect(() => { saveLanguage(language); }, [language]);
  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [discovering, setDiscovering] = useState(false);
  const [toolError, setToolError] = useState<UiMessage>('');
  const [input, setInput] = useState('Cursor');
  const [registering, setRegistering] = useState(false);
  const [registration, setRegistration] = useState<ResolvedLocation | null>(null);
  const [manualTool, setManualTool] = useState('');
  const [plan, setPlan] = useState<BindingPlan | null>(null);
  const [bindingResult, setBindingResult] = useState<Record<string, unknown> | null>(null);
  const [candidates, setCandidates] = useState<Candidates | null>(null);
  const [actionBusy, setActionBusy] = useState('');
  const [actionResult, setActionResult] = useState<{ label: string; result: Record<string, unknown> } | null>(null);
  const [workflowError, setWorkflowError] = useState<UiMessage>('');
  const [contextPreview, setContextPreview] = useState<{ markdown: string; status: string; release_id?: string } | null>(null);
  const operationLock = useRef(false);
  const [runtime, setRuntime] = useState<RuntimeStatus | null>(null);
  const [workflow, setWorkflow] = useState<WorkflowSummary | null>(null);
  const [projectPath, setProjectPath] = useState('');
  const [bindingTool, setBindingTool] = useState<string | null>(null);
  const discoveryRequest = useRef(0);
  const [unified, setUnified] = useState<UnifiedSnapshot | null>(null);
  const [unifiedLoading, setUnifiedLoading] = useState(true);
  const [unifiedError, setUnifiedError] = useState<UiMessage>('');
  const unifiedRequest = useRef(0);

  async function loadUnified(offset = 0) {
    if (!runtime || discovering) return;
    const requestId = ++unifiedRequest.current;
    setUnifiedLoading(true); setUnifiedError('');
    try {
      await checkRuntime();
      const result = await request<UnifiedSnapshot>(`${ENDPOINTS.unifiedStatus}?offset=${offset}`);
      await checkRuntime();
      if (requestId === unifiedRequest.current) {
        if (runtime && result.owner_id && result.owner_id !== runtime.owner_id) throw new Error('运行身份发生变化，请重新识别。');
        if (offset > 0 && unified?.release_id && unified.release_id !== result.release_id) { void loadUnified(0); return; }
        setUnified(result);
      }
    } catch (error) {
      if (requestId === unifiedRequest.current) { setUnified(null); setUnifiedError(message(error)); }
    } finally { if (requestId === unifiedRequest.current) setUnifiedLoading(false); }
  }

  const [session, setSession] = useState<Session | null>(null);
  const [walletBusy, setWalletBusy] = useState(false);
  const [walletError, setWalletError] = useState<UiMessage>('');

  const [backups, setBackups] = useState<BackupRecord[]>([]);
  const [backupBusy, setBackupBusy] = useState(false);
  const [backupMsg, setBackupMsg] = useState<UiMessage>('');
  const [vaultStatus, setVaultStatus] = useState<VaultStatus | null>(null);
  const [recoveryCodeInput, setRecoveryCodeInput] = useState('');
  const [generatedRecoveryCode, setGeneratedRecoveryCode] = useState<string | null>(null);
  const [stagedRestore, setStagedRestore] = useState<StagedRestore | null>(null);
  const [vaultKeyHandle, setVaultKeyHandle] = useState('');
  const [vaultKeyStorage, setVaultKeyStorage] = useState('');
  const [importedSnapshot, setImportedSnapshot] = useState<SnapshotFile | null>(null);
  const [selectedBackup, setSelectedBackup] = useState('');
  const [restored, setRestored] = useState(false);
  const [restoreSummary, setRestoreSummary] = useState<{ files: number; job_id: string } | null>(null);
  const [restoreJobs, setRestoreJobs] = useState<RestoreJobSummary[]>([]);
  const [restoreJobsBusy, setRestoreJobsBusy] = useState(false);
  const [restoreJobsError, setRestoreJobsError] = useState<UiMessage>('');
  const [selectedRestoreJobId, setSelectedRestoreJobId] = useState('');
  const [restoreJobDetail, setRestoreJobDetail] = useState<RestoreJobDetail | null>(null);
  const [restoreJobDetailBusy, setRestoreJobDetailBusy] = useState(false);
  const restoreJobsRequest = useRef(0);
  const restoreJobDetailRequest = useRef(0);
  const [restoreProjects, setRestoreProjects] = useState<RestoreProjectOption[]>([]);
  const [restoreProjectsBusy, setRestoreProjectsBusy] = useState(false);
  const [restoreProjectsError, setRestoreProjectsError] = useState<UiMessage>('');
  const [restoreSourceProjectId, setRestoreSourceProjectId] = useState('');
  const [restoreToolId, setRestoreToolId] = useState('');
  const [restoreBindingPlan, setRestoreBindingPlan] = useState<BindingPlan | null>(null);
  const [restoreBindingResult, setRestoreBindingResult] = useState<Record<string, unknown> | null>(null);
  const [readbackReport, setReadbackReport] = useState({ tool_id: '', marker: '', session_id: '' });
  const [backupStage, setBackupStage] = useState<string>('');

  async function checkVaultStatus() {
    try {
      const res = await request<VaultStatus>(ENDPOINTS.vaultStatus);
      setVaultStatus(res);
    } catch (error) {
      setVaultStatus(null); setVaultKeyHandle(''); setVaultKeyStorage('');
      throw error;
    }
  }

  function clearBackend() {
    setRuntime(null); setDiscovery(null); setWorkflow(null); setUnified(null); setCandidates(null); setPlan(null); setContextPreview(null); setBindingResult(null);
    ++unifiedRequest.current; setUnifiedLoading(false);
    ++restoreJobsRequest.current; ++restoreJobDetailRequest.current;
    setRegistration(null); setManualTool(''); setActionResult(null);
    setSession(null); setBackups([]); setSelectedBackup(''); setVaultStatus(null); setVaultKeyHandle(''); setVaultKeyStorage(''); setStagedRestore(null); setRestored(false); setRestoreSummary(null); setRestoreJobs([]); setRestoreJobsBusy(false); setRestoreJobsError(''); setSelectedRestoreJobId(''); setRestoreJobDetail(null); setRestoreProjects([]); setRestoreProjectsError(''); setRestoreSourceProjectId(''); setRestoreBindingPlan(null); setRestoreBindingResult(null); setGeneratedRecoveryCode(null); setRecoveryCodeInput(''); setBackupMsg('');
  }

  async function checkRuntime() {
    try {
      const current = await request<RuntimeStatus>(ENDPOINTS.runtimeStatus);
      if (!sameRuntime(runtime, current)) throw new Error('运行身份发生变化，请重新识别。');
      return current;
    } catch (error) { clearBackend(); setToolError(message(error)); setUnifiedError(message(error)); throw error; }
  }

  async function discover(): Promise<RuntimeStatus | null> {
    const requestId = ++discoveryRequest.current;
    ++unifiedRequest.current;
    setDiscovering(true); setToolError(''); setUnifiedLoading(true);
    setRuntime(null); setDiscovery(null); setWorkflow(null); setUnified(null);
    try {
      const current = await request<RuntimeStatus>(ENDPOINTS.runtimeStatus);
      if (!sameRuntime(current, current)) throw new Error('运行身份尚未就绪。');
      const [tools, results, snapshot, candidateList] = await Promise.all([
        request<Discovery>(ENDPOINTS.discover),
        request<WorkflowSummary>(ENDPOINTS.workflowStatus),
        request<UnifiedSnapshot>(ENDPOINTS.unifiedStatus),
        request<Candidates>(ENDPOINTS.candidates),
      ]);
      const verified = await request<RuntimeStatus>(ENDPOINTS.runtimeStatus);
      if (!sameRuntime(current, verified) || (snapshot.owner_id && snapshot.owner_id !== current.owner_id)) throw new Error('运行身份发生变化，请重新识别。');
      if (requestId !== discoveryRequest.current) return null;
      const identityChanged = runtime && !sameRuntime(runtime, verified);
      if (identityChanged) clearBackend();
      setRuntime(verified); setDiscovery(tools); setWorkflow(results); setUnified(snapshot); setUnifiedError(''); setCandidates(candidateList);
      setProjectPath(previous => identityChanged ? verified.project?.path || '' : previous || verified.project?.path || '');
      await checkVaultStatus();
      return verified;
    } catch (error) {
      if (requestId === discoveryRequest.current) { clearBackend(); setToolError(message(error)); setUnifiedError(message(error)); }
      return null;
    } finally { if (requestId === discoveryRequest.current) { setDiscovering(false); setUnifiedLoading(false); } }
  }

  useEffect(() => { void discover(); }, []);

  async function register(event: React.FormEvent) {
    event.preventDefault();
    if (!input.trim() || !backendReady || operationLock.current) return;
    operationLock.current = true;
    setRegistering(true); setToolError(''); setRegistration(null); setPlan(null); setBindingResult(null);
    try {
      await checkRuntime();
      const resolved = await request<ResolvedLocation>(ENDPOINTS.resolve, {
        method: 'POST', body: JSON.stringify({ input: input.trim() }),
      });
      await checkRuntime();
      // A registration is a record, not permission to write tool configuration.
      const registered = await request<Registration>(ENDPOINTS.register, { method: 'POST', body: JSON.stringify({ input: input.trim() }) });
      await checkRuntime();
      setRegistration(resolved);
      setDiscovery(previous => previous ? { ...previous, manual_inputs: [...previous.manual_inputs.filter(item => item.input !== registered.input), registered] } : previous);
      setManualTool(resolved.matched_tools.length === 1 ? resolved.matched_tools[0] : '');
      if (resolved.kind === 'project' && resolved.can_write_config && resolved.resolved_path) setProjectPath(resolved.resolved_path);
    } catch (error) { setToolError(message(error)); }
    finally { setRegistering(false); operationLock.current = false; }
  }

  async function previewPlan(toolId: string, restoreBinding?: { jobId: string; sourceProjectId: string }) {
    if (!backendReady || (!runtime?.demo && !restoreBinding) || !projectPath.trim() || operationLock.current || (restoreBinding && !session)) return;
    operationLock.current = true;
    setBindingTool(toolId); setToolError(''); setPlan(null); setBindingResult(null);
    if (restoreBinding) setWalletError('');
    if (restoreBinding) { setRestoreBindingPlan(null); setRestoreBindingResult(null); }
    try {
      await checkRuntime();
      const result = await request<BindingPlan>(ENDPOINTS.plan, {
        method: 'POST',
        ...(restoreBinding && session ? { headers: { Authorization: `Bearer ${session.token}` } } : {}),
        body: JSON.stringify({
          tool_id: toolId, project_path: projectPath.trim(),
          ...(!restoreBinding && registration?.location_id ? { location_id: registration.location_id } : {}),
          ...(restoreBinding ? { restore_job_id: restoreBinding.jobId, source_project_id: restoreBinding.sourceProjectId } : {}),
        }),
      });
      await checkRuntime();
      if (restoreBinding) setRestoreBindingPlan(result); else setPlan(result);
    } catch (error) { if (restoreBinding) setWalletError(message(error)); else setToolError(message(error)); }
    finally { setBindingTool(null); operationLock.current = false; }
  }

  async function applyPlan(restoreBinding = false) {
    const activePlan = restoreBinding ? restoreBindingPlan : plan;
    if (!activePlan || !backendReady || (!runtime?.demo && !restoreBinding) || operationLock.current || (restoreBinding && !session)) return;
    operationLock.current = true;
    setBindingTool(activePlan.tool_id); setToolError('');
    try {
      await checkRuntime();
      const result = await request<Record<string, unknown>>(ENDPOINTS.apply, {
        method: 'POST',
        ...(restoreBinding && session ? { headers: { Authorization: `Bearer ${session.token}` } } : {}),
        body: JSON.stringify({ plan_hash: activePlan.plan_hash }),
      });
      await checkRuntime();
      if (restoreBinding) { setRestoreBindingPlan(null); setRestoreBindingResult(result); }
      else { setPlan(null); setBindingResult(result); }
      await discover();
    } catch (error) {
      if (restoreBinding) { setRestoreBindingPlan(null); setWalletError(message(error)); }
      else { setPlan(null); setToolError(message(error)); }
    }
    finally { setBindingTool(null); operationLock.current = false; }
  }

  async function workflowAction(path: string, label: string, body = {}) {
    if (!backendReady || !runtime?.demo || operationLock.current) return;
    operationLock.current = true;
    setActionBusy(label); setWorkflowError(''); setActionResult(null); setContextPreview(null);
    try {
      await checkRuntime();
      const result = await request<Record<string, unknown>>(path, { method: 'POST', body: JSON.stringify(body), timeoutMs: 60_000 });
      await checkRuntime();
      setActionResult({ label, result });
      await discover();
    } catch (error) { setWorkflowError(message(error)); }
    finally { setActionBusy(''); operationLock.current = false; }
  }

  async function previewContext() {
    if (!backendReady || !runtime?.capabilities?.context_preview || operationLock.current) return;
    operationLock.current = true;
    setActionBusy('预览续接上下文'); setWorkflowError('');
    try {
      await checkRuntime();
      const result = await request<{ markdown: string; status: string; release_id?: string }>(ENDPOINTS.contextPreview, {
        method: 'POST', body: JSON.stringify({ tool_id: 'claude-code' }),
      });
      await checkRuntime();
      setContextPreview(result);
    } catch (error) { setWorkflowError(message(error)); }
    finally { setActionBusy(''); operationLock.current = false; }
  }

  async function loadRestoreJob(jobId: string, token: string) {
    const requestId = ++restoreJobDetailRequest.current;
    setRestoreJobDetail(null); setRestoreJobDetailBusy(true);
    setRestoreProjects([]); setRestoreProjectsError(''); setRestoreSourceProjectId('');
    setRestoreBindingPlan(null); setRestoreBindingResult(null);
    setReadbackReport({ tool_id: '', marker: '', session_id: '' });
    try {
      await checkRuntime();
      const result = await request<RestoreJobDetail>(ENDPOINTS.restoreJob(jobId), {
        headers: { Authorization: `Bearer ${token}` },
      });
      await checkRuntime();
      if (result.restore_job_id !== jobId || !result.evidence) throw new Error('恢复作业证据记录不完整。');
      if (requestId !== restoreJobDetailRequest.current) return;
      setRestoreJobDetail(result);
      if (result.status === 'awaiting_host_readback') {
        const files = result.files_restored ?? result.evidence.history?.activation_receipt?.files_restored ?? 0;
        setRestored(true); setRestoreSummary({ files, job_id: jobId });
        await loadRestoreProjects(jobId, token);
      } else {
        setRestored(false); setRestoreSummary(null);
      }
    } catch (error) {
      if (requestId === restoreJobDetailRequest.current) {
        setRestoreJobDetail(null);
        setRestored(false); setRestoreSummary(null);
        setRestoreJobsError(message(error));
      }
    } finally {
      if (requestId === restoreJobDetailRequest.current) setRestoreJobDetailBusy(false);
    }
  }

  async function loadRestoreJobs(token: string, preferredJobId = selectedRestoreJobId) {
    const requestId = ++restoreJobsRequest.current;
    setRestoreJobsBusy(true); setRestoreJobsError('');
    try {
      await checkRuntime();
      const result = await request<{ jobs: RestoreJobSummary[] }>(ENDPOINTS.restoreJobs, {
        headers: { Authorization: `Bearer ${token}` },
      });
      await checkRuntime();
      if (!Array.isArray(result.jobs) || result.jobs.some(job => !job.restore_job_id || typeof job.status !== 'string')) {
        throw new Error('恢复作业列表格式无效。');
      }
      if (requestId !== restoreJobsRequest.current) return;
      setRestoreJobs(result.jobs);
      const selected = result.jobs.some(job => job.restore_job_id === preferredJobId)
        ? preferredJobId : result.jobs[0]?.restore_job_id || '';
      setSelectedRestoreJobId(selected);
      if (selected) await loadRestoreJob(selected, token);
      else {
        setRestoreJobDetail(null); setRestoreProjects([]); setRestoreProjectsError('');
        setRestored(false); setRestoreSummary(null);
      }
    } catch (error) {
      if (requestId === restoreJobsRequest.current) {
        setRestoreJobs([]); setSelectedRestoreJobId(''); setRestoreJobDetail(null);
        setRestoreJobsError(message(error));
      }
    } finally {
      if (requestId === restoreJobsRequest.current) setRestoreJobsBusy(false);
    }
  }

  async function login() {
    if (!backendReady || operationLock.current) return;
    operationLock.current = true;
    setWalletBusy(true); setWalletError('');
    try {
      await checkRuntime();
      const sess = await openSession();
      await checkRuntime();
      setSession(sess);
      await loadBackups(sess.token);
      await checkVaultStatus();
      await loadRestoreJobs(sess.token);
    } catch (error) { setSession(null); setWalletError(message(error)); }
    finally { setWalletBusy(false); operationLock.current = false; }
  }

  async function logout() {
    if (!session || operationLock.current) return;
    operationLock.current = true; setWalletBusy(true); setWalletError('');
    try {
      try {
        if (vaultKeyHandle) await request(ENDPOINTS.vaultLock, { method: 'POST', headers: { Authorization: `Bearer ${session.token}` }, body: JSON.stringify({ key_handle: vaultKeyHandle }) });
      } finally {
        await request(ENDPOINTS.logout, { method: 'POST', headers: { Authorization: `Bearer ${session.token}` } });
      }
    }
    catch (error) { const detail = message(error); setWalletError({ zh: `本地已退出；服务端会话撤销失败：${displayMessage(detail, 'zh')}`, en: `Logged out locally; server session revocation failed: ${displayMessage(detail, 'en')}` }); }
    finally { ++restoreJobsRequest.current; ++restoreJobDetailRequest.current; setSession(null); setBackups([]); setSelectedBackup(''); setStagedRestore(null); setRestored(false); setRestoreSummary(null); setRestoreJobs([]); setRestoreJobsBusy(false); setRestoreJobsError(''); setSelectedRestoreJobId(''); setRestoreJobDetail(null); setRestoreJobDetailBusy(false); setRestoreProjects([]); setRestoreProjectsError(''); setRestoreSourceProjectId(''); setRestoreBindingPlan(null); setRestoreBindingResult(null); setRecoveryCodeInput(''); setGeneratedRecoveryCode(null); setVaultKeyHandle(''); setVaultKeyStorage(''); setBackupMsg(''); setWalletBusy(false); operationLock.current = false; }
  }

  async function loadBackups(token: string) {
    try {
      const list = await request<BackupRecord[]>(ENDPOINTS.backupList, {
        headers: { Authorization: `Bearer ${token}` },
      });
      setBackups(list || []);
      setSelectedBackup(previous => list?.some(record => record.backup_id === previous) ? previous : list?.[0]?.backup_id || '');
    } catch (err) {
      setBackups([]); throw err;
    }
  }

  async function handleVaultSetup() {
    if (!session || operationLock.current) return;
    operationLock.current = true;
    setWalletBusy(true); setWalletError('');
    try {
      await checkRuntime();
      const res = await request<{ status: string; recovery_code: string; vault_id: string }>(ENDPOINTS.vaultSetup, {
        method: 'POST',
        headers: session ? { Authorization: `Bearer ${session.token}` } : {},
        body: JSON.stringify({}),
      });
      setGeneratedRecoveryCode(res.recovery_code);
      setRecoveryCodeInput(''); setVaultKeyHandle(''); setVaultKeyStorage('');
      setBackupMsg('Vault created. Save the recovery code offline, then enter it to verify.');
      await checkRuntime();
      await checkVaultStatus();
    } catch (error) { setWalletError(message(error)); }
    finally { setWalletBusy(false); operationLock.current = false; }
  }

  async function handleVaultUnlock() {
    if (!session || !recoveryCodeInput.trim() || operationLock.current) return;
    operationLock.current = true;
    setWalletBusy(true); setWalletError('');
    try {
      await checkRuntime();
      await request(ENDPOINTS.vaultVerify, {
        method: 'POST', headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({ vault_id: vaultStatus?.vault_id, recovery_code: recoveryCodeInput.trim() }),
      });
      const unlocked = await request<{ status: string; key_handle: string; key_storage?: string }>(ENDPOINTS.vaultUnlock, {
        method: 'POST',
        headers: session ? { Authorization: `Bearer ${session.token}` } : {},
        body: JSON.stringify({ vault_id: vaultStatus?.vault_id, recovery_code: recoveryCodeInput.trim() }),
      });
      if (!unlocked.key_handle) throw new Error('The vault did not return a valid unlock handle.');
      setVaultKeyHandle(unlocked.key_handle);
      setVaultKeyStorage(unlocked.key_storage ?? "");
      setBackupMsg("✅ 保险库已成功解锁！");
      setRecoveryCodeInput(''); setGeneratedRecoveryCode(null);
      await checkRuntime();
      await checkVaultStatus();
    } catch (error) { setVaultKeyHandle(''); setVaultKeyStorage(''); setWalletError(message(error)); }
    finally { setWalletBusy(false); operationLock.current = false; }
  }

  async function handleCreateBackup() {
    if (!session || !backendReady || operationLock.current) return;
    operationLock.current = true;
    setStagedRestore(null); setRestored(false); setRestoreSummary(null);
    setBackupBusy(true); setWalletError(''); setBackupMsg(''); setBackupStage('queued');
    try {
      await checkRuntime();
      const finalRecord = await createEncryptedBackup(
        session.token, vaultStatus?.vault_id || '', vaultKeyHandle, setBackupStage,
      );
      await checkRuntime();
      setSelectedBackup(finalRecord.backup_id); setImportedSnapshot(null);
      setBackupMsg(
        { zh: `✅ 加密运行数据快照已保存！ID: ${finalRecord.backup_id}（${finalRecord.byte_size} 字节，${finalRecord.manifest?.total_files ?? 0} 个文件，SHA-256: ${finalRecord.snapshot_hash.slice(0, 12)}…）`, en: `✅ Encrypted runtime snapshot saved! ID: ${finalRecord.backup_id} (${finalRecord.byte_size} bytes, ${finalRecord.manifest?.total_files ?? 0} files, SHA-256: ${finalRecord.snapshot_hash.slice(0, 12)}…)` }
      );
      await loadBackups(session.token);
      await checkVaultStatus();
    } catch (error) { setWalletError(message(error)); }
    finally { setBackupBusy(false); setBackupStage(''); operationLock.current = false; }
  }

  async function handlePrepareRestore(backupId?: string) {
    if (!session || !backendReady || operationLock.current) return;
    operationLock.current = true;
    setStagedRestore(null); setRestored(false); setRestoreSummary(null);
    setRestoreProjects([]); setRestoreProjectsError(''); setRestoreSourceProjectId('');
    setRestoreBindingPlan(null); setRestoreBindingResult(null);
    setBackupBusy(true); setWalletError(''); setBackupMsg(''); setStagedRestore(null);
    try {
      await checkRuntime();
      const targetId = importedSnapshot?.backup_id || backupId || selectedBackup || backups[0]?.backup_id;
      if (!targetId) throw new Error("未找到可用备份，请先创建一次备份。");
      const res = await request<StagedRestore>(ENDPOINTS.restorePrepare, {
        method: 'POST', timeoutMs: 60_000,
        headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({
          backup_id: targetId,
          recovery_code: recoveryCodeInput.trim() || undefined,
          key_handle: recoveryCodeInput.trim() ? undefined : vaultKeyHandle || undefined,
          encrypted_payload_b64: importedSnapshot?.encrypted_payload_b64,
        }),
      });
      await checkRuntime();
      if (!res.job_id || res.status !== 'staged') throw new Error('Restore preparation has not passed verification.');
      setStagedRestore(res);
      const shaShort = (res.bundle_sha256 || '').slice(0, 12) || '—';
      setBackupMsg({ zh: `🔍 阶段一验证通过：已在新目录校验 ${res.files_count ?? 0} 个文件（SHA-256: ${shaShort}…），原数据目录完好。请点击“确认启用”完成切换。`, en: `🔍 Stage 1 verified: ${res.files_count ?? 0} files checked in a new directory (SHA-256: ${shaShort}…). Original data is intact. Select Activate restore to finish.` });
    } catch (error) { setWalletError(message(error)); }
    finally { setBackupBusy(false); operationLock.current = false; }
  }

  async function loadRestoreProjects(jobId: string, token: string) {
    setRestoreProjectsBusy(true); setRestoreProjectsError('');
    try {
      await checkRuntime();
      const result = await request<{ restore_job_id: string; projects: RestoreProjectOption[] }>(
        ENDPOINTS.restoreProjects(jobId), { headers: { Authorization: `Bearer ${token}` } },
      );
      await checkRuntime();
      if (result.restore_job_id !== jobId || !Array.isArray(result.projects)) throw new Error('Restored project identities could not be verified.');
      setRestoreProjects(result.projects);
      setRestoreSourceProjectId(previous => result.projects.some(item => item.project_id === previous)
        ? previous : result.projects[0]?.project_id || '');
    } catch (error) {
      setRestoreProjects([]); setRestoreSourceProjectId(''); setRestoreProjectsError(message(error));
    } finally { setRestoreProjectsBusy(false); }
  }

  async function handleActivateRestore() {
    if (!session || !stagedRestore || operationLock.current) return;
    operationLock.current = true;
    setBackupBusy(true); setWalletError(''); setBackupMsg('');
    try {
      await checkRuntime();
      const res = await request<{
        status: string;
        files_restored: number;
        tools_rebound: string[];
      }>(ENDPOINTS.restoreActivate, {
        method: 'POST', timeoutMs: 60_000,
        headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({
          job_id: stagedRestore.job_id,
          restore_job_id: stagedRestore.job_id,
          approved: true,
        }),
      });
      if (res.status !== 'awaiting_host_readback') throw new Error('Restore activation has not been confirmed.');
      setBackupMsg({ zh: `✅ 恢复已启用，原生读回待验证！已还原 ${res.files_restored} 个记忆与状态文件，已重新绑定工具: ${res.tools_rebound.join('、') || '无'}`, en: `✅ Restore activated; native readback pending. ${res.files_restored} memory and state files restored; tools rebound: ${res.tools_rebound.join(', ') || 'none'}` });
      setStagedRestore(null);
      setBackups([]); setSelectedBackup('');
      setRestoreBindingPlan(null); setRestoreBindingResult(null);
      setVaultKeyHandle(''); setVaultKeyStorage('');
      setGeneratedRecoveryCode(null); setRecoveryCodeInput('');
      const refreshed = await discover();
      if (!sameRuntime(runtime, refreshed)) throw new Error('Restore activated, but the workspace could not be verified after refresh. Reconnect before continuing.');
      await loadBackups(session.token);
      setRestored(true); setRestoreSummary({ files: res.files_restored, job_id: stagedRestore.job_id });
      await loadRestoreJobs(session.token, stagedRestore.job_id);
      setReadbackReport({ tool_id: '', marker: '', session_id: '' });
    } catch (error) { setWalletError(message(error)); }
    finally { setBackupBusy(false); operationLock.current = false; }
  }

  const [step, setStep] = useState(0);
  const [presentation, setPresentation] = useState<'play' | 'record' | null>(null);
  const [scanned, setScanned] = useState(false);
  const [operatorOpen, setOperatorOpen] = useState(false);
  const [exportBusy, setExportBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const detected = discovery?.tools.filter(tool => tool.discovered || ['available', 'app_present'].includes(tool.host_probe?.status ?? '')) ?? [];
  const backendReady = Boolean(runtime && discovery && !discovering);
  const managementBusy = discovering || registering || bindingTool !== null || Boolean(actionBusy) || walletBusy || backupBusy || exportBusy || restoreProjectsBusy || restoreJobsBusy || restoreJobDetailBusy;
  const walletOperationBusy = walletBusy || backupBusy || exportBusy;
  const titles = ['Auto-discover', 'Add a tool', 'Workflow & memory', 'Local backup', 'Restore backup'].map(t);
  const subtitles = ['Local Agent / IDE / CLI', 'Manual registration', 'One unified workspace', 'Encrypted snapshot', 'Verify, then activate'].map(t);
  const captions = ['Discover the tools you already use, in one local workspace.', 'Add a local app or path when automatic discovery needs a hand.', 'Keep one workflow and one memory, with sources and scope preserved.', 'Free local backup and recovery. No wallet or internet required.', 'Verify the snapshot in a new workspace, then activate the restored context.'].map(t);

  async function recordReadback(event: React.FormEvent) {
    event.preventDefault();
    const restoreJobId = restoreJobDetail?.restore_job_id;
    if (!session || !restoreJobId || restoreJobDetail.status !== 'awaiting_host_readback' || !backendReady || restoreJobDetail.evidence?.manual_report || operationLock.current) return;
    operationLock.current = true; setBackupBusy(true); setWalletError('');
    try {
      await checkRuntime();
      const result = await request<{ status: string; verified: boolean; evidence_type: string }>(ENDPOINTS.restoreVerify, {
        method: 'POST', headers: { Authorization: `Bearer ${session.token}` },
        body: JSON.stringify({ restore_job_id: restoreJobId, tool_id: readbackReport.tool_id, marker: readbackReport.marker.trim(), session_id: readbackReport.session_id.trim() }),
      });
      await checkRuntime();
      if (result.status !== 'awaiting_host_readback' || result.verified !== false || result.evidence_type !== 'manual_report') throw new Error('Native readback status has not been confirmed.');
      setReadbackReport({ tool_id: '', marker: '', session_id: '' });
      setBackupMsg({ zh: '人工报告已登记；原生读回仍待验证。实际任务结果请在原生工具中验证。', en: 'Manual report recorded; native readback is still pending. Verify actual task results in the native tool.' });
      await loadRestoreJobs(session.token, restoreJobId);
    } catch (error) { setWalletError(message(error)); }
    finally { setBackupBusy(false); operationLock.current = false; }
  }

  async function exportBackup() {
    if (!session || !backups.length || operationLock.current) return;
    operationLock.current = true; setExportBusy(true); setWalletError('');
    try {
      await checkRuntime();
      const file = await request<SnapshotFile>(ENDPOINTS.backupDownload(selectedBackup || backups[0].backup_id), { headers: { Authorization: `Bearer ${session.token}` }, timeoutMs: 60_000 });
      await checkRuntime();
      await validateSnapshot(file);
      downloadFile(JSON.stringify(file, null, 2), PRODUCT.snapshotFilename, 'application/json');
    } catch (error) { setWalletError(message(error)); }
    finally { setExportBusy(false); operationLock.current = false; }
  }

  async function importBackup(file?: File) {
    if (!file || operationLock.current) return;
    operationLock.current = true; setExportBusy(true); setStagedRestore(null); setRestored(false); setRestoreSummary(null); setImportedSnapshot(null); setWalletError(''); setBackupMsg('');
    try {
      if (file.size > 24 * 1024 * 1024) throw new Error('Snapshot exceeds 24 MB.');
      const snapshot = await validateSnapshot(JSON.parse(await file.text()));
      setImportedSnapshot(snapshot); setRecoveryCodeInput('');
      setBackupMsg('Imported encrypted file. Enter your separately saved recovery code.');
    } catch (error) { setWalletError(message(error)); }
    finally { setExportBusy(false); operationLock.current = false; if (fileInput.current) fileInput.current.value = ''; }
  }

  async function resetView() {
    if (managementBusy || walletOperationBusy) return;
    if (session) await logout();
    setScanned(false); setStep(0); setInput('Cursor'); setRegistration(null); setPlan(null); setBindingResult(null); setRestoreBindingPlan(null); setRestoreBindingResult(null); setRestoreProjects([]); setRestoreProjectsError(''); setRestoreSourceProjectId(''); setManualTool(''); setImportedSnapshot(null); setSelectedBackup(''); setStagedRestore(null); setRestored(false); setRestoreSummary(null); setWalletError(''); setBackupMsg(''); setWorkflowError(''); setContextPreview(null); setActionResult(null);
    await discover();
  }

  useEffect(() => {
    const handleKey = (event: KeyboardEvent) => {
      if (event.repeat || (event.target as HTMLElement)?.matches?.('input,textarea,select,[contenteditable="true"]') || !event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.code === 'KeyO') { event.preventDefault(); setOperatorOpen(value => !value); }
      if ((event.code === 'KeyP' || event.code === 'KeyR') && !managementBusy && !walletOperationBusy) {
        event.preventDefault(); setOperatorOpen(false); setPresentation(event.code === 'KeyP' ? 'play' : 'record');
      }
    };
    window.addEventListener('keydown', handleKey);
    return () => window.removeEventListener('keydown', handleKey);
  }, [managementBusy, walletOperationBusy]);

  useEffect(() => {
    document.querySelectorAll?.('.unified-details').forEach(detail => { (detail as HTMLDetailsElement).open = false; });
  }, [step]);

  async function downloadDemo() {
    try {
      const { demoHtml } = await import('./demo-reference');
      downloadFile(demoHtml, 'Flowmory.html', 'text/html');
    } catch (error) {
      if (step >= 3) setWalletError(message(error)); else setToolError(message(error));
    }
  }

  const heading = (title: string, sub: string, badge: string) => <><div className="headline"><h1>{t(title)}</h1><span className="badge">{t(badge)}</span></div><p className="sub">{t(sub)}</p></>;
  const projectControls = (id: string) => <details className="advanced"><summary>{t("Project & runtime details")}</summary>
    <p className="small-copy">{runtime ? `${t(runtime.demo ? 'Isolated workspace' : 'Local workspace')} · ${runtime.instance_id} · ${runtime.data_root_id}` : t('Local service unavailable. Operations are disabled.')}</p>
    <label htmlFor={id}>{t("Project to connect")}</label><input id={id} value={projectPath} disabled={!backendReady || managementBusy} onChange={event => { setProjectPath(event.target.value); setPlan(null); setBindingResult(null); setRestoreBindingPlan(null); setRestoreBindingResult(null); }} />
  </details>;
  const planCanApply = Boolean(runtime?.demo || (plan?.restore_job_id && session));
  const planView = <>{plan && <div className="notice" role="region" aria-label={t("Connection plan preview")}>
    <h2>{t('接入计划预览')}: {plan.tool_id}</h2><p className="path-text">{plan.project_path}</p><p>{t('确认前不会修改工具配置。仅写入所选项目的管理区块，配置成功后仍等待原生读写证据。')}</p>
    {plan.restore_job_id && <p>{t('恢复作业：')}{plan.restore_job_id} · {t('源项目身份：')}{plan.source_project_id}</p>}
    <p>{t('计划有效期：')}{plan.expires_at ? new Date(plan.expires_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN') : '—'}</p>
    {plan.changes?.map(change => <details key={change.path}><summary>{t(change.action === 'create' ? '新建：' : '更新：')}{change.path}</summary><strong>{t("Before")}</strong><pre>{change.before || t('Empty file')}</pre><strong>{t("After")}</strong><pre>{change.after}</pre></details>)}
    {!plan.changes?.length && <ul>{plan.files_to_write.map(path => <li key={path}>{path}</li>)}</ul>}
    <div className="actions"><button className="primary" disabled={!backendReady || !planCanApply || managementBusy} onClick={() => void applyPlan()}>{t('确认接入')}</button><button disabled={managementBusy} onClick={() => setPlan(null)}>{t("Cancel plan")}</button></div>
  </div>}{bindingResult && <details className="notice success"><summary>{t('配置已应用；等待原生验证')}</summary><pre>{JSON.stringify(bindingResult, null, 2)}</pre></details>}</>;
  const restorePlanView = <>{restoreBindingPlan && <div className="notice" role="region" aria-label={t("Connection plan preview")}>
    <h3>{t('接入计划预览')}: {restoreBindingPlan.tool_id}</h3>
    <p>{t('恢复作业：')}{restoreBindingPlan.restore_job_id}</p>
    <p>{t('源项目身份：')}{restoreBindingPlan.source_project_id}</p>
    <p className="path-text">{restoreBindingPlan.target_project_path || restoreBindingPlan.project_path}</p>
    <p>{t('确认前不会修改工具配置。仅写入所选项目的管理区块，配置成功后仍等待原生读写证据。')}</p>
    <p>{t('计划有效期：')}{restoreBindingPlan.expires_at ? new Date(restoreBindingPlan.expires_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN') : '—'}</p>
    {restoreBindingPlan.changes?.map(change => <details key={change.path}><summary>{t(change.action === 'create' ? '新建：' : '更新：')}{change.path}</summary><strong>{t("Before")}</strong><pre>{change.before || t('Empty file')}</pre><strong>{t("After")}</strong><pre>{change.after}</pre></details>)}
    {!restoreBindingPlan.changes?.length && <ul>{restoreBindingPlan.files_to_write.map(path => <li key={path}>{path}</li>)}</ul>}
    <div className="actions"><button className="primary" disabled={!backendReady || !session || managementBusy} onClick={() => void applyPlan(true)}>{t('确认接入')}</button><button disabled={managementBusy} onClick={() => setRestoreBindingPlan(null)}>{t("Cancel plan")}</button></div>
  </div>}{restoreBindingResult && <details className="notice success" open><summary>{t('配置已应用；等待原生验证')}</summary><pre>{JSON.stringify(restoreBindingResult, null, 2)}</pre></details>}</>;
  const localToolbar = <div className="toolbar"><span>{session ? t('Local access enabled') : t('Enable access on this computer to continue.')}</span><button id={step === 3 ? 'connect' : undefined} onClick={() => void (session ? logout() : login())} disabled={!backendReady || walletOperationBusy}>{walletBusy ? t('Please wait…') : session ? t('Lock local access') : t('Enable local access')}</button></div>;
  const recoveryDownload = <a href={`/${PRODUCT.recoveryFilename}`} download={PRODUCT.recoveryFilename}>{t('Download offline recovery tool')}</a>;

  const languageSwitch = <button id="language-toggle" className="language-toggle" type="button" onClick={() => setLanguage(language === 'en' ? 'zh' : 'en')} aria-label={language === 'en' ? '切换为中文' : 'Switch to English'} title={language === 'en' ? '切换为中文' : 'Switch to English'}><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><circle cx="12" cy="12" r="9" /><ellipse cx="12" cy="12" rx="4" ry="9" /><path d="M3 12h18M5 7h14M5 17h14" /></svg><span>{language === 'en' ? '中文' : 'EN'}</span></button>;

  if (presentation) return <Suspense fallback={<main className="shell"><header className="top">{languageSwitch}</header></main>}><Walkthrough language={language} languageSwitch={languageSwitch} record={presentation === 'record'} onClose={() => setPresentation(null)} /></Suspense>;

  return <><main className="shell" data-workspace-shell="connected">
    <header className="top"><div className="brand"><div className="mark" aria-hidden="true">{t("F")}</div><div><strong>{t("Flowmory")}</strong><small>{t("One workflow. One memory. Across your AI tools.")}</small></div></div>
      {languageSwitch}
    </header>
    <aside id="operator-panel" className={`operator-panel ${operatorOpen ? '' : 'hidden'}`} aria-label={t("Recording controls")} aria-hidden={!operatorOpen}><div className="top-actions"><button id="play" disabled={managementBusy || walletOperationBusy} onClick={() => { setOperatorOpen(false); setPresentation('play'); }}>{t("▶ Play 55s")}</button><button id="record" className="primary" disabled={managementBusy || walletOperationBusy} onClick={() => { setOperatorOpen(false); setPresentation('record'); }}>{t("Save video")}</button><button id="save-html" onClick={() => void downloadDemo()}>{t("Download HTML")}</button><button id="reset" disabled={managementBusy || walletOperationBusy} onClick={() => void resetView()}>{t("Reset")}</button></div></aside>
    <div className="stage"><aside className="sidebar"><p className="eyebrow">{t("CONNECTED WORKSPACE")}</p>
      {workspaceNavigation({ items: titles.map((label, index) => ({ label, hint: subtitles[index] })), currentStep: step, onSelect: setStep, label: t('工作区步骤') })}
      <div className="sidebar-note">{t("Your tools change.")}<br />{t("Your context stays.")}</div>
    </aside>
    <div className="content" id="content" aria-label={t("Workspace functionality")}>
      <section id="step-0" hidden={step !== 0} aria-label={titles[0]}>
        {heading('Local tools & automation', 'Auto-discover known apps, command-line tools and configuration folders.', '01 / DISCOVERY')}
        <div className="toolbar"><span><span className="dot inline-dot" />{discovering ? t('Checking local tools…') : discovery ? scanned ? `${detected.length} ${t('tools discovered in the local workspace')}` : t('Ready to scan the local workspace') : t('Local service unavailable')}</span><button id="scan" className="primary" disabled={managementBusy || walletOperationBusy} onClick={() => { setScanned(true); void discover(); }}>{discovering ? t('Scanning…') : scanned && discovery ? t('Scan again') : t('Scan local tools')}</button></div>
        <div id="tool-list">{discovering ? <div className="empty">{t("Checking known app, CLI and configuration locations…")}<div className="scan-bar"><div /></div></div> : !scanned || !detected.length ? <div className="empty">{t("Agent · IDE · CLI")}<br /><br />{t("Your existing tools, connected by one evidence layer.")}</div> : detected.map(tool => <div className="row" key={tool.tool_id}><div className="tool-icon">{tool.display_name.slice(0, 2)}</div><div className="tool-copy"><strong>{tool.display_name}</strong><small>{tool.surfaces?.join(' / ') || t('Agent / IDE / CLI')} · {tool.host_probe?.locator || t('Known local configuration')}</small></div><span className="badge">{statusLabel(tool.coverage_status || 'discovered')}</span></div>)}</div>
        <div className="notice">{t("A local service checks known app, executable and configuration paths. Discovery does not yet confirm context use.")}</div>
        <details className="advanced"><summary>{t("Tool integration details")}</summary><p className="small-copy">{t("Automation:")} {statusLabel(discovery?.automation.status || discovery?.automation.core_status)}</p>{detected.map(tool => <div className="detail" key={tool.tool_id}><strong>{tool.display_name}</strong><p>{t("Location:")} {statusLabel(tool.host_probe?.status || 'discovered')}  · {t("Configuration:")} {statusLabel(tool.configured ? 'configured_unverified' : 'not_configured')}</p><p>{t("Memory capture:")} {statusLabel(tool.capture_status)}  · {t("Context delivery:")} {statusLabel(tool.delivery_status)}</p>{tool.status_reason && <p>{systemText(tool.status_reason, language)}</p>}<button disabled={!backendReady || !runtime?.demo || managementBusy || !projectPath.trim()} onClick={() => void previewPlan(tool.tool_id)}>{t('预览接入计划')}</button></div>)}</details>
        <details className="advanced" id="native-hook-guidance"><summary>{t('原生 Hook 配置、信任与回调')}</summary>
          <ol>
            <li><strong>{t('检查配置状态')}</strong> — {t('检查 flowmory hub install-ide-hooks 的安装输出及其报告的配置文件；updated / already current 只证明配置状态。项目绑定状态不能代替原生 Hook 安装检查。')}</li>
            <li><strong>{t('宿主信任或批准')}</strong> — {t('如果工具要求信任确认或批准，请在该工具中完成；Flowmory 无法从配置文件推断此状态。')}</li>
            <li><strong>{t('检查真实回调')}</strong> — {t('在宿主中运行一次受支持的生命周期操作，再检查采集或交付证据。发现工具、写入配置和手工报告都不等于真实回调。')}</li>
          </ol>
        </details>
        {projectControls('binding-project')}{planView}
      </section>
      <section id="step-1" hidden={step !== 1} aria-label={titles[1]}>
        {heading('Add a local tool', 'Enter an app name or a local path. Recognized tools can use their existing adapters.', '02 / MANUAL')}
        <form id="manual-form" className="form" onSubmit={event => void register(event)}><input id="tool-input" aria-label={t("App name or local path")} placeholder={t("App name or local path, e.g. Cursor")} value={input} maxLength={2048} required disabled={!backendReady || managementBusy} onChange={event => { setInput(event.target.value); setRegistration(null); setPlan(null); setBindingResult(null); }} /><button id="register-tool" className="primary" type="submit" disabled={!backendReady || managementBusy || !input.trim()}>{registering ? t('Registering…') : t('Register tool')}</button></form>
        <p className="sub">{t("Example: Cursor · /Applications/Cursor.app")}</p>
        <div id="manual-result">{registration ? <><div className="row"><div className="tool-icon">{registration.input.slice(0, 2)}</div><div className="tool-copy"><strong>{registration.input}</strong><small>{registration.resolved_path || systemText(registration.reason || 'Registered input', language)}</small></div><span className="badge">{registration.matched_tools.length ? t('Registered · known adapter') : t('Registered · adapter required')}</span></div><details className="advanced" open><summary>{t("Preview connection")}</summary><label htmlFor="manual-tool">{t("Choose an adapter")}</label><select id="manual-tool" value={manualTool} disabled={!backendReady || managementBusy} onChange={event => { setManualTool(event.target.value); setPlan(null); }}><option value="">{t("Choose a tool")}</option>{discovery?.tools.map(tool => <option key={tool.tool_id} value={tool.tool_id}>{tool.display_name}</option>)}</select><button disabled={!backendReady || !runtime?.demo || managementBusy || !manualTool || !projectPath.trim()} onClick={() => void previewPlan(manualTool)}>{t('预览接入计划')}</button></details></> : <div className="empty">{t("Supplement automatic discovery with a known local tool.")}</div>}</div>
        <div className="notice">{t("Known adapters are matched by identity. Unknown tools remain registered with “Adapter required”. Configuration changes require a preview and confirmation.")}</div>
        {!!discovery?.manual_inputs.length && <details className="advanced"><summary>{t("Registered tools")} ({discovery.manual_inputs.length})</summary>{discovery.manual_inputs.map((item, index) => <div className="detail" key={`${item.input}-${index}`}><strong>{item.input}</strong><small>{statusLabel(item.management_status)} · {systemText(item.detail, language)}</small></div>)}</details>}
        {projectControls('manual-project')}{planView}
      </section>
      <section id="step-2" hidden={step !== 2} aria-label={titles[2]}>
        {heading('My workflow & my memory', 'One current workflow. One current memory. Sources and project scope stay traceable.', '03 / UNIFIED')}
        <UnifiedOverview language={language} snapshot={unified} loading={unifiedLoading} error={display(unifiedError)} onPage={offset => void loadUnified(offset)} />
        <RecallSearch enabled={backendReady && Boolean(session)} token={session?.token}
          projectPath={projectPath || runtime?.project?.path || undefined} language={language} />
        <details className="advanced"><summary>{t("Collect, review & publish")}</summary>
            <div className="demo-actions">
              <button type="button" className="button-primary" disabled={!backendReady || !runtime?.capabilities?.collect || managementBusy} onClick={() => void workflowAction(ENDPOINTS.collect, '整理本轮结果')}>{t("整理本轮结果")}</button>
              <button type="button" className="button-secondary" disabled={!backendReady || !runtime?.capabilities?.publish || managementBusy} onClick={() => void workflowAction(ENDPOINTS.publish, '发布已准入内容')}>{t("发布已准入内容")}</button>
              <button type="button" className="button-secondary" disabled={!backendReady || !runtime?.capabilities?.context_preview || managementBusy} onClick={() => void previewContext()}>{t("预览续接上下文")}</button>
            </div>
            <p className="small-copy">{t("刷新只读取当前状态；整理采集本轮结果；发布只纳入符合准入规则的内容。")}</p>
            {actionBusy && <p className="small-copy" role="status">{t(actionBusy)} · {t("处理中…")}</p>}
            {workflowError && <p className="error-message" role="alert">{display(workflowError)}</p>}
            {actionResult && <div className="result-message" role="status">
              <strong>{t(actionResult.label)} · {statusLabel(String(actionResult.result.status || 'unknown'))}</strong>
              {actionResult.result.unchanged === true && <p>{t("无变化，保留当前版本")}</p>}
              {typeof actionResult.result.release_id === 'string' && <p className="path-text">{t("版本：")}{actionResult.result.release_id}</p>}
              {Array.isArray(actionResult.result.processed) && <p>{t("已整理事件：")}{actionResult.result.processed.length} · {t("候选：")}{Number(actionResult.result.candidate_count || 0)}</p>}
              <details><summary>{t("实际执行结果")}</summary><pre>{JSON.stringify(actionResult.result, null, 2)}</pre></details>
            </div>}
            {contextPreview && <details className="demo-evidence" open><summary>{t("Claude Code 可取得的上下文预览")}</summary>
              <p className="small-copy">{t("预览不会启动原生会话，也不代表已读回或已使用。")}</p><p>{t('接续状态：')}{statusLabel(contextPreview.status)}</p><p>{t("版本：")}{contextPreview.release_id || '—'}</p><pre>{contextPreview.markdown}</pre></details>}
            <details className="demo-evidence"><summary>{t("候选审核")}{candidates ? ` (${candidates.items.length})` : ''}</summary>
              {!candidates?.items.length && <p>{t("尚无合格流程候选；已有项目事实仍可按准入规则发布。")}</p>}
              {candidates?.reason && <p>{systemText(candidates.reason, language)}</p>}
              {!!candidates?.gaps?.length && <ul>{candidates.gaps.map(gap => <li key={gap}>{systemText(gap, language)}</li>)}</ul>}
              {candidates?.items.map(candidate => <article className="candidate-row" key={`${candidate.kind}-${candidate.id}`}>
                <p>{candidate.statement}</p><small>{candidate.kind} · {candidate.state} · {candidate.project_ids.join(' · ')}</small>
                <details><summary>{t("来源证据")}</summary><p className="path-text">{candidate.evidence_ids.join(' · ') || '—'}</p></details>
                <div className="demo-actions"><button className="button-secondary" type="button" disabled={!backendReady || !runtime?.capabilities?.review || managementBusy || !candidate.can_review}
                  onClick={() => void workflowAction(ENDPOINTS.reviewCandidate(candidate.id), '接受候选', { decision: 'accept' })}>{t("接受候选")}</button>
                  <button className="button-secondary" type="button" disabled={!backendReady || !runtime?.capabilities?.review || managementBusy || !candidate.can_review}
                    onClick={() => void workflowAction(ENDPOINTS.reviewCandidate(candidate.id), '拒绝候选', { decision: 'reject' })}>{t("拒绝候选")}</button></div>
              </article>)}
            </details>
            {runtime?.native_status && <div className="demo-evidence" aria-label={t("原生会话证据")}>
              <h4>{t("原生会话证据")}</h4>
              <p className="small-copy">{t("宿主回调、任务完成、测试结果与上下文使用分别核验。")}</p>
              <div className="native-progress">
                {([runtime.native_status.codex && !runtime.native_status.codex_app
                  ? ['Codex (legacy hook)', runtime.native_status.codex] as const
                  : ['Codex App', runtime.native_status.codex_app] as const,
                  ['Claude Code CLI', runtime.native_status.claude_code]] as const).map(([name, result]) => <article key={name}>
                  <strong>{name}</strong>
                  <p>{t("任务完成：")}{t(result?.task_completed === true ? "已完成" : result?.historical_task_completed ? "历史已完成" : "尚未完成")}</p>
                  {result?.historical_task_completed && <p>{t('历史任务已完成；当前代码或上下文需要重新核验。')}</p>}
                  <p>{t("测试结果：")}{statusLabel(result?.test_exit_code === 0 ? 'passed' : typeof result?.test_exit_code === 'number' ? 'failed' : 'unknown')}</p>
                  {name === 'Claude Code CLI' && <p>{t("本轮上下文使用：")}{statusLabel(result?.readback_verified === true ? 'verified' : 'unverified')}</p>}
                  {name === 'Codex App' && <>
                    <p>{t('显式接续报告核验：')}{statusLabel(result?.app_result_verified === true ? 'verified' : 'unverified')}</p>
                    <p className="small-copy">{t('报告和独立代码检查通过，不构成 App 原生读取证明。')}</p>
                    <p>{t('App 自动回调：')}{statusLabel(result?.native_callback_verified === true ? 'verified' : 'unverified')}</p>
                  </>}
                  {result?.session_id && <small className="path-text">{t("会话：")}{result.session_id}</small>}
                  {result?.release_id && <small className="path-text">{t("版本：")}{result.release_id}</small>}
                </article>)}
              </div>
              <details><summary>{t("展开原生诊断详情")}</summary><pre>{JSON.stringify(runtime.native_status, null, 2)}</pre></details>
            </div>}


        </details><details className="advanced"><summary>{t("Captured results & native evidence")}</summary>
            <div style={{ marginTop: '1rem', display: 'grid', gap: '1rem' }}>
              <div style={{ background: 'rgba(255,255,255,0.03)', padding: '1rem', borderRadius: '8px' }}>
                <h4 style={{ margin: '0 0 0.5rem 0' }}>{t("📋 最近采集结果（工作记忆流水线）")}</h4>
                <p className="small-copy">
                  {t("上次采集时间：")}{workflow?.last_capture_at ? new Date(workflow.last_capture_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN') : t("尚无采集事件")}
                  {workflow?.last_capture_error && ` | ⚠️ ${language === 'en' ? 'Capture error: ' : '采集异常：'}${systemText(workflow.last_capture_error, language)}`}
                </p>
                {(!workflow?.recent_results || workflow.recent_results.length === 0) ? (
                  <p className="empty-state">{t("尚未采集到工作结果。通过工具执行任务或执行 CLI 即可自动捕获。")}</p>
                ) : (
                  <div style={{ display: 'grid', gap: '0.75rem', marginTop: '0.5rem' }}>
                    {workflow.recent_results.map((res) => (
                      <article key={res.event_id} style={{ borderBottom: '1px solid rgba(255,255,255,0.1)', paddingBottom: '0.5rem' }}>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <strong>{res.task}</strong>
                          <span className="badge">{res.tool}</span>
                        </div>
                        <details><summary>{t("来源证据")}</summary><p className="path-text">{res.event_id} · {res.project_id || '—'} · {res.session_id || '—'} · {res.task_id || '—'}</p>
                          {res.timestamp && <p>{new Date(res.timestamp).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN')}</p>}
                          {(res.evidence_path || res.source_path) && <p className="path-text">{res.evidence_path || res.source_path}</p>}
                          {typeof res.source === 'string' ? <p>{res.source}</p> : res.source && <>
                            {res.source.kind && <p>{t("来源类型：")}{res.source.kind}</p>}
                            {res.source.path && <p className="path-text">{res.source.path}</p>}
                            {(res.source.host_proof || res.source.delivery) && <details><summary>{t("宿主与上下文诊断")}</summary><pre>{JSON.stringify({ host_proof: res.source.host_proof, delivery: res.source.delivery }, null, 2)}</pre></details>}
                          </>}
                          {!!res.risks?.length && <p>{t("风险：")}{res.risks.join(' · ')}</p>}
                          {!!res.open_questions?.length && <p>{t("待办：")}{res.open_questions.join(' · ')}</p>}
                        </details>
                        {res.changes && res.changes.length > 0 && (
                          <p className="tool-detail">{t("修改：")}{res.changes.join('；')}</p>
                        )}
                        {res.verification && res.verification.length > 0 && (
                          <p className="tool-detail">{t("验证：")}{res.verification.join('；')} · {statusLabel(res.verification_status)}</p>
                        )}
                      </article>
                    ))}
                  </div>
                )}
              </div>

              {workflow?.pending_risks && workflow.pending_risks.length > 0 && (
                <div style={{ background: 'rgba(239,68,68,0.08)', padding: '1rem', borderRadius: '8px' }}>
                  <h4 style={{ margin: '0 0 0.5rem 0', color: '#f87171' }}>{t("⚠️ 待办事项与未决风险")}</h4>
                  <ul style={{ margin: 0, paddingLeft: '1.2rem', color: '#fca5a5' }}>
                    {workflow.pending_risks.map((risk, i) => (
                      <li key={i}>{risk}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>

        </details>
      </section>
      <section id="step-3" hidden={step !== 3} aria-label={titles[3]}>
        {heading('Local encrypted backup', 'Free local backup and recovery. No wallet or internet required.', '04 / BACKUP')}
        {step === 3 && localToolbar}
        <div className="two"><article className="card"><h2>{t("Encrypted snapshot")}</h2><p>{t("A copy of your workflow and memory")}</p><div className="kv"><span>{t("Encryption")}</span><strong>{t("AES-256-GCM")}</strong></div><div className="kv"><span>{t("Active memory entries")}</span><strong>{unified?.available ? unified.memory.total_count ?? '—' : '—'}</strong></div><div className="kv"><span>{t("Destination")}</span><strong>{t("Downloadable local file")}</strong></div>
          {session && !vaultStatus?.initialized && <div className="actions"><button disabled={walletOperationBusy || !backendReady} onClick={() => void handleVaultSetup()}>{t("Initialize encrypted vault")}</button></div>}
          {session && vaultStatus?.initialized && !vaultKeyHandle && <div className="unlock"><label htmlFor="unlock-code">{t("Recovery code")}</label><input id="unlock-code" type="password" autoComplete="off" value={recoveryCodeInput} onChange={event => setRecoveryCodeInput(event.target.value)} /><button disabled={walletOperationBusy || !recoveryCodeInput.trim()} onClick={() => void handleVaultUnlock()}>{t("Unlock vault")}</button></div>}
          {vaultKeyHandle && vaultKeyStorage === 'macos-keychain' && <p role="status">{t("密钥受 macOS Keychain 保护。")}</p>}
          {vaultKeyHandle && vaultKeyStorage === 'session-only' && <p className="notice" role="status">{t("本次仅在内存中解锁。系统密钥存储不可用；锁定或重启后需要再次输入恢复码。")}</p>}
          <div className="actions"><button id="backup" className="primary" disabled={!backendReady || !session || !vaultKeyHandle || walletOperationBusy || !discovery?.capabilities.backup} onClick={() => void handleCreateBackup()}>{backupBusy && backupStage ? `${t('Encrypting…')} (${stageLabel(backupStage, language)})` : t('Create encrypted backup')}</button>{backups.length > 0 && <button id="download" disabled={walletOperationBusy || !session} onClick={() => void exportBackup()}>{t("Download snapshot")}</button>}</div>
        </article><article className="card"><h2>{t("Recovery access")}</h2><p>{t("Save this recovery code separately from the encrypted file.")}</p>{generatedRecoveryCode ? <><div className="recover-code" id="recovery-code">{generatedRecoveryCode}</div><span className="badge">{t("Keep offline")}</span></> : <div className="empty recovery-empty">{t("Recovery code appears when the vault is initialized.")}</div>}</article></div>
        {!!backups.length && <details className="advanced"><summary>{t("Saved snapshots")} ({backups.length})</summary>{backups.map(backup => <div className="kv" key={backup.backup_id}><code>{backup.backup_id}</code><span>{backup.byte_size}  {t("bytes")} · {new Date(backup.created_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN')}</span></div>)}</details>}
        <div className="notice"><p>{t('Save three things: the downloaded snapshot, your separately stored recovery code, and the offline recovery tool.')}</p>{recoveryDownload}<p>{t('Open the saved HTML in Chrome or Edge without internet. Select your snapshot and enter the recovery code to download verified files as a .tar.gz archive.')}</p><p>{t('Backups contain Flowmory working data, not your whole computer. Encrypted snapshots are limited to 16 MB.')}</p></div>
      </section>
      <section id="step-4" hidden={step !== 4} aria-label={titles[4]}>
        {heading('Restore to a new workspace', 'Decrypt and verify first. Activate the recovered context only after confirmation.', '05 / RESTORE')}
        {step === 4 && localToolbar}
        <div className="two"><article className="card"><h2>{t("Backup source")}</h2><p>{importedSnapshot || backups.length ? t('Encrypted snapshot available') : t('Create a backup in step 04 or import a previously downloaded snapshot.')}</p><div className="kv"><span>{t("Snapshot")}</span><strong>{importedSnapshot?.backup_id || selectedBackup || backups[0]?.backup_id || t('No snapshot')}</strong></div><div className="kv"><span>{t("Verification")}</span><strong>{stagedRestore || restored ? t('Passed · SHA-256 + AES-GCM') : t('Awaiting verification')}</strong></div>
          {backups.length > 1 && !importedSnapshot && <select aria-label={t("Select snapshot")} value={selectedBackup || backups[0].backup_id} disabled={walletOperationBusy} onChange={event => { setSelectedBackup(event.target.value); setStagedRestore(null); setRestored(false); setRestoreSummary(null); setBackupMsg(''); }}>{backups.map(backup => <option key={backup.backup_id} value={backup.backup_id}>{backup.backup_id}</option>)}</select>}
          <div className="actions"><button id="prepare" className="primary" disabled={!backendReady || !session || walletOperationBusy || Boolean(stagedRestore) || restored || (!backups.length && !importedSnapshot) || (!recoveryCodeInput.trim() && !vaultKeyHandle) || !discovery?.capabilities.restore} onClick={() => void handlePrepareRestore()}>{backupBusy ? t('Verifying…') : t('Prepare & verify restore')}</button><button id="import" disabled={walletOperationBusy} onClick={() => fileInput.current?.click()}>{t("Import snapshot")}</button><input type="file" accept=".json,application/json" id="file" ref={fileInput} hidden onChange={event => void importBackup(event.target.files?.[0])} /></div>
          <label htmlFor="restore-code" className="restore-code-label">{t("Recovery code")}</label><input id="restore-code" type="password" autoComplete="off" value={recoveryCodeInput} disabled={walletOperationBusy} placeholder={t("Paste the code saved with your encrypted backup")} onChange={event => { setRecoveryCodeInput(event.target.value); setStagedRestore(null); setRestored(false); setRestoreSummary(null); setBackupMsg(''); }} />
        </article><article className="card"><h2>{t("New workspace")}</h2><p>{t("Verify in a separate staging directory before activation.")}</p><div className="kv"><span>{t("Workflow")}</span><strong>{restored ? t('Restored') : '0'}</strong></div><div className="kv"><span>{t("Memory")}</span><strong>{restored ? t('Restored') : '0'}</strong></div><div className="kv"><span>{t("Files")}</span><strong>{restoreSummary?.files || 0}</strong></div><div className="actions"><button id="activate" className="primary" disabled={!backendReady || !session || !stagedRestore || walletOperationBusy || restored} onClick={() => void handleActivateRestore()}>{restored ? t('Activated') : t('Confirm & activate')}</button></div></article></div>
        <div id="restore-status" className={`notice ${stagedRestore || restored ? 'success' : ''}`}>{restored ? t('✓ Restored context activated. Native tool readback is pending.') : stagedRestore ? t('✓ Integrity and decryption verified. Ready for your confirmation.') : t('Your original workspace stays intact during verification.')}</div>
        {restored && restoreSummary && <article className="card" id="restore-binding">
          <h2>{t('恢复项目绑定')}</h2>
          <p>{t('选择恢复来源、本机现有目录和工具，先预览差异；确认后只写入所选项目。')}</p>
          <label htmlFor="restore-source-project">{t('恢复来源项目')}</label>
          <select id="restore-source-project" value={restoreSourceProjectId} disabled={!session || managementBusy || !restoreProjects.length} onChange={event => { setRestoreSourceProjectId(event.target.value); setRestoreBindingPlan(null); setRestoreBindingResult(null); }}>
            <option value="">{restoreProjectsBusy ? t('正在读取已恢复项目…') : t('选择来源项目')}</option>
            {restoreProjects.map(source => <option key={source.project_id} value={source.project_id}>{source.label} · {source.project_id}</option>)}
          </select>
          {restoreProjectsError && <p className="error-message" role="alert">{display(restoreProjectsError)}</p>}
          {!restoreProjectsBusy && !restoreProjectsError && !restoreProjects.length && <p className="small-copy">{t('未找到已恢复的项目身份。')}</p>}
          <label htmlFor="restore-target-project">{t('本机目标目录')}</label>
          <input id="restore-target-project" value={projectPath} disabled={!backendReady || managementBusy} onChange={event => { setProjectPath(event.target.value); setRestoreBindingPlan(null); setRestoreBindingResult(null); }} />
          <label htmlFor="restore-target-tool">{t('选择工具')}</label>
          <select id="restore-target-tool" value={restoreToolId} disabled={!backendReady || managementBusy} onChange={event => { setRestoreToolId(event.target.value); setRestoreBindingPlan(null); setRestoreBindingResult(null); }}>
            <option value="">{t('请选择工具')}</option>
            {discovery?.tools.map(tool => <option key={tool.tool_id} value={tool.tool_id}>{tool.display_name}</option>)}
          </select>
          <button id="restore-preview" className="primary" disabled={!backendReady || !session || !restoreSummary || !restoreSourceProjectId || !projectPath.trim() || !restoreToolId || managementBusy} onClick={() => void previewPlan(restoreToolId, { jobId: restoreSummary.job_id, sourceProjectId: restoreSourceProjectId })}>{bindingTool === restoreToolId ? t('Verifying…') : t('预览恢复绑定')}</button>
          {restorePlanView}
        </article>}
        {session && <article className="card" id="restore-jobs">
          <div className="toolbar"><h2>{t('恢复作业与读回证据')}</h2><button type="button" disabled={!backendReady || restoreJobsBusy || restoreJobDetailBusy} onClick={() => void loadRestoreJobs(session.token)}>{restoreJobsBusy ? t('正在读取…') : t('刷新恢复作业')}</button></div>
          <p className="small-copy">{t('重新登录后会从本机事务记录恢复作业列表。人工报告、原生读回和事务历史分别显示。')}</p>
          <label htmlFor="restore-job-select">{t('选择恢复作业')}</label>
          <select id="restore-job-select" value={selectedRestoreJobId} disabled={restoreJobsBusy || !restoreJobs.length} onChange={event => {
            const jobId = event.target.value;
            setSelectedRestoreJobId(jobId); setRestoreJobsError('');
            if (jobId) void loadRestoreJob(jobId, session.token); else setRestoreJobDetail(null);
          }}>
            <option value="">{restoreJobsBusy ? t('正在读取…') : t('没有已保存的恢复作业')}</option>
            {restoreJobs.map(job => <option key={job.restore_job_id} value={job.restore_job_id}>{job.restore_job_id} · {statusLabel(job.status)}</option>)}
          </select>
          {restoreJobsError && <p className="error-message" role="alert">{display(restoreJobsError)}</p>}
          {restoreJobDetailBusy && <p role="status">{t('正在读取恢复作业证据…')}</p>}
          {restoreJobDetail && <>
            <div className="kv"><span>{t('恢复状态')}</span><strong>{statusLabel(restoreJobDetail.status)}</strong></div>
            <div className="kv"><span>{t('备份 ID')}</span><code>{restoreJobDetail.backup_id || '—'}</code></div>
            {restoreJobDetail.created_at && <p className="small-copy">{t('作业创建时间：')}{restoreJobDetail.created_at}</p>}
            <div className="demo-evidence" aria-label={t('人工报告')}>
              <h3>{t('人工报告')}</h3>
              <p>{restoreJobDetail.evidence?.manual_report ? t('已记录；这是人工陈述，不是原生读回证明。') : t('尚无人工报告。')}</p>
              {restoreJobDetail.evidence?.manual_report && <p className="small-copy">{restoreJobDetail.evidence.manual_report.tool_id || '—'} · {restoreJobDetail.evidence.manual_report.session_id || '—'} · {restoreJobDetail.evidence.manual_report.reported_at || '—'}</p>}
            </div>
            <div className="demo-evidence" aria-label={t('原生读回')}>
              <h3>{t('原生读回')}</h3>
              <p>{restoreJobDetail.evidence?.native_readback?.verified === true ? t('已通过原生证据核验') : t('无可信原生读回证据，仍待验证。')}</p>
              {restoreJobDetail.evidence?.native_readback?.verified === true && <p className="small-copy">{t('已核验本机记录的宿主回调、批准目录与当前发布；这不证明模型已实际使用上下文。')}</p>}
              {restoreJobDetail.evidence?.native_readback?.evidence && <details><summary>{t('原生证据详情')}</summary><pre>{JSON.stringify(restoreJobDetail.evidence.native_readback.evidence, null, 2)}</pre></details>}
            </div>
            <div className="demo-evidence" aria-label={t('事务历史')}>
              <h3>{t('事务历史')}</h3>
              {restoreJobDetail.evidence?.history?.activation_receipt
                ? <p>{t('存在激活收据（历史记录）；它不证明宿主读取了恢复内容。')} · {restoreJobDetail.evidence.history.activation_receipt.activated_at || '—'} · {restoreJobDetail.evidence.history.activation_receipt.files_restored ?? '—'} {t('个文件')}</p>
                : <p>{t('没有激活收据。')}</p>}
              {restoreJobDetail.evidence?.history?.rollback_receipt && <p>{t('存在回滚收据：')}{restoreJobDetail.evidence.history.rollback_receipt.recovered_at || '—'}</p>}
            </div>
            {restoreJobDetail.status === 'awaiting_host_readback' && restoreJobDetail.evidence?.native_readback?.verified !== true && !restoreJobDetail.evidence?.manual_report && <details className="advanced" open>
              <summary>{t('登记人工读回报告')}</summary>
              <p>{t('此报告不证明原生上下文使用或任务完成。')}</p>
              <form id="readback-form" onSubmit={event => void recordReadback(event)}>
                <label htmlFor="readback-tool">{t('工具')}</label><input id="readback-tool" value={readbackReport.tool_id} disabled={walletOperationBusy || Boolean(restoreJobDetail.evidence?.manual_report)} onChange={event => setReadbackReport({ ...readbackReport, tool_id: event.target.value })} />
                <label htmlFor="readback-session">{t('原生会话标识')}</label><input id="readback-session" value={readbackReport.session_id} disabled={walletOperationBusy || Boolean(restoreJobDetail.evidence?.manual_report)} onChange={event => setReadbackReport({ ...readbackReport, session_id: event.target.value })} />
                <label htmlFor="readback-marker">{t('恢复记忆标记')}</label><input id="readback-marker" value={readbackReport.marker} disabled={walletOperationBusy || Boolean(restoreJobDetail.evidence?.manual_report)} onChange={event => setReadbackReport({ ...readbackReport, marker: event.target.value })} />
                <button type="submit" disabled={!backendReady || walletOperationBusy || Boolean(restoreJobDetail.evidence?.manual_report) || !readbackReport.tool_id || !readbackReport.session_id.trim() || !readbackReport.marker.trim()}>{t('登记人工报告')}</button>
              </form>
            </details>}
          </>}
        </article>}
        <details className="advanced"><summary>{t('How to restore')}</summary><ol><li>{t('Enable local access, then import your downloaded snapshot.')}</li><li>{t('Enter the original recovery code. You do not need to create a new vault.')}</li><li>{t('Prepare and verify, inspect the result, then confirm activation.')}</li><li>{t('恢复后，请在“添加工具”中预览并确认当前项目，再打开 AI 工具读取恢复的内容。')}</li></ol><p>{t('Without Flowmory, use the offline recovery tool to export ordinary files. It does not activate a workspace.')}</p>{recoveryDownload}</details>
        {restored && <div className="end">{t("Different tools. The same working context.")}</div>}
      </section>
      {toolError && step < 3 && <div className="notice error-message" role="alert">{display(toolError)}</div>}
      {walletError && step >= 3 && <div className="notice error-message" role="alert">{display(walletError)}</div>}
      {backupMsg && step >= 3 && <div className={`notice ${step === 3 && backups.length && !walletError ? 'success' : ''}`} id={step === 3 && backups.length ? 'backup-success' : undefined} role="status">{display(backupMsg)}</div>}
    </div></div>

    <div className="progress hidden" aria-hidden="true"><div id="progress" style={{ width: `${step / 4 * 100}%` }} /></div>
    <footer className="footer"><span>{t("Local workspace · API data · Local encryption")}</span><span id="rec-status" className="hidden" aria-hidden="true">{t("Play 55s uses illustrative data.")}</span></footer>
  </main>
    <div className={`caption${step >= 3 ? ' local-recovery-caption' : ''}`} aria-live="polite"><span className="caption-number hidden" aria-hidden="true" id="time">0{step + 1} / 05</span><div className="caption-text" id="caption">{captions[step]}</div></div>
  </>;
}
