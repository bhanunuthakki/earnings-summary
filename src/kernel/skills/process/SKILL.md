---
name: process
description: Backend-only skill for recording free-form ex-ante investment notes, collating them onto monthly brokerage trades (+/- 30 days), gating and grading decision clarity with an LLM rubric + eval, auditing the 2x2 Process-vs-Outcome scorecard against SPY, managing tenets, and answering red-team challenges.
---

# Investing Decision & Process Keeping

Use this skill whenever the owner records, appends to, revises, or reviews an investment decision, asks to triage unexplained trades, asks for decision-making coaching against `SPY`, or updates tenets, affirmed limits, or red-team responses. There is no `/j` frontend UI: all capture, grading, and process review runs through typed kernel CLI commands (`src/kernel/decisions.py`, `src/kernel/tenets.py`, `src/kernel/journal.py`, `src/kernel/lenses.py`).

## Authority & Safety

- Every command takes an explicit `--db <db>`. Read live host state with `python -m kernel.host sql` (read-only). Follow `directives/agent_host_operations.md` before any write on the canonical Windows host. Never create a checkout-local `data/portfolio.db`.
- **Never fabricate owner beliefs.** Record only the owner's own words and review judgment.
- **Prefix-append-only notes:** Once a decision is `active`, SQLite (`decisions_ex_ante_immutable`) blocks edits to `decided_on`, `action`, `source`, `created_at`, and any existing text in `notes`. Additional dated thoughts on the same trade (`±30 days`) append below prior notes (`[YYYY-MM-DD] ...`); changing a thesis uses `revise`, which inserts a superseding row (`supersedes_id`).

## 1. Capture Free-Form Notes & Enforce the Clarity Gate (`record`, `revise`)

Notes are natural prose—never force the owner into separate rigid CLI fields. Every non-`size` note is graded against `src/kernel/evals/rubrics/decision_clarity.md` (`variant`, `falsifiability`, `coherence`; threshold `0.67`; critical failures: missing/unfalsifiable/price-circular kill condition, or buying a `broken` thesis without addressing the broken rule):

```bash
python -m kernel decisions record --db <db> \
  --ticker <TICKER> \
  --action <buy|add|trim|sell|hold|pass|size> \
  --note "<owner's free-form rationale and what would prove them wrong>" \
  [--date YYYY-MM-DD] \
  [--size-usd <dollars>] \
  [--target-weight <0-100>] \
  [--new] \
  [--as-is]
```

- **Capture gate (reject with explicit override):** Without `--as-is`, `record` runs the LLM clarity rubric before writing. If the note fails (`ClarityGateError`, exit code `2`), nothing is saved; report the exact facet scores and critique to the owner and ask them to sharpen the note. Only pass `--as-is` when the owner explicitly asks to save raw, then run `python -m kernel decisions grade --db <db> --id <id>` (outside protected windows) so the low grade is recorded immediately.
- **Automatic `±30d` collation:** For `buy`/`add`/`trim`/`sell`, `record` automatically collates the dated note onto any matching same-side decision or unexplained trade within **30 days before or after** `--date` (pass `--new` only when logging a genuinely separate trade inside 30 days).
- **Non-trade calls & target weights:** Encourage recording explicit `hold` (holding through pressure) and `pass` (rejected evaluation names) calls. Recording `--action size --target-weight <pct>` updates `/risk` (`risk.targets`) and supersedes prior standalone `size` rows on that ticker without triggering the trade clarity gate.
- **Revising a thesis:** `python -m kernel decisions revise --db <db> --id <id> --note "<updated view>" [--target-weight <pct>] [--as-is]` appends a superseding row without erasing prior notes.

## 2. Monthly Trade Sync & Unexplained Trades Inbox (`sync`, `inbox`, `explain`)

Daily loop duty `decisions.sync` ingests material single-name and active-sleeve fills (`>= $1,000` per calendar month, automatically skipping cash sweeps `FDRXX`/`SGOV`, passive index ETFs `VOO`/`VTI`/`SPY`/`RSP`/`QNDX`/`AVDE`/`AVUV`, and option contracts). Same-ticker, same-side fills in one calendar month group by `<TICKER>:<YYYY-MM>:<buy|sell>` and sum idempotently into one `size_usd`.

- Matching notes within **`±30 days`** of the month's fills link automatically. Unmatched fills sit in the inbox (`status = needs_why`, deterministic `clarity_score = 0.0`).
- Inspect pending fills: `python -m kernel decisions inbox --db <db>` (flag any buy where `thesis=broken`).
- Attach an owner note to an inbox row (especially older than 30 days) with the same clarity gate:
  `python -m kernel decisions explain --db <db> --id <id> --note "<owner's note>" [--as-is]`

## 3. Grade Process & Coach with the 2×2 Matrix (`grade`, `scorecard`, `review`, `eval`)

All market return math (`SPY` dividend-adjusted closes at `90d`, `180d`, `365d`, `to-date`) and `thesis_then` lookups are deterministic code; clarity of thinking is graded by the LLM rubric (cached by `notes_sha256` so unchanged notes are never re-graded):

1. Grade any ungraded or migrated notes (refused during protected LLM windows):
   `python -m kernel decisions grade --db <db> [--id <id>] [--force]`
2. Run the scorecard (zero LLM calls):
   `python -m kernel decisions scorecard --db <db> [--as-of YYYY-MM-DD] [--json]`
3. Coach around the four diagnostics:
   - **2×2 Process-vs-Outcome Matrix:** *Earned Wins* (passed rubric + beat `SPY`), *Lucky Wins* (thin/unexplained + beat `SPY`), *Sound Process / Early* (passed rubric + trailing), and *Unforced Errors* (thin/unexplained + trailing). Surface any `ungraded` count explicitly rather than guessing.
   - **Clarity Edge:** Hit rate and average signed alpha spread between `Sound Process` and `Thin / Unexplained`.
   - **Behavioral Patterns:** `Buys & Adds` vs. `Sells & Trims` vs. `Holds & Passes`, repeated tickers (`>= 3` calls), and any `bought_on_broken_thesis` flags.
   - **Owner Post-Mortem:** Record explicit lessons without altering ex-ante notes:
     `python -m kernel decisions review --db <db> --id <id> --outcome <earned_win|lucky_win|sound_process|unforced_error|early> --note "<owner's lesson>"`
4. **Calibrate the grader:** Run `python -m kernel eval decisions --db <db>` (deterministic rubric/fixture checks) or `--grade` (live LLM calibration against `src/kernel/evals/golden/decision_clarity.json`).

## 4. Tenets, Red-Team Challenges & Affirmed Limits

- **Tenets (`src/kernel/tenets.py`):** `kernel tenets list --db <db>`, `distill` (grounded against `decisions.evidence`; refused in protected windows), `add`, `approve`, `reject`, `revert`. Never approve a proposal for the owner.
- **Red-Team Challenges (`src/kernel/lenses.py`):** `kernel journal --db <db> list --status open` and `kernel respond --db <db> <id> <refute|accept|defer> ["<reason>"]`.
- **Affirmed Limits (`src/kernel/journal.py`, read-only on `/p`):** `kernel journal --db <db> add --kind constraint "<limit>"` and `act <id> <archive|supersede> ["<new body>"]`.
