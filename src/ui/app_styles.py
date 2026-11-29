"""Consolidated application and panel stylesheets.

Single home for non-report UI styles (Work OS shell, dashboard/cockpit,
portfolio/risk, research/explore/ledger, operations, and analysis panels).
Shared tokens live in ``src/ui/tokens.py``, shared ``.k-*`` controls in
``src/ui/controls.py``, and source chips in ``src/ui/source_chip.py``.
"""

from __future__ import annotations

from ui.controls import controls_css
from ui.source_chip import SOURCE_CHIP_CSS
from ui.tokens import palette_css

# Panel primitives every embedded panel assumes from its host (KPI strip,
# sub-heading, command hint). The legacy dashboard and the Work OS shell both
# compose this one block so a panel renders the same in either host.
PANEL_PRIMITIVES_CSS = r"""
.cli-hint { font-family: var(--mono); font-size: var(--fs-caption); padding: var(--sp-3) var(--sp-3); background: var(--paper); border-radius: var(--radius); color: var(--fg-soft); overflow-x: auto; margin: var(--sp-2) 0 0; }
.panel-h3 { font-size: var(--fs-title); margin: var(--sp-5) 0 var(--sp-2); font-weight: 600; color: var(--fg); }
.kpi-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: var(--sp-2); margin: var(--sp-2) 0 var(--sp-3); }
.kpi-card { background: var(--paper); border-radius: var(--radius); padding: var(--sp-3) var(--sp-3); text-align: center; }
.kpi-card.tone-good { border-left: 3px solid var(--ok); }
.kpi-card.tone-warn { border-left: 3px solid var(--warn); }
.kpi-card.tone-bad { border-left: 3px solid var(--bad); }
.kpi-card.tone-muted { border-left: 3px solid var(--muted); }
.kpi-label { font-size: var(--fs-caption); color: var(--muted); letter-spacing: 0.06em; text-transform: uppercase; }
.kpi-value { font-size: var(--fs-display); font-weight: 600; margin: var(--sp-1) 0; color: var(--fg); font-variant-numeric: tabular-nums; }
.kpi-sub { font-size: var(--fs-caption); color: var(--muted); font-family: var(--sans); }
"""

# ===========================================================================
# Work OS shell, overlays, copilot, and ticker command center
# ===========================================================================

WORK_OS_CSS = (
    """
html { scrollbar-gutter: stable; }
html, body { min-height: 100dvh; }
body { padding-bottom: env(safe-area-inset-bottom); }
.work-os-threshold-note-title { font-weight:600; font-size:var(--fs-title); }
.work-os-threshold-note-body { font-size:var(--fs-body); color:var(--fg-soft); }
.work-os-portfolio-topline { display:grid; grid-template-columns:minmax(0, 0.75fr) minmax(0, 2.25fr); gap:var(--sp-3); align-items:stretch; }
.work-os-nav-card { min-inline-size:0; }
.work-os-nav-card-body { padding:var(--sp-3); display:grid; align-content:center; }
.work-os-allocation-list { display:grid; gap:var(--sp-half); margin-block-start:var(--sp-2); padding-block-start:var(--sp-2); border-block-start:1px solid var(--hairline); }
.work-os-allocation-row { margin:0; }
.work-os-actions-rail { min-inline-size:0; }
.work-os-action-queue { display:grid; gap:var(--sp-1); }
.work-os-action-card { padding:var(--sp-1) var(--sp-2); overflow:hidden; }
.work-os-action-row { display:grid; grid-template-columns:minmax(0, 1fr) auto; align-items:center; gap:var(--sp-2); }
.work-os-action-copy { min-inline-size:0; }
.work-os-action-copy .research-actions { margin-block-start:var(--sp-1); }
.work-os-sort-button { inline-size:100%; justify-content:space-between; white-space:nowrap; }
/* Sort controls read as ledger column labels, not boxed buttons. */
.work-os-portfolio-table th .work-os-sort-button { padding-inline:0; border-color:transparent; background:transparent; color:var(--muted); text-transform:uppercase; letter-spacing:0.08em; }
.work-os-portfolio-table th .work-os-sort-button:hover { color:var(--fg); background:transparent; border-color:transparent; }
.work-os-portfolio-table th[aria-sort="none"] .work-os-sort-button > span[aria-hidden="true"] { opacity:0.35; }
.work-os-portfolio-table th[aria-sort="ascending"] .work-os-sort-button, .work-os-portfolio-table th[aria-sort="descending"] .work-os-sort-button { color:var(--accent); }
.work-os-threshold-link { display:inline-block; margin-block-start:var(--sp-1); color:var(--fg-soft); }
.work-os-evaluation-controls { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:var(--sp-2); margin-block-end:var(--sp-2); }
.work-os-evaluation-chips { display:flex; flex-wrap:wrap; align-items:center; gap:var(--sp-1); }
.work-os-evaluation-selects { display:flex; align-items:center; gap:var(--sp-2); }
.work-os-eval-notice { margin-block-end:var(--sp-1); color:var(--muted); font-size:var(--fs-caption); }
.work-os-evaluation-list { display:grid; grid-template-columns:minmax(0, 1fr) auto auto auto; gap:var(--sp-2) var(--sp-3); }
.work-os-evaluation-thread { display:grid; grid-template-columns:subgrid; grid-column:1 / -1; align-items:center; }
.work-os-evaluation-copy { display:grid; grid-template-columns:subgrid; grid-template-rows:auto auto; grid-column:1 / 4; align-items:center; row-gap:var(--sp-1); min-inline-size:0; }
.work-os-evaluation-title { grid-column:1; grid-row:1; min-inline-size:0; }
.work-os-evaluation-kind { grid-column:2; grid-row:1 / -1; align-self:center; }
.work-os-evaluation-readiness { grid-column:3; grid-row:1 / -1; align-self:center; }
.work-os-evaluation-meta { grid-column:1; grid-row:2; }
.work-os-evaluation-actions { grid-column:4; }
.work-os-section { display: flex; flex-direction: column; gap: var(--sp-2); }
.work-os-stat-head { padding: var(--sp-3); border-bottom: 1px solid var(--hairline); }
.k-stat-cell[data-work-os-stat-key] { position: relative; display: block; min-block-size: calc(var(--touch-target-size) + var(--sp-4)); color: inherit; text-decoration: none; }
a.k-stat-cell[data-work-os-stat-key] { cursor: pointer; }
a.k-stat-cell[data-work-os-stat-key]:hover { color: var(--fg); background: var(--paper); }
.k-stat-cell[data-work-os-stat-key]:focus-visible { z-index: 1; outline: 1px solid var(--accent); outline-offset: calc(1px * -1); }
.k-stat-cell[data-work-os-stat-key] .stat-subtext { min-block-size: calc(var(--fs-caption) * 2); }
.ts-add-row { margin-top:var(--sp-3); display:flex; gap:var(--sp-2); align-items:center; flex-wrap:wrap; }
.ts-add-ticker { inline-size:calc(240px / 2); }
.ts-add-label { font-size:var(--fs-body); }
.ts-add-note { font-size:var(--fs-caption); }
.k-scrim { position: fixed; inset: 0; background: var(--scrim); z-index: 250; }
.k-scrim[hidden], .drawer-scrim { display: none !important; }
.work-os-live-status { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip: rect(0 0 0 0); }
.work-os-report-frame { width: 100%; min-height: calc(100dvh - var(--header-height) - var(--sp-6)); border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
.work-os-report-host { display: block; min-height: 100%; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); overflow: hidden; }
.work-os-reader { position: fixed; inset: 0; inset-inline-start: var(--sidebar-width); z-index: var(--z-scrim); display: flex; flex-direction: column; min-height: 0; background: var(--bg); overflow: hidden; }
body[data-work-os-sidebar-collapsed="true"] .work-os-reader { inset-inline-start: var(--sidebar-collapsed-width); }
.work-os-reader[hidden], .work-os-reader-sections[hidden], .work-os-reader-group-sections[hidden] { display: none !important; }
.work-os-reader-header { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center; gap: var(--sp-2) var(--sp-3); padding: var(--sp-3) var(--sp-4) 0; background: var(--bg); flex-shrink: 0; }
.work-os-reader-masthead { min-width: 0; overflow-wrap: anywhere; display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.work-os-reader-masthead > h2 { font-size: var(--fs-display); }
.work-os-reader-actions { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.work-os-reader-toolbar { grid-column: 1 / -1; display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; padding-block: var(--sp-3); border-top: 1px solid var(--border); border-bottom: 1px solid var(--border); }
.work-os-reader-toolbar > .work-os-reader-disclosure { margin-inline-start: auto; }
.work-os-reader-disclosure { position: relative; }
.work-os-reader-disclosure > summary { list-style: none; color: var(--muted); cursor: pointer; }
.work-os-reader-disclosure > summary::-webkit-details-marker { display: none; }
.work-os-reader-context { position: absolute; inset-inline-end: 0; inset-block-start: 100%; z-index: var(--z-drawer); width: min(var(--drawer-width), calc(100vw - var(--sidebar-collapsed-width) - var(--sp-6))); max-height: 70dvh; overflow: auto; box-shadow: var(--shadow-pop); }
.work-os-reader-context > p { margin-block: 0 var(--sp-3); }
.work-os-reader-context > details { margin-block-start: var(--sp-3); }
.work-os-reader-decision { display: grid; grid-template-columns: 1fr; gap: var(--sp-3); }
.work-os-reader-layout { display: grid; grid-template-columns: var(--sidebar-width) minmax(0, 1fr); flex: 1 1 auto; min-height: 0; inline-size: 100%; overflow: hidden; }
.work-os-reader.is-sections-collapsed .work-os-reader-layout { grid-template-columns: var(--icon-button-size) minmax(0, 1fr); }
.work-os-reader.is-sections-collapsed .work-os-reader-body { grid-column: 2; }
.work-os-reader-sections { display: flex; flex-direction: column; gap: var(--sp-1); min-height: 0; overflow-y: auto; border: 0; border-radius: 0; border-inline-end: 1px solid var(--border); padding: var(--sp-3); background: transparent; }
.work-os-reader-sections:empty { display: none; }
.work-os-rail-toggle svg { width: var(--icon-size); height: var(--icon-size); flex: none; }
.work-os-rail-toggle[aria-expanded="true"] svg { transform: rotate(180deg); }
.app-sidebar.is-collapsed .sidebar-brand { flex-direction: column; gap: var(--sp-2); }
.app-sidebar.is-collapsed .sidebar-collapse-toggle { margin: 0; }
.work-os-reader-group { display: flex; flex-direction: column; gap: var(--sp-1); }
.work-os-reader-group-button { inline-size: 100%; justify-content: flex-start; }
.work-os-reader-group-sections { display: flex; flex-direction: column; gap: var(--sp-half); padding-inline-start: var(--sp-3); }
.work-os-reader-section-button { inline-size: 100%; justify-content: flex-start; }
.work-os-reader-body { flex: 1 1 auto; min-height: 0; min-width: 0; overflow: auto; }
.work-os-detail-page { position: fixed; inset: 0; z-index: var(--z-modal); display: flex; flex-direction: column; gap: var(--sp-3); min-height: 0; padding: var(--sp-4); background: var(--bg); overflow: hidden; }
.work-os-detail-page[hidden] { display: none !important; }
.work-os-detail-page-header { position: sticky; inset-block-start: 0; display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center; gap: var(--sp-3); padding-bottom: var(--sp-3); border-bottom: 1px solid var(--border); background: var(--bg); }
.work-os-detail-page-title { min-width: 0; overflow-wrap: anywhere; }
.work-os-detail-page-body { flex: 1 1 auto; min-height: 0; overflow: auto; max-inline-size: var(--main-max-width); inline-size: 100%; margin-inline: auto; }
.work-os-company-desk { display: flex; flex-direction: column; gap: var(--sp-3); min-height: 0; }
.work-os-company-toolbar { display: flex; justify-content: space-between; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.work-os-company-picker { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.company-identity-switcher { position: relative; min-width: 0; border-radius: var(--radius); }
.company-identity-row { display: flex; align-items: center; gap: var(--sp-2); min-block-size: var(--touch-target-size); }
.company-picker-trigger { opacity: 1; transform: none; transition: opacity var(--transition), transform var(--transition); }
.company-identity-switcher:hover .company-picker-trigger, .company-identity-switcher:focus-within .company-picker-trigger { opacity: 1; transform: translateX(0); }
.company-picker-popover { position: absolute; inset-block-start: calc(100% + var(--sp-1)); inset-inline-start: 0; z-index: 220; inline-size: 280px; max-inline-size: calc(100vw - var(--sp-6)); box-shadow: var(--shadow-pop); }
.company-picker-popover[hidden] { display: none !important; }
.company-picker-popover input[type="search"] { inline-size: 100%; min-inline-size: 0; box-sizing: border-box; min-block-size: var(--touch-target-size); }
.company-picker-list { max-block-size: 240px; overflow-y: auto; }
.company-picker-list [role="option"] { display: flex; align-items: baseline; justify-content: space-between; gap: var(--sp-3); }
.company-picker-list [aria-selected="true"] { background: var(--paper); color: var(--accent); }
.sidebar-home { min-block-size: var(--icon-button-size); }
.work-os-action-copy { display: flex; align-items: center; gap: var(--sp-3); flex: 1; }
.research-screen { display: flex; flex-direction: column; gap: var(--sp-3); min-height: 0; }
.research-toolbar, .research-actions { display: flex; flex-direction: row; justify-content: space-between; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.research-toolbar.k-card { overflow: visible; }
.research-actions { justify-content: flex-start; }
/* Screen masthead: kicker, title and standfirst over one rule, with the bronze
   mark as a short accent under its left edge (same furniture as .k-doc-mast). */
.screen-view .research-toolbar.k-card { position: relative; align-items: flex-end; padding: 0 0 var(--sp-3); border: 0; border-bottom: 1px solid var(--border); border-radius: 0; background: transparent; }
.screen-view .research-toolbar.k-card::after { content: ""; position: absolute; inset-inline-start: 0; inset-block-end: -1px; inline-size: 72px; border-block-start: 2px solid var(--mark); }
.screen-view .research-toolbar .k-card-title { font-size: var(--fs-display); letter-spacing: -0.02em; line-height: 1.2; }
.screen-view .research-toolbar > div:first-child > .k-card-meta:first-child { color: var(--mark); font-weight: 600; text-transform: uppercase; letter-spacing: 0.12em; }
.screen-view .research-toolbar > div:first-child > .k-card-title ~ .k-card-meta { font-size: var(--fs-body); color: var(--fg-soft); }
/* Embedded panels share one heading scale, caption tone and section rhythm. */
.screen-view .console-sec .panel > h2, .screen-view .console-sec h2.k-toolbar-title { margin: 0 0 var(--sp-2); font-size: var(--fs-title); font-weight: 600; letter-spacing: -0.01em; color: var(--fg); }
.screen-view .console-sec .panel .sub { margin: 0 0 var(--sp-2); max-inline-size: var(--reading-measure); color: var(--fg-soft); font-size: var(--fs-body); }
.screen-view .console-sec .muted { color: var(--muted); overflow-wrap: anywhere; }
.screen-view .console-sec .panel > p { margin: 0 0 var(--sp-2); }
.screen-view .console-sec details > summary { cursor: pointer; color: var(--fg-soft); }
/* Embedded panel tables are ledgers: caption headers, hairline rows, tabular
   numerals. :where() keeps these at element specificity so any panel-owned
   table class still wins. */
:where(.screen-view .console-sec, .screen-view .operations-panel) table { inline-size: 100%; border-collapse: collapse; font-size: var(--fs-body); font-variant-numeric: tabular-nums; }
:where(.screen-view .console-sec, .screen-view .operations-panel) th { padding: var(--sp-2) var(--sp-3); border-block-end: 1px solid var(--border); text-align: start; font-family: var(--sans); font-size: var(--fs-caption); font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); white-space: nowrap; }
:where(.screen-view .console-sec, .screen-view .operations-panel) td { padding: var(--sp-2) var(--sp-3); border-block-end: 1px solid var(--hairline); vertical-align: middle; }
:where(.screen-view .console-sec, .screen-view .operations-panel) :is(th, td):where(.num) { text-align: end; }
:where(.screen-view .console-sec, .screen-view .operations-panel) th.num { font-family: var(--sans); }
:where(.screen-view .console-sec) h2 { margin: 0 0 var(--sp-2); font-size: var(--fs-title); font-weight: 600; letter-spacing: -0.01em; color: var(--fg); }
.screen-view .console-sec .panel + .panel { margin-block-start: var(--sp-4); }
:where(.screen-view .console-sec, .screen-view .operations-panel) h3 { margin: var(--sp-4) 0 var(--sp-2); font-size: var(--fs-body); font-weight: 600; color: var(--fg); }
.screen-view .console-sec .pf-tracker-banner { padding-inline-start: var(--sp-3); }
.portfolio-record-console { display: grid; gap: var(--sp-3); }
.screen-view details.console-sec:not([open]) { gap: 0; }
/* Operations carries its own title; it takes the same masthead rule and mark. */
.screen-view .operations-panel > .k-toolbar { position: relative; padding-block-end: var(--sp-3); border-block-end: 1px solid var(--border); }
.screen-view .operations-panel > .k-toolbar::after { content: ""; position: absolute; inset-inline-start: 0; inset-block-end: -1px; inline-size: 72px; border-block-start: 2px solid var(--mark); }
.screen-view .operations-panel > .k-toolbar .k-card-title { font-size: var(--fs-display); letter-spacing: -0.02em; line-height: 1.2; }
/* A caption above a card title is an uppercase ledger label. */
.screen-view .k-card-heading > div.k-card-meta:first-child:not(:only-child) { font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; }
/* Tabs keep the underline affordance; the kit's boxed quiet button does not apply. */
.research-tabs .research-tab.k-btn { border-color: transparent; border-radius: 0; background: transparent; }
.research-tabs .research-tab.k-btn:hover { color: var(--fg); background: transparent; border-color: transparent; }
#deskThesisRisk .prose { margin-block: var(--sp-2); }
#deskWarnings { overflow-wrap: anywhere; }
#deskThesisRisk ul.research-list { padding: 0; list-style: none; }
.work-os-explore-title { margin:var(--sp-half) 0 0; font-size:var(--fs-title); line-height:1.05; }
.research-decision-band { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
.research-decision-band[data-units="8"] { grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); }
.research-grid { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: var(--sp-3); align-items: start; }
.research-list { display: flex; flex-direction: column; gap: var(--sp-2); margin-top: var(--sp-3); }
.research-question-capture { display: flex; flex-direction: column; gap: var(--sp-1); margin-top: var(--sp-3); }
.research-question-list { list-style: none; margin: 0; padding: 0; }
.research-question { border-top: 1px solid var(--border); padding: var(--sp-2) 0; }
.research-question:first-child { border-top: 0; }
.research-question summary, .research-question-prompts > summary { cursor: pointer; }
.research-question-line { display: inline-flex; width: calc(100% - var(--sp-4)); vertical-align: top; justify-content: space-between; align-items: baseline; gap: var(--sp-3); }
.research-question strong { font-weight: 500; }
.research-question-body { margin-top: var(--sp-2); max-width: 48rem; line-height: 1.5; }
.research-question-prompts > summary { color: var(--muted); font-size: var(--fs-caption); }
.research-question-capture input { flex: 1 1 auto; min-inline-size: min(240px, 100%); }
.is-cited-location { background: color-mix(in srgb, var(--warn) 14%, transparent); }
.research-row { display: flex; justify-content: space-between; align-items: flex-start; gap: var(--sp-3); }
.research-library-list { display: flex; flex-direction: column; gap: var(--sp-2); }
.research-library-row {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center;
  gap: var(--sp-3);
}
.research-library-row-copy { min-inline-size: 0; }
.research-library-row-title { margin: 0 0 var(--sp-2); max-inline-size: 58ch; line-height: 1.18; white-space: normal; overflow-wrap: anywhere; }
.research-library-row-chips { display: flex; align-items: center; gap: var(--sp-1); flex-wrap: wrap; }
.research-library-row-action { justify-self: end; }
#screen-workspace .research-grid.k-grid-split-rail-lg { grid-template-columns: minmax(0, 1fr) 400px; }
.company-desk-approved-grid { max-inline-size: var(--main-max-width); inline-size: 100%; margin-inline: auto; }
.company-desk-topline { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: var(--sp-3); overflow: visible; }
.company-desk-actions { display: flex; align-items: center; justify-content: flex-end; gap: var(--sp-2); flex-wrap: wrap; }
.company-desk-facts { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); grid-column: 1 / -1; border-block-start: 1px solid var(--hairline); }
.company-desk-facts .k-stat-cell + .k-stat-cell { border-inline-start: 1px solid var(--hairline); }
.company-desk-decision-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-3); margin-block-end: var(--sp-3); }
.company-desk-decision-grid > div { min-inline-size: 0; }
.company-desk-tracking-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--sp-2); }
.tracking-band { display: flex; flex-direction: column; gap: var(--sp-1); min-inline-size: 0; border-block-start: calc(1px * 2) solid var(--border); }
.tracking-band-buy, .tracking-band-add { border-block-start-color: var(--ok); }
.tracking-band-hold { border-block-start-color: var(--border-2); }
.tracking-band-trim { border-block-start-color: var(--warn); }
.company-desk-tracking-note { grid-column: 1 / -1; }
.company-desk-summary-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-3); align-items: start; }
.research-tabs { display: flex; gap: var(--sp-1); overflow-x: auto; border-block-end: 1px solid var(--hairline); margin-block-end: var(--sp-3); }
.research-tab { flex: 0 0 auto; }
.research-tab[aria-selected="true"] { color: var(--accent); box-shadow: inset 0 calc(1px * -2) 0 var(--accent); }
@media (hover: none) { .company-picker-trigger { min-block-size: var(--touch-target-size); opacity: 1; transform: none; } }
@media (max-width: 47.5rem) {
  body { display: flex; min-width: 0; }
  .app-sidebar, .app-sidebar.is-collapsed { position: sticky; inset-block-start: 0; z-index: 200; width: var(--sidebar-collapsed-width); min-width: var(--sidebar-collapsed-width); height: 100dvh; min-height: 0; padding: var(--sp-2); overflow-x: hidden; overflow-y: auto; border-right: 1px solid var(--border); border-bottom: 0; }
  .app-sidebar > div:first-child { display: flex; flex-direction: column; align-items: stretch; gap: var(--sp-1); width: 100%; }
  .sidebar-brand { align-items: center; padding: var(--sp-2) 0; margin: 0; }
  .nav-layer-title, .sidebar-cmd-text, .nav-text { display: none !important; }
  .app-sidebar:not(.is-collapsed) { position: fixed; inset: 0 auto 0 0; width: var(--sidebar-width); min-width: var(--sidebar-width); z-index: var(--z-modal); padding: var(--sp-3); background: var(--surface); }
  .app-sidebar:not(.is-collapsed) .nav-text, .app-sidebar:not(.is-collapsed) .nav-layer-title, .app-sidebar:not(.is-collapsed) .sidebar-logo { display: block !important; }
  .app-sidebar:not(.is-collapsed) .nav-item { justify-content: flex-start; }
  body[data-work-os-sidebar-collapsed="false"] .app-main { margin-inline-start: var(--sidebar-collapsed-width); }
  .sidebar-home { width: 100%; min-block-size: var(--touch-target-size); min-inline-size: var(--touch-target-size); justify-content: center; padding: var(--sp-2); }
  .sidebar-logo { display: none; }
  .sidebar-cmd, .app-sidebar .nav-item, .app-sidebar.is-collapsed .nav-item { flex: 0 0 auto; justify-content: center; min-block-size: var(--touch-target-size); min-inline-size: var(--touch-target-size); width: 100%; margin: 0; padding: var(--sp-2); }
  .app-sidebar .nav-item::after { display: none; }
  .app-main { width: 100%; min-width: 0; padding-bottom: calc(var(--sp-4) + env(safe-area-inset-bottom)); }
  .app-header { padding-inline: var(--sp-3); }
  .main-content { width: 100%; min-width: 0; padding: var(--sp-3); }
  .screen-view, .k-card { min-width: 0; }
  .matrix-table { display: block; max-width: 100%; overflow-x: auto; }
  .work-os-portfolio-topline { grid-template-columns:minmax(0, 1fr); }
  .work-os-action-row { grid-template-columns:minmax(0, 1fr); align-items:stretch; }
  .work-os-evaluation-list { grid-template-columns:minmax(0, 1fr); }
  .work-os-evaluation-thread { grid-template-columns:minmax(0, 1fr); grid-column:1; align-items:stretch; gap:var(--sp-2); }
  .work-os-evaluation-copy { grid-template-columns:minmax(0, 1fr) auto; grid-column:1; column-gap:var(--sp-2); }
  .work-os-evaluation-title { grid-column:1; grid-row:1; }
  .work-os-evaluation-kind { grid-column:2; grid-row:1; justify-self:end; }
  .work-os-evaluation-readiness { grid-column:2; grid-row:2; justify-self:end; }
  .work-os-evaluation-meta { grid-column:1; grid-row:2; }
  .work-os-evaluation-actions { grid-column:1; }
  .k-action-row { flex-wrap: wrap; gap: var(--sp-2); }
  .screen-view [style*="grid-template-columns"] { grid-template-columns: 1fr !important; }
  .research-decision-band, .research-grid, .work-os-reader-decision, .company-desk-topline, .company-desk-facts, .company-desk-decision-grid, .company-desk-tracking-grid, .company-desk-summary-grid { grid-template-columns: 1fr; }
  .research-library-row { grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: var(--sp-2) var(--sp-3); padding: var(--sp-2) var(--sp-3); }
  .research-library-row-copy { display: contents; }
  .research-library-row-title { grid-column: 1; grid-row: 1; margin: 0; }
  .research-library-row-chips { grid-column: 1 / -1; grid-row: 2; }
  .research-library-row-action { grid-column: 2; grid-row: 1; justify-self: end; min-block-size: var(--touch-target-size); }
  .research-decision-band .k-stat-cell, .work-os-reader-decision .k-stat-cell { border-inline-start: 0; border-block-start: 1px solid var(--hairline); }
  .research-decision-band .k-stat-cell:first-child, .work-os-reader-decision .k-stat-cell:first-child { border-block-start: 0; }
  .company-desk-actions { justify-content: flex-start; }
  .company-desk-facts .k-stat-cell + .k-stat-cell { border-inline-start: 0; border-block-start: 1px solid var(--hairline); }
  .company-desk-tracking-note { grid-column: auto; }
  .research-tab { min-block-size: var(--touch-target-size); }
  #screen-workspace .k-grid-split-rail-lg, #screen-execution-queue .k-grid-split-rail { display: block; }
  #screen-brief-library .research-toolbar { align-items: stretch; }
  .research-toolbar { flex-direction: column; align-items: stretch; }
  #screen-brief-library .research-actions { display: grid; grid-template-columns: auto minmax(0, 1fr); inline-size: 100%; }
  #screen-brief-library .research-actions .k-select { min-width: 0; inline-size: 100%; }
  .research-actions .k-chip, .research-actions .k-btn { min-block-size: var(--touch-target-size); }
  .work-os-reader { inset-inline-start: var(--sidebar-collapsed-width); }
  .work-os-reader-header { grid-template-columns: auto minmax(0, 1fr); padding-inline: var(--sp-3); }
  .work-os-reader-header > .work-os-reader-actions:nth-child(3) { grid-column: 1 / -1; }
  .work-os-reader-toolbar { gap: var(--sp-2); }
  .work-os-reader-toolbar > .work-os-reader-disclosure { margin-inline-start: 0; }
  .work-os-reader-context { position: fixed; inset: auto var(--sp-3) auto calc(var(--sidebar-collapsed-width) + var(--sp-3)); width: auto; }
  .work-os-detail-page { padding: var(--sp-3); }
  .work-os-detail-page-header { grid-template-columns: auto minmax(0, 1fr); }
  .work-os-detail-page-header .work-os-detail-page-close { grid-column: 1 / -1; justify-self: start; min-block-size: var(--touch-target-size); }
  .work-os-reader-layout, .work-os-reader.is-sections-collapsed .work-os-reader-layout { display: block; overflow: auto; }
  .work-os-reader-sections { display: flex; flex-direction: row; max-block-size: none; overflow-x: auto; overflow-y: visible; margin-block-end: var(--sp-3); }
  .work-os-reader-group { flex: 0 0 auto; }
  .work-os-reader-group-button, .work-os-reader-section-button { min-block-size: var(--touch-target-size); }
  .work-os-reader-body { overflow: visible; }
  .company-picker-trigger { min-block-size: var(--touch-target-size); opacity: 1; transform: none; }
  .company-picker-popover { position: fixed; inset: var(--sp-6) var(--sp-3) auto;
    inline-size: auto; max-inline-size: none; max-block-size: calc(100vh - var(--sp-6) - var(--sp-6));
    overflow-y: auto; }
  .drill-drawer { width: 100%; max-width: 100%; border-radius: 0; }
  input, select, textarea { font-size: var(--mobile-control-font-size) !important; }
}
.drill-drawer[hidden] { display: none !important; }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation-duration: 0s !important; transition-duration: 0s !important; scroll-behavior: auto !important; } }

"""
    + PANEL_PRIMITIVES_CSS
)

CC_ACTION_CSS = """
.cc-act-leave { transition: opacity var(--transition), transform var(--transition); opacity: 0; transform: translateY(-2px); pointer-events: none; }
.cc-act-collapse { transition: height var(--transition), margin var(--transition), padding var(--transition), border-width var(--transition); height: 0 !important; min-height: 0 !important; margin: 0 !important; padding: 0 !important; border-width: 0 !important; overflow: hidden !important; }
@media (prefers-reduced-motion: reduce) { .cc-act-leave, .cc-act-collapse { transition-duration: 0.01ms; } }
"""

CC_OVERLAY_CSS = """
.cc-anim-out { transition: opacity var(--transition), transform var(--transition); opacity: 0; pointer-events: none; }
.cc-anim-out.cc-m-rise { transform: translateY(var(--sp-2)); }
.cc-anim-out.cc-m-slide-right { transform: translateX(var(--sp-3)); }
.cc-anim-out.cc-m-pop { transform: translateX(-50%) scale(0.985); }
.cc-scrim-out { transition: opacity var(--transition); opacity: 0; pointer-events: none; }
@media (prefers-reduced-motion: reduce) { .cc-anim-out, .cc-scrim-out { transition-duration: 0.01ms; } }
"""

WORK_OS_COPILOT_CSS = """
.work-os-copilot-launcher {
  position: fixed;
  inset-inline-end: calc(var(--sp-4) + env(safe-area-inset-right, 0));
  inset-block-end: calc(var(--sp-4) + env(safe-area-inset-bottom, 0));
  z-index: 230;
  gap: var(--sp-1);
  min-block-size: var(--icon-button-size);
  box-shadow: var(--shadow-pop);
  transition: opacity var(--transition);
}
.work-os-copilot-launcher .k-chip[hidden] { display: none; }
.work-os-copilot-launcher[aria-expanded="true"] { opacity: 0; pointer-events: none; }
.work-os-copilot {
  position: fixed; inset: 0 0 0 var(--sidebar-width); z-index: 240;
  display: grid; grid-template-columns: minmax(0, 0.7fr) minmax(0, 2.3fr);
  min-width: 0; min-height: 0; overflow: hidden;
  background: var(--bg); color: var(--fg);
  border-inline-start: 1px solid var(--border);
}
.work-os-copilot[hidden] { display: none; }
.work-os-copilot[data-mode="fullscreen"] { inset-inline-start: 0; }
.work-os-copilot-history {
  display: flex; flex-direction: column; min-width: 0; min-height: 0;
  overflow: hidden; background: var(--paper);
  border-inline-end: 1px solid var(--border);
}
.work-os-copilot-history-head,
.work-os-copilot-toolbar,
.work-os-copilot-filter-row,
.work-os-copilot-composer-actions,
.work-os-copilot-evidence-head,
.work-os-copilot-proposal-head {
  display: flex; align-items: center; gap: var(--sp-2);
}
.work-os-copilot-history-head,
.work-os-copilot-toolbar,
.work-os-copilot-evidence-head {
  justify-content: space-between; padding: var(--sp-3);
  border-bottom: 1px solid var(--border);
}
.work-os-copilot-history-head .k-btn { flex: 0 0 auto; }
.work-os-copilot-history-search { min-width: 0; flex: 1; }
.work-os-copilot-filter-stack {
  display: flex; flex-direction: column; gap: var(--sp-2); padding: var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--border);
}
.work-os-copilot-filter-row { flex-wrap: wrap; }
.work-os-copilot-filter-row .k-select { min-width: 0; flex: 1; }
.work-os-copilot-filter-context {
  display: grid; grid-template-columns: auto minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center; gap: var(--sp-1);
}
.work-os-copilot-filter-context .k-label { white-space: nowrap; }
.work-os-copilot-filter-context .k-select { width: 100%; }
.work-os-copilot-sessions {
  display: flex; flex-direction: column; gap: var(--sp-1); min-width: 0;
  min-height: 0; overflow-x: hidden; overflow-y: auto; padding: var(--sp-2);
}
.work-os-copilot-session {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: var(--sp-1);
  align-items: center; min-width: 0;
}
.work-os-copilot-session-main { justify-content: flex-start; min-width: 0; text-align: start; }
.work-os-copilot-session-copy { display: flex; flex-direction: column; min-width: 0; }
.work-os-copilot-session-title,
.work-os-copilot-session-meta { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.work-os-copilot-session-title { color: var(--fg); font-size: var(--fs-body); }
.work-os-copilot-session-meta { color: var(--muted); font-size: var(--fs-caption); }
.work-os-copilot-session-actions { display: flex; gap: var(--sp-half); }
.work-os-copilot-main {
  position: relative; display: grid; grid-template-rows: auto minmax(0, 1fr) auto;
  min-width: 0; min-height: 0; overflow: hidden;
}
.work-os-copilot-heading { min-width: 0; flex: 1; }
.work-os-copilot-title { color: var(--fg); font-size: var(--fs-title); font-weight: 600; }
.work-os-copilot-subtitle { color: var(--muted); font-size: var(--fs-caption); }
.work-os-copilot-toolbar-actions { display: flex; gap: var(--sp-1); }
.work-os-copilot-thread {
  display: flex; flex-direction: column; gap: var(--sp-3); min-width: 0;
  min-height: 0; overflow-x: hidden; overflow-y: auto; padding: var(--sp-4);
}
.work-os-copilot-turn { max-width: 100%; min-width: 0; }
.work-os-copilot-turn[data-role="user"] { align-self: flex-end; }
.work-os-copilot-turn[data-role="user"] .k-well { background: var(--accent-soft); }
.stat-subtext[data-tone="bad"] { color: var(--bad); }
.work-os-copilot-turn-copy { color: var(--fg-soft); white-space: pre-wrap; overflow-wrap: anywhere; }
.work-os-copilot-stage { color: var(--muted); font-size: var(--fs-caption); }
.work-os-copilot-fragment { max-width: 100%; overflow-x: auto; }
.work-os-copilot-citations { display: flex; flex-wrap: wrap; gap: var(--sp-1); margin-top: var(--sp-2); }
.work-os-copilot-suggestions { display: flex; flex-wrap: wrap; gap: var(--sp-1); }
.work-os-copilot-composer {
  display: flex; flex-direction: column; gap: var(--sp-2); padding: var(--sp-3) var(--sp-4);
  border-top: 1px solid var(--border); background: var(--paper);
}
.work-os-copilot-composer textarea { width: 100%; min-height: calc(var(--sp-6) + var(--sp-5)); resize: vertical; }
.work-os-copilot-composer-actions { justify-content: space-between; flex-wrap: wrap; }
.work-os-copilot-context { display: flex; align-items: center; gap: var(--sp-1); flex-wrap: wrap; }
.work-os-copilot-evidence {
  position: absolute; inset: 0 0 0 auto; z-index: 1; width: min(100%, calc(var(--sidebar-width) * 2));
  display: grid; grid-template-rows: auto minmax(0, 1fr); min-width: 0; min-height: 0;
  overflow: hidden; background: var(--surface); border-inline-start: 1px solid var(--border);
  box-shadow: var(--shadow-drawer);
}
.work-os-copilot-evidence[hidden] { display: none; }
.work-os-copilot-evidence-body {
  display: flex; flex-direction: column; gap: var(--sp-2); min-width: 0;
  overflow-x: hidden; overflow-y: auto; padding: var(--sp-3);
}
.work-os-copilot-source { display: flex; flex-direction: column; gap: var(--sp-1); }
.work-os-copilot-source-actions { display: flex; flex-wrap: wrap; gap: var(--sp-1); }
.work-os-copilot-proposal { display: flex; flex-direction: column; gap: var(--sp-2); }
.work-os-copilot-proposal-head { justify-content: space-between; flex-wrap: wrap; }
.work-os-copilot-proposal-action { margin-inline-start: auto; }
.work-os-copilot-proposal-actions { margin-inline-start: auto; display: flex; align-items: center; justify-content: flex-end; gap: var(--sp-1); flex-wrap: wrap; }
.work-os-copilot-proposal-status { flex: 1 1 auto; }
.work-os-copilot-proposal [data-proposal-body] { display: flex; flex-direction: column; gap: var(--sp-2); }
.work-os-copilot-proposal-grid {
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: var(--sp-2);
}
.work-os-copilot-proposal-cell { min-width: 0; overflow-wrap: anywhere; }
.work-os-copilot-proposal-kv { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--sp-1) var(--sp-2); }
.work-os-copilot-kpi-changes { display: flex; flex-direction: column; min-width: 0; }
.work-os-copilot-kpi-row {
  display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr) minmax(0, 1fr);
  gap: var(--sp-2); min-width: 0; padding: var(--sp-1) 0;
  border-top: 1px solid var(--border);
}
.work-os-copilot-kpi-row > * { min-width: 0; overflow-wrap: anywhere; }
.work-os-copilot-proposal-error { display: flex; flex-direction: column; gap: var(--sp-1); }
@media (max-width: 47.5rem) {
  .work-os-copilot,
  .work-os-copilot[data-mode="fullscreen"] {
    inset: 0; grid-template-columns: 1fr; grid-template-rows: minmax(0, 0.85fr) minmax(0, 2.15fr);
  }
  .work-os-copilot-history { border-inline-end: 0; border-bottom: 1px solid var(--border); }
  .work-os-copilot-history-head,
  .work-os-copilot-toolbar,
  .work-os-copilot-filter-stack,
  .work-os-copilot-thread,
  .work-os-copilot-composer { padding: var(--sp-2); }
  .work-os-copilot .k-btn,
  .work-os-copilot .k-chip,
  .work-os-copilot input,
  .work-os-copilot select,
  .work-os-copilot textarea { min-block-size: var(--touch-target-size); }
  .work-os-copilot input,
  .work-os-copilot select,
  .work-os-copilot textarea { font-size: var(--mobile-control-font-size); }
  #workOsCopilotFullscreen { display: none; }
  .work-os-copilot-evidence { width: 100%; }
}
@media (prefers-reduced-motion: reduce) {
  .work-os-copilot, .work-os-copilot * { scroll-behavior: auto; transition: none; animation: none; }
}

"""

TCC_QUICK_NOTE_STYLE = """<style>
.cc-quicknote .qn-row { display: flex; gap: var(--sp-2); align-items: center; margin-bottom: var(--sp-2); }
.cc-quicknote textarea { width: 100%; box-sizing: border-box; resize: vertical; margin-bottom: var(--sp-2); }
.cc-quicknote .qn-ticker { width: 34px; text-transform: uppercase; }
.cc-quicknote .qn-msg, .cc-quicknote .qn-musing-label, .cc-notes-foot { font-size: var(--fs-caption); }
.cc-quicknote .qn-musing-label { display: flex; align-items: center; gap: var(--sp-1); color: var(--muted); cursor: pointer; }
</style>"""

TCC_COMBO_STYLE = """<style>
.cc-combo { position: relative; flex: 1 1 280px; max-width: 340px; min-width: 240px; }
.cc-combo .cc-combo-input { width: 100%; box-sizing: border-box; padding: var(--sp-1) var(--sp-3); font-family: var(--mono); font-weight: 600; letter-spacing: 0.02em; }
.cc-combo .cc-combo-input::placeholder { font-family: var(--sans); font-weight: 400; letter-spacing: normal; }
.cc-combo-name { position: absolute; right: var(--sp-3); top: 50%; transform: translateY(-50%); color: var(--muted); font-size: var(--fs-caption); max-width: 58%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; pointer-events: none; }
.cc-combo:focus-within .cc-combo-name { display: none; }
.cc-combo-list { position: absolute; z-index: 25; top: 100%; left: 0; right: 0; margin: 0; padding: var(--sp-1) 0; list-style: none; max-height: 240px; overflow-y: auto; background: var(--surface); border: 1px solid var(--accent); border-top: none; border-radius: 0 0 var(--radius) var(--radius); }
.cc-combo-list[hidden] { display: none; }
.cc-combo .cc-combo-input[aria-expanded="true"] { border-bottom-left-radius: 0; border-bottom-right-radius: 0; }
.cc-combo-list li { display: flex; align-items: baseline; gap: var(--sp-2); padding: var(--sp-1) var(--sp-3); cursor: pointer; font-size: var(--fs-body); }
.cc-combo-list li.sel, .cc-combo-list li:hover { background: var(--paper); }
.cc-combo-tk { font-family: var(--mono); font-weight: 600; color: var(--fg); }
.cc-combo-nm, .cc-combo-none, .cc-holding-hint { color: var(--muted); font-size: var(--fs-caption); }
.cc-combo-nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cc-holding-right { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
</style>"""

TCC_DISCLOSURE_STYLE = """<style>
.disclosure-strip { margin: var(--sp-2) 0; }
.disclosure-head, .disclosure-row-head { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.disclosure-head { justify-content: space-between; }
.disclosure-head h2 { margin: 0; }
.disclosure-rows { display: grid; gap: var(--sp-2); margin-top: var(--sp-2); }
.disclosure-row { display: grid; gap: var(--sp-1); padding-top: var(--sp-2); border-top: 1px solid var(--border); }
.disclosure-row-head strong { margin-right: auto; }
.disclosure-receipt, .disclosure-gate, .disclosure-interpretation p { margin: 0; }
.disclosure-receipt { color: var(--fg); }
</style>"""

TCC_YOU_SAID_STYLE = """<style>
.tcc-yousaid { margin: var(--sp-1) 0 var(--sp-2); font-size: var(--fs-body); }
.tcc-yousaid .ys-line { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--sp-2); }
.tcc-yousaid .k-empty { padding: 0; }
</style>"""

TCC_DRAWER_STYLE = """<style>
.cc-holding-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: var(--sp-3); min-height: var(--touch-target-size); margin-bottom: var(--sp-3); padding-bottom: var(--sp-2); border-bottom: 1px solid var(--border); }
.cc-fdot { cursor: help; margin-left: var(--sp-1); }
a.cc-fdot { text-decoration: none; cursor: pointer; }
.tcc-report-main .cc-report-frame { height: calc(100dvh - 200px); }
.tcc-drawer-scrim { position: fixed; inset: 0; background: var(--scrim); z-index: 34; animation: cc-fade-in var(--transition); }
.tcc-drawer { position: fixed; inset-block: 0; inset-inline-end: 0; width: min(var(--drawer-width), 94vw); background: var(--bg); border-left: 1px solid var(--border); z-index: 35; display: flex; flex-direction: column; box-shadow: var(--shadow-pop); animation: cc-slide-in-right var(--transition); }
.tcc-drawer[hidden], .tcc-drawer-scrim[hidden] { display: none; }
.tcc-drawer-close { background: transparent; border: none; color: var(--muted); font-size: var(--fs-display); cursor: pointer; line-height: 1; padding: var(--sp-half) var(--sp-1); transition: color var(--transition); }
.tcc-drawer-close:hover { color: var(--fg); }
.tcc-drawer-body { overflow-y: auto; padding: var(--sp-3) var(--sp-4) var(--sp-6); }
@keyframes cc-slide-in-right { from { transform: translateX(var(--sp-3)); opacity: 0; } to { transform: none; opacity: 1; } }
@keyframes cc-fade-in { from { opacity: 0; } to { opacity: 1; } }
</style>"""


# ===========================================================================
# Dashboard & cockpit surfaces
# ===========================================================================

BASE_CSS = (
    "\n/* Shared palette (single source: src/ui/tokens.py) + local layout tokens. */\n"
    + palette_css("paper")
    + controls_css("paper")
    + r"""
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--fg); }
body { font-family: var(--sans); font-size: var(--fs-body); line-height: 1.55; }

a { color: var(--accent); text-decoration: none; transition: color var(--transition); }
a:hover { text-decoration: underline; }
button { transition: color var(--transition), border-color var(--transition),
  background var(--transition); }

.muted { color: var(--muted); }
.mono { font-family: var(--mono); font-size: var(--fs-caption); }
.num { font-variant-numeric: tabular-nums; }

.l1-shell {
  max-width: 1180px;
  margin: 0 auto;
  padding: var(--sp-4) var(--sp-5) 40px var(--sp-5);
}

/* Header */
.l1-header { padding-bottom: var(--sp-4); border-bottom: 1px solid var(--hairline); margin-bottom: var(--sp-5); }
.l1-header h1 { margin: 0 0 4px 0; font-size: var(--fs-display); font-weight: 600; letter-spacing: -0.01em; }
.l1-header .l1-subtitle { color: var(--muted); font-size: var(--fs-body); }

/* Section */
.dash-section { margin-bottom: var(--sp-5); }

/* Active-filter chips — feed only. Only the constraints actually narrowing the
   view render here, each a removable chip linking back to the unfiltered feed
   (no "ALL · ALL" band when nothing is filtered). The chip itself is the shared
   kit (.k-chip + .k-chip-btn, controls.py), emitted by src/dashboard/feed.py;
   only the layout row + the mono value treatment stay local. */
.dash-filters { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.dash-filters .filter-value { font-family: var(--mono); }

/* Alert cards compose the canonical .k-card + .k-card-stack geometry; this
   namespace preserves the inbox JS hook and adds page-flow layout only. */
.alert-card { margin-bottom: var(--sp-3); }
.alert-card-head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2); }
/* Alert-card identity marks ride the shared kit (controls.py), emitted by
   src/dashboard/_card.py: the ticker is a .k-tick-sym (mono 600, no box), the
   trigger a .k-chip, the status a .k-pill + tone. Only timestamp layout is local. */
.fired-at { color: var(--muted); font-family: var(--mono); font-size: var(--fs-caption); margin-left: auto; }

.alert-memo {
  margin: 0;
  padding: 10px 12px;
  background: var(--paper);
  border-left: 3px solid var(--border-2);
  border-radius: 0 var(--radius) var(--radius) 0;
  font-size: var(--fs-body);
  color: var(--fg-soft);
}
.alert-memo-pending { color: var(--muted); }

/* Queued actions */
.queued-actions { margin: 0; }
.queued-actions h4 { font-size: var(--fs-caption); font-weight: 600; margin: 0 0 6px 0; color: var(--muted); letter-spacing: 0.05em; text-transform: uppercase; }
.queued-action {
  display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-start;
  padding: 8px 10px;
  background: var(--paper);
  border-radius: var(--radius);
  margin-bottom: 6px;
}
.qa-body { flex: 1; min-width: 200px; color: var(--fg-soft); font-size: var(--fs-body); }
/* approve/dismiss are kit buttons (.k-btn .k-btn-sm) — no local link skin. */
.qa-actions {
  display: flex; gap: 6px; align-items: center;
  font-size: var(--fs-caption);
}
.qa-status-applied { color: var(--ok); }
.qa-status-cancelled { color: var(--muted); }

/* Evidence drawer */
.evidence-drawer {
  margin: 0;
  background: var(--paper);
  border-radius: var(--radius);
}
.evidence-drawer > summary {
  cursor: pointer;
  padding: 8px 12px;
  color: var(--muted);
  font-size: var(--fs-caption); font-weight: 600;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  user-select: none;
  transition: color var(--transition);
}
.evidence-drawer > summary:hover { color: var(--fg-soft); }
.evidence-drawer[open] > summary { border-bottom: 1px solid var(--hairline); }
.evidence-body { padding: 10px 12px; }
.evidence-section { margin-bottom: 10px; }
.evidence-section:last-child { margin-bottom: 0; }
.evidence-section-title {
  font-size: var(--fs-caption);
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
  margin-bottom: 4px;
}
.evidence-summary-text { color: var(--fg-soft); font-size: var(--fs-body); }
/* P4.4 — the owner's open notes attached to the alert's evidence. */
.evidence-notes-list { list-style: none; margin: 0; padding: 0; }
.evidence-notes-list li { padding: 3px 0; font-size: var(--fs-body); color: var(--fg-soft); }
/* evidence-note-kind → the shared .k-chip (controls.py); emitted by
   src/dashboard/evidence_drawer.py. The report's .oi-kind is its own (the §2
   report-category exception) and lives in workspace_styles.py. */
.evidence-malformed {
  padding: 10px;
  background: color-mix(in srgb, var(--bad) 12%, transparent);
  border: 1px solid var(--bad);
  border-radius: var(--radius);
  color: var(--bad);
  margin-bottom: 10px;
}
.evidence-citations-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--fs-body);
  font-variant-numeric: tabular-nums;
}
.evidence-citations-table th {
  text-align: left;
  padding: 4px 8px 4px 0;
  color: var(--muted);
  font-weight: 600;
  font-size: var(--fs-caption);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  border-bottom: 1px solid var(--hairline);
}
.evidence-citations-table td {
  padding: 6px 8px 6px 0;
  vertical-align: top;
  border-bottom: 1px solid var(--hairline);
}
.evidence-citations-table tr:last-child td { border-bottom: none; }
.cite-kind { color: var(--fg-soft); white-space: nowrap; }
.cite-locator { color: var(--muted); word-break: break-all; }
.cite-excerpt { color: var(--fg-soft); }
.cite-prov { color: var(--muted); font-family: var(--mono); font-size: var(--fs-caption); white-space: nowrap; }
.prov-source { color: var(--fg-soft); }
.prov-fetched { color: var(--muted); }
.evidence-raw { margin-top: 4px; }
.evidence-raw > summary {
  cursor: pointer;
  color: var(--muted);
  font-size: var(--fs-caption); font-weight: 600;
  letter-spacing: 0.05em;
}
.evidence-raw-pre {
  margin: 6px 0 0 0;
  padding: 8px 10px;
  background: var(--bg);
  border-radius: var(--radius);
  font-family: var(--mono); font-size: var(--fs-caption);
  color: var(--fg-soft);
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 320px;
  overflow: auto;
}

.empty-state {
  padding: 20px;
  text-align: center;
  background: var(--paper);
  border: 1px dashed var(--border);
  border-radius: var(--radius);
  color: var(--muted);
  font-size: var(--fs-body);
}

.l1-footer {
  margin-top: 32px;
  padding-top: 14px;
  border-top: 1px solid var(--hairline);
  display: flex;
  justify-content: space-between;
  align-items: center;
  color: var(--muted);
  font-size: var(--fs-caption);
  letter-spacing: 0.04em;
}
"""
)

# The remaining dashboard surfaces deliberately consume these same semantic
# classes.  Keeping their visual rules here makes fragment renders (feed,
# cockpit, analytical export, and action panels) share one layout vocabulary.
INBOX_CSS = r"""
.ix-stream { display: flex; flex-direction: column; gap: var(--sp-2); }
.ix-card { border-radius: var(--radius); background: var(--surface); padding: 9px 12px; }
.ix-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--sp-1) var(--sp-2); min-width: 0; }
.ix-ticker { font-family: var(--mono); font-weight: 600; font-size: var(--fs-caption); color: var(--fg); text-decoration: none; }
.ix-ticker:hover { color: var(--accent); }
.ix-when { margin-left: auto; color: var(--muted); font-size: var(--fs-caption); font-family: var(--mono); white-space: nowrap; }
.ix-body { margin-top: var(--sp-1); font-size: var(--fs-body); line-height: 1.45; color: var(--fg); display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
.ix-compact .ix-body { -webkit-line-clamp: 2; }
.ix-card:hover .ix-body { -webkit-line-clamp: unset; }
.ix-foot { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--sp-4); margin-top: var(--sp-2); }
.ix-foot a { font-size: var(--fs-caption); text-decoration: none; }
.ix-foot-act { color: var(--accent); }
.ix-foot-act:hover { text-decoration: underline; }
.ix-foot-dismiss { color: var(--muted); }
.ix-foot-dismiss:hover { color: var(--bad); text-decoration: none; }
.ix-foot-link { color: var(--muted); }
.ix-foot-link:hover { color: var(--accent); }
.ix-memo-acts { display: flex; gap: var(--sp-2); margin-top: var(--sp-2); }
.ix-action-form { display: inline-flex; margin: 0; }
.ix-memo-open { text-decoration: none; }
.ix-note-dismiss:hover { color: var(--bad); border-color: var(--bad); }
.ix-empty { color: var(--muted); font-size: var(--fs-body); padding: var(--sp-4) var(--sp-1); }
.ix-degraded { color: var(--fg); font-size: var(--fs-body); padding: var(--sp-3) var(--sp-4); border: 1px solid var(--bad); border-radius: var(--radius); background: color-mix(in srgb, var(--bad) 8%, transparent); }
.ix-degraded-why { color: var(--muted); font-size: var(--fs-caption); border-bottom: 1px dotted var(--border-2); cursor: help; }
.ix-more { color: var(--muted); font-size: var(--fs-caption); padding: var(--sp-3) var(--sp-1) var(--sp-1); border-top: 1px solid var(--border-2); margin-top: var(--sp-2); }
.ix-quick { margin-left: auto; display: inline-flex; gap: var(--sp-1); visibility: hidden; }
.ix-card:hover .ix-quick, .ix-card:focus-within .ix-quick { visibility: visible; }
@media (hover: none), (max-width: 47.5rem) {
  .ix-quick { visibility: visible; }
  .ix-act { min-width: 44px; min-height: 44px; }
}
.ix-quick ~ .ix-when { margin-left: 0; }
.ix-act-approve:hover { color: var(--ok); border-color: var(--ok); }
.ix-act-dismiss:hover { color: var(--bad); border-color: var(--bad); }
.ix-act[disabled] { opacity: 0.5; cursor: default; }
.ix-new { box-shadow: inset 2px 0 0 var(--accent); }
.ix-sev-bad { box-shadow: inset 2px 0 0 var(--bad); }
.ix-badge { display: inline-block; min-width: 14px; text-align: center; margin-left: var(--sp-1); padding: 1px var(--sp-1); border-radius: var(--radius-full); background: var(--accent); color: var(--accent-contrast); font-family: var(--mono); font-size: var(--fs-caption); font-weight: 600; line-height: 1.4; vertical-align: 2px; }
.ix-badge[hidden] { display: none; }
.ix-cats { display: flex; flex-wrap: wrap; gap: var(--sp-2); margin: 0 0 var(--sp-2); }
.ix-cat span { opacity: 0.7; margin-left: var(--sp-1); }
.ix-hide { display: none !important; }
.ix-kind[title] { cursor: help; }
""".strip()

UPCOMING_CSS = r"""
.up-strip { margin-bottom: var(--sp-2); }
.up-strip-head { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: var(--sp-1); }
.up-strip-sub { font-weight: 400; }
.up-strip-list { list-style: none; margin: 0; padding: 0; }
.up-strip-list li { padding: var(--sp-1) 0; font-size: var(--fs-caption); }
.up-tier { display: flex; align-items: baseline; gap: var(--sp-2); padding-top: var(--sp-2); }
.up-tier-label { color: var(--muted); font-size: var(--fs-caption); font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; }
.up-tier-n { color: var(--muted); font-family: var(--mono); font-size: var(--fs-caption); }
.up-row { display: flex; align-items: baseline; gap: var(--sp-2); min-width: 0; }
.up-ticker { font-family: var(--mono); font-weight: 600; color: var(--fg); flex: none; }
.up-est { color: var(--muted); font-size: var(--fs-caption); font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; flex: none; }
.up-date { margin-left: auto; font-family: var(--mono); color: var(--muted); white-space: nowrap; flex: none; }
.up-chips { display: flex; align-items: baseline; gap: var(--sp-2); min-width: 0; overflow: hidden; flex: 1 1 auto; }
.up-prep { flex: none; }
.up-watch-item { display: inline-flex; align-items: baseline; gap: var(--sp-1); background: transparent; border: 0; padding: 0; cursor: pointer; color: var(--muted); font: inherit; font-size: var(--fs-caption); min-width: 0; overflow: hidden; }
.up-watch-item:hover { color: var(--accent); }
.up-watch-item:hover .up-watch-body { text-decoration: underline; }
.up-watch-kind { flex: none; }
.up-watch-body { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 200px; }
.up-watch-more { font-size: var(--fs-caption); color: var(--muted); flex: none; }
""".strip()

ACTIONS_CSS = r"""
.actions-section { margin: 0 0 var(--sp-4); padding: var(--sp-3) var(--sp-4); background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); }
.actions-section h2 { margin: 0 0 var(--sp-1); }
.actions-help { font-size: var(--fs-caption); color: var(--muted); margin: 0 0 var(--sp-3); max-width: 760px; }
.actions-help code { font-family: var(--mono); font-size: var(--fs-caption); }
.actions-form { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
input.ir-ticker { width: 170px; text-transform: uppercase; font-family: var(--mono); }
.ir-quarters-label { font-size: var(--fs-caption); color: var(--muted); display: inline-flex; align-items: center; gap: var(--sp-2); }
.ir-quarters { width: 60px; }
.actions-status { font-size: var(--fs-caption); font-weight: 500; }
.actions-status[data-tone="running"] { color: var(--warn); }
.actions-status[data-tone="ok"] { color: var(--ok); }
.actions-status[data-tone="error"] { color: var(--bad); }
.actions-output { margin: var(--sp-3) 0 0; padding: var(--sp-3) var(--sp-3); max-height: 320px; overflow-y: auto; background: var(--bg); color: var(--fg-soft); border-radius: var(--radius); font-family: var(--mono); font-size: var(--fs-caption); line-height: 1.5; white-space: pre-wrap; word-break: break-word; }
.maint-sep { color: var(--muted); margin: 0 var(--sp-1); }
.maint-export { margin: var(--sp-3) 0 0; }
""".strip()

ANALYTICAL_CSS = (
    r"""
.analytical-dashboard { margin: 0; padding: var(--sp-5); font-family: var(--sans); background: var(--bg); color: var(--fg); line-height: 1.5; font-size: var(--fs-body); }
.analytical-dashboard h1 { font-size: var(--fs-display); margin: 0 0 var(--sp-1); font-weight: 600; }
.analytical-dashboard h2 { font-size: var(--fs-title); margin: 0 0 var(--sp-1); font-weight: 600; }
.analytical-dashboard .stamp { color: var(--muted); font-size: var(--fs-caption); font-family: var(--mono); margin-bottom: var(--sp-3); }
.panel { margin-bottom: var(--sp-4); background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
.panel-head { padding: var(--sp-3) var(--sp-4); border-bottom: 1px solid var(--hairline); }
.panel-head h2 { margin: 0; }
.panel-head .sub { margin: var(--sp-1) 0 0; }
.panel-body { padding: var(--sp-4); }
.panel-foot { padding: var(--sp-3) var(--sp-4); border-top: 1px solid var(--hairline); background: var(--paper); }
.panel .sub { color: var(--muted); font-size: var(--fs-caption); margin: 0 0 var(--sp-3); }
.analytical-dashboard table { width: 100%; border-collapse: collapse; font-size: var(--fs-body); font-variant-numeric: tabular-nums; }
.analytical-dashboard th { text-align: left; padding: var(--sp-2) var(--sp-3); border-bottom: 1px solid var(--border); font-size: var(--fs-caption); text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); font-weight: 600; }
.analytical-dashboard td { padding: var(--sp-2) var(--sp-3); border-bottom: 1px solid var(--hairline); vertical-align: top; }
.analytical-dashboard tbody tr:hover td { background: var(--paper); }
.analytical-dashboard td.num { text-align: right; }
.analytical-dashboard td.muted { color: var(--muted); }
tr.tone-sell { background: color-mix(in srgb, var(--bad) 6%, transparent); }
tr.tone-trim { background: color-mix(in srgb, var(--warn) 4%, transparent); }
tr.tone-init { background: color-mix(in srgb, var(--ok) 6%, transparent); }
tr.tx-buy { background: color-mix(in srgb, var(--ok) 4%, transparent); }
tr.tx-sell { background: color-mix(in srgb, var(--bad) 2%, transparent); }
td.trigger-cell { font-family: var(--sans); font-size: var(--fs-caption); text-transform: uppercase; }
tr.tl-group td { color: var(--muted); font-size: var(--fs-caption); font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; padding-top: var(--sp-3); border-bottom: 0; }
tr.tone-sell .trigger-cell { color: var(--bad); }
tr.tone-trim .trigger-cell { color: var(--warn); }
tr.tone-init .trigger-cell { color: var(--ok); }
td.signal-strong { color: var(--ok); font-weight: 600; }
td.signal-medium { color: var(--warn); }
td.signal-weak { color: var(--muted); }
.synthesis-body { font-size: var(--fs-body); line-height: 1.65; }
.synthesis-body h2, .synthesis-body h3, .synthesis-body h4, .synthesis-body h5, .synthesis-body h6 { color: var(--fg); margin-top: 1.2em; margin-bottom: var(--sp-1); }
.synthesis-body h2, .synthesis-body h3 { font-size: var(--fs-title); }
.synthesis-body h4, .synthesis-body h5, .synthesis-body h6 { font-size: var(--fs-body); }
.synthesis-body strong { color: var(--fg); }
.synthesis-body code { background: var(--paper); padding: 1px var(--sp-1); border-radius: var(--radius); font-family: var(--mono); font-size: var(--fs-caption); }
.synthesis-body ul { padding-left: var(--sp-5); }
.synthesis-body li { margin-bottom: var(--sp-1); }
.synthesis-body hr { border: none; border-top: 1px solid var(--border); margin: var(--sp-4) 0; }
.reread-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(380px, 1fr)); gap: var(--sp-3); margin-top: var(--sp-2); }
.reread-card { background: var(--surface); border-radius: var(--radius); padding: var(--sp-3) var(--sp-4); }
.reread-card summary { cursor: pointer; list-style: none; display: flex; justify-content: space-between; align-items: baseline; font-size: var(--fs-title); font-weight: 600; }
.reread-card summary::-webkit-details-marker { display: none; }
.reread-card summary::before { content: '▸ '; color: var(--muted); font-family: var(--mono); }
.reread-card[open] summary::before { content: '▾ '; }
.reread-stamp { color: var(--muted); font-size: var(--fs-caption); font-family: var(--mono); font-weight: 400; }
.reread-body { font-size: var(--fs-body); line-height: 1.55; margin-top: var(--sp-3); }
.reread-body h2, .reread-body h3, .reread-body h4 { color: var(--fg); margin: var(--sp-3) 0 var(--sp-1); }
.reread-body h2 { font-size: var(--fs-title); }
.reread-body h3 { font-size: var(--fs-body); }
.reread-body strong { color: var(--fg); }
.reread-body ul { padding-left: var(--sp-4); }
.reread-body hr { border: none; border-top: 1px solid var(--border); margin: var(--sp-3) 0; }
.calib-strip { display: flex; flex-direction: column; gap: var(--sp-2); margin: var(--sp-2) 0 var(--sp-5); }
.calib-row { display: grid; grid-template-columns: 80px 1fr 110px; gap: var(--sp-3); align-items: center; font-size: var(--fs-caption); }
.calib-label { color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; }
.calib-bar { background: var(--paper); border-radius: var(--radius-full); min-block-size: var(--sp-3); overflow: hidden; }
.calib-fill { display: block; inline-size: 100%; block-size: var(--sp-3); accent-color: var(--ok); }
.calib-value { font-family: var(--mono); color: var(--fg-soft); text-align: right; }
.decisions-table td.outcome-correct { color: var(--ok); }
.decisions-table td.outcome-wrong { color: var(--bad); }
.decisions-table td.outcome-mixed { color: var(--warn); }
.decisions-table td.outcome-pending { color: var(--muted); }
.budget-table td code { font-family: var(--mono); font-size: var(--fs-caption); color: var(--fg); background: transparent; padding: 0; }
.budget-table .budget-cap { width: 80px; }
.burn-cell { width: 200px; padding: var(--sp-2) var(--sp-3); }
.burn-bar { width: 100%; min-block-size: var(--sp-2); background: var(--paper); border-radius: var(--radius-full); overflow: hidden; }
.burn-fill { display: block; inline-size: 100%; block-size: var(--sp-2); accent-color: var(--ok); }
.burn-ok { accent-color: var(--ok); }
.burn-warn { accent-color: var(--warn); }
.burn-over { accent-color: var(--bad); }
.block-hard { font-family: var(--mono); font-size: var(--fs-caption); color: var(--bad); font-weight: 600; }
.block-soft { font-family: var(--mono); font-size: var(--fs-caption); color: var(--muted); }
.budget-footer { margin-top: var(--sp-3); font-size: var(--fs-body); color: var(--fg-soft); }
.budget-footer strong { color: var(--fg); }
.tier-strip { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: var(--sp-2) var(--sp-4); margin-bottom: var(--sp-4); font-size: var(--fs-body); display: flex; align-items: center; flex-wrap: wrap; gap: var(--sp-2); }
.tier-strip-label { color: var(--muted); font-size: var(--fs-caption); text-transform: uppercase; letter-spacing: 0.06em; margin-right: var(--sp-2); }
.tier-stale-count { color: var(--bad); font-weight: 600; }
.tier-stale-count-muted { color: var(--muted); font-weight: 400; }
"""
    + PANEL_PRIMITIVES_CSS
).strip()

COCKPIT_CSS = r"""
.cockpit-section h2 { display: flex; align-items: baseline; gap: var(--sp-2); }
.cockpit-degraded { font-size: var(--fs-caption); color: var(--warn); margin: var(--sp-1) 0 var(--sp-2); display: flex; align-items: center; gap: var(--sp-2); }
.cockpit-table sup { font-size: var(--fs-caption); color: var(--muted); margin-left: var(--sp-1); }
.cockpit-table td { white-space: nowrap; }
.cockpit-table td.kpi-moves { white-space: normal; }
.cockpit-thin td, .cockpit-thin th { padding: var(--sp-1) var(--sp-3); }
a.k-chip { text-decoration: none; }
a.k-chip:hover { color: var(--fg); border-color: var(--border-2); }
.chip-partial { border-style: dashed; }
.kpi-move { margin: var(--sp-1) var(--sp-1) var(--sp-1) 0; }
.cell-pills { display: inline-flex; gap: var(--sp-1); flex-wrap: wrap; }
.er-soon { color: var(--warn); font-weight: 600; }
.stale-dot { cursor: help; }
a.stale-dot { text-decoration: none; cursor: pointer; }
.dot-col { text-align: center; width: 28px; }
""".strip()

DASHBOARD_CSS = BASE_CSS + INBOX_CSS + UPCOMING_CSS + ACTIONS_CSS + ANALYTICAL_CSS + COCKPIT_CSS


# ===========================================================================
# Research, explore, diet, and ledger panels
# ===========================================================================

DIET_PANEL_STYLE = """<style>
.diet-sec { margin-top: var(--sp-5); }
.diet-sec.first { margin-top: var(--sp-3); }
.diet-sec-h { font-size: var(--fs-title); font-weight: 600; color: var(--fg);
  margin: 0 0 var(--sp-2); }
.diet-fresh { color: var(--muted); font-size: var(--fs-caption); font-weight: 400;
  white-space: nowrap; }
.diet-when { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.diet-sig a { color: var(--fg); text-decoration: none; }
.diet-sig a:hover { color: var(--accent); text-decoration: underline; }
.diet-firm { color: var(--muted); font-size: var(--fs-caption); }
.diet-date { font-family: var(--mono); font-weight: 600; color: var(--fg);
  font-variant-numeric: tabular-nums; white-space: nowrap; }
.diet-empty { color: var(--muted); font-style: italic; padding: var(--sp-3) 0; }
/* D3 group headers inside the stream: kind + a deterministic summary. */
.diet-group-h { font-size: var(--fs-body); font-weight: 600; color: var(--fg);
  margin: var(--sp-4) 0 var(--sp-1); }
.diet-group-sum { font-weight: 400; color: var(--muted); font-size: var(--fs-caption);
  margin-left: 6px; }
.diet-scaffold { margin-top: var(--sp-4); font-size: var(--fs-caption);
  color: var(--muted); }
</style>"""

RESEARCH_PANEL_STYLE = (
    """<style>
/* Research family foundation: controls are supplied by the shell's kit. */
.cc-peek-attest { margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--hairline);
  display: flex; align-items: center; gap: 10px; }
.cc-peek-attest-done { color: var(--fg-soft); font-size: var(--fs-caption); }
.cc-attest-msg { font-size: var(--fs-caption); color: var(--fg-soft); }
.cc-review-peek .synthesis-body { font-size: var(--fs-body); }
.research-card, .jr-note, .dj-row, .vx-builder, .sc-note, .ledger-cap,
.ledger-stance, .ledger-packet { border:1px solid var(--border); border-radius:var(--radius);
  background:var(--surface); }
.research-card, .jr-note { padding:var(--sp-3) var(--sp-4); margin-bottom:var(--sp-2); }
.research-meta, .jr-when, .jr-src, .dj-when, .dj-advice, .jr-count, .dj-count,
.jr-hint, .vx-none, .vx-hint, .sc-skip-lo { color:var(--muted); font-size:var(--fs-caption); }
.research-title, .jr-h, .dj-h { color:var(--fg); font-size:var(--fs-title); font-weight:600;
  margin:var(--sp-4) 0 var(--sp-1); }
.research-body, .jr-body, .dj-note { color:var(--fg-soft); font-size:var(--fs-body); line-height:1.5; }
.research-empty, .jr-empty, .dj-empty { color:var(--muted); padding:var(--sp-4) 0; }
.research-actions, .jr-actions, .jr-filters, .dj-pq { display:flex; gap:var(--sp-2);
  align-items:center; flex-wrap:wrap; }
.jr-filters { margin:var(--sp-1) 0 var(--sp-4); }
.jr-count, .dj-count { margin-left:auto; }
.jr-note-new { margin:0 0 var(--sp-5); }
.jr-note-new textarea { width:100%; box-sizing:border-box; min-height:54px; }
.jr-head, .jr-rec-row { display:flex; gap:var(--sp-2); align-items:baseline; flex-wrap:wrap; }
.jr-head { margin-bottom:var(--sp-2); }
.jr-status, .ledger-chan, .ledger-unattr, .ledger-needs { font-size:var(--fs-caption);
  text-transform:uppercase; letter-spacing:.04em; }
.jr-status-open, .ledger-needs { color:var(--warn); }
.jr-status-resolved, .sc-skip-hi { color:var(--ok); }
.jr-status-superseded, .jr-status-archived { color:var(--muted); }
.jr-resolution, .jr-anchor, .jr-concl { color:var(--muted); font-size:var(--fs-caption); }
.jr-actions { margin-top:var(--sp-2); }
.jr-actions select { padding:var(--sp-half) var(--sp-2); }
.jr-empty { padding:var(--sp-5) 0; }
.jr-hint { margin-top:var(--sp-3); }
.jr-rec-sec { margin:0 0 var(--sp-4); }
.jr-rec { padding:var(--sp-2) var(--sp-3); margin-bottom:var(--sp-2); }
.jr-rec-concl { color:var(--warn); font-size:var(--fs-caption); margin:var(--sp-1) 0 var(--sp-2); }
.jr-synthesis { margin-top:var(--sp-4); border-top:1px solid var(--border); padding-top:var(--sp-3); }
.jr-synth-note { border-radius:var(--radius); background:var(--paper); padding:var(--sp-3) var(--sp-4);
  margin-bottom:var(--sp-2); }
.jr-edit-ta { width:100%; box-sizing:border-box; min-height:48px; resize:vertical;
  font-family:var(--sans); font-size:var(--fs-body); margin-top:var(--sp-2); }
.vx-builder { padding:var(--sp-3) var(--sp-4); margin:var(--sp-1) 0 var(--sp-4); }
.vx-row { display:flex; gap:var(--sp-2); align-items:center; flex-wrap:wrap; margin-bottom:var(--sp-3); }
.vx-row label, .vx-picker label, .vx-km-label { color:var(--muted); font-size:var(--fs-caption); }
.vx-pickers { display:grid; grid-template-columns:repeat(3,minmax(180px,1fr)); gap:var(--sp-3);
  margin-bottom:var(--sp-3); }
.vx-picker { display:flex; flex-direction:column; }
.vx-picker label { margin-bottom:var(--sp-half); text-transform:uppercase; letter-spacing:.04em; }
.vx-picker select { width:100%; }
.vx-workbench { border:1px solid var(--border); border-radius:var(--radius); background:var(--surface);
  padding:var(--sp-3) var(--sp-4); margin:var(--sp-1) 0 var(--sp-4); }
.vx-workbench-head { display:flex; justify-content:space-between; gap:var(--sp-2); align-items:baseline;
  color:var(--fg); font-size:var(--fs-body); margin-bottom:var(--sp-2); }
.vx-workbench-head span, .vx-workbench-meta, .vx-workbench-why, .vx-workbench-muted,
.vx-workbench-state span { color:var(--muted); font-size:var(--fs-caption); }
.vx-workbench-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:var(--sp-2); }
.vx-workbench-card { border:1px solid var(--hairline); border-radius:var(--radius); padding:var(--sp-2) var(--sp-3);
  display:flex; flex-direction:column; gap:var(--sp-half); }
.vx-workbench-kicker { color:var(--muted); font-size:var(--fs-caption); }
.vx-workbench-value { color:var(--fg); font-family:var(--mono); font-size:var(--fs-title); }
.vx-workbench-meta { display:flex; align-items:center; gap:var(--sp-1); flex-wrap:wrap; }
.vx-workbench-inspect { color:var(--muted); font-size:var(--fs-caption); }
.vx-workbench-inspect code { color:var(--fg-soft); font-family:var(--mono); }
.vx-workbench-state { display:flex; flex-direction:column; gap:var(--sp-half); }
.vx-error { color:var(--bad); font-size:var(--fs-body); margin:var(--sp-2) 0; }
.vx-inject-ok { color:var(--fg); font-size:var(--fs-body); line-height:1.5;
  border-left:2px solid var(--ok); padding:var(--sp-1) 0 var(--sp-1) var(--sp-3); }
.ask-thread { display:flex; flex-direction:column; gap:var(--sp-3); margin:var(--sp-1) 0 var(--sp-4); }
.ask-hello { color:var(--muted); font-size:var(--fs-body); line-height:1.5; border:1px dashed var(--border);
  border-radius:var(--radius); padding:var(--sp-3) var(--sp-4); }
.ask-inputrow { display:flex; gap:var(--sp-2); align-items:center; margin-bottom:var(--sp-3); }
.ask-inputrow input { flex:1; padding:var(--sp-2) var(--sp-3); }
.ask-builder-pop { border:1px solid var(--border); border-radius:var(--radius); background:var(--surface);
  padding:0 var(--sp-4) var(--sp-3); margin-top:var(--sp-3); box-shadow:var(--shadow-pop); }
.ask-pop-head { display:flex; justify-content:space-between; align-items:center; padding:var(--sp-3) 0;
  font-size:var(--fs-body); font-weight:600; color:var(--fg); }
.ask-pop-close { background:transparent; border:0; color:var(--muted); font-size:var(--fs-display); cursor:pointer; }
.sc-note { margin-top:var(--sp-4); padding:var(--sp-3) var(--sp-4); font-size:var(--fs-body); line-height:1.55; }
.sc-note code { background:var(--surface); padding:var(--sp-half) var(--sp-1); border-radius:var(--radius); }
.au-strip { display:flex; flex-wrap:wrap; gap:var(--sp-2); align-items:center; }
.au-strip .k-pill { display:inline-flex; gap:var(--sp-1); align-items:baseline; }
.tl-table td.tk { white-space:nowrap; }
.tl-table td.when { color:var(--muted); white-space:nowrap; }
.tl-body { font-size:var(--fs-body); line-height:1.5; }
.tl-kpi-text { font-size:var(--fs-body); font-weight:600; margin:var(--sp-half) 0; color:var(--fg); }
\n/* migrated src/pipeline/peeks.py _SCORE_CSS */\n
.cc-score-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.cc-score-cap { color: var(--muted); font-size: var(--fs-caption); text-transform: uppercase;
  letter-spacing: 0.05em; }
.cc-score-big { font-family: var(--mono); font-size: var(--fs-display); font-weight: 600; }
.cc-score-big.score-hi { color: var(--ok); }
.cc-score-big.score-lo { color: var(--muted); }
.cc-score-big.score-warn { color: var(--warn); }
.cc-score-rows { display: flex; flex-direction: column; margin: 10px 0 6px; }
.cc-score-row { display: grid; grid-template-columns: 104px 1fr 84px 52px; gap: 10px;
  align-items: center; padding: 6px 2px; border-bottom: 1px solid var(--hairline);
  font-size: var(--fs-body); }
.cc-score-row:last-child { border-bottom: none; }
.cc-score-label { color: var(--muted); font-size: var(--fs-caption); text-transform: uppercase;
  letter-spacing: 0.05em; }
.cc-score-detail { font-variant-numeric: tabular-nums; }
.cc-score-detail.muted { color: var(--muted); }
.cc-score-bar { display: block; height: 6px; background: var(--paper);
  border-radius: var(--radius-full); overflow: hidden; }
.cc-score-fill { display: block; height: 100%; border-radius: var(--radius-full); }
.cc-score-fill.bar-pos { background: var(--ok); }
.cc-score-fill.bar-neg { background: var(--bad); }
.cc-score-fill.bar-mid { background: var(--muted); }
.cc-score-mult { font-family: var(--mono); font-weight: 600; text-align: right; }
.cc-score-mult.mult-pos { color: var(--ok); }
.cc-score-mult.mult-neg { color: var(--bad); }
.cc-score-mult.mult-mid { color: var(--muted); }
.cc-score-formula { font-family: var(--mono); font-size: var(--fs-caption); color: var(--fg-soft);
  margin-top: 4px; }
.cc-score-legend { color: var(--muted); font-size: var(--fs-caption); margin-top: 6px; }
.cc-fit-degraded { color: var(--warn); font-size: var(--fs-caption); margin-top: 6px; }
.cc-fit-group { color: var(--muted); font-size: var(--fs-caption); text-transform: uppercase;
  letter-spacing: 0.05em; margin-top: 10px; }
.cc-fit-strip { font-family: var(--mono); font-size: var(--fs-caption); color: var(--fg-soft);
  margin-top: 8px; }
.cc-wi-weights { display: flex; gap: 4px; }
.cc-wi-w-on { background: var(--accent-soft); }
.cc-wi-row { display: grid; grid-template-columns: 104px 1fr 24px 1fr; gap: 10px;
  align-items: center; padding: 6px 2px; border-bottom: 1px solid var(--hairline);
  font-size: var(--fs-body); }
.cc-wi-row:last-child { border-bottom: none; }
.cc-wi-val { font-family: var(--mono); font-variant-numeric: tabular-nums; }
.cc-wi-arrow { color: var(--muted); text-align: center; }
.cc-wi-corrs { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
\n/* migrated src/pipeline/peeks.py _PROV_CSS */\n
.cc-prov-rows { display: flex; flex-direction: column; }
.cc-prov-row { display: flex; align-items: baseline; gap: 10px; padding: 6px 2px;
  border-bottom: 1px solid var(--hairline); font-size: var(--fs-body); }
.cc-prov-row:last-child { border-bottom: none; }
.cc-prov-src { flex: 0 0 128px; color: var(--muted); font-size: var(--fs-caption);
  text-transform: uppercase; letter-spacing: 0.05em; }
.cc-prov-when { flex: 1 1 auto; min-width: 0; }
.cc-prov-age { font-weight: 600; }
.cc-prov-note { color: var(--muted); font-size: var(--fs-caption); }
/* cron marker + refresh button compose the kit (.k-chip / .k-btn-quiet.k-btn-sm);
   only the flex-child layout stays local. */
.cc-prov-cron { flex: none; }
.cc-prov-btn { flex: none; }
.cc-prov-log { font-family: var(--mono); font-size: var(--fs-caption); color: var(--fg-soft);
  background: var(--paper); border: 1px solid var(--border); border-radius: var(--radius);
  padding: 8px 10px; margin: 10px 0 0; max-height: 200px; overflow-y: auto;
  white-space: pre-wrap; word-break: break-word; }
\n/* migrated src/pipeline/peeks.py _PREP_CSS */\n
.cc-prep { display: flex; flex-direction: column; gap: 8px; }
.prep-head { display: flex; align-items: baseline; gap: 8px; }
.prep-when { font-family: var(--mono, monospace); color: var(--fg); font-weight: 600; }
.prep-sec h4 { margin: 0 0 3px; font-size: var(--fs-caption); color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.06em; }
.prep-sec ul { list-style: none; margin: 0; padding: 0; }
.prep-sec li { padding: 2px 0; font-size: var(--fs-body); }
.prep-sec p { margin: 0; font-size: var(--fs-body); }
.prep-ask { background: transparent; border: 0; padding: 0; cursor: pointer;
  color: var(--fg); font: inherit; text-align: left; }
.prep-ask:hover { color: var(--accent); }
\n/* migrated src/pipeline/ledger_panel.py _PANEL_STYLE */
/* ONE card shape (visual conformance pass, requirement E): every card-like
   block on the Ledger tab — capture box, musing, stance, coach card — shares
   the SAME background/radius/padding/margin-bottom. Before this pass
   .ledger-cap alone carried a smaller sp-2/sp-3 padding and a sp-3 (not
   sp-2) margin-bottom, a visible size/gap mismatch against every card below
   it; it now shares the one card treatment via this grouped selector. */
.ledger-cap, .ledger-musing, .ledger-stance, .ledger-coach-card {
  background: var(--surface); border-radius: var(--radius);
  padding: var(--sp-3) var(--sp-4); margin-bottom: var(--sp-2);
}
.ledger-stance, .ledger-coach-card { border-left: 3px solid var(--border-2); }
.ledger-coach-card { position: relative; }
.ledger-cap textarea { width: 100%; min-height: 44px; resize: vertical; font-family: var(--sans); font-size: var(--fs-body); }
.ledger-cap-row { display: flex; align-items: center; gap: var(--sp-2); margin-top: var(--sp-2); }
.ledger-cap-status { font-size: var(--fs-caption); color: var(--muted); }
.ledger-musing-head, .ledger-stance-head { display: flex; align-items: baseline; gap: var(--sp-2); margin-bottom: var(--sp-1); }
.ledger-when { color: var(--muted); font-family: var(--mono); font-size: var(--fs-caption); margin-left: auto; white-space: nowrap; }
/* ONE micro-tag treatment (requirement E): every uppercase muted label chip
   — channel tag, unattributed marker — shares this rule instead of three
   near-identical copies. */
.ledger-chan, .ledger-unattr { font-size: var(--fs-caption); color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
.ledger-needs { color: var(--warn); font-size: var(--fs-caption); font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; }
.ledger-body { font-size: var(--fs-body); line-height: 1.55; color: var(--fg-soft); overflow-wrap: anywhere; }
.ledger-body > :first-child { margin-top: 0; }
.ledger-body > :last-child { margin-bottom: 0; }
.ledger-empty { color: var(--muted); font-style: italic; padding: var(--sp-3) 0; }
/* ONE heading scale for every section/sub-heading on the tab (requirement E)
   — .ledger-armed-h used to be its own smaller, uppercase, letter-spaced
   treatment (a step below every other section heading), reading as a
   different heading LEVEL for no reason; it now shares .ledger-sec-h. */
.ledger-sec-h, .ledger-armed-h { font-size: var(--fs-title); font-weight: 600; color: var(--fg); margin: var(--sp-4) 0 var(--sp-1); }
.ledger-sec-sub { font-size: var(--fs-caption); color: var(--muted); margin: 0 0 var(--sp-3); }
.ledger-stance-meta { color: var(--muted); font-size: var(--fs-caption); margin-left: auto; }
.ledger-coach-body { font-size: var(--fs-body); line-height: 1.55; color: var(--fg-soft); white-space: normal; }
.ledger-coach-row { display: flex; align-items: center; gap: var(--sp-2); margin-top: var(--sp-2); }
.ledger-coach-row input { flex: 1; font-family: var(--sans); font-size: var(--fs-body); }
.ledger-coach-x { position: absolute; top: var(--sp-2); right: var(--sp-2); }
.ledger-coach-receipt { color: var(--fg-soft); font-size: var(--fs-caption); }
/* Ratify receipt (consequence receipts PR) — a transient one-line notice
   above the Reconcile list; a sibling of #ledger-reconcile so the fragment
   reload's outerHTML swap never clobbers it before it's read. */
.ledger-receipt { color: var(--fg-soft); font-size: var(--fs-caption);
  padding: var(--sp-2) 0; }
.ledger-armed-table { width: 100%; border-collapse: collapse; font-size: var(--fs-caption); }
.ledger-armed-table th { text-align: left; color: var(--muted); font-weight: 600;
  padding: var(--sp-1) var(--sp-2); border-bottom: 1px solid var(--border); }
.ledger-armed-table td { padding: var(--sp-1) var(--sp-2); border-bottom: 1px solid var(--hairline); }
.ledger-armed-ticker { font-family: var(--mono); font-weight: 600; }
.ledger-armed-since { color: var(--muted); white-space: nowrap; }
.ledger-armed-num a { color: var(--muted); text-decoration: none; }
.ledger-armed-num a:hover { color: var(--accent); }
/* Jump-chip toolbar (PR9) — mirrors the Provenance console's anchor-nav band;
   one operating row above the sections, wraps on narrow widths. */
.ledger-jump-toolbar { display: flex; flex-wrap: wrap; gap: var(--sp-2); margin-bottom: var(--sp-4); }
/* Set-ticker chips (PR9) — the needs_ticker musing card's one-tap attribution
   row; reuses .ledger-cap-row's flex layout via the extra class below. */
.ledger-set-ticker { flex-wrap: wrap; }
/* In-card Rewrite / Steer textareas (PR9, replaces window.prompt) — same
   sizing family as the capture box's own textarea. */
.ledger-rewrite-ta, .ledger-steer-ta { width: 100%; min-height: 56px; resize: vertical;
  font-family: var(--sans); font-size: var(--fs-body); margin-bottom: var(--sp-2); }
/* Source-note links from the retained research list. */
.ledger-backlink { margin-left: auto; }
.ledger-note-flash { animation: ledger-note-flash-kf 1.6s ease-out; }
@keyframes ledger-note-flash-kf {
  0%, 100% { background: transparent; }
  20% { background: color-mix(in srgb, var(--accent) 16%, transparent); }
}
.ledger-consequence { font-size: var(--fs-caption); color: var(--muted); margin: var(--sp-1) 0 0; }
.ledger-profile-update-form { margin-top: var(--sp-2); }
/* Homogeneous bulk-affirm group card (requirement C): the same .ledger-musing
   shape, with the individual narratives listed inside so nothing hides. */
.ledger-group-list { margin: var(--sp-2) 0; padding-left: var(--sp-4); font-size: var(--fs-caption); color: var(--fg-soft); }
.ledger-group-list li { margin: var(--sp-1) 0; }
/* migrated source_viewers standalone page and fragment rules */

.sv-title { font-size: var(--fs-title); font-weight: 600; }
.sv-meta { color: var(--muted); font-size: var(--fs-caption); font-family: var(--mono); }
.sv-lines { list-style: none; margin: 0; padding: 0; counter-reset: ln; }
.sv-lines li { counter-increment: ln; padding: 1px 8px 1px 0; display: flex; gap: 14px; }
.sv-lines li::before { content: counter(ln); color: var(--muted); width: 42px;
  flex: none; text-align: right; font-family: var(--mono); font-size: var(--fs-caption);
  padding-top: 2px; user-select: none; }
.sv-lines li:target { background: color-mix(in srgb, var(--warn) 14%, transparent);
  outline: 1px solid var(--warn); border-radius: var(--radius); }
.sv-lines .ln-text { white-space: pre-wrap; word-break: break-word; }
.sv-lines .ln-speaker { font-weight: 600; color: var(--fg); }
.sv-secnav { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 18px; }
.sv-secnav a { text-decoration: none; }
.sv-sec-row { padding: 4px 0; border-bottom: 1px solid var(--hairline); }
.sv-sec-key { color: var(--muted); font-size: var(--fs-caption); }
.sv-sec-val { white-space: pre-wrap; word-break: break-word; }
.sv-frag-head { display: flex; gap: 12px; align-items: baseline; flex-wrap: wrap;
  margin-bottom: 12px; padding-bottom: 8px; border-bottom: 1px solid var(--border); }
.sv-stmt-wrap { overflow-x: auto; }
.sv-stmt-table { border-collapse: collapse;
  font-size: var(--fs-caption); white-space: nowrap; }
.sv-stmt-table th, .sv-stmt-table td { padding: 4px 10px; text-align: right;
  border-bottom: 1px solid var(--hairline); }
/* Canonical table rule (viewspec/render.py's .vx-matrix): numbers mono,
   labels/headers sans. Only the VALUE cells (<td>, not the first-child period
   column) carry mono; the sticky label column and every <th> inherit body's
   sans instead of the whole table pinning mono across the label too. */
.sv-stmt-table td:not(:first-child) { font-family: var(--mono); }
.sv-stmt-table th:first-child, .sv-stmt-table td:first-child {
  text-align: left; color: var(--muted); position: sticky; left: 0; background: var(--bg); }
.sv-stmt-table th { color: var(--muted); font-weight: 600; }
.sv-cell-hit { background: color-mix(in srgb, var(--warn) 16%, transparent);
  outline: 1px solid var(--warn); border-radius: var(--radius); }
 .sv-stmt-foot { margin-top: 12px; font-size: var(--fs-caption); }
 .sv-original-link { font-size:var(--fs-caption); }
/* PDF page-image view (pdf_slide locators — provenance click-through Phase B).
   The stage is position:relative so the bbox highlight overlays the rendered
   page image in percentage coordinates (layout only; highlight tones reuse the
   same warn color-mix treatment as .sv-cell-hit / .sv-lines li:target). */
.sv-pdf-stage { position: relative; display: inline-block; max-width: 100%; }
.sv-pdf-stage img { display: block; max-width: 100%; height: auto;
  border: 1px solid var(--border); border-radius: var(--radius); }
.sv-pdf-hit { position: absolute; pointer-events: none;
  outline: 2px solid var(--warn); border-radius: var(--radius);
  background: color-mix(in srgb, var(--warn) 18%, transparent); }
.sv-pdf-pager { display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap;
  margin: 10px 0; font-size: var(--fs-caption); }
.sv-pdf-pager .sv-pdf-page-n { color: var(--muted); font-family: var(--mono); }
.sv-pdf-snippet { margin-top: 10px; }

.sv-page { margin: 0; font-family: var(--sans); background: var(--bg); color: var(--fg);
  font-size: var(--fs-body); line-height: 1.55; }
.sv-page a { color: var(--accent); }
.sv-head { padding: 14px 22px; border-bottom: 1px solid var(--border);
  display: flex; gap: 14px; align-items: baseline; flex-wrap: wrap;
  position: sticky; top: 0; background: var(--bg); z-index: 5; }
.sv-body { max-width: 980px; margin: 0 auto; padding: 18px 22px 80px; }
.sv-fallback { max-width: 720px; margin: 60px auto; padding: 22px;
  border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }

/* Explore v2 — narrative first, with analytics emerging into a full canvas. */
.work-os-explore-title { font-size:var(--fs-display); line-height:1.05; }
.explore-root { min-height:calc(100vh - 180px); }
.explore-conversation { display:flex; flex-direction:column; min-height:calc(100vh - 190px); }
.explore-conversation .ask-thread { flex:1; margin:0; padding:var(--sp-2) 0 var(--sp-6); }
.explore-empty { max-width:82ch; margin:auto 0; color:var(--fg-soft); font-size:var(--fs-title);
  line-height:1.6; }
.explore-empty p { margin:0 0 var(--sp-3); }
.explore-suggestions, .explore-answer-actions { display:flex; flex-wrap:wrap; gap:var(--sp-2); }
.explore-turn { max-width:92ch; }
.explore-turn-user { align-self:flex-end; max-width:68ch; color:var(--fg-soft); }
.explore-turn-user p { margin:var(--sp-1) 0; padding:var(--sp-2) var(--sp-3);
  background:var(--paper); border-radius:var(--radius); }
.explore-turn-answer { padding:var(--sp-4) 0 var(--sp-5); border-bottom:1px solid var(--hairline); }
.explore-answer-head { display:flex; align-items:center; gap:var(--sp-2); margin-bottom:var(--sp-2); }
.explore-answer-copy { font-size:var(--fs-title); line-height:1.65; color:var(--fg-soft); }
.explore-answer-copy p { margin:0 0 var(--sp-3); }
.explore-answer-fragment:empty { display:none; }
.explore-answer-fragment { margin:var(--sp-3) 0; }
.explore-answer-actions { margin-top:var(--sp-3); }
.explore-compose { display:flex; gap:var(--sp-2); padding-top:var(--sp-3);
  border-top:1px solid var(--border); }
.explore-compose input { flex:1; min-height:46px; padding-inline:var(--sp-3); }
.explore-compose-meta { display:flex; align-items:center; justify-content:space-between;
  gap:var(--sp-2); padding-top:var(--sp-2); color:var(--muted); font-size:var(--fs-caption); }
body.explore-workbench-open { overflow:hidden; }
.vx-workbench-page { position:fixed; inset:0; z-index:var(--z-modal); width:100vw;
  height:100dvh; max-width:none; max-height:none; margin:0; padding:0; border:0;
  grid-template-rows:auto minmax(0,1fr) auto; background:var(--bg); color:var(--fg); }
.vx-workbench-page[open] { display:grid; }
.vx-workbench-page::backdrop { background:color-mix(in srgb, var(--fg) 32%, transparent); }
.vx-workbench-topbar { display:grid; grid-template-columns:auto minmax(280px,1fr) auto;
  align-items:center; gap:var(--sp-4); padding:var(--sp-3) var(--sp-4);
  border-bottom:1px solid var(--border); background:var(--surface); }
.vx-workbench-heading h1 { margin:var(--sp-half) 0; font-size:var(--fs-display); line-height:1.05; }
.vx-workbench-heading p { margin:0; color:var(--muted); font-size:var(--fs-caption);
  overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.vx-workbench-actions { display:flex; align-items:center; gap:var(--sp-2); }
.vx-company-select { display:flex; align-items:center; gap:var(--sp-1); }
.vx-workbench-actions input { width:190px; }
.vx-save-status { color:var(--muted); font-size:var(--fs-caption); }
.vx-saved-wrap { position:relative; }
.vx-saved-panel { position:absolute; z-index:9; top:calc(100% + var(--sp-1)); right:0;
  width:min(360px,80vw); padding:var(--sp-2); }
.vx-saved-panel .k-label { display:block; padding:var(--sp-1) var(--sp-2); }
.vx-saved { display:flex; align-items:center; justify-content:space-between;
  gap:var(--sp-1); border-top:1px solid var(--hairline); }
.vx-saved [data-act="load"] { flex:1; justify-content:flex-start; }
.vx-workbench-grid { min-height:0; display:grid;
  grid-template-columns:0 0 minmax(0,1fr) 0 0; overflow:hidden; }
.vx-fields-rail { grid-column:1; }
.vx-fields-resizer { grid-column:2; }
.vx-analysis-canvas { grid-column:3; }
.vx-inspector-resizer { grid-column:4; }
.vx-inspector { grid-column:5; }
.explore-root.vx-fields-open .vx-workbench-grid {
  grid-template-columns:auto 7px minmax(0,1fr) 0 0; }
.explore-root.vx-inspector-open .vx-workbench-grid {
  grid-template-columns:0 0 minmax(0,1fr) 7px auto; }
.explore-root.vx-fields-open.vx-inspector-open .vx-workbench-grid {
  grid-template-columns:auto 7px minmax(0,1fr) 7px auto; }
.vx-fields-rail, .vx-inspector { min-width:0; overflow:auto; padding:var(--sp-3);
  background:var(--surface); }
.vx-fields-rail { width:280px; }
.vx-inspector { width:340px; }
.vx-fields-rail { border-right:1px solid var(--border); }
.vx-inspector { border-left:1px solid var(--border); }
.vx-rail-head { display:flex; justify-content:space-between; gap:var(--sp-2);
  align-items:flex-start; margin-bottom:var(--sp-3); }
.vx-rail-head h2 { margin:var(--sp-half) 0 0; font-size:var(--fs-title); }
.vx-rail-head p { margin:var(--sp-1) 0 0; color:var(--muted); font-size:var(--fs-caption); }
.vx-resizer { display:none; cursor:col-resize; background:var(--paper); outline:none; }
.vx-resizer:hover, .vx-resizer:focus-visible { background:var(--accent); }
.vx-fields-open .vx-fields-resizer, .vx-inspector-open .vx-inspector-resizer { display:block; }
.vx-analysis-canvas { min-width:0; overflow:auto; padding:0 var(--sp-4) var(--sp-5); }
.vx-operating-band { position:sticky; top:0; z-index:3; padding:var(--sp-3) 0;
  background:var(--bg); border-bottom:1px solid var(--border); }
.vx-shape-row, .vx-fields-band { display:flex; align-items:center; flex-wrap:wrap; gap:var(--sp-2); }
.vx-shape-row label { display:flex; align-items:center; gap:var(--sp-1);
  color:var(--muted); font-size:var(--fs-caption); }
.vx-shape-row input[type="number"] { width:70px; }
.vx-fields-band { margin-top:var(--sp-3); }
.vx-fields-label { display:flex; align-items:baseline; gap:var(--sp-2); color:var(--muted);
  font-size:var(--fs-caption); }
.vx-selected-fields { display:flex; align-items:center; flex-wrap:wrap; gap:var(--sp-1); }
.vx-field-chip { display:inline-flex; align-items:center; }
.vx-field-chip .k-chip { border-radius:var(--radius-full) 0 0 var(--radius-full); }
.vx-chip-remove { align-self:stretch; border:1px solid var(--border); border-left:0;
  border-radius:0 var(--radius-full) var(--radius-full) 0; color:var(--muted);
  background:transparent; cursor:pointer; }
.vx-field-search-wrap { position:relative; flex:1; min-width:220px; }
.vx-field-search-wrap input { width:100%; }
.vx-field-suggestions { position:absolute; z-index:6; top:calc(100% + var(--sp-1));
  left:0; right:0; max-height:280px; overflow:auto; padding:var(--sp-1); }
.vx-field-option { width:100%; display:flex; flex-direction:column; align-items:flex-start;
  gap:2px; padding:var(--sp-2); border:0; border-radius:var(--radius);
  background:transparent; color:var(--fg); text-align:left; cursor:pointer; }
.vx-field-option:hover, .vx-field-option.is-on { background:var(--accent-soft); }
.vx-field-option small { color:var(--muted); font-size:var(--fs-caption); }
.vx-field-catalog { display:flex; flex-direction:column; gap:var(--sp-1); }
.vx-result-toolbar { display:flex; gap:var(--sp-1); padding:var(--sp-3) 0 var(--sp-2); }
.vx-analysis-result { min-height:360px; }
.vx-analysis-result.show-table-only .vx-chart { display:none; }
.vx-analysis-result.show-chart-only .vx-wrap { display:none; }
.vx-inspector > p { color:var(--fg-soft); line-height:1.55; }
.vx-inspector-facts { margin:0; }
.vx-inspector-facts div { padding:var(--sp-2) 0; border-bottom:1px solid var(--hairline); }
.vx-inspector-facts dt { color:var(--muted); font-size:var(--fs-caption); }
.vx-inspector-facts dd { margin:var(--sp-half) 0 0; overflow-wrap:anywhere; }
.vx-workbench-compose { display:grid; grid-template-columns:minmax(180px,auto) minmax(260px,1fr) auto;
  align-items:center; gap:var(--sp-3); padding:var(--sp-3) var(--sp-4);
  border-top:1px solid var(--border); background:var(--surface); }
.vx-workbench-compose p { margin:var(--sp-half) 0 0; color:var(--muted); font-size:var(--fs-caption); }
@media (max-width:900px) {
  .vx-workbench-topbar { grid-template-columns:auto 1fr; }
  .vx-workbench-actions { grid-column:1/-1; }
  .vx-workbench-grid, .explore-root.vx-fields-open .vx-workbench-grid,
  .explore-root.vx-inspector-open .vx-workbench-grid,
  .explore-root.vx-fields-open.vx-inspector-open .vx-workbench-grid {
    grid-template-columns:minmax(0,1fr); position:relative; }
  .vx-analysis-canvas { grid-column:1; }
  .vx-fields-rail, .vx-inspector { position:absolute; inset-block:0; width:min(92vw,420px); z-index:8; }
  .vx-inspector { right:0; }
  .vx-resizer { display:none !important; }
  .vx-workbench-compose { grid-template-columns:1fr auto; }
  .vx-workbench-compose > div { grid-column:1/-1; }
}

"""  # nosec B608 -- static CSS family recipe; never constructed or executed as SQL.
    + SOURCE_CHIP_CSS
    + """
</style>"""
)


def research_panel_style() -> str:
    """Return the closed family recipe used by embedded panel fragments."""

    return RESEARCH_PANEL_STYLE


# ===========================================================================
# Portfolio, positioning, lifecycle, allocation, and decisions panels
# ===========================================================================


def _block(css: str) -> str:
    return f"<style>{css.strip()}</style>"


_PORTFOLIO = r"""
.pf-excluded-note { margin-top:var(--sp-2); }
.pf-start-log { display:block; max-block-size:240px; overflow:auto; }
.pf-start-log[hidden] { display:none; }
.pf-tracker-banner { border-left: 2px solid var(--warn); }
.pf-tracker-actions { display:flex; align-items:center; gap:var(--sp-3); flex-wrap:wrap; margin:var(--sp-3) 0 0; }
.pf-legend { display:flex; gap:var(--sp-5); flex-wrap:wrap; margin:var(--sp-half) 0 var(--sp-3); font-size:var(--fs-body); }
.pf-chip { display:inline-flex; align-items:center; gap:var(--sp-1); color:var(--muted); }
.pf-chip strong { color:var(--fg); font-variant-numeric:tabular-nums; }
.pf-swatch { width:var(--sp-2); height:var(--sp-2); border-radius:var(--radius); display:inline-block; }
.pf-swatch-portfolio { background:var(--fg); }.pf-swatch-spy { background:var(--series-spy); }.pf-swatch-qqq { background:var(--series-qqq); }.pf-swatch-policy { background:var(--series-policy); }
.pf-chart { width:100%; height:auto; display:block; }
.pf-chart .pf-grid { fill:none; stroke:var(--border); stroke-width:1px; stroke-dasharray:2 3; }
.pf-chart .pf-grid-zero { fill:none; stroke:var(--border-2); stroke-width:1px; }
.pf-chart .pf-axis-label { fill:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); }
.pf-chart .pf-axis-start { text-anchor:start; }.pf-chart .pf-axis-middle { text-anchor:middle; }.pf-chart .pf-axis-end { text-anchor:end; }
.pf-chart .pf-series { fill:none; stroke-linejoin:round; stroke-linecap:round; }
.pf-chart .pf-series-portfolio { stroke:var(--fg); stroke-width:2px; }.pf-chart .pf-series-spy { stroke:var(--series-spy); stroke-width:1px; }.pf-chart .pf-series-qqq { stroke:var(--series-qqq); stroke-width:1px; }.pf-chart .pf-series-policy { stroke:var(--series-policy); stroke-width:1px; }
.pf-policy { font-size:var(--fs-caption); margin:var(--sp-3) 0 0; }
.pf-warn { color:var(--warn); }
.pf-alloc-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); gap:var(--sp-1) var(--sp-6); margin-top:var(--sp-1); }
.pf-alloc-row { display:grid; grid-template-columns:minmax(240px,1.3fr) 2fr 240px 240px; gap:var(--sp-1); align-items:center; font-size:var(--fs-body); padding:var(--sp-half) 0; }
.pf-alloc-label { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pf-bar,.pf-exp-bar,.pf-nd-bar { background:var(--hairline); border-radius:var(--radius-full); height:8px; overflow:hidden; }
.pf-bar-fill,.pf-exp-bar span,.pf-nd-bar span { background:var(--accent); height:100%; display:block; border-radius:var(--radius-full); }
.pf-bar-fill { opacity:.75; }
.pf-alloc-pct,.pf-alloc-val,.pf-exp-pct,.pf-nd-alloc,.pf-nd-now { text-align:right; font-variant-numeric:tabular-nums; }
.pf-alloc-val,.pf-nd-now { font-size:var(--fs-caption); }
.pf-flag { color:var(--warn); margin-left:var(--sp-1); cursor:help; }
.pf-total td { font-weight:600; border-top:2px solid var(--border); }
.pf-degraded,.pf-nd-note,.pf-nd-hint { font-size:var(--fs-caption); }
.pf-alpha-details { margin-top:var(--sp-2); }
.pf-alpha-details>summary { cursor:pointer; color:var(--fg); font-weight:600; padding:var(--sp-2) 0; }
.performance-risk-panel { display:grid; gap:var(--sp-4); }
.pr-secondary-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-4); }
.pr-secondary-grid > .panel { margin:0; }
.pr-allocation-rows { display:grid; gap:var(--sp-2); }
.pr-allocation-row { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,2fr) max-content; gap:var(--sp-2); align-items:center; }
.pr-allocation-row strong { text-align:right; font-family:var(--mono); font-variant-numeric:tabular-nums; }
.pr-allocation-track { block-size:8px; background:var(--hairline); border-radius:var(--radius-full); overflow:hidden; }
.pr-allocation-track span { display:block; block-size:100%; border-radius:inherit; background:var(--accent); }
.pr-risk [role=tabpanel] { margin-top:var(--sp-3); }
.pr-policy-editor { display:grid; gap:var(--sp-2); }.pr-policy-editor h2 { margin:0; }.pr-policy-editor .sub { margin:0; }.pr-policy-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:var(--sp-2); }.pr-policy-row { display:grid; gap:var(--sp-half); color:var(--muted); font-size:var(--fs-caption); }.pr-policy-row input { box-sizing:border-box; width:100%; min-block-size:var(--touch-target-size); padding:var(--sp-half) var(--sp-1); font-family:var(--mono); font-size:var(--fs-body); }.pr-policy-actions { display:flex; flex-wrap:wrap; align-items:center; gap:var(--sp-2); }.pr-policy-status { margin:0; color:var(--muted); font-size:var(--fs-caption); }.pr-policy-status[data-tone=pending] { color:var(--warn); }.pr-policy-status[data-tone=error] { color:var(--bad); }.pr-policy-status[data-tone=success] { color:var(--ok); }
@media (max-width:700px) { .pr-secondary-grid { grid-template-columns:1fr; }.pr-allocation-row { grid-template-columns:minmax(0,1fr) minmax(0,1.4fr) max-content; }.pf-window input[type=date],.pr-policy-row input { font-size:var(--mobile-control-font-size); }.pr-policy-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }
.pf-perf-head { display:flex; align-items:flex-start; justify-content:space-between; gap:var(--sp-1) var(--sp-4); flex-wrap:wrap; margin-bottom:var(--sp-4); }
.pf-perf-head h2 { margin:0; }
.pf-window { display:flex; align-items:center; gap:var(--sp-1); flex-wrap:wrap; font-size:var(--fs-caption); }
.pf-window-standalone { margin-bottom:var(--sp-4); }
.pf-window-label { font-size:var(--fs-caption); text-transform:uppercase; letter-spacing:.06em; color:var(--muted); margin-right:var(--sp-half); }
.pf-window input[type=date] { padding:var(--sp-half) var(--sp-1); font-size:var(--fs-caption); font-family:var(--mono); }
.pf-backfill-label { color:var(--muted); display:inline-flex; align-items:center; gap:var(--sp-half); margin-left:var(--sp-1); cursor:help; }
.pf-info { position:relative; display:inline-flex; align-items:center; justify-content:center; width:var(--icon-size); height:var(--icon-size); border-radius:var(--radius-full); border:1px solid var(--border); color:var(--muted); font-size:var(--fs-caption); font-weight:600; cursor:help; margin-left:var(--sp-1); vertical-align:middle; transition:color var(--transition),border-color var(--transition); }
.pf-info:hover,.pf-info:focus { color:var(--fg); border-color:var(--border-2); outline:none; }
.pf-info-pop { position:absolute; top:calc(100% + var(--sp-1)); left:0; z-index:5; width:340px; background:var(--surface); border:1px solid var(--border); border-radius:var(--radius); box-shadow:var(--shadow-pop); padding:var(--sp-2) var(--sp-3); font-size:var(--fs-caption); font-style:normal; font-weight:400; line-height:1.5; color:var(--muted); white-space:normal; display:none; }
.pf-info:hover .pf-info-pop,.pf-info:focus .pf-info-pop,.pf-info:focus-within .pf-info-pop { display:block; }
@media (max-width:700px) { .pf-info-pop { position:fixed; top:calc(var(--header-height) + var(--sp-2)); right:var(--sp-3); left:var(--sp-3); width:auto; } }
.pf-insights { display:grid; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); gap:0 var(--sp-4); align-items:start; }
.pf-th-chips { display:flex; gap:var(--sp-2); flex-wrap:wrap; }
.pf-exp-row { display:grid; grid-template-columns:minmax(240px,1fr) 2fr 240px; gap:var(--sp-1); align-items:center; font-size:var(--fs-body); padding:var(--sp-half) 0; }
.pf-exp-label { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pf-exp-pct { color:var(--muted); }
.pf-nd-excerpt { font-size:var(--fs-body); line-height:1.55; }
.pf-nd-item { border-radius:var(--radius); }
.pf-nd-item:hover,.pf-nd-item:focus-within { background:var(--surface); }
.pf-nd-row { display:grid; grid-template-columns:240px 1fr 240px 240px; gap:var(--sp-1); align-items:center; font-size:var(--fs-body); padding:var(--sp-half) 0; }
.pf-nd-ticker { font-family:var(--mono); }
.pf-nd-wf { display:none; gap:var(--sp-1); flex-wrap:wrap; padding:var(--sp-half) 0 var(--sp-2); }
.pf-nd-item:hover .pf-nd-wf,.pf-nd-item:focus-within .pf-nd-wf { display:flex; }
.pf-nd-memo-h { margin-top:var(--sp-3); }
.pfr-bets ol { margin:var(--sp-1) 0 0 var(--sp-5); padding:0; }
.pfr-bets li { margin:0 0 var(--sp-2); font-size:var(--fs-body); line-height:1.5; }
.pfr-bets .pfr-bet-nums,.pfr-top,.pts-excluded,.pfc-diag,.ptc-finding-rationale { color:var(--muted); font-size:var(--fs-caption); }
.pfr-uw { width:100%; height:auto; display:block; margin-top:var(--sp-1); }
.pfr-uw .pfr-grid { fill:none; stroke:var(--border); stroke-width:1px; stroke-dasharray:2 3; }.pfr-uw .pfr-axis-label { fill:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); }.pfr-uw .pfr-axis-start { text-anchor:start; }.pfr-uw .pfr-axis-middle { text-anchor:middle; }.pfr-uw .pfr-axis-end { text-anchor:end; }.pfr-uw .pfr-area { fill:var(--bad); fill-opacity:.16; stroke:none; }.pfr-uw .pfr-line { fill:none; stroke:var(--bad); stroke-width:2px; stroke-linejoin:round; stroke-linecap:round; }
.pfr-tops { margin-top:var(--sp-2); }
.pfr-run { display:flex; align-items:center; gap:var(--sp-1); flex-wrap:wrap; margin:var(--sp-1) 0 var(--sp-3); }
.pfr-run select { font-size:var(--fs-body); }
.pfr-log { display:none; max-height:240px; overflow:auto; margin:0 0 var(--sp-3); }
.pfc-scroll { overflow-x:auto; margin-top:var(--sp-2); }
.pfc-table { border-collapse:collapse; font-family:var(--mono); font-size:var(--fs-caption); }
.pfc-table th { font-weight:600; color:var(--muted); padding:var(--sp-half) var(--sp-1); text-align:center; }
.pfc-table th.pfc-row-h { text-align:right; }
.pfc-cell { padding:var(--sp-half) var(--sp-1); text-align:center; font-variant-numeric:tabular-nums; min-width:34px; }
.pfc-c1 { background:color-mix(in srgb,var(--warn) 10%,transparent); }.pfc-c2 { background:color-mix(in srgb,var(--warn) 24%,transparent); }.pfc-c3 { background:color-mix(in srgb,var(--bad) 30%,transparent); }.pfc-neg { background:color-mix(in srgb,var(--ok) 14%,transparent); }
.pfc-clusters { display:flex; flex-direction:column; gap:var(--sp-1); margin:var(--sp-2) 0 0; }.pts-table,.pfm-table,.rrg-table { margin-top:var(--sp-1); }.pfm-table { max-width:340px; }
.pfr-coverage-warn { font-size:var(--fs-body); margin:var(--sp-2) 0; }
.ptc-findings { display:flex; flex-direction:column; gap:var(--sp-2); margin-top:var(--sp-2); }.ptc-finding { border-left:2px solid var(--warn); padding-left:var(--sp-2); }.ptc-finding-bad { border-left-color:var(--bad); }.ptc-finding-head { font-size:var(--fs-body); }
.rrg-mismatch { max-width:340px; }.rrg-chips { display:inline-flex; gap:var(--sp-1); flex-wrap:wrap; vertical-align:middle; }.rrg-score { margin-right:var(--sp-2); }.pfr-naked-chips { display:flex; flex-wrap:wrap; gap:var(--sp-1); margin:var(--sp-2) 0 var(--sp-3); }
"""

_CONSOLE = r"""
.pf-perf-blockers { margin:var(--sp-2) 0; padding-left:var(--sp-4); font-size:var(--fs-body); line-height:1.5; }.pf-quiet-details { margin-top:var(--sp-1); }.pf-quiet-details>summary { color:var(--muted); cursor:pointer; font-size:var(--fs-caption); padding:var(--sp-half) 0; }
.console-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); gap:var(--sp-2); align-items:start; }
.console-grid .console-sec,.hc-card { min-width:0; }.console-grid .console-sec.csec-wide { grid-column:1/-1; }
.console-sec>.panel { margin:0; padding:0; background:transparent; border:0; border-radius:0; box-shadow:none; }
.hc-h { margin:0; }.hc-tabs { display:flex; flex-wrap:wrap; gap:var(--sp-1); margin:0 0 var(--sp-2); }.hc-pane[hidden] { display:none; }
@media (max-width:47.5rem) { .console-grid { grid-template-columns:minmax(0,1fr); }.console-sec { min-width:0; max-width:100%; } }
"""

_POSITIONING = r"""
.pos-intent-quote { margin-top:var(--sp-2); }
.pos-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); gap:var(--sp-4); align-items:start; }.pos-grid .pos-span { grid-column:1/-1; }.pos-dim { display:flex; gap:var(--sp-1); align-items:baseline; padding:var(--sp-1) 0; border-bottom:1px dashed var(--border); font-size:var(--fs-body); }.pos-dim:last-child { border-bottom:none; }.pos-dim .lbl { min-width:240px; color:var(--muted); }.pos-dim .val { font-family:var(--mono); }.pos-form-grid input,.pos-form-grid select,.pos-narrative { background:var(--paper); color:var(--fg); border:1px solid var(--border); border-radius:var(--radius); padding:var(--sp-1) var(--sp-2); font-size:var(--fs-body); box-sizing:border-box; }.pos-form-grid { display:grid; grid-template-columns:240px 1fr 1fr; gap:var(--sp-1) var(--sp-2); align-items:center; font-size:var(--fs-body); }.pos-form-grid .hdr { color:var(--muted); font-size:var(--fs-caption); }.pos-form-grid input,.pos-form-grid select,.pos-narrative { width:100%; }.pos-form-grid input { font-family:var(--mono); }.pos-narrative { font-family:inherit; min-height:240px; margin-top:var(--sp-1); }.pos-diff { font-size:var(--fs-caption); color:var(--muted); font-family:var(--mono); }.pos-degraded { margin-top:var(--sp-2); font-size:var(--fs-caption); color:var(--muted); display:flex; flex-wrap:wrap; align-items:baseline; gap:var(--sp-1); }.pos-degraded details { flex-basis:100%; }.pos-degraded summary { cursor:pointer; }.pos-degraded ul { margin:var(--sp-1) 0 0 var(--sp-4); font-family:var(--mono); }.pos-error { color:var(--bad); font-size:var(--fs-body); margin-top:var(--sp-2); white-space:pre-wrap; }.pos-actions { display:flex; gap:var(--sp-2); margin-top:var(--sp-3); align-items:center; }
"""

_LIFECYCLE = r"""
.plc-timeline { list-style:none; margin:var(--sp-2) 0 0; padding:0; }.plc-timeline li { position:relative; padding:0 0 var(--sp-4) var(--sp-5); border-left:2px solid var(--border); margin-left:var(--sp-1); }.plc-timeline li:last-child { padding-bottom:var(--sp-half); }.plc-timeline li::before { content:""; position:absolute; left:-6px; top:var(--sp-1); width:var(--sp-2); height:var(--sp-2); border-radius:var(--radius-full); background:var(--muted); border:2px solid var(--surface); }.plc-timeline li.open::before { background:var(--ok); }.plc-head { display:flex; align-items:baseline; gap:var(--sp-1); flex-wrap:wrap; }.plc-dates { font-family:var(--mono); font-weight:600; font-size:var(--fs-body); }.plc-price,.plc-meta,.plc-note { color:var(--muted); font-size:var(--fs-caption); }.plc-price { font-family:var(--mono); }.plc-meta { margin-top:var(--sp-half); }.plc-thesis { font-size:var(--fs-caption); line-height:1.5; margin:var(--sp-1) 0 0; color:var(--muted); }.plc-conds { margin:var(--sp-1) 0 0; padding-left:var(--sp-4); font-size:var(--fs-caption); color:var(--muted); }.plc-conds li { padding:var(--sp-half) 0; border:none; margin:0; }.plc-conds li::before { display:none; }.plc-grade { margin-top:var(--sp-2); display:grid; gap:var(--sp-1); max-width:340px; }.plc-grade textarea,.plc-grade select { width:100%; box-sizing:border-box; }.plc-grade .plc-grade-row { display:flex; gap:var(--sp-2); align-items:center; }.plc-lessons { font-size:var(--fs-caption); line-height:1.5; margin:var(--sp-1) 0 0; }
"""

_ALLOCATION = r"""
.alloc-grid { display:flex; flex-direction:column; gap:var(--sp-3); }.alloc-cash-form,.alloc-actions,.posture-actions { display:flex; flex-wrap:wrap; gap:var(--sp-2); align-items:center; }.alloc-cash-form { margin-bottom:var(--sp-2); }.alloc-cash-form input[type=number] { width:240px; }.alloc-cash-form input[type=text] { width:280px; }.alloc-error { color:var(--bad); font-size:var(--fs-body); margin-top:var(--sp-1); white-space:pre-wrap; }.alloc-plan-row { display:flex; flex-wrap:wrap; align-items:baseline; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:1px dashed var(--border); }.alloc-plan-row:last-child { border-bottom:none; }.alloc-alt-grid,.risk-cat-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); gap:var(--sp-3); align-items:start; }.alloc-actions,.posture-actions { margin-top:var(--sp-3); }.cr-receipt { color:var(--muted); font-size:var(--fs-caption); margin:var(--sp-2) 0 0; }.alloc-compare-out { margin-top:var(--sp-2); font-size:var(--fs-body); }.alloc-compare-table { width:100%; border-collapse:collapse; font-size:var(--fs-body); }.alloc-compare-table th,.alloc-compare-table td { padding:var(--sp-1) var(--sp-2); text-align:left; border-bottom:1px solid var(--border); }.alloc-fallback-banner { margin-bottom:var(--sp-2); }.alloc-rationale { margin-top:var(--sp-2); }.alloc-rationale>summary { cursor:pointer; color:var(--fg); font-weight:600; padding:var(--sp-2) 0; }.risk-cat { padding:var(--sp-1) 0; }.risk-cat h4 { margin:0 0 var(--sp-1); font-size:var(--fs-body); }.risk-row { display:flex; justify-content:space-between; gap:var(--sp-2); padding:var(--sp-half) 0; font-size:var(--fs-body); }.cc-alloc-today { display:flex; align-items:baseline; gap:var(--sp-2); margin:0 0 var(--sp-3); font-size:var(--fs-body); }
"""

_DECISIONS = r"""
.dl-list { list-style:none; margin:0; padding:0; }.dl-row { border-top:1px solid var(--border); }.dl-row:first-child { border-top:0; }
.dl-row summary { padding:var(--sp-2) 0; cursor:pointer; }.dl-line { display:inline-grid; width:calc(100% - var(--sp-4)); vertical-align:top; grid-template-columns:7rem minmax(10rem,15rem) minmax(0,1fr) 7rem; gap:var(--sp-3); align-items:baseline; }
.dl-date { color:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); }.dl-what { font-size:var(--fs-body); min-width:0; }.dl-why { color:var(--muted); font-size:var(--fs-body); min-width:0; }.dl-outcome { font-size:var(--fs-caption); text-align:right; }
.dl-detail { padding:0 0 var(--sp-3) calc(7rem + var(--sp-3)); max-width:48rem; font-size:var(--fs-body); }.dl-leg { margin:var(--sp-2) 0 var(--sp-half); font-size:var(--fs-caption); color:var(--muted); }.dl-body { line-height:1.5; }
.dl-more { margin-top:var(--sp-3); }.dl-more>summary { color:var(--muted); cursor:pointer; font-size:var(--fs-body); }.dl-imports { display:flex; flex-wrap:wrap; gap:var(--sp-1) var(--sp-3); list-style:none; margin:var(--sp-2) 0 0; padding:0; color:var(--muted); font-size:var(--fs-caption); }.dl-foot { margin:var(--sp-3) 0 0; font-size:var(--fs-caption); }
details.console-sec>summary { cursor:pointer; }details.console-sec[open]>summary { margin-bottom:var(--sp-2); }details.jr-body>summary { cursor:pointer; }
@media (max-width:75rem) { .dl-line { grid-template-columns:minmax(0,1fr) auto; gap:var(--sp-half) var(--sp-2); }.dl-what { grid-column:1; grid-row:1; }.dl-outcome { grid-column:2; grid-row:1; }.dl-why { grid-column:1/-1; }.dl-date { grid-column:1/-1; }.dl-detail { padding-left:0; } }
.ad-table td,.ad-timeline td { vertical-align:middle; }.ad-note { font-size:var(--fs-caption); margin:0 0 var(--sp-2); }.ad-score { color:var(--warn); font-variant-numeric:tabular-nums; margin-right:var(--sp-2); }.ad-chip { margin:var(--sp-half) var(--sp-1) var(--sp-half) 0; }.ad-mismatch { max-width:340px; }.ad-aligned { font-size:var(--fs-caption); }.ad-editor { display:flex; align-items:center; gap:var(--sp-2); flex-wrap:wrap; font-size:var(--fs-caption); padding:var(--sp-1) 0; }.ad-editor span,.ad-timeline td.when,.adc-kpis,.adc-line,.adc-sub,.sk-lbl,.cpnl-line { color:var(--muted); }.ad-editor select,.ad-editor input { padding:var(--sp-half) var(--sp-1); font-size:var(--fs-caption); }.ad-editor input.ad-target { width:240px; }.ad-editor input.ad-note-input { flex:1; min-width:240px; }.ad-timeline td.tk { font-weight:600; white-space:nowrap; font-family:var(--mono); }.ad-timeline td.when { white-space:nowrap; }.adc-kpis { display:flex; gap:var(--sp-5); flex-wrap:wrap; margin:var(--sp-half) 0 var(--sp-3); font-size:var(--fs-body); }.adc-kpi b { color:var(--fg); font-variant-numeric:tabular-nums; margin-right:var(--sp-1); }.adc-table { margin-bottom:var(--sp-3); }.adc-line { font-size:var(--fs-caption); margin:var(--sp-1) 0; }.adc-sub { font-size:var(--fs-body); font-weight:600; text-transform:uppercase; letter-spacing:.05em; margin:var(--sp-3) 0 var(--sp-1); }.ad-body { font-size:var(--fs-body); line-height:1.5; }.adc-spark { width:100%; max-width:340px; height:auto; aspect-ratio:308/56; display:block; margin:var(--sp-half) 0 var(--sp-2); }.adc-trend th,.adc-trend td { padding-top:var(--sp-half); padding-bottom:var(--sp-half); }.adc-trend sup { color:var(--muted); font-size:var(--fs-caption); }.sk-kpis .adc-kpi { display:flex; flex-direction:column; gap:var(--sp-half); }.sk-val { font-variant-numeric:tabular-nums; font-size:var(--fs-body); }.sk-lbl { font-size:var(--fs-caption); text-transform:uppercase; letter-spacing:.04em; }.sk-read { font-size:var(--fs-body); color:var(--fg); margin:var(--sp-half) 0 var(--sp-3); }.cpnl-hoist { margin:0 0 var(--sp-3); }.cpnl-hoist .adc-kpis { margin:0; }.cpnl-line { font-size:var(--fs-caption); margin:var(--sp-1) 0; }.cpnl-line b { color:var(--fg); font-variant-numeric:tabular-nums; }.cpnl-list { display:flex; flex-direction:column; gap:var(--sp-half); }.cpnl-unmute-btn { margin-left:var(--sp-1); }
.adc-spark .adc-trend-line { fill:none; stroke:var(--accent); stroke-width:2px; }.adc-spark .adc-trend-midline { fill:none; stroke:var(--border); stroke-width:1px; stroke-dasharray:3 3; }.adc-spark .adc-dot { stroke:var(--accent); }.adc-spark .adc-dot-confident { fill:var(--accent); stroke-width:1px; }.adc-spark .adc-dot-thin { fill:var(--bg); stroke-width:1px; }
"""


_SIZING_INTENT_REVIEW = r"""
* { box-sizing:border-box; }
.sir-body { margin:0; padding:var(--sp-4) var(--sp-5) var(--sp-6); background:var(--bg); color:var(--fg); }
.sir-main { max-width:68rem; margin:0 auto; }
.sir-back { color:var(--accent); font-size:var(--fs-caption); }
.sir-head { margin:var(--sp-4) 0 var(--sp-4); }.sir-head h1 { margin:var(--sp-half) 0; font-size:var(--fs-display); }.sir-sub,.sir-help,.sir-boundary { color:var(--muted); font-size:var(--fs-body); line-height:1.5; }.sir-status { margin-bottom:var(--sp-3); }.sir-status-line { margin:var(--sp-half) 0 0; display:flex; align-items:center; gap:var(--sp-2); flex-wrap:wrap; }.sir-state-key { margin:var(--sp-1) 0 0; color:var(--muted); font-size:var(--fs-caption); }.sir-section { margin-bottom:var(--sp-3); }.sir-facts { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-2) var(--sp-4); margin:var(--sp-3) 0; }.sir-fact { min-width:0; border-bottom:1px solid var(--border); padding-bottom:var(--sp-1); }.sir-fact dt { color:var(--muted); font-size:var(--fs-caption); }.sir-fact dd { margin:var(--sp-half) 0 0; overflow-wrap:anywhere; font-family:var(--mono); font-size:var(--fs-body); }.sir-narrative { margin-top:var(--sp-3); }.sir-narrative p:last-child { margin-bottom:0; white-space:pre-wrap; }.sir-form-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:var(--sp-2); }.sir-form-grid label,.sir-payload-label { display:grid; gap:var(--sp-half); color:var(--muted); font-size:var(--fs-caption); }.sir-form-grid input,.sir-form-grid select,.sir-payload-label + textarea { width:100%; }.sir-payload-label { margin-top:var(--sp-3); }.sir-payload-label + textarea { min-height:14rem; font-family:var(--mono); line-height:1.5; }.sir-actions { display:flex; gap:var(--sp-2); align-items:center; flex-wrap:wrap; margin-top:var(--sp-3); }.sir-error { min-height:1.5em; color:var(--bad); margin:var(--sp-2) 0 0; }.sir-result { color:var(--ok); font-size:var(--fs-body); }.sir-boundary { margin-bottom:0; }
@media (max-width:700px) { .sir-body { padding:var(--sp-3) var(--sp-3) var(--sp-5); }.sir-facts,.sir-form-grid { grid-template-columns:1fr; }.sir-form-grid input,.sir-form-grid select,.sir-payload-label + textarea { font-size:var(--mobile-control-font-size); }.sir-actions .k-btn { min-height:44px; } }
"""


def portfolio_css() -> str:
    return _block(_PORTFOLIO)


def console_css() -> str:
    return _block(_CONSOLE)


def positioning_css() -> str:
    return _block(_POSITIONING)


def lifecycle_css() -> str:
    return _block(_LIFECYCLE)


def allocation_css() -> str:
    return _block(_ALLOCATION)


def decisions_css() -> str:
    return _block(_DECISIONS)


def sizing_intent_review_css() -> str:
    """Registered visual master for the standalone sizing-intent review page."""

    return _block(_SIZING_INTENT_REVIEW)


_POSITIONING_REPORT = r"""
.prp-wrap { display:flex; flex-direction:column; gap:var(--sp-4); max-width:1440px; margin:0 auto; padding:var(--sp-3) var(--sp-4) var(--sp-5); }
.prp-ic-shell { display:grid; grid-template-columns:minmax(0,1fr) 268px; gap:var(--sp-5); align-items:start; }
.prp-ic-main { display:flex; flex-direction:column; gap:var(--sp-5); min-width:0; }
.prp-ic-rail { position:sticky; top:calc(var(--header-height) + var(--sp-3)); display:flex; flex-direction:column; gap:var(--sp-3); border-left:1px solid var(--border); padding-left:var(--sp-4); min-width:0; }
.prp-mast { position:relative; padding-bottom:var(--sp-3); border-bottom:1px solid var(--border); }
.prp-mast::after { content:""; position:absolute; left:0; bottom:-1px; width:84px; border-top:2px solid var(--mark); }
.prp-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:baseline; gap:var(--sp-2); }
.prp-title { margin:var(--sp-1) 0 0; font-size:var(--fs-display); font-weight:600; color:var(--fg); letter-spacing:-0.01em; }
.prp-meta { margin:var(--sp-1) 0 0; font-size:var(--fs-caption); color:var(--muted); font-family:var(--mono); }
.prp-band { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:var(--sp-3); padding:var(--sp-3) 0 0; margin-top:var(--sp-3); border-top:1px solid var(--border); }
.prp-band-cell { min-width:0; }
.prp-band-label { display:inline-flex; align-items:center; gap:var(--sp-half); }
.prp-band-val { display:block; font-family:var(--mono); font-size:var(--fs-title); font-weight:600; font-variant-numeric:tabular-nums; margin-top:var(--sp-1); color:var(--fg); }
.prp-band-sub { display:block; font-size:var(--fs-caption); color:var(--muted); margin-top:var(--sp-half); line-height:1.4; }
.prp-act { display:flex; flex-direction:column; gap:var(--sp-3); padding-top:var(--sp-4); border-top:1px solid var(--border); min-width:0; }
.prp-act:first-of-type { border-top:0; padding-top:0; }
.prp-act-top { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:var(--sp-3); align-items:start; }
.prp-act-top .k-label { display:block; }
.prp-act-title { margin:var(--sp-half) 0 var(--sp-1); font-size:var(--fs-title); font-weight:600; color:var(--fg); display:flex; align-items:center; flex-wrap:wrap; gap:var(--sp-1); }
.prp-prose { margin:0; font-family:var(--serif); font-size:var(--fs-body); line-height:1.55; color:var(--fg-soft); max-width:none; }
.prp-prose strong { color:var(--fg); font-weight:600; }
.prp-card { display:flex; flex-direction:column; gap:0; padding:0; }
.prp-card-head { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-2); padding:var(--sp-2) var(--sp-3); background:var(--paper); border-bottom:1px solid var(--border); min-width:0; flex-wrap:wrap; }
.prp-card-title { margin:0; font-size:var(--fs-body); font-weight:600; color:var(--fg); display:inline-flex; align-items:center; }
.prp-pane-inner { padding:var(--sp-3); display:flex; flex-direction:column; gap:var(--sp-2); }
.prp-grid-2 { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-3); align-items:start; }
.prp-grid-top { display:grid; grid-template-columns:minmax(0,1.28fr) minmax(0,1fr); gap:var(--sp-3); align-items:stretch; }
.prp-grid-spatial { display:grid; grid-template-columns:minmax(0,1.35fr) minmax(0,1fr); gap:var(--sp-3); align-items:start; }
.prp-stress-bar-row { display:grid; grid-template-columns:minmax(0,1.25fr) auto 190px auto; align-items:center; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:1px solid var(--hairline); font-size:var(--fs-caption); }
.prp-stress-bar-row:last-child { border-bottom:0; }
.prp-div-bars { display:flex; align-items:center; gap:var(--sp-1); }
.prp-div-neg-track { width:72px; height:8px; background:var(--paper); border-radius:var(--radius-full); display:flex; justify-content:flex-end; overflow:hidden; flex:none; }
.prp-div-neg-fill { height:100%; background:var(--bad); border-radius:var(--radius-full); }
.prp-div-pos-track { width:34px; height:8px; background:var(--paper); border-radius:var(--radius-full); overflow:hidden; flex:none; }
.prp-div-pos-fill { height:100%; background:var(--ok); border-radius:var(--radius-full); }
.prp-div-val { font-family:var(--mono); font-size:var(--fs-caption); font-weight:600; font-variant-numeric:tabular-nums; min-width:38px; text-align:right; }
.prp-crisis-toggles { display:flex; flex-wrap:wrap; gap:var(--sp-1); align-items:center; }
.prp-cr-toggle { display:inline-flex; align-items:center; gap:var(--sp-1); padding:var(--sp-1) var(--sp-2); background:var(--surface); border:1px solid var(--border); border-radius:var(--radius-full); color:var(--fg-soft); cursor:pointer; font-size:var(--fs-caption); font-weight:600; transition:border-color var(--transition),background var(--transition),color var(--transition); }
.prp-cr-toggle:hover { border-color:var(--border-2); color:var(--fg); }
.prp-cr-toggle[aria-pressed="true"] { border-color:var(--accent); color:var(--fg); background:var(--accent-soft); }
.prp-cr-dd { font-family:var(--mono); font-variant-numeric:tabular-nums; }
.prp-dual-row { display:grid; grid-template-columns:minmax(0,1.1fr) minmax(0,1.2fr) 48px; align-items:center; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:1px solid var(--hairline); font-size:var(--fs-caption); }
.prp-dual-row:last-child { border-bottom:0; }
.prp-dual-bars { display:flex; flex-direction:column; gap:3px; }
.prp-dual-line { display:flex; align-items:center; gap:var(--sp-1); }
.prp-dual-track { flex:1; height:6px; background:var(--paper); border-radius:var(--radius-full); overflow:hidden; }
.prp-dual-wt { height:100%; background:var(--accent); opacity:0.45; border-radius:var(--radius-full); }
.prp-dual-rk { height:100%; background:var(--accent); border-radius:var(--radius-full); }
.prp-dual-rk-hi { background:var(--bad); }
.prp-dual-rk-lo { background:var(--ok); }
.prp-dual-num { width:40px; text-align:right; font-family:var(--mono); font-variant-numeric:tabular-nums; }
.prp-stack-bar { display:flex; height:10px; border-radius:var(--radius-full); overflow:hidden; gap:1px; background:var(--paper); }
.prp-stack-seg-0 { background:var(--accent); }
.prp-stack-seg-1 { background:var(--series-spy); }
.prp-stack-seg-2 { background:var(--ok); }
.prp-stack-seg-3 { background:var(--series-qqq); }
.prp-stack-seg-4 { background:var(--warn); }
.prp-stack-seg-unattr { background:repeating-linear-gradient(45deg,var(--border-2),var(--border-2) 3px,var(--paper) 3px,var(--paper) 6px); }
.prp-factor-row { display:grid; grid-template-columns:116px minmax(0,1fr) 52px; align-items:center; gap:var(--sp-2); padding:var(--sp-half) 0; font-size:var(--fs-caption); }
.prp-factor-track { height:6px; background:var(--paper); border-radius:var(--radius-full); overflow:hidden; }
.prp-factor-fill { height:100%; background:var(--accent); border-radius:var(--radius-full); }
.prp-factor-fill-warn { background:var(--warn); }
.prp-factor-fill-bad { background:var(--bad); }
.prp-factor-fill-ok { background:var(--ok); }
.prp-pctl-wrap { display:inline-flex; align-items:center; gap:var(--sp-1); }
.prp-pctl-track { width:44px; height:4px; background:var(--paper); border-radius:var(--radius-full); overflow:hidden; display:inline-block; vertical-align:middle; }
.prp-pctl-fill { height:100%; background:var(--accent); border-radius:var(--radius-full); display:block; }
.prp-pctl-hi { background:var(--bad); }
.prp-pctl-lo { background:var(--ok); }
.prp-svg { max-width:100%; height:auto; display:block; font-family:var(--sans); margin:0 auto; }
.prp-tbl-wrap { overflow-x:auto; max-inline-size:100%; border:1px solid var(--hairline); border-radius:var(--radius); background:var(--surface); }
.prp-tbl { width:100%; border-collapse:separate; border-spacing:0; font-size:var(--fs-caption); }
.prp-tbl th { background:var(--paper); color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:0.04em; text-align:left; padding:var(--sp-1) var(--sp-2); border-bottom:1px solid var(--border); white-space:nowrap; }
.prp-tbl td { padding:var(--sp-2); border-bottom:1px solid var(--hairline); color:var(--fg-soft); vertical-align:middle; }
.prp-tbl tbody tr:hover td { background:var(--paper); }
.prp-tbl tr:last-child td { border-bottom:0; }
.prp-tbl th.num, .prp-tbl td.num { text-align:right; font-family:var(--mono); font-variant-numeric:tabular-nums; white-space:nowrap; }
.prp-tbl td.mono { font-family:var(--mono); color:var(--fg); white-space:nowrap; }
.prp-mini-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:var(--sp-2); }
.prp-mini-cell { background:var(--paper); border:1px solid var(--hairline); border-radius:var(--radius); padding:var(--sp-2); }
.prp-mini-head { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-1); }
.prp-mini-val { font-family:var(--mono); font-size:var(--fs-body); font-weight:600; color:var(--fg); margin-top:var(--sp-half); font-variant-numeric:tabular-nums; }
.prp-mini-why { font-size:var(--fs-caption); color:var(--muted); margin-top:2px; line-height:1.35; }
.prp-note { margin:0; font-size:var(--fs-caption); color:var(--muted); line-height:1.45; }
.prp-legend { display:flex; flex-wrap:wrap; gap:var(--sp-3); font-size:var(--fs-caption); color:var(--muted); }
.prp-dot { display:inline-block; width:var(--dot-size); height:var(--dot-size); border-radius:var(--radius-full); margin-right:var(--sp-1); vertical-align:middle; }
.prp-act-nav { display:flex; flex-direction:column; gap:0; }
.prp-act-link { display:flex; justify-content:space-between; align-items:baseline; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:1px solid var(--hairline); text-decoration:none; color:var(--fg-soft); font-size:var(--fs-caption); }
.prp-act-link:hover { color:var(--accent); }
.prp-triage-list { list-style:none; margin:var(--sp-2) 0 0; padding:0; display:flex; flex-direction:column; gap:var(--sp-2); }
.prp-triage-item { font-size:var(--fs-caption); line-height:1.45; color:var(--fg-soft); padding-bottom:var(--sp-1); border-bottom:1px dashed var(--hairline); }
.prp-triage-item:last-child { border-bottom:0; padding-bottom:0; }
.prp-triage-head { display:flex; align-items:baseline; justify-content:space-between; gap:var(--sp-1); color:var(--fg); font-weight:600; }
.prp-triage-title { display:inline-flex; align-items:baseline; gap:var(--sp-1); min-width:0; }
.prp-triage-act { font-family:var(--mono); font-size:var(--fs-caption); color:var(--accent); text-decoration:none; white-space:nowrap; flex:none; }
.prp-triage-act:hover { text-decoration:underline; }
.prp-receipt-list { display:flex; flex-direction:column; gap:var(--sp-1); margin-top:var(--sp-2); font-size:var(--fs-caption); color:var(--fg-soft); }
.prp-receipt-item { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-2); }
.prp-fold { border-top:1px solid var(--hairline); padding-top:var(--sp-2); }
.prp-fold > summary { color:var(--accent); font-size:var(--fs-caption); font-weight:600; padding:var(--sp-1) 0; }
.prp-wf-row { display:grid; grid-template-columns:3.5rem 2.8rem minmax(0,1fr) 3.8rem 3.4rem; gap:var(--sp-2); align-items:center; padding:var(--sp-half) 0; border-bottom:1px solid var(--hairline); font-size:var(--fs-caption); }
.prp-wf-row:last-child { border-bottom:0; }
.prp-wf-bar-wrap { height:8px; background:var(--hairline); border-radius:var(--radius-full); overflow:hidden; }
.prp-wf-bar { height:100%; border-radius:var(--radius-full); background:var(--bad); }
.prp-wf-bar-pos { background:var(--ok); }
.prp-corr-tbl { width:100%; border-collapse:collapse; font-size:var(--fs-caption); text-align:center; }
.prp-corr-tbl th { padding:var(--sp-half); color:var(--muted); font-weight:600; font-family:var(--mono); }
.prp-corr-tbl th.row-h { text-align:left; padding-right:var(--sp-1); }
.prp-corr-tbl td { padding:var(--sp-half); border:1px solid var(--bg); font-family:var(--mono); }
.prp-corr-self { background:var(--paper); color:var(--muted); }
.prp-corr-hi { background:color-mix(in srgb,var(--bad) 28%,transparent); color:var(--bad); }
.prp-corr-mid { background:color-mix(in srgb,var(--warn) 20%,transparent); color:var(--warn); }
.prp-corr-lo { background:color-mix(in srgb,var(--accent) 14%,transparent); color:var(--fg-soft); }
.prp-corr-neg { background:color-mix(in srgb,var(--ok) 18%,transparent); color:var(--ok); }
.prp-filter-bar { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-2); flex-wrap:wrap; margin-bottom:var(--sp-2); }
.prp-tablist { display:flex; align-items:center; gap:var(--sp-1); flex-wrap:wrap; }
.prp-tab { position:relative; flex:none; padding:var(--sp-half) var(--sp-2); }
.prp-tab[aria-pressed="true"] { color:var(--accent); border-color:var(--accent); }
.prp-tip-btn { display:inline-flex; align-items:center; justify-content:center; width:var(--icon-size); height:var(--icon-size); margin-left:var(--sp-1); padding:0; border-radius:var(--radius-full); border:1px solid var(--border-2); background:transparent; color:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); font-weight:600; line-height:1; cursor:pointer; vertical-align:middle; transition:color var(--transition),border-color var(--transition); }
.prp-tip-btn:hover, .prp-tip-btn:focus-visible { color:var(--accent); border-color:var(--accent); outline:none; }
.prp-tip-pop { max-width:280px; padding:var(--sp-2) var(--sp-3); background:var(--surface); color:var(--fg-soft); border:1px solid var(--border-2); border-radius:var(--radius); box-shadow:var(--shadow-pop); font-family:var(--sans); font-size:var(--fs-caption); font-weight:400; line-height:1.45; white-space:normal; }
.prp-tip-pop strong { color:var(--fg); font-weight:600; }
@supports (position-area: block-end) { .prp-tip-pop[popover] { inset:auto; margin:var(--sp-1) 0 0; position-area:block-end span-inline-end; position-try-fallbacks:flip-block, flip-inline, flip-block flip-inline; } }
@supports not selector(:popover-open) { .prp-tip-pop[popover]:not(.\:popover-open) { display:none; } }
.prp-foot-drawers { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-3); align-items:start; padding-top:var(--sp-3); border-top:1px solid var(--border); }
.prp-prov-tag { font-family:var(--mono); font-size:var(--fs-caption); padding:0 var(--sp-1); border-radius:var(--radius-sm); border:1px solid var(--border-2); color:var(--muted); white-space:nowrap; display:inline-flex; align-items:center; gap:3px; cursor:help; }
.prp-prov-struct { border-color:color-mix(in srgb,var(--warn) 45%,transparent); color:var(--warn); }
.prp-prov-ols { border-color:color-mix(in srgb,var(--accent) 45%,transparent); color:var(--accent); }
.prp-prov-partial { border-style:dashed; border-color:var(--warn); color:var(--warn); }
.prp-dur-strip { display:flex; flex-direction:column; gap:var(--sp-1); padding-bottom:var(--sp-2); border-bottom:1px solid var(--hairline); }
.prp-dur-bar { display:flex; flex-direction:column; gap:var(--sp-2); }
.prp-dur-row { display:flex; flex-direction:column; gap:var(--sp-half); font-size:var(--fs-caption); }
.prp-dur-top { display:flex; justify-content:space-between; align-items:baseline; }
.prp-dur-track { height:8px; background:var(--paper); border-radius:var(--radius-full); overflow:hidden; }
.prp-dur-fill { height:100%; border-radius:var(--radius-full); }
.prp-bench-row { display:flex; justify-content:space-between; align-items:baseline; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:1px dashed var(--hairline); font-size:var(--fs-caption); }
.prp-bench-row:last-child { border-bottom:0; }
@media (max-width:1040px) { .prp-ic-shell { grid-template-columns:1fr; } .prp-ic-rail { position:static; border-left:0; border-top:1px solid var(--border); padding-left:0; padding-top:var(--sp-3); } .prp-act-top, .prp-grid-top, .prp-grid-spatial, .prp-grid-2, .prp-foot-drawers { grid-template-columns:1fr; } .prp-band, .prp-mini-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }
@media (max-width:700px) { .prp-stress-bar-row { grid-template-columns:1fr; } .prp-dual-row { grid-template-columns:1fr; } }
"""


def positioning_report_css() -> str:
    """Stylesheet for the 4-Act IC Memo Portfolio Positioning report."""

    return _block(_POSITIONING_REPORT)


# ===========================================================================
# Analysis, worldview, attribution, and red-team panels
# ===========================================================================

ANALYSIS_STYLE = """<style>
.etfw { display: flex; flex-direction: column; gap: 12px; }
.etfw h4 { margin: 0 0 4px; font-size: var(--fs-caption); color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
.etfw-strip { display: flex; flex-wrap: wrap; gap: 6px; }
.etfw-row { display: grid; grid-template-columns: 120px 1fr; gap: 8px; padding: 4px 0; border-bottom: 1px solid var(--hairline); font-size: var(--fs-body); }
.etfw-row:last-child { border-bottom: none; }
.etfw-row .v { font-family: var(--mono); font-variant-numeric: tabular-nums; }
.etfw-table { width: 100%; border-collapse: collapse; font-size: var(--fs-body); }
.etfw-table td, .etfw-table th { padding: 4px 8px 4px 0; text-align: left; }
.etfw-table td.num { font-family: var(--mono); }
.etfw-miss { color: var(--muted); font-size: var(--fs-body); }
.etfw-src { color: var(--muted); font-size: var(--fs-caption); }
.etfw-verdict { margin-bottom: 6px; }
.rtp-rows { display: flex; flex-direction: column; gap: var(--sp-2); margin: var(--sp-2) 0; }
.rtp-row { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; font-size: var(--fs-body); padding: var(--sp-1) 0; border-bottom: 1px solid var(--border); }
.rtp-note { color: var(--muted); font-size: var(--fs-caption); flex-basis: 100%; margin: 0; }
.rtp-due { font-size: var(--fs-caption); color: var(--muted); margin: var(--sp-1) 0; }
.rtp-scorecard { display: flex; flex-direction: column; gap: var(--sp-2); margin-top: var(--sp-3); }
.rtp-sc-row { display: flex; align-items: baseline; gap: var(--sp-2); font-size: var(--fs-body); }
.rtp-sc-label { font-weight: 600; }
.rtp-sc-detail { color: var(--muted); font-size: var(--fs-caption); flex-basis: 100%; margin: 0; }
.cc-open-loops { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 18px; margin: 0 0 10px; font-size: var(--fs-body); }
.cc-ol-head { color: var(--fg); font-weight: 600; }
.cc-ol-line { color: var(--fg); text-decoration: none; display: inline-flex; align-items: baseline; gap: 6px; }
.cc-ol-line:hover { color: var(--accent); }
.cc-ol-line:hover .cc-ol-count { color: var(--accent); }
.cc-ol-clear { color: var(--muted); }
.cc-ol-escalation { margin: 0 0 8px; }
.cc-ol-escalation a { color: inherit; text-decoration: underline; }
.atr-card { margin-bottom:var(--sp-2); }
.atr-head { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; margin-bottom:4px; }
.atr-ticker { font-family:var(--mono); font-weight:600; }
.atr-alpha { font-family:var(--mono); font-variant-numeric:tabular-nums; font-size:var(--fs-caption); }
.atr-window { color:var(--muted); font-size:var(--fs-caption); font-family:var(--mono); }
.atr-narrative { font-size:var(--fs-body); line-height:1.55; color:var(--fg-soft); margin:0; }
.atr-sub { color:var(--muted); font-size:var(--fs-caption); margin:2px 0 10px; }
.cc-spb-today { display: flex; align-items: baseline; gap: var(--sp-2); flex-wrap: wrap; margin: 0 0 var(--sp-2); }
.cc-spb-today .muted { color: var(--muted); font-size: var(--fs-caption); }
.wv-add { background: var(--surface); border-radius: var(--radius); padding: var(--sp-3) var(--sp-4); margin-bottom: var(--sp-3); }
.wv-add textarea { width: 100%; min-height: 48px; resize: vertical; font-family: var(--sans); font-size: var(--fs-body); }
.wv-add input { width: 100%; margin-top: var(--sp-2); font-family: var(--sans); font-size: var(--fs-caption); }
.wv-add-row { display: flex; align-items: center; gap: var(--sp-2); margin-top: var(--sp-2); flex-wrap: wrap; }
.wv-status { font-size: var(--fs-caption); color: var(--muted); }
.wv-scope { font-family: var(--mono); font-size: var(--fs-caption); color: var(--muted); text-transform: lowercase; }
.wv-prov { font-size: var(--fs-caption); color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
.wv-proposed-badge { font-size: var(--fs-caption); font-weight: 600; color: var(--warn); text-transform: uppercase; letter-spacing: 0.05em; }
.wv-tension { font-size: var(--fs-caption); font-weight: 600; color: var(--warn); text-transform: uppercase; letter-spacing: 0.05em; }
.wv-tension-note { font-size: var(--fs-caption); color: var(--warn); margin-top: var(--sp-1); }
.rt-brief { display: flex; flex-direction: column; gap: var(--sp-3); }
.rt-empty { color: var(--muted); font-size: var(--fs-body); padding: var(--sp-4) 0; }
.rt-group-title { font-size: var(--fs-caption); font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; margin: var(--sp-2) 0 0; }
.rt-item { display: flex; flex-direction: column; gap: var(--sp-2); }
.rt-item-head { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.rt-item-cross { color: var(--fg-soft); font-size: var(--fs-body); font-weight: 600; }
.rt-item .prose { margin-top: var(--sp-1); }
.rt-item .prose p { margin: 0 0 var(--sp-2); }
.rt-actions { display: flex; gap: var(--sp-2); margin-top: var(--sp-1); flex-wrap: wrap; }
.rt-refute-box { flex-basis: 100%; margin-top: var(--sp-1); }
.rt-refute-ta { width: 100%; box-sizing: border-box; min-height: 56px; resize: vertical; font-family: var(--sans); font-size: var(--fs-body); }
.rt-refute-row { display: flex; gap: var(--sp-2); margin-top: var(--sp-2); }
</style>"""


# Kept body-only for allocation_decisions_panel, which wraps this export.
REDTEAM_PNL_CSS = """.rtp-rows { display: flex; flex-direction: column; gap: var(--sp-2); margin: var(--sp-2) 0; }
.rtp-row { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; font-size: var(--fs-body); padding: var(--sp-1) 0; border-bottom: 1px solid var(--border); }
.rtp-note { color: var(--muted); font-size: var(--fs-caption); flex-basis: 100%; margin: 0; }
.rtp-due { font-size: var(--fs-caption); color: var(--muted); margin: var(--sp-1) 0; }
.rtp-scorecard { display: flex; flex-direction: column; gap: var(--sp-2); margin-top: var(--sp-3); }
.rtp-sc-row { display: flex; align-items: baseline; gap: var(--sp-2); font-size: var(--fs-body); }
.rtp-sc-label { font-weight: 600; }
.rtp-sc-detail { color: var(--muted); font-size: var(--fs-caption); flex-basis: 100%; margin: 0; }
"""


# ===========================================================================
# Operations and data-quality diagnostic panels
# ===========================================================================

TRIAGE_STYLE = """<style>
.tri-sub{color:var(--muted);font-size:var(--fs-caption);margin:0 0 var(--sp-3);line-height:1.55;max-width:70ch}.tri-anchor{font-family:var(--mono);font-size:var(--fs-caption);color:var(--muted);white-space:nowrap}.tri-when{color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}.tri-text{background:none;border:none;padding:0;text-align:left;cursor:pointer;font:inherit;color:var(--fg)}.tri-text:hover{color:var(--accent);text-decoration:underline}.tri-acts{display:flex;gap:var(--sp-2);align-items:center;flex-wrap:wrap}.tri-route{font-size:var(--fs-caption);padding-top:3px;padding-bottom:3px}.tri-empty{color:var(--muted);padding:var(--sp-4) 0}.tri-h{font-size:var(--fs-title);font-weight:600;color:var(--fg);margin:var(--sp-4) 0 var(--sp-1);display:flex;align-items:baseline;gap:var(--sp-2)}.tri-resolve-ta{width:100%;min-height:48px;resize:vertical;font-family:var(--sans);font-size:var(--fs-body);margin-bottom:var(--sp-2)}#triage-drawer{top:var(--sp-3);right:var(--sp-3);width:min(420px,92vw);max-height:calc(100vh - var(--sp-3) * 2);max-height:calc(100dvh - var(--sp-3) * 2);padding:var(--sp-4);overflow:auto;gap:var(--sp-3)}#triage-drawer:not([hidden]){display:flex;flex-direction:column}.tri-d-bar{display:flex;align-items:baseline;gap:var(--sp-2)}.tri-d-bar h3{font-size:var(--fs-title);font-weight:600;margin:0;margin-right:auto}.tri-d-close{background:none;border:none;cursor:pointer;color:var(--muted);font-size:var(--fs-display);line-height:1;padding:0 var(--sp-1)}.tri-d-close:hover{color:var(--fg)}.tri-d-meta{color:var(--muted);font-size:var(--fs-caption);font-family:var(--mono);line-height:1.6}.tri-d-sel{color:var(--fg-soft);border-left:2px solid var(--border);padding-left:var(--sp-3)}.tri-d-body{font-size:var(--fs-body);line-height:1.6;color:var(--fg);white-space:pre-wrap}#tri-d-acts{border-top:1px solid var(--hairline);padding-top:var(--sp-3)}
</style>"""


EVALS_STYLE = """<style>
.ev-runbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:10px 14px;margin-bottom:18px;font-size:var(--fs-body)}.ev-capture-group{width:100%}.ev-capture-buttons{display:flex;gap:8px;flex-wrap:wrap;padding-top:8px}.ev-note{font-size:var(--fs-caption)}.ev-log{width:100%;margin:8px 0 0;padding:8px 10px;background:var(--paper);border:1px solid var(--border);border-radius:var(--radius);font-family:var(--mono);font-size:var(--fs-caption);max-height:180px;overflow-y:auto;white-space:pre-wrap}.ev-drawer-row>td{padding:0 0 10px 12px;border:none}.ev-vchip{margin-right:8px;cursor:help}.ev-bad{color:var(--bad);font-weight:600}.ev-warn{color:var(--warn);font-weight:600}.ev-purpose{font-weight:600}.ev-loc{font-family:var(--mono)}
</style>"""

DISCOVERY_STYLE = """<style>
.dq-count{color:var(--muted);font-size:var(--fs-caption)}#dq-list .dq-count{display:none}#dq-list [data-cand-id]{cursor:pointer}#dq-list tr[data-cand-id]:hover>td{background:var(--paper)}.dq-why{color:var(--fg-soft)}.dq-why-line{display:flex;align-items:baseline;gap:var(--sp-2)}.dq-peek{background:none;border:none;color:var(--muted);cursor:pointer;font-size:var(--fs-caption);padding:0}.dq-peek:hover{color:var(--accent)}.dq-detail[hidden]{display:none}.dq-detail td{padding-top:0}.dq-evtable{width:100%;border-collapse:collapse;font-size:var(--fs-caption);font-variant-numeric:tabular-nums;color:var(--muted)}.dq-evtable td{padding:2px var(--sp-2);border:none}.dq-evtable .dq-src{font-family:var(--mono);color:var(--fg-soft)}.dq-acts{display:flex;gap:var(--sp-1);flex-wrap:wrap;align-items:center}.dq-srcwt{width:4.5rem}.dq-cards{display:flex;flex-direction:column;gap:var(--sp-3)}.dq-card-head{display:flex;align-items:center;gap:var(--sp-2);flex-wrap:wrap}.dq-card-head .dq-peek{margin-left:auto}.dq-card-row{display:flex;gap:var(--sp-2);align-items:baseline;margin-top:var(--sp-2);font-size:var(--fs-body)}.dq-card-label{color:var(--muted);font-size:var(--fs-caption);text-transform:uppercase;letter-spacing:.05em;min-width:6.5rem;flex-shrink:0}.dq-card .dq-detail{margin-top:var(--sp-2)}.dq-more{margin-top:var(--sp-3)}.dq-more>summary{cursor:pointer;color:var(--muted);font-size:var(--fs-caption)}.dq-sources{margin-top:var(--sp-3)}.dq-saved{color:var(--ok);font-size:var(--fs-caption);margin-left:var(--sp-2);opacity:0;transition:opacity var(--transition)}.dq-saved.is-on{opacity:1}.dq-log{margin-top:var(--sp-3);max-height:280px;overflow-y:auto;font-family:var(--mono);font-size:var(--fs-caption);color:var(--fg-soft);white-space:pre-wrap;display:none}.dq-log.is-on{display:block}.dq-hint{color:var(--muted);font-size:var(--fs-caption);margin-top:var(--sp-3)}.dq-empty{color:var(--muted);padding:var(--sp-4) 0}.dq-dismiss-label{display:block;color:var(--muted);font-size:var(--fs-caption);margin:var(--sp-2) 0 var(--sp-1)}.dq-dismiss-label:first-child{margin-top:0}.dq-dismiss-ta,.dq-dismiss-revisit{width:100%;box-sizing:border-box;font-family:var(--sans);font-size:var(--fs-body)}.dq-dismiss-ta{min-height:48px;resize:vertical}.dq-dismiss-row{display:flex;gap:var(--sp-2);margin-top:var(--sp-2)}
</style>"""

CRON_HEALTH_STYLE = """<style>
.operations-panel>[role=tabpanel]{min-inline-size:0}.ch-scroll{overflow-x:auto;max-inline-size:100%}.ch-dir{font-weight:600;white-space:nowrap}.ch-dots{white-space:nowrap}.ch-dot{margin:0 1px}.ch-dot-miss{color:var(--border)}.ch-status-ok{color:var(--ok);font-weight:600}.ch-status-fail{color:var(--bad);font-weight:600}.ch-status-miss{color:var(--muted)}.ch-note{margin-top:14px;padding:10px 13px;background:var(--paper);border:1px solid var(--border);border-radius:var(--radius);font-size:var(--fs-body);line-height:1.55}.ch-note code,.ch-alarm code{background:var(--surface);padding:1px 5px;border-radius:var(--radius)}.ch-alarm{margin-bottom:var(--sp-3);line-height:1.55}.ch-alarm strong{display:block;margin-bottom:var(--sp-1)}
</style>"""

MODEL_EVAL_STYLE = """<style>
.me-alarm{display:flex;align-items:center;gap:var(--sp-2);margin-bottom:var(--sp-2)}.me-alarm-chips{display:flex;flex-wrap:wrap;gap:var(--sp-2)}.me-alarm-chip{gap:var(--sp-2)}.me-alarm-cost{font-family:var(--mono)}.me-rollup{font-size:var(--fs-body);margin:0 0 var(--sp-3)}.me-savings{font-family:var(--mono);color:var(--ok);font-weight:600}.me-purpose{font-weight:600}.me-vs{font-weight:400}.me-loc{font-family:var(--mono)}.me-total{font-weight:600}.me-cost-total>td{border-top:2px solid var(--border)}.me-verdicts{width:100%;border-collapse:collapse;font-size:var(--fs-body)}.me-verdicts td{padding:var(--sp-2) var(--sp-3);border-bottom:1px solid var(--border);text-align:left;vertical-align:top}.me-cand{display:inline-flex;align-items:center;gap:var(--sp-2);margin:0 var(--sp-3) var(--sp-1) 0}.me-infra,.me-frame-chip{cursor:help}
</style>"""

GENERIC_STYLES = {
    "validation": "<style>.vi-raw{font-family:var(--mono);font-size:var(--fs-caption);word-break:break-all}.vi-note{margin-top:14px;line-height:1.55}.vi-note code{background:var(--surface);padding:1px 5px;border-radius:var(--radius)}</style>",
    "restatements": "<style>.rs-was{color:var(--muted);text-decoration:line-through}.rs-now{font-weight:600}.rs-up{color:var(--ok)}.rs-down{color:var(--bad)}.rs-note{margin-top:14px;padding:10px 13px;background:var(--paper);border:1px solid var(--border);border-radius:var(--radius);font-size:var(--fs-body);line-height:1.55}.rs-note code{background:var(--surface);padding:1px 5px;border-radius:var(--radius)}.rs-doc{font-size:var(--fs-caption);font-family:var(--mono)}</style>",
    "credibility": "<style>.cred-note{margin-top:14px}.cred-over{color:var(--bad)}.cred-under{color:var(--ok)}.cred-spark{font-weight:600}.cred-thin{color:var(--muted);font-size:var(--fs-caption)}</style>",
    "dcf": "<style>.dcv-ok{color:var(--ok);font-weight:600}.dcv-warn{color:var(--warn);font-weight:600}.dcv-bad{color:var(--bad);font-weight:600}.dcv-muted{color:var(--muted)}.dcv-note{margin-top:14px;padding:10px 13px;background:var(--paper);border:1px solid var(--border);border-radius:var(--radius);font-size:var(--fs-body);line-height:1.55}.dcv-note code{background:var(--surface);padding:1px 5px;border-radius:var(--radius)}</style>",
    "section_coverage": "<style>.sc-matrix.p-table th,.sc-matrix.p-table td{font-size:var(--fs-caption)}.sc-matrix.p-table th{letter-spacing:.05em}.sc-matrix.p-table td{padding:5px 7px;text-align:center;white-space:nowrap}.sc-list{color:var(--muted);font-size:var(--fs-caption)}.sc-filled{color:var(--ok)}.sc-empty{color:var(--muted)}.sc-na{color:var(--border-2)}.sc-noreport{color:var(--warn);font-size:var(--fs-caption)}.sc-gaps{font-variant-numeric:tabular-nums;color:var(--muted)}.sc-note{margin-top:14px;padding:10px 13px;background:var(--paper);border:1px solid var(--border);border-radius:var(--radius);font-size:var(--fs-body);line-height:1.55;color:var(--muted)}</style>",
    "ir": "<style>.ir-cov-table td.tk{font-weight:600;font-family:var(--mono)}.ir-reason{font-size:var(--fs-caption);color:var(--muted);margin-top:3px}.ir-note{margin-top:14px;padding:10px 13px;background:var(--paper);border:1px solid var(--border);border-radius:var(--radius);font-size:var(--fs-body);line-height:1.55}.ir-note code{background:var(--surface);padding:1px 5px;border-radius:var(--radius)}</style>",
    "fact_overrides": "<style>.fov-tick{font-weight:600;white-space:nowrap}.fov-act-replace{color:var(--ok);font-weight:600}.fov-act-drop{color:var(--bad);font-weight:600}.fov-act-qualify{color:var(--warn);font-weight:600}.fov-muted{color:var(--muted)}.fov-src{font-family:var(--mono);font-size:var(--fs-caption);color:var(--muted);white-space:nowrap}</style>",
}

OPERATIONS_STYLE = """<style>
.operations-panel{gap:var(--sp-4)}.operations-related,.operations-tabs,.operations-filter,.ops-attention-actions{display:flex;gap:var(--sp-2);flex-wrap:wrap}.operations-tabs [role=tab],.operations-related .k-btn,.operations-filter .k-chip,.ops-task-card summary,.operations-tab,.ops-attention-actions .k-btn{min-block-size:var(--touch-target-size)}.operations-filter .k-chip:focus-visible{outline:1px solid var(--accent);outline-offset:var(--sp-1)}.ops-summary-grid,.ops-runtime-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:var(--sp-3)}.ops-job-tools{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:end;gap:var(--sp-3)}.ops-job-tools>.k-label{grid-column:1 / -1}.ops-job-tools input{min-block-size:var(--touch-target-size)}.ops-task-list,.ops-task-card,.ops-task-card ol,.ops-attention-list,.ops-attention-card{display:grid;gap:var(--sp-3);min-inline-size:0}.ops-task-facts,.ops-attention-facts,.ops-attention-controls{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:var(--sp-3)}.ops-attention-control{display:grid;gap:var(--sp-1);min-inline-size:0}.ops-attention-control input,.ops-attention-control select{min-block-size:var(--touch-target-size);min-inline-size:0}.ops-attention-card .k-card-meta,.ops-attention-ref{overflow-wrap:anywhere}.operations-panel [role=tabpanel]{display:grid;gap:var(--sp-3);min-inline-size:0}.operations-panel [role=tabpanel][hidden]{display:none}.policy-grid,.policy-scroll,.policy-toolbar,.policy-chips,.policy-stack,.policy-dl{display:grid;gap:var(--sp-3)}.policy-grid,.policy-dl{grid-template-columns:repeat(auto-fit,minmax(240px,1fr))}.policy-scroll{overflow-x:auto}.policy-toolbar{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap}.policy-chips{display:flex;flex-wrap:wrap}.policy-chips-top{margin-top:var(--sp-3)}.policy-stack{grid-template-columns:1fr}.policy-dl{margin:var(--sp-3) 0 0}.policy-events{margin-top:var(--sp-3)}.operations-tab{min-block-size:var(--touch-target-size)}
@media (max-width:48rem){.ops-job-tools,.ops-task-facts,.ops-attention-facts,.ops-attention-controls{grid-template-columns:1fr}.operations-related .k-btn,.operations-filter .k-chip,.ops-attention-actions .k-btn{flex:1 1 auto}}
</style>"""

DCF_GLOBALS_STYLE = """<style>
.dcfg-row { margin-bottom:var(--sp-4); }
.dcfg-controls { display:flex; gap:var(--sp-2); align-items:center; flex-wrap:wrap; }
.dcfg-label { min-inline-size:240px; }
.dcfg-input { inline-size:calc(240px / 3); padding:var(--sp-1) var(--sp-2); }
.dcfg-pct { min-inline-size:calc(240px / 4); }
.dcfg-msg,.dcfg-rebuild-msg { font-size:var(--fs-caption); }
.dcfg-reach { font-size:var(--fs-caption); margin-top:var(--sp-3); }
.dcfg-rebuild-controls { margin-top:var(--sp-2); }
.dcfg-rebuild-log { max-block-size:240px; overflow:auto; white-space:pre-wrap;
  font-family:var(--mono); font-size:var(--fs-body); margin-top:var(--sp-2); }
.dcfg-rebuild-log[hidden] { display:none; }
</style>"""

IR_APPROVAL_STYLE = """<style>
.ir-approval-card { min-width:0; }
.ir-approval-value { min-width:0; overflow-wrap:anywhere; }
</style>"""

VALIDATION_STYLE = GENERIC_STYLES["validation"]
RESTATEMENTS_STYLE = GENERIC_STYLES["restatements"]
CREDIBILITY_STYLE = GENERIC_STYLES["credibility"]
DCF_STYLE = GENERIC_STYLES["dcf"]
SECTION_COVERAGE_STYLE = GENERIC_STYLES["section_coverage"]
IR_STYLE = GENERIC_STYLES["ir"]
FACT_OVERRIDES_STYLE = GENERIC_STYLES["fact_overrides"]
