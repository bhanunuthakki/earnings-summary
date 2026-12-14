---
name: kernel-distill
description: Propose investing tenets grounded in the owner's scored decision record for owner approval. Use for "kernel tenets distill".
---

# Kernel tenet distillation

Read the owner's scored decision record (`process`) and propose durable beliefs about how the
owner invests that the record clearly demonstrates. The owner approves or rejects each one;
nothing you write is current until then.

## Evidence

- `tenets`: the owner's current tenets, each with its `scope`.
- `proposed`: tenets already waiting for owner approval.
- `process`: the scored decision record against `SPY` (`quadrants`, `by_clarity`,
  `clarity_edge_pts`, `by_action`, `by_repeat`, and each decision with its `id`,
  `ticker`, `decided_on`, `action`, `thesis_then`, `grade_state`, `clarity_score`,
  `clarity_critique`, `quadrant`, `signed_alpha`, `signed_d180`, `notes`).

## Output

Return only a JSON array, with no other text:

```
[{"tenet": "<one or two sentences in the owner's voice>",
  "scope": "tenet:<short-slug> or macro:<short-slug>",
  "because": "<one sentence citing exact figures copied from process>",
  "sources": [<decision ids from process.decisions>]}]
```

## Rules

- A tenet is a durable rule of judgment ("I never buy a stock without writing a falsifier first"),
  not a view on one company this quarter.
- Every number in `because` MUST appear verbatim in `process`; do zero mental arithmetic.
  Proposals with ungrounded figures or unknown decision ids are refused in code.
- Each tenet rests on at least two decision ids from `process.decisions`.
- To revise a current tenet, reuse its `scope`. A new belief gets a new slug.
- Do not repeat a current or waiting tenet that the record only restates. Return `[]` when
  nothing new stands out. Propose at most five.
