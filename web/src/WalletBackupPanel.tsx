import { useEffect, useRef, useState } from 'react';
import {
  MAX_WALLET_RETRY_FILE, SolanaBackupChain, authorizeWalletUpload, createWalletBackup, clearPendingBackup, exportPendingBackup,
  importPendingBackup, isWalletBackupId, isWalletRecoveryCode, loadWalletBackupConfig, newWalletBackup,
  phantomProvider, pendingBackupSlot, rememberPendingBackup, removeCorruptPendingBackup, signWalletBackupMessage, stageWalletRestore,
  type BackupQuote, type CancelBackupQuote, type ChainBackup, type HistoryPage, type PendingBackup, type PhantomWallet,
  type PendingBackupSlot, type WalletBackupConfig, type WalletStagedRestore,
} from './api/web3Backup';
import type { AuthorizedProject } from './api/unified';
import { confirmAndPublish, decisions, publicationMessage } from './api/decisions';
import { previewFullBackup, previewSelection, type DecisionChoice, type SelectionPreview } from './api/web3Backup';
import { downloadFile } from './api/snapshot';
import type { Language } from './i18n';

interface Props {
  projects?: AuthorizedProject[];
  initialProject?: AuthorizedProject;
  language: Language;
  token: string;
  workspace: string;
  restoreBlocked: boolean;
  checkRuntime: () => Promise<unknown>;
  onStaged: (job: WalletStagedRestore) => Promise<void>;
}

export default function WalletBackupPanel({ projects = [], initialProject, language, token, workspace, restoreBlocked, checkRuntime, onStaged }: Props) {
  const t = (zh: string, en: string) => (language === 'zh' ? zh : en);
  const [target, setTarget] = useState(initialProject);
  const selectedProject = projects.find(p => p.project_path === target?.project_path && p.project_id === target.project_id);
  const projectId = selectedProject?.project_id;
  const [config, setConfig] = useState<WalletBackupConfig | null | undefined>(undefined);
  const [provider, setProvider] = useState<PhantomWallet | null>(null);
  const [wallet, setWallet] = useState('');
  const [pending, setPending] = useState<PendingBackup | null>(null);
  const [slot, setSlot] = useState<PendingBackupSlot>();
  const [slotRevision, setSlotRevision] = useState(0);
  const [material, setMaterial] = useState<ReturnType<typeof newWalletBackup> | null>(null);
  const [verifyCode, setVerifyCode] = useState('');
  const [recoveryCode, setRecoveryCode] = useState('');
  const [history, setHistory] = useState<HistoryPage>({ entries: [], cursor: null });
  const [selected, setSelected] = useState('');
  const [restoreFile, setRestoreFile] = useState<{ name: string; backup: PendingBackup } | null>(null);
  const [quote, setQuote] = useState<BackupQuote | null>(null);
  const [cancelId, setCancelId] = useState('');
  const [cancelQuote, setCancelQuote] = useState<CancelBackupQuote | null>(null);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState('');
  const [error, setError] = useState('');
  const [completed, setCompleted] = useState('');
  const [staged, setStaged] = useState('');
  const [selecting, setSelecting] = useState(false);
  const [keys, setKeys] = useState<DecisionChoice[]>([]);
  const [fullSize, setFullSize] = useState<{byte_size: number; files: number}>();
  const [available, setAvailable] = useState<DecisionChoice[]>([]);
  const [preview, setPreview] = useState<SelectionPreview>();
  const [knownKinds, setKnownKinds] = useState<Record<string, 'full' | 'selection'>>({});
  const [review, setReview] = useState<{ input: unknown; confirmation: string; summary: string }>();
  const [discard, setDiscard] = useState(false);
  const generation = useRef(0);
  const busyRef = useRef(false);

  useEffect(() => {
    let active = true;
    loadWalletBackupConfig(token).then(value => {
      if (active) setConfig(value);
    }).catch(err => {
      if (active) setError(err instanceof Error ? err.message : 'Could not load wallet backup settings.');
    });
    return () => { active = false; ++generation.current; };
  }, [token, workspace]);

  useEffect(() => {
    let active = true;
    setSlot(undefined);
    setPending(null);
    setDiscard(false);
    setQuote(null);
    void pendingBackupSlot(() => window.localStorage, workspace).then(value => {
      if (!active) return;
      setSlot(value);
      setPending(value.status === 'valid' ? value.pending : null);
    });
    return () => { active = false; };
  }, [workspace, slotRevision]);

  useEffect(() => {
    if (!provider) return;
    function changed() {
      ++generation.current;
      busyRef.current = false;
      setBusy(false);
      setSelecting(false);
      setKeys([]);
      setAvailable([]);
      setPreview(undefined);
      setKnownKinds({});
      setFullSize(undefined);
      setReview(undefined);
      setProvider(null);
      setWallet('');
      setQuote(null);
      setCancelId('');
      setCancelQuote(null);
      setMaterial(null);
      setVerifyCode('');
      setRecoveryCode('');
      setHistory({ entries: [], cursor: null });
      setSelected('');
      setRestoreFile(null);
      setCompleted('');
      setStaged('');
      setProgress('');
      setError('Wallet changed or disconnected. Reconnect to continue.');
    }
    provider.on('accountChanged', changed);
    provider.on('disconnect', changed);
    return () => {
      provider.removeListener('accountChanged', changed);
      provider.removeListener('disconnect', changed);
    };
  }, [provider]);

  async function run(operation: (current: () => boolean) => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    const scope = generation.current;
    const current = () => scope === generation.current;
    setBusy(true);
    setError('');
    setProgress('');
    try {
      await operation(current);
    } catch (err) {
      if (current()) setError(err instanceof Error ? err.message : 'Wallet backup operation could not finish.');
    } finally {
      if (current()) {
        busyRef.current = false;
        setBusy(false);
      }
    }
  }

  function connect() {
    if (!config) return;
    void run(async current => {
      const connected = phantomProvider();
      const { publicKey } = await connected.connect();
      if (!current()) return;
      const address = publicKey.toString();
      if (connected.publicKey?.toString() !== address) throw new Error('The connected wallet identity changed.');
      setProvider(connected);
      setWallet(address);
      setQuote(null);
    });
  }

  function prepare() {
    if (selecting ? (!projectId || !preview) : !fullSize) return;
    if (!config || !provider || !wallet || !material || verifyCode.trim() !== material.recoveryCode || pending || slot?.status !== 'empty') return;
    void run(async current => {
      await checkRuntime();
      const chain = new SolanaBackupChain(config);
      await chain.verifyNetwork();
      if (!current()) return;
      const signature = await signWalletBackupMessage(provider, config, wallet, material.backupId);
      if (!current()) return;
      const result = await createWalletBackup(token, {
        wallet, backup_id: material.backupId, recovery_code: material.recoveryCode, signature,
        ...(selecting && projectId && preview ? {
          selection: { project_id: projectId, keys, confirmation: preview.confirmation },
        } : {}),
      });
      await checkRuntime();
      if (!current()) return;
      const next = { ...result, wallet, program: config.program_id };
      rememberPendingBackup(window.localStorage, workspace, next);
      setPending(next);
      setPreview(undefined);
      setSelecting(false);
      setKeys([]);
      setMaterial(null);
      setVerifyCode('');
      const costs = await chain.quote(next);
      if (current()) setQuote(costs);
    });
  }

  const pendingMatches = pending && pending.wallet === wallet && pending.program === config?.program_id;

  function reviewPending() {
    if (!config || !pending || !pendingMatches) return;
    void run(async current => {
      setCancelQuote(null);
      setQuote(null);
      const costs = await new SolanaBackupChain(config).quote(pending);
      if (current()) setQuote(costs);
    });
  }

  function publish() {
    if (!config || !provider || !pending || !pendingMatches || !quote) return;
    void run(async current => {
      setQuote(null);
      await checkRuntime();
      const chain = new SolanaBackupChain(config);
      await chain.publish(
        pending, provider, quote, current,
        (done, total) => setProgress(t(`已确认 ${done}/${total} 笔交易`, `${done}/${total} transactions confirmed`)),
        () => authorizeWalletUpload(token, pending),
      );
      if (!current()) return;
      clearPendingBackup(window.localStorage, workspace, pending);
      setPending(null);
      setSlotRevision(value => value + 1);
      setCompleted(pending.backup_id);
      setProgress('');
      const next = await chain.history(wallet);
      if (current()) setHistory(next);
    });
  }

  function downloadRetry() {
    if (!pending) return;
    void run(async current => {
      const file = await exportPendingBackup(pending);
      if (current()) downloadFile(file, `Flowmory-wallet-retry-${pending.backup_id}.json`, 'application/json');
    });
  }

  function importRetry(file: File) {
    if (!config || !provider || !wallet || pending || slot?.status !== 'empty') return;
    void run(async current => {
      if (file.size > MAX_WALLET_RETRY_FILE) throw new Error('Encrypted retry file is too large.');
      const next = await importPendingBackup(await file.text(), config, wallet);
      await checkRuntime();
      if (!current() || provider.publicKey?.toString() !== wallet) return;
      rememberPendingBackup(window.localStorage, workspace, next);
      setPending(next);
      setMaterial(null);
      setVerifyCode('');
      setQuote(null);
      setCancelId('');
      setCancelQuote(null);
    });
  }

  function reviewCancellation(id: string) {
    if (!config || !wallet || !isWalletBackupId(id)) return;
    void run(async current => {
      setCancelId(id);
      setQuote(null);
      setCancelQuote(null);
      const reviewed = await new SolanaBackupChain(config).quoteCancellation(wallet, id);
      if (current()) setCancelQuote(reviewed);
    });
  }

  function cancelUpload() {
    if (!config || !provider || !cancelQuote || cancelQuote.wallet !== wallet || cancelQuote.id !== cancelId.trim()) return;
    void run(async current => {
      setCancelQuote(null);
      await checkRuntime();
      const chain = new SolanaBackupChain(config);
      await chain.cancelPending(provider, cancelQuote, current);
      if (!current()) return;
      if (pendingMatches && pending.backup_id === cancelQuote.id) {
        clearPendingBackup(window.localStorage, workspace, pending);
        setPending(null);
        setSlotRevision(value => value + 1);
        setDiscard(false);
      }
      setCancelId('');
      setProgress(t('已最终确认取消，链上已回读验证', 'Cancellation finalized and verified on-chain') + ' · ' + cancelQuote.id);
    });
  }

  function loadHistory(more = false) {
    if (!config || !wallet) return;
    void run(async current => {
      const next = await new SolanaBackupChain(config).history(wallet, more ? history.cursor ?? undefined : undefined);
      if (!current()) return;
      if (!more && !restoreFile) {
        setSelected('');
        setRecoveryCode('');
      }
      setHistory(previous => ({ entries: more ? [...previous.entries, ...next.entries] : next.entries, cursor: next.cursor }));
    });
  }

  function selectRestoreFile(file: File) {
    if (!config || !provider || !wallet || restoreBlocked) return;
    void run(async current => {
      setSelected('');
      setRestoreFile(null);
      setRecoveryCode('');
      setStaged('');
      setReview(undefined);
      if (file.size > MAX_WALLET_RETRY_FILE) throw new Error('Encrypted retry file is too large.');
      const backup = await importPendingBackup(await file.text(), config, wallet);
      if (current() && provider.publicKey?.toString() === wallet) setRestoreFile({ name: file.name, backup });
    });
  }

  function stageRestore(backup: ChainBackup | PendingBackup) {
    if (!config || !provider || !wallet || !isWalletRecoveryCode(recoveryCode.trim()) || restoreBlocked) return;
    void run(async current => {
      setStaged('');
      setReview(undefined);
      await checkRuntime();
      if (!current()) return;
      const pkg = 'package_b64' in backup ? backup : await new SolanaBackupChain(config).recover(wallet, backup);
      if (!current()) return;
      const signature = await signWalletBackupMessage(provider, config, wallet, pkg.backup_id);
      if (!current()) return;
      const job = await stageWalletRestore(token, {
        wallet, backup_id: pkg.backup_id, recovery_code: recoveryCode.trim(), signature,
      }, pkg);
      await checkRuntime();
      if (!current()) return;
      setRecoveryCode('');
      setRestoreFile(null);
      setReview(undefined);
      if (job.status === 'selection_review') {
        setKnownKinds(old => ({ ...old, [pkg.backup_id]: 'selection' }));
        if (!projectId) throw new Error(t('请先选择已授权目标项目，再解密精选包。', 'Select an approved project before opening the selection.'));
        const input = { package: job.package };
        const result = await decisions<{ confirmation: string; before: unknown; after: unknown; events: unknown; mapping: unknown; reconciliation: unknown }>(
          token, projectId, 'import', input);
        if (current()) setReview({ input, confirmation: result.confirmation,
          summary: JSON.stringify({ before: result.before, after: result.after, events: result.events, mapping: result.mapping, reconciliation: result.reconciliation }, null, 2) });
        return;
      }
      setKnownKinds(old => ({ ...old, [pkg.backup_id]: 'full' }));
      await onStaged(job);
      if (current()) setStaged(pkg.backup_id);
    });
  }

  const fullIndex = history.entries.findIndex(b => knownKinds[b.id] === 'full');
  const verifiedFull = fullIndex >= 0 ? history.entries[fullIndex] : undefined;
  const newerUnknown = history.entries.slice(0, fullIndex).some(b => !knownKinds[b.id]);
  const chosen = restoreFile?.backup ?? history.entries.find(backup => backup.id === selected);

  return (
    <div className="detail" id="wallet-backup-panel">
      <p className="small-copy">{t(
        '仅限 Solana Devnet。完整密文最多 32 KiB。链上会公开钱包地址、密文、长度和备份编号，已发布的数据可能长期留存。恢复需要原钱包和独立恢复码。',
        'Solana Devnet only. The full ciphertext is limited to 32 KiB. The wallet address, ciphertext, length and backup ID are public and may remain available. Keep the original wallet and independent recovery code.',
      )}</p>
      <label>{pending ? t('精选包导入项目（不影响待上传包）', 'Selection import target (pending upload unchanged)')
          : t('精选决定的备份或导入项目', 'Project for selected backup or import')}
        <select value={selectedProject?.project_path ?? ''} disabled={busy || !!material} onChange={event => {
          setTarget(projects.find(p => p.project_path === event.target.value));
          setSelecting(false);
          setKeys([]);
          setAvailable([]);
          setPreview(undefined);
          setReview(undefined);
          setProgress('');
          setError('');
        }}>
          <option value="">{t('请选择已授权项目', 'Choose an authorized project')}</option>
          {projects.map(p => <option key={p.project_path} value={p.project_path}>{p.project_path} · {p.project_id}</option>)}
        </select>
      </label>
      {review && projectId && <section>
        <h3>{t('精选包导入预览', 'Selection import preview')} · {projectId}</h3>
        <p>{t('不覆盖整库。请检查未同步的撤回及所有历史决定。', 'Project only. Check for later withdrawals before accepting.')}</p>
        <pre>{review.summary}</pre>
        <button type="button" disabled={busy || restoreBlocked} onClick={() => void run(async current => {
          await checkRuntime();
          if (!current()) return;
          const published = await confirmAndPublish(token, projectId, 'import', review.input, review.confirmation);
          if (current()) {
            setReview(undefined);
            setProgress(t('已导入。', 'Imported. ') + publicationMessage(published, language === 'zh'));
          }
        })}>{t('确认导入此项目', 'Confirm project import')}</button>
        <button type="button" disabled={busy} onClick={() => setReview(undefined)}>{t('取消', 'Cancel')}</button>
      </section>}
      {config === null && <p className="small-copy">{t('钱包备份未启用。请配置已部署的 FLOWMORY_SOLANA_PROGRAM_ID 并使用官方 Devnet RPC。本地备份仍可使用。', 'Wallet backup is disabled. Configure FLOWMORY_SOLANA_PROGRAM_ID with a deployed program and use the official Devnet RPC. Local backup remains available.')}</p>}
      {config && <p className="path-text">Solana Devnet · {config.program_id}</p>}
      {config && !wallet && <button type="button" disabled={busy} onClick={connect}>{t('连接 Phantom 钱包', 'Connect Phantom wallet')}</button>}
      {wallet && <p className="path-text">{t('已连接钱包', 'Connected wallet')} · {wallet}</p>}
      {error && <p role="alert" className="error-message">{error}</p>}
      {progress && <p role="status">{progress}</p>}
      {completed && <p role="status">{t('已最终确认，并回读校验密文', 'Finalized and ciphertext verified by readback')} · {completed}</p>}
      {staged && <p role="status">{t('已暂存并校验。请在下方检查结果，再单独确认恢复。', 'Staged and verified. Review the result below, then confirm restore separately.')}</p>}

      {slot?.status === 'unavailable' && <p role="alert">{t('浏览器存储不可用，暂时不能保存待上传记录。', 'Browser storage is unavailable for pending uploads.')}
        <button type="button" disabled={busy} onClick={() => setSlotRevision(value => value + 1)}>{t('重试读取', 'Retry reading storage')}</button>
      </p>}
      {slot?.status === 'corrupt' && <section aria-label={t('损坏的续传记录', 'Damaged retry record')}>
        <p role="alert">{t('当前工作区的续传记录损坏。移除后可重新准备或导入。', 'This workspace has a damaged retry record. Remove it before preparing or importing another.')}</p>
        {slot.raw.length <= MAX_WALLET_RETRY_FILE && <button type="button" disabled={busy}
          onClick={() => downloadFile(slot.raw, 'Flowmory-damaged-wallet-record.txt', 'text/plain')}>
          {t('下载未验证的本机记录', 'Download unverified local record')}
        </button>}
        <button type="button" disabled={busy} onClick={() => setSlotRevision(value => value + 1)}>{t('重新读取续传记录', 'Reload the saved record')}</button>
        {discard ? <>
          <button type="button" disabled={busy} onClick={() => {
            void run(async () => {
              removeCorruptPendingBackup(window.localStorage, workspace, slot.raw);
              setSlotRevision(value => value + 1);
            });
          }}>{t('确认移除损坏记录', 'Confirm removal of damaged record')}</button>
          <button type="button" disabled={busy} onClick={() => setDiscard(false)}>{t('取消', 'Cancel')}</button>
        </> : <button type="button" disabled={busy} onClick={() => setDiscard(true)}>{t('移除损坏记录…', 'Remove damaged record…')}</button>}
      </section>}

      {wallet && <section aria-label={t('钱包备份', 'Wallet backup')}>
        <h3>{t('钱包备份', 'Wallet backup')}</h3>
        <p className="small-copy">{t(
          '备份范围为当前 Flowmory 工作区中符合快照规则的工作流、记忆和运行记录。浏览器会保留一份待上传密文供续传。',
          'The snapshot covers eligible workflow, memory and runtime records in the current Flowmory workspace. This browser keeps one encrypted pending package for retry.',
        )}</p>
        {!pending && !material && <>
          <label><input type="checkbox" checked={selecting} disabled={busy || !projectId} onChange={event => {
            setPreview(undefined);
            setKeys([]);
            setAvailable([]);
            setFullSize(undefined);
            setSelecting(event.target.checked);
            if (event.target.checked && projectId) void run(async current => {
              const result = await decisions<{ decisions: DecisionChoice[] }>(token, projectId, 'list', {});
              if (current()) setAvailable(result.decisions.map(({task, key}) => ({task, key})));
            });
          }} />{t('仅保存精选决定及其历史', 'Save selected decisions and their history only')} · {projectId ?? t('请先选择项目', 'Select a project first')}</label>
          {selecting && projectId && <>
            {available.map(key => <label key={JSON.stringify(key)}><input type="checkbox" disabled={busy}
              checked={keys.includes(key)} onChange={event => {
                setPreview(undefined);
                setKeys(event.target.checked ? [...keys, key] : keys.filter(k => k !== key));
              }} />{key.task ? t('任务 ', 'Task ') + key.task : t('项目', 'Project')} · {key.key}</label>)}
            <p>{t('同名项目决定属于必要依赖，请一并选择。任务覆盖权限需在新设备重新确认。', 'Include any same-key project decision. Task overrides require new approval on the destination.')}</p>
            <button type="button" disabled={busy || keys.length === 0} onClick={() => void run(async current => {
              const result = await previewSelection(token, wallet, { project_id: projectId, keys });
              if (current()) setPreview(result);
            })}>{t('核对精选范围', 'Review selection')}</button>
          </>}
        </>}
        {selecting && preview && <details open>
          <summary>{t('加密前字节数', 'Bytes before encryption')} · {preview.byte_size} · {preview.release_id}</summary>
          <pre>{preview.markdown}</pre>
        </details>}
        {!selecting && !pending && <>
          <button type="button" disabled={busy || !wallet} onClick={() => void run(async current => {
            setFullSize(undefined);
            const estimate = await previewFullBackup(token, wallet);
            if (current()) setFullSize(estimate);
          })}>{t('估算完整包大小', 'Estimate full backup size')}</button>
          {fullSize && <p>{t('完整快照文件数', 'Snapshot files')} {fullSize.files} · {fullSize.byte_size} {t('字节（加密前）。最终含头部密文上限 32768 字节。', 'bytes before encryption. Final limit including headers is 32768 bytes.')}</p>}
        </>}
        {!material && !pending && (selecting ? preview : fullSize) && <button type="button" disabled={busy || slot?.status !== 'empty'} onClick={() => {
          setCompleted(''); setMaterial(newWalletBackup()); setVerifyCode('');
        }}>{t('生成备份恢复码', 'Generate backup recovery code')}</button>}
        {!pending && <div>
          <label htmlFor="wallet-retry-file">{t('导入加密续传文件', 'Import encrypted retry file')}</label>
          <p className="small-copy">{t('续传签名前需要连接生成备份的 Flowmory 工作区，核对来源授权。', 'Reconnect the Flowmory workspace that created the backup to verify source authorization before signing.')}</p>
          <input id="wallet-retry-file" type="file" accept=".json,application/json" disabled={busy || slot?.status !== 'empty'}
            onChange={event => {
              const file = event.target.files?.[0];
              event.target.value = '';
              if (file) importRetry(file);
            }} />
        </div>}
        {material && <>
          <p>{t('请将独立恢复码保存到安全位置，然后重新输入以核验。', 'Store this independent recovery code safely, then enter it again to verify your copy.')}</p>
          <p className="path-text"><code>{material.recoveryCode}</code></p>
          <label htmlFor="verify-wallet-recovery">{t('重新输入恢复码', 'Re-enter recovery code')}</label>
          <input id="verify-wallet-recovery" type="password" autoComplete="off" maxLength={68} value={verifyCode}
            disabled={busy} onChange={event => setVerifyCode(event.target.value)} />
          <div className="actions">
            <button type="button" disabled={busy || slot?.status !== 'empty' || verifyCode.trim() !== material.recoveryCode} onClick={prepare}>
              {t('签署离链消息并准备加密备份', 'Sign message and prepare encrypted backup')}
            </button>
            <button type="button" disabled={busy} onClick={() => { setMaterial(null); setVerifyCode(''); }}>
              {t('取消', 'Cancel')}
            </button>
          </div>
        </>}
      </section>}

      {pending && <section aria-label={t('待上传钱包备份', 'Pending wallet backup')}>
        <p className="path-text">{pending.backup_id} · {pending.byte_size} / 32768 {t('字节', 'bytes')}</p>
        <p className="path-text">{t('待上传密文包', 'Pending package')} · SHA-256 <code>{pending.sha256}</code></p>
        <button type="button" disabled={busy} onClick={downloadRetry}>{t('下载加密续传文件', 'Download encrypted retry file')}</button>
        {!pendingMatches && <p>{t('请连接与待上传备份匹配的钱包及程序。', 'Connect the wallet and program that match this pending upload.')}</p>}
        {pendingMatches && !quote && <button type="button" disabled={busy} onClick={reviewPending}>
          {t('读取链上进度并核对费用', 'Read on-chain progress and review costs')}
        </button>}
        {quote && <>
          <dl>
            <dt>{t('待写分块', 'Remaining chunks')}</dt><dd>{quote.remainingBlocks}</dd>
            <dt>{t('剩余交易', 'Remaining transactions')}</dt><dd>{quote.transactions}</dd>
            <dt>{t('最高交易费（lamports）', 'Maximum transaction fees (lamports)')}</dt><dd>{quote.fees}</dd>
            <dt>{t('预计存储押金上限（lamports）', 'Estimated maximum storage deposit (lamports)')}</dt><dd>{quote.deposit}</dd>
            <dt>{t('Devnet 钱包余额（lamports）', 'Devnet wallet balance (lamports)')}</dt><dd>{quote.balance}</dd>
          </dl>
          {quote.balance < quote.fees + quote.deposit && <p role="alert">{t('Devnet SOL 余额不足。', 'Insufficient Devnet SOL.')}</p>}
          <button type="button" disabled={busy || !pendingMatches || quote.balance < quote.fees + quote.deposit} onClick={publish}>
            {quote.transactions ? t('确认费用并逐笔签署上传', 'Approve costs and sign upload transactions') : t('回读最终确认的备份', 'Read back finalized backup')}
          </button>
        </>}
        {pendingMatches && <button type="button" disabled={busy} onClick={() => reviewCancellation(pending.backup_id)}>
          {t('检查该上传能否在链上取消', 'Review cancellation for this upload')}
        </button>}
        {discard ? <div>
          <p>{t('移除此浏览器的续传密文会失去继续该未完成备份的能力。链上的记录不会删除。', 'Removing this browser’s encrypted retry copy can prevent resuming the upload. It leaves all on-chain records intact.')}</p>
          <button type="button" disabled={busy} onClick={() => {
            void run(async () => {
              clearPendingBackup(window.localStorage, workspace, pending);
              setPending(null); setQuote(null); setDiscard(false);
              setSlotRevision(value => value + 1);
            });
          }}>{t('确认移除续传副本', 'Remove encrypted retry copy')}</button>
          <button type="button" disabled={busy} onClick={() => setDiscard(false)}>{t('取消', 'Cancel')}</button>
        </div> : <button type="button" disabled={busy} onClick={() => setDiscard(true)}>
          {t('放弃待上传副本', 'Discard pending copy')}
        </button>}
      </section>}

      {wallet && <section aria-label={t('取消未完成钱包上传', 'Cancel an unfinished wallet upload')}>
        <h3>{t('取消未完成上传', 'Cancel an unfinished upload')}</h3>
        <label htmlFor="wallet-cancel-id">{t('未完成的备份编号', 'Unfinished backup ID')}</label>
        <input id="wallet-cancel-id" value={cancelId} disabled={busy} maxLength={19} autoComplete="off"
          onChange={event => { setCancelId(event.target.value); setCancelQuote(null); }} />
        <button type="button" disabled={busy || !isWalletBackupId(cancelId.trim())}
          onClick={() => reviewCancellation(cancelId.trim())}>{t('核对可退押金和手续费', 'Review refundable deposit and fee')}</button>
        {cancelQuote && <>
          <dl>
            <dt>{t('退给原钱包的预计押金（lamports）', 'Estimated deposit refund to the original wallet (lamports)')}</dt><dd>{cancelQuote.refund}</dd>
            <dt>{t('最高交易费（lamports）', 'Maximum transaction fee (lamports)')}</dt><dd>{cancelQuote.fee}</dd>
          </dl>
          <p>{t('确认后关闭本次未完成上传的记录与分片账户，历史交易仍保留。', 'This closes the unfinished upload record and shard accounts. Transaction history remains visible.')}</p>
          {cancelQuote.balance < cancelQuote.fee && <p role="alert">{t('Devnet SOL 余额不足以支付手续费。', 'Insufficient Devnet SOL for the transaction fee.')}</p>}
          <button type="button" disabled={busy || cancelQuote.balance < cancelQuote.fee} onClick={cancelUpload}>
            {t('用原钱包签署并取消链上上传', 'Sign with the original wallet and cancel upload')}
          </button>
        </>}
      </section>}

      {wallet && <section aria-label={t('钱包恢复', 'Wallet restore')}>
        <h3>{t('钱包恢复', 'Wallet restore')}</h3>
        <label htmlFor="wallet-restore-file">{t('从加密续传文件恢复', 'Restore from an encrypted retry file')}</label>
        <p className="small-copy">{t(
          '文件恢复在本机校验，需要原钱包和恢复码。链上服务离线时也可使用。',
          'File recovery verifies the package locally with the original wallet and recovery code, even when Devnet is unavailable.',
        )}</p>
        <input id="wallet-restore-file" type="file" accept=".json,application/json" disabled={busy || restoreBlocked}
          onChange={event => {
            const file = event.target.files?.[0];
            event.target.value = '';
            if (file) selectRestoreFile(file);
          }} />
        {restoreFile && <p className="path-text">{restoreFile.name} · {restoreFile.backup.backup_id}</p>}
        <button type="button" disabled={busy} onClick={() => loadHistory()}>{t('读取已确认的备份', 'Load finalized backups')}</button>
        {history.entries.length > 0 && <>
          <p>{t('最新记录', 'Latest record')} · {history.entries[0].id}</p>
          <p>{t('已验证的完整包', 'Verified full backup')} · {verifiedFull?.id ?? t('尚未验证', 'None verified')}
            {verifiedFull && newerUnknown && t('（较新记录类型待核对）', ' (newer records remain unclassified)')}</p>
          <label htmlFor="wallet-restore-selection">{t('链上备份', 'On-chain backup')}</label>
          <select id="wallet-restore-selection" value={selected} disabled={busy}
            onChange={event => { setReview(undefined); setSelected(event.target.value); setRestoreFile(null); setRecoveryCode(''); setStaged(''); }}>
            <option value="">{t('选择备份', 'Select backup')}</option>
            {history.entries.map(backup => <option key={backup.id} value={backup.id}>{backup.id} · {knownKinds[backup.id] === 'full' ? t('完整包', 'Full') :
              knownKinds[backup.id] === 'selection' ? t('精选包', 'Selection') : t('类型待解密', 'Unknown until decrypted')} · {backup.size} {t('字节', 'bytes')}</option>)}
          </select>
          {history.cursor && <button type="button" disabled={busy} onClick={() => loadHistory(true)}>{t('更多历史备份', 'Load older backups')}</button>}
        </>}
        {chosen && 'digest' in chosen && <div className="small-copy">
          <p>{t('链上清单序号', 'On-chain manifest sequence')} {chosen.sequence.toString()} · {chosen.size} {t('字节', 'bytes')}</p>
          <p className="path-text">SHA-256 <code>{chosen.digest}</code></p>
          <p>{t('这是链上登记的密文包摘要。恢复时才会读取并核对分片。', 'This digest comes from the manifest. Recovery fetches and checks the stored shards.')}</p>
        </div>}
        {chosen && <>
          <label htmlFor="wallet-restore-recovery">{t('钱包备份恢复码', 'Wallet backup recovery code')}</label>
          <input id="wallet-restore-recovery" type="password" autoComplete="off" maxLength={68} value={recoveryCode}
            disabled={busy || restoreBlocked} onChange={event => setRecoveryCode(event.target.value)} />
          <button type="button" disabled={busy || restoreBlocked || !isWalletRecoveryCode(recoveryCode.trim())} onClick={() => stageRestore(chosen)}>
            {t('签署离链消息并校验恢复', 'Sign message and stage restore')}
          </button>
        </>}
      </section>}
    </div>
  );
}
