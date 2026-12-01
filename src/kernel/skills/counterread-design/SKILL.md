---
name: counterread-design
description: Visual design workflow and consistency guide for Counterread UI work (the kernel reader on 127.0.0.1: Today, company, source, portfolio, risk, journal, DCF and Ask pages). Load before modifying or creating any HTML or CSS in this repository.
---

# Counterread Design Skill

Visual identity: **Editorial Ledger** — warm institutional paper (`#f6f4ee` light default) with a warm charcoal ink dark mode (`#121210`), crisp `1px` hairline frames, flat surfaces (zero glassmorphism, zero card drop shadows or hover bounce), cobalt interactive accents, and muted bronze editorial section marks. Keep Counterread calm, legible, and visually consistent across every screen. Prioritize real visual alignment—typography, box edges, borders, accents, and colors—over mechanical style bureaucracy.

## Single source of truth

The kernel reader (`python -m kernel serve`) is the only rendered surface. Read the relevant owner before styling:

- **Palette, fonts, spacing, radii:** `src/ui/tokens.py` (`palette_css`). The kernel reader imports it; K9 moves the reader styles into `src/kernel/`, and this list follows that move.
- **Shared controls & primitives:** `src/ui/controls.py` (`controls_css`, `controls_js`), imported by the reader.
- **Page shell and page styles:** `src/kernel/reader.py` (`_page`, `_LOCAL_CSS`, `_section`, `_table`, `_pill`, `_empty`, `markdown`). The risk page adds `_RISK_CSS` in `src/kernel/risk_view.py`.
- **Provenance:** cite tokens (`[f:id]`, `[p:id]`, `[s:id]`, `[t:...]`, `[d:id]`) become links to the reader's source page `/s/<token>` (`_cites` in `src/kernel/reader.py`); stored document bytes open at `/b/<sha256>`.
- **Interaction behavior (overlays, keyboard, selects):** `directives/interaction_contract.md`.

No kernel equivalent: the legacy cockpit application styles, Work OS shell template, source-chip module and offline research-brief styles. The kernel has no offline brief renderer; a brief, readout or memo is an artifact page `/r/<id>`.

Never re-define or shadow `.k-*` classes or `:root` palette tokens inside one page. If a shared primitive needs improvement, change it once in `src/ui/controls.py` or `src/ui/tokens.py`.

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
   - Research documents favor `2px` bronze masthead keylines, rules, and whitespace over dashboard cards.

4. **Reuse shared controls instead of inventing lookalikes.**
   - Buttons: `.k-btn` (`-primary`, `-quiet`, `-danger`, `-sm`). One primary action per view.
   - Filled status badges: `.k-pill` (`-ok`, `-warn`, `-bad`, `-accent`); in the reader, `_pill(status)`.
   - Filter/kind tags & section tabs: `.k-chip` (`-btn`, `-tab`, `-mono`).
   - Callouts / grouped context: `.k-well`; empty/degraded states: the reader's `_empty()`; stored prose: the reader's `markdown()`.
   - Single-select dropdowns use the shared searchable single-select runtime (`controls_js()`).

5. **Honest provenance and states.**
   - Keep unit, period, basis, staleness, and cite links attached to financial figures.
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

1. **Inspect first:** Look at the affected page and its nearest sibling page before editing so spacing, borders, and controls match.
2. **Edit cleanly:** Prefer changing shared tokens/controls once over patching individual pages. Remove dead CSS and redundant wrappers during your pass.
3. **Verify in a browser:** Start the reader on an explicit scratch database (`python -m kernel serve --db <scratch db> --since <YYYY-MM-DD>`, loopback port 7431; never the checkout's `data/portfolio.db`) and inspect the affected route (`/`, `/c/<TICKER>`, `/s/<token>`, `/r/<id>`, `/p`, `/risk`, `/j`, `/a`, `/dcf/assumptions`) at **desktop (~1280–1440px)** and **narrow (~375–768px)** widths:
   - Do box edges and grid columns align cleanly with zero unintended horizontal overflow?
   - Are fonts, borders, radii, accents, and contrast consistent with neighboring views?
   - Do interactive states (hover, focus, empty, loading, error, overlays) behave cleanly with a clean console?
4. **Run targeted checks:** `PYTHONPATH=src python -m pytest -q src/kernel/tests/test_reader.py src/kernel/tests/test_reader_parity.py` (add `src/kernel/tests/test_risk_sections.py` for the risk page). The kernel has no golden-file gate.
