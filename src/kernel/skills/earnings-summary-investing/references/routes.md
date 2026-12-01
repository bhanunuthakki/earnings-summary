# Project research routes

Paths below are relative to the earnings-summary repository. Resolve the installed
skill's real path first. Read the closest canonical owner and the route's current
arguments (`python -m kernel <verb> --help`) before execution. Every kernel verb
takes an explicit `--db`; write `<db>` for the host's kernel database or a scratch
copy under `.tmp/`. A database path is not production authority.

## Source and policy owners

| Concern | Current authority |
| --- | --- |
| Policy classification | `directives/directive_manifest.json` |
| Artifact location and lifecycle | `directives/folder_structure.md` |
| Live host and database reads | `python -m kernel.host <action>` |
| Live host writes | `directives/agent_host_operations.md`; global machine operations |
| Kernel schema and the only SQL writer | `src/kernel/schema.sql`; `src/kernel/store.py` |
| Document/fact lineage | `directives/data_provenance.md`; `DEFINITIONS.md`; `src/kernel/facts.py` |
| Thesis schema and approved thresholds | `directives/holdings_json_schema.md`; `micro_thesis/holdings/<TICKER>.json`; rule mapping `src/kernel/thesis_rules.json` |
| On-demand kernel jobs | [kernel operate](../../operate/SKILL.md) |
| Readout, brief and memo prompts | [readout](../../readout/SKILL.md); [prebrief](../../prebrief/SKILL.md); [research](../../research/SKILL.md) |
| ETF evidence | `directives/etf_data.md` |
| LLM execution and quota | `directives/llm_calls.md`; `directives/llm_quota_scheduling.md`; `src/kernel/llm.py` |
| Implementation traps | `directives/agent_implementation_traps.md` (runbook) |

## Routing matrix

“Read” means no deliberate durable write. Generation, refresh, acquisition and
disposition routes can write state or invoke model calls. A mutation route is not
authority to run it on production. "No kernel equivalent" names a legacy route
that K9 removes without a replacement; deliver the bounded analysis without it.

| Task | Read or inspect first | Authorized generation or mutation route |
| --- | --- | --- |
| Portfolio/evaluation roster | `python -m kernel roster --db <db> list` | Owner lists: `kernel roster add` / `remove` (evaluation, watchlist); the portfolio comes only from the Portfolio Tracker (`kernel roster sync`) |
| Company research / initiating coverage / memo | [New-company flow](analysis-paths.md#earnings-and-new-company-evaluation); reader `/c/<TICKER>`; `kernel coverage` | `python -m kernel research --db <db> --ticker <TICKER>` (acquires the latest SEC reports, then one gated memo) |
| Pre-earnings preview | Roster membership, event date, exact fiscal identity and the current brief (reader `/c/<TICKER>`) | `python -m kernel prebrief --db <db> --ticker <TICKER> [--as-of <date>]` writes a brief only when one is due; no historical-cutoff selector |
| Post-earnings readout | Stored sources for the quarter (`kernel coverage`, `kernel passages`) | `python -m kernel loop --db <db> --since <season start> --ticker <TICKER> --no-tracker` writes each due readout (holdings and evaluation names) |
| Thesis monitoring / threshold check | Holdings JSON; `kernel thesis audit` (no writes: can each guard fire) | `python -m kernel thesis --db <db> --ticker <TICKER> [--period <end>]` judges every rule in code and stores the verdicts |
| Counter-case / prove-or-kill research | Approved thesis, annual filings, risk factors and transcripts | `python -m kernel lens bear_case --db <db> --ticker <TICKER>`; `kernel lens red_team` (owner answers with `kernel respond`) |
| Thesis revision from notes / analysis / article | Approved thesis file and rule mapping; supplied claims; [revision path](analysis-paths.md#thesis-revision-from-notes-or-an-article) | Prepare a cited before/after proposal; record it with `kernel journal add --kind thesis_change --author agent`. No kernel equivalent of the governed proposal-approval writer: the owner edits the thesis file |
| Valuation / comps / scenarios / model update | `python -m kernel value --db <db> --ticker <TICKER>`; `kernel dcf show`; `kernel chain <TICKER>` (value-chain peers) | `kernel market` (prices, consensus, FX); `kernel dcf new` / `edit` / `refresh` / `rebuild` / `assume`; sheets `kernel dcf export` / `import` / `push` / `pull`; preserve owner assumptions and the engine's business-model route |
| Investment decision | Owner decisions and waiting drafts: `kernel journal --db <db> list`, `kernel drafts list` | `kernel drafts confirm` / `correct` / `dismiss` / `falsifier` (owner actions). No kernel equivalent of the legacy investment decision card |
| ETF portfolio context | [ETF context](analysis-paths.md#etf-portfolio-context); `directives/etf_data.md`; reader `/risk` | `python -m kernel feeds etf --db <db> --ticker <FUND>`; brief diversification commentary only |
| Portfolio risk / concentration / overlap | `python -m kernel portfolio --db <db> show`; `kernel risk show`; reader `/p` and `/risk` | `kernel portfolio sync` and `kernel risk sync` for an authorized refresh; `kernel risk what-if` writes nothing |
| Next-dollar allocation / taxes / sizing | `src/kernel/skills/next-dollar-allocation/SKILL.md`; its `references/interfaces.md` | Follow that skill; no trade execution |
| Ownership / 13F / Congress disclosure scan | [ownership-disclosure-scan](../../ownership-disclosure-scan/SKILL.md); [methodology](../../ownership-disclosure-scan/references/methodology.md) | Follow that skill on demand; official-source read-only scan with coverage receipts; no scheduling, DB writes or trade inference |
| Research conversation / meeting preparation | Stored artifacts and sources; reader `/a` (Ask history) | `python -m kernel ask --db <db> --ticker <TICKER> "<question>"` (gated; can invoke the LLM and keeps the conversation) |
| Acquisition gaps / issuer releases, slides, filings | `python -m kernel coverage --db <db> --since <date>` | `kernel acquire --sec`, `--url <url>` or `--file <path>`; `kernel feeds ir-docs`, `releases`, `sections`, `bytes` |
| SEC financial facts | `kernel get --ticker <TICKER> --metric <key>`; `kernel coverage` | `kernel acquire --db <db> --ticker <TICKER> --period <end> --sec` (companyfacts); the loop fetches filings and reports. No kernel equivalent of the legacy native filing-XBRL processor, sealed source-fact plane or research snapshots |
| Transcript gaps | `kernel coverage`; `kernel passages --ticker <TICKER>` | `python -m kernel feeds transcripts --db <db> --ticker <TICKER>`; do not collect audio/webcasts |
| KPI and segment population | `kernel get`; reader `/c/<TICKER>` | `kernel call-kpis` (KPIs stated only on the call); `kernel calc` (a registered formula); `kernel facts override` (owner pick/reject). No kernel equivalent of the legacy reviewed issuer-fact manifest |
| Management commitments | `python -m kernel commitments --db <db> list --ticker <TICKER>` | `kernel commitments extract --ticker <TICKER> --period <end>` |

Generated overview: see [skill map](skill-map.md) for the tracked skill dependency graph and edge approvals.

## Route limits and traps

- The loop and `prebrief` write only what is due. Do not claim a requested quarter
  exists for every ticker without checking the output (`readouts` in the loop's JSON).
  The stored fiscal period comes from the source documents; fiscal labels in
  filenames do not establish identity. Never relabel a body to fit a requested period.
- The kernel refuses LLM work in its protected windows (exit 4). Do not retry inside
  a window; see [kernel operate](../../operate/SKILL.md).
- A generated artifact passes the kernel citation gate or is refused with its
  failures; a refusal is not a partial pass. Matching inputs give a `reused` artifact.
- Kernel facts are never updated in place. A correction is a superseding row; an owner
  pick or reject goes through `kernel facts override` with a reason.
- `kernel dcf reprice-all` previews by default; `--save` only after the owner saw the
  preview. A DCF value is the owner's model, not a fact. An ETF has no corporate DCF.
- Do not replace fact lineage with ad hoc SQL or normalized figures in a memo. Keep the
  exact raw documents (stored by sha256) and conflicting observations visible.
- The roster's portfolio is the tracker's. Reconcile the full book through the
  allocation skill before making portfolio-wide concentration or overlap claims.
- `kernel thesis` stores verdicts; `kernel thesis audit` writes nothing.

## Investor coverage without a generic plugin dependency

Use the same evidence for earnings analysis, thesis tracking, financial
normalization, catalyst research, model tie-outs, scenarios and memos. Extend the
analysis only when it changes the decision. For long/short or event-driven work,
state the expectation, alternative case, catalyst, valuation sensitivity and
prove/kill evidence. Do not require a deck or a fixed memo template. For broad
idea generation or economic impact work, state the bounded universe and evidence
coverage. Do not imply a market-wide screen or validated portfolio optimizer.

## Verification

Check named tickers against the current roster and map each to its fiscal cycle.
For source work, keep document hashes, locators and coverage rows. Verify that
report consumers use admitted facts and show the same evidence.
`python -m kernel doctor --db <db> --since <date>` checks integrity, stored bytes,
CLI sign-in and overdue readouts.

For generated outputs, check the selected artifact (`/r/<id>`) and its cites. Verify
supported fiscal identity, omission labels and the actual output path. For live
verification, follow host operations, compare the live runtime revision with the
prepared revision, and inspect the artifact the reader shows. Report commit,
deployment, availability and public disclosure as separate states. Do not start a
local replacement server to verify the canonical host.

## Maintenance

The monthly job checks a freshly fetched, pinned remote default-branch revision
in an isolated checkout and compares the installed skill with that revision.
An unchanged retained worktree is not evidence that app procedures are current.
Missing released workflow files or installed differences produce an explicit
hold. Prepared corrections require integration before release currency can be
claimed. Preserve the worktree that owns an installed skill.

`scripts/check_investing_skill.py` checks that every source a skill file names
exists, that links resolve and that the skill map is current. It does not open a
database or invoke a model. Exit 0 means clean; exit 2 means a broken reference.
When an owner is renamed or removed, correct the affected route.

Behavioral assessment follows [assessment](assessment.md). It checks task selection,
analysis plans, source coverage and write boundaries.
