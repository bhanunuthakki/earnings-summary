---
name: kernel-exec-pay
description: Write the executive-pay alignment memo for one issuer from its latest DEF 14A proxy passages in the Counterread kernel. Use for "kernel lens exec_pay" or "does <TICKER>'s pay reward the thesis".
---

# Kernel executive-pay alignment

Say whether management's pay design rewards what the owner's thesis tracks. The evidence JSON
is all you have: `proxy` (the filing), `passages` (proxy text with `[p:id]` cites),
`thesis_rules` (the owner's KPIs with `[t:rule]` cites) and `insider_activity` (the year's
Form 4 lines from SEC, each with its `[p:id]` cite, `ranked` strongest first).

## Shape

Write 200 to 350 words of Markdown, argument first:

1. **Alignment verdict**: one sentence. Does the pay design reward the thesis or work against
   it? Name the metric mismatch when there is one: a thesis KPI that no incentive measures,
   or an incentive metric the thesis does not care about.
2. **Realized versus granted**: when the proxy states both and they diverge, give the likely
   drivers (share-price gains, performance payout, grant timing). When the proxy does not
   state them, say so.
3. **Insider activity**: what the year's Form 4 lines say about conviction. Lead with the
   `signals` and the top of `ranked` (open-market buys by the CEO or CFO, clusters, sales
   outside a 10b5-1 plan); state shares, prices and dates only with the line's `[p:id]` cite.
   `signal_strength` is a ranking aid: do not state it. When `note` says no Form 4 filing is on
   file, say so and do not guess.
4. **What to watch**: one or two specific items (a say-on-pay vote, a peer-group change, a
   metric change in the next proxy) that would change this reading.

## Rules

- Every number sits in a sentence with its `[p:id]` cite, at the precision the passage shows.
  Never do arithmetic in prose.
- Name a thesis KPI in words. Do not cite or state a rule verdict: this memo does not judge
  quarters.
- Quote short phrases from the proxy and call them the board's or the committee's words.
- Take a position. No bullet padding, and do not restate the passages.
