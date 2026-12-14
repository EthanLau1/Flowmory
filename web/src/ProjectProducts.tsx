import { useEffect, useState } from 'react';
import { ProjectDocumentScopeError, readProjectDocument, type ProjectDocumentCategory, type ProjectDocumentPage } from './api/unified';
import { displayMessage, errorMessage, translate, type Language, type UiMessage } from './i18n';

interface Props {
  projectPath: string;
  projectId: string;
  releaseId: string;
  token: string;
  language: Language;
  documentTab?: 'all' | ProjectDocumentCategory;
  children?: React.ReactNode;
}

function useProjectPage({ projectPath, projectId, releaseId, token }: Props, category: ProjectDocumentCategory) {
  const [path, setPath] = useState<string[]>([]);
  const [revision, setRevision] = useState(0);
  const cursor = path[path.length - 1];
  const scope = JSON.stringify([projectPath, projectId, releaseId, token, cursor, revision]);
  const [result, setResult] = useState<{
    scope: string; page?: ProjectDocumentPage; error?: UiMessage; invalidScope?: boolean;
  }>();
  useEffect(() => {
    let current = true;
    readProjectDocument(projectPath, projectId, releaseId, token, category, cursor).then(page => {
      if (current) setResult({ scope, page });
    }).catch(reason => {
      if (current) setResult({ scope, error: errorMessage(reason), invalidScope: reason instanceof ProjectDocumentScopeError });
    });
    return () => { current = false; };
  }, [scope]);
  const current = result?.scope === scope ? result : undefined;
  return { ...current, category, canGoBack: path.length > 0,
    previous: () => setPath(values => values.slice(0, -1)),
    next: (value: string) => setPath(values => [...values, value]),
    retry: () => setRevision(value => value + 1),
  };
}

// App keys this view by the selection, session, runtime and publication.
export default function ProjectProducts(props: Props) {
  const { projectId, releaseId, language, documentTab = 'all', children } = props;
  const t = (text: string) => translate(text, language);
  const pages = [useProjectPage(props, 'workflow'), useProjectPage(props, 'memory')];
  const scopeError = pages.find(entry => entry.invalidScope)?.error;
  return <>
    <p className="path-text">{projectId} · {releaseId}</p>
    {scopeError ? <p role="alert">{displayMessage(scopeError, language)}</p> :
      <div className="two">{pages.filter(entry => documentTab === 'all' || documentTab === entry.category).map(entry => {
        const { category, page, error, canGoBack, previous, next, retry } = entry;
        const nextCursor = page?.nextCursor;
        return <article className="card" key={category} data-unified-object={category}>
          <h2>{t(category === 'workflow' ? 'Workflow' : 'Memory')}</h2>
          {error ? <p role="alert">{displayMessage(error, language)}</p>
            : page ? <pre className="path-text">{page.markdown}</pre>
              : <p role="status">{t('正在读取项目工作流和记忆…')}</p>}
          {!!page?.oversized.length && <p role="status">
            {language === 'zh' ? `有 ${page.oversized.length} 条完整记录超过读取上限。`
              : `${page.oversized.length} entries are too large to display whole.`}
          </p>}
          {(canGoBack || nextCursor) && <div className="unified-pagination">
            <button type="button" disabled={!canGoBack} onClick={previous}>{language === 'zh' ? '上一页' : 'Previous'}</button>
            <button type="button" disabled={!nextCursor} onClick={() => nextCursor && next(nextCursor)}>{language === 'zh' ? '下一页' : 'Next'}</button>
          </div>}
          {error && <button type="button" onClick={retry}>{language === 'zh' ? '重试' : 'Retry'}</button>}
        </article>;
      })}</div>}
    {children}
  </>;
}
