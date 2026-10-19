# Flowmory

Flowmory is a local workspace for carrying a user's workflow and working memory
across AI coding tools, with encrypted snapshots and staged restoration.
It brings tool discovery, configuration previews, automatic evidence organization,
optional policy review, publication and free local backup into one React UI. Local backup
and restoration work without a wallet. A standalone browser recovery tool can
decrypt an exported backup offline using its recovery code and return ordinary
files, even when Flowmory is unavailable.

**Platform scope:** new vault creation uses macOS Keychain, and the documented
review demo has been verified on macOS. Linux/Windows gateway acceptance is
unverified; the current activation module requires POSIX `fcntl`, which blocks
native Windows operation. The standalone offline HTML recovery tool has a
separate browser-only path; its recorded browser/platform checks are listed below.

Local organization is strictly model-free. Flowmory does not send organization
requests to model providers or launch model-analysis CLIs, even when legacy
analysis settings are enabled. It automatically groups admitted source records
by project and task, retains decisions, changes, verification observations,
risks and open questions, and uses ordered steps only when sources explicitly
provide them. These observed records need no candidate approval. Inferred policy
candidates and changes to native tool configuration retain their separate
confirmation boundaries. Coding agents use their own models independently.

This source revision has a frozen synthetic quality baseline and before/after
measurements in [organization verification](docs/VERIFICATION.md#model-free-organization-quality--2026-10-14).
It has not been deployed to the installed background runtime or reaccepted in
native IDEs; earlier native-session evidence belongs to the revision that produced it.

Flowmory is an independent project. This private repository contains its React
frontend, Python backend, native-tool integrations and regression tests for
technical review. The Python package and CLI are named `flowmory`. The MIT
license and required copyright notices are preserved.

**Current delivery:** an independently runnable reviewer workspace, explicit
synthetic examples, a real Python API, free encrypted local backup and staged
restoration, and a standalone offline recovery tool. The current
**representative integration sample** is
**Claude Code CLI → Codex App**, using an explicitly read project context and
independently checked code. This sample demonstrates the cross-tool handoff
mechanism for the current review milestone. Other tool integrations will be
validated incrementally, with tool-specific evidence added as each route passes.
Controlled fresh App tasks can explicitly consume the Claude handoff, including
after local restoration into another runtime. Automatic App instruction loading
and callbacks, and recovery on a second physical device, remain unverified.
Remote encrypted upload, blockchain transaction submission and receipt
verification, and wallet-based remote backup discovery are planned capabilities,
not implemented in this package. The existing Solana signing APIs are retained
for compatibility; the active backup/restore UI uses wallet-free local access.
A configuration file or supplied transaction hash does not provide remote
storage or on-chain proof.

Reviewers can inspect the memory-review mechanism, then create and restore a
backup through local access or recover its files using the offline tool. These
flows require no AI account or wallet extension. Follow the
[local recovery guide](docs/LOCAL-RECOVERY.md) for the recovery steps and
[REVIEW.md](docs/REVIEW.md)
for exact actions and expected results. Codex CLI is not required for that route.

## What problem it addresses

Users working across coding tools need to retain useful instructions and memory
without treating every captured conversation as an authoritative fact. Flowmory
provides a place to inspect tool coverage, examine captured results, review
memory candidates, and publish a unified workflow and memory view. Encrypted
snapshots allow that selected runtime data to be exported and prepared for
restoration in another local environment.

Human review and native-tool evidence remain separate. Registering a tool,
writing its configuration, preparing context and proving that a real tool used
that context are different states. Flowmory preserves those distinctions in its
UI and API; it does not replace the coding tool's own instructions or approvals.

## Current product flow

The workspace opens directly, defaults to English and supports a persistent
Chinese/English toggle. Local management, encrypted backup, export and restoration
are free and require no wallet or internet after installation. Backup operations
use an expiring local session behind the loopback gateway's browser protections.
The standalone [offline recovery tool](web/public/Flowmory-Recovery.html) also
works without Flowmory installed. Follow [the recovery guide](docs/LOCAL-RECOVERY.md).

| Step | Implemented behavior | Evidence boundary |
| --- | --- | --- |
| **Auto-discover** | Read runtime identity; scan supported local tool locations; display discovery and coverage information | Discovery does not prove an authenticated native session or completed task |
| **Add a tool** | Resolve and register an entered location; preview a tool configuration plan; apply the confirmed plan using its hash | Registration and configuration do not prove host integration |
| **Workflow & memory** | Automatically organize observed project/task records with source IDs; publish one memory view; optionally review inferred policies; prepare context previews | Observed records are not proof of successful execution; publication and native context use remain distinct |
| **Local backup** | Enable local access; initialize/unlock a vault; create, list and export encrypted local snapshots; download the offline recovery tool | Save the exported file outside this computer and keep its recovery code separately |
| **Restore backup** | Validate/import an exported snapshot; decrypt and verify staged content; require explicit confirmation to activate | Activation leaves native host readback pending; it does not itself prove the host consumed restored memory |

Native adapter and companion source is included in `adapters/`, `mcp/` and
`integrations/`. Each integration has different discovery/configuration/evidence
support; the isolated demo does not certify every client on the reviewer's host.
The current native acceptance sample covers Claude Code CLI and Codex App.
Other adapter source is included; its native acceptance will proceed gradually.
This verified sample is the acceptance basis for the current review milestone.
Source availability and verified native integration remain separate states.

## Architecture

```mermaid
flowchart TD
  UI["Browser: React + TypeScript / web/src/api"] -->|"same-origin /api"| GW["Python gateway: host/origin checks; sessions on protected routes"]
  GW --> Runtime["Flowmory workflow, memory, review and publication services"]
  Hosts["AI coding hosts"] -->|"hooks / collectors in adapters/; companions in integrations/"| Runtime
  Hosts -->|"configured stdio JSON-RPC"| MCP["mcp/flowmory_server.py"]
  MCP --> Runtime
  Runtime --> Files["Runtime root: Markdown + JSON / JSONL files"]
  GW -->|"encrypt / export"| Snap["root/state/vault/backups/*.flowmory3"]
  Files --> Snap
  Snap -->|"decrypt and verify"| Stage["root/.restore-staging/JOB: plaintext"]
  Stage -->|"explicit approval + journaled activation"| Files
  Files -->|"retain pre-activation data"| Previous["root/.restore-transactions/JOB/previous: plaintext"]
  GW -->|"vault root key storage"| KC["macOS Keychain"]
```

The gateway serves both the compiled `web/dist` and API. The recommended review
launcher binds to `127.0.0.1`; it creates a new calculator example and isolated
runtime/profile directories under `/private/tmp`. Real user memories and host
credentials are not copied into that runtime.

The runtime uses files rather than a database service: `raw/` holds source
records, `projects/` project resources, `wiki/` Markdown memory views, and
`state/` JSON state, receipts and publication releases. Local encrypted packages
live in `state/vault/backups/`, with their index in `state/vault/backup-index.json`;
downloaded JSON envelopes are saved wherever the reviewer chooses. The root is
the selected runtime data directory, not necessarily the source checkout.

The MCP server is a separate host-launched stdio process using the same Python
services and runtime files; it is not an HTTP hop behind the browser gateway.
`adapters/` contains tool hooks/collectors; `integrations/` contains installable
companions such as the IDE extension and OpenCode plugin. Each route needs its
own configuration and native acceptance.

Browser requests pass loopback Host/Origin and cross-site checks. Sensitive
vault operations and backup routes additionally require a Bearer session;
management endpoints are not all session-gated. Local access creates a
runtime-bound one-hour session.
These checks do not isolate the service from other programs running as the same
OS user; see the threat boundaries below.

The UI checks `instance_id`, `owner_id` and `data_root_id` around operations.
Runtime identity changes invalidate earlier operation, local-session and restore
success state. This prevents an old result from appearing valid for a different
runtime.

| Source | Responsibility |
| --- | --- |
| `web/src/App.tsx`, `UnifiedOverview.tsx`, `i18n.ts` | Five-step workspace, unified view and bilingual UI |
| `web/src/api/` | Requests, runtime identity, local session, backup receipts and snapshot validation |
| `web/public/Flowmory-Recovery.html` | Self-contained offline file recovery using browser crypto; no gateway or wallet |
| `flowmory/gateway.py` | HTTP API, static frontend delivery and staged restoration |
| `flowmory/` | Workflow/memory runtime, candidate review, publication, evidence, vault and backup modules |
| `adapters/`, `mcp/`, `integrations/` | Tool hooks, MCP servers and companion resources |
| `scripts/demo-product.py`, `scripts/demo-native-session.py` | Isolated review runtime and optional native task launcher |
| `tests/`, `web/tests/`, `examples/sample_project/` | Backend/frontend regressions and synthetic calculator fixture |

The exact operation-to-endpoint map is in [INTEGRATION.md](docs/INTEGRATION.md).

## Install and run the review demo

The documented demo path is macOS-oriented: its isolation and resume checks use
`/private/tmp`. Verification was performed in that environment; a Linux or
Windows review-demo setup is not claimed here.

Prerequisites:

- Python **3.11 or newer**.
- Node.js **22 or newer**, npm, and the `uv` Python package tool.
- GitHub read access to this private repository and network access to install
  packages. Native tool accounts are not needed to start the UI/API demo.

```sh
git clone https://github.com/EthanLau1/Flowmory.git
cd Flowmory

uv venv .venv
uv build --wheel --out-dir .wheels
uv pip install --python .venv/bin/python ".wheels/flowmory-0.1.0-py3-none-any.whl[backup,dev]"

npm --prefix web ci
npm --prefix web run build

.venv/bin/python scripts/demo-product.py --runtime-python .venv/bin/python --review-example
```

Open **http://127.0.0.1:18966**. The terminal prints the isolated project and
manifest paths. Keep that terminal running; Ctrl+C stops the gateway. If the
port is occupied, append `--port 18976` and open the corresponding URL.

The launcher uses the real frontend and backend, with a fictional calculator
project. `--review-example` adds three explicitly **Synthetic** input events;
it does not run an AI or fabricate native success. In **Workflow & memory**,
expand **Collect, review & publish**, choose **Collect this round**, inspect the
one candidate and its three sources, accept or reject it, then choose **Publish
eligible content** and **Preview handoff context**. Accepted workflow content
and observed project facts stay distinct. These controls are bounded to the
isolated example, not an arbitrary personal project manager.

Omit `--review-example` for a fresh empty runtime. Resume with the manifest only;
the example flag cannot be used to overwrite an existing run.

### Backup/restore API compatibility self-check

```sh
.venv/bin/python scripts/review-check.py
```

This uses disposable test keys and real loopback HTTP APIs. Expected output is
PASS for review/publication, signed sessions, encrypted export, rejection of a
wrong recovery code, a tampered package and unapproved activation, then matching
hashes for every restored snapshot file in a second runtime. It needs no wallet
extension or AI account, never prints keys/recovery codes/tokens, and exits
nonzero on failure. It proves local restoration, not native readback or a chain
transaction. This retains coverage of the legacy signed-session API; the normal
UI now uses wallet-free local access. The `[wallet]` install extra remains a
compatibility alias for the same cryptography dependency.

To resume the same isolated data, use the printed manifest path:

```sh
.venv/bin/python scripts/demo-product.py --manifest /private/tmp/REPLACE_WITH_PRINTED_RUN/manifest.json
```

The placeholder must be replaced with the actual printed path. Temporary data
is not an independent backup and may be removed by the operating system.

### Optional frontend development

Keep the gateway running in one terminal. In another, start Vite with the
correct proxy target:

```sh
FLOWMORY_GATEWAY_TARGET=http://127.0.0.1:18966 npm --prefix web run dev
```

Open **http://127.0.0.1:5173**. This project's proxy target defaults to port 8766
in `web/vite.config.ts`; the override above points it to the review launcher on
port 18966. Port 5173 serves the frontend during development; 8766 is the gateway
default, while 18966 and the suggested alternative 18976 separate review runs
from that default. The launcher reports an occupied port rather than selecting
an available port automatically.
`web/.env.example` documents the optional API/proxy settings; no real environment
file is required for the same-origin built demo.

### Optional real Claude Code CLI → Codex App continuation

Use a **fresh empty** manifest, without synthetic events. Authenticate Claude
through its own native flow or existing process-level provider configuration;
the launcher never copies credentials. Create the fresh manifest first:

```sh
.venv/bin/python scripts/demo-product.py --runtime-python .venv/bin/python --prepare-only
```

The native launcher uses that run's isolated Claude profile. A login in the
default profile is not copied. For a Claude subscription, sign into the printed
run's profile using Claude's own flow:

```sh
CLAUDE_CONFIG_DIR=/private/tmp/REPLACE_WITH_PRINTED_RUN/profiles/.claude claude auth login
```

Replace the placeholder with the printed run. Existing process-level provider
credentials can also be used. Then run:

```sh
.venv/bin/python scripts/demo-native-session.py --manifest PATH --tool claude-code --stage start
.venv/bin/python scripts/review-native.py prepare-app --manifest PATH --approve-handoff
```

Replace PATH with the printed manifest. The first command runs Claude on the
fictional calculator, requires its real Stop hook to capture the task handoff,
and independently checks list/empty/negative behavior. A process exit code alone
cannot pass. Read the isolated result before approving the second command.
It publishes the handoff and prepares project instructions and
`FLOWMORY-CONTEXT.md`; generation alone is not consumption evidence.

Open the printed calculator project in **Codex App**, explicitly read those
files, continue the incoming task for generators/Decimal, run tests, and save
`app-result.json` as described by the command. Then run:

```sh
.venv/bin/python scripts/review-native.py verify-app --manifest PATH --result /ABSOLUTE/PROJECT/app-result.json
```

Verification compares the reported task/reference/release/source with the
current context and runs five controller-owned checks. The UI separately shows
explicit continuation report checks and automatic callback status. The report
checker cannot independently authenticate the App session or its context read.
File changes,
context changes and evidence tampering invalidate current success. This is an
explicit project-context route; automatic App startup ingestion is not claimed.
The exact App prompt and result format are in [REVIEW.md](docs/REVIEW.md).

## Encrypted backup and restoration

Local backup, export, staged restoration and independent offline recovery are
free. After installation, these operations require no wallet or internet
connection. Save three items before you need to recover: the exported snapshot,
its recovery code stored separately, and `Flowmory-Recovery.html`.

### Create and export a local backup

1. Open **Local backup** and select **Enable local access**.
2. Initialize the encrypted vault and save its recovery code separately. For an
   existing vault, unlock it with the original recovery code.
3. Select **Create encrypted backup** and wait for the saved receipt, which
   includes the backup ID, snapshot hash and byte size.
4. Select **Download snapshot** and keep a copy outside the original computer.
5. Select **Download offline recovery tool** and save the actual HTML file.

The snapshot is a JSON envelope containing an encrypted Format 3 package, its
identity, byte size and checksum. The recovery code contains the secret needed
to decrypt it. A code without the backup file cannot recreate lost data.

### Restore into Flowmory

1. Start the target Flowmory workspace, open **Restore backup**, and select
   **Enable local access**. Use an empty workspace when possible.
2. Select **Import snapshot**, choose the saved file, and enter its original
   recovery code. You do not need to initialize a new vault first.
3. Select **Prepare & verify restore**. Flowmory decrypts into a staging directory
   and checks the manifest and every file hash before activation.
4. Inspect the result and select **Confirm & activate** to update the target
   workspace. Flowmory revalidates the staged files and preserves the target
   computer's trusted identity, including when importing older snapshots.
5. In **Restored project binding**, select the source project, current local
   directory and tool; preview the exact changes and confirm them before opening
   the AI tool. Old machine receipts do not authorize automatic host writes.
6. After a service restart, renew local access and select the saved restore job.
   Inspect its manual report, native readback and transaction history separately.
   The [restore continuity design](docs/RESTORE-CONTINUITY.md) describes identity,
   provenance and acceptance checks.

Local access uses an expiring session. Vault setup/unlock returns an ephemeral,
session-bound `key_handle`; the UI retains it only for the current access session.
Gateway-issued handles expire with their issuing session, including when the
vault is unlocked near the end of that session. Logout releases all handles
issued to that runtime/session, including earlier repeated unlocks. A daemon
timer removes idle expired entries; key reads and status checks also enforce
expiry. Direct Python unlocks without an authentication session have a one-hour
maximum lifetime. Closing a browser tab alone does not send logout. Cache
removal releases references; it does not guarantee physical erasure of Python
memory or interrupt an operation that already obtained the key.
Activation and native AI-tool consumption remain separate verification states.

### Key protection and interrupted activation

New vaults require native macOS Keychain storage from the `[backup]` dependency
extra. Creation fails clearly if secure storage or exact key readback fails;
there is no plaintext-file fallback. An accessed legacy key-file entry migrates
only after matching Keychain readback; interrupted cleanup retains it for retry.
Other unaccessed entries and older copies are not erased by that migration.

With an explicit valid recovery code, unlocking can use an in-memory-only
session if Keychain is unavailable. The UI labels this `session-only` state;
locking or restarting requires the code again. Staged restoration and the
standalone offline tool can still use the saved code directly. This is not a
cross-platform gateway guarantee: new vault creation on Windows/Linux is not
supported by this storage adapter, Linux gateway acceptance is unverified, and
the activation module's POSIX `fcntl` dependency prevents native Windows gateway
operation. Independent HTML file recovery does not load that Python module.

Activation prepares complete incoming trees, then uses directory renames and a
durable journal. It preserves the target's identity, authentication, local vault
metadata and demo configuration. Exceptions before commit roll back; a killed
process is recovered before the next gateway request or restored-App preparation.
A commit durability error reports an uncertain state, never a false rollback.
Stop other runtime writers/AI hosts during activation: directory swaps are
recoverable, not a globally atomic transaction for uncoordinated processes.
After a restart, let a guarded gateway request or restored-App preparation
complete journal recovery before resuming external hosts.

**Plaintext on disk:** preparation writes decrypted files to
`<runtime-root>/.restore-staging/JOB`; activation prepares another copy in
`.restore-transactions/JOB/incoming` and retains old target data in
`.restore-transactions/JOB/previous`. Active runtime files are also plaintext.
The staging/transaction directories use owner-only `0700` permissions; these
permissions are not encryption and do not protect against the same OS user or
an administrator. Use a private runtime location outside shared/cloud-synced
folders and protect its disk and backups. There is no automatic retention or
secure-erasure policy. Do not blindly delete transaction directories or
`.restore-transaction.json`: interrupted or uncertain activation may need them
to recover. For an abandoned preparation, stop the gateway and other runtime
writers, confirm no activation journal is pending and preserve needed copies
before removing only that job's staging directory. Ordinary deletion does not
guarantee secure erasure or remove filesystem/cloud backup copies.

For the isolated representative review route, activate the snapshot in a fresh
prepared target first, then run:

```sh
.venv/bin/python scripts/review-native.py prepare-restored-app --manifest TARGET_MANIFEST --restore-job-id RESTORE_JOB_ID --source-project-id SOURCE_PROJECT_ID --approve-handoff
```

Use the actual activation job and source task's project identity. The helper
checks the activation audit and restored task/publication hashes, associates the
chosen task with the target project, and preserves original events and release.
Use a fresh Codex App task to explicitly read the generated files and follow the
handoff. Its result must also include `consumed_restore_job_id`; then run the
ordinary `verify-app` command with the target manifest. Project code must be
available separately: it is not restored by the runtime-data snapshot.

### Recover files without Flowmory

1. On the target computer, open the saved `Flowmory-Recovery.html` in a modern
   desktop Chrome or Edge browser. Internet access can remain disconnected.
2. Select the exported snapshot and enter its recovery code.
3. Wait for decryption, archive validation and individual file-hash checks.
4. Download the verified `.tar.gz` archive and extract it into a new folder.

The standalone tool needs no Flowmory installation, server, Python, wallet or
account. It exports ordinary files, including Markdown and JSON that can be
opened in a text editor or migrated to another application. It does not activate
a Flowmory workspace or configure AI tools. Treat the decrypted files as private
data. See the [step-by-step recovery guide](docs/LOCAL-RECOVERY.md#english-quick-guide)
for instructions and failure handling.

### Encryption, backup scope and limits

Format 3 uses **AES-256-GCM** with a random data key; **HKDF** derives the key used
to wrap that data key from the vault root key. The package includes readable
header metadata; encryption protects the archive payload, and the GCM
authentication tags validate the wrapped key and encrypted payload, including
the header used as authenticated data. The exported envelope's SHA-256 checks
encrypted-package consistency; manifest SHA-256 hashes check individual files
after extraction and again before activation. These hashes serve different
stages of verification and do not prove authorship or a blockchain transaction.

Snapshots select files from the runtime's `wiki/`, `projects/`, `state/` and
`raw/` directories. The implementation excludes hidden/temporary files,
symlink files, `state/wallet-auth.json`, `state/user-scope.json`, and recursive
prior backup packages.
This is a runtime-data snapshot, not a whole-machine or arbitrary project-code
backup. The encrypted package import limit is **16 MiB**; the restore JSON HTTP
body limit is **24 MiB**; expanded tar archives are limited to **128 MiB**.
New snapshots allow **19,999 data files**; the offline tool accepts **20,000
archive entries**, including the manifest. Inputs over these limits are rejected
without partial recovery. Changing the source or recovery code invalidates an
already prepared restore.

The `[backup]` and compatibility `[wallet]` extras install `keyring`. New vaults
and ordinary unlocks require successful native macOS Keychain storage and
readback; failures do not create a plaintext root-key file. A valid recovery
code can unlock for the current session when Keychain is unavailable, with an
explicit warning. See the migration and platform limits above. Treat the
runtime directory and recovery code as sensitive: runtime data, staging and
retained previous activation data are not encrypted at rest by this change.
Losing both the recoverable key and recovery code prevents decryption; a wallet
address or chain hash does not replace them.

### Threat boundaries

| Situation | Protection and limit |
| --- | --- |
| Someone obtains only an exported encrypted snapshot | Format 3 encrypts the payload; header metadata remains readable. Keep the recovery code separate: it carries the root key and, with the package, permits decryption. |
| Another local account accesses runtime files | OS permissions provide isolation where correctly configured. Active files and decrypted restore copies are not encrypted by Flowmory. Disk encryption can protect a locked/offline device, not files already accessible to a logged-in user. |
| Malware runs as the same user, or an attacker has administrator/root access or an unlocked session | Out of the protection offered by snapshot encryption: the attacker may read runtime plaintext, process memory or recovery input. Keychain does not make a compromised running host safe. |
| A remote site attempts browser requests to the local gateway | Loopback binding, Host/Origin and cross-site checks, rejected cross-origin preflights, and session checks on vault/backup routes reduce exposure. Loopback is not authentication against native local programs; do not expose the gateway through a public bind or proxy. |
| An encrypted import is damaged, malicious or changed after preparation | GCM authentication, bounded archive/path validation and per-file checks reject invalid content; activation rechecks staged files. These checks do not make imported memory trustworthy or authorize restored host configurations. |
| A process stops during activation | The journal supports recovery by coordinated requests. Other runtime writers/AI hosts must stop; global atomicity, secure erasure and physical power-loss recovery are not established. |

## Live product and illustrative walkthrough

The normal workspace calls the Python API. An optional reference walkthrough
runs in an isolated iframe: its discovery/wallet actions are illustrative and
are not live integration evidence. Its browser-demo JSON format is distinct
from the real Format 3 export and is rejected by the product importer.

Capture controls are hidden by default:

- **Alt+O:** show operator controls.
- **Alt+P:** play the illustrative walkthrough.
- **Alt+R:** open capture controls.

“Download HTML” exports the illustrative reference. Snapshot export downloads
actual encrypted runtime data. Screen recording requires browser permission;
actual recording/export success remains unverified. The included reference
resource contains its presentation assets/audio and is separate from real
memories.

## Tests and measured verification

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider
npm --prefix web test
npm --prefix web run build
```

GitHub Actions runs these backend tests, frontend tests and production build,
then runs the synthetic encrypted backup and recovery self-check on every push
and pull request. It installs the Python dependency set from `uv.lock`, along
with Bun for the OpenCode integration test. The workflow has read-only
repository permissions; it does not publish a Python package to PyPI or deploy
the application. Recovery checks use disposable keys and data in the runner's
temporary directory and do not claim native-host readback or remote-storage
acceptance.

The latest local working-tree checks on **2026-10-17** passed **1,369 Python
tests** (including 18 new key-lifecycle regressions), **108 frontend tests**, the
production build and the 15-file HTTP recovery self-check. The key-cache fix
does not constitute new native-host or real Keychain acceptance; see
[the current verification record](docs/VERIFICATION.md#local-key-cache-lifecycle-and-documentation--2026-10-17).

The earlier clean-source regression run was completed on **2026-10-16** from the
allowlisted source checkout, with a rebuilt wheel and clean frontend
dependencies. The native-host and controlled-app checks below are retained
from their recorded runs; they were not repeated in this regression run.
The Claude/App and restored-App observations below were recorded on
**2026-10-14**, for that revision. They do not certify the 2026-10-16 source or
this local revision's native behavior. The **15-file** HTTP self-check uses its
own synthetic dataset; the **28-file** restored-App run uses the task handoff
dataset. Neither count is a universal snapshot size. Test totals below describe
dated suites, not a change in the contents of one backup.

| Check | Recorded result |
| --- | --- |
| Full Python suite | **1,351 passed**, 17 existing warnings |
| Frontend suite | **108 passed**, 0 failed |
| TypeScript and Vite production build | Passed; existing optional reference chunk exceeds 500 KB |
| Claude CLI → controlled Codex App task | Actual Claude Stop hook + 3 controller checks; fresh App explicit read + 12 native tests + 5 controller checks |
| Restore → fresh controlled App continuation | All **28 portable files** hash-match; original task/release retained; different App task + 15 native tests + 5 controller checks |
| macOS Keychain | Real disposable create/readback/lock/unlock passed; bilingual live UI state inspected; test entry removed |
| Interrupted activation | Actual killed-process recovery, idempotent rollback, uncertain commit and preparation failure regressions passed |
| Independent HTTP backup/restore self-check | Passed; all **15 portable files** hash-match; wrong code/tamper/unapproved activation rejected |
| Local UI backup and restoration | Exported through local access without a wallet, then imported, verified and activated in an independent runtime |
| Earlier standalone offline recovery | Saved HTML opened in a fresh Chrome profile with networking disabled; no wallet or HTTP requests |
| Earlier offline content integrity | All **6 synthetic files** matched their manifest hashes in both the activated runtime and the independently extracted offline archive |
| Rejection and compatibility checks | Wrong codes and tampered packages rejected; stale downloads cleared; legacy foreign-machine identity preserved in staging and replaced by trusted target identity on activation |

These recovery checks used isolated environments on one macOS computer. A second
physical device and Edge/Windows/Linux browser runs remain unverified. Detailed
evidence and acceptance boundaries are in [VERIFICATION.md](docs/VERIFICATION.md).

Earlier review verification recorded on **2026-10-13**:

| Check | Recorded result |
| --- | --- |
| Full Python suite from clean, installed source | **1,103 passed**, 17 existing warnings |
| Frontend suite | **69 passed**, including nested cases |
| TypeScript + Vite production build | Passed |
| Independent wheel installation | Passed |
| Clean source snapshot: npm install/tests/build | Passed |
| Signed HTTP backup/restore self-check | Passed; all 18 restored file hashes match; rejection gates passed |
| Focused native continuation | Real Claude CLI Stop hook + 3 independent checks; controlled Codex App explicit-read task, 21 native tests + 5 independent checks |
| Live browser mechanism review | Collect 3 Synthetic events → inspect/accept 1 candidate → publish → preview |
| Static source privacy review | No real memory, credentials, machine state, logs or symlinks found in selected submission |

These are dated checks, not continuous CI or proof of production deployment.
Clean verification started from the downloaded GitHub snapshot plus the selected
reviewed source changes. SOURCE-MANIFEST.json identifies the verified source. Exact
native/browser boundaries are in [VERIFICATION.md](docs/VERIFICATION.md).

Known limits:

- The recorded npm audit reported **0 vulnerabilities** after removing unused
  Tailwind build dependencies and upgrading to compatible Vite 6.4.4. This
  resolves the earlier 9 development advisories. The optional reference bundle
  still produces a >500 KB build-size warning.
- Each reviewer needs their own Claude CLI and Codex App authentication. The
  observed App route explicitly reads project context, including after restore.
  Automatic instruction loading/callbacks, a new ordinary App project and a
  second physical machine remain unverified.
- Remote encrypted upload, chain anchoring and wallet-based remote recovery are
  planned, not implemented. Configuration and supplied transaction metadata are
  not proof of either remote storage or a verified chain receipt.
- Wallet authorization and encrypted snapshots do not establish a production
  security audit. Key-storage/platform limits and readable snapshot metadata
  are described above. Stop other runtime writers during activation.

## Reviewer scope and provenance

This is a separate private reviewer repository. It includes technical source,
necessary resources, dependency metadata, regression tests and synthetic
fixtures. It excludes the author's real memories, chats, research/business
files, accounts, keys, local configuration, runtime logs, generated caches and
unrelated project history. Local synthetic demo data is generated on run
and is not committed.

[SOURCE-MANIFEST.json](SOURCE-MANIFEST.json) inventories the current Flowmory
source files and their SHA-256 hashes. It makes no claim about another project's
implementation or history.

A private repository URL does not grant access. The owner must give the
organizer's specified GitHub account access according to submission rules; no
reviewer invitation is included in the recorded submission.

Further reading:

- [Reviewer guide](docs/REVIEW.md): source map and disclosure boundaries.
- [Frontend/API integration](docs/INTEGRATION.md): actual endpoints and states.
- [Frontend design](docs/FRONTEND.md): layout and walkthrough boundaries.
- [Local recovery guide](docs/LOCAL-RECOVERY.md#english-quick-guide): backup, staged restoration and independent offline recovery.
- [Verification evidence](docs/VERIFICATION.md): dated tests and limitations.
- [MIT license](LICENSE): preserved source license.
