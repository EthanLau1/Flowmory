import { useEffect, useRef, useState } from 'react';
import {
  applyRollback,
  fetchFilteredArchive,
  fetchFilteredChangeLedger,
  fetchReleaseDiff,
  fetchReleases,
  previewRollback,
  unlockVersionLock,
  type ArchiveItem,
  type ChangeLedgerEntry,
  type DiffBucket,
  type ReleaseDiffResponse,
  type ReleasesListResponse,
  type RollbackPreviewResponse,
} from './api/releases';
import { displayMessage, errorMessage, type Language, type UiMessage } from './i18n';

interface Props {
  language: Language;
  token?: string;
  projectId?: string;
  activeReleaseId?: string | null;
  onRollbackApplied?: () => void;
}

export default function ReleaseVersionPanel({ language, token, projectId, activeReleaseId, onRollbackApplied }: Props) {
  const L = (zh: string, en: string) => (language === 'zh' ? zh : en);
  const [data, setData] = useState<ReleasesListResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<UiMessage>('');
  const [statusMsg, setStatusMsg] = useState<UiMessage>('');

  const [fromId, setFromId] = useState('');
  const [toId, setToId] = useState('');
  const [diff, setDiff] = useState<ReleaseDiffResponse | null>(null);
  const [diffBusy, setDiffBusy] = useState(false);

  const [rollbackPreview, setRollbackPreview] = useState<RollbackPreviewResponse | null>(null);
  const [rollbackBusy, setRollbackBusy] = useState(false);

  const [archiveItems, setArchiveItems] = useState<ArchiveItem[] | null>(null);
  const [ledgerEntries, setLedgerEntries] = useState<ChangeLedgerEntry[] | null>(null);

  const contextVersion = useRef(0);
  const loadRequest = useRef(0);
  const diffRequest = useRef(0);
  const archiveRequest = useRef(0);
  const ledgerRequest = useRef(0);
  const archiveOpen = useRef(false);
  const ledgerOpen = useRef(false);

  async function refresh() {
    if (!token) return;
    const ctx = contextVersion.current;
    const reqId = ++loadRequest.current;
    setLoading(true);
    setError('');
    try {
      const res = await fetchReleases(token, projectId);
      if (ctx !== contextVersion.current || reqId !== loadRequest.current) return;
      setData(res);
      ++diffRequest.current;
      setDiff(null);
      setDiffBusy(false);
      const comparable = res.releases.filter(r => r.comparable && !r.cold_archived);
      if (comparable.length >= 2) {
        setToId(prev => comparable.some(r => r.release_id === prev) ? prev : comparable[0].release_id);
        setFromId(prev => comparable.some(r => r.release_id === prev) ? prev : comparable[1].release_id);
      } else if (comparable.length === 1) {
        setToId(comparable[0].release_id);
        setFromId(comparable[0].release_id);
      }
    } catch (err) {
      if (ctx === contextVersion.current && reqId === loadRequest.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current && reqId === loadRequest.current) setLoading(false);
    }
  }

  useEffect(() => {
    ++contextVersion.current;
    ++loadRequest.current;
    ++diffRequest.current;
    ++archiveRequest.current;
    ++ledgerRequest.current;
    setData(null);
    setDiff(null);
    setDiffBusy(false);
    setRollbackPreview(null);
    setRollbackBusy(false);
    setArchiveItems(null);
    setLedgerEntries(null);
    setError('');
    if (token) void refresh();
    else setLoading(false);
    if (archiveOpen.current) void loadArchive();
    if (ledgerOpen.current) void loadLedger();
    return () => { ++contextVersion.current; };
  }, [token, projectId, activeReleaseId]);

  async function runDiff() {
    if (!token || !fromId || !toId) return;
    const ctx = contextVersion.current;
    const reqId = ++diffRequest.current;
    setDiffBusy(true);
    setError('');
    try {
      const res = await fetchReleaseDiff(token, fromId, toId, projectId);
      if (ctx !== contextVersion.current || reqId !== diffRequest.current) return;
      setDiff(res);
    } catch (err) {
      if (ctx === contextVersion.current && reqId === diffRequest.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current && reqId === diffRequest.current) setDiffBusy(false);
    }
  }

  async function handlePreviewRollback(targetId: string) {
    if (!token) return;
    const ctx = contextVersion.current;
    setRollbackBusy(true);
    setError('');
    setStatusMsg('');
    setRollbackPreview(null);
    try {
      const res = await previewRollback(token, targetId);
      if (ctx !== contextVersion.current) return;
      setRollbackPreview(res);
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setRollbackBusy(false);
    }
  }

  async function handleConfirmRollback() {
    if (!token || !rollbackPreview || rollbackPreview.status !== 'ready') return;
    const ctx = contextVersion.current;
    setRollbackBusy(true);
    setError('');
    try {
      const res = await applyRollback(
        token,
        rollbackPreview.target_release_id,
        rollbackPreview.current_release_id,
        true,
        rollbackPreview.target_sha256,
      );
      if (ctx !== contextVersion.current) return;
      setRollbackPreview(null);
      setStatusMsg({
        zh: `已整版回退至 ${res.release_id}（工作流、记忆体与技能视图已同步切换），并已开启防自动覆盖锁。`,
        en: `Rolled back whole release to ${res.release_id} (workflow, memory, and skills views updated) with version lock enabled.`,
      });
      await refresh();
      if (ctx === contextVersion.current) onRollbackApplied?.();
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setRollbackBusy(false);
    }
  }

  async function handleUnlock() {
    if (!token) return;
    const ctx = contextVersion.current;
    setRollbackBusy(true);
    setError('');
    try {
      await unlockVersionLock(token);
      if (ctx !== contextVersion.current) return;
      setStatusMsg({
        zh: '已解除版本锁，后续自动整理将恢复正常更新。',
        en: 'Version lock cleared. Automatic consolidation can resume.',
      });
      await refresh();
    } catch (err) {
      if (ctx === contextVersion.current) setError(errorMessage(err));
    } finally {
      if (ctx === contextVersion.current) setRollbackBusy(false);
    }
  }

  async function loadArchive() {
    if (!token) return;
    const ctx = contextVersion.current;
    const reqId = ++archiveRequest.current;
    try {
      const res = await fetchFilteredArchive(token, projectId);
      if (ctx !== contextVersion.current || reqId !== archiveRequest.current) return;
      setArchiveItems(res.items);
    } catch (err) {
      if (ctx === contextVersion.current && reqId === archiveRequest.current) setError(errorMessage(err));
    }
  }

  async function loadLedger() {
    if (!token) return;
    const ctx = contextVersion.current;
    const reqId = ++ledgerRequest.current;
    try {
      const res = await fetchFilteredChangeLedger(token, projectId);
      if (ctx !== contextVersion.current || reqId !== ledgerRequest.current) return;
      setLedgerEntries(res.entries);
    } catch (err) {
      if (ctx === contextVersion.current && reqId === ledgerRequest.current) setError(errorMessage(err));
    }
  }

  function renderBucket(title: string, bucket: DiffBucket) {
    const total = bucket.added.length + bucket.removed.length + bucket.modified.length;
    return (
      <div className="detail">
        <strong>{title} ({total})</strong>
        {total === 0 ? <p className="small-copy">{L('无条目变动', 'No entry changes')}</p> : (
          <ul>
            {bucket.added.map(item => <li key={`a-${item.claim_id}`}>+ {item.statement}</li>)}
            {bucket.modified.map(item => <li key={`m-${item.claim_id}`}>~ {item.before} → {item.after}</li>)}
            {bucket.removed.map(item => <li key={`r-${item.claim_id}`}>- {item.statement}</li>)}
          </ul>
        )}
      </div>
    );
  }

  if (!token) {
    return (
      <article className="card" id="release-version-panel" data-release-panel="true">
        <h2>{L('版本历史与整版回退', 'Release history & whole-release rollback')}</h2>
        <p className="small-copy">{L('请先在顶栏解锁本机访问，即可查看历史发布版本、条目变动与整版回退。', 'Unlock local access in the top bar to inspect release history, entry changes, and whole-release rollback.')}</p>
      </article>
    );
  }

  const comparableReleases = (data?.releases ?? []).filter(r => r.comparable && !r.cold_archived);

  return (
    <article className="card" id="release-version-panel" data-release-panel="true">
      <div className="toolbar">
        <h2>{L('版本历史与整版回退', 'Release history & whole-release rollback')}</h2>
        <button type="button" disabled={loading || rollbackBusy} onClick={() => void refresh()}>
          {loading ? L('读取中…', 'Loading…') : L('刷新版本', 'Refresh releases')}
        </button>
      </div>
      <p className="small-copy">
        {L('工作流与记忆体分栏展示条目数量与变动；回退为整版操作，会同时切换两份文档与技能视图。', 'Workflow and memory counts and diffs are shown separately; rollback switches the whole release (workflow, memory, and skills views together).')}
      </p>

      {data?.version_lock.locked && (
        <div className="notice" id="version-lock-banner" role="status">
          <strong>
            {data.version_lock.source_changed
              ? L('版本锁生效中 · 源头有新变化，可解锁恢复自动更新', 'Version lock active · Sources changed; unlock to resume updates')
              : L('版本锁生效中 · 已防止自动整理覆盖当前回退版本', 'Version lock active · Holding rolled-back release')}
          </strong>
          <p className="small-copy">
            {L('锁定版本：', 'Locked release: ')}<code>{data.version_lock.locked_release_id || '—'}</code>
          </p>
          <button id="unlock-version-lock" type="button" disabled={rollbackBusy} onClick={() => void handleUnlock()}>
            {L('解除版本锁', 'Unlock version')}
          </button>
        </div>
      )}

      {error && <p className="error-message" role="alert">{displayMessage(error, language)}</p>}
      {statusMsg && <p className="notice success" role="status">{displayMessage(statusMsg, language)}</p>}

      <div id="release-list">
        {!data?.releases.length ? (
          <p className="small-copy">{L('暂无已保留的历史发布版本。', 'No retained releases yet.')}</p>
        ) : (
          data.releases.map(rel => (
            <div className="row" key={rel.release_id}>
              <div className="tool-copy">
                <strong><code>{rel.release_id}</code> {rel.active ? `· ${L('当前版本', 'Active')}` : ''}</strong>
                {rel.cold_archived ? (
                  <small>{L('冷归档 · 不可比较／不可回退', 'Cold archived · Not comparable / Not rollbackable')}</small>
                ) : (
                  <small>
                    {L('工作流', 'Workflow')}: {rel.workflow_count ?? 0} · {L('记忆体', 'Memory')}: {rel.memory_count ?? 0}
                    {rel.generated_at ? ` · ${rel.generated_at}` : ''}
                  </small>
                )}
              </div>
              {rel.cold_archived ? (
                <span className="badge">{L('不可比较／不可回退', 'Not comparable / Not rollbackable')}</span>
              ) : rel.active ? (
                <span className="badge">{L('当前生效', 'Active')}</span>
              ) : rel.rollback_eligible ? (
                <button
                  type="button"
                  data-rollback-target={rel.release_id}
                  disabled={rollbackBusy}
                  onClick={() => void handlePreviewRollback(rel.release_id)}
                >
                  {L('回退此发布版本', 'Roll back this release')}
                </button>
              ) : (
                <span className="badge">{L('不可回退', 'Not rollbackable')}</span>
              )}
            </div>
          ))
        )}
      </div>

      {rollbackPreview && (
        <div className="demo-evidence" id="rollback-confirm-box" role="region" aria-label={L('整版回退确认', 'Whole-release rollback confirmation')}>
          <strong>{L('确认整版回退', 'Confirm whole-release rollback')}</strong>
          {rollbackPreview.status !== 'ready' ? (
            <p className="error-message">{L('当前版本无法回退：', 'Rollback blocked: ')}{rollbackPreview.reason}</p>
          ) : (
            <>
              <p className="small-copy">
                {L('当前版本：', 'Current: ')}<code>{rollbackPreview.current_release_id || '—'}</code> → {L('目标版本：', 'Target: ')}<code>{rollbackPreview.target_release_id}</code>
              </p>
              <p className="small-copy">
                {L('受影响文档：工作流主文档、记忆体主文档、技能视图', 'Affected views: Workflow, Memory, and Skills view')}
              </p>
              {rollbackPreview.projects_needing_resync && rollbackPreview.projects_needing_resync.length > 0 && (
                <p className="notice">
                  {L('以下已同步项目在回退后将标记为“待更新”：', 'Synced projects that will need resync after rollback: ')}
                  {rollbackPreview.projects_needing_resync.map(p => p.project_name || p.project_id).join(', ')}
                </p>
              )}
              {rollbackPreview.entry_changes && (
                <div>
                  {renderBucket(L('工作流条目变动', 'Workflow entry changes'), rollbackPreview.entry_changes.workflow)}
                  {renderBucket(L('记忆体条目变动', 'Memory entry changes'), rollbackPreview.entry_changes.memory)}
                </div>
              )}
              <div className="actions">
                <button id="confirm-rollback" type="button" className="primary" disabled={rollbackBusy} onClick={() => void handleConfirmRollback()}>
                  {L('确认回退此发布版本', 'Confirm whole-release rollback')}
                </button>
                <button type="button" disabled={rollbackBusy} onClick={() => setRollbackPreview(null)}>
                  {L('取消', 'Cancel')}
                </button>
              </div>
            </>
          )}
        </div>
      )}

      {comparableReleases.length >= 2 && (
        <details className="advanced">
          <summary>{L('条目变动对比', 'Compare entry changes')}</summary>
          <div className="actions">
            <select aria-label={L('旧版本', 'From release')} value={fromId} disabled={diffBusy} onChange={e => { setFromId(e.target.value); setDiff(null); }}>
              {comparableReleases.map(r => <option key={r.release_id} value={r.release_id}>{r.release_id}</option>)}
            </select>
            <select aria-label={L('新版本', 'To release')} value={toId} disabled={diffBusy} onChange={e => { setToId(e.target.value); setDiff(null); }}>
              {comparableReleases.map(r => <option key={r.release_id} value={r.release_id}>{r.release_id}</option>)}
            </select>
            <button id="compare-releases" type="button" disabled={diffBusy || !fromId || !toId} onClick={() => void runDiff()}>
              {diffBusy ? L('对比中…', 'Comparing…') : L('查看条目变动', 'View entry changes')}
            </button>
          </div>
          {diff && (
            <div id="release-diff-result">
              {renderBucket(L('工作流 · 条目变动', 'Workflow · Entry changes'), diff.workflow)}
              {renderBucket(L('记忆体 · 条目变动', 'Memory · Entry changes'), diff.memory)}
            </div>
          )}
        </details>
      )}

      <details className="advanced" onToggle={e => {
        archiveOpen.current = e.currentTarget.open;
        if (archiveOpen.current && archiveItems === null) void loadArchive();
      }}>
        <summary>{L('自动归档历史', 'Historical archive')}</summary>
        {archiveItems === null ? <p className="small-copy">{L('展开后加载按当前权限过滤的归档记录…', 'Loading filtered archive records…')}</p>
          : archiveItems.length === 0 ? <p className="small-copy">{L('暂无已归档记录。', 'No archived records.')}</p>
          : <ul>{archiveItems.map(item => <li key={item.claim_id}>[{item.category}] {item.statement} ({item.reason})</li>)}</ul>}
      </details>

      <details className="advanced" onToggle={e => {
        ledgerOpen.current = e.currentTarget.open;
        if (ledgerOpen.current && ledgerEntries === null) void loadLedger();
      }}>
        <summary>{L('静默变更底账', 'Silent change ledger')}</summary>
        {ledgerEntries === null ? <p className="small-copy">{L('展开后加载按当前权限过滤的变更底账…', 'Loading filtered change ledger…')}</p>
          : ledgerEntries.length === 0 ? <p className="small-copy">{L('本轮无变更记录。', 'No change ledger entries.')}</p>
          : <ul>{ledgerEntries.map((entry, idx) => <li key={`${entry.action}-${idx}`}>[{entry.action}] {entry.before || '—'} → {entry.after || L('已归档', 'Archived')}</li>)}</ul>}
      </details>
    </article>
  );
}
