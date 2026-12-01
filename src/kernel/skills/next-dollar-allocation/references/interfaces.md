# Kernel interfaces

Resolve `repo_root` from the current earnings-summary project or the real skill
path (the skill is under `src/kernel/skills/next-dollar-allocation`). Read
`AGENTS.md` and `directives/agent_host_operations.md` there. Production identity and
database paths come from approved runtime configuration, never a remembered hostname
or the checkout's `data/portfolio.db`. Respect another task's runtime write window.

## Kernel verbs (on the host, or an approved scratch copy)

Each verb runs as `python -m kernel <verb> --db <db>` with the explicit kernel
database. The kernel reads only weights, ratios and percentages from the Portfolio
Tracker; it never stores, logs or prints a market value, cost or quantity.

| Need | Kernel owner |
| --- | --- |
| Book weights, concentration, correlation, drawdown, beta, volatility, cash-need band | `kernel portfolio show` (`src/kernel/portfolio.py`); reader `/p`. `kernel portfolio sync` refreshes from the tracker (a write) |
| One argued next-dollar or swap answer from the evidence | `kernel ask --ticker PORTFOLIO "<question>"` ([kernel portfolio](../../portfolio/SKILL.md)); gated, one LLM call |
| Recorded sizing and positioning | `kernel journal list`: open `intent` rows (target weight, conviction, legacy add rungs and covered-call notes) owner `decision` rows and affirmed owner limits (`constraint` rows, shown on `/p`) |
| Owner investing tenets | `kernel tenets list` (soft priors, never facts) |
| Full-book risk: margin of safety, crisis replays, macro shocks, Euler risk share, ETF look-through, tactical regime, hybrid stress | `kernel risk show` (`src/kernel/risk.py`); reader `/risk`. `kernel risk sync` refreshes (a write) |
| A change at a weight: before/after volatility, Sharpe, risk share, stress and drawdown deltas | `kernel risk what-if --ticker <ADD> --weight <PCT>` with `--from cash|etf` or `--trim <T>:<PCT>`; writes nothing |
| Tax friction of a funding source | `kernel risk what-if ... --with-tax` (tax per $1,000 raised from live tracker lots; unverified basis is quarantined, never $0); the funding ladder on `/risk` (`--tax-file` names the tax profile) |
| Ex-post accountability: realized drawdowns versus modeled envelopes, intent follow-through, unlogged rotations | `kernel risk audit [--lookback 365]` |
| Company case, valuation and estimates | Reader `/c/<TICKER>`; `kernel value --ticker <TICKER>`; `kernel dcf show --ticker <TICKER>` |
| Company-reported facts | `micro_thesis/holdings/<TICKER>.json`, `kernel get`, stored transcripts; use the project's source policy |

## Portfolio Tracker (read-only)

Per-account positions, cash, values, lots and all-account coverage come from the
Portfolio Tracker's read-only `/api/v1` (its MCP tools, or the origin in
`$PORTFOLIO_TRACKER_URL`). It is the holdings authority. Preserve `meta.as_of`,
account coverage (included, excluded and lagging accounts) and every warning. Do the
dollar arithmetic in a scratch calculation outside the repository; never write
dollar amounts into the kernel database or a tracked file.

If full account holdings cannot be reached, use a provenance-bearing export through
the live host owner. Do not infer omitted small holdings, expose the tracker
listener, or claim all positions were evaluated.

## No kernel equivalent

- The legacy per-position review and its deterministic position/tax pre-analysis.
  Use `kernel risk what-if --with-tax` for the funding friction and the reader
  company page for the case.
- Lot-level tax views per position. The kernel gives tax per $1,000 raised; read
  lots from the tracker when a per-lot answer is needed.
- Covered-call projection (gross stock capital, signed option liability, net NAV).
  The kernel holds no option positions; say so when a book has them.

## Important call traps

- `kernel ask` and `kernel loop` can invoke the LLM; the kernel refuses LLM work in
  its protected windows. `kernel portfolio sync` and `kernel risk sync` write.
- `kernel risk what-if` without `--with-tax` reads no tracker lots; say that tax was
  not estimated.
- A risk section can be available while another failed. Check each section, its
  coverage, as-of and method before claiming coverage.
- The factor loadings (`kernel feeds factors`) are analytical evidence, not a trade
  list. Build the recommendation from current holdings, taxes, goals and research.
- An ETF's missing corporate thesis or DCF is not a sell signal. A partial cash
  classifier does not make known money-market funds unknowable assets.

For methodology questions, read `docs/research/allocation_method_review_2026-09-08.md`.
For owner decisions, use the owner's journal and other private owner context.
The larger optimizer/frontend proposal is in `docs/architecture/capital_allocation_workflow.md`;
its future enhancements are not prerequisites for using this skill.
