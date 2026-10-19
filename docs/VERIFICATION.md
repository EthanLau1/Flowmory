# Flowmory verification

## Restore continuity P0/P1 — 2026-10-19

The review branch implements the six contracts in
[RESTORE-CONTINUITY.md](RESTORE-CONTINUITY.md): shared runtime transactions,
approved project identity, path-independent history, durable restore jobs and
readback evidence, complete handoff fields, and separate Hook setup/trust/
callback guidance. Existing workspace styling, model-free organization and
wallet-free local recovery are retained.

Follow-up review of the tree based on `6ffeeef` reproduced four failing checks
before repair: a missing approved project page could select another derived
identity; assistant-report conversion dropped a continuation reference; an
invalid reference type was accepted; and companion instructions omitted the
reference field. The fix preserves approved identity even without a generated
page and carries bounded, sanitized references through native adapters. The
checked-in OpenCode resource and generated plugin are tested for equality.
The Hook guidance now points to the installer's actual configuration paths and
file-state output, rather than the separate project-binding status.

| Check | Result |
| --- | --- |
| Final full Python suite | **1,405 passed**, 17 existing warning emissions |
| Context, native report, companion and OpenCode focused checks | **48 passed** |
| Frontend suite | **111 passed**, 0 failed |
| TypeScript check and Vite production build | Passed; existing optional reference chunk >500 kB warning |
| Synthetic HTTP backup/recovery self-check | Passed; all **15 portable files** hash-match; wrong key, tampering and unapproved activation rejected |
| Changed Python files and source diff | Ruff and `git diff --check` passed |

Commands are the five commands in RESTORE-CONTINUITY.md. The focused backend
command selects `test_context.py`, `test_host_repairs.py`,
`test_ide_companion.py` and `test_opencode_integration_contract.py`. Full-repository
Ruff additionally reports the unchanged semicolon at `test_app_review.py:65`
(`E702`); it is outside this repair. Runtime tests use disposable directories
and synthetic credentials. HTTP checks require permitted local loopback access.

The actual browser recovery flow in this task used a synthetic encrypted
snapshot: import, activation, source-to-directory binding preview/application,
service restart and job/binding rehydration. The latest production build was
reopened to inspect the corrected bilingual Hook instructions. Browser access
and the self-check do not invoke an organization model.

Native readback tests exercise recorded callback matching with synthetic
trusted-host inputs. They establish the server contract, not actual native
Hook approval, a new real-host callback, model context consumption or task
completion. The historical Claude CLI → Codex App observations below were not
rerun for this revision. Automatic App loading, a second physical device,
Linux/Windows gateway acceptance, remote storage and chain transactions remain
outside this acceptance. Read hosted CI at the current PR head separately;
local test success does not substitute for its result.

## Local key-cache lifecycle and documentation — 2026-10-17

Checks ran against the local working tree based on `c160e14c`, using synthetic
credentials, disposable runtime directories and the existing Python/frontend
dependencies. This was not a clean-clone reinstall or a new native acceptance.

Before the fix, six regressions failed: local and wallet logout left earlier
unlocks cached, authentication expiry left keys cached, idle expiry did not
evict keys, and unlocking near session expiry did not bound cache lifetime.
Two existing lock/isolation controls passed. Independent patch review then
identified two more paths: wallet auth-store read/write errors skipped cleanup,
and time spent waiting for the key lock extended the calculated lifetime. Both
were reproduced with failing tests before being corrected.

Gateway-created key handles now carry the issuing runtime/token association
and expire no later than its original session deadline. Logout clears all of
that session's handles, including repeated unlocks; wallet persistence failures
still return an error but release cached keys. A single daemon timer evicts
idle expired entries, and reads/status also check expiry. Direct Python calls
preserve their existing call forms and have a one-hour maximum cache lifetime. Existing
wallet-principal checks, Format 3 bytes and legacy signing endpoints are retained.
Other valid sessions, including a second token for the same wallet, keep their
own keys. Cache eviction drops references; it does not establish secure memory
zeroization or cancellation of operations already holding a key.

The new `tests/test_key_lifecycle.py` contains **18 passing cases**, covering
these triggers, actual loopback HTTP logout, session-only recovery, direct-call
compatibility, wrong-workspace rejection and same-wallet token isolation.
Expiry checks use controlled clock advances and short real idle timers rather
than waiting an hour or accessing the user's Keychain. The backend total is
**18 higher** than the 2026-10-16 baseline because of these added cases.

| Check | Result |
| --- | --- |
| Final full Python suite | **1,369 passed**, 17 existing warning emissions |
| Lifecycle, key storage, backup keys, local backup and session regressions | **89 passed** |
| Frontend suite | **108 passed**, 0 failed |
| TypeScript and Vite production build | Passed; existing optional reference chunk >500 kB warning |
| Independent HTTP backup/recovery self-check | Passed; **15 portable files** hash-match; wrong code, tampering and unapproved activation rejected |
| Static and documentation checks | Fatal/undefined-name and unused-import Ruff checks, local links/anchors, code fences and `git diff --check` passed |
| Source manifest | **315 allowlisted files**; existing paths plus the new lifecycle test, SHA-256 hashes refreshed for this local revision |

Commands: `.venv/bin/python -m pytest -q -p no:cacheprovider`,
`npm --prefix web test`, `npm --prefix web run build`, and
`.venv/bin/python scripts/review-check.py --base-dir /private/tmp`.
The focused command selects `test_key_lifecycle.py`, `test_key_store_security.py`,
`test_backup_keys.py`, `test_local_backup.py` and `test_two_entry_gateway.py`.
The first restricted focused run could not bind HTTP sockets; permitted local
loopback execution passed without skipping those tests.

The README, integration guide and recovery guide now clarify platform limits,
file persistence and MCP/tool boundaries, plaintext staging/old-data retention,
threat boundaries, checksum roles and dated native evidence. The Mermaid diagram
was checked as source but not rendered in a documentation viewer. Claude CLI →
Codex App, restored-App continuation, real Keychain, independent browser offline
recovery and Windows/Linux acceptance were not rerun. Their historical results
below do not certify this revision. No dependency, backup format or compatibility
endpoint was removed. At the time of this record, these changes were still
local and had not been committed or pushed.

## Latest clean-source regression and CI rehearsal — 2026-10-16

The allowlisted source manifest was applied to a clean clone of the private
Flowmory repository. A wheel was built and installed with its `backup` and
`dev` dependencies exported from the committed `uv.lock`; frontend dependencies
were installed with `npm ci`, and Bun was available for the OpenCode integration
test. These checks are defined in `.github/workflows/ci.yml` for pushes, pull
requests and manual runs. The workflow grants only read access to the repository
and contains no deployment or PyPI publishing step.

| Check | Result |
| --- | --- |
| Python backend suite | **1,351 passed**, 17 existing warning emissions |
| Frontend suite | **108 passed**, 0 failed |
| TypeScript and Vite production build | Passed; the optional reference chunk still exceeds 500 kB |
| Synthetic HTTP backup and recovery self-check | Passed; all **15 portable files** hash-match; wrong code, tampering and unapproved activation are rejected |
| Source manifest | **314 files**, all SHA-256 hashes verified |

This is a local clean-clone rehearsal of the workflow. GitHub's hosted Actions
result is reported separately after the workflow runs. The recovery check uses
disposable keys, synthetic data and local HTTP servers; it does not prove
native-host readback, remote storage or blockchain acceptance. The recorded
controlled-app and Keychain acceptance below was not repeated in this run.

## Model-free organization quality — 2026-10-14

This source revision implements **strictly model-free organization**. Organization has no model
opt-in: legacy API/CLI dispatch methods reject requests before transport, the
cycle no longer seeds or schedules model analysis, and the generated legacy
MiniMax chat helper also refuses model requests. Historical candidate data and
source files are retained. Deterministic promotion revalidation remains in the
rule cycle, independently of the retired analysis scheduler.

The evaluator and its expected results were frozen before product edits:

- Fixture: `tests/fixtures/organization-quality.json`, SHA-256
  `f5e288664dcfcfc76c77607253966ee14b722df58532de5c60ce1358e210dc0d`.
- Scorer: `scripts/evaluate-organization.py`, SHA-256
  `aa026590bbc2c97cd5970fb8b4bab8106fdd4a6f51b2a3fb83dfe02437efbfd7`.
- 128 curated synthetic scenarios; 64 development and 64 internally reserved.
  Expected facts, states and source sets are authored separately from product
  normalization. Empty/unknown output, preserving all duplicates, returning all
  sources, and producing unclassified records cannot satisfy complete scenarios.
- Five scorer self-tests include deliberate incorrect outputs. A second run of the
  frozen scorer against the pre-edit technical-source snapshot reproduced the
  complete before report byte-for-byte. No model judge or real user data is used.

| Fixed scenario family | Before | After |
| --- | ---: | ---: |
| Short rules | 0/16 | 16/16 |
| Identifiers and duplicate handling | 11/16 | 16/16 |
| Compatible facts and contradictions | 10/16 | 16/16 |
| Scope and version handling | 14/16 | 16/16 |
| Complete durable content | 0/16 | 16/16 |
| Automatic observed workflows, including publication | 0/16 | 16/16 |
| Relevant recall and no-answer behavior | 9/16 | 16/16 |
| Model prohibition despite legacy settings | 6/16 | 16/16 |
| **All scenarios / all independent assertions** | **50/128; 309/480** | **128/128; 480/480** |

| Additional quality count in the fixed corpus | Before | After |
| --- | ---: | ---: |
| Relevant returned sources / all returned sources | 12/20 (60%) | 12/12 (100%) |
| Target sources found / target sources | 12/12 | 12/12 |
| Correct no-answer cases | 1/5 | 5/5 |
| Published groups combining incompatible source identities | 6 | 0 |
| Required tail conditions preserved | 0/16 | 16/16 |
| Correct automatic workflow records, also published | 0/16 | 16/16 |
| Attempts to reach model transport (blocked by test replacements) | 10 | 0 |

The first post-fix reserved-set run was 63/64 (overall 127/128): `when offline`
and `when online` were incorrectly conflated. Its report was retained, then
independent regressions for both `when` and `if` were added before fixing that
condition-handling defect. This internal split has overlapping rule themes and
some repeated source text; it is **not an external or statistically independent
blind evaluation**. Final 128/128 is correctness on these scenarios, not a
real-world accuracy estimate, and is not a claim that every proposed initial
quality target has been comprehensively measured.

Independent review and additional regressions also checked cases outside the
fixed corpus: collection-valued attributes, different feature flags, secrets in
explicit steps, immediate source withdrawal, colliding foreign-owner event IDs,
source-path binding, and safe content exceeding 16 KiB through real ingestion
and publication. Routine observed records are rebuilt from the release's live,
admitted sources; they do not require acceptance or invent step order. Only
source-provided ordered steps become a chain. Disagreeing source orders and
their evidence IDs remain separate. The React details show automatic records,
their categories and source IDs, with an observed-record count.

Local ingestion retains complete sanitized source fields; it no longer treats a
display limit as a fact boundary. The complete privacy scan still blocks known
secret patterns, including tail text and explicit steps. Context and handoff
previews remain bounded and indicate omission or point to complete source events.
Native collectors intentionally remain bounded: last 131072 input bytes / 160
records / latest turn, last eight tool observations, and 14 KiB per cleaned
observation. Oversized observations retain both ends and explicitly mark the
omitted middle; input-window and observation-count limits are disclosed.
Source transcripts are not modified or copied wholesale. Incomplete capture
remains useful evidence but cannot receive `complete` recall coverage.

Older tests expecting successful model dispatch were replaced with rejection,
zero-transport and unchanged-file contracts; no skip/xfail or runtime bypass was
introduced. Pure data validation, historical candidates and derived-approval
revocation tests remain. Workflow integration fixtures that test ordered plans
now supply explicit source steps instead of relying on invented order.

Final checks on this revision:

| Check | Result |
| --- | --- |
| Full Python regression, with isolated loopback HTTP services | **1248 passed**; 17 existing warning emissions |
| Focused organization/scorer/privacy/source/model-boundary regressions | **70 passed** |
| React tests, including observed-record rendering and count contracts | **95 passed**, no skips |
| TypeScript + Vite production build | Passed; existing optional reference bundle exceeds 500 kB |
| Fatal/undefined-name and unused-import Ruff checks on changed Python source | Passed |
| Independent review reprobes | All four reported source/privacy/withdrawal/owner-collision probes pass after fixes |
| Browser rendering and interactions | Installed Chrome through regular Playwright; English desktop 1440×1050 and Chinese mobile 390×844, record counts/categories/source IDs, expand/collapse and scrolling; no app console errors or horizontal mobile overflow |

The first restricted full-suite attempt could not bind loopback sockets or use
the default uv cache. Final checks used permitted local-loopback test execution
and a temporary uv cache; these environment failures were not converted to skips.

Reproduce the fixed quality report and check its actual result:

```sh
.venv/bin/python scripts/evaluate-organization.py --output /tmp/flowmory-organization-quality.json
.venv/bin/python -c 'import json; r=json.load(open("/tmp/flowmory-organization-quality.json")); assert r["cases_passed"] == r["cases_total"] == 128'
.venv/bin/python -m pytest -q -p no:cacheprovider
cd web
npm test
npm run build
```

The evaluator generates a report even for failures; its exit code alone is not
a quality gate. Before/first-after/final machine-readable reports are kept in
local-only records. Real installed-host readback, unattended installed-runtime
scheduling, large real-user datasets, throughput at production scale and
cross-device acceptance have not been rerun for this revision. Browser checks
use synthetic API responses to verify record rendering, not real host execution.
`SOURCE-MANIFEST.json` identifies this reviewed source tree. Source publication
does not establish deployment to the installed runtime or fresh native-host acceptance.

## Continuity, Keychain and interruption handling — 2026-10-14

This revision reuses the existing native handoff, publication, recovery-code and
snapshot implementations. It adds approved restored-project context preparation,
native macOS Keychain enforcement, and a journal around activation. Format 3,
KDF/AAD and recovery-code wire constants are unchanged.

The actual Claude CLI process used the existing provider configuration and
produced a matching task/reference with a real Stop-hook event. Three independent
controller checks passed. A fresh controlled Codex App coordination task
explicitly read the generated project context, continued the task and passed
12 meaningful native tests plus five independent controller checks.

The source was then exported through wallet-free local access, imported and
explicitly activated in a second isolated runtime. All **28 portable snapshot
files** retained their manifest hashes. Target authentication, scope, vault
metadata and demo configuration stayed target-local; no source machine's tool
binding was automatically activated. Project source was supplied separately;
runtime-data snapshots do not restore arbitrary project code.

After `prepare-restored-app`, another fresh controlled App task explicitly read
the restored handoff/publication and activation job, continued the task, and
passed **15 native tests**. Verification checked the original task/reference/
release/source, the approved restore job and a different session locator, then
ran **five independent code checks**. Original source event paths and evidence
bytes were preserved; the existing context builder handles the approved target
project alias. No synthetic native success event was substituted.

Actual native macOS Keychain create/readback/lock/unlock passed with a disposable
test entry, which was removed. The production UI displayed the Keychain state
in English and Chinese on an isolated runtime without page exceptions. Ordinary
unit tests use an explicit synthetic key backend; they do not inspect user keys.
Regressions cover backend failure without plaintext fallback, bounded legacy
migration and session-only recovery-code unlock.

Interruption tests include actual subprocess termination after directory swaps
and after the activation receipt but before commit. The next gateway request or
App preparation rolls back idempotently. A commit-marker replacement followed
by a durability error reports uncertainty, retains original data and does not
falsely claim rollback. Preparation copy failures preserve the active runtime;
temporary journal files cannot follow a fixed-name symlink outside the root.

Gateway requests and review helpers serialize on the root directory. Other
independent AI hosts/runtime writers must be stopped during activation. These
checks prove process-restart recovery on one macOS machine, not physical power
loss, every filesystem or global atomicity for unrelated writers. Prepared
in-memory restore jobs must be prepared again after a gateway restart. Previous
activation data and staged decrypted content remain sensitive plaintext runtime
data; this revision does not implement secure erasure or runtime-at-rest encryption.

The observed App runs are explicit reads in controlled App coordination tasks.
`app_result_verified` records report/code checks. Automated
`app_context_verified`, `native_callback_verified` and `readback_verified` stay
false. Ordinary new App project auto-loading, automatic callbacks, a second
physical device and Windows/Linux key storage remain unverified. Remote encrypted
upload, chain transaction submission/verification
and wallet-based remote backup discovery are planned, not implemented in this
package. Source/data reports and a session locator are not cryptographic App
attestation.

Final verification rebuilt and non-editably installed the wheel in the clean
allowlisted checkout. Import outside source resolved to site-packages. Results:

| Check | Observed result |
| --- | --- |
| Full clean Python suite | **1,179 passed**, 17 existing warnings |
| Full clean frontend suite | **91 passed**, 0 failed |
| TypeScript/Vite production build | Passed; existing optional reference >500 KB warning retained |
| Independent HTTP review/restore self-check | Exit 0; all **15 portable snapshot files** hash-match; wrong code, tampering and unapproved activation rejected |
| Final independent source review | Read-only review of activation, Keychain and App evidence paths found no new actionable defect within that scope |

The source inventory is `SOURCE-MANIFEST.json`. These are dated checks, not
continuous CI, a production security audit or verification of every AI client.

## Free local recovery — 2026-10-14

This earlier revision added wallet-free backup/restore and a self-contained
offline recovery HTML. Remote backup, billing and chain work were excluded.

Verification used an allowlisted source copy in a new temporary directory,
a fresh Python 3.12 virtual environment, a built wheel installed non-editably
with `[backup,dev]`, and `npm ci`. No original environment, personal runtime,
wallet or credentials were copied. HTTP test servers imported the installed
package from site-packages while running outside the source directory.

| Check | Observed result |
| --- | --- |
| Full clean backend suite | 1,130 passed; 17 existing deprecation warnings |
| Full clean frontend suite | 90 passed, 0 failed; includes 19 independent recovery tests using real Python-encrypted fixtures |
| TypeScript and Vite 6.4.4 production build | Passed; existing optional reference chunk retains its >500 KB warning |
| Real production UI on isolated loopback runtimes | Enable local access, initialize/unlock vault, export snapshot and download HTML; import, verify and explicitly activate in a separate runtime |
| Independent offline recovery | Saved HTML opened through `file://` in a fresh Chrome 155 profile with browser networking disabled; only HTML, synthetic snapshot and separately saved code copied into a new folder |
| Data integrity | All 6 synthetic snapshot files, including a long Unicode path, match their manifest SHA-256 hashes in both the activated runtime and the independently extracted offline archive |
| Failure handling | Wrong code and tampered package yield no offline download; wrong code blocks activation; changing input revokes the previous download; successful restore clears displayed/input recovery codes |
| Authorization and hostile input | Tests cover loopback/origin/root/session boundaries, expiration/logout, key/job ownership, unsafe archive paths, links, duplicate/case-conflicting paths, manifest/hash mismatch and size/count limits |
| Cross-device identity | Synthetic legacy snapshot with a foreign UID/owner validates unchanged in staging; activation preserves or creates the target's trusted identity; status, unlock and another backup succeed |
| Browser rendering and requests | English desktop and Chinese 390-pixel layouts inspected; recovery captions no longer overlay instructions; zero wallet-auth requests, zero external requests, zero offline HTTP requests and zero page exceptions; one expected HTTP 400 console entry from the deliberate wrong-code test |

Reproduce after the README installation:

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider
npm --prefix web test
npm --prefix web run build
```

Manual acceptance follows [LOCAL-RECOVERY.md](LOCAL-RECOVERY.md): export from an
isolated source, import into an empty target, then recover again from only the
saved three items with internet disconnected and compare every manifest hash.
New snapshots exclude machine authentication and user-scope markers. Legacy
snapshots are checked in full before activation preserves the target identity.

This proves isolated environments and an offline browser on the same macOS
machine, not a second physical device or an Edge/Windows/Linux browser run.
Independent recovery produces ordinary `.tar.gz` files; it does not install or
activate Flowmory. Native AI-tool readback was a separate, unverified gate for
that earlier revision; the later controlled restored-App route is documented above.
Format 3 and recovery-code wire constants are unchanged. Limits: 16 MiB encrypted
package, 24 MiB JSON, 128 MiB expanded tar, 19,999 new data files and 20,000 offline
archive entries including the manifest. Oversized inputs fail without partial
recovery.

## Earlier review revision — 2026-10-13

Verification started from the private GitHub
snapshot `7a9a009c2da61b959356fe8b92afc44d9f0bd250`, then copied only the selected
local technical source changes into a fresh temporary checkout. The final source
inventory is SOURCE-MANIFEST.json. No existing virtual environment, node_modules,
compiled frontend, personal runtime or credentials were copied.

| Check | Observed result |
| --- | --- |
| Fresh Python environment, wheel build, non-editable wallet/dev install | Passed; import outside source resolves to installed site-packages; CLI help exits 0 |
| Full backend suite in the clean copy | 1,103 passed, 17 existing deprecation warnings |
| npm ci, full frontend suite | Passed; 69 passed, 0 failed |
| TypeScript/Vite production build | Passed; optional reference chunk retains the >500 KB warning |
| Final Vite 6 development entry/proxy | Root page and /api/runtime/status served; proxy identity matches the isolated gateway |
| Independent review/backup/restore self-check | Exit 0; signed sessions in two runtimes, actual Format 3 export/import/approved activation; all 18 restored files hash-match |
| Negative recovery gates | Wrong recovery code, authenticated package tamper and activation without approval all rejected; destination unchanged before approval |
| Claude Code CLI | Actual native process exit 0, matching task/reference, real Stop-hook handoff; 3 controller-owned calculator checks passed |
| Codex App controlled coordination task | Explicitly read generated project AGENTS.md/context, continued the same task, modified calculator documentation/tests; 21 native tests passed, exit 0 |
| App result verification | Current task/reference/release/source matched; 5 independent calculator checks passed; native callback/readback remain false |
| Real in-app browser against clean gateway | Meaningful page/title; no framework overlay or console errors; collect 3 Synthetic inputs, inspect 1 candidate/3 sources, accept, publish and preview |
| Rendered status and language | Published process count, App report/callback distinction and Claude historical completion inspected; Chinese toggle preserved publication; default narrow viewport and 1280×900 desktop checked |

Commands used from the clean source after the README install:

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider
npm --prefix web test
npm --prefix web run build
.venv/bin/python scripts/review-check.py
.venv/bin/python scripts/demo-product.py --runtime-python .venv/bin/python --review-example
.venv/bin/python scripts/demo-native-session.py --manifest PATH --tool claude-code --stage start
.venv/bin/python scripts/review-native.py prepare-app --manifest PATH --approve-handoff
# Explicit Codex App continuation using the prompt in docs/REVIEW.md
.venv/bin/python scripts/review-native.py verify-app --manifest PATH --result /ABSOLUTE/PROJECT/app-result.json
```

The build/test environment used a temporary UV_CACHE_DIR and npm cache. A
preliminary run against the author's older environment failed installed-package
subprocess checks/cache access; rebuilding and non-editably installing the
independent package resolved those environment failures without weakening tests.
New regressions also cover preflight rejection without publication/file writes,
status/proof tampering, stale historical results and the App/CLI registry split.
An independent read-only review reproduced the preflight/history defects and
verified their fixes. A second independently installed source copy also passed
the full 1,103 Python /69 frontend tests and build.

## Evidence boundaries

- Synthetic review inputs are visibly labeled. Their reported assertions are
  not native tests; no host success is seeded. Accepted processes retain source
  identifiers, scope, exceptions and verification requirements.
- The actual App run was a controlled Codex App coordination subtask with an
  explicit file read. The CLI checker only verifies submitted report values and
  code behavior. Its session locator is not a cryptographic App attestation.
  This does not verify automatic ingestion in a newly opened App project.
- App records use app_result_verified for report/code checks. Automated App read,
  callback and restored-memory readback flags stay false despite the explicit
  reviewer-observed App runs above. Code/context changes
  invalidate current success while valid historical completion remains visible.
- Snapshot activation requires approval and staged-content revalidation. Manual
  marker/session/receipt reports leave the restore job awaiting_host_readback;
  they cannot establish native consumption.
- Test signing keys are disposable and excluded from source. This proves signed
  loopback API behavior, not an actual browser wallet extension journey or a
  production security audit.
- Remote encrypted upload, chain transaction submission and chain receipt
  verification are not implemented. A configuration file, local attestation or
  supplied transaction hash does not provide remote storage, anchoring or
  remote recovery.
- The optional reference walkthrough is illustrative and isolated from live
  APIs; its JSON is rejected as a real Format 3 snapshot.
- Browser checks cover the reviewed journey and two widths, not exhaustive
  visual fidelity, every browser, recording permission/export or every tool.
- New vaults/ordinary unlocks require native macOS Keychain readback. There is
  no plaintext root-key fallback. Accessed legacy entries migrate only after
  readback; historical copies and unaccessed entries are not automatically erased.
  README explains session-only unlock and runtime/recovery-code sensitivity.

## Dependency audit and source

The initial official npm-registry audit reported 9 development advisories
(6 high, 3 moderate). The final official audit reports 0 across all dependencies.
The bounded fix removes unused Tailwind dependencies/plugin and upgrades Vite
from 5 to 6.4.4, within the existing React plugin's peer range and Node 22
requirement. PostCSS/Autoprefixer and hand-written CSS remain. Independent
experiments and the final clean npm install/test/build passed. The only compiled
CSS differences are five whitespace removals before media conditions; no rule
or value was removed. The optional reference chunk build warning remains.

The selected source contains technical code/resources, license notices and
synthetic fixtures. It excludes real memories, research/business documents,
accounts, keys, host configuration, databases, runtime logs, symlinks and caches.
The repository stays private. No reviewer access invitation was performed.

The earlier independent naming revision passed 1,087 Python/63 frontend tests.
Its two-direction encrypted snapshot compatibility and immutable key-derivation
bytes remain preserved. Earlier counts are historical; the latest revision is
documented at the top of this file and in README.
