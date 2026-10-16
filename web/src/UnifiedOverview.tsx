import { stageLabel } from './i18n';
import type { PublishedItem, UnifiedSnapshot } from './api/unified';

interface Props {
  language?: 'zh' | 'en'; snapshot?: UnifiedSnapshot | null; loading: boolean;
  error?: string; onPage?: (offset: number) => void;
}
const toolName = (tool: string) => ({ codex: 'Codex', opencode: 'OpenCode', 'claude-code': 'Claude Code',
  'gemini-cli': 'Gemini CLI', 'github-copilot': 'GitHub Copilot', vscode: 'VS Code', cursor: 'Cursor',
  kiro: 'Kiro', minimax: 'MiniMax', shell: 'Shell', antigravity: 'Antigravity', 'trae-solo': 'Trae Solo' }[tool] ?? tool);

export default function UnifiedOverview({ language = 'zh', snapshot, loading, error = '', onPage }: Props) {
  const t = (zh: string, en: string) => language === 'en' ? en : zh;
  const ready = Boolean(snapshot?.available && !error);
  const workflow = ready ? snapshot?.workflow : undefined, memory = ready ? snapshot?.memory : undefined;
  const stepCount = workflow?.steps.length ?? 0;
  const processCount = workflow?.workflows?.length ?? 0;
  const recordCount = workflow?.records?.length ?? 0;
  const showingProcesses = !stepCount && processCount > 0;
  const showingRecords = !stepCount && !processCount && recordCount > 0;
  const workflowCount = showingProcesses ? processCount : showingRecords ? recordCount : stepCount;
  const status = loading ? t('正在读取', 'Loading') : error ? t('读取失败', 'Read failed') : ready ? t('真实发布', 'Published data') : t('尚无发布', 'No publication');
  const updated = snapshot?.generated_at ? new Date(snapshot.generated_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN') : '—';
  const scopeName = (item: { scope?: string | string[] }) => item.scope === 'global' ? t('全局', 'Global') : typeof item.scope === 'string' && item.scope.trim() ? item.scope : Array.isArray(item.scope) && item.scope.length > 0 ? item.scope.join(' · ') : t('待归属', 'Unassigned');
  const sourceLine = (item: PublishedItem) => {
    const provenance = item.provenance ?? [];
    const tools = [...new Set([item.tool, ...provenance.map(source => source.tool)].filter(Boolean))].map(toolName);
    const sources = [...new Set([`${item.source}${item.line ? `:${item.line}` : ''}`, ...provenance.map(source => source.source_label)].filter(Boolean))];
    const evidence = [...new Set([item.id, ...provenance.flatMap(source => [source.event_id, source.candidate_id])].filter(Boolean))];
    return [tools.join(' · '), sources.join(' · '), evidence.join(' · ')].filter(Boolean).join(' · ');
  };
  const itemList = (items: PublishedItem[]) => <ul className="unified-content-list">{items.map(item => <li key={item.id}><p>{item.text}</p><small>{scopeName(item)} · {sourceLine(item)}</small></li>)}</ul>;
  const note = error ? error : loading ? t('正在读取本地统一发布', 'Reading the local publication') : ready ? `${t('发布于', 'Published')} ${updated}` : t('未找到当前统一发布，请核查本地数据目录。', 'No current publication found. Check the local data directory.');
  return (
    <div className="unified-overview" aria-label={t('用户的统一工作流与记忆体', 'Your unified workflow and memory')}>
      <div className="toolbar"><span>{t('已融合来源：', 'Published sources: ')}{ready && snapshot ? snapshot.coverage.published_sources.map(toolName).join(' · ') || t('尚无', 'None') : t('尚无', 'None')}</span><span className="badge">{ready ? snapshot?.release_id : status}</span></div>
      <div className="two">
        <article className="card" data-unified-object="workflow" aria-labelledby="unified-workflow-title">
          <div><h2 id="unified-workflow-title">{t('我的工作流', 'My workflow')}</h2></div>
          <p className="sub">{t('同一发布中的综合流程与工作规则，来源保留在整体内部', 'One shared way of working across tools')}</p>
          <div className="graphic" role="img" aria-label={ready ? showingProcesses ? `${processCount} ${t('个已发布流程', 'published processes')}` : showingRecords ? `${recordCount} ${t('条观察记录', 'observed records')}` : `${stepCount} ${t('个工作流步骤', 'workflow steps')}${stepCount ? `: ${workflow?.steps.join(' → ')}` : ''}` : t('等待工作流发布数据', 'Awaiting published workflow data')}>
            <div className="ring">{workflow?.steps.map((step, index) => {
              const angle = -Math.PI / 2 + 2 * Math.PI * index / workflow.steps.length;
              return <span className={stepCount === 4 ? `node n${index + 1}` : 'node'} key={`${index}-${step}`} style={stepCount === 4 ? undefined : { left: `${50 + 50 * Math.cos(angle)}%`, top: `${50 + 50 * Math.sin(angle)}%`, transform: 'translate(-50%, -50%)' }}>{String(index + 1)}</span>;
            })}<div className="center"><strong>{ready ? workflowCount : '—'}</strong><small>{showingProcesses ? t('已发布流程', 'PUBLISHED PROCESSES') : showingRecords ? t('观察记录', 'OBSERVED RECORDS') : t('流程步骤', 'WORKFLOW STEPS')}</small></div></div>
          </div>
          {workflow && workflow.steps.length > 0 && <div className="steps">{workflow.steps.join(" → ")}</div>}
          {ready && !workflow?.steps.length && (workflow?.ambiguous_loop || !processCount) && <p className="unified-data-note">{workflow?.ambiguous_loop ? t('流程规则存在分歧，保留原文供核查。', 'Flow rules disagree. Review the source text.') : recordCount ? t('已自动整理工作记录；步骤顺序以明确来源为准。', 'Work records are organized automatically; step order follows explicit sources.') : t('没有可确认的步骤链，保留原文规则。', 'No explicit step chain found; original rules are retained.')}</p>}
          <details className="unified-details"><summary className="expand-toggle">{t('查看这份工作流', 'Explore this workflow ↓')}</summary><div className="detail"><p role="status">{status} · {note}</p>
            {ready && snapshot && <p className="scope-source-note">{t('已采集来源：', 'Captured sources: ')}{snapshot.coverage.captured_sources.map(toolName).join(' · ') || t('尚无', 'None')}{snapshot.coverage.unmerged_sources.length > 0 && <><br />{t('待融合：', 'Not yet merged: ')}{snapshot.coverage.unmerged_sources.map(toolName).join(' · ')}</>}</p>}
            <p className="unified-provenance">{t('当前版本：', 'Current version: ')}{ready ? snapshot?.release_id : '—'}</p>
            <p>{t('已发布的综合流程与工作规则，保留来源及适用范围。', 'Published processes and working rules, with their provenance and scope.')}</p>
            {workflow?.loop_source && <p className="unified-provenance">{t('步骤来源：', 'Step source: ')}{sourceLine(workflow.loop_source)}</p>}
            {!!workflow?.workflows?.length && <div><h4>{t('这份工作流中的综合流程', 'Processes within this workflow')}</h4><ul className="unified-content-list">{workflow.workflows.map(process => <li key={process.id}>
              <strong>{process.title || process.id}</strong>
              {process.summary && <p>{process.summary}</p>}
              {process.trigger && <p>{t('适用条件：', 'Trigger: ')}{process.trigger}</p>}
              <small>{scopeName(process)}{process.status ? ` · ${stageLabel(process.status, language)}` : ''}</small>
              {!!process.steps?.length && <ol>{process.steps.map((step, index) => <li key={`${process.id}-${index}`}>{step}</li>)}</ol>}
              {!!process.exceptions?.length && <p>{t('例外：', 'Exceptions: ')}{process.exceptions.join(' · ')}</p>}
              {!!process.verification?.length && <p>{t('验收要求：', 'Verification requirements: ')}{process.verification.join(' · ')}</p>}
              {!!process.sources?.length && <small>{t('来源：', 'Sources: ')}{process.sources.map(sourceLine).join(' · ')}</small>}
            </li>)}</ul></div>}
            {!!workflow?.records?.length && <div><h4>{t('自动整理的工作记录', 'Automatically organized records')} ({workflow.records.length})</h4>
              <p>{t('按来源整理的观察记录；不代表已验证执行，也不作为新工作规则。', 'Observed source records; they do not establish verified execution or new working rules.')}</p>
              <ul className="unified-content-list">{workflow.records.map(record => <li key={record.id}>
                <strong>{record.task || record.task_id || record.id}</strong>
                <p><small>{t('已观察', 'Observed')} · {t('项目：', 'Project: ')}{record.project_id} · {t('工具：', 'Tool: ')}{toolName(record.tool)}</small></p>
                {(record.task_id || record.session_ids.length > 0) && <p><small>{record.task_id && <>{t('任务 ID：', 'Task ID: ')}{record.task_id} · </>}{t('会话 ID：', 'Session IDs: ')}{record.session_ids.join(' · ') || '—'}</small></p>}
                {!!record.steps.length && <><p>{t('来源明确给出的步骤：', 'Explicit source steps: ')}</p><ol>{record.steps.map((step, index) => <li key={index}>{step}</li>)}</ol></>}
                {record.step_variants.length > 1 && <><p>{t('来源顺序不同，保留各自记录。', 'Source orders differ; each record is retained.')}</p>{record.step_variants.map((variant, index) => <div key={index}>
                  <ol>{variant.steps.map((step, stepIndex) => <li key={stepIndex}>{step}</li>)}</ol><small>{t('来源事件 ID：', 'Source event IDs: ')}{variant.evidence_ids.join(' · ')}</small>
                </div>)}</>}
                {([
                  ['decisions', t('决策', 'Decisions')], ['changes', t('变更', 'Changes')],
                  ['verification', t('验证记录', 'Verification records')], ['risks', t('风险', 'Risks')],
                  ['open_questions', t('待解问题', 'Open questions')],
                ] as const).map(([field, label]) => record[field].length > 0 && <div key={field}><p>{label}</p><ul>{record[field].map((text, index) => <li key={index}>{text}</li>)}</ul></div>)}
                <small>{t('来源事件 ID：', 'Source event IDs: ')}{record.evidence_ids.join(' · ')}</small>
              </li>)}</ul>
            </div>}
            {workflow && <><h4>{t('工作规则', 'Working rules')} ({workflow.rule_count})</h4>{itemList(workflow.rules)}</>}
            {ready && !workflow?.rules.length && !workflow?.workflows?.length && !workflow?.records?.length && !workflow?.steps.length && <p>{t('当前发布尚无有效工作流内容。', 'The current publication has no active workflow content.')}</p>}
          </div></details>
        </article>
        <article className="card" data-unified-object="memory" aria-labelledby="unified-memory-title">
          <div><h2 id="unified-memory-title">{t('我的记忆体', 'My memory')}</h2></div>
          <p className="sub">{t('一份统一记忆，保留全局与项目适用范围', 'One memory, with global and project scope')}</p>
          <div className="graphic" role="img" aria-label={ready ? typeof memory?.total_count === 'number' ? `${memory.total_count} ${t('条有效记忆', 'active memory entries')}` : t('记忆条目数量尚未确认', 'Memory entry count unavailable') : t('等待记忆发布数据', 'Awaiting published memory data')}>
            <div className="ring memory">
              <div className="center"><strong>{ready ? memory?.total_count?.toLocaleString() ?? '—' : '—'}</strong><small>{t('有效记忆内容', 'ACTIVE ENTRIES')}</small></div>
            </div>
          </div>
          {ready && memory && <div className="steps scope-counts"><span>{memory.scope_counts.global} {t('全局', 'global')} · </span><span>{memory.scope_counts.project} {t('项目', 'project')} · </span>{memory.scope_counts.unknown > 0 && <span>{t('待归属', 'Unassigned')} {memory.scope_counts.unknown} · </span>}<span>{memory.conflict_count} {t('冲突记录', 'conflict excluded')}</span></div>}
          <details className="unified-details"><summary className="expand-toggle">{t('查看这份记忆体', 'Explore this memory ↓')}</summary><div className="detail"><p role="status">{status} · {note}</p>
            {ready && snapshot && <p className="scope-source-note">{t('已采集来源：', 'Captured sources: ')}{snapshot.coverage.captured_sources.map(toolName).join(' · ') || t('尚无', 'None')}{snapshot.coverage.unmerged_sources.length > 0 && <><br />{t('待融合：', 'Not yet merged: ')}{snapshot.coverage.unmerged_sources.map(toolName).join(' · ')}</>}</p>}
            <p className="unified-provenance">{t('当前版本：', 'Current version: ')}{ready ? snapshot?.release_id : '—'}</p>
            <p>{t('已发布记忆内容，保留来源与适用范围。', 'Published memory content, preserving provenance and scope.')}</p>
            {memory && itemList(memory.items)}
            {ready && memory?.total_count === 0 && <p>{t('当前发布尚无有效记忆内容。', 'The current publication has no active memory entries.')}</p>}
            {ready && memory && <div className="unified-pagination"><button className="button-secondary" type="button" disabled={loading || !onPage || memory.offset === 0} onClick={() => onPage?.(Math.max(0, memory.offset - memory.page_size))}>{t('上一组', 'Previous')}</button><span>{memory.items.length ? `${memory.offset + 1}–${memory.offset + memory.items.length}` : '0'} / {memory.total_count ?? '—'}</span><button className="button-secondary" type="button" disabled={loading || !onPage || memory.total_count === null || memory.offset + memory.items.length >= memory.total_count} onClick={() => onPage?.(memory.offset + memory.page_size)}>{t('下一组', 'Next')}</button></div>}
          </div></details>
        </article>
      </div>
    </div>
  );
}
