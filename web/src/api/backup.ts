import { ENDPOINTS } from './endpoints';
import { request } from './client';

export interface BackupRecord {
  backup_id: string;
  wallet?: string;
  snapshot_hash: string;
  byte_size: number;
  created_at?: string;
  tx_hash?: string;
  manifest?: { total_files?: number };
}

interface BackupJob extends Partial<BackupRecord> {
  job_id?: string;
  status: string;
  stage?: string;
  error?: string;
}

/** Accept success only when the gateway supplies a saved snapshot receipt. */
export async function createEncryptedBackup(
  token: string, vaultId: string, keyHandle: string,
  onStage: (stage: string) => void,
  send = request,
  pause = () => new Promise<void>(resolve => setTimeout(resolve, 400)),
): Promise<BackupRecord> {
  if (!keyHandle || !vaultId) throw new Error('请先解锁加密保险库。');
  const headers = { Authorization: `Bearer ${token}` };
  let job = await send<BackupJob>(ENDPOINTS.backupCreate, {
    method: 'POST', headers, timeoutMs: 60_000,
    body: JSON.stringify({ mode: 'local', vault_id: vaultId, key_handle: keyHandle }),
  });
  const jobId = job.job_id;
  for (let attempt = 0; attempt <= 30; attempt++) {
    onStage(job.stage || job.status);
    if (job.status === 'failed') throw new Error(job.error || '备份作业执行失败');
    if (job.status === 'complete' || job.status === 'succeeded') {
      if (!job.backup_id || !job.snapshot_hash || !(Number(job.byte_size) > 0)) throw new Error('备份回执不完整，请刷新记录核查。');
      return job as BackupRecord;
    }
    if (!jobId || attempt === 30) break;
    await pause();
    job = await send<BackupJob>(ENDPOINTS.backupJob(jobId), { headers });
  }
  throw new Error('备份尚未确认完成，请刷新备份记录后核查。');
}
