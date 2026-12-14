import { PRODUCT } from '../product';
import { request } from './client';
import { loginWithWallet, type SolanaWallet } from './wallet';

export interface Session { token: string; wallet: string; kind?: 'local' | 'wallet'; principal?: string; expires_in?: number; expiresAt?: number; }

export async function openSession(ownerAccessCode: string): Promise<Session> {
  const ownerProof = { 'X-Flowmory-Local-Access': ownerAccessCode };
  if (PRODUCT.auth === 'wallet') {
    const wallet = (window as Window & { solana?: SolanaWallet }).solana;
    if (!wallet?.connect || !wallet.signMessage) throw new Error('未发现支持签名的 Solana 钱包，请安装或启用钱包扩展。');
    return loginWithWallet(wallet, request, ownerProof);
  }
  const requestedAt = Date.now();
  const session = await request<Session>('/api/auth/local', { method: 'POST', headers: ownerProof, body: '{}' });
  if (!session.token || session.kind !== 'local') throw new Error('Local access could not be established.');
  const verified = await request<Session>('/api/auth/me', { headers: { Authorization: `Bearer ${session.token}` } });
  if (verified.kind !== 'local' || verified.wallet !== session.wallet) throw new Error('Local access could not be established.');
  const ttl = session.expires_in;
  return typeof ttl === 'number' && Number.isFinite(ttl) && ttl > 0
    ? { ...session, expiresAt: requestedAt + ttl * 1000 } : session;
}
