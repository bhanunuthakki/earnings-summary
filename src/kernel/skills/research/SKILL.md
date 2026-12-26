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
  eight quarters, each with a `[f:id]` cite. The figures calculated for the next two blocks
  are only in those blocks.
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
- `valuation`: dated third-party price and consensus rows, calculated multiples, and the
  latest DCF value and its upside (`dcf`, `dcf_upside` = `DCF / price - 1`) when stored,
  each with an `[s:id]` cite. A positive `dcf_upside` means the DCF is above the price, a
  negative one below it: write -22% as "the DCF value is 22% below the price", never as
  "the price is 22% above the DCF". A DCF row with a `review` note is quoted only with
  that state in the same sentence.
  `valuation_gaps` lists what is absent. A `## Valuation` section is appended by code; do
  not write one or build a valuation table.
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
     Write `Undisclosed:` for each split or margin that is absent; never estimate it.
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
     without changing the profit. Say which cause did most, and what stays unproven.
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
5. `## Risks that matter`: the three company-stated risks that would most change the case,
   each with its passage cite, in your words with a short quoted phrase. Say once, in one
   sentence, that the evidence does not list the owner's holdings, so overlap is not assessed.
6. `## What to watch`: the two or three reported metrics that would confirm or break the
   case next quarter, including the margin driver with room left and the price-implied
   assumption.

## Rules

- Every number sits in a sentence with a cite token from the evidence (`[f:id]`, `[p:id]`,
  `[s:id]`) whose value matches it at the precision you show. A calculated share, growth
  rate, margin or basis-point change has its own cite: use that one, not the cite of the
  amounts behind it. Never do arithmetic in prose: no growth rates, spreads, basis-point
  sums, ratios, differences, or implied figures the evidence does not state. Keep valuation
  tables and arithmetic code-only (do not write a `## Valuation` section or valuation table).
- Company wording comes only from passages: quote short phrases and call them the
  company's statement. Consensus and prices are third-party, never company-reported; `dcf`
  is the owner's model, not a company-reported fact.
- Label `Inference:`, `Unverified hypothesis:` and `Undisclosed:` where they apply. Never
  present absent evidence as zero or as a negative finding; say what is not in the evidence.
- When `accounting_breaks` is present in the evidence (`basis:break` or `segment:break`),
  state the break beside reported growth and never smooth over a definition, segment or
  accounting-basis change.
- When `thesis_checks` has a `case` verdict (`intact`, `pressured` or `broken`), state that
  exact word once with its `[t:case]` cite (and `[t:case@ex_items]` when present); if its `note`
  names soft rules, the same sentence says "the remaining qualitative rules were not judged".
- This is research support, not personalized financial advice; do not tell the owner to
  trade.
