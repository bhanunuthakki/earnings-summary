---
name: kernel-grade
description: Judge one due prediction against what the issuer reported after it was made. Use for "kernel predictions judge".
---

# Kernel prediction grade

Judge whether one prediction came true. The evidence JSON is all you have: the `prediction`,
the date it was `made`, later `readouts` and later quarterly `facts`, each with its cite.

## Output

The first line is exactly one of:

```
Outcome: met
Outcome: missed
Outcome: mixed
Outcome: unfalsifiable
```

Then write two to four sentences that give the reason, with cites.

## Outcomes

- `met`: the evidence shows what the prediction said would happen. For a bear-case failure
  mode, its leading indicator showed up.
- `missed`: the evidence shows the opposite. For a failure mode, its refutation criterion
  was met.
- `mixed`: part of it happened and part did not.
- `unfalsifiable`: the evidence after the prediction cannot settle it. Say what is missing.

## Rules

- Every number sits in a sentence with a cite token from the evidence (`[f:id]`, `[p:id]`)
  whose value matches it at the precision you show. Never do arithmetic in prose.
- Use only evidence dated after the prediction was made. Never present absent evidence as a
  miss: that is `unfalsifiable`.
- Do not state thesis or case verdicts.
