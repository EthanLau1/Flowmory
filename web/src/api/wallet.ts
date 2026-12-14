/** A wallet connection becomes a login only after server verification. */
export interface SolanaWallet {
  connect(): Promise<{ publicKey: { toString(): string } }>;
  signMessage(message: Uint8Array, encoding?: string): Promise<{ signature: Uint8Array } | Uint8Array>;
  disconnect?(): Promise<void>;
}

type Request = <T>(path: string, init?: RequestInit) => Promise<T>;

export async function loginWithWallet(wallet: SolanaWallet, request: Request, ownerProof?: Record<string, string>) {
  const { publicKey } = await wallet.connect();
  const address = publicKey.toString();
  const challenge = await request<{ nonce: string; message?: string }>('/api/auth/wallet/nonce', {
    method: 'POST', headers: ownerProof, body: JSON.stringify({ address }),
  });
  const signed = await wallet.signMessage(new TextEncoder().encode(challenge.message ?? challenge.nonce), 'utf8');
  const bytes = signed instanceof Uint8Array ? signed : signed.signature;
  if (!(bytes instanceof Uint8Array) || !bytes.length) throw new Error('钱包没有返回有效签名。');
  const signature = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  const session = await request<{ token: string; wallet: string }>('/api/auth/wallet/verify', {
    method: 'POST', headers: ownerProof, body: JSON.stringify({ address, nonce: challenge.nonce, signature }),
  });
  if (!session.token || session.wallet !== address) throw new Error('钱包身份验证结果不一致。');
  const verified = await request<{ wallet: string }>('/api/auth/me', {
    headers: { Authorization: `Bearer ${session.token}` },
  });
  if (verified.wallet !== address) throw new Error('会话验证失败。');
  return session;
}

export async function signBackupDerivation(wallet: SolanaWallet, address: string): Promise<string> {
  // Fixed protocol message bytes must match backend derivation for existing keys.
  const message = new TextDecoder().decode(new Uint8Array([76, 76, 77, 45, 87, 111, 114, 107, 77, 101, 109, 32, 100, 101, 116, 101, 114, 109, 105, 110, 105, 115, 116, 105, 99, 32, 98, 97, 99, 107, 117, 112, 32, 107, 101, 121, 32, 100, 101, 114, 105, 118, 97, 116, 105, 111, 110, 32, 118, 49, 10, 87, 97, 108, 108, 101, 116, 58, 32, 123, 119, 97, 108, 108, 101, 116, 125, 10, 80, 117, 114, 112, 111, 115, 101, 58, 32, 98, 97, 99, 107, 117, 112, 45, 101, 110, 99, 114, 121, 112, 116, 105, 111, 110])).replace("{wallet}", address);
  const signed = await wallet.signMessage(new TextEncoder().encode(message), 'utf8');
  const bytes = signed instanceof Uint8Array ? signed : signed.signature;
  if (!(bytes instanceof Uint8Array) || !bytes.length) throw new Error('钱包没有返回有效签名。');
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
