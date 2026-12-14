import { FlowmoryApiError, request, withQuery } from './client';
import { ENDPOINTS } from './endpoints';

export interface SourceText {
  claim_id: string;
  release_id: string;
  path: string;
  content: string;
  size: number;
  redacted: boolean;
}

export async function viewSource(claimId: string, releaseId: string, token: string): Promise<SourceText> {
  if (!claimId || !releaseId || !token) throw new Error('Enable local access and select a current published source.');
  const source = await request<SourceText>(withQuery(ENDPOINTS.sourceView, { claim_id: claimId, release_id: releaseId }), {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (source.claim_id !== claimId || source.release_id !== releaseId || typeof source.content !== 'string') {
    throw new FlowmoryApiError(409, { code: 'E_SOURCE_RELEASE', message: 'Source response does not match the selected publication.' });
  }
  return source;
}

export async function viewCollectedSource(itemId: string, releaseId: string, token: string): Promise<SourceText> {
  const source = await request<SourceText>(withQuery('/api/collection/source', { item_id: itemId, release_id: releaseId }), {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (source.claim_id !== itemId || source.release_id !== releaseId || typeof source.content !== 'string') {
    throw new FlowmoryApiError(409, { code: 'E_SOURCE_RELEASE', message: 'Collection response does not match the selected version.' });
  }
  return source;
}
