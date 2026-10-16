# Flowmory frontend specification — verified 2026-10-13

Reference: the user-supplied Flowmory.html, refreshed after its recording controls were moved out of the product UI. SHA-256: `03a851c47ad1b658be0d220ff470d183412fa091363c7692ef1bde45522485e8`. Reference HTML is a design/data source; its script is only used in an explicitly illustrative walkthrough.

The active path remains `web/src/main.tsx → App.tsx → /api → flowmory/gateway.py`. The API controller is retained and the JSX/CSS is rebuilt around the reference. No new package is required.

| Reference element | Implementation and acceptance |
| --- | --- |
| Shell and sidebar | 1260 px maximum width, 225 px sidebar, 585 px stage (610 px at >=1400 px), exact dotted background, system and mono typography |
| Five steps | Same order, bilingual labels via the top-right language toggle, selected black nav, same titles and header badges |
| Discovery | Initial empty state → explicit Scan → actual discovered tools; integration proof remains separate |
| Manual registration | App/path input → resolve → record registration; recognized/adapter-required status; writing config still requires preview and hash-only confirmation |
| Unified cards | Two 145 px rings and source/scope details; counts and content use actual publication; empty/unavailable stays explicit |
| Wallet and backup | Real signed wallet session → vault setup/unlock → retained handle → encrypted Format 3 snapshot → authenticated JSON envelope download |
| Restore | Import or saved backup → enter code → decrypt/verify to unique staging → explicit approval/activation; changes to source/code revoke preparation |
| Capture controls | Hidden by default; Alt+O opens, Alt+P plays, Alt+R opens recording mode; HTML export preserves the supplied reference |
| Small screens | Reference <=850 px horizontal navigation and one-column cards; wrap live error messages and long IDs; reduced-motion support |

Intentional data/safety adaptations: the live interface shows actual service and wallet state; illustrative seed tools, counts and simulated wallet state are confined to presentation mode. Existing configuration previews, human review and native provenance are available through disclosures. Real restore activation says native readback is pending. The browser demo and Format 3 snapshots are deliberately not imported into each other's formats.

Review found and fixed: the old UI discarded the unlock key handle, omitted vault_id, expected an asynchronous create job when the server returned a completed record, and could show success without a final record. Download/import now use the existing authenticated gateway; prepared restores are identity-bound, unique and checked again before activation. A supplied recovery code takes precedence over an old vault handle; wallet changes clear the selected snapshot.

Verification: see VERIFICATION.md. The current revision was exercised in the
Codex in-app browser against the real clean-installed gateway: collection,
candidate acceptance, publication and context preview. A published process
without one shared step chain is counted as a process, rather than showing a
misleading zero-step empty state. Broad visual fidelity, other browsers and
actual recording remain separate acceptance.

Native cards distinguish reported continuation values plus independent code
checks from automatic App callbacks and native context-use proof. Historical
completion stays visible after a later version change invalidates current tests.
Empty restore tool binding displays none, and encryption wording applies to
runtime snapshots.

Language toggle: the top-right globe/中文/EN control switches all five live workspace steps and disclosure panels, remembers the preference, and preserves current step/input/runtime state. New sessions default to English when no preference is saved. The supplied illustrative HTML reference is retained as supplied.
