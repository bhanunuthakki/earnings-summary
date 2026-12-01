---
name: earnings-summary-investing
description: Use the earnings-summary project's kernel sources and tools for public-company research, limited ETF portfolio context, earnings previews and readouts, valuation and thesis review, thesis revision from notes or articles, investment decisions, evaluation-list review, full-book portfolio risk, and investment memos. Prefer this workflow for research in earnings-summary and its portfolio or evaluation names. Route next-dollar allocation to the next-dollar-allocation skill. Does not execute trades or authorize publication.
---

# Earnings-summary investing

Help the owner decide what changed, whether it changes the investment case, and
what evidence supports the conclusion. Use this project's kernel (`src/kernel/`,
run as `python -m kernel <verb>`) directly. Do not load the generic Public Equity
Investing plugin as a routine dependency.

## Procedure maintenance

Read current source owners before executing a route. The installed skill points
to its tracked source; procedure edits are read immediately, but its route map
needs semantic review when an interface or owner changes. Run
`python3 scripts/check_investing_skill.py` to find missing source references,
broken links and a stale skill map. See [maintenance](references/routes.md#maintenance) and the monthly
[assessment loop](references/assessment.md).

## Resolve the task and authority

Resolve this file's real path; the installed skill can be a symlink. Its repository
is four parents above the skill directory. Read the repository's current
`AGENTS.md`. Use [routes](references/routes.md) for the smallest task owner.
Select the relevant [analysis path](references/analysis-paths.md) from the request;
valuation review, thesis revision and portfolio risk need no special tag.
Combine paths when the request crosses them. For one on-demand kernel job (refresh a
company now, a research memo, a lens, predictions, tenets, factors, the model eval,
re-pricing DCFs), follow [kernel operate](../operate/SKILL.md). A simple definition
or grammar edit does not require an investing workflow.
For initiating coverage or upgrading an evaluation memo, use the explicit
[new-company flow](references/analysis-paths.md#earnings-and-new-company-evaluation).
Continue through authorized source acquisition and repairable intake failures.
An approved owner thesis is not a prerequisite for SEC research or an analyst memo.
Read `directives/directive_manifest.json` before treating a directive as policy:
canonical files own policy, runbooks supply mechanics, drafts remain proposals.

Carry forward the owner's named scope, current preferences and authorization.
Read the roster (`python -m kernel roster --db <db> list`) for portfolio,
evaluation-list and watchlist membership. Do not infer the roster from thesis files,
a static ticker list or a prior brief. For allocation, use the full account book
through `next-dollar-allocation`.

Read live host state with `python -m kernel.host <action>` (`status`, `tasks`,
`sql`, `ls`, `read`, `procs`); it is read-only and uses the configured host and
database. Before a host write, follow `directives/agent_host_operations.md` and the
machine operations procedure. A kernel command takes an explicit `--db`: the host's
kernel database, or a scratch copy under `.tmp/` for a Mac test. A development
checkout is not a live database, fallback host or place for duplicate background
services, and its `data/portfolio.db` must not exist.

## Establish the evidence

Apply the [financial narrative contract](../../../../directives/llm_calls.md#financial-narrative-grounding)
to every requested brief, evaluation, assessment and financial answer. Use existing
verified facts first. If the requested evidence is unavailable, state the gap and
continue with the supported analysis. Ask first only for metered spend or for
collection beyond the coverage target in `AGENTS.md`. Honor an approved exact
scope. A bounded request needs accurate facts within that window; it does not
require an unrequested full-history ingestion. Open-ended reasoning may use
explicit assumptions, but its factual anchors still require source support.

Start with `micro_thesis/holdings/<TICKER>.json`, the kernel's admitted facts
(`python -m kernel get`), stored passages (`python -m kernel passages`), stored
artifacts (reader `/c/<TICKER>`, `/r/<id>`) and source coverage
(`python -m kernel coverage`). Thesis thresholds and owner assumptions come from
their recorded authority. A draft or stub does not become approved because it is
present. Acquire missing company evidence from issuer filings and investor-relations
sources with `python -m kernel acquire` (`--sec`, `--url` or `--file`) and
`python -m kernel feeds`. Generic search can discover a source; it cannot replace it.

Resolve issuer identity and the exact fiscal year, quarter, period end and release
date for every earnings request. A fiscal Q2 can precede another issuer's Q2 by
months. Preserve an explicitly requested quarter. For an already reported Q3,
label its preview as historical and enforce the historical knowledge cutoff;
changing it to a current readout requires a scope decision. A future quarter
cannot have a post-earnings readout. Mark earnings dates as confirmed, estimated
or unannounced. Check
currency, unit, scope, accounting basis, segment changes and comparative recasts.

Read facts through the kernel resolver (`kernel get`, `src/kernel/facts.py`).
Preserve source wording and raw bytes (reader `/s/<token>`, `/b/<sha256>`).
A URL, captured document or generated report alone does not establish complete
evidence. Name the missing documents, sections and facts in the output.

## Form the investor judgment

The owner's analysis bar applies to every brief, readout, valuation and memo:

- Start with the business story and its operating drivers, then convert it to
  numbers. Link each assumption to the thesis, the owner's recorded beliefs,
  guidance and consensus. Do not start from the model.
- Say what matters, why, and what would change the decision. Do not fill a
  fixed section list; an evidence dump is not analysis.
- State what the price already assumes, and name the low-confidence
  assumptions plainly.
- Lead valuation with forward multiples relevant to the company, estimate
  revisions and peers. Use a DCF only when its inputs are current.
- Judge each thesis rule on single quarters unless the rule states trailing or
  annual.
- Show the key metrics and the scenario arithmetic as tables.
- Use company-specific operations and earnings-call detail, not generic
  finance commentary.

For company reports, earnings preparation/readouts and thesis work, follow the
[research method](references/research-method.md). It supplies the analytical
steps for the agent's own analysis. The kernel's generated briefs, readouts and
memos follow their own kernel skills and gate; the method does not replace them.

For an earnings preview, state the expectation bar, evidence that would confirm
or weaken the thesis, key questions and the likely decision after each outcome.
For a readout, compare reported results with dated prior guidance and available
expectations. Explain what changed in the business and in the investment case.
Do not invent consensus, call a beat without a comparable expectation, or confuse
a guidance change with a change in the underlying business.

Connect the evidence to the approved thesis and valuation assumptions. Identify
the strongest counter-case and the evidence that would prove or kill the thesis.
Use code or existing model calculations for arithmetic and sensitivities. Show
which assumption can reverse the conclusion and the next event to watch. Make
the supported action clear: research further, watch, maintain or reconsider the
investment case. Position sizing uses recorded intent and portfolio context.

Distinguish reported facts, management claims, consensus estimates, calculations
and analyst inference. Missing evidence limits the conclusion; it does not imply
that the thesis passed or that the owner should hold cash. Unsupported modes can
produce bounded source-backed research without inventing a new durable pipeline.

## Deliver through the existing surface

Check the complete narrative against its selected corpus before delivery. Verify
metric meaning, periods, currency/units, scale, reporting scope, basis and
actual/forecast qualifications as well as values and calculations. Retain the
claim/source evidence and verification disposition. A citation, successful
render or model self-check is not a passing factual verification gate.

Use the route's existing artifact kind. Keep a quick answer concise; do not
impose a model, deck, memo or intake form on every question. A kernel artifact
(brief, readout, memo, lens) is saved through the kernel gate
(`python -m kernel save`, or the generating verb) and read at `/r/<id>`. Other
durable research goes to the configured private output authority;
repository-generated deliverables use `output/research/<TICKER>/`; `.tmp/` holds
intermediate files. Retain a source/context manifest or claim-level citations
with the output.

Check the route's actual scope before a bulk run. The loop (`python -m kernel loop`)
writes due readouts and pre-earnings briefs for holdings and the evaluation list;
`--ticker` narrows it to named names. Generation can spend LLM quota and write
artifacts; the kernel refuses LLM work in the protected windows (see
[kernel operate](../operate/SKILL.md)). Use existing reuse rules rather than forcing
unchanged reruns.

Report generated, validated, committed, deployed and live-verified separately.
Check the live runtime revision (`python -m kernel.host status`) and the selected
artifact when verifying the reader; a local commit does not prove the live host
runs that revision. Keep private availability distinct from public disclosure.
Publication requires authorization for the concrete artifact, destination and
disclosure effect. Do not execute trades or change owner constraints from an
analyst recommendation.
