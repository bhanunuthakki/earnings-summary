---
name: counterread-design
description: Visual design workflow and consistency guide for Counterread UI work (Work OS cockpit, Company Desk, panels, overlays, and research briefs). Load before modifying or creating any HTML, CSS, or report renderer in this repository.
---

# Counterread Design Skill

Visual identity: **Editorial Ledger** — warm institutional paper (`#f6f4ee` light default) with a warm charcoal ink dark mode (`#121210`), crisp `1px` hairline frames, flat surfaces (zero glassmorphism, zero card drop shadows or hover bounce), cobalt interactive accents, and muted bronze editorial section marks. Keep Counterread calm, legible, and visually consistent across every screen and offline brief. Prioritize real visual alignment—typography, box edges, borders, accents, and colors—over mechanical style bureaucracy.

## Single source of truth

Read the relevant owner before styling:

- **Palette, fonts, spacing, radii:** `src/ui/tokens.py` (`palette_css`)
- **Shared controls & primitives:** `src/ui/controls.py` (`controls_css`, `controls_js`, `ticker_label`, `k_empty`, `panel_toolbar`, `icon_svg`)
- **Application & panel styles:** `src/ui/app_styles.py` (consolidated Work OS, cockpit, portfolio, research, operations, and analysis styles)
- **Work OS shell template:** `templates/work_os_shell.html`
- **Provenance badges:** `src/ui/source_chip.py` and `src/ui/cite_marks.py`
- **Offline research brief styles:** `src/report/renderers/workspace_styles.py`
- **Interaction behavior (overlays, keyboard, selects):** `directives/interaction_contract.md`

Never re-define or shadow `.k-*` classes or `:root` palette tokens inside a page template or panel. If a shared primitive needs improvement, change it once in `src/ui/controls.py` or `src/ui/tokens.py`.

## The 6 consistency rules

1. **Color has meaning—never decorate with status colors.**
   - Use palette variables (`--bg`, `--surface`, `--paper`, `--fg`, `--fg-soft`, `--muted`, `--border`, `--border-2`, `--hairline`). Avoid raw `#hex` / `rgb()` outside `src/ui/tokens.py` and chart series.
   - `--ok` / `--warn` / `--bad` mean financial direction or data/thesis health only, always paired with text or a non-color cue.
   - `--accent` marks interactive controls, active navigation, selection, and focus only.
   - `--mark` is for document furniture (section labels, masthead rules, footnote markers), never button/control fills.

2. **Typography & numeric precision.**
   - `var(--sans)` (`Inter`) for UI labels, headings, and short descriptions.
   - `var(--mono)` (`JetBrains Mono`) with `font-variant-numeric: tabular-nums` for tickers, prices, percentages, financial table values, dates/timestamps, and source locators—never on prose headings or buttons.
   - `var(--serif)` for long-form research prose where appropriate.
   - Keep heading hierarchy clear: page title > section heading > card heading > body > caption.

3. **Boxes, edges, and grid alignment.**
   - Sibling cards, tables, and stacked sections should share the same outer column rails so left and right edges line up cleanly.
   - Use flat hairline planes (`1px solid var(--border)`, zero card drop shadows, zero `backdrop-filter` glassmorphism) and the 3 shared radii (`--radius-sm: 4px` for controls/chips, `--radius: 6px` for cards/tables/drawers, `--radius-full: 999px` for pills/dots).
   - Research documents (`k-doc`) favor `2px` bronze masthead keylines, rules, and whitespace over dashboard cards.

4. **Reuse shared controls instead of inventing lookalikes.**
   - Buttons: `.k-btn` (`-primary`, `-quiet`, `-danger`, `-sm`). One primary action per view.
   - Filled status badges: `.k-pill` (`-ok`, `-warn`, `-bad`, `-accent`).
   - Filter/kind tags & section tabs: `.k-chip` (`-btn`, `-tab`, `-mono`).
   - Callouts / grouped context: `.k-well`; empty/degraded states: `k_empty()`; tickers: `ticker_label()`; stored prose: `ui.prose.render_prose()`.
   - Single-select dropdowns use the shared searchable single-select runtime (`controls_js()`).

5. **Honest provenance and states.**
   - Keep unit, period, basis, staleness, and source chips attached to financial figures.
   - Render explicit, calm loading, empty, stale, and error states—never present missing evidence as zero.

6. **Layout CSS is free.**
   - Write normal local layout CSS (`display: grid`, `grid-template-columns`, `flex`, `gap`, `max-width`, media queries) where a surface lives.
   - Do **not** stuff one-off component dimensions or magic pixels into `src/ui/tokens.py`.

## Before building a new page or a redesign

1. List the decisions the owner makes on the page and the analyses a practitioner needs for them. Choose the content before the layout.
2. Show two or three mockups on live data and wait for the owner's choice. Do not build before that choice.
3. Aim for one or two screens: use toggles and collapsed detail, and define each non-obvious metric inline.
4. A layout or styling pass renders stored data only: no new LLM calls and no schema changes.

## Workflow before finishing any visible UI change

1. **Inspect first:** Look at the affected screen and its nearest sibling surface before editing so spacing, borders, and controls match.
2. **Edit cleanly:** Prefer changing shared tokens/controls once over patching individual panels. Remove dead CSS and redundant wrappers during your pass.
3. **Verify in a browser:** Start the local app (`python execution/sqlite_bootstrap.py execution/comments_server.py --port 7421`) or render the affected brief and inspect **desktop (~1280–1440px)** and **narrow (~375–768px)** widths:
   - Do box edges and grid columns align cleanly with zero unintended horizontal overflow?
   - Are fonts, borders, radii, accents, and contrast consistent with neighboring views?
   - Do interactive states (hover, focus, empty, loading, error, overlays) behave cleanly with a clean console?
4. **Run targeted checks:**
   - `pytest tests/test_ui_tokens.py tests/test_ui_controls.py tests/test_work_os_shell.py -q`
   - If report CSS/HTML changed, run `pytest tests/test_workspace_golden.py -q` (and if intentionally updating goldens via `GOLDEN_REGEN=1`, inspect the diff and rerun comparison mode).
