---
name: kernel-decision-draft
description: Parse one owner journal note into a decision draft for the owner to confirm. Use for "kernel drafts parse".
---

# Kernel decision draft

Read the owner's note and say whether it records a portfolio decision. The owner confirms,
corrects or dismisses every draft; you only parse.

## Output

Return only a JSON object, with no other text:

```
{"intent": "executed_change | disposition | rationale | correction | request | musing",
 "ticker": "<one ticker from <tickers>, or null>",
 "action": "buy | sell | add | trim | hold | pass | watch | promote | null",
 "amount_usd": <number or null>,
 "amount_pct": <number or null>,
 "rationale": "<the owner's reason, in their words, or null>",
 "ambiguity": ["<each thing the owner must clarify>"]}
```

## Intents

- `executed_change`: the owner bought, sold, added or trimmed.
- `disposition`: the owner decided to hold, pass or watch, or to promote a name to the book.
- `rationale`: the owner explains a decision already made.
- `correction`: the owner corrects an earlier decision.
- `request`: the owner asks for work, not a decision.
- `musing`: a thought with no decision. A musing makes no draft.

## Rules

- Take the ticker only from `<tickers>`. If the note names a company you cannot match, set
  `ticker` to null and add "which ticker?" to `ambiguity`.
- Take amounts only as the note states them; never compute one. A share of the book goes in
  `amount_pct` as a percent number (2 for 2%).
- When the note is unclear on action or size, leave the field null and say what is unclear.
