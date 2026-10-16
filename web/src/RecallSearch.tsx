import { useState } from 'react';
import type React from 'react';
import { recallMemory, type RecallResult } from './api/recall';
import { displayMessage, errorMessage, translate, type Language, type UiMessage } from './i18n';

interface Props {
  enabled: boolean;
  token?: string;
  projectPath?: string;
  language: Language;
}

export default function RecallSearch({ enabled, token, projectPath, language }: Props) {
  const [question, setQuestion] = useState('');
  const [result, setResult] = useState<RecallResult | null>(null);
  const [error, setError] = useState<UiMessage>('');
  const [busy, setBusy] = useState(false);
  const t = (text: string) => translate(text, language);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!enabled || !token || !question.trim() || busy) return;
    setBusy(true);
    setError('');
    setResult(null);
    try {
      setResult(await recallMemory({ question, projectPath, token }));
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setBusy(false);
    }
  }

  return <section className="demo-evidence recall-search" data-recall-search="true" aria-label={t('检索工作记忆')}>
    <h3>{t('检索工作记忆')}</h3>
    <p className="small-copy">{t('检索工作流、任务记录与来源证据。不会调用大模型。')}</p>
    <form className="form" onSubmit={event => void submit(event)}>
      <input aria-label={t('检索问题')} value={question} maxLength={2000} disabled={!enabled || busy}
        placeholder={t('输入一个关于过往工作的检索问题')} onChange={event => setQuestion(event.target.value)} />
      <button type="submit" className="button-primary" disabled={!enabled || busy || !question.trim()}>
        {busy ? t('检索中…') : t('检索')}
      </button>
    </form>
    {!enabled && <p className="small-copy">{t('请先开启本地访问。')}</p>}
    {error && <p className="error-message" role="alert">{displayMessage(error, language)}</p>}
    {result && <div className="recall-result" role="status">
      <p className="small-copy">{t('范围：')} {result.scope}{result.project_id ? ` · ${result.project_id}` : ''} · {t('覆盖：')} {result.coverage}</p>
      {result.packet.summary && <p>{result.packet.summary}</p>}
      {result.packet.warnings.map((warning, index) => <p className="small-copy" key={`warning-${index}`}>{warning}</p>)}
      {!result.hits.length && <p>{t('没有找到匹配证据。')}</p>}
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
