# Flowmory

**Keep project decisions when you switch AI coding tools.**

You fixed a calculator bug yesterday. Today a different assistant suggests
returning zero when the divisor is zero. What did the project agree to do,
and where can you check?

Flowmory lets you record the rule once, review changes and prepare a local
version for authorized tools. In the [sample calculator](flowmory/resources/calculator.py),
`divide(1, 0)` raises `ValueError`. Below, you’ll record that behavior, check
the saved wording and see what happens when someone proposes a change.

- **Trying the product?** [Run the macOS demo](#review-the-demo-on-macos).
  You need no AI account, editor integration or wallet.
- **Evaluating the project?** [Check the evidence](#what-reviewers-can-verify)
  for human approval, cross-tool handoff and recovery.
- **Reusing a workflow?** [See the deployment example](#reuse-a-workflow-at-the-right-stage).
  Define when the steps apply and how to verify the result.
- **Moving to another machine?** [Choose a backup or transfer](#choose-a-backup-or-transfer).
  A decision export includes private history. A workspace restore needs a full backup.

## What reviewers can verify

| Question | How to check | What the result establishes |
| --- | --- | --- |
| Can a person correct a rule before it reaches another tool? | In the [demo](#review-a-project-decision), preview a conflicting edit, cancel it and reopen the export. | The saved rule should survive cancellation. Check publication separately. |
| Does a repeated observation become a workflow automatically? | Inspect the [synthetic input](flowmory/review_example.py) and [approval steps](#check-workflow-approval). | Three observations should produce one candidate. It should appear as a published workflow only after acceptance and publication. |
| Did another assistant use the rule? | Compare the [context preview](flowmory/demo_workflow.py) with the release ID. | Matching IDs identify the prepared version. The preview sets `host_read_verified` to false. Actual use needs evidence from the receiving tool. |
| Why use Solana? | Trace the [wallet index and encrypted shards](#solana-program). | The design lets the original wallet find a finalized package without the local file. Decryption also needs a recovery code. The 32 KiB limit includes headers. Public Devnet deployment and real Phantom signing remain unverified. |

## Review the demo on macOS

Use Python 3.11+, Node.js 22+, npm and `uv`. If you already have a checkout,
start in its root and skip the first two commands.

```sh
git clone https://github.com/EthanLau1/Flowmory.git
cd Flowmory
npm --prefix web ci
npm --prefix web run build
uv sync --locked --extra backup
.venv/bin/python scripts/demo-product.py --runtime-python .venv/bin/python --review-example
```

Keep the terminal open. It prints the **Project** path, the **Manifest** path
and the **Owner access code file**. This demo uses a temporary workspace
under `/private/tmp`. Use fictional data and leave personal folders disconnected.

1. Open [Flowmory](http://127.0.0.1:18966). Select **Unlock local access**
   in the top bar and enter the code stored in the indicated file.
2. Open **Workflow & memory**. Under **View scope**, switch from
   **Owner overview (all projects)** to the **Project** path printed by the
   terminal. This reveals **Project decisions and transfers**.
3. Follow the exercise below. The three synthetic observations are separate
   inputs for the [workflow check](#check-workflow-approval). They describe
   list handling and do not create the division rule for you.

If the panel is missing, check the local session and selected path first.
If the port is busy, append `--port 18967` to the launch command and use
the URL printed by the script. Stop the server with Ctrl+C. To resume while
the temporary files still exist, run
`.venv/bin/python scripts/demo-product.py --manifest "/path/to/manifest.json"`
with the printed manifest path. Omit `--review-example` when resuming.

## Review a project decision

1. Open **Project decisions and transfers** and fill in the following fields.

   | Field | Value |
   | --- | --- |
   | Decision key | `calculator.divide_by_zero` |
   | Task ID (blank for project) | Leave empty so the rule applies to the project |
   | Status | **Active** |
   | Decision text | `Raise ValueError when the divisor is zero.` |

   Select **Preview change**. Check the project and proposed text, then
   choose **Confirm for this project**. This records a decision. The
   calculator source stays unchanged.

2. Check the publication result. Saving a correction invalidates the previous
   release. The panel then requests a new release. A saved change can still
   be waiting for publication.

   | Result | Next step |
   | --- | --- |
   | Published | Check the export below before starting a fresh AI session. Earlier sessions retain text they already received. |
   | Publication blocked | Check authorization and collection coverage, then choose **Republish workspace**. |
   | Publication unconfirmed | The client waits up to 60 seconds. The gateway may still be working. Refresh and check the release before retrying. |

3. After publication, choose **Preview plaintext export**. Find
   `calculator.divide_by_zero` and the saved `ValueError` rule under **Current**.
   A match under **Event history** alone is insufficient.
   No download is needed.
4. Keep the same key and replace the text with `Return zero.` Choose
   **Preview change**, inspect the proposed replacement and select **Cancel**.
   Open **Preview plaintext export** again. The saved rule should still say
   `Raise ValueError when the divisor is zero.` If it changed, stop before
   sharing the export.

**What happens next?** Publishing updates records on this Mac. To connect
a tool, open **Projects & tool sync**, review the workspace and preview
the proposed configuration before confirming it. Check the receiving tool
in a fresh session. The local preview alone cannot establish delivery.

Use **Pending** for an open question and **Withdraw** to retire a decision.
A task override needs explicit approval and applies only to that task while
the reviewed project decision remains current.

### Transfer a decision to another project

Preview the plaintext export and check its history for sensitive text.
Choose **Markdown** for reading or **JSON** for import. When selecting a
task with a matching project key, include its parent decision. The export
references sources by digest and leaves conversations and permissions behind.

In the destination project, choose **Import project JSON**. Check the target,
missing history, source mapping and conflicts before confirming. The package
digest checks integrity. The receiving owner decides whether the rule applies.

### Check workflow approval

Use a fresh demo started with `--review-example`. Open **Workflow & memory**
and collect the three synthetic observations. Review the proposed workflow
before accepting it. Publish the change, then preview the context for Claude
Code and compare the release ID with the published version. The preview
shows the local context prepared for the tool. It cannot confirm that a
native session received or used it.

The [demo implementation](flowmory/demo_workflow.py) handles collection,
review and publication. The manual division rule is independent of these
three synthetic observations.

[Decision rules](flowmory/decision_state.py) · [Local ledger](flowmory/decision_store.py) · [Projection](flowmory/unified_products.py) · [Export format](flowmory/project_export.py)

## Choose a backup or transfer

| Goal | What to keep | How to open it |
| --- | --- | --- |
| Move decisions to another project | Private plaintext JSON with history. Markdown is for reading. | [Preview the import](#review-a-project-decision) and resolve conflicts before confirming. |
| Recover a workspace offline | [Encrypted local snapshot](#local-backup-and-recovery), separate recovery code and recovery HTML | Open the HTML to extract files, or stage the snapshot in Flowmory for activation. |
| Recover a small Devnet package | Original wallet, matching program configuration and separate recovery code | [Decrypt in Flowmory](#wallet-backup-and-recovery). A full archive enters staging. A selection opens project review only. |

## Wallet backup and recovery

A local export requires you to keep the file. For a small snapshot, Flowmory
can store **the encrypted package itself** in Solana program accounts. The
original wallet can locate finalized backups through its on-chain index even
if the original file is gone. Decryption also requires an independent recovery
code. The AI provider has no role in this recovery path.

The earlier local validator exercise used synthetic data. Devnet can reset.
Keep a separate local export.

The walkthrough is visible without a wallet. Live actions require a compatible
program deployed to Solana Devnet. Set `FLOWMORY_SOLANA_PROGRAM_ID` to its
verified public address before starting the gateway, leave the default Devnet
RPC in place, unlock local access and connect a dedicated Phantom test wallet
with Devnet SOL. Use synthetic data only.

1. **Prepare locally.** Estimate the full snapshot or choose an approved
   project in the wallet panel for a selected backup or import. Review the
   selection by task and key. Save the separate recovery code securely and re-enter
   it. A wallet message signature bound to the network, program, wallet and
   backup ID contributes to the encryption key. Keep the signature private.
   For **Save selected decisions and their history only**, inspect each task,
   its predecessors and the disclosed source digests.
   The pre-encryption size is an estimate of the space needed. The **entire
   encrypted package** must fit in 32 KiB, including headers. Reduce the
   selection or keep a local export if it exceeds the limit.
2. **Review before signing.** Inspect the package size and SHA-256 digest,
   then review transaction fees and account deposit. A message signature
   and an upload transaction serve different purposes. The client supports
   retrying interrupted uploads and canceling unfinished ones.
3. **Finalize on Solana.** The program checks wallet authority, chunk
   completeness, sequence and the digest of the stored bytes before advancing
   the wallet index. The digest establishes byte integrity. It says nothing
   about whether a remembered decision is correct.
4. **Recover.** Inspect the finalized entry’s sequence and manifest digest.
   Use the original wallet and recovery code to verify and decrypt the package
   locally. The latest entry may contain only a selection. Its type is unknown
   until decryption. To restore a workspace, browse older entries until you
   open a full archive. A downloaded retry package also supports file-based
   recovery with the matching wallet, program configuration and code.

**Public on Devnet** · Wallet address, ciphertext, package size, backup ID and
transaction history. **Keep private** · Source text, recovery code, key
derivation signature and decrypted files. Never enter a seed phrase into
Flowmory. Removing a local retry file cannot erase chain history.

[Inspect the storage layout and recovery constraints](#solana-program)

## Migration and rollback boundaries

Keep the previous program and data directory read-only. Preserve the current
ledger, local authorization journal and withdrawal records in a private
recovery copy before any cutover. A portable export carries no access grants.
Review it against the authorized destination. The gateway also accepts an
explicit array of typed source snapshots in the import preview. An incomplete
sequence needs its missing predecessors. No personal LWM directories are
scanned. Cross-product interchange has no end-to-end verification.

During recovery the staged copy must match the local ledger. Flowmory
replays accepted event IDs, retains local restrictions, drops task overrides
and requires new workspace approval. If program rollback cannot enforce
the latest restrictions, keep automatic delivery disabled and the old store
read-only. Never substitute an old ledger for the latest one.

The gateway, scoped search and session bridge check the active release.
Versioned history pages are for inspection. Direct file copies cannot track
later withdrawals. Start a new session after a correction. A prepared receipt
does not establish host consumption or task success.

## Solana program

[Program](solana/flowmory-backup/src/lib.rs) · [Client](web/src/api/web3Backup.ts) · [Gateway](flowmory/web3_backup.py)

<details>
<summary><strong>Account layout and recovery</strong></summary>

A wallet can discover its latest finalized package without keeping a file URL.
The program stores encrypted bytes directly. It receives no recovery code or
key derivation signature.

| Program-derived account | Seeds | Role |
| --- | --- | --- |
| Index | `fm-index`, wallet | Latest finalized ID and sequence tracking |
| Manifest | `fm-backup`, wallet, backup ID | Package length, digest, completion bitmap, sequence and previous finalized ID |
| Shard | `fm-shard`, manifest address, shard number | Up to ten 896-byte chunks of ciphertext |

### Follow one package through the code

- **initialize** reserves a sequence. **write_chunk** records uploaded parts.
  The client can review existing progress before resuming.
- **finalize** checks the expected accounts, completion bitmap and digest
  over the occupied bytes. A stale sequence cannot replace a newer finalized
  backup. The wallet index advances only after the checks succeed.
- **cancel_pending** closes unfinished upload accounts. Finalized packages
  cannot be canceled through this instruction.
- The client walks the previous-ID links, retrieves the selected shards and
  checks the reconstructed package before local recovery. The original wallet
  must reproduce the signing material for the same network and program.
  A recovery code alone cannot unlock it.

### Full and selected backups

The existing account layout carries either payload. The client follows the
same previous-ID chain across both kinds. A finalized sequence identifies an
upload order, not the most recent full snapshot. The authenticated plaintext
starts with the gzip header for a full archive or a versioned
`Flowmory/project-selection/v1` marker for a project export. The gateway
rejects unknown types. The latter goes only to an explicit project review.
Older gzip-only readers cannot unpack a selection. Keep the full recovery
material and use a compatible reader for mixed histories.

The draft is tied to the encrypted bytes and current authorization. Changes
to the decision ledger invalidate a pending upload. Already confirmed chunks
can remain public. The migration has no new live wallet or Devnet evidence.

### Worked example

A hypothetical 12,000-byte encrypted package needs 14 chunks across two
shards. At the 32,768-byte limit a package needs 37 chunks across four shards.
These counts describe storage, not the number of wallet prompts or a fee
quote. Review the client quote before signing.

</details>

## How the local workspace works

**Authorized files → Python collector → versioned local release → scoped reads**

The Python backend deduplicates content, preserves source references and
conflicts, and publishes workflow, memory, and skills together. Collection
reads files without modifying them or executing skills. A scoped read uses one
verified release, includes matching project and task entries, and keeps
unattributed material in the inventory. Consumers can read through the local
HTTP API, Flowmory CLI, or Python.

The [React frontend](web/src/) and [Python gateway](flowmory/gateway.py) share an
origin in production. The gateway serves the compiled frontend from the
checkout or wheel. For frontend development against the demo gateway, run
`FLOWMORY_GATEWAY_TARGET=http://127.0.0.1:18966 npm --prefix web run dev`.

Encrypted snapshots use AES-256-GCM. Markdown and JSON exports are plaintext. New local vaults use macOS Keychain. Wallet backup
derives its encryption key locally using the wallet signature and an
independent recovery code. The Rust program is designed to store the ciphertext in Solana accounts.

### Reuse a workflow at the right stage

Add a section like this to an authorized Markdown source. Keep the trigger
and verification together so the next person knows when to use the workflow
and what evidence to collect.

```markdown
## Workflow: Check a published page

### Trigger
After deploying a web page.

### Phase
Deployment

### Steps
1. Open the published URL.
2. Follow the primary link.

### Verification
Record the URL and confirm that the link opens the intended page.
```

Flowmory uses local English and Chinese keyword matching to prioritize
workflows for the current task. Project scope and required rules still apply.
For Claude Code, preview and apply the optional per-prompt hook to refresh
context as the task changes.

For example, if the page loads but its primary link returns a 404, report
`failed` and include the URL and HTTP status in the evidence. If you only
previewed the workflow, leave the outcome unreported.

A context read alone does not count as a successful run. To report an
outcome, link a project event to the workflow with `workflow_claim_id`,
describe the evidence in `verification`, and set `verification_status` to
`passed` or `failed`. These are reported results, not independent checks.

### Local API

| Task | Endpoint |
| --- | --- |
| Identify the active runtime | `GET /api/runtime/status` |
| List authorized projects and read scoped context | `GET /api/unified/projects`, `GET /api/unified/read` |
| Find claims and view release-bound source text | `POST /api/memory/recall`, `GET /api/source/view` |
| Compare versions and preview rollback | `GET /api/releases/list`, `GET /api/releases/diff`, `POST /api/releases/rollback/preview` |
| Preview or confirm a correction or import | `POST /api/v1/decisions/correct`, `POST /api/v1/decisions/import` |
| Read or export project decisions | `POST /api/v1/decisions/list`, `POST /api/v1/decisions/export` |
| Republish after confirmation | `POST /api/v1/decisions/publish` |
| Preview selected keys before wallet packaging | `POST /api/web3-backup/selection-preview` |
| Authorize local access | `POST /api/auth/local` |
| Create or download encrypted snapshots | `POST /api/backup/create`, `GET /api/backup/download` |
| Verify and activate a restore | `POST /api/restore/prepare`, `POST /api/restore/activate` |

Protected calls use a local Bearer session. For scoped context, submit the
authorized project ID and path together. Source previews use claim and release
IDs. See the [frontend endpoint definitions](web/src/api/endpoints.ts) and
[gateway routes](flowmory/gateway.py) for request details.

## Optional native integration sample

A supported setup can collect authorized Claude Code CLI files and expose the
resulting context for Codex App to read. A project-local read-only Hook is
optional and requires a separate Preview → Apply confirmation and native
trust. A context preview and an installed Hook provide configuration evidence.
Automatic context use in a normal Codex App session requires independent
runtime verification.

## Local backup and recovery

1. In **Local & Solana backup**, unlock local access. Set up or unlock the
   vault, create an encrypted backup, and download the snapshot. Save the
   recovery code separately and keep a copy of
   [Flowmory-Recovery.html](web/public/Flowmory-Recovery.html).
2. To restore in Flowmory, import the snapshot, enter its original recovery
   code, and prepare the restore. Inspect the staged files before confirming
   activation. A new vault is optional. If a project moved, review and confirm
   its directory mapping in the relocation wizard.
3. After activation and authorization, use the restore job ID in the project
   decisions panel to review the recovered project. Its decision records stay
   separate from the live ledger until confirmed. Unknown later withdrawals
   require owner review. The archive stores eligible records in
   `state/decisions-review.json`. Machine-local confirmation keys are excluded.
   During pending publication or incomplete collection, full backups retain
   authorized decision history with unverified active decisions marked for
   review. Selected exports still require current sources. If the review
   state changes before upload, prepare a new wallet draft.
4. To recover offline, open the saved HTML in a modern desktop browser, select
   the snapshot, and enter its recovery code. Download the verified archive
   and extract it into a private folder.

Scheduled backup is opt-in and uses a verified vault and macOS Keychain.
Retention applies to scheduled copies. If activation is interrupted, restart
Flowmory and let it complete recovery before removing staging or transaction
directories.

## Verification and limits

The demo uses synthetic data. Real host delivery and public Devnet recovery remain unverified.
The supported gateway and new-vault setup are macOS scoped. The standalone
recovery page accepts local exports. Wallet packages use the separate wallet
restore path described above.

### Threat boundaries

The gateway is for local use. Export encryption protects the payload. The
active workspace and restored staging files are plaintext, so keep the
runtime outside shared or cloud-synced folders. Devnet ciphertext and wallet
metadata are public, and Devnet can reset. Use synthetic data on Devnet and
keep recovery codes separate from backups.

## Team and license

We are a three-person team who met through this competition and came together
to build Flowmory. Ethan leads product design, whitePeace leads engineering
design, and SlowWalker leads front-end design. We brought these perspectives
together to design and build the project as one team.

[MIT license and third-party notices](LICENSE)
