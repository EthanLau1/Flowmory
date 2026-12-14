import { useState } from 'react';
import type React from 'react';
import { recallMemory, type AvailableRecall } from './api/recall';
import { displayMessage, errorMessage, translate, type Language, type UiMessage } from './i18n';

interface Props {
  enabled: boolean;
  token?: string;
  projectPath?: string;
  requiredProjectId?: string | null;
  ownerOverview?: boolean;
  releaseId?: string;
  language: Language;
}

export default function RecallSearch({ enabled, token, projectPath, requiredProjectId, ownerOverview, releaseId, language }: Props) {
  const [question, setQuestion] = useState('');
  const [result, setResult] = useState<AvailableRecall | null>(null);
  const [error, setError] = useState<UiMessage>('');
  const [busy, setBusy] = useState(false);
  const t = (text: string) => translate(text, language);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!enabled || !token || requiredProjectId === null || !question.trim() || busy) return;
    setBusy(true);
    setError('');
    setResult(null);
    try {
      const found = await recallMemory({ question, projectPath, token, ownerOverview, releaseId });
      if (found.status !== 'ok') {
        setError(found.status === 'paused'
          ? { zh: '当前发布已暂停，暂时无法搜索。', en: 'The publication is paused. Search is temporarily unavailable.' }
          : found.status === 'scope_unavailable'
            ? { zh: '当前搜索范围未获授权或不可用。', en: 'This search scope is not authorized or available.' }
            : found.reason === 'release_changed'
              ? { zh: '发布版本已更新，请先刷新文档。', en: 'The publication changed. Refresh the documents and search again.' }
              : { zh: '当前发布不可读，请刷新或检查发布状态。', en: 'The current publication is unavailable. Refresh or check its status.' });
        return;
      }
      if (requiredProjectId && (found.project_id !== requiredProjectId || found.project_path !== projectPath || found.scope !== 'project')) {
        setError({ zh: '搜索结果与当前项目不匹配。', en: 'Search results do not match this project.' });
        return;
      }
      if ((ownerOverview && found.scope !== 'owner') || (releaseId && found.release_id !== releaseId)) {
        setError({ zh: '搜索结果的范围或版本已变化，请刷新后重试。', en: 'The result scope or release changed. Refresh before searching again.' });
        return;
      }
      setResult(found);
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setBusy(false);
    }
  }

  return <section className="demo-evidence recall-search" data-recall-search="true" aria-label={t('搜索工作流与记忆体')}>
    <h3>{t('搜索工作流与记忆体')}</h3>
    <p className="small-copy">{language === 'zh' ? '在本机的已发布工作流和记忆中查找。查询不会发送给 AI 模型。'
      : 'Search published workflow and memory on this computer. Your search is not sent to an AI model.'}</p>
    <form className="form" onSubmit={event => void submit(event)}>
      <input aria-label={t('想查找什么？')} value={question} maxLength={2000} disabled={!enabled || requiredProjectId === null || busy}
        placeholder={t('例如：上次这个项目做到哪了？')} onChange={event => setQuestion(event.target.value)} />
      <button type="submit" className="button-primary" disabled={!enabled || requiredProjectId === null || busy || !question.trim()}>
        {busy ? t('正在查找…') : t('查找')}
      </button>
    </form>
    {!enabled && <p className="small-copy">{t('请先在顶栏解锁本机访问，再回来查找。')}</p>}
    {error && <p className="error-message" role="alert">{displayMessage(error, language)}</p>}
    {result && <div className="recall-result" role="status">
      <p className="small-copy">{t('范围：')} {result.scope}{result.project_id ? ` · ${result.project_id}` : ''} · {t('覆盖：')} {result.coverage}</p>
      {result.packet.summary && <p>{result.packet.summary}</p>}
      {result.packet.warnings.map((warning, index) => <p className="small-copy" key={`warning-${index}`}>{warning}</p>)}
      {!result.hits.length && <p>{t('没有找到相关的工作记录。')}</p>}
      {!!result.hits.length && <ul className="unified-content-list">{result.hits.map(hit => <li key={hit.fact_id}>
        <p>{hit.excerpt}</p>
        <small>{hit.fact_id} · {hit.state} · {hit.path || t('来源路径不可用')}
          {hit.task_id ? ` · ${t('任务：')} ${hit.task_id}` : ''}
          {hit.session_id ? ` · ${t('会话：')} ${hit.session_id}` : ''}</small>
      </li>)}</ul>}
      {!!result.packet.conflicts.length && <details className="advanced"><summary>{t('冲突证据')} ({result.packet.conflicts.length})</summary>
        {result.packet.conflicts.map((item, index) => <p key={`${item.fact_id}-${index}`}>{item.statement || item.excerpt} · {item.source_event_ids?.join(', ')}</p>)}
      </details>}
      {!!result.packet.missing.length && <p className="small-copy">{t('缺少证据：')} {result.packet.missing.join(' · ')}</p>}
    </div>}
  </section>;
}
