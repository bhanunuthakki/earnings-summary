# LLM quota and scheduling registry

This runbook is the single current repository authority for collision avoidance among scheduled application LLM work and interactive agent bursts. Global delegation and quota principles come from `agent-operations.SCHEDULING.md`; `src/llm/cli.py` owns transport behavior. Historical incidents live in `history/llm_quota_incidents_2026_07.md` and are evidence, not current procedure.

## Scheduling contract

- Timezone is `America/Los_Angeles`.
- Protect 04:00–05:00 daily for the morning pipeline (its LLM load is about 25 calls a day after 2026-11-23; the run takes about 35 minutes), and day 1 of each month 20:00–23:30 for the model-eval sweep, the largest burst. A material interactive or multi-agent burst must finish before either window; space planned bursts at least 6–7 hours apart. `execution/db_gc.py` keeps its own 03:00–05:00 database-write window.
- Register every new scheduled LLM leg in the table below in the same change. Verify the live scheduler against the checked-in task definition before relying on its time.
- Every checked-in task wrapper delegates through `cron/run_python.bat`. Provider order comes from the shared fleet policy; the wrapper disables subscription fallback by default through the policy's canonical control. Changing providers must not require editing task definitions or purpose/model semantics.
- Scheduled work degrades per item on transient membership-transport failure: persist an explicit deferred tally and retry next run. Setup failures and configured hard budget stops remain loud and nonzero.
- Resume a quota-interrupted agent when its context remains valid; do not repeat completed work.

## Current window registry

| Job | Schedule | LLM work / constraint |
|---|---|---|
| `run_morning_pipeline` | daily 04:00 | post-earnings readouts are reused unless their evidence changes (`reuse_key_sha256`, 2026-11-23; before that the same readouts were paid for daily); news classification, decision-condition extraction, eligible pre-earnings briefs, and portfolio-only post-earnings readouts; canonical protected window. The stage_1 `material_news` classification sweep (2026-10-06, audit F1/F1b) runs inside this same window and leg — not a new window: per-ticker `material_news_classification` Opus calls now run with bounded concurrency (default ≤4 simultaneous calls, `run_triggers.py --scan-workers`), each ticker under a 180s per-ticker budget (`--scan-timeout-s`, deferred explicitly on timeout), with wave admission gated by the run's `--max-cost-usd` over the shared `llm_calls` ledger; a transient failure or budget stop defers the affected tickers explicitly and retries next run |
| `backfill_transcripts` | daily 02:00 | `saydo_commitment_extract` commitment scans (pre-existing leg, registered here 2026-10-07 at M3 closeout — documentation only; the 02:00 start is unchanged). `execution/backfill_transcripts.py` fetches/ingests text Q&A transcripts for the active universe, then spawns `execution/extract_commitments_from_transcript.py --auto` per in-window transcript lacking a durable scan receipt, which extracts forward-looking management commitments and novel indicators through the governed `saydo_commitment_extract` purpose (`LLM_MODELS` pin + `llm_budgets` cap + `llm_calls` ledger attribution). Expected maximum duration: the task ceiling is PT60M (`cron/backfill_transcripts.task.xml`); the scan set is bounded by the 5-quarter window and the durable typed scan receipts, so a rerun only pays for newly landed transcripts. Budget behavior: the `llm_budgets` row is $40/month in warn mode — an 80% crossing records an alert, and a blown cap proceeds with a logged warning (spend stays in the ledger); `LLMBudgetExceeded` hard stops apply only to `on_exceed='block'` purposes, not this warn-mode one. Transient degradation: per-item defer/retry — a transcript whose call fails transiently (transport error, quota-window exhaustion) writes no scan receipt, stays in the persisted pending set (`transcripts_without_scan_receipt` over `commitment_scan_log`/coverage receipts), and is retried next run; zero-commitment scans persist their marker so they are never re-paid; setup failures (`LLMSetupError`) and nonzero ingest/extract exits fail the run loudly (nonzero exit), and a quarantined peer ticker cannot block the rest of the batch. Adjacent windows: Sunday 01:30 `discover_ir_documents`, Saturday 01:40 `fetch_sec_xbrl`, daily 02:15 `scan_ir_transcripts`, daily 02:45 `backup_db`; the checked-in manifest agrees with the 02:00 start. The live Windows scheduler has not been verified from this Mac. |
| `kernel_shadow_loop` (installed 2026-11-29, shadow) | every 4 hours at 01:20, 05:20, 09:20, 13:20, 17:20, 21:20, Q4 2026 season | `python -m kernel loop --db <shadow kernel db> --since <season start>` (`src/kernel/loop.py`). Releases are discovered from SEC 8-K item 2.02 and quarter-end 6-K filings, with SEC's acceptance time as the arrival time; transcripts come from the issuer's results feed or page, else an aggregator page (`src/kernel/transcripts.py`); the pass also keeps SEC Form 4 filings and runs the disclosure sweep. None of these make LLM calls except the sweep's tone score: one call per new call transcript (purpose `transcript_qa_judgment`, reused while the transcript text is unchanged, skipped in the protected windows), so about two per issuer per quarter. A 4-hour cadence keeps arrival-to-readout under the 6-hour exit bar; hourly adds calls, not coverage. Calls go through `src/kernel/llm.py` (membership `claude -p`, model `claude-sonnet-5-5`, no provider fallback) and are logged as `llm_call` rows in the kernel `runs` table, not the legacy `llm_calls` ledger; at most two calls per readout (one gate-driven revision). A readout is paid for once per evidence hash: a saved one is reused, and a gate refusal is recorded in the kernel `runs` table and not retried until the evidence changes. A release-only readout comes first; the transcript's arrival changes the evidence and pays for one more. Measured 2026-11-28/29 on Mac: 28–77 s per call on the membership transport; a sync pass is 18–40 s. Expected maximum duration: 10 operating issuers × 2 calls ≈ 25 minutes in the worst run of the season; most runs make no calls. Protected windows are enforced in code per readout (03:55–05:05 daily, day 1 19:55–23:35), so the day-1 21:20 run makes no calls and its readouts wait for 01:20. Budget behavior: no legacy budget row applies; the cost ceiling is structural (two calls per changed evidence hash, about 3 readouts per issuer per quarter). Transient degradation: a failed fetch or call marks that one item failed in the run record and the next run retries it; a partially fetched SEC filing stores nothing and is retried whole; other issuers continue. Adjacent windows: daily 02:00 `backfill_transcripts`, 04:00 `run_morning_pipeline`. Task definition: `src/kernel/schedule/kernel_shadow_loop.task.xml` (S4U, IgnoreNew, PT60M, ends 2027-03-31), wrapper `run_kernel_loop.bat`; it bypasses `cron/run_python.bat` because the kernel has no fallback to disable and loads only the SEC contact from the secrets file. The host checkout is `runtime\kernel-shadow`; the loop no longer opens the live DB. The owner approved the install on 2026-11-29. |
| `disclosure_change_sweep` | Saturday 14:00 | changed-accession detector and materiality gate |
| `run_weekly_model_eval` | monthly, day 1 20:00 (weekly until 2026-11-23) | candidate sweep, judging, prompt A/B, and behavior distillation; about 380 judge calls per run; the harvest looks back 30 days, so the monthly cadence loses no evidence, but three consecutive verdicts now take three months |
| `kernel_model_eval` (registered 2026-11-29; no host task yet, takes this slot from `run_weekly_model_eval` at the K8 cutover) | monthly, day 1 20:00 | `src/kernel/schedule/run_kernel_eval.bat RUNTIME_DIR CASES_DIR CANDIDATE`: `python -m kernel eval capture` freezes up to 3 cases for each of 7 kernel purposes (readout, prebrief, research, ask, bear_case, red_team, exec_pay) into a dated folder outside the repository, `kernel eval run --candidate <model>` has the incumbent and the candidate write each case (one gate-driven revision each) and the judge (`claude-opus-5-5`) compare each passing pair twice, `kernel eval status` prints the verdicts, and `kernel eval style --grade` runs the deterministic style-drift case set (`evals/golden/style_drift.json`, no LLM) and grades the latest book style-drift attack against `evals/rubrics/red_team_cross_book.md` (one judge call). About 21 cases × 4–6 calls ≈ 85–130 membership calls plus one; at the measured 28–77 s per call that is 40 minutes to 2.8 hours, inside 20:00–23:30. Calls go through `src/kernel/llm.py` (membership `claude -p`, no metered key) and are logged as `llm_call` rows in the kernel `runs` table; each verdict is a `runs` row (job `model_eval`), each grade a `runs` row (job `style_drift_grade`). The kernel refuses eval LLM work in 03:55–05:05 and other kernel LLM work in the day-1 19:55–23:35 window, so the 21:20 shadow loop makes no calls. Transient degradation: a transport failure is a candidate or judge error, counted in the verdict and never a loss; too many errors yield HOLD, and the next month runs again. The wrapper bypasses `cron/run_python.bat` for the same reason as `kernel_shadow_loop`. |
| `fetch_news` quality scoring | with news fetch | bounded batches riding the morning-pipeline window when scheduled |

## Dedicated lens batches retired from source (2026-10-24)

The owner approved on-demand research lenses. The Friday `weekly_p2_lens_refresh` and Sunday `weekly_synthesis` declarations and dedicated runners are removed locally. A read of the canonical host's Task Scheduler on 2026-11-23 found no lens, synthesis, SayDo, stance, scenario, factor or calibration-narrative task, so these former windows and the ones named in the sections below are no longer protected. Manual lens generation, normal report builds and the separate dirty-artifact refresh remain. The scheduler runbook binds the deployment candidate and predecessor-code rollback. Dated historical window records remain unchanged.

## Registration evidence

For a new or moved job, record the checked-in task definition, verified live schedule, purposes invoked, expected maximum duration, budget behavior, transient-degradation behavior, and adjacent windows. If any are unknown, do not claim the slot is collision-free.

## Decision-nudge source retirement (October 25, 2026)

The owner retired automatic decision prompts. The dedicated runner, task XML,
wrapper and manifest entry are removed locally. Old callbacks cannot send a new
prompt. Historical pending replies cannot take the next normal chat message.
The former task made no LLM calls. Its live registration is unverified and
unchanged; source retirement is not a live scheduler claim.

## Additional source retirements (October 25, 2026)

Weekly personal-review packets, monthly calibration narratives, continuous capture
polling, coaching pings and automatic session distillation are retired from source.
The morning pipeline no longer starts a proactive standup. Their former live
registrations are unverified. Do not infer reclaimed quota or host retirement from
this file; the canonical release must verify stopped services and retired tasks.

## On-demand process research (October 25, 2026)

The dedicated `ledger_synthesis`, `red_team`, `tenet_accountability` and
`thesis_collision` schedules are retired from source. Generated standing-stance
synthesis is retired, including its manual command. The other explicit backend
invocations remain. None of these tasks is registered on the canonical host (read
2026-11-23), so their former windows are no longer protected.

## Pairwise SayDo narrative retirement (October 26, 2026)

The owner removed generated pairwise narratives and model-driven row selection. Their dedicated Saturday 02:20 task, wrapper and runner are retired from source. Retained source-linked commitment extraction runs under its existing owner. Recorded comparisons and verdicts remain. The live task is absent from the canonical host (read 2026-11-23); its former window is no longer protected.

## Additional on-demand analysis (October 27, 2026)

Advisor-stance scoring, business-factor refresh and scenario-prior refresh have no dedicated source schedule. Their existing manual backend commands remain. Their former Sunday 06:30 and 11:30 and first-of-month 03:40 tasks are absent from the canonical host (read 2026-11-23), so those windows are no longer protected. No installed task or service changed here.

## On-demand transcript audit qualification (October 27, 2026)

The retained transcript-summary command adds its required
`transcript_summary_claim_audit` verification call within the same explicit
summary invocation. Native qualification is a supervised on-demand evaluation,
with one isolated ledger writer and private proof fixture. It adds no Scheduler
identity or recurring window. Discovery keeps `--summaries` opt-in; its normal
scheduled wrapper does not request those summaries. Preserve the existing protected
windows and holds. Inspect current membership capacity before any qualification
burst; exhausted membership capacity does not authorize a metered fallback.
