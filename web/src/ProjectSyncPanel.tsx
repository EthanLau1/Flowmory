import { useEffect, useRef, useState } from 'react';
import {
  confirmProjectSync,
  confirmRemoveProjectSync,
  fetchProjectSyncStatus,
  previewProjectSync,
  previewRemoveProjectSync,
  type ProjectSyncPreviewResponse,
  type ProjectSyncStatusResponse,
  type SyncProjectRow,
} from './api/projectSync';
import { displayMessage, errorMessage, type Language, type UiMessage } from './i18n';

interface Props {
  language: Language;
  token?: string;
  refreshTrigger?: number;
}

export default function ProjectSyncPanel({ language, token, refreshTrigger = 0 }: Props) {
  const L = (zh: string, en: string) => (language === 'zh' ? zh : en);
  const [data, setData] = useState<ProjectSyncStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UiMessage>('');
  const [statusMsg, setStatusMsg] = useState<UiMessage>('');

  const [selectedTargets, setSelectedTargets] = useState<Record<string, string[]>>({});
  const [preview, setPreview] = useState<{ projectPath: string; targets: string[]; data: ProjectSyncPreviewResponse } | null>(null);

  const contextVersion = useRef(0);
  const statusRequest = useRef(0);

  async function refresh() {
    if (!token) return;
    const ctx = contextVersion.current;
    const requestId = ++statusRequest.current;
    setLoading(true);
    setError('');
    try {
      const res = await fetchProjectSyncStatus(token);
      if (ctx === contextVersion.current && requestId === statusRequest.current) {
        setData(res);
        setPreview(current => current && res.projects.some(project => project.project_path === current.projectPath
          && project.status !== 'not_approved') ? current : null);
      }
    } catch (err) {
      if (ctx === contextVersion.current && requestId === statusRequest.current) {
        setData(null);
        setError(errorMessage(err));
      }
    } finally {
      if (ctx === contextVersion.current && requestId === statusRequest.current) setLoading(false);
    }
  }

  useEffect(() => {
    setPreview(null);
    setStatusMsg('');
    setError('');
    setBusy(false);
    if (token) void refresh();
    else {
      setData(null);
      setSelectedTargets({});
      setLoading(false);
    }
    return () => { ++contextVersion.current; };
  }, [token, refreshTrigger]);

  function targetsFor(project: SyncProjectRow): string[] {
    return selectedTargets[project.project_path]
      ?? (project.targets.length ? project.targets : (data?.default_targets ?? ['AGENTS.md']));
  }

  function toggleTarget(project: SyncProjectRow, rel: string) {
    const current = targetsFor(project);
    const next = current.includes(rel)
      ? current.filter(item => item !== rel)
      : [...current, rel];
    if (next.length === 0) return;
    setSelectedTargets(prev => ({ ...prev, [project.project_path]: next }));
    if (preview?.projectPath === project.project_path) setPreview(null);
  }

  async function handlePreview(project: SyncProjectRow, operation: 'sync' | 'remove') {
    if (!token || project.status === 'not_approved') return;
    const ctx = contextVersion.current;
    const targets = targetsFor(project);
    setBusy(true);
    setError('');
    setStatusMsg('');
    setPreview(null);
    try {
      const res = operation === 'sync'
        ? await previewProjectSync(token, project.project_path, targets)
        : await previewRemoveProjectSync(token, project.project_path, targets);
      if (ctx === contextVersion.current) setPreview({ projectPath: project.project_path, targets, data: res });
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setBusy(false);
    }
  }

  async function handleConfirm() {
    if (!token || !preview || preview.data.status !== 'ready' || !preview.data.plan_hash) return;
    const ctx = contextVersion.current;
    setBusy(true);
    setError('');
    setPreview(null);
    try {
      const res = preview.data.operation === 'sync'
        ? await confirmProjectSync(token, preview.projectPath, preview.data.plan_hash, preview.targets)
        : await confirmRemoveProjectSync(token, preview.projectPath, preview.data.plan_hash, preview.targets);
      if (ctx !== contextVersion.current) return;
      await refresh();
      if (ctx !== contextVersion.current) return;
      const operation = preview.data.operation;
      if (res.status === 'unchanged') {
        setStatusMsg({ zh: '目标文件已经处于所选状态。', en: 'The target files already have the selected state.' });
      } else if (operation === 'sync' && res.status === 'synced') {
        setStatusMsg({ zh: `同步完成：${preview.projectPath}`, en: `Sync complete: ${preview.projectPath}` });
      } else if (operation === 'remove' && res.status === 'removed') {
        setStatusMsg({ zh: `已移除受管区块：${preview.projectPath}`, en: `Managed sync block removed: ${preview.projectPath}` });
      } else {
        const reason = res.reason || res.status;
        setError({ zh: `操作未完成（${reason}）。请查看当前状态并重新预览。`,
          en: `The operation did not complete (${reason}). Check the current status and preview again.` });
      }
    } catch (err) {
      if (ctx !== contextVersion.current) return;
      await refresh();
      if (ctx === contextVersion.current) {
        const reason = errorMessage(err);
        setError({
          zh: `${displayMessage(reason, 'zh')} 请查看同步状态并重新预览。`,
          en: `${displayMessage(reason, 'en')} Check the sync status and preview again.`,
        });
      }
    } finally {
      if (ctx === contextVersion.current) setBusy(false);
    }
  }

  function syncStatusBadge(status: SyncProjectRow['status']) {
    if (status === 'up_to_date' && !data?.active_release_id) {
      return L('发布不可用 · 待核验', 'Publication unavailable · Pending verification');
    }
    const map: Record<SyncProjectRow['status'], [string, string]> = {
      not_synced: ['未同步', 'Not synced'],
      up_to_date: ['已同步最新', 'Up to date'],
      stale: ['文档已变动 · 待更新', 'Stale · Needs resync'],
      drifted: ['本地文件已变动', 'Local file drifted'],
      needs_review: ['待复核', 'Needs review'],
      not_approved: ['采集授权已停止', 'Collection authorization stopped'],
    };
    const [zh, en] = map[status] ?? ['未知', 'Unknown'];
    return L(zh, en);
  }

  if (!token) {
    return (
      <article className="card" id="project-sync-panel" data-project-sync-panel="true">
        <h2>{L('项目三步安全同步闸门', 'Project 3-step sync gate')}</h2>
        <p className="small-copy">{L('请先在顶栏解锁本机访问，再查看已授权项目的同步状态或执行“预览 → 确认”同步与撤回。', 'Unlock local access in the top bar to view authorized project sync status and run Preview -> Confirm sync or remove.')}</p>
      </article>
    );
  }

  const allowedTargets = data?.allowed_targets ?? ['AGENTS.md'];

  return (
    <article className="card" id="project-sync-panel" data-project-sync-panel="true">
      <div className="toolbar">
        <h2>{L('项目三步安全同步闸门', 'Project 3-step sync gate')}</h2>
        <button type="button" disabled={loading || busy} onClick={() => void refresh()}>
          {loading ? L('核验中…', 'Checking…') : L('刷新同步状态', 'Refresh sync status')}
        </button>
      </div>
      <p className="small-copy">
        {L('为已授权项目安装只读命令，由工具读取当前版本。预览会展示相对路径和受管区块变化。', 'Install a read-only command for authorized projects so tools can read the current release. Preview shows relative paths and managed block changes.')}
      </p>

      {data && data.tools.length > 0 && (
        <div className="demo-evidence" id="tool-three-states" aria-label={L('工具状态明细', 'Tool state breakdown')}>
          <strong>{L('工具接入三态（已配置 / 待宿主信任 / 已验证读取）', 'Tool states (Configured / Pending host trust / Verified read)')}</strong>
          {data.tools.filter(tool => tool.installed || tool.configured || tool.pending_host_trust || tool.verified_read || tool.diagnostic_readback).map(tool => (
            <div className="row" key={tool.tool_id} data-tool-state={tool.tool_id}>
              <div className="tool-copy">
                <strong>{tool.display_name}</strong>
                {tool.host_trust_hint && tool.pending_host_trust && <small>{tool.host_trust_hint}</small>}
                {tool.diagnostic_readback && <small>{L('有诊断回执 · 实际任务另行核验', 'Diagnostic receipt available · Task use verified separately')}</small>}
              </div>
              <div className="actions">
                <span className="badge" data-state-configured={String(tool.configured)}>
                  {L('已配置', 'Configured')}: {tool.configured ? L('是', 'Yes') : L('否', 'No')}
                </span>
                <span className="badge" data-state-pending-trust={String(tool.pending_host_trust)}>
                  {L('待宿主信任', 'Pending host trust')}: {tool.pending_host_trust ? L('是', 'Yes') : L('否', 'No')}
                </span>
                <span className="badge" data-state-verified-read={String(tool.verified_read)}>
                  {L('已验证读取', 'Verified read')}: {tool.verified_read ? L('是', 'Yes') : L('否', 'No')}
                </span>
              </div>
            </div>
          ))}
        </div>
      )}

      {error && <p className="error-message" role="alert">{displayMessage(error, language)}</p>}
      {statusMsg && <p className="notice success" role="status">{displayMessage(statusMsg, language)}</p>}

      <div id="sync-project-list">
        {loading && !data ? <p role="status">{L('正在读取同步状态…', 'Loading sync status…')}</p> : !data?.projects.length ? (
          <p className="small-copy">{L('当前还没有已授权的项目，请先在上方定位并授权项目目录。', 'No authorized projects yet. Select and confirm a project folder above first.')}</p>
        ) : (
          data.projects.map(project => {
            const currentTargets = targetsFor(project);
            const notApproved = project.status === 'not_approved';
            return (
              <div className="detail" key={project.project_path} data-sync-project={project.project_id} data-sync-status={project.status}>
                <div className="row">
                  <div className="tool-copy">
                    <strong>{project.project_name}</strong>
                    <small className="path-text">{project.project_id} · {project.synced_release_id ? `${L('已同步版本', 'Synced')}: ${project.synced_release_id}` : L('尚未同步', 'Not yet synced')}</small>
                    {notApproved && <small className="path-text">{project.project_path}</small>}
                  </div>
                  <span className="badge">{syncStatusBadge(project.status)}</span>
                </div>

                {notApproved && project.retraction_warning && (
                  <div className="notice" data-retraction-warning="true" role="status">
                    <p>{L('如需清理，请手动检查以下文件，只移除 FLOWMORY:SYNC:START 到 FLOWMORY:SYNC:END 的同步区块，保留其余自己的内容。', 'To clean up, inspect these files manually. Remove only the sync block between FLOWMORY:SYNC:START and FLOWMORY:SYNC:END and keep your own text.')}</p>
                    <ul>{project.targets.map(rel => <li key={rel}><code>{rel}</code></li>)}</ul>
                  </div>
                )}

                {!notApproved && project.retraction_warning && (
                  <div className="notice" data-retraction-warning="true" role="status">
                    {L('源头已发生撤回或暂停，但已写入本项目文件的内容可能仍留在本地，建议通过下方“预览撤回”清理。', 'Source content was retracted or paused, but synced text may still remain in local project files. Use Preview remove below to clean it safely.')}
                  </div>
                )}

                {project.status === 'needs_review' && (
                  <div className="notice error-message" role="alert">
                    {L('上次写入或回滚未能确认完整，当前标记为“待复核”，请检查项目文件后再预览同步或撤回。', 'Previous write/rollback could not confirm full consistency. Inspect project files before retrying.')}
                  </div>
                )}

                {!notApproved && <div className="actions">
                  {allowedTargets.map(rel => (
                    <label key={rel} style={{ display: 'inline-flex', alignItems: 'center', gap: '4px', fontSize: '12px' }}>
                      <input
                        type="checkbox"
                        checked={currentTargets.includes(rel)}
                        disabled={busy || loading}
                        onChange={() => toggleTarget(project, rel)}
                      />
                      <code>{rel}</code>
                    </label>
                  ))}
                </div>}

                {!notApproved && <div className="actions">
                  <button
                    type="button"
                    className="primary"
                    data-sync-preview={project.project_id}
                    disabled={busy || loading}
                    onClick={() => void handlePreview(project, 'sync')}
                  >
                    {L('预览同步', 'Preview sync')}
                  </button>
                  <button
                    type="button"
                    data-remove-preview={project.project_id}
                    disabled={busy || loading}
                    onClick={() => void handlePreview(project, 'remove')}
                  >
                    {L('预览撤回', 'Preview remove')}
                  </button>
                </div>}
              </div>
            );
          })
        )}
      </div>

      {preview && (
        <div className="demo-evidence" id="sync-preview-box" role="region" aria-label={L('同步改动预览', 'Sync change preview')}>
          <strong>
            {preview.data.operation === 'sync'
              ? L('确认同步改动（仅展示相对路径与受管区块）', 'Confirm sync changes (relative paths & managed block only)')
              : L('确认受控撤回（仅移除同步受管区块）', 'Confirm controlled remove (removes sync block only)')}
          </strong>
          {preview.data.status !== 'ready' ? (
            <p className="error-message">{preview.data.reason === 'tool_binding_already_exists'
              ? L('选中的文件已有 Flowmory 接入，请从工具连接更新现有入口。', 'A selected file already has a Flowmory entry. Update that entry from the tool connection.')
              : `${L('预览被阻止：', 'Preview blocked: ')}${preview.data.reason ?? ''}`}</p>
          ) : (
            <>
              {preview.data.expires_at && (
                <p className="small-copy">{L('15 分钟一次性确认单有效期至：', '15-minute single-use ticket valid until: ')}<code>{preview.data.expires_at}</code></p>
              )}
              {(preview.data.targets ?? []).map(item => (
                <div className="detail" key={item.relative_path}>
                  <strong><code>{item.relative_path}</code></strong>
                  <small>
                    {item.unchanged ? L('无变化', 'Unchanged') : L('将更新受管区块', 'Will update managed block')}
                    {item.will_backup ? ` · ${L('首次写入前自动保留 .before 备份', 'Will create .before backup')}` : ''}
                  </small>
                  {item.managed_block_before && <pre>{L('改前受管区块：\n', 'Before managed block:\n')}{item.managed_block_before}</pre>}
                  {item.managed_block_after && <pre>{L('改后受管区块：\n', 'After managed block:\n')}{item.managed_block_after}</pre>}
                </div>
              ))}
              <div className="actions">
                <button
                  id="confirm-project-sync"
                  type="button"
                  className="primary"
                  disabled={busy}
                  onClick={() => void handleConfirm()}
                >
                  {preview.data.operation === 'sync' ? L('确认同步', 'Confirm sync') : L('确认撤回', 'Confirm remove')}
                </button>
                <button type="button" disabled={busy} onClick={() => setPreview(null)}>
                  {L('取消', 'Cancel')}
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </article>
  );
}
