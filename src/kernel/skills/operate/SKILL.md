---
name: kernel-operate
description: Run one on-demand Counterread kernel job from a chat with no reader open, and report it - refresh one company now, a research memo, a bear-case, red-team or exec-pay lens, predictions (add, list, judge), tenet distillation, business factors, the model eval, the shared DCF assumptions and a re-price of every DCF, a decision's falsifier, and an open question for the owner. Use when the owner asks for one of these in chat.
---

# Kernel operate

Each procedure below is one `kernel` command. Run it, read its JSON, and report the result in
a few sentences. Do not write the memo, lens or verdict yourself: the command writes it
through the kernel gate, and you report what it wrote.

## Before any command

- **Database.** Run where the kernel database lives. On the host, `kernel_env.bat` sets
  `PY`, `PYTHONPATH` and `KHOME` (from `COUNTERREAD_HOME`); the database is
  `%KHOME%\counterread.db`. Write `<db>` below for that path. Never use the checkout's
  `data/portfolio.db`. A Mac test uses an explicit scratch copy under `.tmp/` and deletes it.
- **Host writes.** From the Mac, a command that writes to the host database is a host
  write: read `directives/agent_host_operations.md` first. `python -m kernel.host` is for
  read-only inspection only.
- **Protected LLM windows.** The kernel refuses LLM work from 03:55 to 05:05 PT every day,
  and on day 1 of the month from 19:55 to 23:35 (the eval owns that window and is refused
  only in the morning one). A refusal prints `refused: protected LLM window` and exits 4.
  Tell the owner when the window ends; do not retry inside it.
- **Quota.** LLM calls use the membership pool (`src/kernel/llm.py`), shared with interactive
  sessions. Space a burst (many names, the eval) away from the windows in
  `directives/llm_quota_scheduling.md`. A call that fails on quota shows reason `quota` in
  `failures` or the `llm_call` row. Do not retry it in a loop. `--allow-api-key` (loop only)
  is metered: use it only with the owner's yes for that one run.
- **Exit codes.** 0 done, 1 done with a refused or failed item, 2 bad input, 4 refused
  (protected window or a feed refusal). Report a non-zero code with its stderr line.

## Refresh one company now

`python -m kernel loop --db <db> --since <season start> --ticker <T> --no-tracker`

- Preconditions: none for the fetch; readouts need the LLM rules above. `--since` is the
  scheduled loop's value (`run_kernel_loop.bat`). Repeat `--ticker` for more names. Add
  `--no-llm` to fetch only.
- Writes: the SEC companyfacts and filings, transcripts, Form 4 filings, prices and
  consensus for the name, the disclosure sweep's alerts, then each due readout (and its
  commitments) and a due pre-earnings brief. The book-wide daily duties are skipped
  (`"daily": "skipped: one-name refresh"`); the next scheduled pass runs them. The `dcf`
  duty rebuilds a DCF whose name printed since the run (a new run); `needs_review` lists models
  it did not save: owner-entered ones, failures and a value outside half to twice the run's.
- Report: per step, what was acquired or failed (`sec`, `filings`, `transcripts`,
  `insiders`, `sweep`); each readout's `period_end`, `status` and artifact (reader
  `/r/<artifact_id>`); a refusal's reason. Say "no readout was due" when `readouts` is empty.

## Research memo

`python -m kernel research --db <db> --ticker <T>` (`--no-acquire`: stored sources only)

- Preconditions: LLM rules. It acquires the latest SEC reports first.
- Writes: the SEC reports and facts, then one gated memo artifact.
- Report: `status` (`saved`, `reused`, `refused`, `no_source`), `period_end`, the reader
  link `/r/<artifact_id>`, and each `failures` item for a refusal.

## Bear case, red team or exec pay

`python -m kernel lens <bear_case|red_team|exec_pay> --db <db> --ticker <T>`

- `red_team` with no `--ticker` attacks every held name; `--book` writes the cross-book
  attacks. `exec_pay` fetches the latest proxy first (`--no-acquire`: stored only).
  `--force` writes again when this month's lens is on file.
- Preconditions: LLM rules.
- Writes: one lens artifact per name; a bear case also writes its failure modes as
  predictions; a red team writes items the owner answers with `kernel respond`.
- Report: per name, `status`, the artifact link, the count of `items` and `predictions`,
  and the `reason` for `skipped`, `refused` or `no_source`.

## Predictions

- Add: `python -m kernel predictions add --db <db> --ticker <T> --body "<text>" --due
  <YYYY-MM-DD>`. For a figure the code judges, add `--metric <key> --comparator
  <ge|gt|le|lt|eq|range> --low <n> [--high <n>] --target <quarter end>`. Writes one journal
  row (kind `prediction`). Report its `id`.
- List: `python -m kernel predictions list --db <db> [--ticker <T>]`. Writes nothing.
  Report each open prediction with its due date.
- Judge due ones: `python -m kernel predictions judge --db <db> [--ticker <T>]`. Figure
  predictions are judged in code; each other due prediction takes one grade call (LLM
  rules). `--no-llm` judges the figure ones only. Writes the outcome on each judged row.
  Report each `id` with its outcome, and each `open` one with its `reason`.

## Distill tenets

`python -m kernel tenets distill --db <db>`

- Preconditions: LLM rules. It reads the owner's notes newer than the last distilled one.
- Writes: proposed tenets only; a proposal changes nothing until the owner approves it
  (`kernel tenets approve --id <n>`, or `reject`).
- Report: `no_new_notes`, or each proposed tenet in its words with its id. Do not approve
  one for the owner.

## Business factors

`python -m kernel feeds factors --db <db> [--ticker <T>]` (default: every held name)

- Preconditions: LLM rules; one call per name whose inputs changed.
- Writes: the name's factor loadings (`reused` when the inputs did not change); the output
  also shows the book vector. An owner loading (`kernel feeds factor --ticker <T> --factor
  <label> --loading <0-1> --note "<why>"`) wins over the model's, and a refresh never
  replaces it.
- Report: per name, `status`, and the book's largest factor loadings as written.

## Restore carried source bytes

`python -m kernel feeds bytes --db <db> [--ticker <T>] [--limit <N>]`

- Writes: fetches again each carried document that has a URL and no bytes, one at a time, and
  keeps the file only when it hashes to the stored `sha256`. Nothing else changes; a rerun
  skips kept files.
- Report: `candidates`, `stored`, `bytes`, and `failed` with a reason per document
  (`sha_mismatch` with the fetched hash, `http_<code>`, `timeout`, `private_address`).
  Say which documents the issuer replaced; do not loosen the hash rule.

## Model eval

- Status: `python -m kernel eval status --db <db>`. Writes nothing. Report each verdict.
- Run: `python -m kernel eval capture --db <db> --cases <folder outside the repository>`,
  then `python -m kernel eval run --db <db> --cases <same folder> --candidate <model>`.
- Preconditions: refused 03:55 to 05:05 PT. About 85 to 130 membership calls: run it in the
  day-1 evening slot or with the owner's yes for another slot. A candidate outside the
  membership pool (the `--candidate` help names which) is metered (capped by `--spend-cap`: CLI default 15 USD, the monthly task passes 25): ask the
  owner first and pass the cap they approve.
- Writes: frozen cases in the folder, `llm_call` rows and one `model_eval` verdict row per
  purpose.
- Report: per purpose, the verdict (`SWITCH_DOWN`, `KEEP_INCUMBENT` or `HOLD`), its
  reason, and `spend`. `status` says whether a candidate is ready to switch.

## Shared DCF assumptions and re-pricing every DCF

- Show: `python -m kernel dcf shared --db <db>`. Writes nothing.
- Change: `python -m kernel dcf shared --db <db> --set risk_free_rate=<decimal> --set
  equity_risk_premium=<decimal> --set tax_rate=<decimal> --note "<why>"`. Rates are
  decimals (0.043 is 4.3%). Writes a new version only when a value moved. A model keeps its
  own values until it is re-priced or edited.
- Re-price, preview: `python -m kernel dcf reprice-all --db <db>`. Writes nothing.
- Re-price, save: the same command with `--save`, only after the owner saw the preview and
  said yes. Writes one new run per moved model; each records the shared version.
- Preconditions: no LLM. The reader page is `/dcf/assumptions`.
- Report: the version and its values; per name, `status` (`preview`, `saved`, `current`,
  `not_shared`, `failed`), the value per share `before` and `after`, and the inputs that
  moved. A DCF value is the owner's model, not a fact.

## A decision's falsifier

`python -m kernel drafts falsifier --db <db> --id <decision id> --text "<what proves it wrong>"`
(`--drop` removes it)

- Preconditions: the id is an owner decision (`kernel journal --db <db> list`), not a
  waiting draft. No LLM.
- Writes: the falsifier in the decision row; the replaced text goes to
  `falsifier_history` with the time.
- Report: the decision id and the falsifier as now stored.

## Grade a closed position

`python -m kernel journal --db <db> grade <position id> [--exit-reason "<why>"] [--lessons
"<text>"] [--outcome played_out|broke|mixed|unrelated]`

- Preconditions: the id is a closed `position` row (`kernel journal --db <db> list --status
  resolved`); the words are the owner's. No LLM.
- Writes: a new `position` row with the grading that supersedes the closed one; the old row
  stays.
- Report: the new row's id and the fields as stored.

## Ask the owner a question

`python -m kernel review add --db <db> --title "<question>" [--summary "<what to decide>"]
[--link /c/<TICKER>] [--ref <stable id>]`; `kernel review list --db <db>` shows open and
answered questions; `kernel review answer --db <db> --key <key> --text "<answer>"` records
an answer the owner gave in chat.

- Preconditions: a decision only the owner can make. No LLM.
- Writes: one `settings` row keyed `review:questions:<ref>`; a second add with the same
  `--ref` changes nothing. The owner answers on the reader's `/review` page (linked from
  Today). The answer is recorded; nothing runs.
- Report: the key, and later the recorded answer.
