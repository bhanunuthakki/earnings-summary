# Definitions

**Scope:** project
**Owner:** earnings-summary
**Inherits:** the harness-loaded global `DEFINITIONS.md`; no host-specific path is authoritative.

Canonical terminology for this project. Use these terms verbatim at durable
boundaries: code and schema identifiers, APIs, persisted state, canonical UI and
instruction contracts, and shipped operational documentation. Exploration may use
clearly marked provisional wording; define or reconcile a term here (or in the
inherited global vocabulary) before it crosses one of those durable boundaries.

## Logical Idempotency Key

**Definition.** The stable business identity of the effect a directive intends to
produce. Repeating an authorized operation with the same Logical Idempotency Key
must not create a second logical deliverable or duplicate state transition.
**Not to be confused with.** Content Identity, which identifies exact bytes;
Observation Version, which distinguishes source states over time; or Attempt
Identity, which identifies one execution and therefore changes on retry.

## Content Identity

**Definition.** A digest, normally SHA-256, of exact artifact bytes or canonicalized
content. Equal Content Identity proves equal content, not equal business purpose or
source observation time.
**Not to be confused with.** A Logical Idempotency Key. Different bytes may be new
versions of the same logical deliverable; identical bytes may be observed by
different attempts.

## Observation Version

**Definition.** The append-only identity of what a source exposed at a particular
source or knowledge time. A changed upstream payload creates a new Observation
Version even when its Logical Idempotency Key is unchanged.
**Not to be confused with.** Fetch time alone. Preserve the source timestamp or
filing identity when available, the fetched-at knowledge time, and Content Identity.

## Attempt Identity

**Definition.** The unique identity of one execution attempt, including retries.
Attempt Identity supports logs, checkpoints, cost attribution, and failure recovery;
it must never be used as the Logical Idempotency Key because it changes on every run.

## Filing Regime

**Definition.** The SEC framework governing an issuer's periodic reports:
- `10-K`: domestic filers (annual 10-K, quarterly 10-Q, current 8-K).
- `20-F`: Foreign Private Issuers (annual 20-F; interim releases furnished on 6-K).
- `40-F`: Canadian MJDS filers (annual 40-F; interim reports on 6-K).
- `none`: no direct EDGAR reporting obligation.

**Contract.** Interim quarters for `20-F` and `40-F` issuers come from 6-K exhibits, never
from assumed 10-Q XBRL. An unresolved regime is not the known `none` regime.

## Foreign Private Issuer (FPI)

**Definition.** An SEC-registered non-US entity that qualifies under Exchange Act Rule 3b-4 to file annual reports on Form 20-F and furnish quarterly/interim financial statements, press releases, and material updates on Form 6-K instead of domestic 10-Q/10-K/8-K forms.

**Contract.** FPIs do not publish structured XBRL in the SEC `/api/xbrl/companyfacts/` endpoint for quarterly 6-Ks. The kernel reads an FPI's quarterly figures from its 6-K earnings-release exhibits, with each fact's source document and locator.

## Interim Filing Obligation

**Definition.** The expected quarterly or half-yearly SEC filing type derived from an
issuer's Filing Regime: Form 10-Q for `10-K` filers, and a Form 6-K earnings release or
financial-statements exhibit for `20-F` and `40-F` filers.

## Owner actions

These are the owner-facing verbs that change durable state in the kernel reader or CLI. A
label names the consequence, not merely the gesture: prefer **Confirmed — decision recorded**
over **Done** or **Saved**. Every write is an owner action (a same-origin POST on the
loopback reader, or a CLI verb). A failed action leaves the item in place and says why.

### Confirm / Correct / Dismiss (decision drafts)

**Mutates.** `confirm` writes the decision from the parsed draft and supersedes the draft;
`correct` does the same with the owner's changed fields; `dismiss` archives the draft. Only
confirm and correct make a decision. A note draft left 72 hours expires (archived). A
detected tracker trade is kept at once and never put to the owner.
**Reversibility.** Append-only: a later correction is a new decision row, never a rewrite.
**Lives in.** `src/kernel/drafts.py`; the Today page's decision-draft queue.

### Refute / Accept / Defer (red-team items)

**Mutates.** `refute` closes the item and needs the owner's reason; `accept` opens a
follow-up intent; `defer` is allowed once, and a second defer is refused.
**Reversibility.** Append-only response history on the journal item.
**Lives in.** `lenses.respond` (`kernel respond`), the reader's red-team rows.

### Approve / Reject / Revert (tenets)

**Mutates.** `approve` makes a proposed Tenet current and supersedes the current Tenet on
its scope; `reject` archives a proposal; `revert` supersedes a current Tenet and makes the
one it replaced current again. The owner's own Tenet is current at once.
**Reversibility.** Append-only: superseded Tenets stay in the journal.
**Lives in.** `src/kernel/tenets.py` (`kernel tenets`), the reader's tenet controls.

### Resolve / Archive / Unarchive / Reclassify / Supersede (journal)

**Mutates.** Journal status changes in place (`resolve`, `archive`, `unarchive`);
`reclassify` changes a note's kind; `supersede` keeps the old row and links the new one to
it (`ref_id`).
**Reversibility.** Archive is undone by Unarchive; the others are recorded transitions, and a
renewed question is a new note.
**Lives in.** `src/kernel/journal.py`, the reader's Journal page.

### Comment

**Mutates.** Appends the owner's comment to selected text in a readout or memo
(`journal.comment`). See `directives/report_comments_and_chat.md`.

## Pre-Earnings Brief

**Definition.** A persisted, ticker-scoped preparation artifact for one expected earnings
event: the facts and code verdicts the next quarter must clear, what to verify, guidance
passages, KPI history and the owner's open watch items. Written for portfolio names before
the expected print and gated like a readout.
**Lives in.** `src/kernel/prebrief.py` and the `prebrief` skill; stored as an artifact.
**Not to be confused with.** An Ask answer, which is conversational.

## Post-Earnings Readout

**Definition.** A persisted, ticker-scoped investor artifact for one reported fiscal
quarter. It separates reported results, management explanation, thesis inference, and
falsifiable next-quarter checks, and states the code's rule and case verdicts.
**Lives in.** `src/kernel/loop.py` (written by the earnings loop when due) and the `readout`
skill; stored as an artifact, reused while its evidence hash is unchanged.
**Not to be confused with.** An Ask answer, which is not quarter-indexed.

## Searchable Single-Select

**Definition.** The program-wide app-owned control for choosing exactly one value from a
closed option set. Typing filters the active listbox without exposing a separate search
field; committing a result updates the owning typed value, while unmatched text creates no
value.
**Lives in.** `src/kernel/reader_style.py` (`controls_css`, `controls_js`). A native
`<select>` may remain only as the hidden form/value carrier beneath the app-owned trigger
and listbox.
**Not to be confused with.** A free-text search input or a multi-select listbox.

## Worldview

**Definition.** The durable, evolving model of how the owner invests: the set of current
Tenets. It conditions reasoning as soft priors, never as rules.
**Lives in.** Current tenets in the journal (`src/kernel/tenets.py`); lens and portfolio Ask
evidence read them.
**Not to be confused with.** A per-ticker thesis (`micro_thesis/holdings/`), which is
company-specific.

## Tenet

**Definition.** A single revisable belief about how the owner invests, with the notes it
rests on. A journal row of kind `tenet` with a stable scope; `current` or `proposed`.
`distill` proposes Tenets from the owner's notes; only approval makes one current.
**Lives in.** `src/kernel/tenets.py`.
**Not to be confused with.** A conviction rating on a position, or a single captured note.

## conviction (rating)

**Definition.** A 1–5 confidence score the owner gives a position in a sizing intent.
**Lives in.** `src/kernel/journal.py` (`INTENT_FIELDS`).
**Not to be confused with.** A Tenet. Lowercase `conviction` is a rating; a Tenet is a belief.
