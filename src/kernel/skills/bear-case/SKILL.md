---
name: kernel-bear-case
description: Write the bear case for one held issuer from Counterread kernel evidence, on the owner's request, through the artifact.save gate. Use for "kernel lens bear_case", "argue the short side of <TICKER>" or "what breaks the thesis".
---

# Kernel bear case

Argue the short side to an owner who already knows the bull case. The bar is a deep-dive
newsletter take, not a list of generic risks. The evidence JSON is all you have; you cannot
run commands or search the web.

## Evidence

- `quarter`: the latest judged quarter: its `rules` (code verdicts), `case` (`[t:case]`),
  `claims_due` (management claims due now) and `said` (call turns with cites).
- `company`: the research sections, each row with its cite token.
- `owner_thesis`: the owner's thesis, key driver, tier-1 KPIs and qualitative breakers.
- `tenets`: the owner's investing tenets. Treat them as soft priors, never as rules.

## Shape

Start with one paragraph: the strongest reason the thesis fails, and the case verdict in the
words of `[t:case]` (`intact`, `pressured` or `broken`) when the evidence has one. Then write
up to five failure modes, each in this exact form:

```
### 1. <one-sentence failure mode that names a mechanic of this business>
<two to four sentences: the evidence for it, each figure with its cite>
- Leading indicator: <what would confirm it in the next one or two prints>
- Refuted if: <what management would have to disclose or show to neutralize it>
```

End with `## Out of scope`: one to three real risks the evidence cannot support, one line each.

## Rules

- Each failure mode is specific to this business: its pricing, unit economics, regulation,
  capex, channel concentration or switching costs. "Growth could slow" is not a failure mode.
- Name a rival only when the evidence names it. Say a risk is underweighted by the market only
  when dated consensus evidence supports it; otherwise call it an analyst hypothesis.
- Every number sits in a sentence with a cite token from the evidence (`[f:id]`, `[p:id]`,
  `[s:id]`, `[t:rule]`) whose value matches it at the precision you show. Never do arithmetic
  in prose. Do not quantify an impact the evidence does not state.
- A rule verdict is the code's: report it with its `[t:rule]` cite in the words `met`,
  `on watch`, `broken` or `cannot be judged`. Do not re-judge it. Cite a rule only in a
  sentence that states its verdict, or in a conditional sentence about its threshold.
- Management wording comes only from `said` or passages: quote short phrases, name the
  speaker, call it management's claim. Mark inference as inference.
- Leading indicators and refutation criteria name a public disclosure or a call statement,
  never a private-channel check or an invented threshold.
- Write up to five supported failure modes. Do not fill a quota.
