"""Visual master for the Portfolio panel family.

Consumers in this family own data, markup, and JavaScript hooks.  All visual
CSS is composed here so palette, type, spacing, geometry, and control choices
remain reviewable in one place.
"""

from __future__ import annotations


def _block(css: str) -> str:
    return f"<style>{css.strip()}</style>"


_PORTFOLIO = r"""
.pf-excluded-note { margin-top:var(--sp-2); }
.pf-start-log { display:block; max-block-size:var(--grid-card-sm); overflow:auto; }
.pf-start-log[hidden] { display:none; }
.pf-tracker-banner { border-left: var(--bw-thick) solid var(--warn); }
.pf-tracker-actions { display:flex; align-items:center; gap:var(--sp-3); flex-wrap:wrap; margin:var(--sp-3) 0 0; }
.pf-legend { display:flex; gap:var(--sp-5); flex-wrap:wrap; margin:var(--sp-half) 0 var(--sp-3); font-size:var(--fs-body); }
.pf-chip { display:inline-flex; align-items:center; gap:var(--sp-1); color:var(--muted); }
.pf-chip strong { color:var(--fg); font-variant-numeric:tabular-nums; }
.pf-swatch { width:var(--sp-2); height:var(--sp-2); border-radius:var(--radius); display:inline-block; }
.pf-swatch-portfolio { background:var(--fg); }.pf-swatch-spy { background:var(--series-spy); }.pf-swatch-qqq { background:var(--series-qqq); }.pf-swatch-policy { background:var(--series-policy); }
.pf-chart { width:100%; height:auto; display:block; }
.pf-chart .pf-grid { fill:none; stroke:var(--border); stroke-width:var(--bw-thin); stroke-dasharray:2 3; }
.pf-chart .pf-grid-zero { fill:none; stroke:var(--border-2); stroke-width:var(--bw-thin); }
.pf-chart .pf-axis-label { fill:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); }
.pf-chart .pf-axis-start { text-anchor:start; }.pf-chart .pf-axis-middle { text-anchor:middle; }.pf-chart .pf-axis-end { text-anchor:end; }
.pf-chart .pf-series { fill:none; stroke-linejoin:round; stroke-linecap:round; }
.pf-chart .pf-series-portfolio { stroke:var(--fg); stroke-width:var(--bw-thick); }.pf-chart .pf-series-spy { stroke:var(--series-spy); stroke-width:var(--bw-thin); }.pf-chart .pf-series-qqq { stroke:var(--series-qqq); stroke-width:var(--bw-thin); }.pf-chart .pf-series-policy { stroke:var(--series-policy); stroke-width:var(--bw-thin); }
.pf-policy { font-size:var(--fs-caption); margin:var(--sp-3) 0 0; }
.pf-warn { color:var(--warn); }
.pf-alloc-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(var(--grid-card-lg),1fr)); gap:var(--sp-1) var(--sp-6); margin-top:var(--sp-1); }
.pf-alloc-row { display:grid; grid-template-columns:minmax(var(--grid-card-sm),1.3fr) 2fr var(--grid-card-sm) var(--grid-card-sm); gap:var(--sp-1); align-items:center; font-size:var(--fs-body); padding:var(--sp-half) 0; }
.pf-alloc-label { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pf-bar,.pf-exp-bar,.pf-nd-bar { background:var(--hairline); border-radius:var(--radius-full); height:var(--bar-track-height); overflow:hidden; }
.pf-bar-fill,.pf-exp-bar span,.pf-nd-bar span { background:var(--accent); height:100%; display:block; border-radius:var(--radius-full); }
.pf-bar-fill { opacity:.75; }
.pf-alloc-pct,.pf-alloc-val,.pf-exp-pct,.pf-nd-alloc,.pf-nd-now { text-align:right; font-variant-numeric:tabular-nums; }
.pf-alloc-val,.pf-nd-now { font-size:var(--fs-caption); }
.pf-flag { color:var(--warn); margin-left:var(--sp-1); cursor:help; }
.pf-total td { font-weight:600; border-top:var(--bw-thick) solid var(--border); }
.pf-degraded,.pf-nd-note,.pf-nd-hint { font-size:var(--fs-caption); }
.pf-alpha-details { margin-top:var(--sp-2); }
.pf-alpha-details>summary { cursor:pointer; color:var(--fg); font-weight:600; padding:var(--sp-2) 0; }
.performance-risk-panel { display:grid; gap:var(--sp-4); }
.pr-secondary-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-4); }
.pr-secondary-grid > .panel { margin:0; }
.pr-allocation-rows { display:grid; gap:var(--sp-2); }
.pr-allocation-row { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,2fr) max-content; gap:var(--sp-2); align-items:center; }
.pr-allocation-row strong { text-align:right; font-family:var(--mono); font-variant-numeric:tabular-nums; }
.pr-allocation-track { block-size:var(--bar-track-height); background:var(--hairline); border-radius:var(--radius-full); overflow:hidden; }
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
.pf-info { position:relative; display:inline-flex; align-items:center; justify-content:center; width:var(--icon-size); height:var(--icon-size); border-radius:var(--radius-full); border:var(--bw-thin) solid var(--border); color:var(--muted); font-size:var(--fs-caption); font-weight:600; cursor:help; margin-left:var(--sp-1); vertical-align:middle; transition:color var(--transition),border-color var(--transition); }
.pf-info:hover,.pf-info:focus { color:var(--fg); border-color:var(--border-2); outline:none; }
.pf-info-pop { position:absolute; top:calc(100% + var(--sp-1)); left:0; z-index:5; width:var(--grid-card-lg); background:var(--surface); border:var(--bw-thin) solid var(--border); border-radius:var(--radius); box-shadow:var(--shadow-pop); padding:var(--sp-2) var(--sp-3); font-size:var(--fs-caption); font-style:normal; font-weight:400; line-height:1.5; color:var(--muted); white-space:normal; display:none; }
.pf-info:hover .pf-info-pop,.pf-info:focus .pf-info-pop,.pf-info:focus-within .pf-info-pop { display:block; }
@media (max-width:700px) { .pf-info-pop { position:fixed; top:calc(var(--header-height) + var(--sp-2)); right:var(--sp-3); left:var(--sp-3); width:auto; } }
.pf-insights { display:grid; grid-template-columns:repeat(auto-fit,minmax(var(--grid-card-lg),1fr)); gap:0 var(--sp-4); align-items:start; }
.pf-th-chips { display:flex; gap:var(--sp-2); flex-wrap:wrap; }
.pf-exp-row { display:grid; grid-template-columns:minmax(var(--grid-card-sm),1fr) 2fr var(--grid-card-sm); gap:var(--sp-1); align-items:center; font-size:var(--fs-body); padding:var(--sp-half) 0; }
.pf-exp-label { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pf-exp-pct { color:var(--muted); }
.pf-nd-excerpt { font-size:var(--fs-body); line-height:1.55; }
.pf-nd-item { border-radius:var(--radius); }
.pf-nd-item:hover,.pf-nd-item:focus-within { background:var(--surface); }
.pf-nd-row { display:grid; grid-template-columns:var(--grid-card-sm) 1fr var(--grid-card-sm) var(--grid-card-sm); gap:var(--sp-1); align-items:center; font-size:var(--fs-body); padding:var(--sp-half) 0; }
.pf-nd-ticker { font-family:var(--mono); }
.pf-nd-wf { display:none; gap:var(--sp-1); flex-wrap:wrap; padding:var(--sp-half) 0 var(--sp-2); }
.pf-nd-item:hover .pf-nd-wf,.pf-nd-item:focus-within .pf-nd-wf { display:flex; }
.pf-nd-memo-h { margin-top:var(--sp-3); }
.pfr-bets ol { margin:var(--sp-1) 0 0 var(--sp-5); padding:0; }
.pfr-bets li { margin:0 0 var(--sp-2); font-size:var(--fs-body); line-height:1.5; }
.pfr-bets .pfr-bet-nums,.pfr-top,.pts-excluded,.pfc-diag,.ptc-finding-rationale { color:var(--muted); font-size:var(--fs-caption); }
.pfr-uw { width:100%; height:auto; display:block; margin-top:var(--sp-1); }
.pfr-uw .pfr-grid { fill:none; stroke:var(--border); stroke-width:var(--bw-thin); stroke-dasharray:2 3; }.pfr-uw .pfr-axis-label { fill:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); }.pfr-uw .pfr-axis-start { text-anchor:start; }.pfr-uw .pfr-axis-middle { text-anchor:middle; }.pfr-uw .pfr-axis-end { text-anchor:end; }.pfr-uw .pfr-area { fill:var(--bad); fill-opacity:.16; stroke:none; }.pfr-uw .pfr-line { fill:none; stroke:var(--bad); stroke-width:var(--bw-thick); stroke-linejoin:round; stroke-linecap:round; }
.pfr-tops { margin-top:var(--sp-2); }
.pfr-run { display:flex; align-items:center; gap:var(--sp-1); flex-wrap:wrap; margin:var(--sp-1) 0 var(--sp-3); }
.pfr-run select { font-size:var(--fs-body); }
.pfr-log { display:none; max-height:var(--grid-card-sm); overflow:auto; margin:0 0 var(--sp-3); }
.pfc-scroll { overflow-x:auto; margin-top:var(--sp-2); }
.pfc-table { border-collapse:collapse; font-family:var(--mono); font-size:var(--fs-caption); }
.pfc-table th { font-weight:600; color:var(--muted); padding:var(--sp-half) var(--sp-1); text-align:center; }
.pfc-table th.pfc-row-h { text-align:right; }
.pfc-cell { padding:var(--sp-half) var(--sp-1); text-align:center; font-variant-numeric:tabular-nums; min-width:var(--ticker-width); }
.pfc-c1 { background:color-mix(in srgb,var(--warn) 10%,transparent); }.pfc-c2 { background:color-mix(in srgb,var(--warn) 24%,transparent); }.pfc-c3 { background:color-mix(in srgb,var(--bad) 30%,transparent); }.pfc-neg { background:color-mix(in srgb,var(--ok) 14%,transparent); }
.pfc-clusters { display:flex; flex-direction:column; gap:var(--sp-1); margin:var(--sp-2) 0 0; }.pts-table,.pfm-table,.rrg-table { margin-top:var(--sp-1); }.pfm-table { max-width:var(--grid-card-lg); }
.pfr-coverage-warn { font-size:var(--fs-body); margin:var(--sp-2) 0; }
.ptc-findings { display:flex; flex-direction:column; gap:var(--sp-2); margin-top:var(--sp-2); }.ptc-finding { border-left:var(--bw-thick) solid var(--warn); padding-left:var(--sp-2); }.ptc-finding-bad { border-left-color:var(--bad); }.ptc-finding-head { font-size:var(--fs-body); }
.rrg-mismatch { max-width:var(--grid-card-lg); }.rrg-chips { display:inline-flex; gap:var(--sp-1); flex-wrap:wrap; vertical-align:middle; }.rrg-score { margin-right:var(--sp-2); }.pfr-naked-chips { display:flex; flex-wrap:wrap; gap:var(--sp-1); margin:var(--sp-2) 0 var(--sp-3); }
"""

_CONSOLE = r"""
.pf-perf-blockers { margin:var(--sp-2) 0; padding-left:var(--sp-4); font-size:var(--fs-body); line-height:1.5; }.pf-quiet-details { margin-top:var(--sp-1); }.pf-quiet-details>summary { color:var(--muted); cursor:pointer; font-size:var(--fs-caption); padding:var(--sp-half) 0; }
.console-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(var(--grid-card-lg),1fr)); gap:var(--sp-2); align-items:start; }
.console-grid .console-sec,.hc-card { min-width:0; }.console-grid .console-sec.csec-wide { grid-column:1/-1; }
.console-sec>.panel { margin:0; padding:0; background:transparent; border:0; border-radius:0; box-shadow:none; }
.hc-h { margin:0; }.hc-tabs { display:flex; flex-wrap:wrap; gap:var(--sp-1); margin:0 0 var(--sp-2); }.hc-pane[hidden] { display:none; }
@media (max-width:47.5rem) { .console-grid { grid-template-columns:minmax(0,1fr); }.console-sec { min-width:0; max-width:100%; } }
"""

_POSITIONING = r"""
.pos-intent-quote { margin-top:var(--sp-2); }
.pos-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(var(--grid-card-lg),1fr)); gap:var(--sp-4); align-items:start; }.pos-grid .pos-span { grid-column:1/-1; }.pos-dim { display:flex; gap:var(--sp-1); align-items:baseline; padding:var(--sp-1) 0; border-bottom:var(--bw-thin) dashed var(--border); font-size:var(--fs-body); }.pos-dim:last-child { border-bottom:none; }.pos-dim .lbl { min-width:var(--grid-card-sm); color:var(--muted); }.pos-dim .val { font-family:var(--mono); }.pos-form-grid input,.pos-form-grid select,.pos-narrative { background:var(--paper); color:var(--fg); border:var(--bw-thin) solid var(--border); border-radius:var(--radius); padding:var(--sp-1) var(--sp-2); font-size:var(--fs-body); box-sizing:border-box; }.pos-form-grid { display:grid; grid-template-columns:var(--grid-card-sm) 1fr 1fr; gap:var(--sp-1) var(--sp-2); align-items:center; font-size:var(--fs-body); }.pos-form-grid .hdr { color:var(--muted); font-size:var(--fs-caption); }.pos-form-grid input,.pos-form-grid select,.pos-narrative { width:100%; }.pos-form-grid input { font-family:var(--mono); }.pos-narrative { font-family:inherit; min-height:var(--grid-card-sm); margin-top:var(--sp-1); }.pos-diff { font-size:var(--fs-caption); color:var(--muted); font-family:var(--mono); }.pos-degraded { margin-top:var(--sp-2); font-size:var(--fs-caption); color:var(--muted); display:flex; flex-wrap:wrap; align-items:baseline; gap:var(--sp-1); }.pos-degraded details { flex-basis:100%; }.pos-degraded summary { cursor:pointer; }.pos-degraded ul { margin:var(--sp-1) 0 0 var(--sp-4); font-family:var(--mono); }.pos-error { color:var(--bad); font-size:var(--fs-body); margin-top:var(--sp-2); white-space:pre-wrap; }.pos-actions { display:flex; gap:var(--sp-2); margin-top:var(--sp-3); align-items:center; }
"""

_LIFECYCLE = r"""
.plc-timeline { list-style:none; margin:var(--sp-2) 0 0; padding:0; }.plc-timeline li { position:relative; padding:0 0 var(--sp-4) var(--sp-5); border-left:var(--bw-thick) solid var(--border); margin-left:var(--sp-1); }.plc-timeline li:last-child { padding-bottom:var(--sp-half); }.plc-timeline li::before { content:""; position:absolute; left:-6px; top:var(--sp-1); width:var(--sp-2); height:var(--sp-2); border-radius:var(--radius-full); background:var(--muted); border:var(--bw-thick) solid var(--surface); }.plc-timeline li.open::before { background:var(--ok); }.plc-head { display:flex; align-items:baseline; gap:var(--sp-1); flex-wrap:wrap; }.plc-dates { font-family:var(--mono); font-weight:600; font-size:var(--fs-body); }.plc-price,.plc-meta,.plc-note { color:var(--muted); font-size:var(--fs-caption); }.plc-price { font-family:var(--mono); }.plc-meta { margin-top:var(--sp-half); }.plc-thesis { font-size:var(--fs-caption); line-height:1.5; margin:var(--sp-1) 0 0; color:var(--muted); }.plc-conds { margin:var(--sp-1) 0 0; padding-left:var(--sp-4); font-size:var(--fs-caption); color:var(--muted); }.plc-conds li { padding:var(--sp-half) 0; border:none; margin:0; }.plc-conds li::before { display:none; }.plc-grade { margin-top:var(--sp-2); display:grid; gap:var(--sp-1); max-width:var(--grid-card-lg); }.plc-grade textarea,.plc-grade select { width:100%; box-sizing:border-box; }.plc-grade .plc-grade-row { display:flex; gap:var(--sp-2); align-items:center; }.plc-lessons { font-size:var(--fs-caption); line-height:1.5; margin:var(--sp-1) 0 0; }
"""

_ALLOCATION = r"""
.alloc-grid { display:flex; flex-direction:column; gap:var(--sp-3); }.alloc-cash-form,.alloc-actions,.posture-actions { display:flex; flex-wrap:wrap; gap:var(--sp-2); align-items:center; }.alloc-cash-form { margin-bottom:var(--sp-2); }.alloc-cash-form input[type=number] { width:var(--grid-card-sm); }.alloc-cash-form input[type=text] { width:var(--grid-card-md); }.alloc-error { color:var(--bad); font-size:var(--fs-body); margin-top:var(--sp-1); white-space:pre-wrap; }.alloc-plan-row { display:flex; flex-wrap:wrap; align-items:baseline; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:var(--bw-thin) dashed var(--border); }.alloc-plan-row:last-child { border-bottom:none; }.alloc-alt-grid,.risk-cat-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(var(--grid-card-lg),1fr)); gap:var(--sp-3); align-items:start; }.alloc-actions,.posture-actions { margin-top:var(--sp-3); }.cr-receipt { color:var(--muted); font-size:var(--fs-caption); margin:var(--sp-2) 0 0; }.alloc-compare-out { margin-top:var(--sp-2); font-size:var(--fs-body); }.alloc-compare-table { width:100%; border-collapse:collapse; font-size:var(--fs-body); }.alloc-compare-table th,.alloc-compare-table td { padding:var(--sp-1) var(--sp-2); text-align:left; border-bottom:var(--bw-thin) solid var(--border); }.alloc-fallback-banner { margin-bottom:var(--sp-2); }.alloc-rationale { margin-top:var(--sp-2); }.alloc-rationale>summary { cursor:pointer; color:var(--fg); font-weight:600; padding:var(--sp-2) 0; }.risk-cat { padding:var(--sp-1) 0; }.risk-cat h4 { margin:0 0 var(--sp-1); font-size:var(--fs-body); }.risk-row { display:flex; justify-content:space-between; gap:var(--sp-2); padding:var(--sp-half) 0; font-size:var(--fs-body); }.cc-alloc-today { display:flex; align-items:baseline; gap:var(--sp-2); margin:0 0 var(--sp-3); font-size:var(--fs-body); }
"""

_DECISIONS = r"""
.dl-list { list-style:none; margin:0; padding:0; }.dl-row { border-top:var(--bw-thin) solid var(--border); }.dl-row:first-child { border-top:0; }
.dl-row summary { padding:var(--sp-2) 0; cursor:pointer; }.dl-line { display:inline-grid; width:calc(100% - var(--sp-4)); vertical-align:top; grid-template-columns:7rem minmax(10rem,15rem) minmax(0,1fr) 7rem; gap:var(--sp-3); align-items:baseline; }
.dl-date { color:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); }.dl-what { font-size:var(--fs-body); min-width:0; }.dl-why { color:var(--muted); font-size:var(--fs-body); min-width:0; }.dl-outcome { font-size:var(--fs-caption); text-align:right; }
.dl-detail { padding:0 0 var(--sp-3) calc(7rem + var(--sp-3)); max-width:48rem; font-size:var(--fs-body); }.dl-leg { margin:var(--sp-2) 0 var(--sp-half); font-size:var(--fs-caption); color:var(--muted); }.dl-body { line-height:1.5; }
.dl-more { margin-top:var(--sp-3); }.dl-more>summary { color:var(--muted); cursor:pointer; font-size:var(--fs-body); }.dl-imports { display:flex; flex-wrap:wrap; gap:var(--sp-1) var(--sp-3); list-style:none; margin:var(--sp-2) 0 0; padding:0; color:var(--muted); font-size:var(--fs-caption); }.dl-foot { margin:var(--sp-3) 0 0; font-size:var(--fs-caption); }
details.console-sec>summary { cursor:pointer; }details.console-sec[open]>summary { margin-bottom:var(--sp-2); }details.jr-body>summary { cursor:pointer; }
@media (max-width:75rem) { .dl-line { grid-template-columns:minmax(0,1fr) auto; gap:var(--sp-half) var(--sp-2); }.dl-what { grid-column:1; grid-row:1; }.dl-outcome { grid-column:2; grid-row:1; }.dl-why { grid-column:1/-1; }.dl-date { grid-column:1/-1; }.dl-detail { padding-left:0; } }
.ad-table td,.ad-timeline td { vertical-align:middle; }.ad-note { font-size:var(--fs-caption); margin:0 0 var(--sp-2); }.ad-score { color:var(--warn); font-variant-numeric:tabular-nums; margin-right:var(--sp-2); }.ad-chip { margin:var(--sp-half) var(--sp-1) var(--sp-half) 0; }.ad-mismatch { max-width:var(--grid-card-lg); }.ad-aligned { font-size:var(--fs-caption); }.ad-editor { display:flex; align-items:center; gap:var(--sp-2); flex-wrap:wrap; font-size:var(--fs-caption); padding:var(--sp-1) 0; }.ad-editor span,.ad-timeline td.when,.adc-kpis,.adc-line,.adc-sub,.sk-lbl,.cpnl-line { color:var(--muted); }.ad-editor select,.ad-editor input { padding:var(--sp-half) var(--sp-1); font-size:var(--fs-caption); }.ad-editor input.ad-target { width:var(--grid-card-sm); }.ad-editor input.ad-note-input { flex:1; min-width:var(--grid-card-sm); }.ad-timeline td.tk { font-weight:600; white-space:nowrap; font-family:var(--mono); }.ad-timeline td.when { white-space:nowrap; }.adc-kpis { display:flex; gap:var(--sp-5); flex-wrap:wrap; margin:var(--sp-half) 0 var(--sp-3); font-size:var(--fs-body); }.adc-kpi b { color:var(--fg); font-variant-numeric:tabular-nums; margin-right:var(--sp-1); }.adc-table { margin-bottom:var(--sp-3); }.adc-line { font-size:var(--fs-caption); margin:var(--sp-1) 0; }.adc-sub { font-size:var(--fs-body); font-weight:600; text-transform:uppercase; letter-spacing:.05em; margin:var(--sp-3) 0 var(--sp-1); }.ad-body { font-size:var(--fs-body); line-height:1.5; }.adc-spark { width:100%; max-width:var(--grid-card-lg); height:var(--grid-card-sm); display:block; margin:var(--sp-half) 0 var(--sp-2); }.adc-trend th,.adc-trend td { padding-top:var(--sp-half); padding-bottom:var(--sp-half); }.adc-trend sup { color:var(--muted); font-size:var(--fs-caption); }.sk-kpis .adc-kpi { display:flex; flex-direction:column; gap:var(--sp-half); }.sk-val { font-variant-numeric:tabular-nums; font-size:var(--fs-body); }.sk-lbl { font-size:var(--fs-caption); text-transform:uppercase; letter-spacing:.04em; }.sk-read { font-size:var(--fs-body); color:var(--fg); margin:var(--sp-half) 0 var(--sp-3); }.cpnl-hoist { margin:0 0 var(--sp-3); }.cpnl-hoist .adc-kpis { margin:0; }.cpnl-line { font-size:var(--fs-caption); margin:var(--sp-1) 0; }.cpnl-line b { color:var(--fg); font-variant-numeric:tabular-nums; }.cpnl-list { display:flex; flex-direction:column; gap:var(--sp-half); }.cpnl-unmute-btn { margin-left:var(--sp-1); }
.adc-spark .adc-trend-line { fill:none; stroke:var(--accent); stroke-width:var(--bw-thick); }.adc-spark .adc-trend-midline { fill:none; stroke:var(--border); stroke-width:var(--bw-thin); stroke-dasharray:3 3; }.adc-spark .adc-dot { stroke:var(--accent); }.adc-spark .adc-dot-confident { fill:var(--accent); stroke-width:var(--bw-thin); }.adc-spark .adc-dot-thin { fill:var(--bg); stroke-width:var(--bw-thin); }
"""


_SIZING_INTENT_REVIEW = r"""
* { box-sizing:border-box; }
.sir-body { margin:0; padding:var(--sp-4) var(--sp-5) var(--sp-6); background:var(--bg); color:var(--fg); }
.sir-main { max-width:68rem; margin:0 auto; }
.sir-back { color:var(--accent); font-size:var(--fs-caption); }
.sir-head { margin:var(--sp-4) 0 var(--sp-4); }.sir-head h1 { margin:var(--sp-half) 0; font-size:var(--fs-display); }.sir-sub,.sir-help,.sir-boundary { color:var(--muted); font-size:var(--fs-body); line-height:1.5; }.sir-status { margin-bottom:var(--sp-3); }.sir-status-line { margin:var(--sp-half) 0 0; display:flex; align-items:center; gap:var(--sp-2); flex-wrap:wrap; }.sir-state-key { margin:var(--sp-1) 0 0; color:var(--muted); font-size:var(--fs-caption); }.sir-section { margin-bottom:var(--sp-3); }.sir-facts { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-2) var(--sp-4); margin:var(--sp-3) 0; }.sir-fact { min-width:0; border-bottom:var(--bw-thin) solid var(--border); padding-bottom:var(--sp-1); }.sir-fact dt { color:var(--muted); font-size:var(--fs-caption); }.sir-fact dd { margin:var(--sp-half) 0 0; overflow-wrap:anywhere; font-family:var(--mono); font-size:var(--fs-body); }.sir-narrative { margin-top:var(--sp-3); }.sir-narrative p:last-child { margin-bottom:0; white-space:pre-wrap; }.sir-form-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:var(--sp-2); }.sir-form-grid label,.sir-payload-label { display:grid; gap:var(--sp-half); color:var(--muted); font-size:var(--fs-caption); }.sir-form-grid input,.sir-form-grid select,.sir-payload-label + textarea { width:100%; }.sir-payload-label { margin-top:var(--sp-3); }.sir-payload-label + textarea { min-height:14rem; font-family:var(--mono); line-height:1.5; }.sir-actions { display:flex; gap:var(--sp-2); align-items:center; flex-wrap:wrap; margin-top:var(--sp-3); }.sir-error { min-height:1.5em; color:var(--bad); margin:var(--sp-2) 0 0; }.sir-result { color:var(--ok); font-size:var(--fs-body); }.sir-boundary { margin-bottom:0; }
@media (max-width:700px) { .sir-body { padding:var(--sp-3) var(--sp-3) var(--sp-5); }.sir-facts,.sir-form-grid { grid-template-columns:1fr; }.sir-form-grid input,.sir-form-grid select,.sir-payload-label + textarea { font-size:var(--mobile-control-font-size); }.sir-actions .k-btn { min-height:44px; } }
"""

_POSITIONING_REPORT = r"""
.prp-wrap { display:flex; flex-direction:column; gap:var(--sp-4); max-width:var(--main-max-width-wide); margin:0 auto; padding:var(--sp-3) var(--sp-4) var(--sp-5); }
.prp-ic-shell { display:grid; grid-template-columns:minmax(0,1fr) 268px; gap:var(--sp-5); align-items:start; }
.prp-ic-main { display:flex; flex-direction:column; gap:var(--sp-5); min-width:0; }
.prp-ic-rail { position:sticky; top:calc(var(--header-height) + var(--sp-3)); display:flex; flex-direction:column; gap:var(--sp-3); border-left:var(--bw-thin) solid var(--border); padding-left:var(--sp-4); min-width:0; }
.prp-mast { position:relative; padding-bottom:var(--sp-3); border-bottom:var(--bw-thin) solid var(--border); }
.prp-mast::after { content:""; position:absolute; left:0; bottom:-1px; width:84px; border-top:var(--bw-thick) solid var(--mark); }
.prp-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:baseline; gap:var(--sp-2); }
.prp-title { margin:var(--sp-1) 0 0; font-size:var(--fs-display); font-weight:600; color:var(--fg); letter-spacing:-0.01em; }
.prp-meta { margin:var(--sp-1) 0 0; font-size:var(--fs-caption); color:var(--muted); font-family:var(--mono); }
.prp-band { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:var(--sp-3); padding:var(--sp-3) 0 0; margin-top:var(--sp-3); border-top:var(--bw-thin) solid var(--border); }
.prp-band-cell { min-width:0; }
.prp-band-label { display:inline-flex; align-items:center; gap:var(--sp-half); }
.prp-band-val { display:block; font-family:var(--mono); font-size:var(--fs-title); font-weight:600; font-variant-numeric:tabular-nums; margin-top:var(--sp-1); color:var(--fg); }
.prp-band-sub { display:block; font-size:var(--fs-caption); color:var(--muted); margin-top:var(--sp-half); line-height:1.4; }
.prp-act { display:flex; flex-direction:column; gap:var(--sp-3); padding-top:var(--sp-4); border-top:var(--bw-thin) solid var(--border); min-width:0; }
.prp-act:first-of-type { border-top:0; padding-top:0; }
.prp-act-top { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:var(--sp-3); align-items:start; }
.prp-act-top .k-label { display:block; }
.prp-act-title { margin:var(--sp-half) 0 var(--sp-1); font-size:var(--fs-title); font-weight:600; color:var(--fg); display:flex; align-items:center; flex-wrap:wrap; gap:var(--sp-1); }
.prp-prose { margin:0; font-family:var(--serif); font-size:var(--fs-body); line-height:1.55; color:var(--fg-soft); max-width:none; }
.prp-prose strong { color:var(--fg); font-weight:600; }
.prp-card { display:flex; flex-direction:column; gap:0; padding:0; }
.prp-card-head { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-2); padding:var(--sp-2) var(--sp-3); background:var(--paper); border-bottom:var(--bw-thin) solid var(--border); min-width:0; flex-wrap:wrap; }
.prp-card-title { margin:0; font-size:var(--fs-body); font-weight:600; color:var(--fg); display:inline-flex; align-items:center; }
.prp-pane-inner { padding:var(--sp-3); display:flex; flex-direction:column; gap:var(--sp-2); }
.prp-grid-2 { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-3); align-items:start; }
.prp-grid-top { display:grid; grid-template-columns:minmax(0,1.28fr) minmax(0,1fr); gap:var(--sp-3); align-items:stretch; }
.prp-grid-spatial { display:grid; grid-template-columns:minmax(0,1.35fr) minmax(0,1fr); gap:var(--sp-3); align-items:start; }
.prp-stress-bar-row { display:grid; grid-template-columns:minmax(0,1.25fr) auto 190px auto; align-items:center; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:var(--bw-thin) solid var(--hairline); font-size:var(--fs-caption); }
.prp-stress-bar-row:last-child { border-bottom:0; }
.prp-div-bars { display:flex; align-items:center; gap:var(--sp-1); }
.prp-div-neg-track { width:72px; height:var(--bar-track-height); background:var(--paper); border-radius:var(--radius-full); display:flex; justify-content:flex-end; overflow:hidden; flex:none; }
.prp-div-neg-fill { height:100%; background:var(--bad); border-radius:var(--radius-full); }
.prp-div-pos-track { width:34px; height:var(--bar-track-height); background:var(--paper); border-radius:var(--radius-full); overflow:hidden; flex:none; }
.prp-div-pos-fill { height:100%; background:var(--ok); border-radius:var(--radius-full); }
.prp-div-val { font-family:var(--mono); font-size:var(--fs-caption); font-weight:600; font-variant-numeric:tabular-nums; min-width:38px; text-align:right; }
.prp-crisis-toggles { display:flex; flex-wrap:wrap; gap:var(--sp-1); align-items:center; }
.prp-cr-toggle { display:inline-flex; align-items:center; gap:var(--sp-1); padding:var(--sp-1) var(--sp-2); background:var(--surface); border:var(--bw-thin) solid var(--border); border-radius:var(--radius-full); color:var(--fg-soft); cursor:pointer; font-size:var(--fs-caption); font-weight:600; transition:border-color var(--transition),background var(--transition),color var(--transition); }
.prp-cr-toggle:hover { border-color:var(--border-2); color:var(--fg); }
.prp-cr-toggle[aria-pressed="true"] { border-color:var(--accent); color:var(--fg); background:var(--accent-soft); }
.prp-cr-dd { font-family:var(--mono); font-variant-numeric:tabular-nums; }
.prp-dual-row { display:grid; grid-template-columns:minmax(0,1.1fr) minmax(0,1.2fr) 48px; align-items:center; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:var(--bw-thin) solid var(--hairline); font-size:var(--fs-caption); }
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
.prp-tbl-wrap { overflow-x:auto; max-inline-size:100%; border:var(--bw-thin) solid var(--hairline); border-radius:var(--radius); background:var(--surface); }
.prp-tbl { width:100%; border-collapse:separate; border-spacing:0; font-size:var(--fs-caption); }
.prp-tbl th { background:var(--paper); color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:0.04em; text-align:left; padding:var(--sp-1) var(--sp-2); border-bottom:var(--bw-thin) solid var(--border); white-space:nowrap; }
.prp-tbl td { padding:var(--sp-2); border-bottom:var(--bw-thin) solid var(--hairline); color:var(--fg-soft); vertical-align:middle; }
.prp-tbl tbody tr:hover td { background:var(--paper); }
.prp-tbl tr:last-child td { border-bottom:0; }
.prp-tbl th.num, .prp-tbl td.num { text-align:right; font-family:var(--mono); font-variant-numeric:tabular-nums; white-space:nowrap; }
.prp-tbl td.mono { font-family:var(--mono); color:var(--fg); white-space:nowrap; }
.prp-mini-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:var(--sp-2); }
.prp-mini-cell { background:var(--paper); border:var(--bw-thin) solid var(--hairline); border-radius:var(--radius); padding:var(--sp-2); }
.prp-mini-head { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-1); }
.prp-mini-val { font-family:var(--mono); font-size:var(--fs-body); font-weight:600; color:var(--fg); margin-top:var(--sp-half); font-variant-numeric:tabular-nums; }
.prp-mini-why { font-size:var(--fs-caption); color:var(--muted); margin-top:2px; line-height:1.35; }
.prp-note { margin:0; font-size:var(--fs-caption); color:var(--muted); line-height:1.45; }
.prp-legend { display:flex; flex-wrap:wrap; gap:var(--sp-3); font-size:var(--fs-caption); color:var(--muted); }
.prp-dot { display:inline-block; width:var(--dot-size); height:var(--dot-size); border-radius:var(--radius-full); margin-right:var(--sp-1); vertical-align:middle; }
.prp-act-nav { display:flex; flex-direction:column; gap:0; }
.prp-act-link { display:flex; justify-content:space-between; align-items:baseline; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:var(--bw-thin) solid var(--hairline); text-decoration:none; color:var(--fg-soft); font-size:var(--fs-caption); }
.prp-act-link:hover { color:var(--accent); }
.prp-triage-list { list-style:none; margin:var(--sp-2) 0 0; padding:0; display:flex; flex-direction:column; gap:var(--sp-2); }
.prp-triage-item { font-size:var(--fs-caption); line-height:1.45; color:var(--fg-soft); padding-bottom:var(--sp-1); border-bottom:var(--bw-thin) dashed var(--hairline); }
.prp-triage-item:last-child { border-bottom:0; padding-bottom:0; }
.prp-triage-head { display:flex; align-items:baseline; justify-content:space-between; gap:var(--sp-1); color:var(--fg); font-weight:600; }
.prp-triage-title { display:inline-flex; align-items:baseline; gap:var(--sp-1); min-width:0; }
.prp-triage-act { font-family:var(--mono); font-size:var(--fs-caption); color:var(--accent); text-decoration:none; white-space:nowrap; flex:none; }
.prp-triage-act:hover { text-decoration:underline; }
.prp-receipt-list { display:flex; flex-direction:column; gap:var(--sp-1); margin-top:var(--sp-2); font-size:var(--fs-caption); color:var(--fg-soft); }
.prp-receipt-item { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-2); }
.prp-fold { border-top:var(--bw-thin) solid var(--hairline); padding-top:var(--sp-2); }
.prp-fold > summary { color:var(--accent); font-size:var(--fs-caption); font-weight:600; padding:var(--sp-1) 0; }
.prp-wf-row { display:grid; grid-template-columns:3.5rem 2.8rem minmax(0,1fr) 3.8rem 3.4rem; gap:var(--sp-2); align-items:center; padding:var(--sp-half) 0; border-bottom:var(--bw-thin) solid var(--hairline); font-size:var(--fs-caption); }
.prp-wf-row:last-child { border-bottom:0; }
.prp-wf-bar-wrap { height:var(--bar-track-height); background:var(--hairline); border-radius:var(--radius-full); overflow:hidden; }
.prp-wf-bar { height:100%; border-radius:var(--radius-full); background:var(--bad); }
.prp-wf-bar-pos { background:var(--ok); }
.prp-corr-tbl { width:100%; border-collapse:collapse; font-size:var(--fs-caption); text-align:center; }
.prp-corr-tbl th { padding:var(--sp-half); color:var(--muted); font-weight:600; font-family:var(--mono); }
.prp-corr-tbl th.row-h { text-align:left; padding-right:var(--sp-1); }
.prp-corr-tbl td { padding:var(--sp-half); border:var(--bw-thin) solid var(--bg); font-family:var(--mono); }
.prp-corr-self { background:var(--paper); color:var(--muted); }
.prp-corr-hi { background:color-mix(in srgb,var(--bad) 28%,transparent); color:var(--bad); }
.prp-corr-mid { background:color-mix(in srgb,var(--warn) 20%,transparent); color:var(--warn); }
.prp-corr-lo { background:color-mix(in srgb,var(--accent) 14%,transparent); color:var(--fg-soft); }
.prp-corr-neg { background:color-mix(in srgb,var(--ok) 18%,transparent); color:var(--ok); }
.prp-filter-bar { display:flex; align-items:center; justify-content:space-between; gap:var(--sp-2); flex-wrap:wrap; margin-bottom:var(--sp-2); }
.prp-tablist { display:flex; align-items:center; gap:var(--sp-1); flex-wrap:wrap; }
.prp-tab { position:relative; flex:none; padding:var(--sp-half) var(--sp-2); }
.prp-tab[aria-pressed="true"] { color:var(--accent); border-color:var(--accent); }
.prp-tip-btn { display:inline-flex; align-items:center; justify-content:center; width:var(--icon-size); height:var(--icon-size); margin-left:var(--sp-1); padding:0; border-radius:var(--radius-full); border:var(--bw-thin) solid var(--border-2); background:transparent; color:var(--muted); font-family:var(--mono); font-size:var(--fs-caption); font-weight:600; line-height:1; cursor:pointer; vertical-align:middle; transition:color var(--transition),border-color var(--transition); }
.prp-tip-btn:hover, .prp-tip-btn:focus-visible { color:var(--accent); border-color:var(--accent); outline:none; }
.prp-tip-pop { max-width:var(--grid-card-md); padding:var(--sp-2) var(--sp-3); background:var(--surface); color:var(--fg-soft); border:var(--bw-thin) solid var(--border-2); border-radius:var(--radius); box-shadow:var(--shadow-pop); font-family:var(--sans); font-size:var(--fs-caption); font-weight:400; line-height:1.45; white-space:normal; }
.prp-tip-pop strong { color:var(--fg); font-weight:600; }
@supports (position-area: block-end) { .prp-tip-pop[popover] { inset:auto; margin:var(--sp-1) 0 0; position-area:block-end span-inline-end; position-try-fallbacks:flip-block, flip-inline, flip-block flip-inline; } }
@supports not selector(:popover-open) { .prp-tip-pop[popover]:not(.\:popover-open) { display:none; } }
.prp-foot-drawers { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--sp-3); align-items:start; padding-top:var(--sp-3); border-top:var(--bw-thin) solid var(--border); }
.prp-prov-tag { font-family:var(--mono); font-size:var(--fs-caption); padding:0 var(--sp-1); border-radius:var(--radius-md); border:var(--bw-thin) solid var(--border-2); color:var(--muted); white-space:nowrap; display:inline-flex; align-items:center; gap:3px; cursor:help; }
.prp-prov-struct { border-color:color-mix(in srgb,var(--warn) 45%,transparent); color:var(--warn); }
.prp-prov-ols { border-color:color-mix(in srgb,var(--accent) 45%,transparent); color:var(--accent); }
.prp-prov-partial { border-style:dashed; border-color:var(--warn); color:var(--warn); }
.prp-dur-strip { display:flex; flex-direction:column; gap:var(--sp-1); padding-bottom:var(--sp-2); border-bottom:var(--bw-thin) solid var(--hairline); }
.prp-dur-bar { display:flex; flex-direction:column; gap:var(--sp-2); }
.prp-dur-row { display:flex; flex-direction:column; gap:var(--sp-half); font-size:var(--fs-caption); }
.prp-dur-top { display:flex; justify-content:space-between; align-items:baseline; }
.prp-dur-track { height:var(--bar-track-height); background:var(--paper); border-radius:var(--radius-full); overflow:hidden; }
.prp-dur-fill { height:100%; border-radius:var(--radius-full); }
.prp-bench-row { display:flex; justify-content:space-between; align-items:baseline; gap:var(--sp-2); padding:var(--sp-1) 0; border-bottom:var(--bw-thin) dashed var(--hairline); font-size:var(--fs-caption); }
.prp-bench-row:last-child { border-bottom:0; }
@media (max-width:1040px) { .prp-ic-shell { grid-template-columns:1fr; } .prp-ic-rail { position:static; border-left:0; border-top:var(--bw-thin) solid var(--border); padding-left:0; padding-top:var(--sp-3); } .prp-act-top, .prp-grid-top, .prp-grid-spatial, .prp-grid-2, .prp-foot-drawers { grid-template-columns:1fr; } .prp-band, .prp-mini-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }
@media (max-width:700px) { .prp-stress-bar-row { grid-template-columns:1fr; } .prp-dual-row { grid-template-columns:1fr; } }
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


def positioning_report_css() -> str:
    """Registered visual master for the 4-card Portfolio Positioning terminal."""

    return _block(_POSITIONING_REPORT)
