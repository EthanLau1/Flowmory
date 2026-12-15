import { useRef, useState } from 'react';
import { errorMessage, type UiMessage } from './i18n';

export function usePanelAction() {
  const contextVersion = useRef(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UiMessage>('');

  // Each panel invalidates its version when its project, job or session changes.
  async function runAction<T>(
    request: () => Promise<T>,
    apply: (result: T, isCurrent: () => boolean) => void | Promise<void>,
  ) {
    const version = contextVersion.current;
    const isCurrent = () => version === contextVersion.current;
    setBusy(true);
    setError('');
    try {
      const result = await request();
      if (isCurrent()) await apply(result, isCurrent);
    } catch (err) {
      if (isCurrent()) setError(errorMessage(err));
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  return { contextVersion, busy, setBusy, error, setError, runAction };
}
