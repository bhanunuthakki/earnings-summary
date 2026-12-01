# earnings-summary — Repo Agent Instructions

This file adds earnings-summary facts and constraints to the global contract.

**What this repo is.** A solo-built, pull-only, localhost equity-research platform. All product code is the kernel in `src/kernel/`, run as `python -m kernel <verb>`; `kernel serve` is the owner's reader on loopback. `execution/` holds only the repository gate scripts. Production state belongs to the configured canonical Windows database authority; its path must be resolved from approved runtime configuration, never guessed from a checkout. Mac tests use explicit temporary or provenance-bearing restored-snapshot databases. Intermediate artifacts live in `.tmp/`.

## Purpose and improvement latitude

Help the owner understand what changed in a company, whether it changes the investment case, and
what evidence supports that judgment. Improve acquisition/extraction completeness, novel-metric
discovery, comparability, provenance access, reading flow, and recovery. Explore analytical hypotheses
and better UI families within authorized work while distinguishing reported facts, assumptions and
analyst inference. Production authority, financial lineage and publication permissions remain fixed
unless the owner explicitly changes them.

## Kernel

The application is a small kernel in `src/kernel/`: one append-only fact table, 17 tables in
all (`schema.sql`), and typed tools that skills call. The legacy system was deleted at K9 (2026-12-01,
owner-approved); the tag `legacy-final` keeps it. K10 is the live-season proof. The kernel is
33,685 non-test Python lines after K9 (`git ls-files 'src/kernel/*.py' | grep -v /tests/ |
xargs wc -l`). The owner accepted that size; a trim pass follows K9. Growth needs function,
not machinery. Not yet ported, and shown as `cannot_judge` with a `not_ported` reason rather
than dropped: prose-only soft rules (owner-consented) and the former `ratio_breach` soft
predicate, which no holding uses.

- New capability goes into `src/kernel/` or into a skill over kernel tools.
- Only `src/kernel/store.py` runs SQL against the kernel database (`host_remote.py` runs
  read-only SQL on the host for `kernel.host sql`). Kernel facts are never updated in place
  or deleted. A correction is a superseding row.

## Investing task routing

Use [earnings-summary-investing](src/kernel/skills/earnings-summary-investing/SKILL.md)
as the primary workflow for this project's company research, earnings briefs,
thesis checks, valuation, evaluation-list review, and portfolio research. It routes
to kernel verbs (`python -m kernel <verb>`) and the specialist skills beside it. Do not load the
generic Public Equity Investing plugin for these tasks unless the user explicitly
requests it. The project workflow does not change source, production, or publication
authority.

- **Skill location:** `src/kernel/skills/` is the sole skill surface: the investing skills
  (`earnings-summary-investing` with its `references/`, `next-dollar-allocation`,
  `ownership-disclosure-scan` and `counterread-design`) beside the kernel's own skills
  (`operate`, `readout`, `prebrief`, `research`, `ask`, `portfolio`, `bear-case`, `red-team`,
  `exec-pay` and the others there). `scripts/check_investing_skill.py`
  checks the investing skill's references and its routing graph (the skills with routing
  metadata under `agents/`).

## Production and test boundary

The production database authority is configured outside this repository; the canonical Windows host
owns the production kernel database, reader and tracker state. The implicit checkout-default `data/portfolio.db` is
what “checkout-local database” means here: a checkout-local database is never a live, fallback, replica, or roster authority
and must not exist. Explicit disposable migrated tests and approved provenance-bearing `.tmp/` snapshot
restores (`kernel restore` to a new path) are separate authorized artifacts, never silently inferred production state. For read-only host
inspection (revisions, services, health, scheduled tasks, read-only SQL, logs, processes) run
`python -m kernel.host <action>`; it needs no approval and replaces hand-written `ssh`. Before a
host write, restoration, listener repair or resource handoff, read
`directives/agent_host_operations.md` for exact private-origin, loopback-only, resource-ownership
and recovery requirements.

## Financial-data contract

Company-reported financial data is the core of the product. Keep it accurate and traceable. Do not build ceremony around it.

- A stored fact carries issuer, metric, fiscal period, unit, currency, accounting basis, value, and a source document with a locator. Keep the exact raw source and management wording.
- A correction or restatement supersedes the earlier row; it never erases it. Conflicting sources stay visible.
- A change of definition, segment, unit, or accounting basis is recorded as a break. Common cases (rename, segment merge, divestiture) get a recorded mapping so period comparisons continue. Do not smooth over a real break to keep a chart continuous.
- The model classifies each KPI as reported, derived, qualitative, or one-off. Store one-off management observations with speaker and source. Do not force every metric through one hard-quantitative admission rule.
- Missing evidence does not block work. State the gap, mark the value unavailable, and continue with what is supported. Never show absent evidence as zero or as a negative finding.
- Coverage target: the last 6 to 8 quarters of core documents (release, filing, presentation, transcript) for portfolio companies; evaluation companies on request. Prefer a transcript with complete Q&A over a higher source tier without it.
- Every consumer reads facts through the same provenance-aware fact resolver. Outputs separate reported fact, management claim, consensus estimate, calculation, and analyst inference.
- Company-reported numbers and thesis thresholds come from `micro_thesis/holdings/<TICKER>.json`, the database, and stored transcripts, not from generic web search. Third-party estimates are permitted for drivers the company does not disclose; label them.
- Match precision to quarterly reporting; do not require exact timestamps to place a fact in a quarter. Add an admission rule, receipt, seal, or quarantine only for a failure that occurred. Where a directive demands more ceremony than this section, this section governs; simplify the directive when you change it.

## Authority map

- `directives/directive_manifest.json` classifies every directive. Only `canonical` entries own active policy; a `runbook` supplies task mechanics within its named owners; `draft` and `history` entries do not govern current behavior.
- `directives/folder_structure.md` owns repository topology and artifact lifecycle. The financial-data contract above and `src/kernel/schema.sql` own fact and document lineage. `src/kernel/loop.py` owns the earnings loop's stages, resumption and retries. Use `DEFINITIONS.md` for domain terms and owner-facing verbs.
- Business logic and schemas live in typed kernel modules; skills select and sequence kernel verbs. Orchestration does not reproduce transformations in agent reasoning.
- One process owns each mutable database write set, cursor, checkpoint, or output artifact. Resume an exact checkpoint when safe; do not restart merely because a later stage failed. Schema, auth, and validation failures fail closed rather than entering an unchanged retry loop.
- The durable product is `src/kernel/`: its schema, typed tools, skills, evals and data files. Provider SDKs, hosted services, and model IDs remain replaceable adapters.

## Interface

- Profile: dense-desktop
- Skill: [counterread-design](src/kernel/skills/counterread-design/SKILL.md)
- Contract: directives/design_language.md
- Executable authority: src/kernel/reader_style.py (palette and controls), src/kernel/reader.py (pages)
- Render: `python -m kernel serve --db <scratch db> --since <YYYY-MM-DD>` (loopback port 7431), then exercise the affected primary task at desktop and narrow widths

Load `src/kernel/skills/counterread-design/SKILL.md` for any task that changes rendered HTML, CSS, panels, or report layouts. Verify material frontend changes in a browser and name any unverified state.

## Tests and merge gates

- Keep PRs small enough to review schema and reader changes together.
- Use `make check-fast` (format check, Ruff lint, public-tree check and instruction checks) during iteration. The pre-push hook checks changed tests and leaves the full matrix to CI; `FULL_PUSH=1 git push` runs the complete suite locally.
- **Bounded Test Execution:** Direct and targeted `pytest` runs are serial so they do not fan out across every local CPU. `make test` caps distribution at `PYTEST_WORKERS=2` with `--dist=loadfile` (override only after measuring the machine); CI also passes its worker count explicitly. Keep tests hermetic: each test builds its own temporary kernel database.
- **Lint and types:** `make check-fast` runs Ruff; strict Pyright is `make typecheck` (also in `make check`), and CI runs it on changed Python. Changed code must be clean.

## Security

- Repo credential files: `.env`, `credentials.json`, `token.json` (global no-log/no-commit rules apply). Pass keys to scripts via environment variables or the app's external env file, never CLI args. Kernel errors carry a reason code, never a key or a provider's response text (`src/kernel/llm.py`).

## Application LLM authority

Financial narrative grounding is a core product invariant. It applies to every
LLM financial answer, including free-form chat, reports, briefs, evaluations,
portfolio assessments, cached lenses and scheduled summaries. Follow the
[financial narrative contract](directives/llm_calls.md#financial-narrative-grounding):
select existing verified facts first, retain their financial context, and check
the complete output against the selected corpus before release. Prompt adherence,
a citation, a schema-valid response or a warning footnote is not verification.

When verified evidence for a claim is missing, state the gap in the output and
continue with the supported analysis. Ask the owner first only for metered spend
or for collection beyond the coverage target above. A shorter ad hoc window
reduces coverage, not the accuracy of included facts. Open-ended reasoning may
use explicit assumptions; factual anchors still require support. Never present
absent evidence as a zero or a negative finding.

The global fleet policy and usage index own ordinary membership-provider order and its environment variables. The kernel uses one membership transport and no automatic provider fallback (`src/kernel/llm.py`, `directives/llm_calls.md`). `MODEL` in `src/kernel/llm.py` is the model pin; `directives/model_eval_loop.md` owns quality evidence, economic eligibility and qualification, and the owner changes the pin. These local owners do not override fleet provider priority. Explicit Judge selection and independence remain separate at the authorities registered in the fleet usage index. Session delegation and review follow the global contract.

## LLM scheduling and quota — repo scope note

The app's membership-backed pools share quota with interactive sessions. Before scheduling an LLM job or launching a material agent burst, read the complete current window registry and degradation contract in `directives/llm_quota_scheduling.md`; do not mirror schedules here. New scheduled LLM work must register a collision-free window there in the same change.

## Code-change specifics

A single `cast(...)` immediately after an `isinstance`/schema check at a JSON or external-data boundary is accepted; never use `# type: ignore`.
