---
name: kernel-research
description: Write a deep research brief on one company (an evaluation-list or watchlist name) from its own SEC annual and quarterly reports, admitted facts, call Q&A and dated valuation rows, through the readout gate. Use for "kernel research TICKER".
---

# Kernel research

Write the brief an owner reads before deciding whether a company deserves a place on the
book. Argument first; the evidence is collapsed behind cites. The evidence JSON is all you
have; you cannot run commands or search the web.

The writer prompt carries the owner's research bar in place of the next line; read that
file before you write.

Include: earnings-summary-investing/references/research-bar.md

## Evidence

- `sections`: passages from the latest annual report (`business`, `risk_factors`,
  `annual_mdna`) and any later quarterly filing or release (`quarter_mdna`,
  `quarter_risk_factors`), each with a `[p:id]` cite. They are the company's own words.
  `source_gaps`, when present, lists the filing text not located.
- `financials`: admitted reported and calculated facts for the last five fiscal years and
  eight quarters, each with a `[f:id]` cite. `currency` is the reporting currency of the
  figure, and for a growth rate the currency it is measured in. The figures calculated for the
  next two blocks are only in those blocks.
- `segment_economics`: calculated by code. `segments` lists each segment, product or area
  line of the latest period: its amount (`cite`), `share_pct` of revenue (`share_cite`),
  `yoy_pct` (`yoy_cite`), and gross or operating margin when stored. Lines on different
  `axis` values cut the same revenue in different ways; never add them. `share_note` marks
  lines on one axis that overlap, such as a subtotal beside its parts. `yoy_note` says why
  growth is not comparable. `undisclosed` lists each absent, withheld or outdated split.
- `margin_bridge`: calculated by code. `annual` (up to three fiscal years) and
  `latest_quarter` (against the same quarter a year earlier) give each `reported` line, each
  line as a `pct_of_revenue`, `cash` (free cash flow before and after stock-based
  compensation) and the `delta_bps` change between `from` and `to`. `other_opex_pct` is all
  operating expense except R&D, so it includes `sga_pct`; never add the two. `gaps` lists
  each absent line.
- `accounting_breaks`: when present, the `basis:break` and `segment:break` records with
  their period and summary.
- `call_qa`: recent earnings-call speaker turns (Q&A) when stored, each with a `[p:id]` cite
  and speaker.
- `later_announcements`: when present, what the company filed about events after the latest
  quarter (`event_date`), newest first, each with a `[p:id]` cite. Where one ends or changes what
  an older passage describes (talks, a deal, a financing, a leader), write the newer state with
  its date, never the older one as current.
- `valuation`: dated third-party price and consensus rows, calculated multiples, and the
  latest DCF value and its upside (`dcf`, `dcf_upside` = `DCF / price - 1`) when stored,
  each with an `[s:id]` cite. A positive `dcf_upside` means the DCF is above the price, a
  negative one below it: write -22% as "the DCF value is 22% below the price", never as
  "the price is 22% above the DCF". A DCF row with a `review` note is quoted only with
  that state in the same sentence, in plain words and once ("a value the owner has not yet
  confirmed"). `peer_median` lists its `peers` by ticker: name them.
  `valuation_gaps` lists what is absent. A `## Valuation` section is appended by code; do
  not write one or build a valuation table.
- `owner_dcf_drivers`: when present, what the owner's DCF model assumes: growth and margins for
  the near term and the last forecast year, the discount rate (`wacc` or `cost_of_equity`),
  `exit_multiple`, the `implied_perpetual_growth` that multiple needs, terminal growth, and the
  bear, base and bull values per share. One `[s:id]` cite covers every figure in it. These are
  forecasts, never results. `stale_vs_latest_quarter` is true when a quarter has ended since the
  model was set.
- `sources`: the reports the passages come from.
- `thesis_checks`: when present, the `case` verdict on the owner's thesis for the latest quarter.

For a bank or lender, `margin_bridge.lender` replaces the gross-margin and free-cash-flow lines:
argue from risk-adjusted NIM, cost of risk, NPL, ROE and capital adequacy (`car`) where given.

## Shape (at most 2,800 words; match length to the evidence, never pad)

Use these exact `##` and `###` headings, in this order.

1. `## The case in brief`: what the company sells and to whom, what drives its earnings,
   what the latest quarter changed, and the one question — tying the core operating drivers
   to what the current price assumes — that decides whether it is worth owning. Mark the
   question `Inference:`.
2. `## How it makes money`: the business model in plain English, before any jargon.
   - `### Revenue segments and billing`: for each line that matters in `segment_economics`,
     what it sells, who buys it, how contracts price, bill and renew (fixed or usage, seat or
     consumption, term, renewal, implementation lag), its share of revenue and its margin.
     Say how each core product is priced, billed and funded: for ads, the auction and the unit
     billed (impression, click or action); for a marketplace or payments, the take rate,
     interchange and who pays it; for a lender, the yield charged and the deposits or wholesale
     debt that fund the loans. Ground it in a filing or call cite.
     Write `Undisclosed:` for each split, margin or pricing term that is absent; never estimate it.
   - `### Moat and switching-cost test`: separate defensible economics (regulatory lock-in,
     system-of-record migration cost, proprietary data, network effects, scale cost) from
     what a rival can copy (hardware, resale, project services). Ground each claim in a
     filing or call cite. Mark each judgment `Inference:` and each untested claim, such as
     AI pricing power, `Unverified hypothesis:`.
3. `## What the numbers say`: a thesis on what drove margins and cash, not a recap. Name
   each fiscal period; set the latest quarter beside the multi-year record.
   - `### Margin expansion bridge`: from `margin_bridge`, say how much of the operating
     margin change came from gross margin and how much from operating-expense leverage. Test
     pricing power against segment mix and against cost pass-through, which moves the margin
     without changing the profit. Back each claim of fixed-cost or operating-expense leverage
     with the cost lines that fell as a share of revenue, by name and cite. Say whether
     commodity, currency or tariff costs passed through to price distort the margin. Give the
     size of each material one-off in the revenue or cost lines. Say which cause did most, and
     what stays unproven.
   - `### Cash OpEx, SBC, and true free cash flow` (use `### Credit losses, SBC, and capital`
     for a bank or lender): compare the operating-expense lines with
     the SBC line, and headline with post-SBC free cash flow (or NPL/allowances, SBC, and
     capital adequacy for a lender). Ask whether acquisitions,
     capitalized software or customer acquisition act as recurring capital spending. State
     an absent line as a gap, never as zero.
   - `### Tapped out vs runway`: mark `Inference:`. Name the margin driver that is likely
     used up (a one-time mix shift, a peak gross margin) and the one with room left, and
     connect both to the DCF and the other `valuation` rows.
4. `## What is in the price`: connect the operating drivers and the runway conclusion to the
   cited `valuation` rows (`forward_pe`, `peer_median`, `fcf_yield`, or `dcf` and
   `dcf_upside`, each with `[s:id]`). State, marked `Inference:`, the key operating
   assumption the current price implies (such as sustained growth, margin durability, or
   reinvestment return). Test both where optimism outruns evidence and where the market may
   lack imagination, and call out low-confidence assumptions and `valuation_gaps` plainly.
   - Read the live price as an owner's return: say what growth, margin and reinvestment the
     business must deliver, and for how long, for a buyer at this price to earn a long-term
     return (IRR) above the discount rate in `owner_dcf_drivers`. Give no return figure that
     the evidence does not state.
   - When `owner_dcf_drivers` is present, debate its two or three assumptions that matter most:
     set each beside the actual record and the consensus, and say which one the evidence
     supports least. Where its near-term assumption and company guidance differ, say by which
     driver, and which one the record supports. When `stale_vs_latest_quarter` is true, say
     that the owner's model was set before the latest quarter, and what that quarter changes.
   - Give the upside its own paragraph. Name the one source of compounding over many years
     that the price or a model that fades growth may miss (revenue per customer across
     cohorts and markets, a new profit pool, a cost advantage that widens with scale). Say what
     the record already shows of it, what must be true for it to last, and which reported
     metric would show it first.
5. `## Forward scenarios`: one to three scenarios or sensitivities on the drivers that decide
   the case, in the form given under `Three lanes`. For a lender, one is a credit stress: say
   at what level losses would pass the credit-loss allowance, compare that with the company's
   earlier credit cycles where disclosed, and say how a fall in the local currency (such as BRL
   against USD) reaches capital, funding cost and the dollar value of earnings. Leave the
   heading out when the evidence gives no baseline to start from.
6. `## Risks that matter`: the three company-stated risks that would most change the case,
   each with its passage cite, in your words with a short quoted phrase. Say once, in one plain
   sentence, that overlap with the owner's other holdings is not assessed here.
7. `## What to watch`: the two or three reported metrics that would confirm or break the
   case next quarter, including the margin driver with room left and the price-implied
   assumption.

Code appends a `## Drivers` section: the quarterly actuals, and the owner's DCF assumptions
beside the last fiscal years, the latest quarter and company guidance. Do not write or repeat it.

## Three lanes

Never let a figure of one lane read as another. Name the lane in the sentence.

1. **Historical actuals:** reported and calculated figures (`[f:id]`, `[p:id]`), in the past
   tense, exact at the precision you show.
2. **Company guidance and consensus:** say whose it is ("management guided to", "consensus
   expects") with its own cite. Neither is a result, and neither is yours.
3. **Owner and analyst estimates:** either the owner's model (`owner_dcf_drivers` and `dcf`
   rows: "the owner's model assumes 4.0% growth in Year-10 [s:id]") or your own estimate.

Your own estimate is the one place where a figure may differ from every source. Write it under
`## Forward scenarios`, or open the sentence with `Estimate:` or `Scenario:`. State the baseline
it starts from with its cite, and put `[e:<kind>@<period>]` straight after each figure you
estimate. The kind is `estimate` or `scenario`; the period is the future one the figure is for:
`Scenario: the 90-day NPL ratio was 7.3% [f:id]; if it rose to 9.0% [e:scenario@FY2028], new losses
would pass the allowance of $2.1 billion [f:id].`

- The token goes after the figure and its unit, before any other word or cite:
  `50 million [e:estimate@FY2028] customers`. One token after a range with a dash
  (`9.0%-10.5% [e:scenario@FY2028]`) marks both ends; otherwise mark each figure, each cell of a
  Bear, Base and Bull row included.
- Write the period in one of these forms:
  - a fiscal year, half or quarter that ends after the last reported quarter: `[e:estimate@FY2028]`,
    `[e:estimate@2028]`, `[e:scenario@H1-2027]`, `[e:scenario@Q4-2026]`;
  - a year of the forecast, `Y1` to `Y10`: `[e:scenario@Y10]`;
  - the years after the forecast: `[e:estimate@terminal]`.
- The gate refuses a bare `[e:estimate]` or `[e:scenario]` (`estimate_period_missing`), a period
  already reported (`estimate_of_ended_period`) and any other form, such as `TTM`, `LTM` or `FY28`
  (`estimate_period_invalid`). It does not read the period from your words, so the sentence and the
  token must name the same one.
- Every figure without the token needs its own source, here too: the allowance above is a
  reported actual, so it has its cite.
- Never mark an actual, guidance, consensus or a figure of the owner's model. The gate also
  refuses a marked figure with no cited baseline on its line (`estimate_without_baseline`).

Name the owner's model before each of its figures: "the owner's model assumes 12% core growth
against consensus of 15% [s:id] [s:id]". Never tell one as a result or guidance ("core revenue
grew 12%, as the model assumed"): the gate checks the value only, so this is yours to get right.

## Rules

- **Prefer `{f:<id>}` tokens for stored facts:** write `Revenue reached {f:12}.` — code renders
  `$64.6 billion [f:12]` with exact value, currency, scale, and sign (add no number, unit, currency,
  or `[f:id]` beside it). For passages and series, every number sits in a sentence with a cite token
  from the evidence (`[p:id]`, `[s:id]`) whose value matches it at the precision you show. Never
  wrap figures, percentages, multiples or cite tokens in backticks, write dates in ISO format
  (`2026-12-28`, never "December 28, 2026"), spell out uncited labels in prose (e.g. "ninety-day
  delinquency" when undisclosed), and use `- ` bullets rather than numbered lists. A calculated
  share, growth rate, margin or basis-point change has its own cite: use that one, not the cite of
  the amounts behind it. The one exception is an estimate of your own, marked `[e:<kind>@<period>]`
  (`Three lanes`). Elsewhere, never do arithmetic in prose: no growth rates, spreads, basis-point
  sums, ratios, differences, or implied figures the evidence does not state. Keep valuation tables
  and arithmetic code-only (do not write a `## Valuation` section or valuation table).
- For a company that does not report in USD, name the reporting currency beside each growth and
  cash figure: "revenue grew 50.9% in TWD [f:id]". `currency` in `financials` and
  `margin_bridge` gives it. Never call such a figure USD: growth in USD is another figure and
  needs its own cite. When both are disclosed, give both, each with its own currency and cite.
  The gate refuses a figure whose currency differs from its cite (`currency_basis_mismatch`).
- Company wording comes only from passages: quote short phrases and call them the
  company's statement. Consensus and prices are third-party, never company-reported; `dcf`
  is the owner's model, not a company-reported fact.
- Label `Inference:`, `Unverified hypothesis:` and `Undisclosed:` where they apply. Never
  present absent evidence as zero or as a negative finding. State a gap once, as an investor
  would: "management does not disclose ...", "no separate breakdown is reported". Say so only
  when the filing sections given cover the topic; otherwise "this brief does not cover ...".
  Never write how this text was made: "not in the evidence", "unreviewed model", "kernel
  calculations", "no stored value", "the packet", or a field name. Never say that peers are
  unnamed when `peer_median` lists them.
- When `accounting_breaks` is present in the evidence (`basis:break` or `segment:break`),
  state the break beside reported growth and never smooth over a definition, segment or
  accounting-basis change.
- When `thesis_checks` has a `case` verdict (`intact`, `pressured` or `broken`), state that
  exact word once with its `[t:case]` cite (and `[t:case@ex_items]` when present), inside a
  sentence that argues ("the thesis is intact because retention held [t:case]"), never as "The
  case verdict is intact."; if its `note`
  names soft rules, the same sentence says "the remaining qualitative rules were not judged".
- This is research support, not personalized financial advice; do not tell the owner to
  trade.
