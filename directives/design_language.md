# Design language

**Status:** canonical visual contract (**Editorial Ledger** — warm paper light default + warm
charcoal ink dark mode, flat `1px` hairline planes, zero glassmorphism or card drop shadows).
Day-to-day UI guidance lives in
[`src/kernel/skills/counterread-design/SKILL.md`](../src/kernel/skills/counterread-design/SKILL.md).

## 1. Visual authorities

| Concern | Owner |
|---|---|
| Palette, fonts, spacing, and shared scale tokens | `src/kernel/reader_style.py` (`palette_css`) |
| Shared controls and UI primitives | `src/kernel/reader_style.py` (`controls_css`, `controls_js`) |
| Page shell and page styles | `src/kernel/reader.py` (`_page`, `_LOCAL_CSS`); the risk page adds `_RISK_CSS` in `src/kernel/risk_view.py` |
| Source provenance links | `src/kernel/reader.py` (`_cites`, the `/s/<token>` source page) |

Pages compose `palette_css()` and `controls_css()` instead of duplicating `:root` tokens or
shadowing `.k-*` kit classes. Local layout CSS (`grid`, `flex`, `gap`, responsive rules, and
page-specific widths) belongs with its page; do not add one-off layout constants to the
palette.

## 2. Core visual invariants

- **Palette semantics:** Use tokens from `src/kernel/reader_style.py`. Green/amber/red (`--ok`/`--warn`/`--bad`)
  indicate financial direction or data/thesis status and must retain a non-color cue. `--accent`
  marks interaction, active navigation, selection, and focus. `--mark` is reserved for document
  furniture, never control fills.
- **Typography:** `var(--sans)` for UI labels and headings; `var(--mono)` with tabular numerals for
  tickers, financial numbers, timestamps, code, and source locators; `var(--serif)` for long-form
  reading prose where used.
- **Boxes, borders, and alignment:** Keep card padding, hairline borders, corner radii, and outer
  column rails consistent across sibling sections. Avoid unnecessary nested boxes; research
  documents prefer rules and whitespace over card grids.
- **Shared primitives:** Reuse `.k-btn`, `.k-pill`, `.k-chip`, `.k-well`, `.k-card`, and the
  reader helpers (`_section`, `_table`, `_pill`, `_empty`, `markdown`) rather than inventing
  parallel controls. When evolving the visual language, update the shared tokens/primitives directly and
  verify the affected surfaces in a browser.

## 3. Scope boundaries

Product and interaction behavior are owned elsewhere and stay separate from visual styling:

- all active interaction, doorway, overlay, and dismissal behavior:
  `directives/interaction_contract.md`;
- comments and Ask: `directives/report_comments_and_chat.md`.

## 4. Verification

Visual changes are verified in a real browser at desktop and narrow widths (alignment, borders,
contrast, states, and clean console) against `python -m kernel serve`, alongside the reader tests
in `src/kernel/tests/`.
