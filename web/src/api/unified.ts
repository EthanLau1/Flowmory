import { request, withQuery } from './client';
import { ENDPOINTS } from './endpoints';

export interface EvidenceMetadata {
  evidence_kind?: string;
  delivery_role?: string;
  source_role?: string;
}

export interface PublishedItem extends EvidenceMetadata {
  id: string; text: string; tool: string; source: string; line?: number;
  scope: string | string[]; section: string[];
  authority?: string;
  restored_from?: { restore_job_id: string; release_id: string };
  provenance?: Array<{ tool: string; source_label?: string; event_id?: string; candidate_id?: string }>;
}

export interface WorkflowSkillReference {
  step_index: number; name: string; host?: string; required?: boolean;
}

export interface InternalWorkflow extends EvidenceMetadata {
  id: string; title?: string; summary?: string; steps?: string[];
  scope?: string | string[]; status?: string; sources?: PublishedItem[];
  trigger?: string; exceptions?: string[]; verification?: string[];
  phases?: string[]; roles?: string[]; preconditions?: string[];
  reports?: { passed: number; failed: number; latest: string | null; failures: string[] } | null;
  alignment_status?: 'aligned' | 'unaligned' | 'unverified';
  skill_references?: string[];
  workflow_skill_references?: WorkflowSkillReference[];
}

export interface ObservedWorkflowRecord {
  sources?: PublishedItem[];
  id: string; state: 'observed'; project_id: string; tool: string; task: string; task_id: string;
  session_ids: string[]; evidence_ids: string[]; steps: string[];
  step_variants: Array<{ steps: string[]; evidence_ids: string[] }>;
  decisions: string[]; changes: string[]; verification: string[]; risks: string[]; open_questions: string[];
}

export interface CollectedDocument {
  id: string; category: 'workflow' | 'memory' | 'skills'; name: string; scope: string;
  project_id?: string; task_id?: string; variant_count: number;
  provenance: Array<{ tool: string; path: string; sha256: string }>;
}

export interface CollectionCatalog {
  status: string; available: boolean; release_id?: string; last_scan_at?: string;
  publication?: { status: 'ok' | 'degraded' | 'error' | 'not_required'; release_id?: string;
    unchanged?: boolean; reason?: string; error_type?: string; error_code?: string };
  authority?: 'restored-history';
  counts?: { workflow: number; memory: number; skills: number }; unscoped?: number; tools?: string[];
  documents?: CollectedDocument[];
  skills?: Array<{ id: string; name: string; scope: string; project_id?: string; task_id?: string;
    variant_count: number; provenance: Array<{ tool: string; path: string; sha256: string }> }>;
}

export interface AuthorizedProject {
  project_path: string;
  project_id: string;
}

export interface UnifiedSnapshot {
  reason?: string;
  collection?: CollectionCatalog & { restored?: CollectionCatalog };
  available: boolean; release_id: string | null; generated_at: string | null;
  owner_id?: string;
  coverage: { published_sources: string[]; captured_sources: string[]; unmerged_sources: string[] };
  workflow: {
    id: 'workflow'; basis: 'published_rules' | 'fused_evidence'; steps: string[]; loop_source: PublishedItem | null;
    ambiguous_loop: boolean; rule_count: number; rules: PublishedItem[];
    workflows?: InternalWorkflow[];
    records?: ObservedWorkflowRecord[];
    owner_id?: string;
  };
  memory: {
    id: 'memory'; total_count: number | null; page_total?: number | null;
    scope_counts: { global: number; project: number; unknown: number };
    conflict_count: number; offset: number; page_size: number; items: PublishedItem[];
    owner_id?: string;
  };
}

// Only the authenticated gateway's exact mappings can select a project body.
export async function authorizedProjects(token: string): Promise<AuthorizedProject[]> {
  const response = await request<{ projects: AuthorizedProject[] }>(ENDPOINTS.unifiedProjects, {
    headers: { Authorization: `Bearer ${token}` },
  });
  const projects = response.projects;
  if (!Array.isArray(projects) || projects.some(project =>
    typeof project?.project_path !== 'string' || !project.project_path.trim() ||
    typeof project.project_id !== 'string' || !project.project_id.trim()
  ) || new Set(projects.map(project => project.project_path)).size !== projects.length) {
    throw new Error('Invalid authorized project list');
  }
  return projects;
}

export type ProjectDocumentCategory = 'workflow' | 'memory';
export interface ProjectDocumentPage { markdown: string; nextCursor: string | null; oversized: string[] }
export class ProjectDocumentScopeError extends Error {}
interface ScopedRead {
  reason?: string;
  status: string;
  markdown: string;
  release_id: string | null;
  products: Partial<Record<ProjectDocumentCategory, { release_id: string }>>;
  omitted: string[];
  page?: { next_cursor: string | null; oversized: string[] };
}

export async function readProjectDocument(projectPath: string, projectId: string, releaseId: string,
    token: string, category: ProjectDocumentCategory, cursor?: string): Promise<ProjectDocumentPage> {
  if (!projectPath || !projectId || !releaseId || !token) throw new Error('Missing project read scope');
  const packet = await request<ScopedRead>(withQuery(ENDPOINTS.unifiedRead, {
    project_path: projectPath, project_id: projectId, release_id: releaseId, category, token_budget: 32768, cursor,
  }), { headers: { Authorization: `Bearer ${token}` } });
  if (packet.reason === 'workspace_unavailable') throw new ProjectDocumentScopeError('当前目录没有可核验的授权项目。');
  if (packet.reason === 'important_rules_exceed_token_budget' || !packet.page && packet.omitted?.length) {
    throw new Error('当前读取上限不足以显示完整项目文档。');
  }
  if (packet.status !== 'ok' || packet.release_id !== releaseId ||
      packet.products?.[category]?.release_id !== releaseId || Object.keys(packet.products).length !== 1 ||
      typeof packet.markdown !== 'string' || !packet.markdown.trim() || !Array.isArray(packet.omitted)) {
    throw new ProjectDocumentScopeError('无法读取同一版本的两份完整文档，请刷新项目。');
  }
  if (packet.page && (!(packet.page.next_cursor === null || typeof packet.page.next_cursor === 'string')
      || !Array.isArray(packet.page.oversized))) {
    throw new ProjectDocumentScopeError('无法读取同一版本的两份完整文档，请刷新项目。');
  }
  return { markdown: packet.markdown, nextCursor: packet.page?.next_cursor ?? null, oversized: packet.page?.oversized ?? [] };
}
