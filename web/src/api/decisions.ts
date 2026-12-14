import { API_BASE } from './endpoints';
import { FlowmoryApiError, request } from './client';

export function decisions<T>(token: string, project_id: string,
  op: 'list' | 'export' | 'import' | 'correct' | 'publish', input: unknown, confirmation?: string) {
  const local = ['localhost', '127.0.0.1', '[::1]'];
  const url = new URL(API_BASE || '/', window.location.href);
  if (!local.includes(url.hostname) || !local.includes(window.location.hostname)
      || !['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Local gateway required');
  }
  return request<T>('/api/v1/decisions/' + op, {
    // Federation preparation alone may take 30s, before release writes.
    timeoutMs: op === 'publish' ? 60_000 : undefined,
    method: 'POST', redirect: 'error', headers: { Authorization: 'Bearer ' + token },
    body: JSON.stringify({ project_id, request: input, confirmation }),
  });
}

export async function publishDecisions(token: string, projectId: string) {
  try {
    const release = await decisions<{status: string; release_id?: string}>(token, projectId, 'publish', {});
    if (release.status === 'ok' && release.release_id) return 'published';
    if (release.status === 'blocked') return 'blocked';
  } catch (error) {
    if (error instanceof FlowmoryApiError && [400, 401, 403, 409].includes(error.status)) return 'blocked';
  }
  // A disconnected client cannot cancel a gateway write.
  return 'unknown';
}

export function publicationMessage(result: Awaited<ReturnType<typeof publishDecisions>>, zh: boolean) {
  if (result === 'published') return zh ? '已发布，请开启新会话。' : 'Published. Start a fresh session.';
  if (result === 'blocked') return zh ? '发布受阻，请检查授权和采集状态后重新发布。' : 'Publication blocked. Check access and collection before republishing.';
  return zh ? '发布结果待确认，服务端可能仍在处理。请稍后刷新核对版本，勿重复提交。'
    : 'Publication unconfirmed. Processing may continue. Refresh later to verify the release before retrying.';
}

export async function confirmAndPublish(token: string, projectId: string, operation: 'import' | 'correct',
  input: unknown, confirmation: string) {
  const saved = await decisions<{status: string}>(token, projectId, operation, input, confirmation);
  if (!['republish_required', 'already_applied'].includes(saved.status)) throw new Error('Confirmation failed');
  return publishDecisions(token, projectId);
}

export interface Portable {
  package: { sha256: string; events: { key: string; state: string }[] };
  markdown: string;
  bytes: number;
}
