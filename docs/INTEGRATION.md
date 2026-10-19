# Current frontend / backend integration

This document maps the current independent Flowmory frontend to its Python
gateway. One frontend and one gateway are active.

`web/index.html → web/src/main.tsx → App.tsx / UnifiedOverview.tsx → /api → flowmory/gateway.py`.
The production gateway serves `web/dist`; all UI/API traffic shares its origin.
The project's `web/vite.config.ts` defaults its development proxy to
`/api → 127.0.0.1:8766`; `FLOWMORY_GATEWAY_TARGET` overrides that target. The
review launcher uses 18966, so frontend development against it needs the
override documented in the README. This is project configuration, not a
built-in Vite proxy target.

## Runtime and trust boundaries

The data-flow diagram and [threat boundaries](../README.md#threat-boundaries)
are in the README. The selected runtime root holds file-based persistence:
`raw/` source records (JSON/JSONL), `projects/` project resources, `wiki/`
Markdown views, and `state/` JSON state, receipts and publication releases.
`state/vault/backups/` holds local encrypted packages and their metadata;
`state/vault/backup-index.json` indexes them. The browser's exported JSON file
is an additional copy, saved at its chosen download location.

| Interface | Execution and protection |
| --- | --- |
| Browser → gateway | Same-origin frontend/API delivery or the development proxy. Requests check loopback Host, allowed Origin and cross-site headers; cross-origin preflights are rejected. Sensitive vault operations and backup routes additionally validate Bearer sessions. Other management routes are not all session-gated. |
| AI host → MCP | A configured host launches `mcp/flowmory_server.py` over stdio JSON-RPC. It calls the shared Python services and files directly; it is separate from the HTTP gateway and its browser/session protections. |
| Tool hooks and companions → runtime | `adapters/` supplies capture hooks/collectors; `integrations/` supplies IDE/OpenCode companion resources. Confirmed configuration connects a specific tool; source inclusion does not prove native acceptance. |
| Restore → runtime files | `.restore-staging/JOB` holds decrypted input; `.restore-transactions/JOB/incoming` prepares active trees and `previous` retains old data. A journal makes coordinated activation recoverable, not globally atomic for external readers/writers. |

### Hook configuration, host trust, and callback evidence

Treat these as three separate states. The installer reports file changes; it
does not approve a host hook or prove that a host ran it.

| State | Check | Wording supported by that check |
| --- | --- | --- |
| Configuration written | `flowmory hub install-ide-hooks` prints each tool's config path and detail. For Claude Code, inspect the reported `settings.json` for the generated `SessionStart` and `Stop` commands; the detail is `settings hooks: updated` or `already current`. The Codex entry says `user approval may be required in Codex /hooks`. | “Configuration written” or “configuration already current.” This is file state only. |
| Host trusted or approved | Use the host's own trust or approval prompt/state. The isolated review preparation creates temporary profiles, leaves native trust to the host, and returns `host_verified: false`; preparation itself is not approval. For Codex native hooks, check the stated `/hooks` surface for the host's approval state. The installer cannot report approval. | “Host approval verified” only with host-visible evidence; otherwise “not verified.” Do not infer approval from a config file, login, or process launch. |
| Callback received | Run a real host session and inspect its matching event/evidence. In the controlled sample, `.venv/bin/python scripts/demo-native-session.py --manifest PATH --tool claude-code --stage start` must capture the actual Claude Stop-hook handoff matching the task and source; a zero process exit alone is insufficient. | “Callback observed for this run” only when the real event is matched; otherwise “not observed.” This does not establish future callbacks. |

The current sample is Claude Code CLI → Codex App. Its observed Claude Stop
event is evidence for that Claude run. Codex App consumes the prepared project
context explicitly; `app_result_verified` covers the submitted report and
independent code checks, while `native_callback_verified` remains false. Do not
describe that App result as Codex hook approval or an automatic App callback.

The supported review path and new Keychain-backed vault creation are macOS
scoped. Linux gateway behavior has not been accepted; native Windows gateway
operation is blocked by the activation module's POSIX `fcntl` requirement.
Session-only recovery-code unlock is not a cross-platform gateway guarantee.
The standalone HTML recovery tool follows its own browser-only path and has
separate recorded acceptance limits.

## UI operations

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

Gateway unlock passes the issuing token's digest, runtime root and actual expiry
to the key cache internally; `/api/auth/me` keeps its existing response shape.
Logout revokes every handle issued to that token/root, while other tokens'
handles remain valid. Wallet-principal access checks and direct Python unlock
calls remain compatible; direct unlocks have a one-hour cache lifetime. A
single daemon timer evicts idle expired entries, with expiry also checked on
key reads and vault status. Cleanup drops Python references rather than
guaranteeing memory zeroization. If persisted wallet logout fails, its keys are
still released and the storage error is returned; token revocation is not
reported as successful.

`web/public/Flowmory-Recovery.html` is copied unchanged into `web/dist` by Vite.
It can be saved and opened as a standalone file. Browser Web Crypto decrypts
the existing Format 3 package; bounded gzip/tar parsing verifies the manifest,
paths and file hashes before a recovered archive can be downloaded. It has no
external resources, wallet, API or network dependency. User instructions and
format boundaries are in [LOCAL-RECOVERY.md](LOCAL-RECOVERY.md).

The optional illustrative mode uses the supplied reference in an iframe and never runs the live API controller. Demo discovery/wallet results stay illustrative. The browser-demo JSON format is distinct from real Format 3 snapshot exports and is rejected by the product importer.

## Focused review evidence

The recorded Claude CLI → controlled Codex App and restored-App runs are dated
**2026-10-14**; the **2026-10-16** clean-source regression did not repeat native
acceptance. See [VERIFICATION.md](VERIFICATION.md) for the source/scene boundaries.
The synthetic HTTP self-check's **15 portable files** and the restored-App
handoff dataset's **28 portable files** belong to different runs and inputs.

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

`/api/restore/verify-readback` keeps a manual report separate from native
evidence. It can match a later recorded native read callback to the approved
directory, source project and current publication; the result is explicitly
`host-reported`, not proof of model consumption or task completion. Typed
marker/session/receipt strings alone leave native readback unverified.
Activation can report an empty `tools_rebound` list; the UI displays none rather
than all adapters. Durable owner-scoped jobs can be selected after service
restart and renewed local access. See [RESTORE-CONTINUITY.md](RESTORE-CONTINUITY.md).

## Continuity and activation hardening — 2026-10-14

New native macOS vaults use the explicit system Keychain backend with exact
readback; no configurable plaintext backend/fallback is selected. Availability
failures with an explicit valid recovery code can return `key_storage: session-only`
and a storage warning; creation/ordinary unlock fail closed. Gateway errors
`E_KEY_STORAGE`, `E_RESTORE_INTERRUPTED` and `E_RESTORE_COMMIT_UNCERTAIN` have
bilingual actions. Lock/logout/runtime changes clear UI storage state.

`restore_activation.guard` delegates to the shared runtime guard. It serializes
cooperating Flowmory gateway, CLI, MCP, runner and data-service operations using
the stable root inode and recovers outstanding journals before data access.
Activation prepares new trees before modifying active directories, journals
renames, preserves target machine state, and records approval/manifest in
`.restore-transactions/JOB/activation.json` outside snapshot data. Restore does
not automatically rebind old host projects. User-approved restore binding is a
separate preview/apply operation. Writers that bypass Flowmory's guard must stop
during activation; the guard cannot make arbitrary external file writes atomic.
Active files, staging, incoming trees and retained previous data are plaintext
on disk. Owner-only `0700` staging/transaction permissions do not encrypt them.
Keep the runtime outside shared/cloud-synced folders; no automatic retention or
secure-erasure policy is implemented. Never remove an activation journal or
transaction directory while recovery is pending or commit state is uncertain.
After a restart, complete guarded recovery before resuming external hosts.
See [LOCAL-RECOVERY.md](LOCAL-RECOVERY.md) for abandoned-preparation handling.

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
false for that controlled App route. A manual report alone does not complete
`/api/restore/verify-readback`; the separate callback-matching path requires a
current recorded native read receipt.
