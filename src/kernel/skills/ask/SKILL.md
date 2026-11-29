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
- A thesis verdict is the code's: report it with its `[t:rule]` cite in the words `met`,
  `on watch`, `broken` or `cannot be judged`; do not re-judge it. When a rule has
  `excluding_one_time_items`, state both bases.
- Management wording comes only from passages. Quote short phrases, name the speaker, and
  call it management's claim.
- Say which quarter a figure is for. Mark inference as inference.
- When the evidence does not answer the question, start the answer with
  `Not in the evidence:` and say what is missing in one sentence, with no figures. Do this
  for prices, price targets, consensus estimates, forecasts of unreported quarters, other
  companies, and anything the cited facts and passages do not state. Never present absent
  evidence as zero or as a negative finding.
