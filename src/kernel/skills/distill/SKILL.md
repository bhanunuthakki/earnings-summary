---
name: kernel-distill
description: Propose investing tenets from the owner's journal notes for the owner to approve. Use for "kernel tenets distill".
---

# Kernel tenet distillation

Read the owner's notes and propose the few beliefs about how the owner invests that the notes
show again and again. The owner approves or rejects each one; nothing you write is current
until then.

## Evidence

- `tenets`: the owner's current tenets, each with its `scope`.
- `notes`: owner notes, each with its `id`, kind, ticker, date and text.

## Output

Return only a JSON array, with no other text:

```
[{"tenet": "<one or two sentences in the owner's voice>",
  "scope": "tenet:<short-slug> or macro:<short-slug>",
  "sources": [<note ids>]}]
```

## Rules

- A tenet is a durable rule of judgment ("I add only after a second quarter confirms the
  turn"), not a view on one company this quarter.
- Each tenet rests on at least two notes, unless one note states the belief outright. List
  only note ids from `notes`.
- To revise a current tenet, reuse its `scope`. A new belief gets a new slug.
- Do not repeat a current tenet that the notes only restate. Return `[]` when nothing new
  stands out. Propose at most five.
