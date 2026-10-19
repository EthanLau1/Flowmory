# Restore continuity: design and acceptance

Flowmory restores its working data, then lets the user approve how a restored
project continues in an existing local directory. The existing five-step
workspace, model-free organization, free local access and offline recovery
remain the product boundary. A runtime snapshot does not restore arbitrary
project source code, AI accounts or native-host credentials.

## Implementation order and acceptance

| Order | Contract and source files | Acceptance |
| --- | --- | --- |
| P0-1 | `flowmory/runtime_lock.py`, `restore_activation.py`, `backup.py`, runtime services, runner and MCP share one transaction guard. | Nested calls do not deadlock; competing processes serialize; controlled child processes inherit only the matching root lock; interrupted activation recovers before another operation reads or writes. `tests/test_runtime_lock.py`, `test_restore_interruption.py`. |
| P0-2 | `project_id.py`, `local_tools.py`, `context.py`, `registry.py` and gateway binding routes preserve approved project identity. | Preview selects restore job, source project, current directory and tool. Apply rechecks the stored plan and original files. Writes, context, recall and registration keep the approved ID even when the Git identity or ordinary cache differs, or its generated project page is absent. `test_project_id.py`, `test_tool_binding.py`, `test_demo_gateway.py`, `test_context.py`. |
| P0-3 | `evidence.py`, `project_memory.py`, `recall.py` and `memory_federation.py` locate history by event ID and content hash. | Moving the old source path does not discard history. Ambiguous IDs, altered content, symlink sources and withdrawn/ineligible events remain rejected. A different archived owner requires the explicit restored-event authorization below. `test_native_task_recall.py`, `test_observed_workflows.py`, `test_demo_workflow.py`. |
| P1-1 | `restore_activation.py`, `gateway.py`, `web/src/App.tsx` persist and resume restore jobs. | A renewed session after a service restart can list and select its own jobs and resume project binding. Manual reports, native read receipts and transaction history remain separate. Foreign-owner queries and binding attempts fail. `test_restore_jobs_p1.py`, `web/tests/demo-flow.test.mjs`. |
| P1-2 | `handoff.py`, `context.py`, native-hook conversion and companion resources preserve decisions, next action and an optional continuation reference. | A supplied reference survives Hook report conversion into the active packet and context. OpenCode supplies its actual session/turn locator; companions request an existing locator, never an invented resume command. Background advice does not replace an active task. `test_handoff.py`, `test_host_repairs.py`, `test_ide_companion.py`. |
| P1-3 | `hooks_gen.py`, `docs/INTEGRATION.md` and the existing tool-details disclosure distinguish Hook file state, host approval and a real callback. | Bilingual guidance points to the Hook installer's reported files. Project-binding configuration, a login, process exit or manual report cannot stand in for host approval or a callback. `test_install_ide_hooks.py`, `web/tests/i18n.test.mjs`. |

## Authorities and invariants

`state/approved-project-map.json` is the authority for a human-approved local
project alias. `state/project-map.json` is an ordinary cache. Git/local identity
derivation remains the fallback for an unapproved path; a missing generated
page never authorizes switching away from an approved ID.

Binding plans are stored server-side, expire before application, and identify
one activation receipt, source ID, target directory, tool and exact write set.
Apply rechecks plan/content hashes and mapping versions, then writes project
configuration and both maps with readback and rollback. A configured receipt
proves those file writes only; it does not prove that a native tool read them.

Original event bytes and old project paths remain intact. For an event carrying
an old machine's owner, the provenance bridge requires all of:

- The current data root belongs to the current trusted local user.
- A locally approved activation receipt names that exact root and restore job.
- Its original event file hash matches the activation manifest.
- A matching binding plan remains applied, its original hash is reconstructible,
  and its activation receipt hash still matches.
- The target's ordinary and approved maps point to the source project ID, and
  the bound tool's configuration file set and hashes still match.

This grants access to that restored evidence, not to arbitrary foreign-owner
events. Event-ID ambiguity, live withdrawal/eligibility checks and workflow
content-hash checks still apply. Raw history is not rewritten as new work.

The shared guard locks the runtime root directory across cooperating Flowmory
processes. It is re-entrant in one process and passes its descriptor to selected
child processes operating on the same root. It cannot make unrelated tools
that bypass Flowmory's guard transactional. Active data and decrypted staging,
incoming and retained previous trees remain plaintext; see
[local recovery](LOCAL-RECOVERY.md).

## Persistent jobs and readback evidence

Jobs and activation history live under `.restore-transactions/JOB`, outside the
restored snapshot trees. `GET /api/restore/jobs` and
`GET /api/restore/jobs/JOB` are owner-scoped. The existing Restore panel reloads
them after local access is renewed; losing a browser session does not grant a
different principal access to a job.

The readback check matches a post-activation, post-binding `session_start`
callback to the approved directory, source ID, native integration/session and
current publication. Its evidence is explicitly `host-reported`. It establishes
Flowmory's recorded callback/context-delivery relationship, not cryptographic
host attestation, model consumption or task completion. A typed marker or
session identifier is retained only as a manual report. Historical activation
receipts prove that a local transaction occurred, not that a host read it.

## Reproducing verification

Run the backend and frontend suites, then the independent synthetic HTTP check:

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider
npm --prefix web test
npm --prefix web run typecheck
npm --prefix web run build
.venv/bin/python scripts/review-check.py --base-dir /private/tmp
```

For browser acceptance, use a disposable synthetic runtime: import a real
encrypted snapshot, activate it, preview and approve a source-to-directory
binding, restart the service, renew local access and select the saved restore
job. Inspect all three evidence sections without treating pending native
readback as success. Recorded results and limits belong in
[VERIFICATION.md](VERIFICATION.md). The separate Claude Code CLI → Codex App
review route is described in [REVIEW.md](REVIEW.md); synthetic callbacks do not
replace that native acceptance.
