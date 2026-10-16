# Current frontend / backend integration

This document maps the current independent Flowmory frontend to its Python
gateway. One frontend and one gateway are active.

`web/index.html → web/src/main.tsx → App.tsx / UnifiedOverview.tsx → /api → flowmory/gateway.py`.
The production gateway serves `web/dist`; all UI/API traffic shares its origin.
Development Vite uses `/api → 127.0.0.1:8766` through FLOWMORY_GATEWAY_TARGET.

The React product entry has five sidebar steps: Auto-discover, Add a tool, Workflow & memory, Local backup, and Restore backup. Local backup and restoration use wallet-free local access. Discovery results appear after Scan local tools. Configuration previews, candidate review and native evidence remain available in disclosure panels.

| UI operation | Actual backend interface |
| --- | --- |
| Runtime identity | GET /api/runtime/status |
| Discover tools | GET /api/tools/discover |
| Resolve an entered location, preview changes, confirm | POST /api/tools/resolve → /api/tools/plan → /api/tools/apply (plan_hash) |
| Captured results | GET /api/workflow/status |
| Collect / inspect candidates / human review | POST /api/workflow/collect; GET /api/workflow/candidates; POST /api/workflow/candidates/:id/review |
| Publish / one user workflow and memory | POST /api/unified/publish; GET /api/unified/status |
| Prepare context preview | POST /api/workflow/context-preview |
| Local session (current UI) | POST /api/auth/local; GET /api/auth/me; POST /api/auth/logout |
| Wallet session (legacy API compatibility) | POST /api/auth/wallet/nonce → /verify; GET /api/auth/me; POST /api/auth/logout |
| Local vault | /api/vault/status, setup, verify-recovery, unlock, lock |
| Local backup / staged restore | /api/backup/create, list, download; /api/restore/prepare → activate → verify-readback |
| Register a tool | POST /api/tools/resolve → /api/tools/register; configuration still requires plan → confirmed apply |
| Import a snapshot | Client checks exported Format 3 envelope and SHA-256; prepare receives encrypted_payload_b64 and recovery_code |

The frontend checks instance_id, owner_id and data_root_id around operations;
changes invalidate old success state. Registration is not binding, configuration
is not host integration, and a context preview is not a verified native read.
The isolated demo enables bounded collection/review/publishing controls. Actual
native processes and authentication are separate; do not invent host evidence.

Local Format 3 backup and staged restoration are implemented. Remote encrypted
upload, blockchain anchoring and wallet-based remote discovery are planned,
not implemented. The remote-mode branch only checks for a local configuration
file; it performs no upload. Supplied `tx_hash` values are stored as metadata
without transaction submission or chain verification. These fields do not
provide remote storage, on-chain proof or remote recovery.

Backup creation returns its completed record synchronously. Vault setup/unlock supplies a session-principal-bound key_handle retained in component state; status is not a key-handle source. An entered recovery code takes precedence over an existing vault handle during restore. Activation requires explicit approval and revalidates the staged files. Changing source or recovery code invalidates the prepared UI state. Runtime identity changes clear local access and restore success. An activated restore still awaits separate native host readback evidence.

Local sessions are held in process memory, expire, and are bound to one runtime
root. The compatibility `wallet` response field contains a `local:` principal
for these sessions, with `kind: local`; it is not a verified wallet address.
Local access can list the computer's existing snapshots, including older
wallet-created backups. Wallet sessions retain their wallet filtering. Local
access does not authorize remote backup or the legacy one-step restore route.

`web/public/Flowmory-Recovery.html` is copied unchanged into `web/dist` by Vite.
It can be saved and opened as a standalone file. Browser Web Crypto decrypts
the existing Format 3 package; bounded gzip/tar parsing verifies the manifest,
paths and file hashes before a recovered archive can be downloaded. It has no
external resources, wallet, API or network dependency. User instructions and
format boundaries are in [LOCAL-RECOVERY.md](LOCAL-RECOVERY.md).

The optional illustrative mode uses the supplied reference in an iframe and never runs the live API controller. Demo discovery/wallet results stay illustrative. The browser-demo JSON format is distinct from real Format 3 snapshot exports and is rejected by the product importer.

## Focused review evidence

`--review-example` seeds three explicitly Synthetic source events. Collection,
review and publication use the ordinary bounded demo APIs; no success receipt
for an AI host is seeded. `scripts/review-check.py` exercises signed HTTP sessions
and actual encrypted restore in two runtimes, including rejection cases.

Codex App has its own registry entry, separate from Codex CLI. The focused
native route starts Claude Code CLI with a real Stop hook, publishes its handoff,
and prepares an explicit project context for Codex App. The App result is
matched against task/reference/release/source and independent code checks.
`native_status.codex_app` carries `app_result_verified` for report consistency
and independent code checks. `app_context_verified`, `native_callback_verified`
and `readback_verified` stay false: the checker does not independently
authenticate an App session or its read. App generation alone cannot complete
a task. Historical completion remains visible when current code/context changes
invalidate the result. Automatic App callbacks remain unverified.

`/api/restore/verify-readback` validates a manual report but leaves the job at
`awaiting_host_readback`, with `verified=false`. Typed marker/session/receipt
strings alone do not complete native acceptance. Activation can report an empty
`tools_rebound` list; the UI displays none rather than all adapters.

## Continuity and activation hardening — 2026-10-14

New native macOS vaults use the explicit system Keychain backend with exact
readback; no configurable plaintext backend/fallback is selected. Availability
failures with an explicit valid recovery code can return `key_storage: session-only`
and a storage warning; creation/ordinary unlock fail closed. Gateway errors
`E_KEY_STORAGE`, `E_RESTORE_INTERRUPTED` and `E_RESTORE_COMMIT_UNCERTAIN` have
bilingual actions. Lock/logout/runtime changes clear UI storage state.

`restore_activation.guard` serializes gateway requests using the stable root
inode and recovers outstanding journals before identity/auth/data are read.
Activation prepares new trees before modifying active directories, journals
renames, preserves target machine state, and records approval/manifest in
`.restore-transactions/JOB/activation.json` outside snapshot data. Restore does
not automatically rebind old host projects. Other runtime writers must stop
during activation; this is not global atomicity for independent processes.

`review-native.py prepare-restored-app` uses that audit plus the snapshot's
unchanged handoff/publication hashes and an explicit target-project alias. It
uses the existing context builder without collecting, republishing or rewriting
old-path events. An outstanding journal rejects low-level evidence validation;
public preparation/verification recover under the same guard.

A fresh controlled App task can explicitly read the generated restored context
and complete its next action; the verifier compares the reported restore job
and requires a different session locator. Observed App execution and controller
checks remain separate from independent session authentication: automated
`app_context_verified`, `native_callback_verified` and `readback_verified` stay
false, and manual reports do not complete `/api/restore/verify-readback`.
