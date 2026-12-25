# LLM quota and scheduling registry

This runbook is the single current repository authority for collision avoidance among
scheduled kernel LLM work and interactive agent bursts. Global delegation and quota
principles come from `agent-operations.SCHEDULING.md`; `src/kernel/llm.py` owns transport
behavior (`llm_calls.md`).

## Scheduling contract

- Timezone is `America/Los_Angeles`.
- The kernel enforces two protected windows in code (`kernel.loop.protected`): 03:55–05:05
  daily, and day 1 of each month 19:55–23:35 for the model eval, the largest burst. Eval
  LLM work skips the daily one; all other kernel LLM work skips both. A material
  interactive or multi-agent burst must finish before the day-1 window; space planned
  bursts at least 6–7 hours apart.
- Register every new scheduled LLM leg in the table below in the same change. Verify the
  live scheduler against the checked-in task definition before relying on its time.
- Task definitions live in `src/kernel/schedule/` (S4U, IgnoreNew, data folder
  `%COUNTERREAD_HOME%` outside the checkout). Each wrapper loads `kernel_env.bat`; the
  kernel has no provider fallback to disable.
- Scheduled work degrades per item on a transient membership-transport failure: the item is
  marked failed in its run record and the next run retries it. Setup failures stay loud and
  nonzero.
- Resume a quota-interrupted agent when its context remains valid; do not repeat completed
  work.

## Current window registry

| Job | Schedule | LLM work and constraints |
|---|---|---|
| `counterread_loop` | every 4 hours at 01:20, 05:20, 09:20, 13:20, 17:20, 21:20 | `run_kernel_loop.bat` → `python -m kernel loop` (`src/kernel/loop.py`; task `counterread_loop.task.xml`, PT60M). Release discovery (SEC 8-K item 2.02 and quarter-end 6-K, SEC acceptance time as arrival), transcripts, Form 4 filings and the disclosure sweep make no LLM calls, except: the sweep's tone score, one call per new call transcript (purpose `transcript_qa_judgment`, reused while the text is unchanged); call-only KPIs (`call_kpis.py`, membership only, never the metered key), one call per unread call transcript for an issuer named in `call_kpis.json`; slide decks (`deck_notes.py`, membership only, never the metered key), one read of the whole PDF per deck and prompt version plus one second read of the pages that need it, in parts when the PDF is over 17 MB or 100 pages, at most 3 such reads started a pass, after the reports unless the deck's own report is being written, and none after a usage-limit refusal or a timeout; and readouts, at most three calls each (two gate-driven revisions), paid once per evidence hash (what the evidence says, not its row ids) and at most three saved per quarter in 24 hours. A gate refusal is recorded and retried on the same evidence after 24 hours, three tries in all (`store.MAX_REFUSAL_RETRIES`); a change of evidence, gate, prompt or model starts again. Daily duties, once per local date on the first pass that can finish them: `risk.sync`, `portfolio.book_cma`, and `decisions.sync` (all no LLM). Measured 28–77 s per call on the membership transport (a whole deck: 100–220 s, its second read 30–65 s); worst season run about 25 minutes, most runs make no calls. The day-1 21:20 pass makes no calls. Calls are `llm_call` rows in the kernel `runs` table. Network steps run outside write transactions (WAL, 30 s busy timeout). |
| `counterread_backup` | daily 02:40 | **No LLM call.** `run_kernel_backup.bat` (task `counterread_backup.task.xml`, PT1H): `kernel backup --keep 14`, `kernel offsite --keep 30` (encrypted upload of the newest backup and each new blob once), `kernel drill` when the last drill is 30 days old, then `kernel doctor --backups`. The doctor checks only that the `claude` CLI is signed in; it sends no prompt. Duration: minutes. |
| `counterread_eval` | monthly, day 1 20:00 | `run_kernel_eval.bat` (task `counterread_eval.task.xml`): `kernel eval capture` freezes up to 3 cases for each kernel purpose into a dated folder outside the repository; `kernel eval run --candidate <model> --spend-cap 25` has the incumbent and the candidate write each case (up to two gate-driven revisions for a readout, one for every other purpose) and the judge compare each passing pair twice; `kernel eval status`; `kernel eval style --grade` (deterministic cases plus one judge call). About 85–135 calls plus one; 40 minutes to 2.9 hours at the measured call times, inside the task's PT3H30M limit and the day-1 window. The candidate's calls are metered (`llm.gemini`, `gemini_backend.md`) and stop at the per-run cap; capped calls count as candidate errors, so a capped month yields HOLD, never a loss. Each verdict is a `runs` row (job `model_eval`). A transport failure is an error, never a loss; the next month runs again. |

## Registration evidence

For a new or moved job, record the checked-in task definition, verified live schedule,
purposes invoked, expected maximum duration, budget behavior, transient-degradation
behavior, and adjacent windows. If any are unknown, do not claim the slot is
collision-free.
