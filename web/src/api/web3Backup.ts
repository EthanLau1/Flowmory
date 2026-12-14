import { Connection, PublicKey, SystemProgram, Transaction, TransactionInstruction } from '@solana/web3.js';
import type { AccountInfo, Commitment } from '@solana/web3.js';
import { Buffer } from 'buffer';
import { request } from './client';
import { API_BASE, ENDPOINTS } from './endpoints';

export const DEVNET_GENESIS = 'EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG';
const DEVNET_RPC = 'https://api.devnet.solana.com/';
export const MAX_CHAIN_PACKAGE = 32768;
export const CHUNK_BYTES = 896;
const CHUNKS_PER_SHARD = 10;
const SHARD_BYTES = CHUNK_BYTES * CHUNKS_PER_SHARD;
const INDEX_BYTES = 64;
const MANIFEST_BYTES = 112;
const HISTORY_PAGE_SIZE = 8;
const FINALIZED: Commitment = 'finalized';
const CONFIRMED: Commitment = 'confirmed';
const pendingKey = (workspace: string) => 'flowmory.web3-pending.v1:' + workspace;
const RECOVERY_CODE = /^FW3-[a-f0-9]{64}$/;
const BACKUP_ID = /^bk_(?!0{16}$)[a-f0-9]{16}$/;
const SHA256 = /^[a-f0-9]{64}$/;
const RETRY_FILE_FORMAT = 'flowmory-web3-retry-v1';
const AUTHORIZED_RETRY_FORMAT = 'flowmory-web3-retry-v2';
const DRAFT_AUTHORITY_ERROR = 'Reconnect the source Flowmory workspace to authorize this draft, or cancel the unfinished upload and prepare a fresh backup.';
export const MAX_WALLET_RETRY_FILE = Math.ceil(MAX_CHAIN_PACKAGE / 3) * 4 + 1024;
const ascii = new TextEncoder();
const text = new TextDecoder();

export interface WalletBackupConfig {
  enabled: boolean;
  program_id: string;
  rpc_url: string;
  genesis_hash: string;
  max_package_bytes: number;
}

export interface PhantomWallet {
  isPhantom?: boolean;
  publicKey?: { toString(): string } | null;
  connect(): Promise<{ publicKey: { toString(): string } }>;
  signMessage(message: Uint8Array, encoding: 'utf8'): Promise<{ signature: Uint8Array }>;
  signTransaction(transaction: Transaction): Promise<Transaction>;
  on(event: 'accountChanged' | 'disconnect', callback: () => void): void;
  removeListener(event: 'accountChanged' | 'disconnect', callback: () => void): void;
}

export interface BackupPackage {
  backup_id: string;
  package_b64: string;
  sha256: string;
  byte_size: number;
}

export interface PendingBackup extends BackupPackage {
  program: string;
  wallet: string;
  draft_authority?: string;
}

export interface WalletStagedRestore {
  status: 'staged';
  job_id: string;
  restore_job_id: string;
  backup_id: string;
  staged_dir?: string;
  files_count: number;
  bundle_sha256: string;
}

interface WalletFactors {
  wallet: string;
  backup_id: string;
  recovery_code: string;
  signature: string;
}

type WalletDraftCheck = Pick<PendingBackup, 'wallet' | 'backup_id' | 'sha256' | 'byte_size'> & {
  draft_authority: string;
};

export interface ChainBackup {
  id: string;
  digest: string;
  size: number;
  bitmap: bigint;
  sequence: bigint;
  previous: string | null;
  finalized: boolean;
}

interface HistoryCursor {
  id: string;
  before: bigint;
}

export interface HistoryPage {
  entries: ChainBackup[];
  cursor: HistoryCursor | null;
}

export interface BackupQuote {
  fees: number;
  deposit: number;
  balance: number;
  transactions: number;
  remainingBlocks: number;
}

export interface CancelBackupQuote {
  id: string;
  wallet: string;
  program: string;
  sequence: bigint;
  bitmap: bigint;
  refund: number;
  fee: number;
  balance: number;
}

interface SubmissionPlan {
  instructions: TransactionInstruction[];
  quote: BackupQuote;
}

const hex = (bytes: Uint8Array) => Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
const view = (bytes: Uint8Array) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
const bytesEqual = (a: Uint8Array, b: Uint8Array) => a.length === b.length && a.every((byte, i) => byte === b[i]);

function idBytes(id: string) {
  if (!BACKUP_ID.test(id)) throw new Error('Invalid wallet backup ID.');
  return Buffer.from(id.slice(3), 'hex');
}

function optionalId(bytes: Uint8Array) {
  return bytes.some(byte => byte !== 0) ? 'bk_' + hex(bytes) : null;
}

export function newWalletBackup() {
  let raw: Uint8Array;
  do {
    raw = crypto.getRandomValues(new Uint8Array(8));
  } while (!raw.some(byte => byte !== 0));
  return { backupId: 'bk_' + hex(raw), recoveryCode: 'FW3-' + hex(crypto.getRandomValues(new Uint8Array(32))) };
}

export function isWalletRecoveryCode(value: string) {
  return RECOVERY_CODE.test(value);
}

export function isWalletBackupId(value: string) {
  return BACKUP_ID.test(value);
}

export function walletBackupMessage(config: WalletBackupConfig, wallet: string, backupId: string) {
  idBytes(backupId);
  return ascii.encode([
    'Flowmory chain backup key v1',
    'Network: ' + config.genesis_hash,
    'Program: ' + config.program_id,
    'Wallet: ' + wallet,
    'Backup: ' + backupId,
    'Purpose: Decrypt this backup locally. This signature is secret.',
  ].join('\n'));
}

export function phantomProvider() {
  const providers = window as Window & { phantom?: { solana?: PhantomWallet }; solana?: PhantomWallet };
  const provider = providers.phantom?.solana ?? providers.solana;
  if (!provider?.isPhantom || !provider.connect || !provider.signMessage || !provider.signTransaction) {
    throw new Error('Open Flowmory in a browser with the Phantom extension installed and unlocked.');
  }
  return provider;
}

function assertWallet(provider: PhantomWallet, wallet: string) {
  if (provider.publicKey?.toString() !== wallet) throw new Error('Wallet changed. Reconnect the wallet before continuing.');
}

export async function signWalletBackupMessage(provider: PhantomWallet, config: WalletBackupConfig, wallet: string, backupId: string) {
  assertWallet(provider, wallet);
  const signed = await provider.signMessage(walletBackupMessage(config, wallet, backupId), 'utf8');
  assertWallet(provider, wallet);
  if (!(signed.signature instanceof Uint8Array) || signed.signature.length !== 64) {
    throw new Error('Phantom did not return a valid raw message signature.');
  }
  return hex(signed.signature);
}

const loopback = (hostname: string) => ['localhost', '127.0.0.1', '[::1]'].includes(hostname);

function assertLocalGateway() {
  const api = new URL(API_BASE || '/', window.location.href);
  if (!loopback(window.location.hostname) || !loopback(api.hostname) ||
      !['http:', 'https:'].includes(api.protocol) || api.username || api.password) {
    throw new Error('Wallet backup requires a local Flowmory browser page and gateway.');
  }
}

export async function loadWalletBackupConfig(token: string) {
  assertLocalGateway();
  const config = await request<WalletBackupConfig>(ENDPOINTS.walletBackupConfig, { redirect: 'error', headers: { Authorization: 'Bearer ' + token } });
  if (!config.enabled) return null;
  validateChainConfig(config);
  return config;
}

function validateChainConfig(config: WalletBackupConfig) {
  if (!config.enabled || config.genesis_hash !== DEVNET_GENESIS || config.max_package_bytes !== MAX_CHAIN_PACKAGE ||
      new URL(config.rpc_url).href !== DEVNET_RPC || new PublicKey(config.program_id).toBase58() !== config.program_id) {
    throw new Error('Wallet backup requires the official Solana Devnet RPC and a valid program ID.');
  }
}

function localPost<T>(
  path: string, token: string,
  body: { wallet: string; selection?: Selection } | WalletFactors | (WalletFactors & Pick<BackupPackage, 'package_b64' | 'sha256'>) | WalletDraftCheck,
) {
  assertLocalGateway();
  return request<T>(path, {
    method: 'POST', redirect: 'error', timeoutMs: 60_000, headers: { Authorization: 'Bearer ' + token },
    body: JSON.stringify(body),
  });
}

export async function bytesForPackage(pkg: BackupPackage) {
  if (!BACKUP_ID.test(pkg.backup_id) || !SHA256.test(pkg.sha256) ||
      !Number.isSafeInteger(pkg.byte_size) || pkg.byte_size <= 0 || pkg.byte_size > MAX_CHAIN_PACKAGE ||
      typeof pkg.package_b64 !== 'string' || pkg.package_b64.length > Math.ceil(MAX_CHAIN_PACKAGE / 3) * 4) {
    throw new Error('Invalid wallet backup metadata or encrypted size.');
  }
  let bytes: Uint8Array<ArrayBuffer>;
  try {
    const binary = atob(pkg.package_b64);
    if (btoa(binary) !== pkg.package_b64) throw new Error('Noncanonical Base64');
    bytes = Uint8Array.from(binary, c => c.charCodeAt(0));
  } catch {
    throw new Error('Invalid wallet backup encoding.');
  }
  if (bytes.length !== pkg.byte_size || text.decode(bytes.subarray(0, 8)) !== 'FMWEB3V1' ||
      hex(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))) !== pkg.sha256) {
    throw new Error('Encrypted wallet backup size, format or SHA-256 does not match.');
  }
  return bytes;
}

export interface DecisionChoice { task: string | null; key: string }
export function previewFullBackup(token: string, wallet: string) {
  return localPost<{byte_size: number; files: number}>('/api/web3-backup/full-preview', token, { wallet });
}
export interface Selection { project_id: string; keys: DecisionChoice[]; confirmation?: string }
export interface SelectionPreview { confirmation: string; markdown: string; byte_size: number; release_id: string }
export function previewSelection(token: string, wallet: string, selection: Selection) {
  return localPost<SelectionPreview>('/api/web3-backup/selection-preview', token, { wallet, selection });
}

export async function createWalletBackup(token: string, factors: WalletFactors & { selection?: Selection }) {
  const pkg = await localPost<BackupPackage & { draft_authority: string }>(ENDPOINTS.walletBackupPackage, token, factors);
  if (pkg.backup_id !== factors.backup_id) throw new Error('The gateway returned a different backup ID.');
  if (typeof pkg.draft_authority !== 'string' || !SHA256.test(pkg.draft_authority)) {
    throw new Error('The gateway did not authorize the prepared wallet backup.');
  }
  await bytesForPackage(pkg);
  return pkg;
}

export async function authorizeWalletUpload(token: string, pending: PendingBackup) {
  const { wallet, backup_id, sha256, byte_size, draft_authority } = pending;
  if (typeof draft_authority !== 'string' || !SHA256.test(draft_authority)) throw new Error(DRAFT_AUTHORITY_ERROR);
  const result = await localPost<{ authorized: boolean }>(ENDPOINTS.walletBackupAuthorizeUpload, token, {
    wallet, backup_id, sha256, byte_size, draft_authority,
  });
  if (result.authorized !== true) throw new Error(DRAFT_AUTHORITY_ERROR);
}

export async function stageWalletRestore(token: string, factors: WalletFactors, pkg: BackupPackage) {
  if (pkg.backup_id !== factors.backup_id) throw new Error('Backup identity does not match the selected restore.');
  const job = await localPost<WalletStagedRestore | {
    status: 'selection_review'; backup_id: string; package: unknown
  }>(ENDPOINTS.walletBackupPrepareRestore, token, {
    ...factors, package_b64: pkg.package_b64, sha256: pkg.sha256,
  });
  if (job.status === 'selection_review' && job.backup_id === pkg.backup_id && job.package) return job;
  if (job.status !== 'staged' || job.backup_id !== pkg.backup_id ||
      !/^rst_[a-f0-9]{16}$/.test(job.restore_job_id) || job.job_id !== job.restore_job_id ||
      !SHA256.test(job.bundle_sha256) || !Number.isSafeInteger(job.files_count) || job.files_count < 0) {
    throw new Error('Gateway did not return a verified staged restore job.');
  }
  return job;
}

function retryFields(pending: PendingBackup) {
  const { program, wallet, backup_id, package_b64, sha256, byte_size, draft_authority } = pending;
  return { program, wallet, backup_id, package_b64, sha256, byte_size, draft_authority };
}

async function validatePendingBackup(saved: PendingBackup) {
  if (!saved || typeof saved !== 'object' || Array.isArray(saved)) throw new Error('Invalid saved wallet backup.');
  await bytesForPackage(saved);
  for (const key of [saved.program, saved.wallet]) {
    if (typeof key !== 'string' || new PublicKey(key).toBase58() !== key) throw new Error('Saved wallet backup scope is invalid.');
  }
  if (saved.draft_authority !== undefined && (typeof saved.draft_authority !== 'string' || !SHA256.test(saved.draft_authority))) {
    throw new Error('Saved wallet backup authority is invalid.');
  }
  return retryFields(saved);
}

export async function readPendingBackup(storage: Storage, workspace: string) {
  const raw = storage.getItem(pendingKey(workspace));
  if (!raw) return null;
  if (raw.length > MAX_WALLET_RETRY_FILE) throw new Error('Saved encrypted backup is too large.');
  return validatePendingBackup(JSON.parse(raw));
}

export type PendingBackupSlot = { status: 'empty' | 'unavailable' }
  | { status: 'valid'; pending: PendingBackup } | { status: 'corrupt'; raw: string };

export async function pendingBackupSlot(getStorage: () => Storage, workspace: string): Promise<PendingBackupSlot> {
  let raw: string | null;
  try {
    raw = getStorage().getItem(pendingKey(workspace));
  } catch {
    return { status: 'unavailable' };
  }
  if (raw === null) return { status: 'empty' };
  try {
    if (raw.length <= MAX_WALLET_RETRY_FILE) {
      return { status: 'valid', pending: await validatePendingBackup(JSON.parse(raw)) };
    }
  } catch {
    // Keep the byte-for-byte record available for an explicit recovery action.
  }
  return { status: 'corrupt', raw };
}

export function removeCorruptPendingBackup(storage: Storage, workspace: string, expected: string) {
  const key = pendingKey(workspace);
  if (storage.getItem(key) !== expected) throw new Error('The saved record changed. Reload it before removing anything.');
  storage.removeItem(key);
}

export async function exportPendingBackup(pending: PendingBackup) {
  assertLocalGateway();
  const checked = await validatePendingBackup(pending);
  const format = checked.draft_authority === undefined ? RETRY_FILE_FORMAT : AUTHORIZED_RETRY_FORMAT;
  return JSON.stringify({ format, genesis_hash: DEVNET_GENESIS, ...checked });
}

export async function importPendingBackup(raw: string, config: WalletBackupConfig, wallet: string) {
  assertLocalGateway();
  validateChainConfig(config);
  if (raw.length > MAX_WALLET_RETRY_FILE) throw new Error('Encrypted retry file is too large.');
  let record;
  try { record = JSON.parse(raw); }
  catch { throw new Error('Invalid Flowmory encrypted Devnet retry file.'); }
  const fields = ['format', 'genesis_hash', 'program', 'wallet', 'backup_id', 'package_b64', 'sha256', 'byte_size'];
  if (!record || typeof record !== 'object' || Array.isArray(record)) {
    throw new Error('Invalid Flowmory encrypted Devnet retry file.');
  }
  if (record.format === AUTHORIZED_RETRY_FORMAT) fields.push('draft_authority');
  if ((record.format !== RETRY_FILE_FORMAT && record.format !== AUTHORIZED_RETRY_FORMAT) ||
      Object.keys(record).length !== fields.length || !fields.every(field => Object.prototype.hasOwnProperty.call(record, field)) ||
      record.genesis_hash !== DEVNET_GENESIS) {
    throw new Error('Invalid Flowmory encrypted Devnet retry file.');
  }
  const pending = await validatePendingBackup(record);
  if (pending.program !== config.program_id || pending.wallet !== wallet) {
    throw new Error('Retry file belongs to a different wallet or backup program.');
  }
  return pending;
}

export function rememberPendingBackup(storage: Storage, workspace: string, pending: PendingBackup) {
  if (storage.getItem(pendingKey(workspace)) !== null) throw new Error('Finish the saved pending upload before starting another.');
  storage.setItem(pendingKey(workspace), JSON.stringify(retryFields(pending)));
}

export function clearPendingBackup(storage: Storage, workspace: string, completed: PendingBackup) {
  const raw = storage.getItem(pendingKey(workspace));
  if (!raw) return;
  const saved = JSON.parse(raw) as PendingBackup;
  if (saved.backup_id === completed.backup_id && saved.program === completed.program &&
      saved.wallet === completed.wallet && saved.sha256 === completed.sha256) storage.removeItem(pendingKey(workspace));
}

export function decodeIndex(data: Uint8Array, wallet: PublicKey) {
  if (data.length !== INDEX_BYTES || text.decode(data.subarray(0, 8)) !== 'FMIX0001' ||
      !bytesEqual(data.subarray(8, 40), wallet.toBytes())) throw new Error('Invalid wallet backup index.');
  const sequence = view(data).getBigUint64(48, true);
  const nextSequence = view(data).getBigUint64(40, true);
  const latest = optionalId(data.subarray(56, 64));
  if ((sequence === 0n) !== (latest === null) || nextSequence <= sequence) throw new Error('Invalid wallet backup sequence.');
  return { latest, sequence };
}

function chunkCount(size: number) {
  return Math.ceil(size / CHUNK_BYTES);
}

export function decodeManifest(data: Uint8Array, wallet: PublicKey, id: string): ChainBackup {
  if (data.length !== MANIFEST_BYTES || text.decode(data.subarray(0, 8)) !== 'FMBK0001' ||
      !bytesEqual(data.subarray(8, 40), wallet.toBytes()) || !bytesEqual(data.subarray(40, 48), idBytes(id)) ||
      data[84] !== 1 || data[85] > 1 || data[110] !== 0 || data[111] !== 0) {
    throw new Error('Invalid wallet backup manifest or signing format.');
  }
  const size = view(data).getUint32(48, true);
  const bitmap = view(data).getBigUint64(86, true);
  const sequence = view(data).getBigUint64(94, true);
  const previous = optionalId(data.subarray(102, 110));
  const finalized = data[85] === 1;
  const allChunks = (1n << BigInt(chunkCount(size))) - 1n;
  if (size === 0 || size > MAX_CHAIN_PACKAGE || sequence === 0n || previous === id ||
      (bitmap & ~allChunks) !== 0n || (finalized && bitmap !== allChunks) || (!finalized && previous)) {
    throw new Error('Invalid wallet backup size, sequence or chunk state.');
  }
  return { id, size, digest: hex(data.subarray(52, 84)), bitmap, sequence, previous, finalized };
}

const writable = (pubkey: PublicKey) => ({ pubkey, isWritable: true, isSigner: false });
const readonly = (pubkey: PublicKey) => ({ pubkey, isWritable: false, isSigner: false });
const signer = (pubkey: PublicKey) => ({ pubkey, isWritable: true, isSigner: true });

export class SolanaBackupChain {
  private readonly program: PublicKey;
  private readonly rpc: Connection;
  constructor(private readonly config: WalletBackupConfig, rpc?: Connection) {
    validateChainConfig(config);
    this.program = new PublicKey(config.program_id);
    this.rpc = rpc ?? new Connection(DEVNET_RPC, FINALIZED);
  }

  async verifyNetwork() {
    if (this.config.genesis_hash !== DEVNET_GENESIS || await this.rpc.getGenesisHash() !== DEVNET_GENESIS) {
      throw new Error('RPC is not Solana Devnet. Wallet backup stopped.');
    }
    const program = await this.rpc.getAccountInfo(this.program, FINALIZED);
    if (!program?.executable) throw new Error('The configured wallet backup program is unavailable on Solana Devnet.');
  }

  private index(wallet: PublicKey) {
    return PublicKey.findProgramAddressSync([Buffer.from('fm-index'), wallet.toBuffer()], this.program)[0];
  }

  private manifest(wallet: PublicKey, id: string) {
    return PublicKey.findProgramAddressSync([Buffer.from('fm-backup'), wallet.toBuffer(), idBytes(id)], this.program)[0];
  }

  private shard(manifest: PublicKey, number: number) {
    return PublicKey.findProgramAddressSync([Buffer.from('fm-shard'), manifest.toBuffer(), Buffer.from([number])], this.program)[0];
  }

  private owned(account: AccountInfo<Buffer> | null, length: number, allowUnused = false) {
    if (!account) return null;
    if (allowUnused && !account.executable && account.owner.equals(SystemProgram.programId) && account.data.length === 0) return null;
    if (!account.owner.equals(this.program) || account.executable || account.data.length !== length) {
      throw new Error('Wallet backup account owner or layout does not match the configured program.');
    }
    return account.data;
  }

  private async getManifest(wallet: PublicKey, id: string, allowUnused = false) {
    const account = await this.rpc.getAccountInfo(this.manifest(wallet, id), FINALIZED);
    const data = this.owned(account, MANIFEST_BYTES, allowUnused);
    return data && decodeManifest(data, wallet, id);
  }

  async history(address: string, cursor?: HistoryCursor): Promise<HistoryPage> {
    await this.verifyNetwork();
    const wallet = new PublicKey(address);
    let id = cursor?.id ?? null;
    let before = cursor?.before ?? 0n;
    if (!cursor) {
      const account = await this.rpc.getAccountInfo(this.index(wallet), FINALIZED);
      const data = this.owned(account, INDEX_BYTES, true);
      if (!data) return { entries: [], cursor: null };
      const { latest, sequence } = decodeIndex(data, wallet);
      id = latest;
      before = sequence + 1n;
    }
    const entries: ChainBackup[] = [];
    while (id && entries.length < HISTORY_PAGE_SIZE) {
      const manifest = await this.getManifest(wallet, id);
      if (!manifest?.finalized || manifest.sequence >= before || (!cursor && entries.length === 0 && manifest.sequence !== before - 1n)) {
        throw new Error('Finalized wallet backup history does not match its index.');
      }
      entries.push(manifest);
      before = manifest.sequence;
      id = manifest.previous;
    }
    return { entries, cursor: id ? { id, before } : null };
  }

  async recover(address: string, backup: ChainBackup): Promise<BackupPackage> {
    await this.verifyNetwork();
    const wallet = new PublicKey(address);
    const manifest = await this.getManifest(wallet, backup.id);
    if (!manifest?.finalized || manifest.digest !== backup.digest || manifest.size !== backup.size) {
      throw new Error('Finalized chain backup changed or is unavailable.');
    }
    const manifestAddress = this.manifest(wallet, backup.id);
    const shardCount = Math.ceil(manifest.size / SHARD_BYTES);
    const addresses = Array.from({ length: shardCount }, (_, number) => this.shard(manifestAddress, number));
    const accounts = await this.rpc.getMultipleAccountsInfo(addresses, FINALIZED);
    const payload = new Uint8Array(manifest.size);
    addresses.forEach((_, number) => {
      const data = this.owned(accounts[number], SHARD_BYTES);
      if (!data) throw new Error('A finalized wallet backup shard is missing.');
      const offset = number * SHARD_BYTES;
      payload.set(data.subarray(0, Math.min(SHARD_BYTES, payload.length - offset)), offset);
    });
    const recovered = { backup_id: backup.id, package_b64: Buffer.from(payload).toString('base64'), sha256: backup.digest, byte_size: payload.length };
    await bytesForPackage(recovered);
    return recovered;
  }

  private async planCancellation(address: string, id: string) {
    await this.verifyNetwork();
    const wallet = new PublicKey(address);
    const state = await this.getManifest(wallet, id, true);
    if (!state) throw new Error('No pending upload was found for this wallet and backup ID.');
    if (state.finalized) throw new Error('A finalized backup cannot be canceled.');

    const manifest = this.manifest(wallet, id);
    const index = this.index(wallet);
    const groupMask = (1n << BigInt(CHUNKS_PER_SHARD)) - 1n;
    const shards = Array.from({ length: Math.ceil(state.size / SHARD_BYTES) }, (_, number) => number)
      .filter(number => (state.bitmap & (groupMask << BigInt(number * CHUNKS_PER_SHARD))) !== 0n)
      .map(number => this.shard(manifest, number));
    const closing = [manifest, ...shards];
    const [indexAccount, manifestAccount, ...shardAccounts] = await this.rpc.getMultipleAccountsInfo([index, ...closing], FINALIZED);
    const indexData = this.owned(indexAccount, INDEX_BYTES);
    const manifestData = this.owned(manifestAccount, MANIFEST_BYTES);
    const verified = manifestData && decodeManifest(manifestData, wallet, id);
    if (!indexData || !verified || verified.finalized || verified.sequence !== state.sequence || verified.bitmap !== state.bitmap ||
        verified.size !== state.size || verified.digest !== state.digest) {
      throw new Error('The pending upload changed. Review the current state again.');
    }
    decodeIndex(indexData, wallet);
    const deposits = [manifestAccount!.lamports, ...shardAccounts.map(account => {
      if (!account || !this.owned(account, SHARD_BYTES)) throw new Error('An allocated wallet backup shard is missing.');
      return account.lamports;
    })];
    if (deposits.length !== closing.length || !deposits.every(amount => Number.isSafeInteger(amount) && amount > 0)) {
      throw new Error('The pending backup deposits could not be verified.');
    }
    const refund = deposits.reduce((total, amount) => total + amount, 0);
    const data = Buffer.alloc(17);
    data[0] = 3;
    data.writeBigUInt64LE(verified.sequence, 1);
    data.writeBigUInt64LE(verified.bitmap, 9);
    const instruction = new TransactionInstruction({
      programId: this.program,
      keys: [signer(wallet), readonly(index), ...closing.map(writable)],
      data,
    });
    const balance = await this.rpc.getBalance(wallet, CONFIRMED);
    const { blockhash } = await this.rpc.getLatestBlockhash(CONFIRMED);
    const fee = await this.fee(this.makeTx(wallet, blockhash, instruction));
    if (!Number.isSafeInteger(refund) || !Number.isSafeInteger(balance) || balance < 0) {
      throw new Error('Invalid Solana cancellation estimate.');
    }
    const quote: CancelBackupQuote = {
      id, wallet: wallet.toBase58(), program: this.config.program_id,
      sequence: verified.sequence, bitmap: verified.bitmap, refund, balance, fee,
    };
    return { quote, instruction, closing, wallet };
  }

  async quoteCancellation(address: string, id: string) {
    return (await this.planCancellation(address, id)).quote;
  }

  async cancelPending(provider: PhantomWallet, approved: CancelBackupQuote, current: () => boolean) {
    const assertCurrent = () => {
      if (!current()) throw new Error('The current Flowmory session changed.');
      assertWallet(provider, approved.wallet);
    };
    assertCurrent();
    if (approved.program !== this.config.program_id) throw new Error('Cancellation belongs to a different program.');
    const { instruction, quote, closing, wallet } = await this.planCancellation(approved.wallet, approved.id);
    if (quote.sequence !== approved.sequence || quote.bitmap !== approved.bitmap || quote.refund !== approved.refund ||
        quote.fee > approved.fee || quote.balance < quote.fee) {
      throw new Error('Cancellation costs or the pending upload changed. Review again.');
    }
    const latest = await this.rpc.getLatestBlockhash(CONFIRMED);
    const transaction = this.makeTx(wallet, latest.blockhash, instruction);
    if (await this.fee(transaction) > approved.fee) throw new Error('Cancellation fee changed. Review again.');
    await this.sendApproved(transaction, latest, provider, assertCurrent, FINALIZED);
    const accounts = await this.rpc.getMultipleAccountsInfo(closing, FINALIZED);
    if (accounts.length !== closing.length || accounts.some(account => account &&
        (!account.owner.equals(SystemProgram.programId) || account.executable || account.data.length !== 0))) {
      throw new Error('Cancellation was submitted but the closed accounts could not be verified.');
    }
    assertCurrent();
  }

  private async plan(pending: PendingBackup): Promise<SubmissionPlan> {
    if (this.config.program_id !== pending.program) throw new Error('Saved upload belongs to a different program.');
    await this.verifyNetwork();
    const bytes = await bytesForPackage(pending);
    const wallet = new PublicKey(pending.wallet);
    const index = this.index(wallet);
    const manifest = this.manifest(wallet, pending.backup_id);
    const shards = Array.from({ length: Math.ceil(bytes.length / SHARD_BYTES) }, (_, number) => this.shard(manifest, number));
    const [indexAccount, manifestAccount, ...shardAccounts] = await this.rpc.getMultipleAccountsInfo([index, manifest, ...shards], CONFIRMED);
    const indexData = this.owned(indexAccount, INDEX_BYTES, true);
    const history = indexData && decodeIndex(indexData, wallet);
    const manifestData = this.owned(manifestAccount, MANIFEST_BYTES, true);
    const state = manifestData && decodeManifest(manifestData, wallet, pending.backup_id);
    if (state && (state.size !== bytes.length || state.digest !== pending.sha256)) {
      throw new Error('On-chain backup does not match the saved encrypted bytes.');
    }
    if (state && !state.finalized && history && state.sequence <= history.sequence) {
      throw new Error('A newer backup is finalized. Cancel this older upload to recover its deposit.');
    }
    const instructions: TransactionInstruction[] = [];
    const sizes: number[] = [];
    const add = (keys: { pubkey: PublicKey; isWritable: boolean; isSigner: boolean }[], data: Buffer) => {
      instructions.push(new TransactionInstruction({ programId: this.program, keys, data }));
    };
    let remainingBlocks = 0;
    if (!state) {
      const data = Buffer.alloc(46);
      data[0] = 0;
      data.set(idBytes(pending.backup_id), 1);
      data.writeUInt32LE(bytes.length, 9);
      data.set(Buffer.from(pending.sha256, 'hex'), 13);
      data[45] = 1;
      add([signer(wallet), writable(index), writable(manifest), readonly(SystemProgram.programId)], data);
      sizes.push(MANIFEST_BYTES);
      if (!indexData) sizes.push(INDEX_BYTES);
    }
    if (!state?.finalized) {
      const shardData = shards.map((_, number) => this.owned(shardAccounts[number], SHARD_BYTES, true));
      for (let chunk = 0; chunk < chunkCount(bytes.length); chunk++) {
        const shard = Math.floor(chunk / CHUNKS_PER_SHARD);
        if ((state?.bitmap ?? 0n) & (1n << BigInt(chunk))) {
          if (!shardData[shard]) throw new Error('A previously written wallet backup shard is missing.');
          const start = (chunk % CHUNKS_PER_SHARD) * CHUNK_BYTES;
          const expected = bytes.subarray(chunk * CHUNK_BYTES, (chunk + 1) * CHUNK_BYTES);
          if (!bytesEqual(shardData[shard]!.subarray(start, start + expected.length), expected)) {
            throw new Error('A previously written wallet backup chunk differs from the saved package.');
          }
          continue;
        }
        const data = Buffer.concat([Buffer.from([1, chunk]), Buffer.from(bytes.subarray(chunk * CHUNK_BYTES, (chunk + 1) * CHUNK_BYTES))]);
        add([signer(wallet), writable(manifest), writable(shards[shard]), readonly(SystemProgram.programId)], data);
        remainingBlocks++;
      }
      shardData.forEach(data => { if (!data) sizes.push(SHARD_BYTES); });
      add([signer(wallet), writable(index), writable(manifest), ...shards.map(readonly)], Buffer.from([2]));
    }
    const balance = await this.rpc.getBalance(wallet, CONFIRMED);
    const rent = await Promise.all(sizes.map(size => this.rpc.getMinimumBalanceForRentExemption(size, CONFIRMED)));
    const deposit = rent.reduce((total, amount) => total + amount, 0);
    const fees = instructions.length ? await this.estimateFees(wallet, instructions) : 0;
    if (![balance, deposit, fees].every(n => Number.isSafeInteger(n) && n >= 0)) throw new Error('Invalid Solana fee estimate.');
    return { instructions, quote: { fees, deposit, balance, transactions: instructions.length, remainingBlocks } };
  }

  private makeTx(wallet: PublicKey, blockhash: string, instruction: TransactionInstruction) {
    return new Transaction({ feePayer: wallet, recentBlockhash: blockhash }).add(instruction);
  }

  private async fee(transaction: Transaction) {
    const { value } = await this.rpc.getFeeForMessage(transaction.compileMessage(), CONFIRMED);
    if (value === null || !Number.isSafeInteger(value) || value < 0) throw new Error('Solana fee estimate is unavailable. Retry preflight.');
    return value;
  }

  private async sendApproved(
    transaction: Transaction, latest: { blockhash: string; lastValidBlockHeight: number },
    provider: PhantomWallet, assertCurrent: () => void, commitment: Commitment, authorizeUpload?: () => Promise<void>,
  ) {
    assertCurrent();
    const message = new Uint8Array(transaction.serializeMessage());
    if (authorizeUpload) await authorizeUpload();
    assertCurrent();
    const signed = await provider.signTransaction(transaction);
    assertCurrent();
    if (!bytesEqual(signed.serializeMessage(), message)) throw new Error('Phantom changed the approved transaction. Nothing was submitted.');
    const bytes = signed.serialize();
    // A wallet approval can sit open while the owner withdraws a source.
    if (authorizeUpload) await authorizeUpload();
    assertCurrent();
    const signature = await this.rpc.sendRawTransaction(bytes, { preflightCommitment: CONFIRMED });
    const result = await this.rpc.confirmTransaction({ signature, ...latest }, commitment);
    if (result.value.err) throw new Error('Solana rejected the transaction. Review the current state before retrying.');
    assertCurrent();
  }

  private async estimateFees(wallet: PublicKey, instructions: TransactionInstruction[]) {
    const { blockhash } = await this.rpc.getLatestBlockhash(CONFIRMED);
    // One signer on every transaction, but ask the network for each instruction form.
    const samples = new Map<number, TransactionInstruction>();
    instructions.forEach(ix => samples.set(ix.data[0], ix));
    const prices = new Map<number, number>();
    for (const [kind, ix] of samples) prices.set(kind, await this.fee(this.makeTx(wallet, blockhash, ix)));
    return instructions.reduce((total, ix) => total + prices.get(ix.data[0])!, 0);
  }

  async quote(pending: PendingBackup) {
    return (await this.plan(pending)).quote;
  }

  async publish(
    pending: PendingBackup, provider: PhantomWallet, approved: BackupQuote,
    current: () => boolean, onProgress: (done: number, total: number) => void, authorizeUpload: () => Promise<void>,
  ) {
    const assertCurrent = () => {
      if (!current()) throw new Error('The current Flowmory session changed.');
      assertWallet(provider, pending.wallet);
    };
    assertCurrent();
    const { instructions, quote } = await this.plan(pending);
    if (quote.fees > approved.fees || quote.deposit > approved.deposit || quote.transactions > approved.transactions ||
        quote.balance < quote.fees + quote.deposit) throw new Error('Solana preflight changed or the wallet lacks Devnet SOL. Review costs again.');
    if (instructions.length && typeof authorizeUpload !== 'function') throw new Error(DRAFT_AUTHORITY_ERROR);
    const wallet = new PublicKey(pending.wallet);
    let remaining = approved.fees;
    for (const [index, instruction] of instructions.entries()) {
      assertCurrent();
      const latest = await this.rpc.getLatestBlockhash(CONFIRMED);
      const tx = this.makeTx(wallet, latest.blockhash, instruction);
      remaining -= await this.fee(tx);
      if (remaining < 0) throw new Error('Transaction fees exceed the approved maximum. Review costs again.');
      const commitment = instruction.data[0] === 2 ? FINALIZED : CONFIRMED;
      await this.sendApproved(tx, latest, provider, assertCurrent, commitment, authorizeUpload);
      onProgress(index + 1, instructions.length);
    }
    const rebuilt = await this.recover(pending.wallet, {
      id: pending.backup_id, digest: pending.sha256, size: pending.byte_size,
      bitmap: 0n, sequence: 0n, previous: null, finalized: true,
    });
    assertCurrent();
    if (rebuilt.package_b64 !== pending.package_b64) throw new Error('Finalized ciphertext differs from the prepared package.');
  }
}
