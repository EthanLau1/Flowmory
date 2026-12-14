import { useEffect, useRef, useState } from 'react';
import {
  fetchAutoBackupStatus,
  runAutoBackupNow,
  saveAutoBackupPolicy,
  type AutoBackupStatus,
} from './api/item4';
import { displayMessage, errorMessage, type Language, type UiMessage } from './i18n';

interface Props {
  language: Language;
  token?: string;
  vaultReady: boolean;
  onBackupCreated?: () => void | Promise<void>;
}

export default function AutoBackupCard({ language, token, vaultReady, onBackupCreated }: Props) {
  const L = (zh: string, en: string) => (language === 'zh' ? zh : en);
  const [status, setStatus] = useState<AutoBackupStatus | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [intervalHours, setIntervalHours] = useState(24);
  const [retentionCount, setRetentionCount] = useState(7);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UiMessage>('');
  const [notice, setNotice] = useState<UiMessage>('');
  const contextVersion = useRef(0);

  async function refresh(keepError = false) {
    if (!token) return;
    const ctx = contextVersion.current;
    if (!keepError) setError('');
    try {
      const res = await fetchAutoBackupStatus(token);
      if (ctx !== contextVersion.current) return;
      setStatus(res);
      setEnabled(res.policy.enabled);
      setIntervalHours(res.policy.interval_hours);
      setRetentionCount(res.policy.retention_count);
    } catch (err) {
      if (ctx === contextVersion.current) setError(previous => keepError && previous ? previous : errorMessage(err));
    }
  }

  useEffect(() => {
    ++contextVersion.current;
    setBusy(false);
    setError('');
    setNotice('');
    setStatus(null);
    if (token) void refresh();
    return () => { ++contextVersion.current; };
  }, [token]);

  async function handleSave() {
    if (!token || !status) return;
    const ctx = contextVersion.current;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const res = await saveAutoBackupPolicy(token, {
        enabled,
        interval_hours: intervalHours,
        retention_count: retentionCount,
      });
      if (ctx !== contextVersion.current) return;
      setStatus(res.status);
      setNotice({
        zh: enabled ? '定时自动加密备份已开启并保存。' : '定时自动加密备份已关闭。',
        en: enabled ? 'Scheduled automatic encrypted backup enabled and saved.' : 'Scheduled automatic encrypted backup disabled.',
      });
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setBusy(false);
    }
  }

  async function handleRunNow() {
    if (!token || !status) return;
    const ctx = contextVersion.current;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const res = await runAutoBackupNow(token);
      if (ctx !== contextVersion.current) return;
      if (res.status === 'succeeded') {
        setNotice({
          zh: `自动加密备份已完成（编号：${res.backup_id || '—'}）。`,
          en: `Automatic encrypted backup completed (ID: ${res.backup_id || '—'}).`,
        });
      } else if (res.status === 'unchanged_skipped') {
        setNotice({
          zh: '工作区内容与最近一份备份一致，已跳过重复打包。',
          en: 'Workspace matches the latest backup; skipped duplicate snapshot.',
        });
      } else if (res.status === 'skipped') {
        switch (res.reason) {
          case 'skipped_keychain_unavailable':
            setNotice({ zh: '系统钥匙串当前不可用，已安全跳过本次自动备份。',
              en: 'macOS Keychain is unavailable. Scheduled backup was safely skipped.' });
            break;
          case 'skipped_vault_unverified':
            setNotice({ zh: '保险库尚未完成恢复码核验，已安全跳过本次自动备份。',
              en: 'Vault recovery code is not verified yet. Scheduled backup was safely skipped.' });
            break;
          case 'skipped_vault_mismatch':
            setError({ zh: '当前保险库与备份策略绑定的不一致，已安全跳过。请确认保险库后重新保存备份策略。',
              en: 'Scheduled backup was safely skipped because the current vault differs from the one saved in the policy. Confirm the vault and save the policy again.' });
            break;
          case 'skipped_key_vault_mismatch':
            setError({ zh: '钥匙串中的密钥与当前保险库不匹配，已安全跳过。请检查保险库和钥匙串。',
              en: 'Scheduled backup was safely skipped because the Keychain key does not match the current vault. Check the vault and Keychain.' });
            break;
          default:
            setError({ zh: `自动备份已跳过（${res.reason || res.status}）。`, en: `Scheduled backup was skipped (${res.reason || res.status}).` });
        }
      } else {
        setError({ zh: `自动备份未成功：${res.reason || res.status}`, en: `Scheduled backup did not complete: ${res.reason || res.status}` });
      }
      await refresh(true);
      if (ctx === contextVersion.current && (res.status === 'succeeded' || res.pruned_backups?.length)) {
        await onBackupCreated?.();
      }
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setBusy(false);
    }
  }

  if (!token) return null;

  return (
    <article className="card" id="auto-backup-card" data-auto-backup-card="true" style={{ marginTop: '16px' }}>
      <div className="toolbar">
        <h2>{L('定时自动加密备份', 'Scheduled automatic encrypted backup')}</h2>
        <span className="badge" data-auto-backup-enabled={String(Boolean(status?.policy.enabled))}>
          {status?.policy.enabled ? L('已开启', 'Enabled') : L('未开启', 'Disabled')}
        </span>
      </div>
      <p className="small-copy">
        {L('仅在保险库已验证恢复码且系统钥匙串可用时运行；无变化自动跳过，清理时只动旧的自动备份，绝不删手动备份。', 'Runs only when the vault recovery code is verified and macOS Keychain is available. Skips unchanged snapshots and never deletes manual backups.')}
      </p>

      <fieldset disabled={busy || !status} className="actions" style={{ alignItems: 'center', flexWrap: 'wrap', border: 0, padding: 0 }}>
        <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
          <input
            id="auto-backup-toggle"
            type="checkbox"
            checked={enabled}
            disabled={!enabled && !vaultReady}
            onChange={e => setEnabled(e.target.checked)}
          />
          <span>{L('开启定时自动加密备份', 'Enable scheduled backup')}</span>
        </label>

        <label htmlFor="auto-backup-interval">{L('频率', 'Interval')}</label>
        <select
          id="auto-backup-interval"
          value={intervalHours}
          onChange={e => setIntervalHours(Number(e.target.value))}
        >
          <option value={6}>{L('每 6 小时', 'Every 6 hours')}</option>
          <option value={24}>{L('每天一次', 'Daily')}</option>
          <option value={168}>{L('每周一次', 'Weekly')}</option>
        </select>

        <label htmlFor="auto-backup-retention">{L('保留份数', 'Keep')}</label>
        <input
          id="auto-backup-retention"
          type="number"
          min={1}
          max={30}
          value={retentionCount}
          style={{ width: '64px' }}
          onChange={e => setRetentionCount(Math.max(1, Math.min(30, Number(e.target.value) || 7)))}
        />

        <button id="save-auto-backup" type="button" className="primary" onClick={() => void handleSave()}>
          {L('保存策略', 'Save policy')}
        </button>
        <button id="run-auto-backup-now" type="button" onClick={() => void handleRunNow()}>
          {L('立即试跑一次', 'Run check now')}
        </button>
      </fieldset>

      {!status && (error ? (
        <button type="button" onClick={() => void refresh()}>{L('重试读取策略', 'Retry loading policy')}</button>
      ) : <p role="status">{L('正在读取备份策略…', 'Loading backup policy…')}</p>)}

      {!vaultReady && (
        <p className="small-copy">{L('提示：请先在上方初始化保险库并核验恢复码，然后才能开启定时自动备份。', 'Initialize the vault and verify your recovery code above before enabling scheduled backup.')}</p>
      )}

      {status && (
        <div className="kv" style={{ marginTop: '8px' }}>
          <span>{L('上次自动检查', 'Last scheduled check')}</span>
          <strong>
            {status.last_run_at ? `${status.last_run_at} · ${status.last_result}` : L('尚未运行', 'Never run')}
            {status.last_reason ? ` (${status.last_reason})` : ''}
          </strong>
        </div>
      )}
      {status?.next_due_at && (
        <div className="kv">
          <span>{L('下次可运行时间', 'Next eligible check')}</span>
          <strong>{new Date(status.next_due_at).toLocaleString(L('zh-CN', 'en-US'))}</strong>
        </div>
      )}

      {error && <p className="error-message" role="alert">{displayMessage(error, language)}</p>}
      {notice && <p className="notice success" role="status">{displayMessage(notice, language)}</p>}
    </article>
  );
}
