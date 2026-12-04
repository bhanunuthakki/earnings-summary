# earnings-summary — Repo Agent Instructions

This file adds earnings-summary facts and constraints to the global contract.

**What this repo is.** A solo-built, pull-only, localhost equity-research platform. All product
code is the kernel in `src/kernel/`, run as `PYTHONPATH=src python -m kernel <verb>`;
`kernel serve` is the owner's reader on loopback. `execution/` holds only the repository gate
scripts. Intermediate artifacts live in `.tmp/`.

**Purpose.** Help the owner understand what changed in a company, whether it changes the
investment case, and what evidence supports that judgment. Improve acquisition and extraction
completeness, comparability, provenance access, reading flow and recovery. Production
authority, financial lineage and publication permissions stay fixed unless the owner changes
them.

New capability goes into `src/kernel/` or into a skill over kernel tools. Growth needs function,
not machinery. Typed kernel modules own business logic; an agent sequences kernel verbs and does
not redo a transformation in its own reasoning.

## Skills are prompts

`src/kernel/skills/<name>/SKILL.md` is the kernel's live writer prompt wherever the code calls
`loop.skill("<name>")`. An edit to one of those files is a material prompt change: follow
`directives/llm_calls.md` (Change workflow). For company research, earnings briefs, thesis
checks, valuation and portfolio research, start from
[earnings-summary-investing](src/kernel/skills/earnings-summary-investing/SKILL.md); do not load
the generic Public Equity Investing plugin unless the owner asks for it.

## Production and test boundary

The production database authority is configured outside this repository; the canonical Windows
host owns the production kernel database, reader and tracker state. A checkout-local database
is never a live, fallback, replica, or roster authority. Mac work uses an explicit temporary
database or an approved snapshot restore (`kernel restore` to a new path under `.tmp/`), never
silently inferred production state. Read-only host inspection is `python -m kernel.host <action>`;
it needs no approval and replaces hand-written `ssh`. Before a host write, restoration, listener
repair or resource handoff, read `directives/agent_host_operations.md`.

## Financial-data contract

Company-reported financial data is the core of the product. Keep it accurate and traceable. Do
not build ceremony around it.

- Keep the exact raw source and management wording. Conflicting sources stay visible; a
  correction is a superseding row.
- A change of definition, segment, unit, or accounting basis is recorded as a break. Common
  cases (rename, segment merge, divestiture) get a recorded mapping so period comparisons
  continue. Do not smooth over a real break to keep a chart continuous.
- A KPI is reported, derived, qualitative, or one-off. Store one-off management observations
  with speaker and source. Do not force every metric through one hard-quantitative rule.
- Missing evidence does not block work. State the gap, mark the value unavailable, and continue
  with what is supported. Never show absent evidence as zero or as a negative finding.
- Coverage target: the last 6 to 8 quarters of core documents (release, filing, presentation,
  transcript) for portfolio companies; evaluation companies on request. Prefer a transcript with
  complete Q&A over a higher source tier without it.
- Every consumer reads facts through the same provenance-aware fact resolver. Outputs separate
  reported fact, management claim, consensus estimate, calculation, and analyst inference.
- Company-reported numbers and thesis thresholds come from `micro_thesis/holdings/<TICKER>.json`,
  the database, and stored transcripts, not from generic web search. Third-party estimates are
  permitted for drivers the company does not disclose; label them.
- Match precision to quarterly reporting. Add an admission rule, receipt, seal, or quarantine
  only for a failure that occurred. Where a directive demands more ceremony than this section,
  this section governs; simplify the directive when you change it.

An LLM financial answer of any kind follows the
[financial narrative contract](directives/llm_calls.md#financial-narrative-grounding): select
verified facts first, keep their financial context, and check the complete output against them
before release.

## Authority

- `directives/directive_manifest.json` classifies every directive. Only `canonical` entries own active policy; a `runbook` supplies task mechanics within its named owners; `draft` and `history` entries do not govern current behavior. `DEFINITIONS.md` holds domain terms and owner-facing verbs.
- One process owns each mutable database write set, cursor, checkpoint, or output artifact.
  Resume an exact checkpoint when safe. Schema, auth, and validation failures fail closed.
- The global fleet policy and usage index own ordinary membership-provider order and its
  environment variables. `MODEL` in `src/kernel/llm.py` is the model pin; the owner changes it
  (`directives/model_eval_loop.md`). Explicit Judge selection and independence remain separate
  at the authorities registered in the fleet usage index. Session delegation and review follow
  the global contract.
- The membership pool is shared with interactive sessions. Before scheduling an LLM job or
  launching a material agent burst, read `directives/llm_quota_scheduling.md`.
- Pass keys through environment variables or the app's external env file, never CLI arguments.

## Interface

- Profile: dense-desktop
- Skill: [counterread-design](src/kernel/skills/counterread-design/SKILL.md)
- Contract: directives/design_language.md
- Executable authority: src/kernel/reader_style.py (palette and controls), src/kernel/reader.py (pages)
- Render: `python -m kernel serve --db <scratch db> --since <YYYY-MM-DD>` (loopback port 7431), then exercise the affected primary task at desktop and narrow widths

Load the design skill for any task that changes rendered HTML, CSS, panels, or report layouts.
Verify material frontend changes in a browser and name any unverified state.

## Checks

`make check-fast` (format, Ruff, public tree, instruction and rule checks) during iteration;
`make typecheck` for strict Pyright; targeted `pytest` runs serially and each test builds its
own temporary kernel database. The mechanical rules live in those gates, not here: when a check
fails, its message names the replacement. Keep a PR small enough to review schema and reader
changes together.
