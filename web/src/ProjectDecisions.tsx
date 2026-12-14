import { useState } from 'react';
import { confirmAndPublish, decisions, publicationMessage, publishDecisions, type Portable } from './api/decisions';
import { downloadFile } from './api/snapshot';

interface Props { token: string; pid: string; zh: boolean; refresh: (notice: string) => void }
interface Choice { task: string | null; key: string }
interface Review { confirmation: string; before: unknown; after: unknown; added: number; events: unknown }

export default function ProjectDecisions({ token, pid, zh, refresh }: Props) {
  const t = (cn: string, en: string) => zh ? cn : en;
  const [restoreJob, setRestoreJob] = useState('');
  const [key, setKey] = useState('');
  const [task, setTask] = useState('');
  const [override, setOverride] = useState(false);
  const [state, setState] = useState('active');
  const [body, setBody] = useState('');
  const [preview, setPreview] = useState<{ op: 'correct' | 'import'; input: unknown; review: Review }>();
  const [document, setDocument] = useState<Portable>();
  const [choices, setChoices] = useState<Choice[]>([]);
  const [selection, setSelection] = useState<Choice[] | undefined>();
  const exportRequest = selection ? { keys: selection } : {};

  async function download(format: 'md' | 'json') {
    const fresh = await decisions<Portable>(token, pid, 'export', exportRequest);
    if (fresh.package.sha256 !== document?.package.sha256) {
      throw new Error(t('决定已变化，请重新预览。', 'Decisions changed. Preview again.'));
    }
    if (format === 'md') downloadFile(fresh.markdown, 'decisions.md', 'text/markdown');
    else downloadFile(JSON.stringify(fresh.package), 'decisions.json', 'application/json');
    setDocument(fresh);
  }
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setPreview(undefined);
    setDocument(undefined);
    setMessage('');
    try { await action(); }
    catch (e) { setMessage(e instanceof Error ? e.message : t('操作失败', 'Operation failed')); }
    finally { setBusy(false); }
  }

  async function review(op: 'correct' | 'import', input: unknown) {
    const result = await decisions<Review>(token, pid, op, input);
    setPreview({ op, input, review: result });
  }

  return <details>
    <summary>{t('项目决定、纠正与迁移', 'Project decisions and transfers')} · {pid}</summary>
    <fieldset disabled={busy}>
      <button type="button" onClick={() => void run(async () => {
        setMessage(JSON.stringify(await decisions(token, pid, 'list', {}), null, 2));
      })}>{t('查看决定与历史', 'View decisions and history')}</button>
      <button type="button" onClick={() => void run(async () => {
        refresh(publicationMessage(await publishDecisions(token, pid), zh));
      })}>{t('重新发布工作区', 'Republish workspace')}</button>
      <label>{t('决定键', 'Decision key')}<input value={key} onChange={e => { setKey(e.target.value); setPreview(undefined); }} /></label>
      <label>{t('任务编号（留空表示项目）', 'Task ID (blank for project)')}
        <input value={task} onChange={e => { setTask(e.target.value); setOverride(false); setPreview(undefined); }} /></label>
      {task && state === 'active' && <label><input type="checkbox" checked={override}
        onChange={e => { setOverride(e.target.checked); setPreview(undefined); }} />
        {t('仅此任务允许覆盖当前项目同键决定', 'Override the current project decision for this task only')}</label>}
      <select aria-label={t('状态', 'Status')} value={state} onChange={e => { setState(e.target.value); setPreview(undefined); }}>
        <option value="active">{t('现行', 'Active')}</option>
        <option value="unresolved">{t('待确认', 'Pending')}</option>
        <option value="withdrawn">{t('撤回', 'Withdraw')}</option>
      </select>
      {state !== 'withdrawn' && <textarea aria-label={t('决定正文', 'Decision text')} value={body}
        onChange={e => { setBody(e.target.value); setPreview(undefined); }} />}
      <button type="button" disabled={!key.trim() || (state !== 'withdrawn' && !body.trim())}
        onClick={() => void run(() => review('correct', { key, state, task: task || null,
          override: !!task && state === 'active' && override, body: state === 'withdrawn' ? '' : body }))}>
        {t('预览纠正', 'Preview change')}</button>
      <p>{t('导出包含所选范围的历史正文。来源仅保留摘要，下载前请核对敏感信息。', 'Export includes historical text. Check for private content. Sources are referenced by digest.')}</p>
      <label><input type="checkbox" checked={!!selection} onChange={e => {
        const selected = e.target.checked;
        setSelection(selected ? [] : undefined);
        setChoices([]);
        setDocument(undefined);
        if (selected) void run(async () => {
          const result = await decisions<{decisions: Choice[]}>(token, pid, 'list', {});
          setChoices(result.decisions.map(({key, task}) => ({key, task})));
        });
      }} />{t('只导出指定决定（同名项目依赖须同时选中）', 'Select decisions including any same-key project dependency')}</label>
      {selection && choices.map(choice => <label key={JSON.stringify(choice)}>
        <input type="checkbox" checked={selection.includes(choice)} onChange={e => {
          setDocument(undefined);
          setSelection(e.target.checked ? [...selection, choice] : selection.filter(c => c !== choice));
        }} />{choice.task ?? t('项目', 'Project')} · {choice.key}</label>)}
      <button type="button" disabled={selection?.length === 0} onClick={() => void run(async () =>
        setDocument(await decisions<Portable>(token, pid, 'export', exportRequest)))}>
        {t('预览明文导出', 'Preview plaintext export')}</button>
      {document && <>
        <pre>{document.markdown}</pre>
        <p>{t('包含历史正文，请私密保存。', 'Includes historical text. Store privately.')}</p>
        <button type="button" onClick={() => void run(() => download('md'))}>Markdown</button>
        <button type="button" onClick={() => void run(() => download('json'))}>JSON</button>
      </>}
      <label>{t('导入项目 JSON', 'Import project JSON')}<input type="file" accept=".json" onChange={e => {
        const file = e.target.files?.[0];
        e.target.value = '';
        if (file) void run(async () => {
          if (file.size > 4194304) throw new Error(t('文件超过 4 MiB', 'File exceeds 4 MiB'));
          await review('import', { raw: await file.text() });
        });
      }} /></label>
      <label>{t('本地恢复任务编号', 'Local restore job ID')}
        <input value={restoreJob} onChange={e => { setRestoreJob(e.target.value); setPreview(undefined); }} />
      </label>
      <button type="button" disabled={!/^rst_[0-9a-f]{16}$/.test(restoreJob)}
        onClick={() => void run(() => review('import', { restore_job_id: restoreJob }))}>
        {t('复核已恢复项目的决定', 'Review recovered project decisions')}</button>
      {preview && <>
        <p>{t('核实所有前驱、历史及撤回。较新的决定可能尚未同步。', 'Review predecessors and withdrawals. Later changes may be missing.')}</p>
        <pre>{JSON.stringify({ ...preview.review, confirmation: undefined }, null, 2)}</pre>
        <button type="button" onClick={() => void run(async () => {
          const published = await confirmAndPublish(token, pid, preview.op, preview.input, preview.review.confirmation);
          setChoices([]);
          setSelection(undefined);
          refresh(t('已保存。', 'Saved. ') + publicationMessage(published, zh));
        })}>{t('确认写入当前项目', 'Confirm for this project')}</button>
        <button type="button" onClick={() => setPreview(undefined)}>{t('取消', 'Cancel')}</button>
      </>}
    </fieldset>
    {message && <pre role="status">{message}</pre>}
  </details>;
}
