import { useEffect, useRef, useState } from 'react';
import { viewSource, viewCollectedSource, type SourceText } from './api/source';
import { displayMessage, errorMessage, stageLabel, type UiMessage } from './i18n';
import type { CollectedDocument, CollectionCatalog, EvidenceMetadata, PublishedItem, UnifiedSnapshot } from './api/unified';

interface Props {
  language?: 'zh' | 'en'; snapshot?: UnifiedSnapshot | null; loading: boolean;
  error?: string; onPage?: (offset: number) => void; token?: string; runtimeIdentity?: string; active?: boolean; projectPath?: string;
  documentTab?: 'all' | 'workflow' | 'memory';
}
const toolName = (tool: string) => ({ codex: 'Codex', opencode: 'OpenCode', 'claude-code': 'Claude Code',
  'gemini-cli': 'Gemini CLI', 'github-copilot': 'GitHub Copilot', vscode: 'VS Code', cursor: 'Cursor',
  kiro: 'Kiro', minimax: 'MiniMax', shell: 'Shell', antigravity: 'Antigravity', 'trae-solo': 'Trae Solo' }[tool] ?? tool);
const historical = (item: EvidenceMetadata & { authority?: string }) => item.authority === 'restored-history' || item.delivery_role === 'history';

export default function UnifiedOverview({ language = 'zh', snapshot, loading, error = '', onPage, token, runtimeIdentity, active = true, projectPath, documentTab = 'all' }: Props) {
  const t = (zh: string, en: string) => language === 'en' ? en : zh;
  const ready = Boolean(snapshot?.available && !error);
  const collectedReady = Boolean(!loading && !error && snapshot?.collection?.available && snapshot.collection.status === 'ok');
  const restoredCollection = snapshot?.collection?.restored;
  const restoredReady = Boolean(!loading && !error && restoredCollection?.available
    && restoredCollection.status === 'ok' && restoredCollection.authority === 'restored-history');
  const collectedOnly = collectedReady && !ready;
  const sourceEnabled = Boolean(active && ready && !loading && token && runtimeIdentity && snapshot?.release_id);
  const collectionAccess = Boolean(active && !loading && !error && token && runtimeIdentity);
  const collectionEnabled = Boolean(collectionAccess && collectedReady);
  const restoredEnabled = Boolean(collectionAccess && restoredReady);
  const sourceIds = [snapshot?.workflow?.loop_source?.id, ...(snapshot?.workflow?.rules ?? []).map(item => item.id),
    ...(snapshot?.memory?.items ?? []).map(item => item.id),
    ...(snapshot?.workflow?.workflows ?? []).flatMap(process => (process.sources ?? []).map(item => item.id)),
    ...(snapshot?.workflow?.records ?? []).flatMap(record => (record.sources ?? []).map(item => item.id))];
  const collectionDocumentIds = (snapshot?.collection?.documents ?? []).map(item => item.id);
  const restoredDocumentIds = (restoredCollection?.documents ?? []).map(item => item.id);
  const sourceContext = JSON.stringify([sourceEnabled, token, runtimeIdentity, projectPath, documentTab, snapshot?.release_id,
    snapshot?.collection?.release_id, collectionEnabled, restoredCollection?.release_id, restoredEnabled,
    sourceIds, collectionDocumentIds, restoredDocumentIds]);
  const latestContext = useRef(sourceContext);
  latestContext.current = sourceContext;
  const requestGeneration = useRef(0);
  const sourcePanel = useRef<HTMLElement | null>(null);
  const sourceTrigger = useRef<HTMLButtonElement | null>(null);
  const [source, setSource] = useState<{ context: string; claimId: string; releaseId: string; historical?: boolean;
    busy: boolean; data?: SourceText; error?: UiMessage } | null>(null);
  const visibleSource = (sourceEnabled || collectionEnabled || restoredEnabled) && source?.context === sourceContext ? source : null;

  useEffect(() => {
    setSource(null);
    return () => { requestGeneration.current += 1; };
  }, [sourceContext]);
  useEffect(() => { if (visibleSource) sourcePanel.current?.focus(); }, [visibleSource?.claimId, visibleSource?.context]);

  function closeSource() {
    requestGeneration.current += 1;
    setSource(null);
    sourceTrigger.current?.focus();
  }
  async function openSource(item: PublishedItem, trigger: HTMLButtonElement) {
    if (!sourceEnabled || !token || !snapshot?.release_id) return;
    sourceTrigger.current = trigger;
    const generation = ++requestGeneration.current;
    const current = () => generation === requestGeneration.current && latestContext.current === sourceContext;
    const selected = { context: sourceContext, claimId: item.id, releaseId: snapshot.release_id };
    setSource({ ...selected, busy: true });
    try {
      const data = await viewSource(item.id, snapshot.release_id, token);
      if (current()) setSource({ ...selected, busy: false, data });
    } catch (reason) {
      if (current()) setSource({ ...selected, busy: false,
        error: errorMessage(reason) });
    }
  }
  async function openCollected(item: CollectedDocument, catalog: CollectionCatalog, trigger: HTMLButtonElement) {
    if (!collectionAccess || !token || !catalog.available || catalog.status !== 'ok' || !catalog.release_id) return;
    sourceTrigger.current = trigger;
    const generation = ++requestGeneration.current;
    const current = () => generation === requestGeneration.current && latestContext.current === sourceContext;
    const selected = { context: sourceContext, claimId: item.id, releaseId: catalog.release_id,
      historical: catalog.authority === 'restored-history' };
    setSource({ ...selected, busy: true });
    try {
      const data = await viewCollectedSource(item.id, catalog.release_id, token);
      if (current()) setSource({ ...selected, busy: false, data });
    } catch (reason) {
      if (current()) setSource({ ...selected, busy: false, error: errorMessage(reason) });
    }
  }
  const collectedList = (category: 'workflow' | 'memory' | 'skills', collection = snapshot?.collection) => {
    if (!collection?.available || error || loading || collection.status !== 'ok') return null;
    const documents = collection.documents?.filter(item => item.category === category) ?? [];
    return <details className="unified-details" data-collected-category={category}>
      <summary>{collection.authority === 'restored-history'
        ? t({ workflow: '恢复的工作流', memory: '恢复的记忆', skills: '恢复的 Skills' }[category],
          { workflow: 'Restored workflow', memory: 'Restored memory', skills: 'Restored skills' }[category])
        : t('后台汇聚的来源文档', 'Documents collected in the background')} ({collection.counts?.[category] ?? 0})</summary>
      <p>{collection.authority === 'restored-history'
        ? t('保留备份中的文档、范围及来源，供历史查阅。', 'Documents, scope and provenance preserved from the backup for historical reference.')
        : t('完整保留已采集的文档和来源；各工具无需写回。', 'Captured documents and provenance are retained; tools do not write back.')}</p>
      <ul className="unified-content-list">{documents.map(item => <li key={item.id}>
        <strong>{item.name}</strong><p>{item.scope} · {item.project_id || '—'} · {item.task_id || '—'}</p>
        {item.variant_count > 1 && <p>{t('存在不同版本，保留各自来源，不自动解决分歧。', 'Different variants are retained with their sources; disagreements are not resolved automatically.')}</p>}
        {item.provenance.map((origin, index) => <small className="path-text" key={index}>{toolName(origin.tool)} · {origin.path}<br /></small>)}
        <button type="button" className="button-secondary" disabled={!collectionAccess}
          data-collected-item={item.id} data-collected-release={collection.release_id}
          aria-controls="unified-source-preview" aria-expanded={visibleSource?.claimId === item.id && visibleSource.releaseId === collection.release_id}
          onClick={event => void openCollected(item, collection, event.currentTarget)}>{t('查看采集文档', 'View collected document')}</button>
      </li>)}</ul>
      <p>{collection.authority === 'restored-history'
        ? t('每类最多展示 20 条；原文保存在恢复快照中。', 'Showing up to 20 documents per category; source text is retained in the restored snapshot.')
        : t('每类最多展示 20 条；完整内容保存在对应统一视图中。', 'Showing up to 20 documents per category; the unified views preserve complete contents.')}</p>
    </details>;
  };
  const sourceButton = (item: PublishedItem) => <button type="button" className="button-secondary" data-source-claim={item.id}
    disabled={!sourceEnabled} aria-controls="unified-source-preview" aria-expanded={visibleSource?.claimId === item.id && visibleSource.releaseId === snapshot?.release_id}
    onClick={event => void openSource(item, event.currentTarget)}>{t('查看来源', 'View source')}</button>;
  const workflow = ready ? snapshot?.workflow : undefined, memory = ready ? snapshot?.memory : undefined;
  const stepCount = workflow?.steps.length ?? 0;
  const processCount = workflow?.workflows?.length ?? 0;
  const recordCount = workflow?.records?.length ?? 0;
  const showingProcesses = !stepCount && processCount > 0;
  const showingRecords = !stepCount && !processCount && recordCount > 0;
  const workflowCount = collectedOnly ? snapshot?.collection?.counts?.workflow ?? 0 : showingProcesses ? processCount : showingRecords ? recordCount : stepCount;
  const currentVersion = ready ? snapshot?.release_id : collectedReady ? snapshot?.collection?.release_id : null;
  const currentSources = ready ? snapshot?.coverage.published_sources ?? [] : collectedReady ? snapshot?.collection?.tools ?? [] : [];
  const status = loading ? t('正在读取', 'Loading') : error ? t('读取失败', 'Read failed') : ready || collectedReady ? t('当前可用记录', 'Current records') : t('还没有可用记录', 'No records yet');
  const updated = snapshot?.generated_at ? new Date(snapshot.generated_at).toLocaleString(language === 'en' ? 'en-US' : 'zh-CN') : '—';
  const scopeName = (item: { scope?: string | string[] }) => item.scope === 'global' ? t('所有项目', 'All projects') : typeof item.scope === 'string' && item.scope.trim() ? item.scope : Array.isArray(item.scope) && item.scope.length > 0 ? item.scope.join(' · ') : t('待归属', 'Unassigned');
  const sourceLine = (item: PublishedItem) => {
    const provenance = item.provenance ?? [];
    const tools = [...new Set([item.tool, ...provenance.map(source => source.tool)].filter(Boolean))].map(toolName);
    const sources = [...new Set([`${item.source}${item.line ? `:${item.line}` : ''}`, ...provenance.map(source => source.source_label)].filter(Boolean))];
    const evidence = [...new Set([item.id, ...provenance.flatMap(source => [source.event_id, source.candidate_id])].filter(Boolean))];
    return [tools.join(' · '), sources.join(' · '), evidence.join(' · ')].filter(Boolean).join(' · ');
  };
  const evidenceLabel = (item: PublishedItem) => historical(item)
    ? t('历史记录，仅供查阅，不作为当前指令。', 'Historical record for reference; not a current instruction.')
    : item.evidence_kind === 'verified_fact' ? t('已核验事实', 'Verified fact')
      : item.evidence_kind === 'desired' ? t('目标或要求', 'Goal or requirement')
        : item.evidence_kind === 'declared_reference' ? t('声明的参考信息', 'Declared reference')
          : item.evidence_kind === 'observation' ? t('观察记录，未证明执行成功。', 'Observation; successful execution is not established.') : null;
  const itemList = (items: PublishedItem[]) => <ul className="unified-content-list">{items.map(item => <li key={item.id}>
    <p>{item.text}</p>
    {item.authority === 'restored-history' && <p className="badge">{t('恢复的历史记忆', 'Restored historical memory')}</p>}
    {evidenceLabel(item) && <p className="unified-data-note">{evidenceLabel(item)}</p>}
    <small>{scopeName(item)} · {sourceLine(item)}</small>
    {item.authority === 'restored-history' && item.restored_from && <small className="path-text">
      {item.restored_from.restore_job_id} · {item.restored_from.release_id}
    </small>} {sourceButton(item)}
  </li>)}</ul>;
  const pausedMessage: Record<string, string> = {
    decision_release_outdated: t('决定已更新，请重新发布工作区。', 'Decisions changed. Republish the workspace.'),
    decision_history_outdated: t('当前版本缺少撤回记录，请检查决定历史。', 'This version lacks withdrawals. Check decision history.'),
    decision_source_unavailable: t('采集来源未通过验证，请检查来源后重新采集。', 'Check source access and collect again.'),
    publication_pending: t('发布尚未完成，暂不交付内容。', 'Publication is in progress. Delivery is paused.'),
    publication_unproven: t('无法验证发布记录，请检查备份。', 'Publication could not be verified. Check the backup.'),
  };
  const note = error ? error : loading ? t('正在读取本机工作记录', 'Loading local work records') : collectedOnly ? t('已在后台汇聚原文，查看下方来源文档。', 'Source documents collected in the background; inspect them below.') : ready ? `${t('更新于', 'Updated')} ${updated}` : t('还没有可用记录。请展开“整理与审核记录”，检查已有记录并更新。', 'No records are ready yet. Open “Organize & review records” to review existing records and update them.');
  return (
    <div className="unified-overview" aria-label={t('我的工作流与记忆体', 'Your workflow and memory')}>
      <div className="toolbar"><span>{t('当前记录来源：', 'Current record sources: ')}{currentSources.map(toolName).join(' · ') || t('尚无', 'None')}</span><span className="badge">{currentVersion || status}</span></div>
      {!loading && !error && snapshot?.reason && <p role="status">
        {pausedMessage[snapshot.reason] ?? t('交付已暂停，请检查权限与发布状态。', 'Delivery paused. Check access and publication status.')}
      </p>}
      {!loading && !error && (snapshot?.collection?.publication?.status === 'error' || snapshot?.collection?.publication?.status === 'degraded') && <p role="status">
        {snapshot?.collection?.publication?.error_code === 'output_limit'
          ? t('融合输出超过本地处理容量；本轮未发布，已有版本不会被替换。', 'Unified output exceeds local processing capacity; this attempt was not published. Any existing release is retained.')
          : t('本次采集后的融合发布未完成；已采集文档仍可查阅，统一内容可能来自上一版本。', 'Publication after collection is incomplete; collected documents remain available and unified content may be from an earlier release.')}
      </p>}
      {(ready || collectedReady) && !token && <p role="status">{t('请先在顶栏解锁本机访问，再查看来源原文。', 'Unlock local access in the top bar to view source text.')}</p>}
      <div className="two">
        <article className="card" hidden={documentTab === 'memory'} data-unified-object="workflow" aria-labelledby="unified-workflow-title">
          <div><h2 id="unified-workflow-title">{t('我的工作流', 'My workflow')}</h2></div>
          <p className="sub">{t('整理已有的工作步骤、规则和相关记录，供 AI 工具之后参考。', 'Organized work steps, rules, and related records for AI tools to refer to later.')}</p>
          <div className="graphic" role="img" aria-label={collectedOnly ? `${workflowCount} ${t('份已采集文档', 'collected documents')}` : ready ? showingProcesses ? `${processCount} ${t('个已发布流程', 'published processes')}` : showingRecords ? `${recordCount} ${t('条观察记录', 'observed records')}` : `${stepCount} ${t('个工作流步骤', 'workflow steps')}${stepCount ? `: ${workflow?.steps.join(' → ')}` : ''}` : t('等待工作流发布数据', 'Awaiting published workflow data')}>
            <div className="ring">{workflow?.steps.map((step, index) => {
              const angle = -Math.PI / 2 + 2 * Math.PI * index / workflow.steps.length;
              return <span className={stepCount === 4 ? `node n${index + 1}` : 'node'} key={`${index}-${step}`} style={stepCount === 4 ? undefined : { left: `${50 + 50 * Math.cos(angle)}%`, top: `${50 + 50 * Math.sin(angle)}%`, transform: 'translate(-50%, -50%)' }}>{String(index + 1)}</span>;
            })}<div className="center"><strong>{ready || collectedReady ? workflowCount : '—'}</strong><small>{collectedOnly ? t('已采集文档', 'COLLECTED DOCUMENTS') : showingProcesses ? t('已发布流程', 'PUBLISHED PROCESSES') : showingRecords ? t('观察记录', 'OBSERVED RECORDS') : t('流程步骤', 'WORKFLOW STEPS')}</small></div></div>
          </div>
          {workflow && workflow.steps.length > 0 && <div className="steps">{workflow.steps.join(" → ")}</div>}
          {ready && !workflow?.steps.length && (workflow?.ambiguous_loop || !processCount) && <p className="unified-data-note">{workflow?.ambiguous_loop ? t('流程规则存在分歧，保留原文供核查。', 'Flow rules disagree. Review the source text.') : recordCount ? t('已自动整理工作记录；步骤顺序以明确来源为准。', 'Work records are organized automatically; step order follows explicit sources.') : t('没有可确认的步骤链，保留原文规则。', 'No explicit step chain found; original rules are retained.')}</p>}
          <details className="unified-details"><summary className="expand-toggle">{t('查看工作流与来源', 'View workflow & sources')}</summary><div className="detail"><p role="status">{status} · {note}</p>
            {ready && snapshot && <p className="scope-source-note">{t('已采集来源：', 'Captured sources: ')}{snapshot.coverage.captured_sources.map(toolName).join(' · ') || t('尚无', 'None')}{snapshot.coverage.unmerged_sources.length > 0 && <><br />{t('待融合：', 'Not yet merged: ')}{snapshot.coverage.unmerged_sources.map(toolName).join(' · ')}</>}</p>}
            <p className="unified-provenance">{t('当前版本：', 'Current version: ')}{currentVersion || '—'}</p>
            <p>{t('供 AI 工具读取的工作流步骤、规则和相关记录，保留来源及适用范围。', 'Workflow steps, rules, and related records prepared for AI tools to read, with sources and scope retained.')}</p>
            {workflow?.loop_source && <p className="unified-provenance">{t('步骤来源：', 'Step source: ')}{sourceLine(workflow.loop_source)} {sourceButton(workflow.loop_source)}</p>}
            {!!workflow?.workflows?.length && <div><h4>{t('整理后的工作流程', 'Organized work processes')}</h4>
              <p>{t('对齐状态表示流程与规则的一致性，不代表已验证执行。', 'Alignment describes consistency with rules; it does not certify execution.')}</p>
              <ul className="unified-content-list">{workflow.workflows.map(process => <li key={process.id}>
              <strong>{process.title || process.id}</strong>
              {process.summary && <p>{process.summary}</p>}
              {process.trigger && <p>{t('适用条件：', 'Trigger: ')}{process.trigger}</p>}
              {!!process.phases?.length && <p>{t('工作阶段：', 'Phase: ')}{process.phases.join(' · ')}</p>}
              {!!process.roles?.length && <p>{t('执行角色：', 'Role: ')}{process.roles.join(' · ')}</p>}
              {!!process.preconditions?.length && <p>{t('前置条件：', 'Preconditions: ')}{process.preconditions.join(' · ')}</p>}
              <small>{scopeName(process)}{process.status && !historical(process) ? ` · ${stageLabel(process.status, language)}` : ''}</small>
              {historical(process) && <p>{t('历史流程，仅供查阅，不作为当前指令。', 'Historical workflow for reference; not a current instruction.')}</p>}
              <p data-alignment-status={process.alignment_status === 'aligned' || process.alignment_status === 'unaligned' ? process.alignment_status : 'unverified'}>
                {t('规则对齐：', 'Rule alignment: ')}{process.alignment_status === 'aligned' ? t('已对齐', 'Aligned')
                  : process.alignment_status === 'unaligned' ? t('未对齐', 'Unaligned') : t('未核验', 'Unverified')}
              </p>
              {!!process.steps?.length && <ol>{process.steps.map((step, index) => <li key={`${process.id}-${index}`}>
                {step}
                {process.workflow_skill_references?.filter(reference => reference.step_index === index + 1 && reference.name.trim()).map((reference, skillIndex) => <p key={skillIndex} data-step-skill={index + 1}>
                  {reference.required ? t('必需 Skill：', 'Required skill: ') : t('关联 Skill：', 'Related skill: ')}{reference.name}{reference.host ? ` · ${toolName(reference.host)}` : ''}
                </p>)}
              </li>)}</ol>}
              {!!process.skill_references?.length && <p>{t('流程关联 Skills（未指定步骤）：', 'Workflow skill references (step not specified): ')}{process.skill_references.join(' · ')}</p>}
              {!!process.exceptions?.length && <p>{t('例外：', 'Exceptions: ')}{process.exceptions.join(' · ')}</p>}
              {!!process.verification?.length && <p>{t('验收要求：', 'Verification requirements: ')}{process.verification.join(' · ')}</p>}
              {process.reports && <p>
                {t('来源报告（未经独立核验）', 'Source reports (not independently verified)')}
                {' · '}{t('通过', 'Passed')} {process.reports.passed} · {t('失败', 'Failed')} {process.reports.failed}
                {process.reports.latest && <> · {t('最近记录', 'Latest record')} {process.reports.latest}</>}
                {process.reports.failed > 0 && <><br />{t('建议复核失败记录', 'Review failed events')} {process.reports.failures.join(' · ')}</>}
              </p>}
              {!!process.sources?.length && <small>{t('来源：', 'Sources: ')}{process.sources.map(item => <span key={item.id}>{sourceLine(item)} {sourceButton(item)} </span>)}</small>}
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
                {record.sources?.map(item => <span key={item.id}> {sourceButton(item)}</span>)}
              </li>)}</ul>
            </div>}
            {workflow && <><h4>{t('工作规则', 'Working rules')} ({Math.max(0, workflow.rule_count - workflow.rules.filter(historical).length)})</h4>{itemList(workflow.rules.filter(item => !historical(item)))}
              {workflow.rules.some(historical) && <><h4>{t('历史规则记录', 'Historical rule records')}</h4>{itemList(workflow.rules.filter(historical))}</>}
            </>}
            {ready && !workflow?.rules.length && !workflow?.workflows?.length && !workflow?.records?.length && !workflow?.steps.length && <p>{t('当前发布尚无有效工作流内容。', 'The current publication has no active workflow content.')}</p>}
          </div></details>
          {collectedList('workflow')}
        </article>
        <article className="card" hidden={documentTab === 'workflow'} data-unified-object="memory" aria-labelledby="unified-memory-title">
          <div><h2 id="unified-memory-title">{t('我的记忆体', 'My memory')}</h2></div>
          <p className="sub">{t('保存偏好、项目背景和重要信息，供 AI 工具之后参考。', 'Saved preferences, project background, and key information for AI tools to refer to later.')}</p>
          <div className="graphic" role="img" aria-label={collectedOnly ? `${snapshot?.collection?.counts?.memory ?? 0} ${t('份已采集文档', 'collected documents')}` : ready ? typeof memory?.total_count === 'number' ? `${memory.total_count} ${t('条记忆', 'memory items')}` : t('尚未确认记忆条目的数量', 'Memory item count not yet available') : t('等待可用的记忆体内容', 'Waiting for memory content')}>
            <div className="ring memory">
              <div className="center"><strong>{collectedOnly ? snapshot?.collection?.counts?.memory ?? 0 : ready ? memory?.total_count?.toLocaleString() ?? '—' : '—'}</strong><small>{collectedOnly ? t('已采集文档', 'COLLECTED DOCUMENTS') : t('记忆条目', 'MEMORY ITEMS')}</small></div>
            </div>
          </div>
          {ready && memory && <div className="steps scope-counts"><span>{memory.scope_counts.global} {t('适用于所有项目', 'for all projects')} · </span><span>{memory.scope_counts.project} {t('适用于特定项目', 'for specific projects')} · </span>{memory.scope_counts.unknown > 0 && <span>{t('待归属', 'Unassigned')} {memory.scope_counts.unknown} · </span>}<span>{memory.conflict_count} {t('条冲突信息已排除', 'conflicting entries excluded')}</span></div>}
          <details className="unified-details"><summary className="expand-toggle">{t('查看记忆体与来源', 'View memory & sources')}</summary><div className="detail"><p role="status">{status} · {note}</p>
            {ready && snapshot && <p className="scope-source-note">{t('已采集来源：', 'Captured sources: ')}{snapshot.coverage.captured_sources.map(toolName).join(' · ') || t('尚无', 'None')}{snapshot.coverage.unmerged_sources.length > 0 && <><br />{t('待融合：', 'Not yet merged: ')}{snapshot.coverage.unmerged_sources.map(toolName).join(' · ')}</>}</p>}
            <p className="unified-provenance">{t('当前版本：', 'Current version: ')}{currentVersion || '—'}</p>
            <p>{t('供 AI 工具读取的记忆体内容，保留来源与适用范围。', 'Memory prepared for AI tools to read, with sources and scope retained.')}</p>
            {memory && itemList(memory.items)}
            {ready && memory?.total_count === 0 && <p>{t('当前记忆体还没有可供 AI 使用的内容。', 'No memory content is ready for AI tools yet.')}</p>}
            {ready && memory && <div className="unified-pagination"><button className="button-secondary" type="button" disabled={loading || !onPage || memory.offset === 0} onClick={() => onPage?.(Math.max(0, memory.offset - memory.page_size))}>{t('上一组', 'Previous')}</button><span>{memory.items.length ? `${memory.offset + 1}–${memory.offset + memory.items.length}` : '0'} / {memory.page_total ?? memory.total_count ?? '—'}</span><button className="button-secondary" type="button" disabled={loading || !onPage || memory.total_count === null || memory.offset + memory.items.length >= (memory.page_total ?? memory.total_count)} onClick={() => onPage?.(memory.offset + memory.page_size)}>{t('下一组', 'Next')}</button></div>}
          </div></details>
          {collectedList('memory')}
        </article>
      </div>
      <article className="card" hidden={documentTab !== 'all'} data-unified-object="skills" aria-labelledby="unified-skills-title">
        <h2 id="unified-skills-title">{t('我的 Skills', 'My skills')}</h2>
        <p>{t('Flowmory 在后台读取各工具自己的工作流、记忆和 skills；各工具独立工作，统一内容只供读取。', 'Flowmory independently collects native workflows, memory and skills in the background. Tools work independently and read the unified collection.')}</p>
        {snapshot?.collection?.available && snapshot.collection.status === 'ok' && !error ? <>
          <p className="steps">{t('工作流', 'Workflow')}: {snapshot.collection.counts?.workflow ?? 0} · {t('记忆', 'Memory')}: {snapshot.collection.counts?.memory ?? 0} · Skills: {snapshot.collection.counts?.skills ?? 0}</p>
          {!!snapshot.collection.unscoped && <p>{t('待归属内容保留在清单中，不自动用于项目或任务。', 'Unassigned content remains in the inventory and is not automatically used for a project or task.')} ({snapshot.collection.unscoped})</p>}
          {collectedList('skills')}
        </> : <p role="status">{snapshot?.collection?.status === 'error' || snapshot?.collection?.status === 'degraded'
          ? t('后台汇聚来源不完整，请核查采集状态。', 'Background collection is incomplete. Check source availability.')
          : t('等待后台汇聚结果。', 'Waiting for background collection.')}</p>}
      </article>
      {documentTab === 'all' && restoredReady && restoredCollection && <section className="card" data-restored-collection="true"
        aria-label={t('恢复的历史文档', 'Restored historical documents')}>
        <h2>{t('恢复的历史文档', 'Restored historical documents')}</h2>
        <p>{t('这些文档来自加密备份，保留原项目、任务及来源归属。当前本机采集另行显示；恢复内容只供历史查阅。',
          'These documents come from the encrypted backup and retain their original project, task and provenance. Current local collection is shown separately; restored content is available for historical reference.')}</p>
        <p className="unified-provenance">{t('恢复版本：', 'Restored version: ')}{restoredCollection.release_id || '—'}</p>
        <p>{t('历史来源：', 'Historical sources: ')}{restoredCollection.tools?.map(toolName).join(' · ') || '—'}</p>
        {!token && <p role="status">{t('请先解锁本机访问，再查看恢复文档原文。', 'Enable local access to view restored document text.')}</p>}
        {!!restoredCollection.unscoped && <p>{t('未归属文档保留在历史目录中。', 'Unassigned documents remain in the historical catalog.')} ({restoredCollection.unscoped})</p>}
        {collectedList('workflow', restoredCollection)}
        {collectedList('memory', restoredCollection)}
        {collectedList('skills', restoredCollection)}
      </section>}
      {!loading && !error && restoredCollection?.status === 'error' && <p className="error-message" role="alert">
        {t('恢复的历史目录无法核验，请检查恢复记录。', 'The restored historical catalog could not be verified. Check the restore records.')}
      </p>}
      {visibleSource && <section id="unified-source-preview" ref={sourcePanel} tabIndex={-1} className="unified-details"
        data-source-preview="true" aria-label={t('来源原文', 'Source text')} onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); closeSource(); } }}>
        <h3>{t('来源原文', 'Source text')}</h3>
        <p>{visibleSource.historical
          ? t('这里展示恢复快照中的历史原文，保留当时的来源版本。', 'Showing historical source text from the restored snapshot with its recorded version.')
          : t('这里展示当前发布中的来源或已采集文档，保留来源版本；不代表实时读取或执行成功。', 'Showing a source or captured document from the current publication, with its version retained; this does not prove a live read or successful execution.')}</p>
        <button type="button" className="button-secondary" onClick={closeSource}>{t('关闭来源', 'Close source')}</button>
        <p className="unified-provenance">{visibleSource.claimId} · {visibleSource.data?.release_id ?? '—'}</p>
        {visibleSource.busy && <p role="status">{t('正在读取来源…', 'Loading source…')}</p>}
        {visibleSource.error && <p className="error-message" role="alert">{displayMessage(visibleSource.error, language)}</p>}
        {visibleSource.data && <>
          <p className="path-text">{visibleSource.data.path} · {visibleSource.data.size} B{visibleSource.data.redacted ? ` · ${t('已脱敏', 'Redacted')}` : ''}</p>
          <pre tabIndex={0} aria-label={t('来源原文内容', 'Source text content')}
            style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: '60vh', overflow: 'auto' }}>{visibleSource.data.content}</pre>
        </>}
      </section>}
    </div>
  );
}
