// Keep product identity and backup protocols isolated from shared UI behavior.
export const PRODUCT = {
  id: 'flowmory', name: 'Flowmory', mark: 'F',
  auth: 'local' as 'local' | 'wallet',
  snapshotFormat: 'flowmory-format3-v1',
  snapshotFilename: 'Flowmory-snapshot.json',
  recoveryFilename: 'Flowmory-Recovery.html',
  languageStorageKey: 'flowmory-ui-language',
} as const;
