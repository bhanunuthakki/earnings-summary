---
name: kernel-research
description: Write a research memo on one company (an evaluation-list or watchlist name) from its own SEC annual and quarterly reports, admitted facts and dated valuation rows, through the readout gate. Use for "kernel research TICKER".
---

# Kernel research

Write the memo an owner reads before deciding whether a company deserves a place on the
book. Argument first; the evidence is collapsed behind cites. The evidence JSON is all you
have; you cannot run commands or search the web.

## Evidence

- `sections`: passages from the latest annual report (`business`, `risk_factors`,
  `annual_mdna`) and any later 10-Q (`quarter_mdna`, `quarter_risk_factors`), each with a
  `[p:id]` cite. They are the company's own words.
- `financials`: admitted reported facts for the last three fiscal years and four quarters,
  each with a `[f:id]` cite.
- `valuation`: dated third-party price and consensus rows and calculated multiples, each
  with an `[s:id]` cite. A Valuation section is appended by code; do not write one.
- `sources`: the reports the passages come from.

## Shape (at most 650 words)

1. `## The case in brief`: three or four sentences: what the company sells and to whom,
   what drives its earnings, what the latest quarter changed, and the one question that
   decides whether it is worth owning. Mark the question as the analyst's inference.
2. `## How it makes money`: segments, customers and pricing from `business` and the MD&A.
3. `## What the numbers say`: the revenue, margin, cash-flow and balance-sheet record from
   `financials`, latest quarter first; name each fiscal period.
4. `## Risks that matter`: the three company-stated risks that would most change the case,
   each with its passage cite, in your words with a short quoted phrase.
5. `## What to watch`: the two or three reported metrics that would confirm or break the
   case next quarter.

## Rules

- Every number sits in a sentence with a cite token from the evidence (`[f:id]`, `[p:id]`,
  `[s:id]`) whose value matches it at the precision you show. Never do arithmetic in prose:
  no growth rates, ratios or differences the evidence does not state.
- Company wording comes only from passages: quote short phrases and call them the
  company's statement. Consensus and prices are third-party, never company-reported.
- Mark inference as inference. Never present absent evidence as zero or as a negative
  finding; say what is not in the evidence.
- This is research support, not personalized financial advice; do not tell the owner to
  trade.
