# earnings-summary — Project Rulebook

Pull-only localhost equity-research platform. All product code lives in `src/kernel/`, run as `PYTHONPATH=src python -m kernel <verb>` (`kernel serve` is the reader on loopback port `7431`); `execution/` holds repository gate scripts; intermediate artifacts live in `.tmp/`.

## Skills and interface

- `src/kernel/skills/<name>/SKILL.md` is the kernel's live writer prompt wherever code calls `loop.skill("<name>")`; changing one is a prompt change under `directives/llm_calls.md`. Do not load the generic Public Equity Investing plugin unless the owner asks.
- On-demand kernel jobs follow [operate](src/kernel/skills/operate/SKILL.md); 13F and congressional scans follow [ownership-disclosure-scan](src/kernel/skills/ownership-disclosure-scan/SKILL.md); investment decisions and process coaching follow [process](src/kernel/skills/process/SKILL.md).
- Reader UI authority: `src/kernel/reader_style.py` (palette and controls) and `src/kernel/reader.py` (pages); render with `python -m kernel serve --db <scratch db> --since <YYYY-MM-DD>`.

## Production and test boundary

- The production database authority is configured outside this repository; the canonical Windows host owns live kernel DB, reader, and tracker state. A checkout-local database is never a live, fallback, replica, or roster authority.
- Mac work uses explicit temporary databases or `.tmp/` snapshot restores (`kernel restore`). Read-only host inspection uses `python -m kernel.host <action>` (replaces hand-written `ssh`); read `directives/agent_host_operations.md` before any host write, restore, listener change, or handoff.

## Financial-data and LLM contract

- Keep exact raw source and management wording; conflicting sources stay visible and corrections are superseding rows. Record definition, segment, unit, or accounting-basis changes as breaks—never smooth over a break.
- Classify KPIs as reported, derived, qualitative, or one-off; store one-off management observations with speaker and source.
- Missing evidence does not block work. State the gap, mark the value unavailable, and continue with what is supported. Never show absent evidence as zero or as a negative finding.
- Coverage target: 6–8 quarters of core documents (release, filing, presentation, transcript; prefer transcripts with complete Q&A) for portfolio companies; evaluation companies on request. Company numbers and thesis thresholds come from `micro_thesis/holdings/<TICKER>.json`, the DB, and stored transcripts (label third-party estimates).
- Follow [financial narrative grounding](directives/llm_calls.md#financial-narrative-grounding) for every financial LLM answer. `directives/directive_manifest.json` classifies directives: Only `canonical` entries own active policy.
- `MODEL` in `src/kernel/llm.py` is owner-changed (`directives/model_eval_loop.md`). Explicit Judge selection and independence remain separate. Check `directives/llm_quota_scheduling.md` before scheduled or burst LLM jobs. Pass keys via env vars or the external env file, never CLI args.

## External source limits

If a limit below, or one you find in a new source, prevents an answer, stop and report it. Never substitute a proxy silently.

- `src/kernel/market.py` (`yfinance`): unofficial third-party observations in `series` only (never `facts`); consensus keeps publisher currency (e.g. DKK for USD ADRs); use `adjusted` for returns and plain close for multiples/DCF (`src/kernel/tests/test_prices.py`).
- `src/kernel/insiders.py` (SEC Forms 4/5): US SEC XML filings only; does not cover Canadian SEDI filings, so no result does not mean no insider trades (`src/kernel/tests/test_feeds.py`).
- `src/kernel/transcripts.py`: `aggregator:roic` is fallback-only when no issuer transcript exists and never ranks as an issuer document (`src/kernel/tests/test_transcripts.py`).
- `src/kernel/etf.py`: static snapshots (fetcher retired): state the snapshot date and never call the holdings current; snapshots summing below 98% are partial and cannot support a full look-through total (`src/kernel/tests/test_feeds.py`).

## Checks

- Iteration: `make check-fast` (format, Ruff, public tree, instruction/rule checks). Typecheck: `make typecheck` (strict Pyright). Targeted `pytest` runs serially with hermetic temp kernel DBs. Keep PRs small enough to review schema and reader changes together.
