---
name: design-principles
description: Tie-breakers for earnings-summary engineering and product decisions. Use when weighing tradeoffs, adding a command/table/gate rule/page/dependency, or proposing a deletion. Not for obvious bug fixes or company research (`kernel research`).
---

# Design principles (`earnings-summary`)

These settle judgment calls that `instruction_tests/test_repo_rules.py`, Ruff/Pyright, `execution/verify_public_tree.py`, SQLite triggers, `src/kernel/dcf_check.py`, and `directives/model_policy.md` cannot decide alone.

When two principles conflict, the earlier item wins:
1. Privacy, spend, and owner authority
2. Truth of stored data and shown figures
3. A capability the owner uses
4. A useful analytical answer for the owner
5. Less code and lower complexity
6. Speed and cost per run

## 1. Choose the epistemic lane before the table
Company-reported figures go in `facts` (append-only, resolved on read via `src/kernel/facts.py`). Vendor prices, consensus, FX, and DCF runs go in `series`. Forward estimates carry `[e:<kind>@<period>]`.
- **Coverage vs. provenance?** Provenance: store vendor figures in `series` with publisher/date and leave the reported `facts` gap open. Never coerce missing values to `0`.

## 2. Gate every claim; never paralyze analysis
- **Gate refuses a true sentence?** Add it plus a false near-twin to `src/kernel/tests/test_artifacts.py`, fix the rule, and bump `GATE_VERSION` in `src/kernel/artifacts.py`. Never add skip/bypass flags or loosen tolerances.
- **Gate still refuses an unsupported sentence after revisions?** Drop unsupported non-verdict sentences and save with a visible gap note; never drop a thesis-verdict sentence silently (hold/flag instead).
- **Passes gate but below `owner_bar`?** Label sub-bar reports once judge-vs-owner calibration exists rather than silently hiding them.

## 3. Code owns math and verdicts; stop patching prose heuristics
Python computes ratios (`src/kernel/calc.py`), tables (`src/kernel/drivers.py`), thesis verdicts (`src/kernel/thesis.py`), DCF math (`src/kernel/dcf.py`), cohesion checks (`src/kernel/cohesion.py`), and promotion outcomes (`src/kernel/judge.py`, `src/kernel/dcf_judge.py`, `src/kernel/modeleval.py`).
- **Second-fix stop rule:** At the second patch to a text-parsing regex or word list, change the structured representation (e.g., declared token) instead of adding a third patch.
- **Prompt line vs. check?** Shift left into code/tests and delete the prompt line.

## 4. Delete machinery; preserve used capability and cache stability
- **Fewer lines vs. used feature?** Keep the feature. Delete proven-unused duplicates directly on a branch without asking; removing a user-facing capability requires usage evidence and owner consent.
- **Company-specific logic?** Put it in data (`src/kernel/dcf_specs/`, `src/kernel/issuers.json`, `src/kernel/peers.json`), never engine `if ticker ==` branches.
- Protect `loop._semantic_readout_payload` / `readout_key` in `src/kernel/loop.py` from volatile inputs that churn historical readouts.

## 5. Owner sovereignty and branch autonomy
- **New filing vs. active owner override?** Keep the owner's value (`fact_decisions`, DCF `source.overrides`, `dcf_tier_override`, factor loadings) and surface the conflict visibly.
- **Automate vs. ask?** Act directly on a branch to reject/defer non-goal ideas, delete proven-unused duplicates, fix clear bugs, and record source-proven broker fills. Still ask before editing runtime prompts (`src/kernel/skills/`), capability removals, metered spend, gate/bar changes, or host releases.

## 6. Valuations lead with weakest judgment; multiples lead conflicts
`directives/dcf_valuation.md` owns DCF method and limits.
- Cross-checks (peers, consensus, RONIC, cohorts) never feed fair value; never nudge levers to match price or consensus.
- **Stale DCF vs. current results?** Lead with current multiples and estimate revisions, and date the DCF.
- **Fresh cleared DCF vs. current multiples on next-dollar allocation?** Show both, with current multiples leading until ex-post DCF forecast accuracy is measured.

## 7. Answer first, no notifications, assume public readers
- Put the argument in the body and raw evidence behind a cite/drawer; never hide an error only inside a closed drawer.
- Surface alerts on pages the owner already opens; send **no notifications**.
- `execution/verify_public_tree.py` catches patterns, not meaning: use synthetic fixtures only and never leak private holdings or account data in code, tests, commits, or branch names.
