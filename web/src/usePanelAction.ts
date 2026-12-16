import { useRef, useState } from 'react';
import { errorMessage, type UiMessage } from './i18n';

export function usePanelAction() {
  const contextVersion = useRef(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UiMessage>('');

  const [loading, setLoading] = useState(false);
  const latest = useRef(new Map<string, number>());

  // Reads of different resources can overlap. Only the latest response for each
  // resource may update the panel, even if the session has not changed.
  function invalidate(resource: string) {
    const id = (latest.current.get(resource) ?? 0) + 1;
    latest.current.set(resource, id);
    return id;
  }

  async function read<T>(
    request: () => Promise<T>, apply: (result: T) => void,
    { resource = 'status', pending = resource === 'status' ? setLoading : undefined,
      clearError = true, keepError = false, onFailure }: {
      resource?: string; pending?: (value: boolean) => void;
      clearError?: boolean; keepError?: boolean; onFailure?: () => void;
    } = {},
  ) {
    const version = contextVersion.current;
    const id = invalidate(resource);
    const current = () => version === contextVersion.current && latest.current.get(resource) === id;
    pending?.(true);
    if (clearError && !keepError) setError('');
    try {
      const result = await request();
      if (current()) apply(result);
    } catch (err) {
      if (current()) {
        onFailure?.();
        setError(previous => keepError && previous ? previous : errorMessage(err));
      }
    } finally {
      if (current()) pending?.(false);
    }
  }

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

  return { read, invalidate, loading, setLoading, contextVersion, busy, setBusy, error, setError, runAction };
}
