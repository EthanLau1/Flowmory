import { useEffect, useRef, useState } from 'react';
import {
  confirmRelocation,
  fetchRelocationStatus,
  previewRelocation,
  type RelocationPreviewResponse,
  type RelocationStatusResponse,
} from './api/item4';
import { displayMessage, errorMessage, type Language, type UiMessage } from './i18n';

interface Props {
  language: Language;
  token?: string;
  restoreJobId?: string;
  onRelocated?: () => void;
  onGoToSyncScreen?: () => void;
}

export default function RestoreRelocateWizard({
  language,
  token,
  restoreJobId,
  onRelocated,
  onGoToSyncScreen,
}: Props) {
  const L = (zh: string, en: string) => (language === 'zh' ? zh : en);
  const [data, setData] = useState<RelocationStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [paths, setPaths] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<RelocationPreviewResponse | null>(null);
  const [error, setError] = useState<UiMessage>('');
  const [notice, setNotice] = useState<UiMessage>('');
  const contextVersion = useRef(0);

  async function refresh() {
    if (!token || !restoreJobId) return;
    const ctx = contextVersion.current;
    setLoading(true);
    setError('');
    try {
      const res = await fetchRelocationStatus(token, restoreJobId);
      if (ctx !== contextVersion.current) return;
      setData(res);
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setLoading(false);
    }
  }

  useEffect(() => {
    ++contextVersion.current;
    setPreview(null);
    setNotice('');
    setError('');
    setBusy(false);
    setData(null);
    setPaths({});
    if (token && restoreJobId) void refresh();
    else setLoading(false);
    return () => { ++contextVersion.current; };
  }, [token, restoreJobId]);

  async function handlePreview(sourceProjectId: string, target: string) {
    if (!token || !restoreJobId) return;
    const targetPath = target.trim();
    if (!targetPath) return;
    const ctx = contextVersion.current;
    setBusy(true);
    setError('');
    setNotice('');
    setPreview(null);
    try {
      const res = await previewRelocation(token, {
        restore_job_id: restoreJobId,
        source_project_id: sourceProjectId,
        target_path: targetPath,
      });
      if (ctx !== contextVersion.current) return;
      setPreview(res);
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setBusy(false);
    }
  }

  async function handleConfirm() {
    if (!token || !preview || preview.status !== 'ready' || !preview.plan_hash) return;
    const ctx = contextVersion.current;
    setBusy(true);
    setError('');
    try {
      const res = await confirmRelocation(token, preview.plan_hash);
      if (ctx !== contextVersion.current) return;
      setPreview(null);
      setNotice({
        zh: `已完成目录重定位（${res.source_project_id} → ${res.target_path}）。本次未改动项目文件，可前往“项目与工具同步”按三步闸门同步。`,
        en: `Relocated ${res.source_project_id} to ${res.target_path}. No host project files were modified; open Projects & tool sync when ready to sync.`,
      });
      await refresh();
      if (ctx === contextVersion.current) onRelocated?.();
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setBusy(false);
    }
  }

  if (!token || !restoreJobId) return null;

  return (
    <article className="card" id="restore-relocate-wizard" data-relocate-wizard="true" style={{ marginTop: '16px' }}>
      <div className="toolbar">
        <h2>{L('恢复后项目目录重定位向导', 'Post-restore folder relocation wizard')}</h2>
        <button type="button" disabled={loading || busy} onClick={() => void refresh()}>
          {loading ? L('读取中…', 'Loading…') : L('刷新项目清单', 'Refresh projects')}
        </button>
      </div>
      <p className="small-copy">
        {L('换电脑或移动目录后，在这里为恢复出来的历史项目认领新的本机文件夹。重定位只更新内部映射，绝不自动改写项目文件。', 'Re-link restored historical projects to their new folders on this machine. Relocation only updates internal maps and never writes host project files.')}
      </p>

      {error && <p className="error-message" role="alert">{displayMessage(error, language)}</p>}
      {notice && <p className="notice success" role="status">{displayMessage(notice, language)}</p>}

      {loading && !data ? <p role="status">{L('正在读取恢复项目…', 'Loading restored projects…')}</p> : !data?.projects.length ? (
        <p className="small-copy">{L('本次恢复快照中暂无需要重定位的历史项目。', 'No historical projects require relocation in this restore snapshot.')}</p>
      ) : (
        data.projects.map(item => (
          <div className="detail" key={item.source_project_id} data-relocate-project={item.source_project_id}>
            <div className="row">
              <div className="tool-copy">
                <strong>{item.label}</strong>
                <small className="path-text">
                  {item.source_project_id}
                  {item.mapped_path ? ` → ${item.mapped_path}` : ''}
                </small>
              </div>
              <span className="badge">
                {item.status === 'relocated' ? L('已重定位', 'Relocated') : L('待重定位', 'Pending')}
              </span>
            </div>

            <div className="actions">
              <input
                aria-label={`${L('新本地目录', 'New local folder')}: ${item.source_project_id}`}
                data-relocate-input={item.source_project_id}
                placeholder={L('输入本机项目文件夹绝对路径', 'Enter absolute local project folder path')}
                value={paths[item.source_project_id] ?? item.mapped_path ?? ''}
                disabled={busy}
                onChange={e => {
                  const val = e.target.value;
                  setPaths(prev => ({ ...prev, [item.source_project_id]: val }));
                  if (preview?.source_project_id === item.source_project_id) setPreview(null);
                }}
              />
              <button
                type="button"
                data-relocate-preview={item.source_project_id}
                disabled={busy || !(paths[item.source_project_id] ?? item.mapped_path ?? '').trim()}
                onClick={() => void handlePreview(item.source_project_id, paths[item.source_project_id] ?? item.mapped_path ?? '')}
              >
                {L('预览重定位', 'Preview relocation')}
              </button>
            </div>
          </div>
        ))
      )}

      {preview && (
        <div className="demo-evidence" id="relocate-preview-box" role="region" aria-label={L('重定位确认', 'Relocation confirmation')}>
          {preview.status !== 'ready' ? (
            <p className="error-message">
              {L('无法重定位：目标目录已绑定到其他项目', 'Relocation blocked: target folder is already bound to another project')}
              {preview.existing_project_id ? ` (${preview.existing_project_id})` : ''}
            </p>
          ) : (
            <>
              <strong>{L('确认目录重定位', 'Confirm folder relocation')}</strong>
              <p className="small-copy">
                <code>{preview.source_project_id}</code> → <code>{preview.target_path}</code>
              </p>
              <p className="small-copy">
                {L('本次操作仅登记授权目录并准备内部只读简报，不修改任何项目内文件。', 'Updates internal authorization and read-only brief only; no project files are modified.')}
              </p>
              <div className="actions">
                <button id="confirm-relocate" type="button" className="primary" disabled={busy} onClick={() => void handleConfirm()}>
                  {L('确认重定位', 'Confirm relocation')}
                </button>
                <button type="button" disabled={busy} onClick={() => setPreview(null)}>
                  {L('取消', 'Cancel')}
                </button>
              </div>
            </>
          )}
        </div>
      )}

      {data && data.relocated_count > 0 && onGoToSyncScreen && (
        <div className="actions" style={{ marginTop: '12px' }}>
          <button id="go-to-sync-after-relocate" type="button" className="primary" onClick={onGoToSyncScreen}>
            {L('前往“项目与工具同步”执行同步', 'Open Projects & tool sync')}
          </button>
        </div>
      )}
    </article>
  );
}
