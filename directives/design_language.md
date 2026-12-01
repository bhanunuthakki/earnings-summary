# Design language

**Status:** canonical visual contract (**Editorial Ledger** — warm paper light default + warm
charcoal ink dark mode, flat `1px` hairline planes, zero glassmorphism or card drop shadows).
Day-to-day UI guidance lives in
[`src/kernel/skills/counterread-design/SKILL.md`](../src/kernel/skills/counterread-design/SKILL.md).

## 1. Visual authorities

| Concern | Owner |
|---|---|
| Palette, fonts, spacing, and shared scale tokens | `src/ui/tokens.py` |
| Shared controls and UI primitives | `src/ui/controls.py` |
| Application and panel stylesheets | `src/ui/app_styles.py` |
| Work OS shell template | `templates/work_os_shell.html` |
| Source provenance chips | `src/ui/source_chip.py` |
| Offline research brief stylesheet | `src/report/renderers/workspace_styles.py` |

Surfaces compose `palette_css()` and `controls_css()` instead of duplicating `:root` tokens or
shadowing `.k-*` kit classes. Local layout CSS (`grid`, `flex`, `gap`, responsive rules, and
surface-specific widths) belongs with its surface—do not add one-off layout constants to
`src/ui/tokens.py`.

## 2. Core visual invariants

- **Palette semantics:** Use tokens from `src/ui/tokens.py`. Green/amber/red (`--ok`/`--warn`/`--bad`)
  indicate financial direction or data/thesis status and must retain a non-color cue. `--accent`
  marks interaction, active navigation, selection, and focus. `--mark` is reserved for document
  furniture, never control fills.
- **Typography:** `var(--sans)` for UI labels and headings; `var(--mono)` with tabular numerals for
  tickers, financial numbers, timestamps, code, and source locators; `var(--serif)` for long-form
  reading prose where used.
- **Boxes, borders, and alignment:** Keep card padding, hairline borders, corner radii, and outer
  column rails consistent across sibling sections. Avoid unnecessary nested boxes; research
  documents prefer rules and whitespace over card grids.
- **Shared primitives:** Reuse `.k-btn`, `.k-pill`, `.k-chip`, `.k-well`, `.k-card`, `ticker_label()`,
  `k_empty()`, `panel_toolbar()`, and `ui.prose.render_prose()` rather than inventing parallel
  controls. When evolving the visual language, update the shared tokens/primitives directly and
  verify the affected surfaces in a browser.

## 3. Scope boundaries

Product and interaction behavior are owned elsewhere and stay separate from visual styling:

- all active interaction, doorway, overlay, and dismissal behavior:
  `directives/interaction_contract.md`;
- `directives/interaction_paradigm_2026_06.md` is record-only history and never an input to
  current behavior;
- comments and chat: `directives/report_comments_and_chat.md`;
- provenance behavior: `directives/data_provenance.md`;
- operational controls: `directives/operations_governance_surface.md`.

## 4. Verification

Visual changes are verified in a real browser at desktop and narrow widths (alignment, borders,
contrast, states, and clean console), alongside targeted behavioral/token tests
(`tests/test_ui_tokens.py`, `tests/test_ui_controls.py`, `tests/test_work_os_shell.py`) and
`tests/test_workspace_golden.py` when report rendering changes.
