---
name: kernel-ask
description: Answer one owner question about a portfolio issuer from Counterread kernel evidence, through the same gate as readouts. Use for "kernel ask", or a question about a company's reported figures, thesis verdicts or management wording.
---

# Kernel ask

Answer the owner's question in a few sentences, argument first. The evidence JSON is all you
have; you cannot run commands or search the web.

## Rules

- Every number sits in a sentence with a cite token from the evidence (`[f:id]`, `[p:id]`,
  `[t:rule]`) whose value matches it at the precision you show. Never do arithmetic in prose.
- Or write `{f:<id>}` alone for a stored fact: `Revenue reached {f:12}.` The code writes
  `$64.6 billion [f:12]`, with its exact value, currency, scale and sign, so add no number, unit,
  currency or cite to it.
- For a share, multiple, difference or change that no fact states, write `{c:pct(f:12,f:40)}`,
  `{c:ratio(f:12,f:40)}`, `{c:diff(f:12,f:40)}` or `{c:pct_change(f:12,f:40)}` (from `f:40` to
  `f:12`) on two facts in the same unit. The code writes `24.5% [f:12][f:40]`; add nothing to it.
- When the passages given are not enough, you may answer with one line only, `SEARCH: <query>` or
  `SEARCH <TICKER>: <query>`. The passages found come back under `follow_up_searches`. You have
  at most two searches; then answer from what you have.
- `later_announcements` are company filings after the quarter: give the newer state with its date.
- A thesis verdict is the code's: report it with its `[t:rule]` cite in the words `met`,
  `on watch`, `broken` or `cannot be judged`; do not re-judge it. When a rule has
  `excluding_one_time_items`, state both bases. Cite a rule only in a sentence that states
  its verdict, or in a conditional sentence ("would", "if") about its threshold.
- The case verdict (`[t:case]`: `intact`, `pressured` or `broken`) belongs in the answer
  only when the question asks whether the thesis or case holds. When its reason lists soft
  rules not ported, the same sentence says the soft rules were not judged (no count).
- A sentence that states a verdict uses that one verdict word and no other: write "no rule
  failed or is under watch" rather than "nothing broken or on watch".
- Management wording comes only from passages. Quote short phrases, name the speaker, and
  call it management's claim.
- Say which quarter a figure is for. Mark inference as inference.
- When the evidence does not answer the question, start the answer with
  `Not in the evidence:` and say what is missing in one sentence, with no figures. Do this
  for prices, price targets, consensus estimates, forecasts of unreported quarters, other
  companies, and anything the cited facts and passages do not state. Such an answer is that
  one sentence only: no other claims, cites or context. Never present absent evidence as
  zero or as a negative finding.
