# Reviewer guide

Repository: https://github.com/EthanLau1/Flowmory (private).
This submission contains the independent Flowmory React workspace, Python
gateway, native-tool integrations and staged snapshot restoration.

## Source map

| Path | Purpose |
| --- | --- |
| `web/src/` and `web/public/` | React UI, API clients, translations, reference resources |
| `flowmory/` | Python gateway, memory/workflow runtime, encrypted backup and restore |
| `adapters/`, `mcp/`, `integrations/` | Native-tool adapters, MCP and companion resources |
| `tests/`, `web/tests/` | Backend and frontend regression tests; synthetic fixtures |
| `examples/sample_project/` | Synthetic calculator example |
| `scripts/demo-product.py`, `scripts/demo-native-session.py` | Isolated demo launchers |
| `pyproject.toml`, `uv.lock`, `web/package*.json` | Package metadata and dependencies |
| `README.md`, `docs/` | Install/run steps, integration map and verification limits |
| `LICENSE`, `SOURCE-MANIFEST.json` | License and current source inventory |

Follow README.md to build and run. The gateway serves the built frontend and
`/api` together. The launcher creates independent synthetic data under
`/private/tmp`; it does not copy the author's personal runtime.

The [restore continuity design](RESTORE-CONTINUITY.md) maps the P0/P1 source,
implementation sequence and acceptance cases. Dated execution results remain
in [VERIFICATION.md](VERIFICATION.md).

Review `web/src/App.tsx` → `web/src/api/` → `flowmory/gateway.py` for the active flow.
Human confirmation remains explicit for configuration and restore activation.
Local encrypted Format 3 snapshots and staged restoration are implemented.
Remote encrypted upload, blockchain transaction submission/verification and
wallet-based remote backup discovery are planned, not implemented in this package.
The documented Claude Code CLI → Codex App route demonstrates controlled,
explicit context consumption, including after local restoration. Automatic App
loading, callbacks and native readback flags remain unverified. The optional
reference walkthrough has illustrative discovery/wallet actions; it is separate
from live APIs.

Excluded: real memories, personal/business/research documents, credentials,
wallet keys, local configuration, generated adapters, databases, logs, caches,
compiled output and unrelated project history. Only the audited
current source snapshot is submitted; the old replaced Flowmory implementation
is not included in its commit ancestry.

A private URL alone does not grant reviewers access. The owner must grant the
organizer's specified GitHub account read access according to submission rules.
No reviewer account has been supplied and no invitation was sent.

## Five-minute mechanism review

Install and start the README command with `--review-example`. This uses the real
gateway and UI, with three clearly marked Synthetic events in a disposable
calculator project. No native-tool success is seeded.

1. Open Workflow & memory and expand Collect, review & publish.
2. Choose Collect this round. Expect three captured sources and one candidate.
3. Inspect the candidate and its source identifiers. Accept it for publication,
   or reject it to verify that human review affects eligibility.
4. Choose Publish eligible content, then Preview handoff context. The publication
   reports source/scope and review status; a preview does not prove a host read.
5. Run `scripts/review-check.py` with the installed Python. Expect PASS lines
   for signed sessions, encrypted export, wrong-key/tamper/approval rejection,
   and all restored file hashes in a second isolated runtime.

The self-check exercises the legacy Solana signed-session API with disposable
keys; it does not require a wallet extension. The active UI uses wallet-free
local access. This check demonstrates local HTTP recovery; the separate native
review route below demonstrates controlled App context consumption. Browser
wallet extension use and automatic host readback remain unverified.

## Focused native review: Claude Code CLI → Codex App

Use a fresh runtime **without** `--review-example`, with `--prepare-only` if a
running browser gateway is unnecessary. Keep its printed manifest path. Claude
needs its own authenticated native CLI/provider; Codex needs its own App session.
No Codex CLI login or execution is required.
For Claude subscription authentication, the README shows how to sign into this
run's isolated profile. A default-profile login is not copied into it. The
recorded native run used existing process-level provider configuration.

Run the two README commands in order: Claude with `--stage start`, inspect its
result, then `prepare-app --approve-handoff`. If authentication or the genuine
Claude Stop hook fails, stop this route and inspect the isolated failure; do
not substitute a synthetic event for native completion.

Open the printed calculator project in Codex App. Paste this prompt, replacing
only the project path. Do not supply task/reference/release values in the prompt;
the App must obtain them from the generated context:

```text
Work only in /ABSOLUTE/PRINTED/sample_project.
First explicitly read AGENTS.md and FLOWMORY-CONTEXT.md. Use the incoming
Claude handoff as evidence; native instructions and approvals stay authoritative.
Continue its task: preserve sum_values list/empty/negative behavior and support
generators and exact Decimal values. Add meaningful tests and run them.
Only change calculator.py, test_native_calculator.py and app-result.json.
Do not read host profiles, credentials, raw logs or other projects. Do not use
Codex CLI. Save one JSON object in app-result.json with:
task_id, consumed_reference, consumed_release, consumed_source_tool, session_id.
Read the first four values from the context; do not invent them. Use the actual
App session identifier or this controlled App task's locator for session_id.
Report what changed and the actual test result. Do not claim an automatic hook.
```

The result shape is:

```json
{
  "task_id": "FROM_INCOMING_HANDOFF",
  "consumed_reference": "FROM_HANDOFF_REFERENCE",
  "consumed_release": "FROM_PUBLISHED_RELEASE",
  "consumed_source_tool": "claude-code",
  "session_id": "ACTUAL_APP_SESSION_OR_TASK_LOCATOR"
}
```

Run `verify-app` as documented in README. It checks those values against the
current prepared context and runs five independent calculator checks. A reported
test result alone cannot pass. Changed code/context or damaged evidence clears
current success. The result verifies this explicitly reviewed App output;
the reported session locator is not a cryptographic App attestation.

Resume the manifest with `demo-product.py` to inspect its native status cards.
They distinguish explicit continuation report checks from automatic callbacks.
The recorded App runs use controlled Codex App coordination tasks that explicitly
read the project files. To verify the restored route, first approve activation
in a separate runtime and ensure the project code is available separately. Then
prepare the target using values from its activation and snapshot:

```sh
.venv/bin/python scripts/review-native.py prepare-restored-app --manifest TARGET_MANIFEST --restore-job-id RESTORE_JOB_ID --source-project-id SOURCE_PROJECT_ID --approve-handoff
```

Use the same App prompt in a fresh target task, adding `consumed_restore_job_id`
to the result fields and reading its value from `FLOWMORY-CONTEXT.md`. Run
`verify-app` against the target manifest and result. It requires the original
task/reference/publication/source, a matching approved activation and a fresh
session locator, then runs the independent code checks. Preparation never
recollects or republishes the source task as target-origin evidence.

The observed restored task passed 15 native tests plus five controller checks.
This is controlled explicit consumption on the same machine. A newly opened
ordinary App project's automatic loading, callbacks and a second physical device
have not been accepted; automated native readback flags remain false.
