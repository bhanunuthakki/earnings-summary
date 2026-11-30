# Operations & Governance Surface Impact

## Simplified transcript intake, scan log, indicator isolation & unified KPI auto-admission (Wave 1) — November 27, 2026

Disposition: **database migration `0079_simplify_transcript_intake_and_scan_log` and internal pipeline simplification; no new dashboard route, panel, scheduler task, or service**.
- Migration `0079_simplify_transcript_intake_and_scan_log` adds `segments_sha256` to `commitment_scan_log` (backfilling verified scans) and drops the three rigid `BEFORE INSERT` validation triggers and closed-enum `CHECK` constraints on `transcript_acquisition_receipts` while preserving existing rows and append-only update/delete guards.
- Transcript intake (`transcripts.acquisition_semantics`, `execution/ingest_transcripts.py`, `execution/audit_quarterly_data_coverage.py`) accepts `.txt`, `.pdf`, and `.html` artifacts directly without requiring pre-existing `transcript_acquisition_receipts` rows; commitment scan eligibility (`compute.say_do_extractor`, `execution/extract_commitments_from_transcript.py`, `execution/audit_commitment_scan_evidence.py`, `compute.portfolio_coverage_matrix`) binds directly to `documents` + `transcript_segments` + `commitment_scan_log.segments_sha256`.
- `compute.management_indicators` adds PDF-aware normalization (`NFKC`, line-break de-hyphenation, whitespace-collapsed matching) and ±1 adjacent-segment re-anchoring; `compute.say_do_extractor.extract_for_transcript` isolates ungrounded staging indicators after retry instead of discarding valid catalog commitments.
- All deterministic KPI write paths (`pipeline.kpi_persistence`, `pipeline.kpi_atomic_admission.ensure_deterministic_kpi_semantic_context`, `ir_pipeline.ingest`, `compute.metrics_engine.io`, `compute.fmp_derived_kpis`, `pipeline.sec_fpi_ingest`, `pipeline.issuer_fact_manifest`) stamp `ADMITTED` semantic contexts atomically on write and idempotent replay.
Evidence: `tests/test_commitment_scan_log.py`, `tests/test_management_indicators.py`, `tests/test_compute_say_do_extractor.py`, `tests/test_bha140_segment_scans.py`, `tests/test_kpi_atomic_admission.py`, `tests/test_kpi_batch_admission.py`, `tests/test_pipeline_kpi_persistence.py`, `tests/test_transcript_evidence_immutability.py`.

## Unified transcript & KPI admission pipeline — November 26, 2026

Disposition: **existing offline CLI extended; no new dashboard route, panel, scheduler task, service, or database schema**.
- Shared canonical transcript path predicates (`transcripts.acquisition_semantics.is_canonical_issuer_transcript_path` and `is_canonical_transcript_file_path`) unify `pipeline.transcript_acquisition`, `pipeline.commitment_scan_receipts`, `execution/backfill_transcripts.py`, and `execution/audit_transcript_evidence.py` so issuer IR PDFs (`ir_documents/<TICKER>/...`) and retained raw/processed text transcripts bind through one path authority.
- `execution/ingest_transcripts.py --admit-retained [--transcript-id ID ...] [--ticker TICKER] [--dry-run]` exposes `pipeline.transcript_acquisition.admit_retained_transcripts`, which hash-verifies retained on-disk transcript bytes and persists trigger-validated `transcript_acquisition_receipts` (failing closed on missing, symlink-escaped, or mismatched artifacts).
- `compute.say_do_extractor.extract_for_transcript` batches contiguous transcript segments into bounded `MAX_TRANSCRIPT_CHARS` chunks while retaining exact per-segment `segment_id` validation, verbatim `source_excerpt` binding, and per-segment `ObservedTranscriptSegment` receipts.
- Deterministic KPI writers (`compute.metrics_engine.io.persist_attempt`, `table_extractors.generic_xbrl_capture.extract`) auto-admit structured `DERIVED` / `FMP_JSON_TABLE` / `SPREADSHEET_CELL` facts through `pipeline.kpi_atomic_admission.build_atomic_semantic_context` at persist time.
Evidence: `tests/test_unified_admission_pipeline.py`, `tests/test_commitment_scan_log.py`, `tests/test_bha140_segment_scans.py`, `tests/test_compute_say_do_extractor.py`, `tests/test_transcript_acquisition_periods.py`, `tests/test_audit_transcript_evidence.py`, `tests/test_kpi_atomic_admission.py`, `tests/test_generic_xbrl_capture.py`.

## Offline evidence externalization and DB compaction (PR 2B)

Disposition: **bounded offline maintenance CLI, no new dashboard action or schedule**.
`execution/compact_evidence_and_coverage.py` is a manual, dry-run-by-default,
single-writer offline compaction entrypoint under `run_lock` / `portfolio-db`
write-lock discipline. Migration `0072_evidence_node_external_archives` adds
`evidence_node_external_archives` to record content-addressed `.jsonl.gz`
archives written under `<state_root>/data/derived_evidence/` for unreferenced
leaf `table_cell` rows from `fulltext-evidence-backfill` runs. Readers in
`src/provenance/evidence_node_store.py`, `src/provenance/meli_reported_tables.py`,
`src/provenance/reviewed_sec_financial_tables.py`,
`src/provenance/document_processing_evidence.py`, `src/pipeline/source_viewers.py`,
and `src/provenance/integrity_audit.py` read and verify archived runs fail-closed.
Optional opt-in flags prune `index_member`-only coverage chains, inactive or
`index_member`-only `filing_sections`, and unreferenced non-accepted
`legacy_fact_evidence_match_revisions`, followed by optional `VACUUM` + `ANALYZE`
after `PRAGMA foreign_key_check` and `PRAGMA integrity_check`. No dashboard
route, scheduler task, or production service changes.

## Database size and growth tripwire — November 26, 2026

Disposition: **existing diagnostics surface extended; no new panel, route, schedule, operator action, or database schema**.
`pipeline.operational_health.db_size_health` adds a read-only filesystem probe beside `wal_size` and
`latest_backup`. It checks `portfolio.db` size against configurable warning (default 5 GiB) and
critical (default 10 GiB) thresholds and compares current size against a bounded scan (at most 32
newest, at most 16 KiB each) of validated `portfolio-db` backup receipts carrying optional
`source_size_bytes`. Growth alerts trigger on a jump of at least 500 MiB or at least 20% (for
baselines at or above `min(growth_warn_bytes, 64 MiB)`) within the 48-hour lookback window, falling
back to the newest historical receipt when backups are stale.

`pipeline.cron_health_panel.operational_alarms` renders these read-only warnings using the existing
`.k-well` alarm banners without opening SQLite, reading ciphertext, or adding local CSS.
`runtime.backup_retention.BackupReceipt` adds an optional backward-compatible `source_size_bytes`
field populated by `cron/backup_db.py`, which also logs a stderr warning when the tripwire fires.
Missing, corrupt, symlinked, or legacy receipts without `source_size_bytes` never crash rendering
and never mask absolute size alarms. Evidence: `tests/test_cron_health_panel.py`,
`tests/test_backup_retention.py`.

## KPI semantic-review scheduler retirement — November 24, 2026

Disposition: **surface retired**. The owner retired the `\earnings-summary\prepare_kpi_semantic_review`
10-minute Windows scheduled task (`cron/prepare_kpi_semantic_review.task.xml`,
`cron/run_prepare_kpi_semantic_review.bat`), its exporter CLI (`prepare_kpi_semantic_review.py`),
the remote review fetcher (`fetch_windows_kpi_semantic_review.py`), and the quarantined
correction helper CLI (`prepare_quarantined_kpi_correction.py`), along with `cron/run_python.bat`
routing for `prepare-kpi-semantic-review`.

The dynamic Jobs projection reads the regenerated scheduler manifest directly and drops the retired
task automatically. No active collection route or database writer changes. Retained read-only review
modules (`src/operations/kpi_semantic_review_export.py` and `src/pipeline/kpi_semantic_review.py`)
remain intact for `comments_server_ops_routes.py`, `build_kpi_semantic_refresh_manifest.py`, and
`apply_kpi_semantic_refresh.py`.

## Recorded owner execution reconciliation

`reconcile_recorded_trades` is a deterministic Windows scheduled job at 12:12
Pacific. Its wrapper enters the managed Python and shared job runtime. It reads
existing Tracker v1 activity with an explicit date window and complete, stable
cursor traversal. It does not refresh a broker, invoke an LLM, or place trades.

Private requests live under the configured product-state root at
`output/research/owner-decisions/*/reconciliation-request.json`. They bind stable
owner decision IDs to exact source-event identities. A unique observed same-date, ticker,
direction and currency match can confirm an execution. Missing, ambiguous,
stale, partial or conflicting evidence cannot confirm a trade. Funding candidates
remain unassigned; an execution match does not prove a funding chain.

The current provider has no transaction revision shared across cursor pages.
Confirmation therefore requires one complete provider query (at most 1,000 rows).
Multi-page traversal remains available for preview, but cannot authorize a write.
Each included account must have a non-future provider sync on the Pacific query
date. These timestamps establish refresh recency; they do not prove that all
broker transactions have posted. The current Tracker SQLite adapter can return
naive UTC sync timestamps. This boundary interprets only those sync values as UTC
and retains the original evidence. Response generation times require offsets.
The existing Windows evidence fence holds each private request unchanged until
the transaction ends. A separate whole-job lane permits reads without holding
the database write lane; only the bounded annotation phase claims `portfolio-db`.

The writer preserves decision dates, reported approximate sizes, rationale and
review triggers. It merges exact execution metadata and supersedes linked notes
in one transaction. Original notes remain recoverable. Repeated evidence does
not create another note. Private `reconciliation-latest.json` receipts replace
their predecessor; note supersession retains meaningful history. Shared job
health and the existing Jobs projection expose the scheduled operation. Keep
personal request and receipt payloads out of source control and public logs.

The task uses the owner's local-only S4U account. It needs no interactive login
or new stored password and cannot authenticate to remote broker services. The
normal broker refresh remains a separate owner. Retire the Codex follow-up only
after the Windows definition and native execution have passed verification.

The account boundary follows Microsoft's [Task Scheduler logon types](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-logontype-simpletype)
(updated December 11, 2020; checked November 12, 2026). The application deadline
uses the existing kill-on-close [Windows Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)
owner (updated July 14, 2025; checked November 12, 2026). The native checks must
prove loopback access, immutable request ownership and child-process cleanup;
documentation alone does not pass those gates.

## Kernel timed duties and backups — November 29, 2026

Disposition: **new wrappers and task definitions, no task installed; the loop pass gains
daily duties**. Legacy ran these duties on timers that the kernel did not schedule (Fable K8
review F7, and the Gemini K8 review). The kernel cadence is:

| Legacy timer | What it did | Kernel owner | Cadence |
|---|---|---|---|
| `backup_db` (daily 02:45) | verified encrypted snapshot, uploaded to Google Drive | `kernel backup --keep 14`, then `kernel offsite --keep 30`, in `run_kernel_backup.bat` | daily 02:40 |
| `restore_drill` (15th, 09:00) | restore the newest snapshot to a throwaway path and verify it | `kernel drill` in the same wrapper | when the last drill is 30 days old |
| (none) | | `kernel doctor --backups` in the same wrapper | daily 02:40 |
| `fetch_macro_series` (daily 05:35) | closes, macro series, index valuations | `risk.sync` in the loop's daily duties | first loop pass of the day |
| `execution/export_book_cma.py` (manual) | `book_cma.json`, the wealthplan hand-off | `portfolio.book_cma` in the daily duties, written beside the kernel database | first loop pass of the day |
| morning stage 0c2 (`reconcile_decision_actions.py`) | decision drafts for unmatched fills; `user_action_kind` on decisions | `drafts.sync` (then the 72-hour expiry; copied legacy drafts never expire) and `executions.sync` in the daily duties | first pass that reaches the tracker |
| `reconcile-recorded-trades` (daily 12:12) | confirms the execution legs of an owner reconciliation request against tracker fills | `executions.sync`: each open decision is linked to the fills that followed it | same |
| (none; manual) | | `predictions.judge`: code for figure predictions, one `prediction_grade` call each otherwise, never in a protected window | first pass outside a protected window |

Task definitions (S4U, IgnoreNew, no end date), registered at the K8 cutover when the legacy
timers above are disabled: `counterread_loop.task.xml` (01:20, every 4 hours, PT60M) runs
`run_kernel_loop.bat`; `counterread_backup.task.xml` (daily 02:40, PT1H) runs
`run_kernel_backup.bat`; `counterread_eval.task.xml` (day 1 20:00, PT3H30M) runs
`run_kernel_eval.bat`. Each passes `%COUNTERREAD_HOME%`, the data folder outside the
checkout; the cutover script sets the private path. `kernel_env.bat` resolves the clone, the
data folder, the venv (`COUNTERREAD_PYTHON`, else the clone's `.venv`, built from
`src/kernel/requirements.txt`) and the thesis root (the clone's `micro_thesis\holdings`, set as
`KERNEL_THESIS_ROOT`). A missing folder or venv exits 2 before any write. The 06:40 slot is not
used: the daily duties ride the loop.

Operator verbs: `kernel backup --keep N`, `kernel drill --from <folder> --scratch <dir>
[--force]` (exit 2 when no backup exists), `kernel offsite --from <folder> --keep N`,
`kernel decrypt --from <file|folder> --to <dir>`, `kernel doctor --backups <folder>`, and
`kernel loop --cma-out <path>`. The off-host copy uses the legacy envelope
(`ES_DB_BACKUP_KEY_FILE` or `backup_encryption.key`), the legacy Google credential files and the
Drive folder `Windows headless backups/counterread-db-backups`. Blobs go up once. Only files the
kernel named and tagged are trashed past 30. The doctor also fails on stale closes, macro or book
series (5 days) or daily duties (36 hours). It also fails on a backup older than 36 hours, an
off-host copy older than 36 hours or failed, or a drill older than 40 days. The kernel database
runs in WAL mode with a 30-second busy timeout. A loop pass never holds a write transaction
across a fetch. A backup is one self-contained file. Each daily-duty pass writes a
`daily_duties` row in the kernel `runs` table. No schema change.

`reconcile-recorded-trades` belongs to this repository, not to the Portfolio Tracker. Its latest
receipt (2026-11-29) shows no decision changed. The kernel keeps no copy of the private request
file; `executions.sync` records the same link on the decision, and the reader shows it. The
wealthplan checkout has no reader of `book_cma.json` today. Tested by
`src/kernel/tests/test_loop.py`, `test_protect.py`, `test_offsite.py` and `test_executions.py`.

## Kernel keep-or-discard review before cutover — November 29, 2026

Disposition: **new owner page and operator verb; no task, cadence or service changed**. The
kernel reader serves `/review` (loopback only, same-origin writes): one row per legacy item the
owner keeps or discards, by category, with batch marks. A mark saves at once and can change
until the owner presses Apply. `python -m kernel review <load|list|mark|add|apply>` is the
operator verb: `load --legacy-db <db>` fills the items read-only and adds nothing twice; `add`
puts an open question on the page; `apply` runs only the marked items and records on each what
it did. Nothing joins the kernel without a mark: `kernel roster import` is removed, a legacy
decision draft never expires while it waits, and the legacy consensus history, peer comps and
pre-redesign DCF runs are imported only when kept (discard leaves them in the legacy file, which
is kept). `kernel carry kpis` admits the legacy candidates of an issuer the owner admitted
(`legacy.OWNER_ADMITTED`) with a `fact_decisions` row per fact. Items live in `settings`; no
schema change. Tested by `src/kernel/tests/test_review.py` and `test_carry.py`.

## Kernel monthly eval wrapper, dividends and style drift — November 29, 2026

Disposition: **new wrapper, no task installed**. `src/kernel/schedule/run_kernel_eval.bat` is
the command a day-1 20:00 host task will call at cutover (registered in
`directives/llm_quota_scheduling.md` as `counterread_eval`: `gemini-4-neon` against
`claude-sonnet-5-5`, metered, $15 cap a run); no host task is created here.
`python -m kernel eval style [--grade]` is a new operator verb: the deterministic style-drift
case set, and with `--grade` one judge call over the latest style-drift attack. Kernel schema
v6 adds `series.dividend` and `series.adj_close`; `python -m kernel migrate --backup-to <dir>`
applies it after a backup, and the next `kernel market` or `kernel risk sync` backfills them.
Tested by `src/kernel/tests/test_prices.py` and `test_protect.py`.

## Kernel shadow loop stops reading the legacy database — November 29, 2026

Disposition: **wrapper change, no new task or cadence**. `src/kernel/schedule/run_kernel_loop.bat`
no longer passes `--legacy-db`; `src/kernel/legacy_sync.py` is deleted. Each loop pass now
finds its own transcripts (`src/kernel/transcripts.py`: issuer results feed or page, else an
aggregator page), keeps SEC Form 4 filings (`src/kernel/insiders.py`) and runs the code-only
disclosure sweep (`src/kernel/sweep.py`). The sweep's tone score is the one scheduled LLM call:
one per new call transcript, reused while the text is unchanged, skipped in the protected
windows. Two operator verbs are new:
`python -m kernel feeds <transcripts|insiders|sweep|tone|factors|factor|etf>` and the one-time
cutover copies `python -m kernel carry <kpis|ask|comments|series|sweep> --legacy-db <db>`, which
read the legacy database read-only. `feeds factors` and `feeds tone` call an LLM (refused in the
protected windows); `feeds factors` is not scheduled. The reader shows open
disclosure changes (dismiss is a same-origin POST), insider trades, factor loadings and ETF
look-through. Tested by `src/kernel/tests/test_loop.py`, `test_feeds.py` and `test_carry.py`.

## Kernel shadow task in the scheduler manifest — November 29, 2026

Disposition: **no surface change** (no task, wrapper, cadence, write lane or service
changed). `cron/task_manifest.json` now names `\earnings-summary\kernel_shadow_loop` under
`external_tasks`: the kernel installs and schedules it from its own checkout, and
`verify_cron_registration.py` accepts it instead of reporting it as extra. The same day the
retired `grade_calibration` and `onboard_pending` registrations were deleted from the host and
`fetch_sec_xbrl` was aligned to 01:40. Tested by `tests/test_scheduler_manifest.py` and
`tests/test_verify_cron_registration.py`.

## Scheduled-task cleanup and cadence — November 23, 2026

Disposition: **scheduler surface changed; no panel, route or service changed**.
The disabled `grade_calibration` and `onboard_pending` declarations are removed
from source (27 tasks remain after `prepare_kpi_semantic_review` also retired); their scripts and the onboarding maintenance
action remain. `model_eval_sweep` runs monthly on day 1 at 20:00 instead of every
Saturday. `restore_drill` has a 2-hour limit: the November drill on the ~10 GB
database was killed at 30 minutes. `db_gc` now accepts the `portfolio-db` lock
that its `job_runtime` ancestor already holds; before this, every scheduled `db_gc` aborted with `RunLockHeldError`
(four Sundays to 2026-11-22). Post-earnings readouts are reused unless their
evidence changes, and the dirty-artifact drain waits 7 days after a paid attempt
that left a row unresolved. The live tasks change only when the owner
re-registers from `cron/register_tasks.generated.ps1` and deletes the two
retired tasks. Evidence: `execution/generate_cron_artifacts.py --check` (27 tasks
validated), `tests/test_scheduler_manifest.py`, `tests/test_db_gc.py`,
`tests/test_drain_executor.py`, `tests/test_earnings_readout.py`.

## Design enforcement retirement — November 22, 2026

Disposition: **no surface change**. The owner retired design enforcement because
the project is mostly headless. The Design Sync CI job, its nightly schedule, the
design registry, the conformance scanner and debt ledger, the rendered route
canaries, the React design-system mirror and their tests are removed. The cockpit
at 127.0.0.1:7421 still renders from the same tokens, controls and family masters.
The browser security canary keeps one mandatory owner: the new Browser Security CI
job runs it for every code change. No operator action, panel, route, scheduler
task, managed service, mutable state or network call changed.

## Test-only module retirement — November 22, 2026

Disposition: **no current surface change**. The owner approved removing
production modules that only tests import. No scheduler definition, installed
task, CLI, dashboard control or stored row changes.

- `pipeline.sec_delta_planner` and `pipeline.sec_delta_admission` are removed.
  Saved SEC refresh plans and terminal receipts are not rewritten or deleted, but
  no application code reads them any more. This supersedes the retained reader
  models in "SEC refresh-plan creation retirement — 2026-10-23".
- `provenance.nu_historical_backfill` is removed. The NU Q2 2025 ratios it
  published stay unchanged. A new historical publication needs a new reviewed
  owner.
- `advisor.exit_quality`, `dcf.fact_drivers`, `ir_pipeline.discover.meli`,
  `research.decision_capture`, `research.memo_financial_links` and
  `user_state.thesis_status` are removed with their tests. None had an
  application caller.

Retained because a current owner uses them outside tests:
`allocation.model` (`directives/next_dollar_model.md`), `dcf.driver_model`,
`etf_overlap` and `research.run` (investing skill sources), and
`user_state.kpi_catalog` (`scratch/seed_kpi_registry.py` catalog guard).

## Native dirty-producer outcome diagnostics — November 11, 2026

The existing dirty-artifact refresh retains a bounded typed terminal reason from
its bear-case and company-description subprocesses. The internal opt-in protocol
contains only schema version, purpose, status and a closed reason code. Raw
subprocess output, exception messages, source content and credentials do not enter
this diagnostic. Missing or invalid output remains unavailable. Failed producers
return nonzero; blocked producers retain their explicit reason.

A reported outcome does not prove progress. A current native cache and the exact
queued obligations still decide success. Normal report degradation and hard-stop
behavior remain unchanged. This adds no operator action, schedule, provider call,
model change, collection, admission, retry or database schema. It does not repair
the historical dirty refresh or infer its discarded failure reason.

## Passive monitor request performance — November 9, 2026

Disposition: **tested no-surface-change**. The existing read-only review-bundle
endpoint selects only the database identity, schema, task, service and job
evidence consumed by its v4 projection. It retains the complete KPI census,
repair evidence, sanitization, content hash, freshness and identity validation.
It does not build the unused financial coverage and global history projections.
The full Operations panel still reads those projections. No endpoint, operator
action, schedule, recovery owner, timeout, database schema or publication rule
changes. Monitor baseline corrections and native operational repairs remain
separate from this request-path change.

## Retirement recovery and earnings preservation — November 3, 2026

Merged candidate `335c7757` is on activation HOLD. Migration 0065 deleted normal
earnings briefs/readouts, which remain in the approved keep scope. The correction
preserves all versions of those artifacts and their existing dependency closure,
plus associated purpose configuration and evidence. It adds no operator action,
producer, schedule or replacement framework. The corrected chain targets the
recovered revision-0063 predecessor; it does not repair an existing degraded
revision-0069 database.

Canonical recovery restored runtime `3b0885de`, database revision 0063, original
dependencies and prior service/task states. All 44 tasks remain registered and
19 prior holds remain. Dashboard and poller run; Tracker is preserved; maintenance
is clear. The genuine 11:20 UTC collector returned 0. No retired task, exclusive
file or private owner configuration was removed. The 15 Password-logon task
retirements still require the owner's password-recovery disposition. Producer
migration and issuer-source qualification remain separate open work. The execution
plan owns the corrected release boundary and evidence limits.

## Retained transcript audit qualification — October 27, 2026

Disposition: **bounded backend command, no new dashboard action or schedule**.
The existing `run_llm_evals.py` CLI exposes `transcript_summary_claim_audit`.
Native source cases require explicit `--db`, `--source-db`, `--source-state-root`
and `--proof-state-root`. The ledger and proof root are isolated fixtures; original
sources and their database remain read-only. Source/ledger aliases, live data
locations and broad proof roots fail before budgets or provider work. The dashboard
run bar and its action reject this native qualification purpose. Existing run
history and call-health observations remain visible.

`llm_budget` requires an explicit finite positive blocking budget. The migration
seeds the new purpose at $5 API-equivalent per month without overwriting an existing
owner row. `evals.harness` owns stable private-proof reads. The configured state
root owns the active bundle; an explicit temporary proof root supports native tests.
The reader creates no files or databases. Source collection, factual admission and
new summary generation remain separate actions. Qualification needs complete
actual-route results and independent context adjudication; metadata, synthetic
fixtures and advisory code review do not qualify it. The release must verify the
actual native fleet client and preserve existing operating holds.

Evidence includes the transcript route, proof reconstruction, native-source,
evaluation CLI, budget, panel and action tests. Native execution, model qualification
and production activation remain open. This adds no dedicated batch runner.

## Explicit Notes logging and legacy research retirement — October 27, 2026

Notes capture stores the note and returns its receipt. It does not infer intent,
triage a research request, extract a pledge, annotate a pending decision, suggest a
parked-note route or generate a behavioral rule. Explicit typed decision capture,
owner process controls, recorded outcomes and affirmed owner facts remain.

The legacy research run/status/reject routes and singular proposal-action route
are removed. `fragment=research` is unsupported. Governed Ask proposal detail and
decision routes remain. Card actions are Pass, Watch and Promote; a stale
`research_further` action fails before writes. The analyst's readable suggestion
can still say `research_further`. On-demand backend research remains available.

`record_decisions.py` requires an existing explicit or configured database. Every
retained recording step receives that same path. Code-root and state-root inputs
cannot select a checkout-local database. Migration 0065 also removes the five
retired automation purposes from configuration and exclusive generated context;
retained note bodies and known process/decision dependencies remain. It removes
unaffirmed derived behavioral rules and exact retired-purpose model verdicts. A
retained profile successor link blocks the migration before writes; affirmed
settings are unchanged. All 61 migration/profile checks pass locally. Broader input
and history deletion still requires the reference census and concrete release.

Local proof: 192 owning tests pass. Synthetic Notes and card browser checks cover
1280/768 widths, capture failures and retries, ticker attribution and the removed
card action. They do not establish live cockpit parity. No service, schedule,
production row or installed library changed.

## Weekly cleanup hold alignment — November 4, 2026

The `weekly_cleanup` source definition remains disabled to match its existing
Windows operating hold. Retirement activation preserves that hold. Native monitor
pin enrollment still requires the observed task state to match the source
definition. This alignment does not run cleanup or change its deletion allowlist.

## On-demand process research source retirement — October 25, 2026

The `ledger_synthesis`, `red_team`, `tenet_accountability` and `thesis_collision`
task declarations and wrappers are removed. Their explicit backend runners stay.
This supersedes the historical held-disabled disposition for those four jobs.
Canonical Scheduler retirement remains a release action; no host task was changed.


## October 25 simplification: source retirement in progress

This amendment supersedes earlier retained-history and Telegram/coaching sections
where they conflict. The owner approved removal of the retired features and their
in-scope inputs, data, history, pending state, exclusive readers and libraries.
Current theses, owner process settings and decision time series remain the named
exceptions. See `docs/architecture/backend-retirement-execution-plan.md` for the
single execution and release boundary.

The source no longer declares Telegram capture, `es-poller`, automatic coaching
pings, decision nudges, weekly personal-review packets, monthly calibration
narratives, annual letters, README generation, automatic session distillation or
the proactive standup. Their exclusive transports, callbacks and front cards are
removed. Normal collection and earnings briefs remain. Direct note and decision
logging stays explicit and uses a configured database. No replacement producer
is scheduled.

The legacy On My Mind feed, per-card replies and answer poll are removed from
source. Its `/api/onmymind/*` routes return normal missing-route responses;
`fragment=onmymind` and `fragment=card` are unsupported. Basic Notes capture,
ticker attribution, decision logging and explicit Ask remain. The exclusive
answer/contradiction classifier, reply classifier, saved-artifact brief and
arbitrary reading extractor are removed. Migration 0065 removes their generated
note context while retaining note bodies, other context and process/decision
links. It checks known note triggers and context-reading views before mutation. Unknown
or changed dependencies hold the migration. Invalid JSON context remains unchanged and needs its own
source disposition; it is not erased or treated as an empty object.

Source registration expects only `es-dashboard` as a managed service and no
service-owned Scheduler exception. A leftover poller task is undeclared drift.
Canonical service/task/data removal and installed-library cleanup have not run;
this amendment makes no live-retirement claim.


**2026-10-24 disposition:** two dedicated lens declarations/runners were removed locally; manual engine/cache/history access and the separate dirty-artifact refresh are retained. Declared Jobs rows disappear; still-installed jobs show unexpected. No live/deploy change or new control.

The active runtime policy also removes both retired job names. A stale invocation
keeps its requested coarse database lock. Explicit `lens-refresh` callers retain
the existing database-scoped lock identity. Retained job mappings, lane locks and
Jobs drift handling stay unchanged. Runtime tests cover these boundaries; no live
scheduler or service change occurs.

### Standalone portfolio dashboard and old overview feed retired (2026-10-24)

The owner approved retiring new standalone weekly portfolio-dashboard HTML exports and `/api/overview`. The feed returns HTTP 410 with `error=retired`, a Cockpit replacement URL and `Cache-Control: no-store`, without assembling analytics. `/analytical` remains a shell redirect. Saved exports, current Cockpit panels, source records, decision history, outcome scoring and shared trigger, reread, synthesis and budget components stay. The exclusive CLI, page renderer, legacy dashboard data fields and queries are removed.

The weekly code no longer launches the export CLI. Dirty refresh, holding lenses and cross-portfolio synthesis retain their sequence, failure and resume contracts. Version-2 same-scope checkpoints may contain the exact retired `analytical_dashboard` completion key; it is ignored while other unknown keys still fail. No checkpoint version or database schema changes.

Tracked XML changes only the Description text. Its UTF-16 BOM, CRLF, triggers, settings, principal and actions stay byte-identical outside that text span. The wrapper, manifest, schedule and registration remain unchanged. No live task, service or database was inspected or changed. Installation on the canonical host remains a separate action. Evidence is in the bounded legacy-dashboard acceptance receipt and its XML description proof.

### Legacy company feed and standalone page retired (2026-10-24)

The owner approved retiring the unused `/api/ticker/<ticker>` JSON feed and
standalone company-page renderer. Valid feed requests now return HTTP 410 with
`error=legacy_ticker_feed_retired`, a Company Desk replacement URL and
`Cache-Control: no-store`. Invalid ticker values return 400 before data access.
Lowercase ticker values normalize through the existing validator.
`/ticker/<ticker>` still redirects to Company Desk.

Holding retains identity, freshness, artifacts, analyses, report links, and Ops
and Notes fragments. It no longer builds unused position, thesis and recent
selection fields for the retired page/feed. Shared reports, portfolio analysis,
records, source files and history remain. No schema, data, schedule or live
service was changed. Evidence: `tests/test_ticker_command_center.py` checks the
410 response with all data callbacks forbidden and retains refresh/DCF event
assertions in the active Ops fragment.

### Dedicated ETF research retired (2026-10-25)

The owner retains only portfolio diversification commentary and simple long-term
earnings-multiple context. Known/declared ETFs stop before onboarding acquisition;
new ETF briefs and native financial-purpose generation return unsupported.
Company brief and candidate-fit batches exclude ETFs. General book weights,
prices, correlation and risk calculations still include held funds.

The dedicated ETF role writer, score/style/what-if materializer and acquisition
adapters are retired. The old dedicated commands are removed. The previous Create/Refresh and capture-prerequisite proposals are
superseded. No replacement ETF workflow is added.

The old ETF peek and dedicated saved-workup readers are retired. Optional ETF
reports, profiles, reviews and narrative history are canonical-cleanup candidates.
Retain shared portfolio holdings and only the source bytes or notes that support
an actual retained decision, thesis or financial-provenance dependency. Source
retirement does not delete canonical files. No history viewer is promised.
Stale caches cannot populate active ETF scoring, labels or sizing advice.
A dated basket P/E retains its point-in-time meaning; unsupported long-term
multiples remain unavailable. The same financial-grounding contract applies.

The approved AVUV plan stopped at the disabled owner-policy preflight. The owner
then canceled collection and the proposed run-only exception. Zero FMP requests
or remote fixture writes occurred. No production database, service, policy or
scheduler was changed. This source retirement is not deployed. See `etf_data.md`.

### Research backend consolidation (2026-10-22)

Disposition: **existing operations consolidated; no new schedule or live action**.
`pipeline.fmp_batch` now owns registered FMP document selection, dependency order,
dispatch and per-document outcomes for the bulk CLI and quarterly refresh. Parse
failures are failed documents rather than valid zero-result extractions. Entry
rejects a pending caller transaction before extractor or accounting work. Pending
failed writes roll back before accounting; earlier committed documents remain.
Missing segment revenue is a failed prerequisite with exact period coordinates;
reported zero remains available. Independent reconciled periods can commit, and
failed outcomes retain their actual inserted counts. Valid empty input can succeed
with zero rows. Extractors retain document commits; these boundaries do not make
the whole quarterly path atomic. The immutable-record `refresh_cache` transaction
path remains caller-owned.

Calendar-year PDF presentations now use managed prepare/validate/publish from
automatic discovery and explicit URLs. Qualified candidates download once and
bypass loose sidecar/categorizer registration. Other families and fiscal calendars
retain exact-file legacy categorization. That route receives one prior classification
bound to bytes, size, issuer, calendar and URL; a changed binding fails before writes.
Undetermined inputs retain legacy rejection. The broad categorizer subprocess sweep
is removed; explicit local-upload CLI ingestion remains. Actual owner-requested
policy and calendar are sealed through preparation and validation. Old default
request serialization is preserved. Legacy staging copies remain because the path
callback has no deletion authority.

Explicit URL intake also accepts `--document-version-id`. This option names one
current registered SEC filing that proves the requested issuer and fiscal quarter.
It does not select a filing automatically. The witness applies only to the supplied
URLs. Preparation checks its source, fiscal calendar and classified period before
managed publication. A witness mismatch fails the attempt; it cannot enter legacy
registration. HTML, event and annual-document intake contracts are unchanged.

Completed registrations use a read-only recorded-status check, memoized for one
operation. It reads all subject attempts, small completion metadata, current rows
and retained-file status. It does not hash canonical PDF bytes, compare current
code identity or renew admission. Fetch reports `registration_not_reverified` for
this outcome. An older coherent attempt cannot hide a later unfinished attempt.
Missing/incoherent completion or a needed projection repair enters strict recovery.
That path checks the original sealed binding and canonical evidence and can fail
after code-root drift. A committed unfinished publication can finalize from its
retained receipt and intent without download, classification or duplicate document
insertion. Uncommitted work requires current code, policy and classification checks.

The index owner projects compatibility aliases from verified committed candidates.
Replay preserves any coherent incumbent; a missing/invalid entry repairs only
with one candidate. Multiple candidates remain ambiguous. Whole-file malformed
JSON, invalid root values and read errors fail projection without overwriting
state. A committed publication can therefore remain not ready. Downloaded,
registered, newly ready, existing ready and projection-failed remain distinct
operational outcomes; they do not imply narrative completion.

The explicit URL adapter returns ready URL entries, including coherent/repaired
registrations, only when the attempt succeeds. Any registration, projection or
required deterministic-effect failure returns zero. With processing enabled,
coherent retries can finish anchor/dirty effects without another download,
classification or model call. Disabling processing retains that boundary. Fetch
CLI failed/partial outcomes return nonzero; bulk policy-denied role skips retain
their existing handling. Discovery can process usable partial work but returns
failure for the overall partial attempt. Repair-only processing defers optional
model summaries explicitly. Transport skips are distinct from registration failure:
automatic fetching remains best effort, while an explicit URL call with no ready
work returns zero. Previously registered pending work can still process after a new
publication fails; this does not make the overall failed attempt successful.
Exact-file legacy categorization scopes and restores its runtime issuer registry.
Per-file input failures remain explicit partial outcomes; database failure stops
dependent legacy work. Post-commit writer contention is reported without losing
earlier committed publications.

The separate `process_ir_documents_state.py` entrypoint is retired. Its three
callers invoke `process_ir_documents.py` with the same explicit state/database
arguments. Existing index operations accept an explicit path; anchors and model
bookkeeping use `db_path_context`, without module/path or `sys.argv` rebinding.
The real summary chain uses the explicit database for model pins, budget alerts
and usage rows, and the explicit state for cache/index writes. Context restores
after success or budget denial. This does not change the preexisting statistical
anchor branch that derives a checkout database path. Pure previews require no
database. Completion flags and narrative-cache existence remain legacy authorities
pending the separately qualified artifact migration.

Financial consumers use ordered canonical outcomes and the existing bounded
publication-verification scope. Source admission and derived currentness use K;
selection retains the explicit recorded clock O. Typed corrupt evidence is local
to affected cells/publications; database failures abort the operation and reports
retain their whole-table unavailable state. Programmer failures propagate. Caller
transactions, replacement transactions and row factories retain ownership. No
verification cache survives an operation or creates a new persisted authority.
The scope admits at most 4,096 distinct verification keys; another key fails before
verification rather than evicting earlier proof. Cached failures store immutable
metadata and create fresh exceptions. Reviewed mappings require matching committed
currency, a stricter discovery predicate under the existing contract. Legacy
mappings without `source_currency` retain their qualified complete-output parity.
Stored period/reference corruption remains explicit, including outside the growth
window; calculated output fails closed while valid references stay inspectable.

Ten financial-read boundaries reuse the same validated snapshot owner. A caller's
replacement transaction and pending writes survive rejected reads. Invalid O<K
arguments raise ValueError; stored corrupt evidence retains typed quarantine errors.
The financial-series reader consumes one ordered canonical population. Quarterly
coverage keeps eager validation. Annual eligibility and missing-selection order,
duplicate-selected-observation disposition and admitted-bundle handoff stay intact.
Strict outcome validation remains in the canonical resolver. These are internal
read changes, with no new operator action, data source or completion authority.

Combined quarterly consumers now share source preparation, canonical outcomes and
bundle materialization once. Separate series and coordinate reducers retain their
own validation and handoff rules. Nonquarterly canonical admission remains separate;
only its source enumeration is shared. Complete publication-verification work is
unchanged. No prepared-population cache, schema or stored authority is added.

Temporary-run finalization, recovery and reviewed registration build a hold-path
set once per operation. Full reasons and ordering remain. The lookup algorithm
changes; retention policy and operator capabilities do not. Metrics and FMP-derived
KPI tests reuse the existing cached real migration fixture. They add no setup
command, production schema, service or fixture framework.

Say/Do preparation now owns full supported rows, selected indices, selection
disposition, owner context, the existing filter cache, and verdict availability.
Both normal build and strict dirty refresh use this owner. Rendering consumes
prepared section values without parser, model, context, cache or verdict database
work. Prompts, model route, budget and cache identity remain unchanged. Historical
and current Markdown imports remain supported; other workspace panel reads remain.

Spreadsheet ingestion receives source-preserving selected records from the existing
parser. Winning values carry their cell/header locator, labels, scale and available
openpyxl representation. The old numeric dictionary remains a projection and its
invocation identity is retained. Source/config changes fail before writes. A workbook
hash registered to another issuer is rejected before document/fact writes; same-issuer
retry suppression remains. This guard does not change the global hash schema. The
existing KPI writer, per-period commits and recovery contract remain; native writer
retirement and durable per-cell rejected capture are not qualified by this change.
Definition resolution now runs once per configured spec. Currency validation still
examines absent and overwritten specs in original order after all resolutions.
On a failed period, pending writes roll back before failed-run accounting commits;
prior completed periods remain. New-document and run helpers retain their existing
commits. This fix does not make the adapter caller-transaction safe or atomic across
all periods. The source, shared writer, semantic admission and history owners stay.

Evidence belongs to the FMP batch/quarterly, explicit-state, canonical read,
spreadsheet ingest and Say/Do regression suites and the bounded implementation
receipt. All runtime verification uses explicit synthetic fixtures. No collection,
production mutation, migration, trade, publication or deployment is performed.

### Shared fiscal-calendar calculation (2026-10-22)

Disposition: **internal consolidation; no new operator action or schedule**.
`compute.fiscal_calendar` owns the existing pure IR endpoint calculation and the four
filename-calendar overrides. Six repeated compute tables are removed. Transcript
and summary paths retain explicit year-label adapters; all other filename tickers
keep their calendar fallback. IR helper imports remain available through aliases.
The retired fiscal-stamp command uses the shared calendar membership and existing
entrypoint bootstrap; its dry-run scope and rejection of writes remain unchanged. No data is migrated or restamped.

The parity gate compares both filename conventions, all quarters, existing IR
calendar families, leap years, fallback/error behavior and summary reverse matching.
The separate tickerless transcript inverse-inference defect is outside this
output-preserving change. Existing analysis depth, source lineage and collection
authority remain unchanged.

### Summary anchor preflight (2026-10-22)

Disposition: **existing extraction preflight; no new operator action or schedule**.
After the existing run reservation, allowlist summary extraction checks anchor
coherence at `financial_fact_resolution`. Missing or inconsistent anchors fail the
attempt before model work. A current explicit binding cannot fall back to direct
lineage when it is invalid. Valid scope hashes remain distinct from whole-blob
hashes. Recorded issuer IDs and existing canonical mappings remain supported;
the check does not create or approve issuer mappings.

The selected immutable identity is checked again inside the persistence transaction.
Changed lineage prevents fact writes. Completed attempts, including earlier empty
results, retain their processing history and skip before this preflight. Completion
identity, general fact resolution, capture processing, database triggers and semantic
admission remain unchanged. The check reads stored lineage only; it does not collect,
repair or create evidence. Validation belongs to `test_summary_kpi_completion.py`,
with the existing fact-resolution and binding regressions.

### Summary KPI processing completion (2026-10-22)

Disposition: **existing extraction and CLI correction; no new operator action or
schedule**. Allowlist extraction uses the existing pipeline-attempt ledger before
model work. Its identity binds captured summary and holdings bytes, requested
metrics, effective units, source and parent identity, extraction contract and
resolved model route. Existing facts no longer narrow another source's request.
Exact completed attempts skip model work and allow later documents to continue.
Allowlist `--refresh` repeats completed work but does not replace an active writer.

The existing stage journal records requested, returned and unknown metrics plus
persistence counts. Completion means bounded processing, not complete disclosure
or semantic admission. Final input checks, fact writes and stage completion share
one transaction. Failed writes roll back and remain retryable. Database rejection
propagates from the shared KPI writer; a duplicate must identify a retained fact.
The CLI preserves structured results and returns a failure exit code when any
ticker records an error, including capture-mode errors.

Summary-derived facts retain their existing non-admitted status. Source-evidence
requirements, historical observations, original-source parent rules and capture
processing remain unchanged. No new collection or live execution is authorized.
Distinct source versions now receive the full configured metric request; initial
model work can therefore increase. Purpose, prompt, response schema, model policy
and analytical depth remain unchanged. Validation belongs to
`test_summary_kpi_completion.py`, `test_summary_kpi_database_authority.py` and
`test_pipeline_kpi_persistence.py`, with shared-writer caller regressions.

### Raw IR narrative cache validity (2026-10-22)

Disposition: **existing local extraction and reader hardening; no new operator
action or schedule**. `compute.ir_narrative` owns one validity check for the
producer, pending-work detection and prompt reader. One atomically replaced JSON
envelope per ticker/document-type/period binds exact ordered source bytes,
extraction settings and code, parser version, source dispositions and output hash.
The existing adjacent-file `hold_run_lock` serializes writers for each ticker's
narrative cache; it does not open a database.

Legacy text files remain intact but unverified. Existing local extraction rebuilds
the cache from held PDFs; no source collection, financial write or model call is
added. Failed replacement preserves the preceding envelope. Empty extraction is
recorded so it does not create repeated work. The reader selects the preferred
candidate once, then emits an explicit gap if it cannot validate that candidate;
it does not substitute an older cache. Source-less legacy caches remain gaps,
not executable pending work. Document priority, text limits, normalization and
management-claim framing remain unchanged. This proves local cache validity,
not source-acquisition completeness or financial admission.

Validation belongs to `test_ir_narrative_extract.py`, `test_llm_ir_anchor.py` and
`test_discover_ir_documents_all.py`. Existing source and legacy-file retention
remain with their established owners; this change creates no revision archive.

### Extraction failure and database ownership cleanup (2026-10-22)

Disposition: **existing CLI hardening; no new operational surface**. Financial
same-document correction lookup and update errors now propagate. `extract_facts`
rolls back pending writes before recording a failed stage and failed run, then
stops. Previously committed documents remain intact. If failure bookkeeping also
fails, the command reports that failure and preserves the original exception.
Freeze triggers, source admission and observation history are unchanged.

The owner retired generated-summary KPI extraction on October 26. Its CLI and
refresh step are removed. Explicit original-source manifests and original PDF
capture remain under `extract_kpis_from_ir`; source identity, semantic admission
and locator checks remain required. No automatic transcript numeric extraction
is implied. Evaluation commands use an explicit/configured database and scoped
ledger context; source roots do not select a database.

The unreferenced `src/parser.py` filename parser and automatic renaming function
are removed. PDF/text readers, the filing-section filename parser and the
registered metadata classifier remain. Validation belongs to
`test_restatement_detector.py`, `test_extract_facts_database_failure.py`,
the retained intake, IR, filing,
summary-KPI and dispatch suites.

The existing daily database backup and weekly filesystem cleanup jobs own file
retention. Backups keep the latest verified completed member per source and
family. Snapshot, archive and required upload failures preserve the last good
backup and unfinished attempt evidence. Retirement starts after every required
upload succeeds. Operational KPI backups can enter the weekly retention engine
through exact snapshot, restore-readiness and sealed successful-apply evidence.
The cleaner discovers this evidence on each pass, keeps the latest good copy per
source and purpose, and holds failed or incomplete operations. Compatible later
success can resolve a hold. Other legacy backups require explicit hash-bound
catalog registration; the automatic filename/month-based legacy sweep is retired.
Weekly cleanup
preserves the newest job log, failed checkpoints, recovery scopes and registered
pins. Its filesystem phase uses the filesystem-maintenance lane and resolves the
configured product state root. See `weekly_cleanup.md` and
`data_pipeline_dag.md` for the executable boundaries and retention windows.
Weekly cleanup also emits read-only coverage counts for the state and runtime
temporary roots, named test runs, operations evidence and backup recovery roots.
Unknown or unreadable material reports incomplete coverage. Pytest session
receipts supply automatic successful-run registration. This extends the existing
job receipt; it adds no Operations page, database mutation, network call, or job.
Operational backup discovery adds typed hold reports to that same cleanup receipt.
Unknown or invalid producer evidence prevents complete coverage. This is a
deliberate extension of existing maintenance evidence, with no new UI surface.
Legacy temp trees without completion evidence have no automatic expiry date.
Windows coverage now includes unnamed legacy trees under `C:\tmp` as read-only
inventory. The cleanup does not infer ownership or deletion rights from that count.

## Directive contract

- **Target sources:** canonical Scheduler manifest and wrappers, managed-service registry, LLM and eval registries, issuer/source policy, typed runtime receipts, bounded database observations, schema compatibility, and separately governed operator capabilities.
- **Output schema:** an explicit disposition of `primary surface`, `linked governed view`, or `deliberate exclusion`, plus the affected typed registry/snapshot/view models and evidence-backed tests.
- **Refresh cadence:** declared configuration is projected at application start; request snapshots use the panel cache contract; runtime state comes only from typed receipts or bounded read-only observations with their own recorded time and freshness policy.
- **Logical Idempotency Key (`Idempotency key`):** canonical owner identity plus the required surface disposition. Repeating a projection for the same owner/disposition must not create a second logical surface item.
- **Content Identity:** digest of the typed registry, receipt, or snapshot payload used by the projection.
- **Observation Version:** registry/snapshot version, evidence-recorded time, and observed-at time.
- **Attempt Identity:** unique application-start projection or request snapshot invocation and its receipt.
- **Rate-limit budget:** zero network calls, subprocess probes, service-control calls, or unbounded filesystem/database reads in the Operations render path. Live producers write bounded receipts outside the request path.
- **Failure-mode policy:** render Missing, Stale, Invalid, or Unavailable with evidence source and time. Never turn absent or malformed evidence into a healthy claim, and never block unrelated product work merely because an internal implementation detail is not an operator workflow.

## Outcome

### Custom full-suite merge queue (2026-11-20)
Disposition: **no surface change** (repository merge governance in GitHub Actions; not an application operator workflow). `.github/workflows/merge-queue.yml` runs the complete `ci.yml` suite on GitHub's test merge commit and moves `main` only to that exact tested commit. `.github/workflows/merge-queue-revoke.yml` withdraws queue approval when a new head is pushed. The application, its database authority and the Operations surface are unchanged. Owner setup and the acceptance evidence still required before any enforcement claim: `docs/quality/merge-queue.md`. Evidence: `tests/test_merge_queue.py`.

### Pytest failed-run payload trim and future timestamps (2026-10-24)
Disposition: **no surface change** (internal test-harness storage behavior; not an operator workflow). Failed full-suite runs each kept up to 36 GB of fixture databases for the seven-day review window, and 489 of them held about 248 GB on one Mac, cutting free space from 733 GB to 407 GB in about a day and a half. Session-start pruning now trims a failed or holder-gone active run to its review evidence (manifest, resolution, logs, JUnit XML, JSONL, retirement receipts) one hour after it ends; the root still goes after seven days. Links inside a run are removed, never followed. Some tests stamp fixtures years ahead, which kept manifest-less roots "recent" forever; future modification times are now ignored. Owner decision recorded in `data_pipeline_dag.md`. Regression evidence: `tests/test_temp_run_pruning.py`.

### Pytest session-start pruning of abandoned temp runs (2026-10-22)
Disposition: **no surface change** (internal test-harness storage behavior; not an operator workflow). No host ran a cleaner for local pytest session roots. Weekly cleanup only counts system-temp test pools, completed runs kept their folder, manifest and receipts with no expiry, and failed runs waited indefinitely for a reviewed resolution. A Mac accumulated 435 such roots (about 15 GB). Each pytest controller now prunes earlier harness-named roots whose lease holder no longer runs: completed and manifest-less roots after one day, failed and holder-gone active roots after the seven-day review window (owner decision). Shared secrets folders, links, unreadable manifests and live-leased roots are kept. No operator action, scheduler, service or Operations surface changed. Regression evidence: `tests/test_temp_run_pruning.py`.

### Linear fixture retirement validation and Actions runner exit (2026-10-21)
Disposition: **no surface change** (internal performance change inside existing retention; not an operator workflow). Exact retirement re-read and re-hashed the run's `.earnings-temp-run.json` up to three times per payload file. For a large pytest shard (22,182 files, a 5 MiB manifest) that took 383 s at process exit, and CI shard 4 hung after its tests passed until the 40-minute job timeout. `src/operations/artifact_retention.py` still reads fresh manifest and proof bytes for every validation and never trusts file metadata; it now reuses a SHA-256 only for byte-identical content already hashed in the process (`_fresh_digest`, `_fresh_file_digest`). The same run now exits in 208 s locally; the remaining cost is the deliberate per-file fresh read. `tests/conftest.py` skips the at-exit payload retirement on GitHub Actions runners, which are discarded after the job; those runs are still sealed `completed` with their lease released, and fixtures stay inside the admitted temporary roots. Batching validations under one manifest read would make retirement linear but changes its freshness guarantee, so it is left to the retention owner. Evidence: `tests/test_artifact_retention.py::test_fresh_file_digest_rereads_bytes_and_ignores_metadata` (same-length tamper with a restored mtime is detected), `tests/test_pytest_temp_lifecycle.py` (local successful runs still retire at exit; an Actions run seals and keeps its payload; failed runs stay protected), and the unchanged retention suites.

### Peripheral scheduled-task freeze (2026-10-20)
Disposition: **no surface change** (enabled-state change to existing tasks; no task, wrapper, cadence, write lane or service ownership changed). Simplification Phase 0 sets `Settings/Enabled` to `false` in the tracked XML for `coach_pings`, `decision_nudge`, `grade_calibration`, `monthly_calibration_scorecard`, `ledger_synthesis`, `red_team`, `tenet_accountability`, `thesis_collision`, `weekly_score_stances`, `weekly_packet` and `submit_saydo_batch`. These jobs are outside the briefs, reports, portfolio decisions, Q&A and data-plane jobs. The existing Jobs projection derives `required_disabled` from each XML, so it stays truthful: until the canonical host re-registers the tasks, a host state of `Ready` shows as a policy violation, not as healthy. Registration on the host is a separate deployment step that this change does not perform. Their artifacts become stale rather than deleted; re-enabling restores them. Evidence: `execution/generate_cron_artifacts.py --check` (45 tasks validated) and the existing `required_disabled` cases in `tests/test_operations_snapshot.py` and `tests/test_operations_panel.py`.

### Lazy `operations` package exports (2026-10-20)
Disposition: **no surface change** (import-time refactor). `src/operations/__init__.py` resolves its five public exports on first access instead of importing the registry, evals and domain code eagerly. The public export set in `docs/quality/compatibility-baseline.json` is unchanged. Importing `operations.journal` from a job wrapper now loads 176 modules in 0.07 s instead of 618 modules in 0.99 s. Evidence: the `tests/test_operations_*.py` and `tests/test_job_runtime*.py` suites.

### Read-only research tool server (2026-10-20)
Disposition: **no surface change** (internal CLI for an orchestrator agent; not an operator workflow). `execution/serve_research_tools.py` serves `src/ask/tool_server.py` over MCP stdio for a client session that starts it. It requires an explicit database through `require_db_path`, opens it only with the `READ_ONLY` role, never calls the LLM pack router or any model, and writes nothing. No scheduler task, managed service, route, panel, alert or operator action is added. Evidence: `tests/test_ask_tool_server.py` (byte-identical database after a tool call, ticker path-traversal rejection, ledger numbering and status labels, claim binding, JSON-RPC handshake and a stdio subprocess round trip).

### Folded-module reference sweep and review-identity digest cleanup (2026-10-13)
Disposition: **no surface change** (prose-only reference corrections plus one digest-registry entry removal; not an operator workflow). The stale prose references left by the 27f0e240 module folds now name their retained homes: the canonical next-dollar directive's module list names `book_risk.py` (not the folded `covariance.py`), the QA walkthrough's `REVIEW_FULL_VERDICT` row cites `src/ask/engine.py:161` where the flag is read, and the seven source docstrings/comments (`src/compute/key_metrics.py`, `execution/extract_key_metrics.py`, `src/redteam/__init__.py`, `src/redteam/lenses.py`, `src/discovery/store.py`, `execution/comments_server_shared.py`, `src/ask/engine.py`) point at `src/pipeline/explore_panel.py`, `src/redteam/engine.py`, and `ask.engine`/`run_chat_command` instead of the folded modules. `REVIEW_CODE_IDENTITY_DEPENDENCY_CLASSES` no longer digests the phantom topology-observer path (that module folded into `src/operations/host_runtime.py`, which remains a listed dependency); `execution/extract_key_metrics.py` keeps byte-identical CLI behavior (line-neutral docstring-plus-import-block diff; `--help`, defaults, and the bandit/canonical-helpers line-pinned receipts unchanged) while its legacy per-file `sys.path` bootstrap and `# noqa: E402` directives were replaced by the shared `execution/_lib.py` bootstrap seam, and its stale `execution_sys_path_mutations` allowlist entry was removed together (allowlist 308 → 307). No operator action, alert, panel, route, scheduler task, managed service, flag, or default changed: the Ask command routing (`COMMAND_PREFIXES`, `run_chat_command`), the `REVIEW_FULL_VERDICT` default-on kill switch, and the operations review bundle's identity/digest contract are unchanged, and every listed review-identity dependency still binds the digest. Evidence: serial `tests/test_operations_review_bundle.py` green (its registry iteration proves each remaining dependency — `src/operations/host_runtime.py` included — binds `review_code_identity`), `execution/extract_key_metrics.py --help` direct-invocation parity after the bootstrap change, `make instruction-check`, `scripts/check_architecture_boundaries.py`, and the standing changed-file gates (format, lint, strict pyright, suppressions) green, and the folded-destination reference sweep over the VAL-CROSS-004 scope returning zero live operational references (remaining hits are history-classified directives per `directives/directive_manifest.json` and committed receipt artifacts).
### Sealed citation source-version viewer route (2026-10-08)
Disposition: **no surface change** (read-only product viewer route; not an operator workflow). The cockpit now serves `GET /source/version/<document_version_id>` (with the sealed lane's `?node=<evidence_node_id>` locator and the existing `?fragment=1` peek shape) through the new `pipeline.source_viewers.render_document_version_page`. It resolves one immutable evidence-ledger coordinate — `evidence_document_versions` + `evidence_source_observations` + `evidence_nodes` + `search_chunks` + the canonical fact projection entries bound to the cited node — and renders the issuer, fiscal period, source-document identity (form/document type, accession, source URL, blob sha256), the cited node locator, the observation version (document version id/sequence, observation id, observed/retrieved/recorded times, supersede link), and every reported fact (metric, value, unit, currency, period, locator). An unknown document version, an unknown node, or a node belonging to a different document version returns an honest 404; nothing is fabricated. It reads only append-only evidence tables on one READ_ONLY connection, adds no operator action, alert, panel, scheduler task, managed service, mutable state, or network call, and changes no existing route. The sealed plane's emitted href shape (`src/ask/sealed_retrieval.py` `_narrative_item` / `_fact_item`) is unchanged. Evidence: `tests/test_source_version_routes.py` (fixture corpus resolves to 200 with every displayed field reconciling to the immutable fixture observation; unknown version / unknown node / cross-version node 404; href-template coupling to the sealed lane) and the reconciliation artifacts under `.tmp/search-validation/source-version-val-search-00{2,3}-*.json`; `services.yaml:commands.source-version-validate` reproduces them.

### `execution/_lib.py` adoption for a bounded read-only command subset (2026-10-10)
Disposition: **CLI database-resolution hardening, no new surface**. Six read-only
`execution/` diagnostics now resolve their database through the shared
`execution/_lib.py` seam (`command_parser`, `add_database_argument`,
`require_db_path`) instead of each re-deriving a `sys.path` bootstrap, an
`argparse` shell, and a checkout-relative `data/portfolio.db` default:
`show_source_calls.py`, `report_workload_inventory.py`,
`provenance_coverage_report.py`, `filing_sections_report.py`,
`audit_transcript_evidence.py`, and `expire_stale_research.py` (its dry-run and
`--resurrect-expired` read paths). Their flags, defaults, and `--help` output are
byte-identical; `--db`/`--db-path` resolution is now explicit flag →
`EARNINGS_SUMMARY_DB_PATH`/configured → the canonical `require_db_path` policy, so
running with no flag and no configured database exits 2 with
`refusing to run: The checkout-default portfolio database is prohibited` and never
opens or creates `data/portfolio.db`. `report_workload_inventory.py`'s
`--repo-root` no longer selects the checkout database, and `expire_stale_research.py`
no longer falls back to it. The `config/architecture_boundaries.json`
`execution_sys_path_mutations` allowlist shrank by the six adopted files (314 → 308)
and `scripts/check_architecture_boundaries.py` exits 0. No alert, action, panel,
route, scheduler task, or managed service changed; the weekly
`cron/run_weekly_cleanup.bat` `expire_stale_research.py --apply` invocation is
unchanged and resolves the machine-visible `EARNINGS_SUMMARY_DB_PATH` as before.
Evidence: `.tmp/valid/exec-lib/` (per-command `--help` and functional before/after
transcripts byte-identical against `.tmp/portfolio_bench.db`; the six
checkout-default refusal transcripts; env-only vs explicit-flag output equality),
`tests/test_execution_lib.py` (legacy-help reproduction, raw-formatter,
`require_db_path` refusal, and no-own-bootstrap tests), and the unchanged
`tests/test_source_calls_routes.py`, `tests/test_provenance_coverage_report.py`,
`tests/test_audit_transcript_evidence.py`, `tests/test_expire_stale_research.py`.

### Report citation anchors resolve the Observation Version chain (2026-10-12)
Disposition: **no surface change** (reader-facing citation routing in the workspace report and the read-only source viewers; not an operator workflow). Report citation anchors now resolve the full provenance chain wherever the cited document has an Observation Version: the Sources-tab document rows route their citation link to `/source/version/<document_version_id>` and render a visible per-row Observation Version column; synthesis-lens cite-mark chips route their href the same way; fact-cell source-chip popovers state the Observation Version and link the chain beside the existing in-app viewer and original-source links. A cited document WITHOUT an Observation Version keeps its legacy `/source/<doc_id>` viewer link and carries the explicit "not recorded" degraded state on every surface (Sources-tab row and anchor title, cite-mark popover meta in both the Python and JS mirrors, chip popover row) — never a silently partial chain. The legacy `/source/<doc_id>` fallback view (documents with no in-app viewer, including every already-built report's hrefs) resolves the cited document's Observation Version through the same evidence-plane reader the `/source/version/<id>` route uses and embeds the identical chain rows, or states the absence explicitly. Resolution is one batched read-only query per section build; no existing route changes shape, no route is added, and unknown versions/nodes keep their honest 404s. No operator action, alert, panel, scheduler task, managed service, mutable state, or network call changed. Evidence: `tests/test_report_citation_version_chain.py` (exact admitted-version preservation, unique legacy binding, and fail-closed behavior; Sources-tab routing + degraded state; cite-mark payload routing + popover degraded state in both mirrors; chip popover chain link vs degraded state; the financials section stamping pass; the fallback view's embedded chain, explicit degraded state, fragment parity, and the by-legacy-id loader's honest 404s), the regenerated and reviewed `tests/golden/workspace/` panes (sources table column/routing, chip popovers, scripts mirror), and `scripts/check_design_sync.py` green with the updated `pipeline/source_viewers.py` dynamic-visual digest (existing `sv-*` classes only, no new visual vocabulary).

### Sealed Ask retrieval readiness

Disposition: **no additional operator surface**. Startup emits the cheap
`ask_retrieval_readiness deferred_to_request=true fail_closed=true` event. It
does not open the financial database, derive a cohort, inspect vector storage,
or start a background worker. Actual sealed requests retain the typed registry,
cohort, vector-runtime and evidence checks. A missing or invalid prerequisite
remains a visible request failure; startup telemetry does not claim readiness.
The unused boot-assessment helper and its dedicated tests are removed.
Evidence: startup non-probing tests and actual-request fail-closed retrieval tests.

### Cross-process daily-brief writer gate (2026-10-07)
Disposition: **no surface change** (internal execution change inside an existing scheduled job). The 06:30 daily-brief pool's single-writer guarantee now holds across the driver AND its writer-capable step subprocesses, not just the driver's threads: `src/pipeline/db_writer_gate.py` serializes actual write transactions per resolved database path with a process-safe advisory gate (an atomic `os.link` claim with holder payload, stale-holder breaking, a bounded 120 s wait and per-thread re-entrancy — never the whole-job production run lock, which stays a run-scope one-per-host claim), and every chain participant (driver skip/completed-build windows, thesis-evaluator run accounting and episode alerts, commitments matching, DCF refresh and the five specialized DCF builders, artifact sync and provenance) takes that gate around its real write windows while reads and compute stay ungated. This entry's original claim covered the chain's EXPLICIT windows only; the auxiliary connections opened by best-effort writers inside the same chain were closed at the connection seam by the follow-up entry below, which also corrects this scope statement. The driver hands the resolved database path to each child entrypoint explicitly (`--db` / `--db-path`, plus `EARNINGS_SUMMARY_DB_PATH` for the in-process builder legs), so no child can derive a checkout-local `data/portfolio.db`; `refresh_dcf.apply_edits` deliberately stays on SQLite's busy timeout because it serves the cockpit's `/api/dcf/save` request path, which is not a chain child of the daily pool. Pool width, per-ticker step order, per-step 600 s timeouts, summary keys, exit codes and the scheduler task are unchanged; the pool benchmark's measured overlap survives (2.75× median, 96 σ beyond observed noise on the same stubbed fixture). No alert, action, panel, route, scheduler task, or managed service changed, and no new operator action is supported. Evidence: `tests/test_db_writer_gate.py` (gate claim/hold/break/re-entrancy contract), `tests/test_daily_fetch_brief_cross_process_writers.py` (real width-3 driver with real step subprocesses over a disposable migrated database: the writer-gate trace shows a maximum of one open writer window per database path across processes, chain order intact, no lock-timeout self-contention, evaluator run records and `dcf_runs` rows landed, the env-configured database outside `repo/data` reaches every child argv with no checkout-local database created, and two real concurrent refresh children serialize their gated windows), and the unchanged `tests/test_daily_fetch_brief_pool.py` / `tests/test_daily_fetch_brief_gates.py`.

### Daily-brief auxiliary writers serialized at the connection seam (2026-10-08)
Disposition: **no surface change** (internal execution change inside an existing scheduled job; corrects the scope statement of the 2026-10-07 entry above). The 2026-10-07 gate covered the chain's explicit write windows; it did NOT cover the WRITER-role connections that auxiliary best-effort helpers open for themselves inside the same chain — source-call telemetry (`sources.registry.log_call` / `log_calls_batch` / `log_http_measurement`), and, under `--enable-llm`, the `llm_calls` cost ledger, `llm_artifacts` upserts, `llm_budget_alerts`, and the quota-breaker row (`llm_circuit_breakers`). Those could overlap a sibling chain's window. The fix serializes them at the single common seam instead of at each call site: the driver marks the run (`pipeline.db_writer_gate.CHAIN_WRITER_DB_ENV` = the resolved database path) for its duration, every descendant inherits the mark, and `sqlite_runtime.connect_sqlite` then holds one cross-process writer gate per resolved database path for the LIFETIME of every `WRITER`-role connection a marked process opens on that database — explicit windows and auxiliary writers alike. Scope is exactly that: chain-marked processes, that one resolved path, `WRITER`-role connections, connection lifetime. Exclusions are unchanged and explicit — processes outside the chain (cockpit, crons, one-off CLIs, `refresh_dcf.apply_edits` on the `/api/dcf/save` request path) keep their previous behavior and pay one environment lookup; other database files and `READ_ONLY`/quiesced/snapshot-destination roles are untouched. Loss is never silent: a gate timeout in an auxiliary writer leaves a WARNING plus a durable counter beside the database (`telemetry_health.record_dropped_write`: `source_call_write`, `source_attempt_write`, `llm_ledger_write`, `llm_artifact_write`, `llm_budget_alert_write`, `llm_quota_breaker_write`), which is what the cron-health panel reads. Pool width, per-ticker step order, per-step timeouts, summary keys, exit codes and the scheduler task are unchanged; no alert, action, panel, route, scheduler task, or managed service changed, and no new operator action is supported. Evidence: `tests/test_daily_chain_auxiliary_writers.py` (real width-3 `--enable-llm` chain over a disposable migrated database with a local stub `claude` CLI: `source_calls`, `llm_calls`, `llm_artifacts` and `llm_budget_alerts` rows really land, and the opt-in connection-seam trace proves the maximum simultaneous `WRITER`-role open per database path is 1 across pids with every chain open holding the gate; a stubbed exhausted usage window records the breaker row and still serializes; per-writer drop-counter tests; non-chain opens stay ungated) and the unchanged `tests/test_daily_fetch_brief_cross_process_writers.py` / `tests/test_daily_fetch_brief_pool.py` / `tests/test_db_writer_gate.py`.

### Trigger-stage dismissed-signature lookup hoist (2026-10-07)
Disposition: **no surface change** (internal execution change inside an existing scheduled stage). The stage_1 trigger driver (`execution/run_triggers.py`) loads the ticker-independent 90-day dismissed-signature lookback (`_load_dismissed_signatures`) once per run instead of once per (ticker × trigger) pair that produced candidates (audit F5); the identical set is threaded into every pair's user-state snapshot (`_compose_user_state` takes it as a required argument, so every caller supplies the run-scope set explicitly). No current sensor consults the set — `find_by_signature` already covers dismissed rows — so the hoist is unobservable in run outputs, which the M3 closeout fixture-equivalence record confirms (identical alerts, queued actions and memo artifacts pre/post; the set still reaches every pair with the 90-day lookback semantics intact). No flag, summary key, structured event, alert, action, panel, route, scheduler task, or managed service changed, and no new operator action is supported. Evidence: `tests/test_run_triggers_dismissed_signature_hoist.py` (exactly one lookback query per run across six candidate pairs, delivered-set parity with the fresh-in/91-day-stale-out lookback semantics) and the unchanged `tests/test_run_triggers_e2e.py`.

### SEC CompanyFacts conditional fetch and digest short-circuit (2026-10-06)
Disposition: **no surface change** (internal execution change inside an existing scheduled job). The Saturday 01:40 `fetch_sec_xbrl` stage now sends conditional companyfacts GETs (ETag/If-Modified-Since, taken from the per-ticker fetch receipt written in the same commit as the ingest) and short-circuits unchanged payloads on the sha256 digest: an unchanged ticker performs zero downloads when the server honors the validator, skips the pydantic re-parse and the fact re-walk otherwise, writes no staleness fields, and emits an explicit `sec_companyfacts_unchanged_skip` stderr receipt plus a summary row carrying the disposition, skip reason and payload digest; the run summary gained the additive `skipped_unchanged` count. Interrupted runs resume from per-ticker completion receipts (receipt presence means the ingest committed), and a retry reprocesses only incomplete tickers; the per-fact `PRAGMA table_info` probes were hoisted to once per ingest, and the write transaction now covers only the bounded persistence batch (parse and fact-walk selection run before it opens). Stage identity, ingestion-run accounting, genuine-staleness handling, exit codes and the scheduler task are unchanged; a skip is a positive capture-boundary observation — one retrieval observation is recorded against the retained digest, never silence. No alert, action, panel, route, scheduler task, or managed service changed, and no new operator action is supported. Evidence: `tests/test_sec_companyfacts_conditional_ingest.py` (zero re-download/re-parse/re-walk on unchanged replay, changed payload reprocesses exactly that ticker, interrupted-run resume from receipts, probe hoist, bounded transaction window), the unchanged `tests/test_sec_native_capture.py`, `tests/test_sec_accession_refresh.py` and `tests/test_filing_xbrl_extraction_ledger.py`, and the M3 closeout fixture-equivalence record (identical fact plane, documents, observations and links pre/post; the receipts table is the migration-0050 addition).

### Daily brief ticker pool (2026-10-07)

Disposition: **no surface change** (internal execution change inside an existing scheduled job). `execution/daily_fetch_and_brief.py` now drains the independent tickers of the 06:30 dirty-brief queue on a bounded worker pool (new internal flag `--workers`, default 3; the cron wrapper's argv is unchanged, so it takes the default) instead of one serial chain, so a rebuild day no longer pays every ticker's 4-5 process boots end to end. The step order inside one ticker is unchanged (thesis evaluator → commitments → DCF → artifacts → history sweep) and only across-ticker work overlaps. Every driver-side database write (skip record, completed-build record, artifact-dirty pass) runs inside one writer lock per database file, so at most one writer connection per file is open at once; the step subprocesses keep their own connections and their own 600s per-step timeout, so a hung ticker fails alone. The run's stdout summary keeps its existing keys (`started_at`, `tickers`, `skipped_by_tier`) and lists tickers in candidate order; a `--workers` value below 1 fails closed with exit 2. No alert, action, panel, route, scheduler task, or managed service changed, and no new operator action is supported. The driver also adopted the shared `execution/_lib.py` bootstrap seam in the same change (its legacy per-file `sys.path` bootstrap and the stale architecture-allowlist entry were removed together). Evidence: `tests/test_daily_fetch_brief_pool.py` (recorded cross-ticker overlap with per-ticker step order preserved, bounded pool width, one writer connection per database file, independent timeout failure, and `--workers 1`/`3` summary parity) and the unchanged `tests/test_daily_fetch_brief_gates.py`.

### Morning-pipeline stage lanes (2026-10-06)

Disposition: **no surface change** (internal execution change inside an existing scheduled job). `execution/run_morning_pipeline.py` now dispatches the manifest's stages as bounded lanes (at most 3 stage subprocesses at once) instead of one serial chain. A stage starts only after every declared dependency in the run has settled. At most one stage that can write to the database runs at a time; the manifest now marks this with `StageSpec.db_writer`. The read-only and file-cache stages (preflight, fundamentals, candidate fit, factor proxies, position guard, feed) may overlap the writer. The feed also waits for the trigger sweep (`StageSpec.lane_dependencies`) so it renders the day's alerts. Stage keys, argv, per-stage timeouts, the always-attempt contract, the 18h resume checkpoint, run accounting, exit codes and the scheduler task are unchanged. The single dispatcher thread records checkpoint completions, so concurrent completions cannot lose a key. Both new manifest fields are bound into the manifest digest. No alert, action, panel, route, scheduler task or managed service changed, and no new operator action is supported. Evidence: `tests/test_morning_pipeline_lanes.py` (recorded overlap, single in-flight writer, dependency ordering, manifest timeout under lanes, checkpoint merge and resume) and `tests/test_run_morning_pipeline.py`.

### Overnight writer start stagger (2026-10-06)

Disposition: **scheduler cadence change, no new surface**. The three database-writing jobs that all started at 02:00 on Saturdays now start at different times: `fetch_sec_xbrl` at Saturday 01:40 (after the Friday P2 lens dispatch stops at 01:35), `backfill_transcripts` at daily 02:00 (unchanged), and `submit_saydo_batch` at Saturday 02:20. `cron/task_manifest.json`, the task XML files, the wrapper comments and the generated `cron/TASKS.generated.md` agree. The Jobs projection derives cadence from the manifest, so it shows the new times without a code change. The moved SayDo LLM leg is registered in `directives/llm_quota_scheduling.md`. Task ceilings are unchanged, so a long `fetch_sec_xbrl` run can still overlap the later jobs; their writes then serialize through SQLite's busy timeout as before. The live Windows Task Scheduler must be re-registered from the main checkout, and that has not been verified from this Mac. Evidence: `tests/test_cron_hardening.py::test_overnight_writer_cluster_is_staggered` and `tests/test_scheduler_manifest.py`.

### Trigger-stage scan sweep and cost-cap accounting (2026-10-06)

Disposition: **no surface change** (internal execution change inside an existing scheduled stage). The stage_1 trigger driver (`execution/run_triggers.py`) now runs the `material_news` per-ticker classification scans in a bounded-concurrency sweep (new internal flags `--scan-workers`, default 4, and `--scan-timeout-s`, default 180s; the morning-pipeline manifest's stage argv is unchanged) and admits each wave only while the shared `llm_calls` ledger total since run start is below the run's `--max-cost-usd`, so scan-time spend is cap-accounted exactly like candidate spend. The LLM governance view remains complete and attributable with an unchanged schema: each `material_news_classification` call still writes its per-call ledger row (purpose, ticker, model, cost) at call time through the same transport writer — the change is that the run's cap decision now reads that spend. The run's stdout summary gained additive internal accounting (`scan_deferrals` with a closed reason set `cost_cap`/`per_ticker_timeout`, `scan_workers`); no alert, action, panel, route, scheduler-task, or managed-service surface changed, and no new operator action is supported. The driver also adopted the shared `execution/_lib.py` bootstrap seam in the same change (its legacy per-file `sys.path` bootstrap and the stale architecture-allowlist entry were removed together); its agreed CLI-flag change is the two sweep flags above. Evidence: `tests/test_run_triggers_material_news_sweep.py` (bounded worker maximum, wave-synchronized cap admission reconciling to the ledger total, explicit per-ticker timeout/cap deferrals, fixed-fixture driver parity via the unchanged `tests/test_run_triggers_e2e.py`).
### Shared truth remedies — 2026-10-03

Disposition: **no Operations surface change**. Explore, Ask, saved financial
conditions and Financials evidence use the existing provenance-aware readers.
`GET /api/peek/canonical-financial` supports the exact table or series reference.
`GET /api/peek/financial-calculation` reconstructs growth from its original
inputs and calculation version. Both are read-only product evidence views.
They add no operator action, source acquisition or financial write. Invalid
references fail before database access. Missing admission remains unavailable.

The existing DCF save, rebuild and Sheet import operations retain their action
boundaries. One per-ticker artifact owner now covers their writes. All durable
builders use the selected configured database. A committed result with failed
backup cleanup remains saved, names the recovery requirement and blocks another
write. It must not be displayed as a rejected candidate. Sheet export transfers
captured accepted bytes; import validates an editable candidate before promotion.
This repair does not create a new action or authorize a live Sheet transfer.

Retained extractor, repair and seed commands, and source telemetry, use the
existing database resolver. Artifact roots are explicit and independent of
database placement. Portfolio cache displays and decision reads share validation,
source date and degraded state. Tracker v1 rejects incompatible position and
transaction snapshots. No transport switch or scheduled operation is activated.
The removed foreign arithmetic helper had no operator surface. Its retained CLI
still refuses unsupported financial writes. Shared evaluation-file parsing keeps
the same purpose validation and grading contracts.

Evidence: retained-tool authority tests; DCF artifact ownership and real import
rejection tests; financial consumer and growth evidence tests; portfolio cache,
tracker adoption and morning pipeline tests. The release audit records exact
test and rendered results. Those checks establish code behavior, not live health.

### Publisher authority capture repair — 2026-10-04

Disposition: **no Operations surface change**. The existing authority capture
command uses the shared portfolio database writer lane. Apply requires an
explicit configured database and rejects another target before connection or
network access. Repeated captures of identical publisher bytes retain the
original immutable blob-location clocks and record a separate source observation.
Reuse verifies the retained local bytes within the supplied actual content root.
Missing, corrupt, outside-root and reparse-path replicas fail closed without
replacement or a new observation. Existing request, receipt, coverage and source
admission contracts remain unchanged. An observed archive response still does
not prove exhaustion or acquisition completeness.

Evidence: capture renewal and replay tests; writer contention and configured
route tests; retained-byte, local-path and immutable-artifact tests. Native
Windows verification remains a separate release gate. No new action, scheduler,
service, schema or financial-data admission is introduced.

### Scheduler job receipt authority

The Operations panel and review bundle read each job receipt from its declared
writer root. `cron/run_python.bat` defaults to the deployed code checkout.
Previously `prepare-kpi-semantic-review` (retired November 24, 2026) and now
`reconcile-recorded-trades` derive the product-state root from the configured database path and pass that root
to the job runtime. The dashboard uses the same resolved database declaration
for this exception. Dashboard scratch artifacts do not replace either writer
root. Missing, stale and invalid receipts remain explicit; another root never
supplies fallback evidence. This changes receipt observation only. It adds no
scheduler operation, job execution or financial-state write.

### Cached host-owner monitoring endpoint

Disposition: **linked governed view**. `GET /api/operations/host-runtime`
restores the existing private fleet monitor's read-only transport for the
`HostRuntimeBundle` owned by `src/operations/host_runtime.py`. It reads only
the bounded cached host receipt from the configured product-state root.
Missing, stale, invalid and current evidence remain explicit. The response
uses the same configured private HTTPS origin and code identity as the
operations review bundle; request headers cannot supply either identity.
It returns a content digest, `ETag` and `Cache-Control: no-store`. It adds no
host probe, database read, recovery action, financial payload or scheduler owner.
`tests/test_comments_server_host_runtime.py` verifies those boundaries.

The Operations & Governance workspace remains a truthful operator-facing map as functionality is added, removed, renamed, or changes ownership. It is not an inventory of every module or CLI. It shows supported operations, their declared ownership, current evidence, freshness, failure state, and guarded actions at the level needed to understand or operate the product safely.

## Trigger matrix

Run this review when a change affects any of the following:

| Change | Required review |
|---|---|
| Scheduler task, wrapper, cadence, enabled state, job identity, write lane, or service ownership | Confirm the dynamic Jobs projection, receipt identity, and freshness remain truthful. |
| Supported manual or managed-service operation | Declare ownership, run/failure state, and whether an operator action is supported. |
| Source/provider pull, telemetry, rate limit, retry, backlog, or circuit | Confirm recent health, completeness, failure, and evidence-time visibility. |
| LLM purpose, model route, budget, eval, cost, latency, fallback, or failure telemetry | Confirm the linked LLM governance view remains complete and attributable. |
| Queue, lock, service, backup, restore, WAL, incident, or notification behavior | Add current evidence or state that the observation is unsupported/unavailable. A backup run may end `skipped_unchanged` (`StageStatus.SKIPPED` plus the marker in the accounting row) when the consistent snapshot's sha256 matches the last successfully uploaded backup and that upload receipt and snapshot are still present: it is a healthy no-op, not a failure and not a fresh upload. Operator evidence must keep run recency and upload recency distinct — recoverability evidence remains the last uploaded snapshot, never the most recent run row. |
| Migration that changes operational telemetry, receipts, retention, provenance, or recovery | Confirm expected/actual schema and recovery meaning. Ordinary business-schema migrations need only a no-surface-change reason. |
| Approval, retry, one-off run, enable/disable, apply, or other operator mutation | Apply the Operator-action boundary below. |
| Removal or rename of any supported item above | Apply the Removal contract below. |

Pure implementation refactors, test-only changes, prose-only changes, and internal CLIs that are not supported operator workflows may use `no surface change`, but the reason must name the preserved contract. Do not scan every Flask route or `execution/*.py` file and treat it as a product capability.

The explicit IR `--revalidate-only` CLI is a manual, source-bound recovery action
inside `execution/extract_kpis_from_ir.py`. Its owner is the existing IR capture
stage. It requires a complete pinned V16 historical manifest and records a
separate V18 processing attempt and artifact receipt. A failure leaves no partial
processed-section or candidate population and marks only that new attempt failed.
An exact replay requires both populations to remain intact. It makes
no provider call and no financial publication. The Operations workspace has no
control for this bounded action; the CLI receipt and `ingestion_runs` status are
its operator evidence. Candidate retention does not mean source review or
financial admission. Native execution requires the canonical-host operation
boundary; local migrated-database tests do not authorize it.

The bounded lock-filename repair has **no surface change**. Logical write-set keys,
ownership proofs, mutex rights and cleanup remain under the existing runtime owner.
Lock and transition-guard filenames of at most 255 filesystem-encoded bytes stay
exact. Longer components use the whole original filename's SHA-256 and retain
`.lock` or `.guard`. This can change a long Unicode name that a local filesystem
previously accepted. Deployment must use the existing coordinated sole-writer
boundary; mixed old and new lock-name versions do not prove mutual exclusion.
No alias lock, new operator action or deployment authorization is added.

## Projection and display contract

1. **Project from owners.** Extend canonical owners and adapters first. `src/operations/registry.py` compiles Scheduler tasks/wrappers, services, LLM/eval definitions, source policy, queue states, and the expected Alembic head. Do not copy current task names, purpose names, providers, routes, or schema heads into this directive or the renderer.
2. **Observe without side effects.** `src/operations/snapshot.py` may use only the caller-owned read-only connection and bounded typed receipts/files. Configuration, registration, historical execution, current runtime state, and freshness are separate facts.
3. **Disposition every domain.** Each material `OperationsRegistry` and `OperationsSnapshot` field has exactly one disposition in `src/pipeline/operations_panel.py`: a visible primary tab, a linked governed view, or a deliberate exclusion with a reason. Adding or removing a model field must fail the surface-completeness test until reviewed.
4. **Render truthful states.** A visible observation includes status/value, observed time, evidence-recorded time when available, safe evidence label, and complete empty/loading/missing/stale/invalid behavior. An empty successful read says that no records were found; it does not say healthy.
5. **Keep attention complete.** Any visible bad, invalid, stale, stopped, failed, blocked, or otherwise action-requiring governance state contributes to the headline attention model unless a tested rationale explicitly makes it informational.
6. **Keep linked views governed.** A linked diagnostic may satisfy the disposition only when it is reachable from the Operations workspace, uses the governed loader, and preserves the same truthfulness and sanitization boundaries.

## Removal contract

Removing or renaming functionality requires all of the following in the same coherent change:

- remove or update the canonical owner and typed projection;
- remove obsolete cards, rows, controls, links, copy, filters, and attention rules;
- keep retained historical evidence distinguishable from an active capability;
- test that the retired identity is absent and that no orphan route or action remains;
- preserve a truthful unavailable/deprecated state only when historical interpretation still requires it.

## Operator-action boundary

Observability does not authorize mutation. A control appears only when the underlying capability has its own authorization, validation, idempotency/concurrency contract, bounded execution, durable receipt, loading/error/retry state, and applicable confirmation. Destructive, enabling/disabling, production-write, or broad-run controls require their separate security and activation review. If any prerequisite is absent, render read-only status or an explicit unsupported state instead of a button.

## Required evidence

At minimum, record one Pull Request disposition and run the relevant set. The Pull Request block is a reviewer/agent checklist; CI does not parse checkbox selection. The deterministic guards are the owner-equality and surface-disposition tests below.

- `tests/test_operations_registry.py` for exact projection from canonical owners;
- `tests/test_operations_snapshot.py` for bounded read-only evidence, freshness, and fail-closed states;
- `tests/test_operations_panel.py` for surface dispositions, attention, sanitization, actions, accessibility, and responsive structure;
- `tests/test_comments_server_operations.py` and `tests/test_work_os_shell.py` for route/cache/loader behavior;
- `tests/test_ui_controls.py` and `tests/test_ui_tokens.py` when shared kit helpers or tokens change;
- browser acceptance for a visible or interactive change: primary navigation, each affected state, 375px and desktop layouts, keyboard/focus behavior, network completion, and a clean console.

A tested `no surface change` disposition must state which canonical owner and visible contract remain unchanged. Static configuration, a green subprocess, or a successful historical row is not current-health evidence.

### Current no-surface-change dispositions

Reviewed KPI re-extraction preserves the existing source-fact population owner,
explicit dry/apply boundary, immutable capture identity and completeness seals.
The admitted definition selects evidence from the same immutable document version
and raw bytes; population seals that selected run. Dry/apply/replay and rejection
tests cover these boundaries. No operator action, registry entry, scheduler,
service, schema or source authority changes.

Application read-performance changes preserve the existing Operations registry,
Jobs, Sources, Data and Actions boundaries. Independent panel loading, bounded
reads, cache-busy responses and retry controls change delivery and recovery of
read-only observations. They do not add an operator action, scheduler, writer or
service-health claim. Route and read-lifecycle tests cover these boundaries.

Company Desk loading and same-company Retry preserve the prior company identity
and evidence until the response identity validates. The additive selected-observation
lookup index changes query access only. It retains resolution revisions, current-head
selection, and the existing snapshot/readiness migration and rollback procedures.
No operator action, scheduler, writer, or source authority is added.

`execution/sync_list_type_from_holdings.py --apply --onboard-untracked` is the
primary operator surface for approving reviewed tracker holdings into the
research roster. It reuses `db.track_company` for SEC validation, issuer
registration, and onboarding, and requires the existing explicit `--apply`
mutation boundary. The scheduled morning job does not pass the opt-in flag.
There is no Operations-workspace control: the capability has no standalone
durable approval receipt or interactive confirmation state, so adding a button
would violate the Operator-action boundary. The existing Jobs projection and
portfolio-health views remain unchanged.

The reconciler reads current holdings only through the typed Tracker client
(`TrackerV1Client` portfolio snapshot plus securities), never a guessed Tracker
database path. Pins resolve from the product-state root of the configured
database; the checkout-default database is refused. Unavailable, partial, stale,
lagging, unvalued, unknown-coverage, or empty holdings, and an unreadable pins
file, make no `list_type` change and exit non-zero, so the morning run records
`stage_0a_list_type` as failed instead of a silent success. No operator action,
scheduler, writer, or source authority is added.

`issuer_fact_manifest.v2` extends the existing internal, explicit offline-produce/apply batch CLI.
It adds no scheduled job, managed service, runtime-health claim, or operator control. The canonical
Operations registry and its visible Jobs, Sources, Data, and Actions contracts therefore remain
unchanged; manifest validation, transactionality, and durable coverage receipts stay owned by the
ingestion boundary rather than the Operations workspace.

### Retired optional analytics and automatic advisor cadence (2026-10-23)

Disposition: **owner-approved local surface and schedule retirement**.
The separate Streamlit analytics shell, its toolkit, generated theme files,
exclusive theme generator and optional dependency entry are retired. Main Explore,
ViewSpec, the metric catalog, shared UI primitives and provenance-aware reads remain.
No source data, stored research or shared dependency lock is removed. Existing
synthetic Explore renders retain their exact bytes; interaction is not requalified
by that comparison alone.

Monthly automatic next-dollar/swap memo generation is retired from the project task
configuration. Requested generation remains through the existing CLI and dashboard
actions. Allocation calculations, model/prompt depth, budgets and saved memo history
remain. The calibration task's description no longer claims a preceding automatic
advisor run; its schedule and action remain unchanged.

Removing a task declaration does not disable an already installed Windows task.
The named monthly task's live disable/recovery action remains unexecuted and needs
the separate owner approval reserved for that operation. No other task, service,
source collection or live data changes follow from this local retirement.

### KPI definition-revision shadow census

`execution/audit_kpi_revision_shadow_census.py` is a supported manual, read-only rehearsal. The
operator supplies an explicit standalone SQLite snapshot, its snapshot manifest, and timezone-aware
effective, knowledge, and evaluation cutoffs. The command derives the complete active portfolio
population from the database, emits one hash-bound `kpi-revision-shadow-census/v1` receipt, and exits
nonzero because the receipt never authorizes activation. A missing, incompatible, changed, or
sidecar-active snapshot remains `unverified`; even a matching supported manifest records only artifact
identity and the producer's assertions. It does not establish production evidence authority.
The CLI binds the connection's main path to that manifest and file hash, requires no pre-existing
transaction, rechecks identity after the owned read transaction, then closes the read-only connection
and rechecks once more before emitting output. Base KPI rows missing current resolution authority stay
in the population with an exact blocking disposition rather than disappearing through the resolved
view. Unavailable roster or population schema remains distinct from an observed empty population.
An unparseable fact period is retained as an exact blocking disposition rather than omitted or inferred.

A manifest-matched, quiesced snapshot uses the central immutable reader role so the
verification read cannot create WAL sidecars. The existing sidecar and identity
checks remain mandatory before and after reading. `execution/audit_kpi_revision_reader.py`
compares the existing sourced time-series loader with the revision-aware projection
for one explicit definition and cutoff. It retains source locators, observation and
resolution revisions, duplicate selections and semantic breaks. Its receipt remains
HOLD and does not change the default reader or activate a cutover.

This capability has no schedule, service, retry control, database write, or Operations-workspace
button. Its current supported state is `hold`: deterministic resolver readiness is visible in the
receipt, while reader activation requires separately approved portfolio evidence and an explicit owner
decision. The CLI is the primary operator surface for this rehearsal; no current-health projection is
claimed from an old receipt.

### Captured IR event ingestion

The captured-feed CLI is an internal, explicit offline-produce/apply operation. It adds
no registered Scheduler task, managed service, network fetcher or operator action.
The Operations registry therefore has no new item to project. Existing Scheduler
ownership and lock receipts remain authoritative if a job is later registered.
Forward calendar coverage is deliberately surfaced beside its retained events using
`ir_event_runs`, source observation time, and the active tracked roster; it is not a
claim about provider health. Missing, stale and failed receipts cannot render a
verified empty calendar. `tests/test_ir_events_ingestion.py` and
`tests/test_ir_events_cli_unavailable.py` cover these boundaries and disabled apply.

### IR acquisition batch

The weekly IR discovery batch now treats an empty crawl, failed URL download,
or failed registration as a failed ticker. The failing-crawler retry includes
both zero-document names and names with a failed last crawl despite older
registered documents. The source status and batch exit code expose these cases;
no new scheduler task or operator action was added. The batch requires an
existing configured database and rejects the checkout-default database before
opening a source. A successful batch still means acquisition and optional
narrative processing only; it does not certify fact-extraction completeness.
Hybrid and list discovery now use the same inventory crawler. Partial crawls
retain available documents, expose page diagnostics, and retry discovery.
Categorizer exit zero must also reconcile every downloaded source URL with
registered documents. The batch invokes the existing bounded document-evidence
continuation before derived views, including when downloads are unchanged.
Its existing selector accepts an optional source-type filter; the IR batch uses
`ir_doc` so unrelated stored source formats do not block IR work. The existing
resume receipt binds that filter. It adds no second cursor or evidence writer. Failed or unfinished extraction
defers views. Missing inventory remains degraded but does not block views of
current extracted documents. Summary and narrative views share the full-text
owner's source-text projection. Financial admission remains with existing owners.
Official HTML earnings releases use the existing download, classification,
registration, and source-URL operation. Failed HTML classification remains an
acquisition failure. No new operation, listener, or scheduled LLM leg was added.

Narrative extraction, pending checks, and prompt anchors use one verified cache
envelope. The envelope binds all current source bytes and the extraction method.
An unreadable, changed, or missing preferred source produces an explicit context
gap. Legacy text caches remain retained but cannot supply prompt text.

Generated-summary KPI extraction is retired. The CLI, optional refresh step and
Explore extraction control are removed. Explicit reviewed manifests use original
documents through `extract_kpis_from_ir`; original supplement PDF capture remains.
Neither manual application nor numeric capture proves disclosure completeness or
semantic admission. No source collection or live scheduler change follows from
this source retirement.

### Legacy evidence backfill and managed IR byte admission

`execution/backfill_evidence_ledger.py` remains an explicit, bounded manual operation;
its CLI is the primary surface, with no scheduled job or Operations-workspace control.
Apply holds the exact target database-adjacent writer lock and a checkpoint lock
rooted at the artifact state location, shared across code checkouts. A validated
ancestor lock is reused only when it owns this exact target database. Exit 2 reports quarantined
items in the current batch, and exit 75 reports lock contention; exit 0 alone never
proves population completeness. Inspect `has_more` and the retained checkpoint.
Checkpoints bind the resolved database path, retain quarantined document identities,
and process unseen documents before bounded rotating retries. A legacy unbound
checkpoint requires a new task ID; do not alter its cursor to imply successful repair.
Do not loop unchanged failing batches merely because `has_more` is true. Restore or
recapture missing/mismatched source bytes under their own authority before retrying.
The path binding is not proof against an in-place database replacement; retain the
canonical state authority and its recovery/version checks.

Managed IR publication keeps its existing operation and visible receipt contract.
It now anchors retained bytes in the evidence ledger within the publication transaction
and verifies that foundation on replay. This does not establish extraction completeness,
semantic admission, or a current-health claim. Historical publication receipts without
that foundation require explicit reconciliation; changed verifier identity can require
re-preparing staged artifacts. **No surface change:** the canonical Operations registry
and visible Jobs, Sources, Data, and Actions contracts remain unchanged. Regression
coverage lives in `test_evidence_backfill.py`, `test_evidence_backfill_cli_guard.py`, and
`test_managed_ir_sources.py`, including quarantine recovery, contention, byte drift,
replay integrity, and transaction rollback.

The WIX and RBRK observation import CLIs, and the RBRK browser capture CLI, accept
`--reviewed-period-selection` with an explicit read-only `--db` for a new five-period
selection. Each selected period names an existing native `CurrentReportedPeriodReview`
by document version, source hash, publisher URL, and period end. The capture owner
reconstructs each review against retained source bytes and its current exact URL
before browser work or bundle output. The issuer must resolve through the existing
canonical issuer binding at the selection cutoff; a historical alias needs its own
approved binding. The fixed-cohort path remains available for
historical replay; WIX server-side capture remains unavailable. The selected five
are observations, not a certified latest-five window. Source-inventory completion,
exact document admission, financial fact admission, and reader checks remain
separate. A missing, stale, or conflicting review fails before output.

The existing `execution/capture_ir_authority_surfaces.py` request also accepts an
explicit MZ catalog POST surface for the NU results archive. This paragraph
supersedes the 2026-10-04 no-surface-change statement for that POST capability
only. The operator supplies one retained results-page GET surface, one years
POST surface, and one required document POST surface for each advertised year.
The years surface is mandatory in the capture request. It is non-required in
the authority evidence because it lists years, not documents. The POST body
is generated from the retained page's MZ endpoint and
category names; it selects `en_US`, published documents, and an exact year.
The request manifest binds each POST body hash. The existing content-blob and
source-observation ledger retains the manifest, exact POST bodies, and raw
responses. Missing years, a changed endpoint, a mismatched document URL set,
an authentication failure, or a POST redirect prevents an exhausted claim.
The operator must still verify the publisher's advertised scope and submit
the complete URL set through the existing `--request` JSON input. The same
`--db` and `--blob-root` inputs apply. Dry run remains read-only; `--apply`
uses the existing configured writer lane. Historical GET-only request hashes
and observation identities remain unchanged. A complete authority capture
does not certify document acquisition, reported-period coverage, or financial
facts.

`execution/sync_ir_source_inventory.py` reconstructs an `@2` MZ request and
response set from retained blobs before it adds publisher document URLs to the
existing candidate inventory. The capture must precede inventory completion.
A failed generic crawl page stays visible but is non-required only when the
reconstructed URLs exactly close the exhausted publisher surface set. Missing
or changed blobs, a wrong issuer, or a changed request or year set stop the
inventory before a write. Historical `@1` GET authority keeps its existing
candidate and receipt behavior.

### Recovery queue policy migration

Migration `0040_fmp_watchlist_recovery` admits automatic evaluation and watchlist
work in the existing FMP queue. It preserves stable work IDs, retained rows, indexes,
attempts, and events; provider budgets, circuit controls, and source-policy checks
remain operative. Claimed explicit requests require a nonblank request identity.
Schema upgrade belongs to the canonical database writer under the existing backup
and deployment procedure. Downgrade fails without deleting rows that require the
newer role/request constraints. No scheduler activation or new UI action is implied.

### Progressive document evidence continuation

`execution/process_document_evidence.py` provides a read-only plan by default and
an explicit bounded `--apply` mode for stored active portfolio, evaluation, and
watchlist documents. It captures matching retained bytes, runs supported deterministic
full-text extraction through existing owners, and refreshes only already-linked
source inventories. It performs no source crawl, LLM call, financial semantic
admission, or completeness initialization. Newest stored document IDs receive
priority; that ordering is not proof of the latest issuer disclosure.

The existing morning pipeline includes this deterministic stage, with an explicit
database and product-state root, bounded batches, and existing runtime accounting.
No additional scheduler task or LLM window is created. `--resume` retains an atomic
database/scope-bound receipt and cursor under the product-state Operations runtime
directory. A failed item remains in the pending set; completed input/extractor
versions replay without another extraction. Structural scope mismatch fails closed.
The exact target database-adjacent writer lock and a product-state-root receipt
lock coordinate across code checkouts; inherited ownership is reused only for
the same verified target.

The JSON result is the primary detailed operator surface: it distinguishes capture,
extraction, already-covered, quarantine, unsupported, failed, and not-attempted
outcomes, plus missing source inventory. Exit 2 indicates degraded/unfinished proof;
75 indicates contention. The existing morning stage status exposes degradation,
while the receipt explains individual documents. Do not interpret a stored batch
receipt as current proof after inputs, extractor versions, or inventory scope change.
No new Operations-workspace action or health badge is introduced.

The existing dashboard refresh and IR-refresh actions execute the deployed code root
with the application-managed Windows interpreter while retaining the configured
product-state root and write ownership. A missing managed interpreter returns an
explicit unavailable response without starting a job; global Python is not a fallback.

Historical accession-key documents use the dedicated append-only SEC binding/fact-match
repair owners, not a hash overwrite. Those owners' isolated-target restrictions remain
in force. Restoring unavailable original bytes, bootstrapping issuer authority and
source inventories, semantic admission, and production cutover require their own
evidence; this continuation cannot imply those steps passed.

### Transcript commitment-scan evidence repair

`execution/audit_commitment_scan_evidence.py` is the supported manual, read-only inventory for
selected active-portfolio transcript evidence. It requires an explicit database and project root,
uses a query-only connection, and emits stable reason codes for missing artifacts, hash mismatches,
missing or invalid acquisition binding, typed scan coverage, and complete scans. Its receipt is an
observation only; it never creates acquisition lineage or authorizes a repair.

`execution/extract_commitments_from_transcript.py --auto --reaudit-invalid-evidence --ticker TICKER`
is the explicit bounded repair surface for legacy-unobserved or invalid scan evidence that still has
an exact authorized acquisition binding. Ordinary automatic extraction continues to exclude those
states. The repair uses the governed `saydo_commitment_extract` route and appends immutable segment
observations and output receipts; it does not overwrite historical receipts, admit unreceipted bytes,
or clear missing/hash-mismatched artifacts. A single `--transcript-id` remains the narrower explicit
target.

Neither command adds a scheduled job, managed service, current-health claim, or Operations-workspace
button. Their primary operator surface is the CLI because the re-audit requires a deliberate bounded
scope and the audit can be expensive over large retained artifacts. Any future UI control requires a
separate activation review under the Operator-action boundary.
### WIX history correction

`execution/repair_wix_history.py --db <explicit-target> prepare` produces a private,
immutable review plan from complete current tracker holdings and transaction pages,
the exact owner decision, and retained before-images. It never writes the database.
The plan freezes any existing linked owner checkpoint and expires after one hour or
at the UTC date boundary. `apply --plan <file> --approved-sha256 <fingerprint>` uses
the exact database-adjacent writer lock, revalidates sources and target identity,
and atomically corrects the lifecycle while superseding the invalid generated note.
Migration 0044 retains a duplicate lifecycle identity through an immutable supersession
link; canonical active readers exclude it, while direct historical lookup retains it.
Original note text and all affected before-images remain in correction provenance.
The replacement observation is advisor-authored and explicitly owner-review-pending.
No AVDV proceeds attribution, investment grade, or owner lesson is inferred from trades.

This is a manual recovery command, not a scheduler or dashboard action. Production
use requires the exact reviewed target/plan and the canonical host's verified backup
and deployment procedure. Failed compare-and-swap, stale evidence, ambiguous new
purchases, invalid account coverage, or transaction failure leave records unchanged.
The CLI emits a typed failure category without source payloads. Keep its private
plan outside public artifacts; prepare again after changed evidence or migration.

### Factor and rate calculation repair

The existing business-factor refresh resolves an explicit/configured database,
uses materialized holdings rather than the tracked roster, and shares the target
writer lock. Factor admission binds current thesis, business mix and taxonomy
hashes; holdings timestamps and the existing 48-hour cache policy remain operative.
`execution/compute_macro_sensitivities.py` writes immutable, input-bound estimates
under migration 0041. Legacy unversioned rate rows remain retained but are excluded
from current rate conclusions; old risk snapshots do not establish an admitted beta.
Rate shocks in basis points are converted to percentage-point changes before using
a return-per-percentage-point coefficient. Canonical-host migration, recomputation
and fresh reader verification remain operational steps; local fixtures do not prove
that live legacy values have been replaced. No new scheduled window is added.


### Collection evidence read surface

The manual SEC filing-inventory collector reads `EDGAR_USER_AGENT` from the process
environment first, then reads only that key from the configured project env file on
each invocation. An absent contact uses the existing public default. The collector
does not import other private settings into its process environment. SEC 401/403
hard stops return a stable `blocked`/`sec_inventory_hard_stop` JSON result with
`retryable: false` and exit 2; the existing identity hold remains distinct. This
status does not by itself identify the cause. A selected contact with header
controls, non-Latin1 characters, or a nonblank length outside 8–512 characters is
rejected before transport with `blocked`/`sec_contact_configuration_invalid`,
`retryable: false` and exit 2; neither contact value nor a value-bearing cause is
emitted. This does not retry acquisition, assert source coverage, or add a
scheduled action.

The manual inventory collector timestamps each successful SEC response after its
bytes arrive. A source observation records that response time separately from its
later evidence-recording time. Package `state.v2.json` retains each successful
response hash and original clock immediately, even when the next component fails.
It also pins the acquisition config and collector version; an incompatible or
malformed replay returns `blocked`/`sec_inventory_checkpoint_invalid`,
`retryable: false` and exit 2 before source network or publication. Preflight
verifies every referenced v2 component; missing or hash-conflicting bytes and
future retrieval clocks are malformed replay. Resuming a compatible component
does not claim a new HTTP retrieval. Older `state.json` checkpoints retain their
bytes and identity, but have no retrieval clocks. Their entries are refetched
within `--package-limit`
before they can support new source observations; file modification times are never
promoted to retrieval evidence. A failed component remains deferred while any
successful sibling stays available for exact-byte resume. The operator still
uses the same manual CLI and output fields; this changes no
dashboard action, schedule, provider, database schema, or approval state.

Settings distinguishes authorization from observed SEC coverage. Portfolio, evaluation,
and watchlist retain automatic source authorization. A sealed SEC inventory defines the
listed native-filing population; immutable document/source identities, exact-byte location
receipts and successful extraction locators prove individual captures. CompanyFacts is one
aggregate snapshot. Missing, unavailable, unsealed and partial evidence remain explicit.
A covered historical population has **unknown current freshness**: capture age is displayed,
with no invented universal SEC expiry or inference from an Operations heartbeat.

FMP timing/backlog detail derives from the recovery ledger. Migration
`0045_fmp_recovery_receipts` adds an immutable final run receipt, separate from events and
attempts, with expected work, attempted/reused proof, unresolved work and typed outcome.
The existing 24-hour FMP freshness policy governs receipt age. An interrupted run has no
terminal receipt until finalization; reusing a finalized run ID for new execution is rejected.

Operations headline attention includes these same derived FMP/SEC evidence gaps and links
to Settings. Covered historical populations with unknown freshness are informational gaps,
never a green current-coverage claim. No new collection action, scheduler, refresh control,
network permission or production activation is introduced by this read surface.

### Qualitative common-drawdown inspection

`execution/common_drawdown.py` reads an explicit existing database and emits
current or paired scenario evidence. It cannot apply trades or modify holdings.
Factor admission, constituent-weight coverage, source dates and unknown ETF
publication currency remain visible; missing after-state coverage cannot be
presented as an improvement. The WIX/AVDV target band remains an unverified
scenario input. Synthetic replay lives in `tests/test_qualitative_stress.py`.

### News collection failure state

The existing Yahoo journalism adapter remains the default free general-news leg;
paid web discovery remains opt-in. A Yahoo transport or response-container failure
now yields partial completion (exit 2), while valid rows from other feeds remain
persisted. Any persistence failure yields exit 1. A completed attempt does not
certify source completeness. Rejected provider diagnostics use the canonical
structured redactor before storage; article identity retains nonsecret URL query
parameters. No new source or scheduled action was added.

### Captured foreign-source normalization

`execution/normalize_foreign_filings.py` now requires an explicit database,
frozen exact-document input manifest and new immutable receipt path. Dry-run is
read-only. Apply holds the existing target/package locks and publishes only
selected captured-source facts through the shared source repository. HOLD means
prerequisites failed; PARTIAL includes any committed source progress but does not
claim canonical semantic binding or decision-grade consumer readiness. Native
packages still require authoritative sealed inventory and the qualified offline
processor. This command performs no source acquisition, scheduler activation or
whole-corpus canonical population.

Before source publication, apply establishes the selected documents' recorded-subject
bindings from the existing canonical issuer registry. Unknown or conflicting identities
stop the run. This prerequisite is a separately committed, idempotent stage; its actual
progress remains in the receipt if a later source publication fails. It grants no metric
semantic admission.

### Source measurements and foreign-source comparison

The shared HTTP clients append actual attempt measurements with their source-call rows
under migration `0047_source_regime_measurements`. Missing regime attribution, costs,
record counts and operator time remain unknown. Dashboard logical-call totals exclude
the additional physical-attempt rows, avoiding double counting. Persistence failures
remain visible through the existing HTTP event.

`execution/attribute_source_cost.py` verifies an explicit retained canary selection and
reports measured and missing evidence. `execution/backfill_foreign_oracle.py` compares
explicit sealed source observations with independent counterparts through the shared
fact reader and, when supplied, a verified ontology snapshot. Empty inputs, missing
counterparts, self-comparisons and unknown completeness cannot pass. Both are manual
diagnostics; they introduce no schedule, acquisition, dashboard action or activation.


### Actual SEC execution receipts

Migration `0046_sec_execution_receipts` records actual apply requests, running attempts,
and immutable terminal results from the native capture and inventory synchronization
writers. A retry is a new attempt of the same scope-bound logical request; replaying an
identical terminal result preserves its original timestamp. An interrupted attempt remains
completion unconfirmed. A completed batch never proves current issuer coverage or process
liveness. Dry runs and pure SEC plan/admission functions remain database-write-free; no
historical scheduling state is backfilled.

Settings uses the existing canonical transient-fetch assessment reasons to distinguish
actual deferred native work from other failures. Execution details bind selected documents
and snapshots; mismatches with the current population are explicitly historical. Missing
or invalid terminal evidence contributes to Operations attention. Exact captures and
source inventory remain the coverage authorities, with no universal SEC freshness TTL.

### Sealed canonical growth rendering

The existing internal `execution/render_three_regimes.py` action accepts
`--input-manifest`, `--manifest-sha256`, and `--output-dir` for an explicit closed
snapshot and hash-bound source inventory. It reconstructs the migrated canonical
growth projection for the fixed cohort under all three source regimes and writes
immutable, provenance-bearing artifacts. Excluded canonical winners remain
unavailable; this action does not choose an alternate source. Full acceptance stays
`HOLD` with a nonzero exit while report/DCF/valuation migration, acquisition
completeness, regime-specific resolution, and OS isolation evidence are missing.
This extends the internal offline action only: no Operations control, schedule,
production write, or managed activation is added.

### Grading database authority

`execution/grade_bear_cases.py` now accepts `--db` for an explicit existing
fixture or approved retained database; omission resolves the configured database
through `db_paths.require_db_path`. A checkout-default or missing database fails
before materialization or grading. The same path is passed to prediction stores,
corpus reads and calibration, and scoped through internal LLM bookkeeping with
restoration on failure. No scheduler, Operations control or live grading is
activated by this change. The targeted authority tests exercise explicit fixture
selection, refusal of checkout state, and context restoration; they do not certify
the remaining legacy financial corpus or qualitative grading accuracy.

`execution/grade_decisions.py` likewise requires the configured existing database,
with `--db-path` / `--db` for an explicit override. It preserves the price-only
verdict rules while admitting only same-instrument, quote-currency-bound,
split-and-dividend-adjusted observations within the shared market-price age
limit. Missing or contradictory price evidence leaves the decision pending and
does not emit calibration. Successful outcomes retain a versioned input manifest
in their notes; source capture freshness remains explicitly unverified. This
changes the existing manual grader only, without activating a run or schedule.

### README application feature retired (October 25, 2026)

The owner approved removal of README generation, judging, apply and status
collection. The CLI, two active model purposes and exclusive eval registrations
are removed. The former action and status routes return 404. Operations has four
tabs and performs no README repository-evidence scan. Manual README editing stays
outside the application. Existing README bytes, candidates, receipts, call records
and migration history remain. Retired judge calls retain their historical
meta-purpose classification. No live state or scheduler was changed.

### Automatic decision prompts retired from source (October 25, 2026)

The owner requested basic logging and decision tracking without automatic coaching.
The decision-nudge runner, module, source task and wrapper are removed. New weekly
packets do not create missing-field decision prompts. Old `dn` callbacks are inert;
a pending `decision_fill_in` does not consume the owner's next message or modify
its historical pending row. The raw note and explicit typed decision logging paths remain. The later Notes
amendment above removes pledge parsing and historical packet actions.

Basic frontend capture no longer starts a challenge or an unsolicited answer job.
It retains note ingestion. Explicit typed decision actions own decision writes.
Explicit targeted questions use the existing chat engine and backend skills.
Canonical-host task retirement remains a separate unverified deployment step.

`execution/grade_predictions.py` uses the same explicit/configured database
boundary. It grades only uniquely identified, admitted revision-aware KPI facts
known at the batch cutoff; ambiguous names, unsupported concept bindings and
unit mismatches remain pending. Retained notes bind the source and target inputs.
A short conditional publication checks the complete loaded prediction, preserving
newer owner edits and existing outcomes. Future-made predictions are excluded;
extraction calibration retains its existing malformed-input formula and excludes
failed outcome writes. This extends evidence and controls for the existing manual
action only; no grading run, service or schedule is activated.

### Canonical report and valuation readers

The existing report financial tables read admitted canonical observations at one
knowledge cutoff, retain their source manifest, and show unavailable cells when
fiscal identity, units or comparability are unproved. Current P/E and P/FCF use
comparable annual windows of reported facts plus separately captured market
capitalization. Annual consensus estimates and historical provider ratios retain
distinct bases; unlike bases cannot establish a valuation comparison band.
These read surfaces add no operator action, schedule, acquisition permission or
live cutover. Source-population completeness and activation remain separate gates;
positive synthetic reader tests do not certify decision-grade coverage.

### Canonical DCF statement inputs

`execution/build_redesigned_dcf.py` now reads `src/sources/dcf_statements.py`,
which resolves exact reported statement observations through the existing canonical
fact and provenance readers at one cutoff. Missing, semantically changed, partial,
or non-primary inputs fail closed rather than falling back to provider cache data.
This changes the inputs to the existing explicit DCF build only. It adds no
operator action, scheduler entry, managed service, source acquisition permission,
or production activation; the Operations registry and visible workspace contracts
remain unchanged. `tests/test_dcf_canonical_statements.py` and
`tests/test_redesigned_dcf_smoke.py` exercise the admitted and rejected boundaries.

### DCF retained-evidence repair

The existing FCFF refresh accepts `--current-assumptions` to use the current
assumption file instead of saved Dashboard edits. The default preserves workbook
edits. This option cannot be combined with an imported input workbook. It adds
no collection, deployment, promotion or publication authority.

Reviewed native statement roles use the same provenance resolver as legacy
statements. The model requires a complete latest fiscal year and the current
cash, debt and diluted-share bridge. Optional expense breakdowns and unused
historical capital metrics do not block the build. Missing historical values
remain unavailable. Generic model receipts retain exact source observations,
explicit unit conversions, effective inputs and replay hashes. Readiness still
requires complete admitted evidence and accepted scenarios. Selected-input proof
is bounded without changing the verifier byte limit or rewriting old runs; the
workbook retains the historical evidence population.

The existing hosted Windows application CI job also requires the retained DCF
reader, builder, recipe and workbook evidence cases. A missing or skipped required
case fails that job. This adds verification coverage without a production-host
test runner or a new operator action.

### Canonical evaluation snapshot

The existing evaluation report snapshot now projects admitted financial cells and
captured market context at one explicit cutoff. It retains exact cell lineage for
annual, TTM, margin, and CAGR displays; unavailable, stale, malformed, mixed-
currency, or semantically incompatible inputs remain unavailable. This is a
read-only report projection. It adds no operator action, scheduler, managed
service, source acquisition permission, or production activation; the Operations
registry and its visible workspace contracts remain unchanged.

### Canonical soft-rule financial reader

Soft-rule evaluation now reads reported financial quarters through
`src/sources/canonical_financial_series.py` at one explicit cutoff. It retains admitted
observation and definition lineage; unavailable, stale, semantically changed,
mixed-currency, or incomplete series remain unresolved. This only changes the
existing local evaluator's read path. It adds no operator action, scheduler,
managed service, source acquisition permission, or production activation; the
Operations registry and visible workspace contracts remain unchanged.

### Canonical cockpit fundamentals

The existing cockpit fundamentals cache now reads admitted reported financial
series at one explicit cutoff and retains source manifests for its displayed
revenue growth and free-cash-flow margin. Rejected, malformed, incomplete, or
incompatible series remain unavailable; the existing refresh command and cache
contract are retained. This adds no operator action, scheduler, managed
service, source acquisition permission, or production activation; the
Operations registry and visible workspace contracts remain unchanged.

The same existing morning stage also materializes a bounded cockpit file-input
snapshot under `.cache/` for FMP profile, valuation-basis, earnings-calendar,
and holdings inputs. The cockpit continues to read the original source files on
a per-ticker cache miss or invalid entry; source authority and freshness
semantics do not change. This adds no operator action, schedule, managed
service, source acquisition permission, or production activation; the
Operations registry and visible workspace contracts remain unchanged.

### Canonical revenue year-over-year computation

The existing metrics engine can now persist an admitted canonical revenue
year-over-year derivation with its output observation and sealed input lineage.
It remains part of the existing local computation path: missing, ambiguous,
incomparable, incomplete, or cutoff-ineligible quarterly inputs produce an
unavailable computation rather than a derived value. This adds no operator
action, scheduler, managed service, source acquisition permission, or
production activation; the Operations registry and visible workspace contracts
remain unchanged.

### Valuation evidence preflight and artifact database handoff

`execution/valuation_preflight.py` is an internal read-only diagnostic over the
existing persisted valuation and canonical fact readers. It takes an explicit or
configured database authority and reports typed blocked/unavailable reasons; it
performs no acquisition, model promotion, job enablement or provider retry.
It is deliberately excluded from interactive operator controls: it has no
mutation capability or independent runtime-health claim. Allocation/advisor gates
consume the same evidence projection. The canonical Operations registry and Jobs,
Sources, Data and Actions projections remain unchanged. Dispatcher freshness and
dirty-artifact child database handoff and strict queue availability checks tighten
existing execution contracts without adding a task, schedule or write lane.
Focused preflight, dispatcher and artifact regression tests establish this
no-surface-change disposition.

### FMP owner admission

The shared FMP adapter and shared HTTP FMP lane read the nonsecret policy named by
`EARNINGS_SUMMARY_FMP_POLICY_FILE` before admission and each network attempt.
The path must be absolute and outside the deployed code root. The bounded JSON
schema is exactly `{"schema_version":1,"enabled":false}` (or `true`). An unset
setting preserves existing admission; a configured missing, invalid or unreadable
file fails closed. Local denials are typed nonretryable `provider_disabled_by_owner`
or `provider_admission_invalid`, never an authentication failure or fabricated HTTP
attempt. Redirect targets use the same check, including redirects from other hosts.
There is no automatic provider probe to reverse an owner opt-out.

Activation belongs to the existing external environment authority resolved by
`runtime.secrets.project_env_file`, not a checkout config or a new policy database.
The managed job runner loads that environment before copying it into each child;
the dashboard loads it through `configure_runtime_db` at startup. An already-running
service needs its approved restart to acquire a newly added pointer. The loader
preserves existing process variables (`override=False`), so activation must verify
that the effective pointer agrees with the reviewed external file; setting a Machine
or NSSM variable alone does not prove child propagation. Once loaded, policy-file
content changes apply to subsequent admission checks without restarting. Replace
that file atomically; incomplete updates deliberately block. This code change does
not activate the flag, restart an owner, or change schedules or credentials.

Automatic news collection does not turn an owner/config denial into per-ticker paid
web discovery, even when the fallback scope includes that ticker. Explicit manual
`--source websearch` and independently configured additive feeds/scoring retain their
existing policy. Calendar `--force` overrides the subscription-tier gate only. Its
wrapper still runs expected-earnings fallback, and retains a nonzero first-step exit
rather than reporting fallback success as overall success. Retained FMP caches are
not deleted or relabeled as freshly acquired issuer facts.

Disposition: the CLI's typed denial and existing job failure surface are primary;
there is no new dashboard action or provider-health badge. Existing source readiness,
source receipts and Operations registry remain authoritative; this flag proves no
source completeness. Dedicated FMP fetchers use `FMP_CLIENT`; the macro FMP seam
is already disabled. Raw third-party transports outside this shared adapter are not
a host-wide network firewall and must use this same admission boundary if an FMP
lane is added. Hermetic transport, news and calendar fixtures cover denial and hot
changes; the BAT execution fixture additionally requires Windows qualification.

### Native MELI reported-table source publication

`backfill_fulltext_evidence.py --source-lane evidence_native --document-version-id <id>`
is an exact-document operation. It neither reads nor advances the global batch checkpoint;
other captured documents remain untouched. Legacy `--document-id` remains a separate lane.

`publish_meli_reported_tables.py` is a bounded manual source-publication CLI, with dry-run as
the default and `--apply` as its explicit append boundary. It requires an explicit database,
current sealed SEC inventory/accession, primary native document version, qualified native
HTML extraction run, and allowed local content roots. It never acquires data or calls a
provider. Its current recipe supports a June 30 10-Q whose table explicitly reports the
six-month duration (a missing SEC capture start date is derived from that header, and a
conflicting start date fails) and exactly
three current-period rows: H1 NIMAL, issuer-reconciled available cash and investments,
and total debt including operating leases. Recipe v2 retains the raw percent and
USD-millions values, units, source tokens, table headers and definition commitments.
Its versioned representation conversion publishes ratio (percent ×0.01) and USD
(USD-millions ×1,000,000), with raw/normalized values and the exact multiplier in
each immutable source locator and a distinct source-definition/cell identity.
Dry-run dispositions expose both representations. No analyst cash allocation,
lease adjustment, canonical admission, or financial estimate is performed.
Prior recipe observations remain immutable. A changed/missing/ambiguous header,
definition, row, or scope is rejected.

The CLI emits a closed three-member captured/rejected population. Apply appends the
scoped extraction's disposition nodes and `SourceFactRepository` publication atomically;
an identical rerun reuses the immutable publication. Exit 0 means all three source members
were captured, exit 2 means a partial/rejected population, and exit 3 means unavailable
prerequisites or invalid evidence. The seal closes only this named population: it does not
upgrade whole-document extraction coverage, claim canonical metric admission, or make a
valuation eligible. Source-definition commitments preserve management wording and exact
native evidence locators. Effective-dated ontology definition/mapping/binding, canonical
resolution, approved model-role assignment, remaining reported inputs and dated model
assumption/scenario review remain separate producer and consumer prerequisites.

Disposition: deliberate exclusion from interactive Operations controls. The existing Jobs,
Sources, Data and Actions registries remain unchanged; no scheduler, managed service or
background retry is added. CLI diagnostics and immutable scoped publication receipts own
this manual operation. `tests/test_meli_reported_tables.py` verifies native identity,
raw-byte/locator replay, semantic rejection, dry-run, append/replay and absence of fabricated
legacy documents or canonical-admission claims. Existing full-text tests retain the global
batch behavior. No browser or service change is made.

### MELI verified refresh: explicit assumptions artifact

The existing MELI refresh operation now requires a separately configured reviewed
assumptions artifact. Pass `--meli-assumptions-path <approved-state-file>` to
`execution/refresh_dcf.py --ticker MELI`, or set `DCF_MELI_ASSUMPTIONS_PATH`.
The existing explicit/configured database authority remains separate. The
subprocess receives both authorities unchanged; it never infers an artifact root
from the database parent or falls back to checkout `data/` or a runtime junction.
The exact artifact path and content hash are retained in model provenance.
For MELI, the explicit package selects the specialized recipe even in a clean
checkout. Before dispatch, the parent validates its request shape, ticker and
recipe and rejects conflicting or malformed local family hints. It passes the
captured SHA-256 as `DCF_MELI_ASSUMPTIONS_SHA256`; the child validates that hash
against the same bytes it parses, before opening the database. This routing
check does not establish fact admission or scenario acceptance. A bulk refresh
continues using each other ticker's existing routing independently of this MELI
package.

A verified artifact contains an `input_evidence` request with exact canonical
reported-fact references, a sealed research snapshot and the complete effective
forecast vector (including discount rates). Existing producers must first admit
reported observations, governed metric definitions and bindings, then seal the
resolution/research snapshots with current acquisition and extraction coverage.
The fixed MELI recipe computes TTM values from reported fiscal-year/current-YTD/
prior-YTD operands and computes non-credit fintech revenue and the corporate cash
bridge explicitly. Those calculations are not admitted as reported facts. Metric
definitions must prove the supported fiscal calendar, financial scope and unit;
unknown or mismatched definitions fail closed. No automatic role binder or
production fact bootstrap is provided by this change.

The artifact also requires a dated review bound to the exact actuals and effective
forecast vector, with explicit NIMAL, aggregate-profit, D&A and capital-spending
comparators and variance rationales. The cash bridge uses the issuer's available
cash/investments and total-debt reconciliation pools. Current and non-current
operating-lease liabilities are separately reported inputs; their sum is a model
calculation removed from total debt because native FCFF expenses rent. Finance
leases remain inside financial debt pending their capex/D&A treatment. Credit
cash, operating cash reserves and credit-funding debt allocations are explicit
reviewed assumptions, never reported surplus or non-credit balances. Allocations
must be nonnegative; cash allocations together cannot exceed the disclosed cash
pool, and credit-funding debt cannot exceed total debt less operating leases.
Their pool comparators and rationales are part of the same dated review. The net
bridge is available cash minus credit cash and operating reserve, minus financial
debt, plus allocated credit-funding debt. This retains owner/analyst forecasts as
assumptions rather than treating source freshness as approval. The numerical
engine and original scenario formulas remain unchanged. Model output is replayed
against its inputs before persistence and by readiness consumers. The owning
upsert retains MELI's timezone-aware calculation timestamp with microseconds;
readiness retains strict ordering against the earlier input verification clock,
without tolerating future inputs to accommodate SQL timestamp truncation. Missing or
changed artifacts, incomplete coverage, unadmitted inputs, absent review or a
replay mismatch block verified promotion. A verified base model still reports
`scenario_acceptance_unverified` and is ineligible for allocation; it does not
certify bear/bull assumptions or probabilities. Draft calculations retain their
separate labeled, non-promoting `.tmp/` path.

This tightens the existing internal refresh contract; it adds no Operations
button, schedule, source-acquisition permission, provider invocation or production
activation. The focused MELI recipe tests exercise real publication, ontology,
binding and resolution authorities; source-package completeness is an explicitly
isolated boundary in those fixtures, with separate inventory checks. Routing,
provenance, model-replay and readiness tests cover the changed contract. Passing
those tests is not a claim that the production source population is complete.


### MELI derived-scenario terminal gate

The MELI builder rejects every derived scenario before workbook save or scenario
snapshot emission unless terminal loan growth equals terminal earnings growth and
the Gordon retention charge equals the equity required to fund that growth.
The base-input recipe and scenario builder share the numerical owner's validator.
Invalid/nonfinite terminal inputs fail; growth and ROE are not automatically
clamped into apparently valid assumptions. Historical generic and thesis delta
sets may therefore block a build even when the base input receipt verifies.
No forecast, scenario probability, or owner thesis is changed by this gate.

This is mathematical validation, not scenario approval. The existing
`scenario_acceptance_unverified` allocation blocker remains. Explicit approved
scenario/prior authority in the reviewed assumptions package is not yet supported;
repository-relative scenario fallback is not promoted to an approved authority.
Disposition: no new operator action, job, service, retry or UI surface. The existing
MELI refresh action now fails closed for inconsistent derived scenarios, preserving
an existing workbook. `tests/test_meli_scenario_consistency.py` verifies the failure
cases and a mathematically coherent synthetic case; emission/parity tests retain
coherent isolated fixtures.

### Explicit lexical-only research snapshot population

`execution/populate_research_snapshots.py --projection-mode lexical_only` is an
explicit, provider-free retrieval projection choice. The default `semantic` mode
still requires an exact vector projection and embedding promotion; missing evidence
never selects lexical-only automatically. This choice concerns retrieval only:
issuer/source acquisition, processing completeness, financial semantic admission,
canonical fact resolution, exact corpus membership, and lexical sealing remain
required under the existing authorities. It does not complete missing facts,
refresh a forecast, or approve scenarios.

Preview with the approved explicit `--db`, `--cutoff-at`, `--recorded-at` and optional
`--issuer-id`. For apply, repeat that scope and `--projection-mode`, pass the returned
`--input-commitment-sha256` and `--plan-commitment-sha256`, and add `--apply` through
the existing managed SQLite bootstrap. Both commitments bind the selected mode;
a mode switch refuses the old pins before writes. Lexical-only requests omit vector
and promotion coordinates and have distinct identities; retained semantic identities
are unchanged. There is exactly one terminal per issuer, K/O, and Analysis Evidence
Scope identity when present. An unscoped request retains its existing coordinate:
`research_snapshot_terminal_scope_conflict` blocks a second terminal, including a
mode switch. This operation does not supersede an existing terminal or alter that
scope. Replay verifies the existing seal through the public source verifier;
terminal verification infers the persisted mode, reassembles that exact request, and
performs the same lineage checks. No schema, store, service, schedule, provider, or
new dashboard action is introduced. A preview is an assembly plan, not a successful
sealed-source verification receipt.

### Analysis Evidence Scope planning and use

`execution/plan_analysis_evidence_scope.py --db <approved-database> --request <request.json>
--scope-receipt <receipt.json>` is a manual, read-only selection operation. Run it
through the managed SQLite bootstrap. The request is an `AnalysisScopeRequest` with
issuer, purpose, inventory key, sorted required period ends, knowledge cutoff,
observation cutoff, and optional extra accession/reason pairs. Latest-period
inclusion is the default. The command requires a current, complete authoritative
SEC inventory. It writes one immutable output receipt with no replacement of its
request, database, or an existing conflicting artifact. It does not fetch reports
or write database rows. Its result reports `selection_only_not_model_ready` and
research-document, package-dependency, and outside-scope counts.

The receipt retains every expected document in the selected inventory. Primary
filings are research documents. All other selected package members are required
capture dependencies. Outside documents retain explicit reasons and visible
coverage gaps. Selected periodic packages include known amendments. Missing or
ambiguous required periods and unavailable current-report amendment linkage fail;
selection never invents reporting dates or relationships.

The optional `historical_reconstruction` request selects reviewed original 6-K
financial subjects under a separate public cutoff. It requires sorted exact
authority observation/hash references and original document-version selections.
Latest-period selection and extra accessions are disabled in this mode. Physical
knowledge and observation clocks retain their actual values. Stored SEC metadata
must replay acceptance times; issuer identity must also be visible at the
observation cutoff. Missing clocks, changed originals and unstable metadata fail.
This remains a source selection operation. Financial Research Snapshots return
`historical_research_fact_source_closure_unavailable` until selected reported and
derived facts prove the same historical source boundary. No scheduler, service or
interactive Operations control changes.

Use the receipt through the existing manual interfaces:

- `execution/populate_document_processing.py --analysis-scope <receipt.json>` accepts
  it for a dry-run. Apply uses the scope embedded in the admitted request through
  `--admission-receipt`; passing a separate `--analysis-scope` to apply is rejected.
- `execution/build_grounded_search_corpus.py --analysis-scope <receipt.json>` uses
  it instead of `--inventory` or `--coverage-inventory-key`. All selected package
  members must be captured. Only primary research documents enter the corpus.
  The scoped corpus key must equal the receipt's `scope_id`
  (`analysis-scope:<sha256>`).
- `execution/populate_research_snapshots.py --analysis-scope <receipt.json>` uses
  it for planning and committed apply through the existing input/plan commitment
  checks. Processing, corpus, and research primary document sets must match exactly.

These operations retain their explicit database, clock, locking, immutable receipt,
and apply requirements. New operations require the current inventory. Internal
verification of a stored artifact can reconstruct the inventory visible at its
original scope observation cutoff. No CLI permits historical verification to
authorize a stale write. Research terminal identity includes the scope identity;
distinct purposes do not replace each other's artifacts. Scoped artifacts do not
count as full-population readiness.

This is an internal manual CLI capability. The existing `OperationsRegistry`,
`OperationsSnapshot`, and Operations workspace controls remain unchanged. There is
no new dashboard button, background job, provider activation, schema, financial
admission, valuation update, or production-state change. Selection and successful
capture alone do not establish model readiness. The focused analysis-scope tests
own selection, retained reconstruction, missing dependency, processing-lane, and
corpus consistency checks.
The same command accepts `--source-publication-reference-clock publication_created_v2`
for current research that includes earlier publications.
This mode uses the verified publication creation clock; it preserves the actual
recorded/sealed clock and all publication graph checks. The default `cutoff_v1`
preserves legacy identities and commitments. Repeat the exact clock mode in
dry-run and apply; V2 has a distinct snapshot identity and bound commitments.
Changing the clock mode does not replace a retained terminal or bypass
`research_snapshot_terminal_scope_conflict`. Retained-header verification
reconstructs the persisted clock mode. This adds an option to the existing
operation, with no new database, service, schedule or write authority.

### Bounded accession capture

For 10-K, 10-K/A, 10-Q, 10-Q/A, 20-F, 20-F/A, 40-F and 40-F/A, the SEC
submissions `reportDate` is the source-declared reporting-period end. The inventory
parser accepts it only as a real `YYYY-MM-DD` calendar date. The expected primary
filing and financial-report package children carry that date at UTC midnight as
`period_end`. SEC submissions
does not establish `period_start`, which remains unknown. A blank `reportDate`
remains unknown and cannot qualify a consumer requiring a dated filing. Filing
date and acceptance time never substitute for the reporting period. Other forms,
including 6-K and 6-K/A event report dates, remain outside this qualified mapping.

The expected-document payload, including `period_end`, is committed in the
immutable inventory snapshot. A corrected mapping requires a new inventory
revision and a new capture checkpoint scope; retained SEC responses keep their
original acquisition identity and collector version. Already captured identical
filing bytes with conflicting period metadata fail native replay and require a
separately governed immutable correction, not an in-place date update. This
collector has no executable same-byte native period-metadata correction route;
an affected capture remains blocked pending that correction. This mapping adds no
automatic capture, operator control or valuation admission.

`execution/capture_expected_sec_documents.py --accession-number <SEC-accession>`
selects exact dashed accession numbers within the supplied current, completely
sealed authoritative SEC inventory keys. Repeat the flag for at most 250 unique
accessions. Omission retains the existing inventory-wide ordering and batch limit.
Unknown accessions or accessions crossing multiple supplied inventory/issuer
identities are errors before network, checkpoint writes or apply receipts.
Already captured accessions remain valid selectors and can yield zero new work.

Use the same task id and selector for dry-run/apply/resume. New checkpoint scope
hashes bind inventory keys, current snapshot IDs and the accession selection;
a changed scope requires a new task id. Existing unfiltered checkpoints retain
exact-byte replay, but cannot be repurposed as filtered checkpoints. Raw response
storage and hash validation are unchanged. Apply receipts bind the actual selected
expected-document IDs, not the entire inventory. Validated selections pin a
checkpoint even when no documents remain; selected-mode logical request identity
also includes the scope hash so empty accession requests cannot collapse together.

Results name `selection_scope` and `accession_numbers`. `has_more` describes
pending capturable documents within that scope beyond this batch;
`pending_outside_selection` separately counts currently pending capturable
expectations outside the selected accessions in the supplied inventories. These
are selection progress fields, not whole-inventory or extraction completeness.
Authority-omitted locators retain their existing coverage dispositions; this
selector does not manufacture locators, source coverage, or canonical admission.

### SEC inventory duty scope and retained accession dispositions

`sync_sec_filing_inventory.py` retains the entire parsed SEC submissions population,
including administrative, ownership and registration filings. Existing
`governed-reporting-package-scope@6` selects periodic/current-report roots, the
exact `10-12B` and `10-12B/A` registration financial roots, and their package
attachments for expected-document duty binding. Registration forms retain their
actual form and remain separate from periodic-report dates and latest financial
anchors. Their `issuer_financial_statements` duty requires `sec_edgar` authority
and `regulator_inventory` completeness. An issuer-publisher statement duty cannot
satisfy that SEC obligation. The shared `SEC_REGISTRATION_FINANCIAL_FORMS` constant
owns the exact form set. Document-processing policy @2 and document-processing selection v2 use the
same registration financial family and required native lane. Research-snapshot
selection retains its existing `research-snapshot-terminal-at-k-observed-through-o.v1`
policy; its family and duty resolution now includes the exact registration forms. A governed root with
no primary locator remains `authority_unavailable`; it is not filtered away.
Unclassified forms remain visible and add a failed required scope-validation
component, so their inventory cannot acquire a complete seal.

The exact `SEC STAFF ACTION` form is administrative and remains inventory-only.
Its accession and source evidence remain in the derived scope manifest. The policy
version changes; the collector and package checkpoint configuration do not. A new
revision can seal that reviewed disposition while preserving an earlier partial
revision. Unknown staff forms still fail the scope check.

Apply preserves a hash-bound `sec_inventory_duty_scope.v1` JSON manifest as an
existing evidence blob and `sec_inventory_scope_derived` source observation,
linked by a required `other` inventory component. It contains every accession and
its typed policy disposition, canonical and SEC issuer identities, parser issues,
required component names, and the actual parent source observation IDs/hashes.
This is a software-derived routing receipt, not a SEC HTTP response, document
version, reported financial fact, or extraction/admission receipt. Reconstructing
it compares the complete parser population and ledger-bound parent hashes.
Dry-run and apply both count the required derived component and any failed scope
validation component; only apply returns its persisted observation ID and digest.

Manifest content excludes wall-clock generation time. Exact parent observations,
policy and parsed inputs reuse the original derived observation and its first
local capture clocks; those clocks never replace the referenced SEC acquisition
clocks. A new SEC capture remains a new input even if bytes match. The existing
immutable snapshot/revision contract is unchanged: reusing a revision for a
changed capture fails closed and requires an explicit next revision. Previously
captured raw evidence and failed execution receipts are retained after a routing
failure; no successful snapshot or revision is inferred from those raw captures.
No source duty taxonomy, schema, provider, schedule or financial readiness rule
changes. Mixed-inventory tests use the actual migrated ledger and duty bindings;
network responses alone are synthetic fixtures.

### Windows job-owner liveness

The shared `src/runtime/job_runtime.py` process probe uses a zero-time wait on a
Windows process handle. A signaled handle proves that the process has terminated,
even if another handle keeps its kernel object available. A failed or unavailable
probe retains ownership. A positive creation-identity mismatch still proves that
the recorded owner is no longer the current process. Creation-time calls use
explicit pointer-sized Windows argument and result types.

Disposition: **no surface change**. The existing `OperationsRegistry`, Jobs
projection, job identities, health-receipt format, lock tokens, write sets and
Scheduler cadence remain unchanged. This corrects the existing stale-lock and
scheduler-owner checks; it adds no retry action, service, scheduled job or
operator control. `tests/test_job_runtime.py` covers signaled, running, unknown
and identity-mismatch decisions. `tests/test_job_runtime_process_tree.py` retains
the Windows held-handle and process-tree checks. Local tests do not establish
deployment or a successful future scheduled run.

### Manual financial-fact resolution backfill

`execution/backfill_financial_fact_resolutions.py` remains a manual bounded
observation/resolution operation. Dry-run is the default. Apply uses the explicit
configured database, existing transaction boundary, and durable checkpoint.
The unused selection mirror and its convergence scan are retired. Historical
checkpoint fields remain readable. Canonical selection stays with the immutable
ledger and resolved views. No daily writer task or wrapper is added.

Operations surface disposition: **no additional scheduled writer**. A future
scheduled backfill needs its own workload, overlap, source and activation review.

### Financial source quarantine and fiscal source authority

The existing semantic disposition ledger owns document quarantine. Financial
readers use the shared resolver at their requested knowledge and recording
cutoffs. A quarantined selected source does not reveal an older value by default.
An explicit later resolution or release retains its own visibility cutoff.
Document reading and retained financial history remain available for inspection.
The application adds no quarantine store, automatic repair writer or schedule.

The existing issuer bootstrap records subject bindings for both legacy ticker
and canonical issuer references. SEC submissions can enrich the existing issuer
profile with a verified fiscal year-end. A fiscal inventory witness binds that
profile revision to its exact source document and issuer. The verified profile
owns the fiscal calendar; the tracked roster still owns collection eligibility.
Missing fiscal evidence stays unknown. Unsupported week-based calendars remain
unresolved. These changes add no source collector or operating job.

### Investing workflow maintenance and brief inputs

Disposition: **no Operations surface change**. The internal post-earnings CLI
adds an optional paired fiscal-period selector with complete-scope validation.
Its scheduled default remains latest reported active portfolio quarters. The
pre-earnings writer retains its rendered prompt inputs and explicit source and
fiscal-identity gaps in the existing artifact JSON. Grounding remains partial.
Neither change adds an operator control, job identity, writer, schema, provider
purpose, or production schedule.

The existing Mac Monthly prompt architecture refresh automation also checks the
project-owned investing skill for changed source hashes and broken references.
Its bounded review does not run the application, acquire financial data, change
owner policy, or mutate canonical Windows state. The deterministic checker has
no network or database access. Readout, brief and maintenance regression tests
establish local behavior; they do not establish deployment or a future job run.

### SEC ingestion deadline and bounded provenance work

The registered SEC task, schedule, provider and write lane remain unchanged.
The managed supervisor now enforces the checked task XML's finite elapsed-time
limit for scheduled SEC children. A deadline returns 124 and records failed,
incomplete health and operation-journal evidence. It does not replay ingestion.
After child-tree exit, canonical run accounting fails only the exact attributed
SEC attempt under its retained lane and bounded database lock. Unavailable or
ambiguous attribution stays explicit; no broad attempt sweep is permitted.

Ticker-scoped immutable-source reuse and successor-first resolution queries
reduce repeated work without changing fact admission, manifests, temporal
eligibility or completeness. Migration 0050 adds only a nonunique KPI
supersedes lookup index. There is no new operator action or external effect.
Regression and native child-tree checks establish the correction; a genuine
subsequent scheduled run remains required for recurrence verification.

### Approved thesis KPI registrations and calculated review rules

Persisted thesis evaluations through the existing deterministic and quarterly
refresh actions consume
optional `kpi_registry_candidates` from the approved holdings configuration.
It checks exact governed report references and eight admitted, comparable
quarterly observations before inserting a missing user registry row. Existing
owner settings remain unchanged. New rows have no scalar threshold and are not
marked thesis breakers. The thesis evaluator owns numerical thresholds,
adjacent-quarter persistence, TTM calculations and compound review warnings.
Missing definitions, approximate source bands, incomparable populations and
unavailable discrete-quarter inputs remain unresolved. A pending candidate does
not become a zero-valued fact or a passing check. The approved holdings tiers
retain disclosure and actual-source-cadence research watches.

`metric_expression` hard rules and `metric_threshold` soft predicates use the
same admitted calculated-series reader. Stored evaluation evidence retains
source manifests and calculation definitions. Distinct company/market entities
require explicitly matching source populations. TTM monetary sums require typed
standalone-quarter durations; YTD labels cannot substitute for those inputs.
No new scheduler, listener, provider request or external message action is added.
The existing evaluation and attention lifecycle remains the delivery owner.

### SEC CompanyFacts identity and explicit state root

`execution/fetch_sec_xbrl.py` retains authorized evaluation tickers without a static
CIK entry. Ingestion resolves their stored canonical issuer and one verified SEC
authority before HTTP. Conflicts, material dissent and unusable recorded bindings
fail closed. Retained historical pins remain compatibility evidence.

`--project-root` selects the configured product-state root for immutable CompanyFacts
bytes and working caches. `--db` independently selects the database. Operators must
resolve both through approved configuration; neither path can be guessed from the
other. This adds an explicit CLI path selector to the existing native ingestion
interface. It does not add a provider, schedule, fact writer, admission rule or
financial-readiness override.

### Requested decision brief and source continuations

`execution/prepare_decision_brief.py` plans by default. Its `--apply` path coordinates
authorized onboarding, current inventory, bounded package capture, installation
preflight, source-context continuations, prepared valuation and the existing full
evaluation renderer. It holds no database write lock across child processes.
Each child must return its typed terminal receipt; exit zero alone is insufficient.
`--skip-fmp` leaves SEC enabled. Optional LLM stages require `--enable-llm`.
Acquisition-only mode retains transcript and IR collection with `--skip-llm`;
it suppresses extraction/synthesis model work rather than skipping source bytes.
Review and valuation requests must match the selected ticker and canonical issuer.
A failed dependent stage does not fabricate completeness or stop independent
report delivery. The exact returned artifact and readiness receipt remain bound.

`execution/continue_companyfacts_statements.py` accepts source-bound matched or
raw-entry reviews. Dry run verifies identity, exact bytes, locator, source entry,
actual filing context and semantic role. Apply appends immutable observations,
reviewed roles and canonical selections. It never rewrites a legacy proof.
`execution/prepare_cashflow_dcf.py` applies a prepared request only under its exact
SHA. The generic recipe has an explicit supported method/cadence; it is not an
all-sector certification. Neither continuation creates owner-thesis approval.

The prepared generic cash-flow request may include `AnalystCashflowScenarioReview`.
It binds the exact admitted base receipt, source snapshot/member commitment,
base/bear/bull effective inputs, attributed assumptions, probabilities and replayed
outputs. Readiness rechecks the retained request bytes, SHA, size and file time.
The source-data cutoff, actual request capture and actual calculation are separate
clocks; a freshly written request is not rejected merely because its mtime follows
the data cutoff. Future capture metadata, quotes and review clocks fail closed.
`load_valuation_readiness(..., purpose="analyst_memo")` consumes this evidence for
the registered generic recipe only. The default `allocation` purpose retains
`scenario_acceptance_unverified`; this review grants no owner approval or allocation
permission. MELI's existing scenario-acceptance boundary remains unchanged.

`execution/ingest_sec_filing_xbrl.py --preflight` reads one configured typed
installation descriptor. Missing, template, unapproved, source-drift and runtime
failures are separate states. Preflight cannot approve a bundle. Protocol v2
uses canonical XBRL measure units and a separately committed unit helper.

The Windows filing-XBRL launcher gives each invocation a new noninteractive
window station and desktop. Only the launcher owner and its AppContainer package
receive access. The package cannot change permissions or ownership, switch the
desktop, read the screen, use the clipboard, or install hooks. The launcher
checks the effective permissions and low-integrity label, restores its own UI
context, and starts the child with the private desktop. It stops the complete
child process tree before it closes the private objects. A failed check refuses
the invocation. This adds no network capability, loopback exemption, host-desktop
grant, service, schedule, or installed-runtime approval. The launcher uses the
stable `EarningsSummaryFilingXbrlV2` profile and its V2 mutex. The mutex uses the global Windows namespace to serialize sessions. Its
protected permissions allow only LocalSystem and built-in Administrators. The
launcher checks the effective owner and exact grants before it changes any
profile or directory. Other operators fail closed. It preserves the existing V1
profile. The stdout protocol remains unchanged.

The source launcher uses the verified bundle Python with `-I -S -B`. Its
`python_source` manifest mode binds both the Python entrypoint and the shared
`runtime.windows_appcontainer` source in the complete runtime member set. The
builder accepts `--launcher-kind python_source`; it checks both copied sources
against the reviewed repository files before sealing. There is no automatic
fallback from an executable to source. Existing executable manifests retain
their own identity and approval requirements.

Source execution does not disable Smart App Control, load a blocked assembly,
add a certificate, or add a network capability. It keeps the private desktop,
protected mutex, exact permission grants, suspended child ownership and full
child-tree cleanup requirements. The launcher runs in a dedicated subprocess;
it does not change the dashboard process's window station. Fresh native
qualification must bind the exact interpreter, source closure and runtime
before bundle approval or installation. Source mode is an implementation
change, not proof of host compatibility or an installed-runtime approval.

Source installations also name one explicit `sandbox_state_root`. All approved
V2 versions share this protected operational authority. It is outside the sealed
runtime and input trees. The controller creates an exclusive pending invocation
record before launch. An existing record refuses another invocation. Changing
an installation descriptor cannot authorize a different recovery authority or
clear a pending record.

The controller owns a separate Job for the launcher and its descendants. It
starts the launcher suspended and assigns the Job before resume. Timeout or
output overflow requests cancellation first and leaves a bounded cleanup period.
The parser receives neither the cancellation handle nor the separate cleanup
acknowledgement pipe. Parser stdout is never cleanup proof. The controller clears
the pending record only after trusted acknowledgement, launcher exit, zero active
Job processes, exact permission parity and byte verification. Forced termination
or unproved cleanup leaves a recovery hold. If descendant stop is unproved, the
controller also retains its write fences and owned resources. Process exit can
close handles; it does not clear the durable recovery requirement.

Use the existing descriptor for normal operation. Direct qualification calls
must name `--sandbox-state-root` explicitly. Recovery requires the exact retained
invocation identity, stopped-process proof, permission and byte reconciliation,
and independent review before clearing a hold. No automatic retry or stale-grant
removal is supported by the source launcher.

The bridge gives the SEC renderer a fresh `MPLCONFIGDIR` inside its private
temporary directory. It restores the environment and removes that directory on
success or handled failure. Four incomplete directories block another allocation
and require recovery; the bridge does not delete prior incomplete requests.
This avoids reading a host home configuration or writing into the sealed runtime.
Recovery follows the bounded filing-XBRL procedure in `agent_host_operations.md`.

`provenance.integrity_audit.verify_filing_xbrl_run` is a read-only retained-run
verifier. Its caller must hold one read transaction and supply an exact retained
extraction-run ID. It rejects missing schema, run, input/disposition seal,
referenced artifact, incomplete populations and bounded row/text overflow before
full replay. It shares the global audit's raw commitment checks and the processor's
QName unit rule. Global audit selection remains unchanged. The receipt distinguishes
`verified_v2` unit semantics from `not_proven_legacy_v1`; it does not approve a
processor, admit financial roles, verify publication membership, establish reader
parity or grant decision-grade. There is no new CLI, schedule, service or writer.
Actual execution still requires the existing canonical route and resource owner.

`execution/verify_decision_brief.py` checks the retained body and reader, exact
claim population, sealed processing and canonical-resolution membership, admitted
financial values, calculation replay, raw-source reconstruction, current source
coverage and valuation readiness. `--inspect-body` returns the actual text
population without database access. `--persist` appends a content-addressed
readiness receipt; a successful render alone cannot receive decision-grade.
These operations add no schedule, public disclosure, trade or publication approval.
Local implementation does not establish installed/live availability.

The same verifier accepts legacy reviews and `memo_context_review.v2`. V2 names
independently verified supporting issuer snapshots and finite selections from a
committed ONON model run. Primary valuation authority, source admission and
reader parity remain required. The composed context source-population pass
shares one source-byte budget. Model and readiness rechecks retain their
existing independent per-call bounds and current-byte checks. There is
no new action, CLI, service, schedule, database migration or write authority.

### Source repair disposition (2026-10-03)

No workspace control, scheduled job, service or listener is added. Existing KPI
repair prepare/dry-run/apply entrypoints retain their exact manifest approval,
current Windows review, sole writer and verified backup boundaries. The prepared
legacy-disposition input is an explicit one-ticker allowlist capped at 25 heads.
Immutable capture and replay receipts expose head/source drift rather than claiming
success. Judge recorder inputs now name the actual model and current purpose
qualification; historical receipts remain readable and cannot grant new apply
authority. Internal financial derivation helpers publish source-bound formula and
operand evidence only through the existing provenance repository. Source capture,
semantic admission and threshold eligibility remain distinct. The migration graph
owns the expected schema head; do not hardcode it in the Operations projection.


### Reviewed foreign-filer financial packages and ONON valuation

`bootstrap_issuer_reporting_registry.py --ticker ONON` narrows the existing
tracked reporting universe. It cannot add an untracked security. The default
remains the full tracked universe. SEC fetching uses the configured contact.

`sync_sec_filing_inventory.py --package-subject-review PATH` consumes a typed
`sec_package_subject_review.v1` review. It verifies exact source bytes, an
unambiguous source selector, issuer/accession identity and the reported fiscal
period. Financial statements, supplements and earnings releases can supply a
financial period. Investor presentations and investor updates cannot. The source
remains native SEC evidence. The authoritative package must contain every reviewed
URL. Dry-run and apply return the same expected-document vector digest and review
digest. Apply retains the review bytes as a required inventory component in the
existing evidence ledger. Processing and valuation verify this component and the
exact captured source hash. A review does not prove archive or extraction coverage.

`publish_reviewed_sec_financial_tables.py --db PATH --request PATH` plans one
closed reviewed population of native 20-F/6-K cells. Apply also requires
`--expected-plan-sha256 SHA` and the database writer lock. Exact reported signs,
units, dates, definitions and source spans survive publication. Split numeric
cells and narrative numeric spans must replay from the qualified HTML extraction.
Source publication leaves canonical semantic admission and archive completeness
explicitly unperformed. Run entrypoints through `execution/sqlite_bootstrap.py`.

`review_onon_input_roles.py --db PATH --request PATH` plans a closed analyst review
of the exact reported recipe population: 45 interim operands or 23 annual
operands. Apply requires `--expected-plan-sha256 SHA`,
the database writer lock and a caller-owned transaction. The review verifies the
sealed ontology and issuer-scoped resolution, source bytes, immutable observation
and locator, binding, mapping, period, unit, basis, dimensions and reported signs.
It appends definition metadata through `MetricOntology`; it does not change source
facts or metric meaning. The review clock must follow the prior snapshot cutoff.
New ontology and research snapshots are required before model use. Exact replay
creates no additional revisions. Analyst review does not grant owner approval.

`refresh_dcf.py --ticker ONON --onon-assumptions-path PATH` selects the explicit
five-year `onon_economic_fcff` recipe. It uses the reviewed reported operands,
expensed cash rent and economic stock compensation. The bridge deducts the
reported other non-lease financial liability aggregate as a conservative allowance;
it does not assert that this aggregate is borrowing debt. Forecasts, FX and the
guidance midpoint remain attributed assumptions. The existing artifact owner and
atomic database/workbook promotion apply. No implicit current seed is permitted.
An optional exact prior input-receipt sidecar and scenario-review artifact retain
the review's immutable input and output commitments. The builder environment
uses `DCF_ONON_MODEL_INPUT_RECEIPT_PATH` and
`DCF_ONON_SCENARIO_ACCEPTANCE_PATH` for these explicit artifacts.
An out-of-range reverse DCF records an unavailable solution, its bracket and the
endpoint values. It does not discard the fair values or the other diagnostics.

Readiness reconstructs the full model and canonical bridge. It also verifies the
input-bound bear/base/bull review. An absent or changed review remains blocked.
The stored quote, source and date must agree with the reviewed market inputs.
A passing analyst review establishes research evidence readiness. It does not
establish owner approval or trade authority. Existing MELI reviews and generic
foreign-filer captures keep their prior gates. No schema, provider, schedule,
listener or Operations UI control is added.

### Exact retained IR source aliases

`execution/capture_issuer_document_inventory.py` accepts the explicit
`issuer_document_inventory_request.v2_alias` read-only route. Each selected
alias binds a legacy document ID, native version, exact blob SHA, persisted
source observation and document link, selected issuer/reporting subject,
quarter/type and aware knowledge/observation cutoffs. The owner verifies actual
local bytes and seals the original registered URL plus exact immutable lineage
in a separate v2 receipt. Missing, ambiguous, superseded or future evidence
fails closed. The existing v1 exact-URL route and staging/publishing callers
remain strict v1. This command performs no acquisition, source identity write,
archive completeness certification or financial admission.

The source alias write preparation for Booking remains a private, separately
reviewed adapter over existing SourceObservation and DocumentObservationLink
owners. It is not a new workspace action or automatic pipeline stage. Native
host, canonical route, current production authority and concrete reviewed
request/receipt gates remain external prerequisites. No scheduler or live
write capability is added by the read-only inventory route.


### Physical source verification for reviewed model consumers

The existing verified builders and persisted valuation readers now require an
explicit `SourceReadContext`. `execution/refresh_dcf.py` and
`execution/valuation_preflight.py` accept `--state-root`; the specialized child
builders receive `DCF_SOURCE_STATE_ROOT`. The SEC capture owner stores blobs
under `<state-root>/data/evidence/blobs`. A code checkout, database path, or
workbook output root grants no source-read authority. The dashboard passes its
explicit state-root context to valuation consumers and child actions.
`execution/run_advisor_memos.py` and `execution/dcf_sheets.py import` accept
that explicit `--state-root`. Advisor memo synthesis forwards it to the existing
advisor reader. The code/output root and source state root remain separate.
The retired new-exercise CLI has no remaining dispatch path.
`execution/refresh_dispatch.py --state-root` retains its existing data/output
meaning. Its separate `--source-state-root` is the model byte-read authority.
The dashboard forwards that separate flag only from its explicit source state
root. Direct `refresh_dcf.py --state-root` retains the source-read meaning.

`dcf_model_inputs.v3` records fresh, bounded, stable byte verification for every
source document used by the recipe. Missing, changed, linked, oversized, or
out-of-root source files fail closed. The present-byte verification clock is
separate from the financial knowledge cutoff. A v2 receipt remains readable
but cannot qualify a verified MELI, ONON or operating-cash-flow valuation. Source-byte verification
does not replace source completeness, semantic admission, role review, model
reconstruction, or assumption and scenario acceptance.

Existing allocation and risk-reward consumers exclude unqualified MELI and
ONON valuations from their reward legs. Their other ticker routes and scenario
formulas retain their existing behavior. This is a read-only verification
change. It creates no provider acquisition, scheduler, database writer,
Operations control, or automatic receipt upgrade.

The generic cash-flow input dispatcher, preparation and transaction recheck use
the same source context. `execution/prepare_cashflow_dcf.py --state-root` selects
that authority. `execution/prepare_decision_brief.py` and
`execution/verify_decision_brief.py` accept `--source-state-root`. The three CLIs
also accept the configured `DCF_SOURCE_STATE_ROOT`. Decision-brief preparation
forwards only this explicit source root to its cash-flow child and final reader;
its report root, code root and database location grant no byte-read authority.

`analyst_cashflow_scenarios.v2` commits the complete model-input receipt except
the fresh physical-reader observation clocks in `raw_documents[].verified_at`.
The financial cutoff, source population, file digests, sizes, storage identities,
reader policy and all financial and scenario operands remain committed. Each
replay still performs a new physical read. A retained v1 scenario review cannot
reinterpret a v3 physical receipt; it requires an explicitly prepared v2 review.
This version change grants no owner approval or allocation permission.


### Governed reporting projection from sealed acquisition inventories

`execution/build_grounded_search_corpus.py --coverage-inventory-key <key>` now
requires both existing clock arguments: `--knowledge-cutoff <K>` and
`--recorded-at <O>`. Use the approved explicit `--db`, repeat the inventory key
for a union, and supply the existing corpus key, revision and selector code
version. Preview without `--apply`; apply repeats the same scope through the
existing managed SQLite bootstrap. O must not precede K. The current complete
inventory and its seal must already be observed at O. A future or incomplete
inventory refuses before corpus publication.

The corpus and document-processing population use
`provenance.reporting_document_scope` for lifecycle, coverage and retained SEC
package-subject review at K/O. Positive supporting captures stay in the immutable
acquisition inventory and source-duty bindings; they do not join the reporting
included-document set. Uncaptured or quarantined supporting duty remains a missing
or quarantined corpus membership. A discovery-complete inventory does not prove
capture completeness. Missing lifecycle or an invalid 6-K subject witness remains
visible as an unresolved, quarantined membership and prevents a complete corpus.

The existing JSONL diagnostic names every selection disposition and both clocks.
The builder reconstructs the shared projection from all supplied acquisition
snapshot links and requires exact membership equality. Its existing immutable
selection-config commitment also binds the complete decision population and K/O.
A manually reduced request cannot use those links. Corrected membership requires
a new corpus revision; no retained inventory, expectation, capture, duty, corpus
or seal is rewritten. The explicitly unsafe caller-supplied JSON mode retains
its existing separate contract. There is no new action, flag, service, schedule,
provider or schema; this is a stricter clock requirement and corrected membership
behavior for the existing sealed-inventory corpus command.

The retained-run verifier requires an exact built-in `str` run ID. It rejects string subclasses and non-string values. Typed public aliases expose the existing retained closure and eligibility owners; test fixtures reuse the existing persistence owners through their public aliases. Each alias references the original function object. These exports add no operator command or write authority. The processor measurement fixture export remains in `tests/`.

### Financial narrative grounding audit — no operational surface change

The October 2026 grounding contract and template repairs change instruction
delivery, financial context serialization and missing-data wording. They add no
operator action, route, service, schedule, provider, model pin, budget, schema or
live-state write. Synthetic prompt/template tests and workspace golden comparison
check the changed behavior. The dated [audit](history/financial_narrative_grounding_audit_2026_10.md)
records the remaining runtime gates; these instruction changes do not establish
that all financial narratives are verified before release.

### Report claim binding contract — no operational surface change

The memo verifier now binds analyst prose to its support. A figure in an analyst
claim must match a cited verbatim excerpt of a retained node, an admitted value, a
verified model value or arithmetic that the verifier replays; quoted wording must
occur in a cited excerpt. Claims may also quote the owner's thesis when the review
pins its exact text and hash. Reader blocks exclude citation markers, and an
analyst section can be marked with `data-voice="analyst"`. Earlier claim
serializations are unchanged. This adds no operator action, route, service,
schedule, provider, model pin, budget, schema or live-state write.
`tests/test_memo_analysis_binding.py` and the existing memo suites check it. The
binding is a deterministic release check; it does not certify the meaning of a
paraphrase, so semantic review remains required.

### MELI displayed-statement source populations

`execution/publish_meli_reported_statements.py` is a manual, source-only operation:

```
python execution/publish_meli_reported_statements.py --db <configured-db> \
  --inventory-key <sealed-sec-inventory-key> --accession <accession> \
  --document-version-id <captured-primary-version> --fulltext-run-id <qualified-html-run> \
  --content-root <approved-retained-blob-root> [--apply]
```

Dry-run is the default. Its separate `meli-h1-displayed-statements.v1` recipe closes
exactly 18 members: current/prior H1 Commerce, consolidated, Fintech and Credit
revenues, operating income, D&A and productive-asset expenditures; June 30 gross
loans and current/noncurrent operating leases; and current H1 diluted weighted
average shares. The separate `meli-fy-displayed-statements.v1` recipe closes seven
annual duration members from an explicitly dated 10-K: Commerce, consolidated,
Fintech and Credit revenues, operating income, D&A and productive-asset
expenditures. Exact annual headings, units, business populations and footnotes
are required. Interim and annual recipes have separate extraction identities and
completeness memberships. TTM, net cash, economic allocations, model-role
bindings and assumptions are outside this operation. The existing three-member
NIMAL/liquidity/debt publisher keeps its recipe and immutable identities.

Both MELI displayed-source publishers accept optional `--analysis-scope <receipt>`.
They replay that receipt and require its exact inventory, current primary versions,
physical clocks and selected document membership. Only an explicit
`complete_report_evidence/v1` receipt permits primary-only loading before package
children are captured. Without that profile the complete-package gate stays in
force. This option does not admit facts or qualify a model. Dry-run stays the
default; apply retains the existing source-publication write boundary.

The publisher reuses the qualified native HTML hierarchy/replay and captured
primary-filing authority. It reads displayed rows, headers, subsections and
footnotes only. It does not invoke the held filing-native XBRL processor or use
inline tags/contexts as evidence of taxonomy qualification. Source concepts use a
separate `issuer-reported-statement` namespace with complete displayed
business/product/geography scope in hash-bound definitions and locators.
XBRL dimensions remain empty; no invented axis/member or canonical equivalence is
admitted. A later reviewed mapping must establish any relationship to an XBRL
series. Current/prior H1 and FY flows are durations; gross loans and leases are instants.
Diluted shares remain a count under the explicit share-data exception, never a
million-scaled amount. Source cash-flow parentheses are retained; the explicitly
named expenditure measure uses their positive payment magnitude, with the signed
normalization multiplier and convention committed. No sum is invented.

Every published fact retains raw display tokens, source node locators, table
headers, US GAAP preparation evidence, applicable USD/unit declaration, exact
period and definition commitments. Local header/scope changes, basic-vs-diluted
ambiguity, gross-vs-net substitutions and conflicting consolidated presentations
are rejected. Same-byte replay verifies and reuses the original publication.
Apply atomically appends source observations and all 18 captured/rejected
dispositions; a partial population is visible and does not become complete.
Exit 0 means the named population is captured, 2 means partial/rejected, and 3
means invalid/unavailable prerequisites. None means whole-filing coverage,
canonical admission, valuation readiness or scenario acceptance.

No scheduler, interactive Operations control, provider call or automatic retry
is added. Explicit database/content roots remain mandatory. Reconstruction is
owned by the tracked CLI, typed publisher, shared native-evidence loader and
source-authentic isolated fixtures; the reconstruction manifest lists this CLI
and its focused test. Tests use real migrated publication authorities; they
never create checkout-local production state. The retained full-filing research
rehearsal is separate from canonical acquisition/admission proof. Later model
binding must explicitly preserve the requested shares/NIMAL duration; matching
period-end alone does not decide owner policy.

Delivery dependency: this displayed-source population does not replace the
periodic-filing XBRL disposition seal or satisfy the current full-inventory
corpus/processing contract. Model-scope qualification and restoration of the
held native XBRL lane remain unresolved prerequisites. This operation is not a
route around their applicability, corpus or completeness guards.


### pypdf 6.21.1 PDF extractor promotion — no operational surface change

New PDF full-text extraction uses pypdf 6.21.1 under a distinct idempotency
namespace. The exact pypdf 6.19.0 extractor identity stays approved for reading,
so existing PDF evidence keeps verifying, and retained coverage counts as complete
for the scheduled `process_document_evidence.py --apply --resume` stage and for
explicit full-text backfill. The promotion therefore triggers no re-extraction.
Readers select one complete approved run per document and never combine nodes
across parser runs. This adds no operator action, route, service, schedule,
provider, model pin, budget, schema or live-state write. Re-extracting retained
PDFs with 6.21.1 remains an optional, separately approved operation.
`tests/test_document_processing_evidence.py`, `tests/test_fulltext_evidence_backfill.py`,
`tests/test_search_corpus_builder.py` and `tests/test_kpi_semantic_review.py` check it.

### Function lifecycle collector — no operational surface change

The internal `execution/inventory_function_lifecycle.py` command collects
Git-tracked source references and conservative function dispositions. It does
not execute scanned source, delete code, admit a quality score, or change a
supported operator workflow. `quality.lifecycle` remains the module-level
lifecycle owner. The Operations registry, snapshot, and visible panel retain
their current contracts. No job, service, schema, provider, live-state writer,
or operator action is added. `tests/test_function_lifecycle.py` checks source
non-execution and preservation, incomplete-scan refusal, current source identity,
and protected receipt output. The reconstruction manifest registers this
collector under `test_and_verification_suite`; no historical measurement is
registered as current evidence.

### Declared SEC analysis selection

`execution/plan_analysis_evidence_scope.py` requires an explicit database, a typed
request, and an immutable output receipt. It reads a complete authoritative issuer
inventory and selects declared reporting periods plus explicitly justified related
accessions. The receipt retains outside-scope documents, package dependencies,
publication and observation clocks, inventory identity, and a content commitment.
It refuses incomplete inventories, ambiguous periods, missing source identity,
stale or fabricated commitments, and receipt paths that replace the request or
database. The database connection is read-only. Receipt creation uses the existing
artifact writer lock and immutable no-clobber owner.

The CLI returns `selection_only_not_model_ready`. Selection does not establish
archive acquisition, extraction completeness, financial admission, or research
readiness. Existing research and narrative consumers keep their current corpus
selection. This integration adds no collection action, scheduler, dashboard
control, or production operation. Consumer adoption requires a separate current
source-clock and financial acceptance integration.

The owner-approved report profile is selected through the typed request field
`readiness_profile: complete_report_evidence/v1`. Its v3 scope has a distinct
identity; existing requests keep their original identity. Package dependency
coverage remains inspectable and native filing-XBRL processing remains deferred.
Processing receipts expose the profile and `deferred_processing_lanes`. Complete
primary text and exact reported/derived fact-source closure stay mandatory. This
does not change source collection limits, start a provider or authorize production
writes. The report evidence population and reader/model gates determine acceptance.

### MELI reported-input and explicit-vector previews — 2026-10-10

Disposition: **no Operations surface change**. The bounded CLI
`execution/preview_meli_inputs.py` requires an explicit database, source state
root, sealed snapshot identity, fiscal period end, aware cutoff and new output
artifact. Invalid source roots refuse before database access. It opens the
selected database read-only. Exact role, dimensions, period, unit, currency,
basis, issuer and binding checks use the current fact and model-input readers.
Complete selections recheck present raw bytes within the explicit source roots.
Missing or ambiguous inputs emit no usable fact bindings. The deterministic
artifact preserves financial commitments; fresh physical-read witnesses remain
in the invocation result. Exact output replay preserves bytes. A different
existing artifact refuses replacement. The command writes only its new output
artifact and task lock; it creates no financial or readiness rows.

`src/dcf/meli_scenario_preview.py` performs pure calculations from a supplied
verified input receipt and explicit numerical case vectors, probabilities and
quote. It checks the base replay commitment, fixed reported values and bridge,
common forecast horizon, exact probability population and finite outputs.
It does not choose priors or forecasts, reverify current source bytes, or persist
or accept a scenario. Results remain `calculated_unaccepted` or `incomplete`.
Both previews keep `model_ready=False`. Scenario previews also keep
`allocation_eligible=False` and leave forward return unavailable. These commands
add no scheduler, acquisition, role writer, research population consumer or
production execution authority.

Evidence: current migrated synthetic input fixtures, read-only selection,
missing/ambiguous roles, raw-byte refusal, invalid-root refusal before connection,
immutable artifact replay/conflict, and explicit scenario replay and refusal cases.
Source-inventory/research coverage is mocked in these fixtures; this evidence
does not establish native package qualification, production readiness or
financial/scenario acceptance.


### PR 1695 reconciliation — 2026-10-16

Disposition: **no new operator surface**. The combined branch preserves the current
`main` database authority, source-root forwarding, cached host evidence, financial
evidence views and scheduler receipt roots through the extracted route modules.
The migration merge retains both historical revision chains. CompanyFacts receipt
reuse also requires the bounded transitive extractor import closure, active
vendor dependencies, metric ladders and full schema identity. Shared tier ranks
and table-cell locators live with their domain models. SEC ingestion imports
neither IR discovery nor PDF parsing; unrelated adapter changes do not invalidate
its receipts. Missing legacy identities force reprocessing. Relevant source replacement
within the process requires a restart; unrelated UI changes do not invalidate SEC
receipts. Closure discovery is lazy; module import does not scan the source tree.
Unknown loaders fail closed. Report fact chips retain their exact admitted document version; an
ambiguous legacy document identity does not select the latest version.

Discovery commands, build children and card rendering use the selected database
independently of the source state root. The two discovery/card CLIs use the
shared `execution/_lib.py` bootstrap; their obsolete per-file path-mutation
allowlist entries are removed. This changes internal authority forwarding and
bootstrap mechanics only. Existing actions and approval boundaries remain.
Cockpit cached snapshots expire 30 seconds after build reservation. Slow direct
results can return to the requesting caller, but expired results enter neither
the data memo nor the response cache.

The unused `current_fact_selection` mirror writes and convergence scan are
retired. Its historical schema and checkpoint fields remain readable. Canonical
reads still use the established resolved views, so stale preparation rows cannot
change selected facts. The existing manual bounded backfill still serves observation
capture and resolution convergence. No scheduler task is added or activated,
no database is migrated, and no application is deployed by this source merge.


### Sealed native admission and MELI input-preview diagnostics

Migration0058 rejects new rows that would retroactively change a sealed ontology
or issuer-scoped canonical-resolution snapshot. Existing exact replay is retained.
The stable SQLite failure reasons are `sealed_ontology_admission_conflict` and
`sealed_resolution_admission_conflict`. These are terminal validation failures for
that input, not transient retry signals. Preserve the failed input and old seals;
plan a supported new-coordinate admission instead of changing timestamps or seals.
No backfill operation or live migration is activated by the source change.

`preview_meli_inputs.py` keeps its read-only database, explicit roots, no-clobber
artifact and exit-code contracts. Known verification failures return exit3 and
bounded unavailable JSON with the requested snapshot, period, cutoff and whether
candidate inspection was performed/completed. They emit no usable bindings or
invented slot counts. Unexpected faults and output conflicts remain command
failures. Candidate selection and the final model-input verifier share the same
canonical/source reader, but each independently verifies its own bounded pass.
The final verifier requires definition, binding and mapping identity/payload parity
with the snapshot's sealed projection. A later valid revision fails with
`input_snapshot_context_mismatch`; it needs a new snapshot. An absent or different
projected selection fails with `input_outside_canonical_snapshot`. These checks
also apply to other model recipes using the shared verifier.

Disposition: no interactive Operations control, scheduler, service, provider,
publication or model-readiness change. Existing manual CLI and migration owners
remain authoritative. Regression evidence: `tests/test_sealed_snapshot_admission.py`,
`tests/test_meli_preview_batch_reuse.py` and `tests/test_preview_meli_inputs_cli.py`.
Exact-read and model-context regressions are in
`tests/test_canonical_fact_exact_read.py`, `tests/test_meli_input_evidence.py`,
`tests/test_cashflow_input_evidence.py` and `tests/test_memo_model_roundtrip.py`.

### Native untimed PDF transcript evidence — 2026-10-19

Disposition: **tested no UI or operator CLI surface change**. The new typed
`provenance.native_pdf_transcript` library profile supplies the existing required
transcript-turn and transcript-speaker processing lanes. A task-only qualification
runner can call it under the existing isolated database writer boundary. It adds
no registered operator command, dashboard control, scheduler, provider call,
production activation or live write authority. The profile requires a verified
promoted native PDF text seal and replays a complete exact page-span partition.
It preserves reviewed raw speaker labels, explicit unknown attribution and
unavailable timecodes. The existing legacy speaker/timecode guard stays in force.
Evidence: `tests/test_native_pdf_transcript.py` and
`tests/test_document_processing_evidence.py::test_transcript_speaker_lane_requires_immutable_speaker_and_timecodes`.


### Scoped issuer-document obligation bindings — 2026-10-19

Disposition: **no UI or operator CLI surface change**. The native research
snapshot assembler and verifier share one membership-to-duty resolver. An exact
issuer document selected by a verified analysis scope can bind to its persisted
publisher duty without claiming that its partial publisher inventory is a SEC
inventory. The existing authority, coverage, public-witness, issuer and reporting
entity checks remain required. No source collection, processing waiver, scheduler,
service or publication authority changes. Regression evidence:
`tests/test_research_issuer_obligation_bindings.py`,
`tests/test_population_research_snapshots.py` and `tests/test_research_snapshot.py`.


### Financial report resolution materialization clock — 2026-10-19

Disposition: **no UI or operator CLI surface change**. The shared report-table
reader can retain a later physical canonical-resolution recording clock O while
keeping reported source evidence, financial-role review, definitions and bindings
at knowledge cutoff K. A memo requires O to equal its exact Research Snapshot
recording clock. NU PRE/POST baseline checks retain the exact original cell and Observation
Version while verifying each context's separate sealed resolution revision.
Legacy wire identities omit the optional field. This adapter
adds no source collection, financial admission, review approval, service or
publication authority. Native regression evidence:
`tests/test_report_financial_resolution_clock.py`,
`tests/test_report_canonical_financials.py` and `tests/test_nu_earnings_evidence.py`.


### Reviewed report PDF table scope — 2026-10-19

Disposition: **tested no UI or operator CLI surface change**. Existing typed
analysis-scope and processing-library entrypoints can retain a reviewed all-page
PDF table scope and issue a distinct report-scoped certificate. No dashboard,
registered command, scheduler, parser, provider or production authority is added.
The source review must be actual and precede generation. Full text and the full
native quarantined artifact remain retained. Required quarantined pages fail
closed. The model-input verifier rejects deferred pages, unknown pages in scoped
documents, and derived observations with deferred source leaves through the shared
provenance page guard. Memo financial-reference and evidence-node consumers now verify each source
page against the reviewed scope. Deferred pages, unknown page locators, missing
anchors and derivation leaves outside the scope fail closed. Evidence:
`tests/test_report_pdf_table_scope.py` and `tests/test_decision_brief.py`. The processing receipt
names scoped identities and deferred pages. Full/default certificates remain strict.
Evidence: `tests/test_meli_input_evidence.py`,
`tests/test_document_processing_evidence.py`,
`tests/test_population_document_processing.py`, `tests/test_report_evidence_scope.py`
and `tests/test_analysis_issuer_pdf_scope.py`.


### Test-storage peak lease lifetime — 2026-10-21

Disposition: **no UI or operator CLI surface change**. A disposable run's peak
lease in `src/operations/storage_reservation.py` now covers only its live
producer. `finish_temp_run` releases it after a passed or failed seal. The next
admission on the same host reclaims a lease when the operating system reports
that its holder process does not exist. Any doubt, including denied access or a
reused process number, keeps the lease. A failed run keeps its manifest and
payload protected until a reviewed resolution, as before. Its retained bytes
still count through the 50 GiB free-space headroom, but no longer through the
20 GiB concurrent-producer limit. A reviewed resolution can now bind to a passed
rerun whose only holds are pytest links or multiply linked files. Those paths
stay in place and are never followed or retired. Other holds still block. This
removes the outage where ten failed local test sessions blocked all later pytest
runs. No operator action, scheduler, service, Operations surface or retention
window changed. Regression evidence: `tests/test_storage_reservation.py`,
`tests/test_temp_run_review_resolution.py` and
`tests/test_pytest_temp_lifecycle.py`.



### Coaching and Telegram retirement — current source disposition

Telegram transport, polling, bot credentials, pending reply handling, proactive
coaching, weekly packets, nudges and annual/calibration narratives are retired.
There is no legacy callback or delivery mode. Basic explicit note/decision logging,
owner annotations and targeted research through chat remain. New migrations remove
the dedicated stores after the decision journal no longer joins them. Mixed-store
history cleanup requires the reviewed exact dependency plan and release boundary.
Source removal does not stop a deployed service or unregister a task.

The cockpit fundamentals cache retains its separate revision-consistency guard.
Snapshot replacement requires an explicit derived-cache refresh.

### Owner-reviewed governed proposal registration — 2026-10-21

Disposition: **deliberate exclusion from the Operations workspace**. The manual
CLI is the primary registration surface:
`execution/register_owner_proposal.py --db <explicit-db> --repo-root <state-root>
--diff <diff.json> --authorization <authorization.json> [--apply]` validates one
closed thesis or KPI-tier diff. The default dry run opens no database and prints
the canonical content, content hash, exact target-file precondition and normalized
authorization. `--apply` registers a pending, actionable `owner_thesis_edit` or
`owner_kpi_edit`; it does not approve or replace the holdings file. Registration
atomically retains the immutable owner authorization, evidence manifest and its
hash alongside the proposal. Authorization JSON contains `authorization_id`,
`ticker`, `user_id`, `statement`, `source_ref`, and nonempty `evidence` objects
with `path` and `sha256`. The CLI computes omitted `canonical_content_sha256`
and `evidence_sha256` values; supplied mismatches refuse registration.

The existing `/api/research/proposals/<id>` detail and `/decision` route remain
the decision surface. Owner proposals require matching hash-bound authorization;
Ask proposals still require a completed exchange. Both use the existing revision
CAS, decision receipt, exact target-file drift guard, canonical applier, mirror
refresh and thesis ledger behavior. Migration 0060 refuses downgrade when owner
proposals or authorization records remain, preserving retained approval evidence.
The typed owners are `OwnerProposalAuthorizationV1`, `OwnerProposalPreviewV1`
and `ResearchProposal`; the Operations registry, snapshot and visible Jobs,
Sources, Data and Actions contracts remain unchanged. No scheduler, service,
provider call, automatic decision or Operations-page control is added. Tests in
`tests/test_owner_proposal_approval.py` cover route
approval, whole-tier registration, receipts/replay, mirrors/ledger, drift,
authorization and link immutability, transactional rollback, read-only dry run,
Ask insert refusal and migration round trips.


Owner-governed authorization and proposal retention also reject SQL replacement,
and owner-governed proposals cannot be deleted, re-keyed, or overwritten by an
ID update from another row, including SQLite's rowid aliases. The new
authorization table has no hidden row identity that replacement can target.
Decision admission reconstructs
the retained authorization and verifies its evidence-manifest digest before any
file replacement or decision receipt. These checks preserve existing Ask behavior.
Evidence: `tests/test_owner_proposal_approval.py`.
### Bulk corpus lexical coverage checks — 2026-10-19

Disposition: **tested no UI or operator CLI surface change**. The existing
corpus library checks persisted FTS rows in one bulk read. Migration 0061 replaces
the exact lexical coverage trigger with a grouped scan through the normal
Alembic path. Missing, duplicate, altered and extra target rows still fail.
Corpus identities, commitments, immutable guards and exact replay remain intact.
No collection, financial admission, scheduler, service or publication authority
changes. Evidence: `tests/test_corpus_fts_bulk_validation.py`,
`tests/test_search_corpus_builder.py` and `tests/test_search_projection_seals.py`.

### MELI Scenario cache and provenance repair — 2026-10-19

Disposition: **tested no operator CLI surface change**. The existing workbook
library refreshes three unchanged Scenario formulas after native data-table
calculation. The saved workbook records Bear provenance from the existing thesis,
seed or explicit-vector route. Explicit vectors keep acceptance recorded
separately. The recalculation receipt checks all three Scenario outputs and the
same provenance before export and after reopen. Saved XML and synthetic edit
controls preserve the formulas, native tables and numeric caches. This adds no
operator action, financial admission or live activation. Evidence:
`tests/test_meli_workbook_recalculation.py` and
`tests/test_platform_scenario_emission.py`.

The model input re-verification correction preserves the retained snapshot resolution clocks and independently checks the current selected observation. It adds no operator command, write authority, provider call or production operation. Existing model input and readiness interfaces own the behavior.

MELI persistence also retains the full existing model-engine output in the assumption snapshot for exact memo reconstruction. This adds no new operator interface or authority. Historical incomplete model runs remain retained and cannot pass the integrated memo output commitment.


### Manual earnings draft preview — 2026-10-22

`execution/preview_report_draft.py` accepts an explicit read-only `--db`, output
`--repo-root`, structured `--draft`, and `--post-quarter` for POST. Invoke it through
`execution/sqlite_bootstrap.py`. It binds supplied paragraphs to an admitted
snapshot, resolved listing, source nodes and canonical financial references in one
caller-preserving read transaction. POST baseline selection shares that snapshot.
The command writes a `draft_preview` through the existing report artifact owner.
Draft, binding and baseline receipts remain beside the saved body and standalone
page. Source locators and reported/inference labels remain visible on reopening.

The receipt certifies source/numerical binding only. Completeness stays unassessed,
semantic review stays required, and decision-grade stays false. Draft previews do
not replace latest reports and the decision-brief assessor rejects their acceptance.
Late PRE binding remains historical reconstruction even with an earlier draft date.
Selected legacy PRE baselines do not acquire verified binding. Scheduled generators
and financial state remain unchanged. There are no provider calls or new routes.
Evidence: `tests/test_report_contract.py`, `tests/test_report_preview.py`, existing
artifact-index and PRE/POST regressions, and isolated rendered preview receipts.


### Shared location history and valuation verification — 2026-10-23

Disposition: **no Operations surface change**. IR capture, SEC native filing
capture and SEC CompanyFacts use `EvidenceLinkLedger.ensure_local_location` for
their existing verified local-location history. Each keeps its existing identity
prefix, NUL-separated digest, replay no-op, verification clocks, revision chain
and caller-owned transaction. This adds no capture, download, admission, schema,
task, automatic retry or live-write authority.

MELI and ONON input preparation use shared assumption-review and committed receipt
checks in `dcf.input_evidence`. Issuer calculations, drivers, recipes, source
checks, errors and field populations remain. The shared check has one explicit
argument for ONON's existing additional source-integrity comparison, in its
original position before raw-document reads. MELI retains its existing exclusion.
Fresh physical-reader clocks can advance; all previously committed raw-document
identity fields stay compared. No model, prompt, forecast, financial fact,
scenario, allocation permission or stored receipt version changes.

The owner approved retirement of the unused standalone decision-history badge.
Its module, dedicated tests and exact design-emitter entry are removed. Current
application routes had no caller. Decision records, outcome scoring, shared
calibration analysis, historical grades and direct reviews remain.

Evidence belongs to the implementation checkpoint: synthetic migrated fixtures,
full before/current row and result comparisons, caller rollback, revision history,
review/replay mutations and retained consumer tests. These source changes do not
activate a live service, collect data or establish native financial acceptance.

## Unused row-pruner retirement and macro test schema — 2026-10-23

Disposition: **no surface change**. The unused `pipeline.lifecycle` module and
its dedicated tests are retired after source and dependency closure. Its generic
row-pruning/JSON restore API and separate retention matrix had no application,
CLI, reconstruction or receipt-reader caller. The existing weekly cleanup,
`db_gc.py`, `gc_restore.py` and temporary-run owners retain their exact bytes,
allowlists, receipts and recovery contracts. `data_pipeline_dag.md` still owns
retention policy. No row, receipt, source document or backup is deleted.

The dedicated test also repeated a scheduler check. The retained scheduler
manifest suite checks the exact task population and the same wrapper/source-tree
validator. No scheduler definition or installed task changes. The macro-store test
suite uses the existing migrated-schema fixture instead of its private SQL schema.
Its missing-database/table cases remain explicit. The two acquisition suites keep
their existing setup; no private-function test adapters or suppression exceptions
are added. Production macro behavior and provider policy do not change.

## SEC refresh-plan creation retirement — 2026-10-23

The owner approved retiring new experimental SEC refresh-plan creation. Remove
the `plan_sec_delta_refresh` creator CLI and its request, planning and
writer procedures. This removes a manual development interface; no scheduler
definition or installed task changes. Standard CompanyFacts, native filing
inventory, package capture and filing-text acquisition keep their existing owners.

Saved-plan and terminal-receipt models, nested types, serialization, seals and
supported-revision checks remain at `pipeline.sec_delta_planner`. The existing
`sec_delta_admission.py` source stays unchanged. Parsing and seal verification
do not establish current admission. Existing version, schema, policy, issuer,
roster, inventory and exact-snapshot refusals still apply. No replacement creator,
collection permission, fallback, verifier CLI or new stored representation is added.
No saved plan, terminal receipt, source document, historical row or backup is
rewritten or deleted. Creator-only tests retire; retained artifact and admission
contracts keep their tests and bounded synthetic fixtures.

## Dormant metric-to-DCF mapping retirement — 2026-10-23

Disposition: **no current surface change**. The owner approved retiring the
unused metric-to-DCF mapping and resolution experiment. Its resolver, direct
input-application helper, unused dropdown and lineage writer have no current
application caller and are removed. The field registry drops only application
metadata; its ordered keys, labels, unit families and inclusive bounds remain.
Pure conversion, unit/refusal errors, finite-number checks and the WACC registry
exclusion remain. No arbitrary custom-field ban is added.

The normal DCF editor, guarded commit/synchronization owners and shared unit
converter stay unchanged. Explore still has no fact-injection write route.
Historical assumptions, driver lineage JSON, observations and override history
are not rewritten or deleted. The legacy fact-reader inventory loses only this
unused resolver's one SQL-reader entry. No replacement reader, state, provider
call, collection, schema or installed operation is added.

### Explicit cohort rollout census — 2026-10-22

Disposition: **manual read-only CLI; no dashboard or scheduler change**. Run
`execution/sqlite_bootstrap.py execution/audit_cohort_readiness.py` with a required
`--db-path`, one or more `--issuer-id` selectors, `--knowledge-cutoff`, and
`--observed-through`. The command reads one SQLite transaction through the
read-only role. It emits acquisition, processing, semantic/publication, and
global consumer-receipt evidence counts. Missing schema is unknown, not zero.
It performs no collection, writes, provider calls, or consumer audit. It creates
no persisted state and adds no scheduler or dashboard control. Evidence census
clock comparisons have whole-second precision under the existing reporting
selector; receipt clock equality preserves microseconds. Both limits appear in
the JSON output. Counts do not certify completeness or readiness.
`execution/audit_data_cutover_readiness.py` and the existing population cutover
evaluator remain the verification authorities. See
`docs/architecture/cohort-rollout-readiness.md` for invocation, representative
cohort criteria, and the bounded population sequence.

### Isolated pre-integration Hero revision recovery — 2026-10-22

The existing `upgrade_database.py --allow-isolated-db` action can recover the
retained `0060_bulk_lexical_projection_coverage` branch revision. It first creates
and verifies the normal pre-upgrade backup under the shared writer lock. It checks
the complete schema against a temporary reference built from migration 0059 and
the unchanged lexical migration owner. Table comparison permits only the existing
constraint-order spelling variation and retains ordered column metadata. Extra,
missing, altered and partly migrated objects stop recovery. A single physical
SQLite transaction applies owner migration 0060, verifies the already installed
0061 lexical guard, and advances the revision. An interrupted transaction rolls
back both schema and revision. The compatibility event records the checked schema
SHA-256; the existing upgrade receipt retains the source revision and backup path.
The temporary reference is deleted. This path requires an isolated target and does
not change canonical-host migration protections, financial admission, services or
publication authority. Evidence: `tests/test_upgrade_hero_revision_bridge.py` and
`tests/test_upgrade_database.py`.

### Bounded NU Q2 2025 historical ratio publication — 2026-10-22

The reusable `nu_historical_backfill` boundary prepares exactly three reviewed IR
observations from two fixed document hashes. It rechecks local raw bytes and the
complete approved Office/PDF fulltext output. Workbook selectors require the
exact bilingual sheet, June 2025 header, labels and Brazil scope witnesses. The
publisher rechecks the prepared digest and writes one atomic source-fact graph
through the existing evidence and publication owners. The caller retains the
writer lock and commit. Read-only preparation never writes SQLite. The resulting
publication makes no issuer/archive/document completeness claim. NPL definitions
retain Brazil consumer credit excluding SMEs, use `other` consolidation scope,
and explicitly remain incomparable with consolidated NPL. Risk-adjusted NIM
retains its annualized Holdings meaning. Original ratio tokens and source-bound
definitions remain available; pure-ratio normalization is explicit. Semantic
admission uses the existing exact reviewed-source owner as a separate action.
Publication does not admit a historical public-day witness, activate a report,
change a thesis rule, or authorize production writes. Evidence:
`tests/test_nu_historical_backfill.py`; native Windows source replay remains a
required operation check.

The architecture measurement is deliberately refreshed for this repair: two
executable modules and 612 noncomment lines above the previous baseline. They
own exact NU source publication and claim-preserving financial links; the
migration bridge and narrow owner-calculation guard extend existing owners.
The scanner, duplication limits, dependency limits and all verification gates
remain unchanged. Source publication, semantic admission and report acceptance
remain separate operations.

### Indexed inventory verification cost repair — 2026-10-22

Source-coverage assessment retains exact lexical representation verification.
The query groups the global FTS population once before checking the selected
manifest and extraction. Missing rows, duplicate identities anywhere in the
FTS population and changed text still fail. The check does not add a cache,
change seals or lower source admission. A retained Windows inventory operation
exposed the previous per-chunk full scans; a read-only process stack confirmed
the active call site. The task-owned operation was stopped before inventory
revision 3 admission. Its committed source captures remain available for an
exact resumption after the query repair. Corruption and SQLite-work-budget
regressions prove the retained behavior and bounded query structure. This
changes verification cost only and adds no operator action or public route.

Test completion also retains the existing fixture protection rules. Each file
checks a held-path set and its ancestors. The three existing operation owners
build that set once. This removes repeated scans of all held paths without
changing retention authority, symlink handling or path boundaries. Evidence:
`tests/test_temp_run_retention.py` includes boundary and bounded-work regressions.


### Explicit FMP bulk backpopulation scope

`execution/fmp_backpop.py` remains the manual bulk interface. It selects one
validated explicit/configured database, one retained artifact root, and an exact
current-user ticker scope. Dry-run planning opens SQLite read-only. Apply needs
a positive attempt limit. The existing artifact lock spans fetch through
extraction; a child must validate the exact live ancestor proof. The database
lock covers indexing/extraction only. The attempt limit includes retries and
fallback requests; account/schema failure stops plural work and records
`prerequisite_not_attempted` for dependent remaining coordinates.
The code checkout supplies executables; the selected root supplies retained data.

The existing fetch CLI adds plural `--work-receipts` for a multi-entry manifest.
Each member uses the existing typed per-work receipt schema. The singular
`--work-receipt` interface retains its one-entry contract. The bulk orchestrator
checks the exact coordinate population, capture times and retained content hashes.
A successful process exit cannot replace that reconciliation. Missing, denied,
failed or budget-not-attempted prerequisites block dependent indexing/extraction.
A verified empty response remains an unavailable coverage disposition.

The existing extraction CLI accepts `--repo-root` and exact `--tickers`, preserving
its `--ticker` and `--all` modes. Bulk propagation uses the exact selection and
database rather than the ambient checkout default or expanded active universe.
The existing batch extractor, source fact writer and financial resolver retain
ownership. This adds no scheduler, automatic activation, store or dashboard action.
The manifest and receipt outcomes are operational evidence; archive completeness,
financial admission and reader parity require their existing separate checks.


### Direct supplement page continuation

The existing direct `ir_supplement` KPI extraction function uses native PDF page
and line sections, not a truncated document prefix. Its default 80,000-character
input and 200-fact saturation limit apply per section. Internal parameters bound
processing to 256 chunks and 256 logical structured model requests, including the
reserved primary/repair pair. Provider transport retries retain their separate
existing route controls. No CLI option, schedule, dashboard action or provider
route is added.

The existing derived LLM artifact store retains source/model/prompt/schema-bound
chunk responses for exact replay. It records each raw primary or repair response
before JSON or source-quote validation. Pending and rejected versions do not
prove successful capture. JSON repair and source-quote repair share two logical
requests per section. Unresolved rejected replay stops without another model
call. A retention failure stops before a repair request. The primary prompt and
model route stay unchanged; repair feedback and cache identity are versioned.
Whitespace-only quotation differences can resolve to one exact contiguous native
source span. The raw model row stays unchanged. The retained native quotation and
page offsets must match the source again at review and publication. Changed text
or an ambiguous span fails validation. Numeric source tokens remain literal;
range endpoints cannot acquire currency or percent symbols absent from that
endpoint. Repair feedback uses fixed known validation reasons and never copies
arbitrary exception text into the prompt. This cache does not confer acquisition,
extraction completeness or semantic admission. Unreviewed OCR-required pages,
unreviewed blank pages, unsupported quotes, failed sections and budget exhaustion
remain unresolved. Nonblank page text can omit visual facts. Absent page assessments
remain unknown. The exact raw source and its immutable binding must match before
model calls; the source must remain unchanged before financial persistence.

An exact append-only reviewed PDF page revision can mark a flagged decorative
page as `no_financial_content`. The existing OCR/page-evidence library owns the
typed review write. This change adds no CLI, scheduled job, dashboard action,
provider route or automatic review. An authorized operator must supply a real
source-bound visual review before any production insertion. Capture checks the
current review and its source/preflight commitments before model work and again
before persistence. Only those reviewed pages leave the model input; original
page numbers and detector flags remain. Other OCR-required or blank pages still
block. No default OCR or document-processing certificate becomes complete.

After all planned sections pass, this path retains the governed raw responses
and page-bound candidates in the existing immutable evidence ledger. Capture does
not write these unreviewed rows through the legacy KPI writer. A missing source
context review remains `pending_source_context_review`.

The separate `persist_ir_source_context_review` interface records a manual review
of the exact document, source hash, extraction run, configuration and candidate
population. It accepts or rejects every retained candidate. Accepted coordinates
need field-specific source witnesses, explicit period, scope, accounting basis,
unit wording and scale. Automatic capture can discover an existing exact review;
it cannot create that review. A source-only publication uses the existing
`SourceFactRepository` and its `as_reported` reader. Its observations anchor the
review node and retain the raw candidate identity in their locators. Source
corrections supersede observations. Same-input replay preserves original clocks.

The source-only extraction seal covers the declared candidate population. It does
not prove document financial recall, archive completeness, an admitted metric
definition, comparability, or canonical reader readiness. These remain separate
existing gates. Original-presentation migration retains its separate owner.
Representative approved-runtime/model qualification governs promotion.

### Earnings-date announcements

The existing IR classifier distinguishes `ir_earnings_announcement` from a results
release. A future results notice uses its supported publication date. It does not
supply a fiscal quarter or a financial results event. An explicit publication
label or recognized wire-service dateline supplies the date; a future calendar
caption, filename year or fiscal period cannot replace it. Missing evidence
remains `publication_date_unidentified`.

Existing registration excludes announcements from quarterly and analytical event
indexes. The source inventory marks them as supporting documents. Discovery keeps
spreadsheet, presentation and transcript hints. Supporting HTML notices do not
loosen the existing financial-release HTML boundary. This classification change
does not rewrite historical document metadata or activate a new collection job.

### Source-reviewed reported-quarter selection

`manage_issuer_document_sources.py review-period` is a supervised local operator
phase on the configured canonical database. It accepts one closed source-review
request and appends one immutable EvidenceLedger run and located node for the
captured publisher PDF. The request names the actual analyst reviewer and method;
it does not assert owner approval. The phase verifies exact source bytes, native
first-page wording for a current reported actual quarter, issuer identity,
selected subject, active SEC-source fiscal profile, source clocks, and replay.
Changed reviews require a new source/version process; an exact replay creates no
new evidence. Failure rolls back the review. The JSON result identifies the
review node; it is evidence, not a financial fact or completeness seal.

Current IR collection retains bounded candidates when reported-period selection
is pending. Its output uses `period_selection_pending`, includes retained and
deferred counts, and does not run categorization or claim complete coverage.
The explicit-URL fallback uses the same bounded fetch path while selection is
pending. It keeps raw bytes and the URL manifest, but does not mark the brief
dirty, record a completed `ir_fetch_status`, or start categorization.
The existing `.tmp/ir_incoming_urls.json` sidecar also records a per-ticker retry
cursor and exact SHA-256 and byte size for staged raw files. A replay checks
those bytes before skipping a download. Failed URLs consume an attempt slot,
then the cursor advances so later manifest URLs get a bounded attempt. This
sidecar proves retained bytes, not catalog registration or financial coverage.
One fetch process owns this shared sidecar write set at a time. The cursor and
retained-byte map are scoped by ticker and by the selected content root; the
existing filename-to-URL map remains readable by the categorizer.
The source selector can exclude a quarter only after all current inventory and
captured-period proof checks pass. Current incomplete populations for the eleven
portfolio issuers remain visible pending; this change does not run collection or
activate a schedule. Operator evidence is the CLI JSON and existing source and
coverage receipts. No cockpit control changes in this code path.

Current transcript acquisition uses a version 2 authorization receipt with the
same source window. A pending source window returns a distinct pending reason;
it is not an out-of-window or provider-miss finding. The active backfill JSON
reports `period_selection_status`, `period_selection_reason`, and the pending
ticker count. Pending tickers keep existing raw artifacts and do not run transcript
fact ingest or commitment scan. Historical version 1 receipts still validate
under their original calendar rule. An exact stored version 2 receipt can be
reconstructed after later source revisions while its receipt and transcript
bytes remain unchanged. Active acquisition and ingest still require current
source proof.


### Transcript scan database and retained-input scope

`scan_ir_transcripts.py --db` selects the validated explicit or configured
database. Its state root uses the existing configured-root owner. The selected
database must map to that same state root through the existing fetch adapter;
a contradictory pair fails before collection or child execution. It does not
create or infer a checkout-local database.

New fetch success requires an acquisition receipt. The scan invokes the existing
state ingester for the exact ticker, database, state root, receipt and automatic
or owner-requested context. Legacy pending files keep the existing retained-period
selection and authority checks for that ticker. That mode is explicit; it is not
an exact-new-receipt population claim. `ingest_transcripts_state.py --dry-run`
forwards the existing child mode. It does not promise byte-unchanged SQLite files:
the legacy connection owner can still apply its normal journal policy. No new
collector, ingester, schedule, provider route or financial schema is introduced.

## Private report export

`execution/export_shareable_report.py` creates a separate offline reading copy of a
recognized standalone workspace report. It never overwrites the source or an existing
destination. It removes application capabilities, hidden stored comments and application
connections; visible report content remains subject to the owner's sharing decision.
The private report and live dashboard retain their existing behavior. This local,
explicit file operation adds no dashboard action, scheduler, provider call or database
write. See `docs/security/information-boundaries.md` for the invocation and boundaries.
### As-known fact compatibility drift diagnostic (2026-10-23)

`execution/audit_evidence_integrity.py` accepts `--fact-drift-only`,
`--fact-drift-effective-at`, and `--fact-drift-known-at` for a read-only,
dual-cutoff audit. The diagnostic uses the canonical fact selector's same
resolution, quarantine, and comparison rules. A blocker finding reports a
complete drift count and bounded samples with fact, observation, and
resolution identities, ticker, and mismatch field names. It never reports
numeric values, locators, or source text. An unavailable ledger produces a
separate blocker with an unknown drift count. This audit does not repair facts
or change their read eligibility. The saved receipt retains the mode, both
cutoffs, and each table's scanned, selected, and drift counts. Missing tables
and malformed selected rows report unavailable with null counts. The sample
completeness flag distinguishes a complete sample from a bounded one. A
malformed immutable clock or missing selected outcome, link, or observation
blocks the as-known read and the audit. It cannot expose an older resolution
as a complete current answer.

### pypdf 6.21.2 identity promotion — no operational surface change

New PDF full-text extraction uses the reviewed locked pypdf 6.21.2 runtime with
its own exact code/config identity and idempotency namespace. The exact 6.21.1
and 6.19.0 identities and namespaces stay approved for readers and retained
coverage. The evidence namespace remains `fulltext-pdf-v6`. No old node or run
is relabelled. Readers retain one whole run; without preflight, a newer run must
preserve the previously selected complete page population through every prior
generation. Retained coverage still prevents automatic re-extraction. Existing
seals, cutoffs and financial evidence checks remain required. This changes no
operator action, route, service, schedule, budget, schema or live-state writer.
Tests cover three-generation partial promotions, retained seals, native transcript
readers and exact runtime/lock identity. Any re-extraction remains separately
approved.

### Cleanup integration and fiscal-date resolution — 2026-10-23

Disposition: **no new Operations surface**. The retired monthly advisor-memo
wrapper also loses its unused runtime classification. On-demand memo generation
and saved history remain. No installed task is changed.

Financial fact resolution policy `investor-grade-fact-resolution@3` compares source
reporting dates and fiscal types. Availability, knowledge, effective and capture
clocks retain their UTC comparisons. A subsequent resolution appends a new policy
revision; prior observations and decisions remain unchanged. This code change
does not re-resolve live facts, collect sources or grant financial admission.

### Exact synthetic-run cleanup reuse — 2026-10-23

Disposition: **no new Operations surface**. Exact completed synthetic-run
retirement reuses one bounded manifest parse and declaration index within the
existing retention operation. Fresh manifest bytes still guard every target before
and after hashing in planning and immediately before deletion. Changed manifests
remain protected. The public producer owner, scope, pins, proofs, file identities,
live-database exclusion, byte bound and durable journal remain authoritative.
No retention period, operator action, scheduler, service or live-state writer changes.


### Standalone event-brief generation retirement — 2026-10-24

Disposition: **owner-approved local feature retirement**. New standalone event
brief generation and its processing selectors are retired. Event-only intake
registers source documents without launching summary synthesis. Mixed intake
retains quarterly summary, transcript and Say/Do processing. Direct retired event
processing returns the existing unsupported-type result before generation.

Raw event registration, identity checks, saved event bodies and source sidecars
remain. Historical event filename lookup remains. The four consumed quarterly
products and their anchors, prompts and model routes remain. Historical purpose
metadata stays available for stored call/capture audits. No new model, budget,
scheduler, source collection, schema or live-state action is introduced. The
focused qualification exercises zero event generation, mixed-input order and
failure handling, retained source/history bytes and quarterly replay/repair.


### Original-source KPI extraction — October 26 scope

The owner superseded the October 24 summary-candidate procedure. Summary-derived
extraction, its CLI, refresh membership, Explore control and unused histories are
retired. Explicit original-source manifests and original PDF capture remain.
Manifest application validates issuer, document type and period. A transcript
value also requires an exact stored source segment and consistent quote/locator.
Automatic transcript numeric extraction remains unavailable. Retained historical
financial observations keep their actual source dependencies until resolved.

## SayDo narrative retirement (October 26, 2026)

The SayDo report reads source-linked commitments, guidance-versus-actual comparisons and recorded verdicts. It makes no pairwise narrative or row-selection model call. The dedicated batch task and refresh/onboarding pairwise paths are removed from source. Onboarding retains exact registered transcript summaries through `process_ir_documents.py`; its CLI options are `--skip-transcript-summaries` and `--force-transcript-summaries`. Dirty-artifact regeneration excludes the retired pair/filter purposes. Migration 0065 retires their unlinked non-document cache rows, with the existing retained-reference and provenance guards. These source changes do not stop or unregister the installed Windows task. Earlier enabled-state and cadence entries are historical evidence.

## Optional analysis cadence retirement (October 27, 2026)

The source manifest retires `weekly_score_stances`, `refresh_business_factors` and `refresh_scenario_priors` and their exclusive wrappers/XML. Manual `score_advisor_stances.py`, `refresh_business_factors.py` and `set_scenario_priors.py` remain for explicit backend work. Source declarations fall from 32 to 29. Financial acquisition, earnings briefs, explicit decision grading and model-quality checks remain. Live registrations and enabled states are unchanged. The Jobs projection continues to show installed retired jobs as unexpected.


### Explicit source-bound PDF image OCR selection — 2026-10-23

The existing `execution/backfill_ocr_evidence.py` command accepts repeated
`--page-selection` JSON objects. Each object pins `document_version_id`,
`source_sha256`, `artifact_id`, `artifact_sha256`, `page_number` and
`page_sha256`. Selections require the `evidence_native` lane and explicit
`--document-version-id` targets. The existing persisted table artifact, run,
members and seal must verify. Only selected `scanned_page` or `image_only_page`
quarantines supplement the native character-count selection. No table detector
runs on this path. Dry-run returns verified selections without OCR or writes.
Selected-page apply requires the existing local engine and its exact persisted
configuration controls. Selection plus `--preflight-only` is rejected because a
preflight-only assessment does not retain the full configuration JSON. Default
preflight-only behavior is unchanged.

A selection creates a distinct assessment/configuration identity. Original
assessments and table quarantines remain unchanged. Image detection does not
classify financial content: a divider can have the same signal as a chart.
Operator selection does not grant financial admission, table coverage or
whole-document completeness. No collector, scheduler, service, engine or
publication authority changes. Evidence: `tests/test_ocr_source_bound_pages.py`.

The PDF OCR library now retains exact TSV and render bytes as durable content
blobs and adds word/layout evidence to accepted pages. The existing processing
seal can verify its layout commitment. A read-only resolver requires exact
source, seal, run, page results, and cutoff coordinates before it returns a
`governed_ocr` page projection. No new command, route, scheduler, engine
invocation, automatic page selection, financial write, or operator action is
added. Text-only history remains unavailable for the word-backed projection.
Evidence: `tests/test_ocr_extraction_governance.py` and
`tests/test_document_processing_evidence.py`.

The existing `execution/extract_kpis_from_ir.py --capture` command also accepts
`--ocr-projection-file PATH` only with `--ticker`. The JSON file has exactly one
`document_id`, `document_version_id`, `source_sha256`, `evidence_seal_id`,
`extraction_run_id`, complete ordered `page_result_ids`, and timezone-aware
`cutoff_at`. The command captures only that registered supplement document.
It checks the exact source and sealed projection before any model request.
It uses the same bounded `kpi_summary_enumerate` route and raw evidence ledger.
OCR rows remain pending visual/source-context review and make no financial fact
write. A missing, changed, partial, conflicting, or text-only projection fails
closed. Native-only capture and V16 revalidation keep their existing interfaces.

The same extraction command accepts `--source-review-file PATH` with explicit
`--db` and `--source-state-root`. Its default action validates the exact OCR
candidate population, retained PDF/TSV/render bytes and field-specific visual
witnesses, then prints a read-only preview. `--apply-source-review` persists
that reviewed node in the existing evidence ledger. This action does not call
the model, run OCR, or publish a financial fact. A later exact cached capture
can reuse the review and publish accepted rows through the existing source-fact
writer. Rejected rows remain in the reviewed population. The reviewer identity
and reviewer kind must describe who actually performed the visual review.

Financial readers require an explicit product source-state root to admit OCR
facts. The server uses an explicit `--state-root` when supplied. Otherwise, an
explicit `--repo-root` supplies the same product-state authority that already
configures its database and child processes. The checkout default grants no OCR
source authority. Artifact builds use `--source-state-root`. Missing or changed source,
layout, review, cutoff or publication evidence makes that OCR fact unavailable
to reports, Ask, research and DCF. Native fact reads keep their prior rules.
Before live acceptance, confirm that the configured canonical service supplies
the explicit root and that it is the root used by the extraction ledger's registered
PDF, TSV and render bytes. Then reopen one reviewed OCR fact through the shared
fact reader and its pinned PDF page and image routes. Record the source hash,
document version, page, word regions, review and cutoff in that check. A
successful app start alone is not reader-parity evidence. Do not infer the root
from the database path or a checkout.
The canonical source peek offers an OCR-only PDF page and word-region link when
the legacy document identity matches the admitted source hash. The existing
viewer verifies the pinned document version and PDF bytes for both the page
and image request; mismatch returns 404. No new scheduled job, store, provider
route, or general trust flag is added. This path does not fill OCR-missed chart
values or prove whole-document financial completeness.

## Canonical derivation input receipts (2026-10-27)

The existing derivation stage uses its typed outcome directly. It reports
`missing_canonical_input_reference` when raw fundamentals exist but exact
canonical input pins are unavailable. It does not label that state as absent
on-disk data. Current-statement and KPI-transform derivations share one
input-reference reader and snapshot owner. New lineage records pin the selected
observation, resolution and source version. This adds no operator action, job,
store or provider. Legacy unversioned lineage does not gain canonical reader admission.


## Optional theme generation retirement (2026-10-27)

Retire `seed_themes.py`, `backfill_seed_decisions.py` and
`run_ledger_synthesis.py`, their exclusive libraries, model purposes, schemas,
and evaluation specifications. Keep explicit owner decisions and current process
tenets. Ask no longer imports generated theme or stance context. Migration
`0067_retire_theme_generation` removes only the two retired purposes from budgets,
budget alerts and evaluation verdicts. It checks the schema, inbound foreign keys
and deletion triggers before mutation. Live history deletion remains a release
operation. No installed service or task changed.

Report capture no longer selects quarterly narrative caches, extra IR summary
cards, SayDo narrative cards, or the SayDo filter. Their three exclusive capture
locks are removed. Retained selector aliases keep their original IDs. Candidate
builds no longer scan every ticker-prefixed temporary file. They prepare the
retained inputs before reuse and compare the canonical reader body.

The source authority digest now binds the actual explicit `SourceReadContext`.
The existing bounded source verifier checks original financial bytes, including
approved roots outside the output root. The research publisher supplies the
content assessor to the existing atomic artifact commit. Assessment runs under
that commit's writer snapshot. A changed or unavailable source blocks reuse or
publication. This adds no operator action, provider, job, source copy or store.


## Managed calendar-year HTML releases (2026-10-27)

Discovery can publish the existing manifest `press_release` HTML cell through
the managed issuer-document owner. The stored full fiscal year end must be
exactly `12-31`. Any fiscal witness must also be exactly `12-31`. A stored
month of 12 is insufficient. The authorization result retains its existing
month field and also carries the validated full calendar.

The existing classifier separates issuer identity text from release body text.
Linked archive headlines cannot supply the positive release signal. PDF and ZIP
bytes labeled as HTML are rejected. The single closed media/suffix map admits
`text/html` and `.html` only for `ir_press_release`. Both preparation routes and
uncommitted replay use the same admission predicate.

Managed success preserves raw bytes, URL, document inventory and attempt
accounting. It does not run legacy categorization or create an incoming-URL
sidecar. Existing mismatch ordering, source-period selection, PDF/XLSX behavior,
local HTML/HTM upload and committed recovery remain. This adds no command,
source fetcher, store, schedule, narrative product or financial-fact writer.
The implementation and fixtures perform no live collection or host mutation.

## October 28 position-coaching backend retirement

The generated position verdict is retired locally. `/review` returns deterministic
position facts and starts no background verdict. The `/actions/position-review`
endpoint, CLI `--verdict` path, fixed behavioral override, frozen seed rules and
capacity-context read are removed. The normal company, earnings and source
operations remain. The existing backend reader uses explicit or configured
database authority. This source change does not stop or alter a canonical-host
service or task. Frontend, input-library and history closure is still in progress;
final release evidence must cover the integrated candidate.

## Single-accession SEC refresh CLI (BHA-161 — 2026-11-24)

Disposition: **bounded headless backend command, no new dashboard action or schedule**.
`execution/refresh_sec_accession.py` (`src/provenance/sec_accession_refresh.py`) validates
and refreshes one explicit `(inventory_key, accession_number, expected_cik)` request
through existing sealed SEC inventory and approved Inline-XBRL boundaries. Dry-run is
the default. Upfront read-only SQLite validation rejects missing inventories, CIK
mismatches, exact amendment-form mismatches (`10-K` vs `10-K/A`), and altered
selection checkpoints before claiming bounded `JobLock` write sets or opening network
requests. Byte acquisition and Inline-XBRL extraction persist separate typed receipts,
with idempotent resume and `--cancel` support under `.tmp/sec_accession_refresh/`. No UI
route, scheduled task, managed service, or database schema changes.

## Derivation scope and CompanyFacts-anchored skips (2026-11-25)

The derivation stage now validates canonical input selections only for the
logical keys of the rows it requested. Drift in another issuer's row no longer
fails every ticker's derivation; drift in the caller's own keys still fails
closed. A derived KPI row anchored to a SEC CompanyFacts snapshot is skipped and
reported as `companyfacts_derived_fact_requires_input_lineage`, matching the
existing capture refusal, instead of aborting the whole refresh. No surface
change: no operator action, job, store, provider or schema is added.

## Wave 2 dead-subsystem schema and CLI retirement (2026-11-28)

Disposition: **retired unused offline CLIs and 27 verified-empty tables; no active cockpit or scheduled surface changed**.
Migration `0080_retire_unused_ask_audit_search_fact_archive_population_tables` drops 27
zero-row tables (110 triggers) and 5 views across four unused subsystems (sealed/shadow Ask
audit & heterogeneous retrieval traces, fact-search v2 projections, archive generation
catalog, and population cutover ledgers) with strict `COUNT(*) == 0` and dependency
preflights. The 6 retired offline CLIs (`audit_ask_retrieval_cutover.py`,
`audit_data_cutover_readiness.py`, `evaluate_population_cutover.py`,
`generate_ask_retrieval_production_scopes.py`, `populate_retrieval_runtime.py`,
`register_archive_generation.py`) and their 7 backing modules are removed. Active Ask
(`grounded` and `legacy` modes), `/source/version/<id>`, and all scheduled jobs remain
unchanged.

## Wave 3 guarded SEC-attachment compaction flag (2026-11-28)

Disposition: **additive opt-in flag on existing offline compaction CLI; no new schedule or UI action**.
`execution/compact_evidence_and_coverage.py` adds `--prune-uncaptured-sec-attachments`
(implemented in `src/provenance/evidence_compaction.py`). Under the existing single-writer
`JobLock` and guarded append-only trigger maintenance transaction, it prunes uncaptured
`sec_financial_report`, `sec_supporting_attachment`, and `sec_exhibit` rows from
`expected_documents` and their dependent `source_coverage_assessments`,
`expected_document_obligation_bindings`, and `expected_document_lifecycle_revisions` chains
while preserving all primary filings, IR documents, captured/extracted/quarantined/failed
rows, and external FK references. Dry-run remains the default.

## Wave 4 guarded legacy match audit-blob compaction flag (2026-11-28)

Disposition: **additive opt-in flag on existing offline compaction CLI; no new schedule or UI action**.
Migration `0082_compact_legacy_match_blobs_and_drop_dead_tables` retires two verified-empty,
unreferenced tables (`investor_calibration`, `research_snapshot_admission_receipts`) and adds
`compacted_at` to `legacy_fact_evidence_match_revisions`. `execution/compact_evidence_and_coverage.py`
adds `--compact-legacy-match-blobs` (implemented in `src/provenance/evidence_compaction.py`) to
clear redundant audit JSON payloads (`candidate_manifest_json`, `fact_payload_json`,
`original_locator_json`) on accepted match revisions under the existing single-writer `JobLock`
and append-only trigger maintenance transaction while preserving `relocated_locator_json`,
`matched_entry_sha256`, all SHA-256 digests, and `integrity_audit` parity. Dry-run remains the default.

## Google Finance Beta first-source IR document discovery (2026-11-28)

Disposition: **additive discovery adapter and opt-out flags on existing `execution/discover_ir_documents.py` CLI; no new schedule or UI action**.
`src/ir_pipeline/discover/google_finance.py` extracts outbound `files.quartr.com` PDF links
(`presentation` and `press_release`) from Google Finance Beta's Earnings tab (`?tab=earnings`)
for NASDAQ/NYSE tickers as the first discovery source before falling back to per-issuer IR
crawling (`discover_inventory_hybrid`). Manifest notes record explicit
`discovered:google_finance_quartr:<url>` provenance; `--skip-google-finance` and
`--include-ir-site` preserve direct issuer IR site discovery and Excel supplement fallback.

## Wave 5 dead embedding, image-OCR, and fact-selection retirement (2026-11-28)

Disposition: **retired unused offline CLIs and 10 verified-empty tables; no active cockpit, report, DCF, Ask, or scheduled surface changed**.
Migration `0083_retire_embedding_image_ocr_and_fact_selection` drops 10 verified-empty tables
(39 triggers including 2 vector-only cross-triggers on `search_projection_seals`) and 2 views
(`v_search_embedding_model_promotion_current`, `v_fact_selection_current`) across three unused
subsystems: local vector/embedding promotion (`search_embedding_*`), image OCR extraction
governance (`image_ocr_*`), and retired fact selection / orphan attention repair
(`fact_selection_decisions`, `current_fact_selection`, `operations_attention_repair_references`).
Four retired offline CLIs (`build_evidence_vector_index.py`, `evaluate_embedding_models.py`,
`promote_embedding_model.py`, `backfill_image_ocr_evidence.py`) and 8 backing modules
(`src/search/local_vector.py`, `embedding_promotion.py`, `embedding_eval.py`,
`embedding_runtime_artifact.py`, `embedding_runtime_registration.py`,
`src/provenance/image_ocr_extraction.py`, `legacy_canonical_parity.py`, `scope_identity.py`)
are removed. Lexical FTS5 search, PDF OCR governance, research snapshots (lexical-only mode),
and all active cockpit/report/Ask/DCF/cron paths remain unchanged.

## Wave 6 trigger and operational integrity-audit slimming (2026-11-28)

Disposition: **schema trigger consolidation and offline integrity-audit simplification; no active cockpit, report, DCF, Ask, or scheduled surface changed**.
Migration `0084_slim_triggers_and_audit_surface` drops 315 redundant SQLite `BEFORE INSERT/UPDATE/DELETE`
guard triggers whose invariants are owned by typed Python persistence models, `CHECK` constraints,
and foreign keys, while preserving all 11 data/FTS5/dirty-flag sync triggers, all runtime-referenced
triggers, all `canonical_financial_revision` cache-token immutability triggers, and all active
financial-lineage contract guards. `src/provenance/integrity_audit.py` removes dead 0-row/v2
cryptographic-chain audits (`_audit_fact_plane_v2`, `_audit_semantic_dispositions`,
`_audit_ocr_governance`, `_audit_source_inventory_seals`, `_audit_search_corpus`) and hardcoded
`sqlite_master` append-only trigger-name assertions while retaining all operational integrity checks
(`PRAGMA foreign_key_check`, `PRAGMA integrity_check`, blob bytes, external archives, fact match
proofs, observation resolution, fact compatibility drift, issuer/reporting registry, source
coverage, and `verify_filing_xbrl_run`).
