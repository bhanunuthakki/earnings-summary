---
name: project-goals
description: How success is measured for earnings-summary overall and per subsystem, naming owning commands/files (without copying thresholds), top unmeasured gaps, and explicit non-goals. Use before scoping work or ranking a backlog.
---

# Project goals (`earnings-summary`)

**North Star:** Help one long-horizon solo investor make better decisions on held and evaluated companies from research they can trust and verify—through earnings briefs/readouts, deep research memos, GAAP-first DCF valuation, evidence-backed Q&A (`ask`), and portfolio risk/decision accountability.

Passing unit tests proves code behavior, not that reports are timely, accurate, above the owner's bar, or used in decisions. Never store score snapshots or copied thresholds here—read the owning command or file.

## Measured Today
`CI` needs no DB; `DB` requires `--db <path>`; `LLM` uses subscription quota.

| Subsystem | Success | Command & owning bar |
|---|---|---|
| Data & provenance | Complete quarters, intact blobs, scale/break fidelity | DB: `kernel coverage` (`src/kernel/loop.py`), `kernel doctor`; CI: `src/kernel/evals/accounting_breaks.json`, `src/kernel/evals/deck_notes.json` |
| Earnings loop & grounding | Timely readouts; 100% citation gate pass | DB: `kernel doctor` (`src/kernel/protect.py`), `kernel coverage`; CI: `src/kernel/tests/test_artifacts.py` (`src/kernel/artifacts.py`) |
| Report quality & cohesion | Passes weighted rubric, zero missed owner checks, cross-artifact cohesion | LLM: `kernel eval grade` (`src/kernel/ownerbar.py`, `src/kernel/evals/owner_bar.json`, `src/kernel/evals/rubrics/`); `src/kernel/cohesion.py`, `src/kernel/judge.py` |
| Ask Q&A | Accurate answers and refusal when evidence is absent | LLM: `kernel ask-eval` (`src/kernel/evals/ask_set.json`) |
| DCF valuation | Zero gate blocks, `cleared` blind grade in browser DCF workspace | CI: `src/kernel/evals/dcf_upside.json`; DB: `kernel dcf check`, `kernel dcf audit`; LLM: `kernel eval dcf` (`directives/dcf_valuation.md`) |
| Reader UI | Loopback/same-origin security, token parity, plain wording | CI: `instruction_tests/test_repo_rules.py`, `src/kernel/tests/test_reader_v4.py`, `src/kernel/tests/test_reader_parity.py` |
| Decision process & risk | Falsifiable ex-ante notes, scored outcomes, fresh series | CI: `src/kernel/tests/test_decisions.py`; DB: `kernel decisions inbox`, `scorecard`; LLM: `kernel eval decisions --grade`, `kernel eval style --grade` |
| Model choice & policy | Independent judging; cheaper model proves parity before owner pins it | LLM: `kernel eval run`, `kernel eval status` (`src/kernel/modeleval.py`, `src/kernel/llm.py`, `directives/model_policy.md`) |
| Host & public safety | Fresh backups/restore drill; zero private data; green CI | DB: `kernel doctor --backups <dir>`; CI: `make check-fast`, `make typecheck`, `make public-ref-check` |

## Top Unmeasured Gaps
Name the gap when work depends on one; prefer reading existing SQLite rows over adding new subsystems:
1. **Same-evidence prompt A/B:** `kernel eval run` compares models on one prompt, not two prompts on identical evidence.
2. **Judge-to-owner calibration:** no labelled owner-vs-judge agreement set for report rubrics (`src/kernel/ownerbar.py`).
3. **Gate refusal cost, fact-override rate & owner usage:** `runs` and `fact_decisions` store gate/override history but no command summarizes rates; nothing records whether a report or page was read.
4. **Ex-post DCF forecast skill:** no report compares earlier DCF assumptions with realized results.

## Explicit Non-Goals
- Multi-user hosting, accounts, `0.0.0.0` binding, or Tailscale Funnel
- Brokerage order routing or `Buy`/`Sell`/`Hold` directives in prose
- Personal dollar balances or share counts in code, public repo, or `/risk` (weights/ratios only)
- Notifications of any kind (surface alerts on pages the owner already opens)
- Live ETF scraping (`src/kernel/etf.py` is static-only), news feeds, or vendor figures stored in `facts`
- SPA JS toolchains in the reader
- Self-modifying kernel (auto-switching `llm.MODEL`, auto-approving tenets, auto-waiving P0/P1, or unapproved metered spend)
