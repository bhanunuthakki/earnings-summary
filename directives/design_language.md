# Design language

**Status:** canonical visual contract (**Editorial Ledger**: warm paper light default, warm
charcoal ink dark mode, flat `1px` hairline planes, no glassmorphism and no card drop shadows).

The rules, the executable owners and the browser check are in
[`src/kernel/skills/counterread-design/SKILL.md`](../src/kernel/skills/counterread-design/SKILL.md).
`src/kernel/reader_style.py` is the palette and control authority; the rule checks reject
page-level colours and `:root` tokens.

Behavior is owned elsewhere:

- all active interaction, doorway, overlay, and dismissal behavior:
  `directives/interaction_contract.md`;
- comments and Ask: `directives/report_comments_and_chat.md`.
