import { PRODUCT } from '../product';

export interface SnapshotFile {
  format: typeof PRODUCT.snapshotFormat;
  product?: typeof PRODUCT.id;
  backup_id: string;
  encrypted_payload_b64: string;
  sha256: string;
  byte_size: number;
}

export async function validateSnapshot(value: unknown): Promise<SnapshotFile> {
  const file = value as Partial<SnapshotFile> | null;
  if (!file || file.format !== PRODUCT.snapshotFormat) throw new Error('Select an exported Format 3 snapshot. Illustrative browser snapshots use a different format.');
  if (file.product !== undefined && file.product !== PRODUCT.id) throw new Error('Snapshot belongs to another product.');
  if (typeof file.backup_id !== 'string' || !/^bk_[a-zA-Z0-9_-]+$/.test(file.backup_id) || typeof file.encrypted_payload_b64 !== 'string' || typeof file.sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(file.sha256)) throw new Error('Invalid snapshot metadata.');
  if (!Number.isSafeInteger(file.byte_size) || file.byte_size! <= 0 || file.byte_size! > 16 * 1024 * 1024 || file.encrypted_payload_b64.length > 24 * 1024 * 1024) throw new Error('Invalid snapshot size.');
  let payload: Uint8Array;
  try { payload = Uint8Array.from(atob(file.encrypted_payload_b64), c => c.charCodeAt(0)); }
  catch { throw new Error('Invalid snapshot encoding.'); }
  if (payload.length !== file.byte_size) throw new Error('Snapshot size does not match.');
  const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new Uint8Array(payload).buffer)), byte => byte.toString(16).padStart(2, '0')).join('');
  if (digest !== file.sha256) throw new Error('Snapshot integrity check failed.');
  return file as SnapshotFile;
}

export function downloadFile(text: string, name: string, type: string) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const anchor = document.createElement('a');
  anchor.href = url; anchor.download = name; anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}
