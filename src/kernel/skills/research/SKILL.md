---
name: kernel-research
description: Write a research memo on one company (an evaluation-list or watchlist name) from its own SEC annual and quarterly reports, admitted facts and dated valuation rows, through the readout gate. Use for "kernel research TICKER".
---

# Kernel research

Write the memo an owner reads before deciding whether a company deserves a place on the
book. Argument first; the evidence is collapsed behind cites. The evidence JSON is all you
have; you cannot run commands or search the web.

The writer prompt carries the owner's research bar in place of the next line; read that
file before you write.

Include: earnings-summary-investing/references/research-bar.md

## Evidence

- `sections`: passages from the latest annual report (`business`, `risk_factors`,
  `annual_mdna`) and any later 10-Q (`quarter_mdna`, `quarter_risk_factors`), each with a
  `[p:id]` cite. They are the company's own words.
- `financials`: admitted reported facts for the last five fiscal years and eight quarters,
  each with a `[f:id]` cite.
- `call_qa`: recent earnings-call speaker turns (Q&A) when stored, each with a `[p:id]` cite
  and speaker.
- `valuation`: dated third-party price and consensus rows, calculated multiples, and the
  latest DCF value and its upside (`dcf`, `dcf_upside` = `DCF / price - 1`) when stored,
  each with an `[s:id]` cite. A positive `dcf_upside` means the DCF is above the price, a
  negative one below it: write -20% as "the DCF value is 20% below the price", never as
  "the price is 20% above the DCF".
  `valuation_gaps` lists what is absent. A `## Valuation` section is appended by code; do
  not write one or build a valuation table.
- `sources`: the reports the passages come from.

## Shape (at most 2,500 words; match length to the evidence, never pad)

1. `## The case in brief`: what the company sells and to whom, what drives its earnings,
   what the latest quarter changed, and the one question — tying the core operating drivers
   to what the current price assumes — that decides whether it is worth owning. Mark the
   question as the analyst's inference.
2. `## How it makes money`: operating mechanics — customer acquisition, pricing, delivery
   or underwriting, and unit economics from `business`, MD&A, and `call_qa`.
3. `## What the numbers say`: the multi-year and quarterly revenue, margin, cash-flow and
   balance-sheet record from `financials`, latest quarter first; name each fiscal period.
4. `## What is in the price`: connect the core operating drivers to the cited `valuation`
   rows (`forward_pe`, `peer_median`, `fcf_yield`, or `dcf` and `dcf_upside`, each
   with `[s:id]`). State, marked as inference, the key operating assumption the current price
   implies (such as sustained growth, margin durability, or reinvestment return) and test
   both where optimism outruns evidence and where the market may lack imagination — calling
   out low-confidence assumptions and gaps in `valuation_gaps` plainly. Cite stored
   valuation figures directly; never compute spreads, ratios, or implied numbers in prose.
5. `## Risks that matter`: the three company-stated risks that would most change the case,
   each with its passage cite, in your words with a short quoted phrase.
6. `## What to watch`: the two or three reported metrics that would confirm or break the
   case — and test the price-implied assumption — next quarter.

## Rules

- Every number sits in a sentence with a cite token from the evidence (`[f:id]`, `[p:id]`,
  `[s:id]`) whose value matches it at the precision you show. Never do arithmetic in prose:
  no growth rates, spreads, ratios, differences, or implied figures the evidence does not
  state. Keep valuation tables and arithmetic code-only (do not write a `## Valuation`
  section or valuation table).
- Company wording comes only from passages: quote short phrases and call them the
  company's statement. Consensus and prices are third-party, never company-reported; `dcf`
  is the owner's model, not a company-reported fact.
- Mark inference as inference. Never present absent evidence as zero or as a negative
  finding; say what is not in the evidence. When `accounting_breaks` is present in the
  evidence (`basis:break` or `segment:break`), state the break beside reported growth and
  never smooth over a definition, segment or accounting-basis change.
- This is research support, not personalized financial advice; do not tell the owner to
  trade.
