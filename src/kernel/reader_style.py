"""The reader's page style (Option B v4): palette tokens, the control kit, the page shell
(rail, topbar, section bar, report spine, side panel, quiet drawers) and the runtimes that
drive them.

Every colour is a token here; pages use the tokens and the small HTML helpers below
(``drawer``, ``pinned_drawer``, ``source_tag``) and define no colour of their own.
"""

from __future__ import annotations

from html import escape
from typing import Literal

# ---------------------------------------------------------------------------
# Palettes. Keys become CSS custom properties: "bg" -> --bg.
# ---------------------------------------------------------------------------

# Light: the default reading and decision surface (slate canvas, white primary surfaces).
PALETTE_LIGHT: dict[str, str] = {
    "bg": "#eef2f6",
    "surface": "#ffffff",
    "paper": "#f4f7fa",
    "drawer-bg": "#e7edf3",
    "sidebar-bg": "#0f172a",
    "sidebar-fg": "#cbd5e1",
    "sidebar-on": "#1e293b",
    "sidebar-ink": "#ffffff",
    "fg": "#0f172a",
    "fg-soft": "#334155",
    "muted": "#536276",
    "border": "#d5dde7",
    "border-2": "#b4c0ce",
    "hairline": "#e4eaf1",
    "accent": "#0c665f",
    "accent-soft": "#e1f2f0",
    "accent-contrast": "#ffffff",
    "link": "#0b5c94",
    "ok": "#146c35",
    "warn": "#8a4600",
    "bad": "#b3201f",
    "info": "#1d4f91",
    "info-soft": "#e5eefb",
    "kpi": "#4338ca",
    "kpi-soft": "#e6e4fd",
    "third": "#8a4600",
    "third-soft": "#fcefd9",
    "find": "#fef3c7",
    "tint": "rgba(15, 23, 42, 0.06)",
    "mark": "#0c665f",
    "mark-soft": "#d5dde7",
    "series-spy": "#de8f05",
    "series-qqq": "#5b8def",
    "series-policy": "#949494",
    "seg-1": "#0f172a",
    "seg-2": "#334155",
    "seg-3": "#64748b",
    "seg-4": "#94a3b8",
    "seg-5": "#cbd5e1",
    "shadow-pop": "0 10px 28px rgba(15, 23, 42, 0.14)",
    "shadow-side": "-2px 0 6px rgba(15, 23, 42, 0.05), -14px 0 36px rgba(15, 23, 42, 0.12)",
    "scrim": "rgba(15, 23, 42, 0.42)",
    "glass-bg": "rgba(255, 255, 255, 0.94)",
    "glass-border": "rgba(15, 23, 42, 0.08)",
}

PALETTE_WHITE_OVERRIDES: dict[str, str] = {
    "bg": "#ffffff",
    "paper": "#eef2f6",
    "hairline": "#e7ecf2",
}

# Dark: the same roles on a deep slate canvas.
PALETTE_DARK: dict[str, str] = {
    "bg": "#0b1220",
    "surface": "#131c2b",
    "paper": "#182334",
    "drawer-bg": "#1c293b",
    "sidebar-bg": "#0f172a",
    "sidebar-fg": "#cbd5e1",
    "sidebar-on": "#1e293b",
    "sidebar-ink": "#ffffff",
    "fg": "#e8eef6",
    "fg-soft": "#c5d0dd",
    "muted": "#9fadbf",
    "border": "#2c3a4e",
    "border-2": "#43546b",
    "hairline": "#223044",
    "accent": "#63d2c6",
    "accent-soft": "#12383a",
    "accent-contrast": "#0b1220",
    "link": "#82c4f5",
    "ok": "#63d18d",
    "warn": "#f2b45f",
    "bad": "#ff9691",
    "info": "#93bdf7",
    "info-soft": "#172a47",
    "kpi": "#b3adfb",
    "kpi-soft": "#26234f",
    "third": "#f2b45f",
    "third-soft": "#3a2a10",
    "find": "#5a4410",
    "tint": "rgba(232, 238, 246, 0.08)",
    "mark": "#63d2c6",
    "mark-soft": "#2c3a4e",
    "series-spy": "#de8f05",
    "series-qqq": "#5b8def",
    "series-policy": "#949494",
    "seg-1": "#e8eef6",
    "seg-2": "#c5d0dd",
    "seg-3": "#94a3b8",
    "seg-4": "#64748b",
    "seg-5": "#334155",
    "shadow-pop": "0 14px 36px rgba(0, 0, 0, 0.55)",
    "shadow-side": "-2px 0 6px rgba(0, 0, 0, 0.35), -14px 0 36px rgba(0, 0, 0, 0.45)",
    "scrim": "rgba(0, 0, 0, 0.62)",
    "glass-bg": "rgba(19, 28, 43, 0.94)",
    "glass-border": "rgba(255, 255, 255, 0.06)",
}

FONT_TOKENS: dict[str, str] = {
    "sans": "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', system-ui, sans-serif",
    "serif": "'Source Serif 4', 'Iowan Old Style', Georgia, serif",
    "mono": "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace",
}

TYPE_SCALE: dict[str, str] = {
    "fs-display": "24px",
    "fs-title": "15px",
    "fs-body": "13px",
    "fs-caption": "11.5px",
    "fs-prose": "14.5px",
}

SPACING_SCALE: dict[str, str] = {
    "sp-half": "2px",
    "sp-1": "4px",
    "sp-2": "8px",
    "sp-3": "12px",
    "sp-4": "16px",
    "sp-5": "24px",
    "sp-6": "32px",
}

# Shared shell, geometry, motion, and elevation tokens (3 radii, flat cards).
CHROME_TOKENS: dict[str, str] = {
    "sidebar-width": "176px",
    "sidebar-collapsed-width": "72px",
    "main-max-width": "1240px",
    "spine-width": "238px",
    "spine-rail-width": "56px",
    "panel-width": "410px",
    "col": "95ch",
    "page-width": "1120px",
    "drawer-width": "540px",
    "header-height": "48px",
    "secbar-height": "36px",
    "nav-item-height": "32px",
    "icon-size": "16px",
    "icon-button-size": "32px",
    "mobile-control-font-size": "16px",
    "touch-target-size": "44px",
    "reading-measure": "var(--col)",
    "z-popover": "60",
    "z-scrim": "80",
    "z-drawer": "90",
    "z-modal": "300",
    "radius-sm": "4px",
    "radius": "6px",
    "radius-full": "999px",
    "transition": "150ms ease",
    "transition-fluid": "220ms cubic-bezier(0.16, 1, 0.3, 1)",
    "shadow-card": "none",
    "shadow-card-hover": "none",
    "shadow-drawer": "-12px 0 32px rgba(15, 23, 42, 0.18)",
}

_SCALE_TOKENS: dict[str, str] = {
    **TYPE_SCALE,
    **SPACING_SCALE,
    **CHROME_TOKENS,
}


def _vars(palette: dict[str, str], indent: str = "  ") -> str:
    return "\n".join(f"{indent}--{name}: {value};" for name, value in palette.items())


def palette_css(default: str = "paper") -> str:
    """Emit the shared palette and scale tokens as CSS custom-property blocks.

    ``default="paper"`` emits the light slate ``:root`` plus
    ``[data-theme="white"]`` and ``[data-theme="dark"]`` overrides.
    ``default="dark"`` emits a dark-only ``:root``.
    """
    if default == "dark":
        return ":root {\n" + _vars({**PALETTE_DARK, **FONT_TOKENS, **_SCALE_TOKENS}) + "\n}\n"
    if default != "paper":
        raise ValueError(f"default must be 'paper' or 'dark', got {default!r}")
    white = {**PALETTE_LIGHT, **PALETTE_WHITE_OVERRIDES}
    white_delta = {k: v for k, v in white.items() if PALETTE_LIGHT.get(k) != v}
    return (
        ":root {\n"
        + _vars({**PALETTE_LIGHT, **FONT_TOKENS, **_SCALE_TOKENS})
        + "\n}\n\n"
        + ':root[data-theme="white"] {\n'
        + _vars(white_delta)
        + "\n}\n\n"
        + ':root[data-theme="dark"] {\n'
        + _vars(PALETTE_DARK)
        + "\n}\n"
    )


def _glyph_ink(hex_color: str) -> str:
    """A palette hex as the URL-encoded ink of an inline SVG data URI."""
    return "%23" + hex_color.lstrip("#")


# The two theme-dependent glyphs, DERIVED from the palette rather than copied
# from it (2026-07-25). These strings previously froze `%23888b94` and
# `%230c0d10` while their comments claimed they tracked --muted and
# --accent-contrast; the palette warming falsified both silently, and nothing
# failed — a chevron simply kept rendering in the old cool gray on a warm
# surface. Deriving them removes that drift class entirely: a palette edit now
# repaints the glyphs, and `test_glyph_ink_tracks_the_palette` pins the link.
#
# Still URL-encoded with no literal braces/quotes/#, so the strings survive both
# raw f-string assembly and brace-doubled .format templates.
_CHEVRON_TEMPLATE = (
    "url('data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 "
    "viewBox=%220 0 16 16%22%3E%3Cpath d=%22M4 6l4 4 4-4%22 stroke=%22{ink}%22 "
    "stroke-width=%221.6%22 fill=%22none%22 stroke-linecap=%22round%22 "
    "stroke-linejoin=%22round%22/%3E%3C/svg%3E')"
)
# Chevron for single-selects + the disclosure (summary) marker. Stroke is each
# theme's --muted.
_CHEVRON_DARK = _CHEVRON_TEMPLATE.format(ink=_glyph_ink(PALETTE_DARK["muted"]))
_CHEVRON_LIGHT = _CHEVRON_TEMPLATE.format(ink=_glyph_ink(PALETTE_LIGHT["muted"]))

# Checkmark for the kit-drawn checkbox (:checked). Sits ON the accent fill, so
# its ink is each theme's --accent-contrast (near-white on the light theme's
# dark-blue accent, near-black on the dark theme's light-blue accent).
_CHECK_TEMPLATE = (
    "url('data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 "
    "viewBox=%220 0 16 16%22%3E%3Cpath d=%22M3.5 8.5l3 3 6-7%22 stroke=%22{ink}%22 "
    "stroke-width=%222%22 fill=%22none%22 stroke-linecap=%22round%22 "
    "stroke-linejoin=%22round%22/%3E%3C/svg%3E')"
)
_CHECK_LIGHT = _CHECK_TEMPLATE.format(ink=_glyph_ink(PALETTE_LIGHT["accent-contrast"]))
_CHECK_DARK = _CHECK_TEMPLATE.format(ink=_glyph_ink(PALETTE_DARK["accent-contrast"]))


# The element baseline + the component classes. Theme-independent: the two
# theme-dependent declarations (color-scheme, chevron ink) are prepended by
# controls_css().
_CONTROLS_BODY = """
/* ---- Global application baseline ---- */
:where(body) {
  font-family: var(--sans); font-size: var(--fs-body);
  color: var(--fg); background: var(--bg);
}

/* ---- Work OS application chrome: one sidebar, nav item, and icon family ---- */
.k-sidebar {
  width: var(--sidebar-width); background: var(--surface);
  border-right: 1px solid var(--border);
}
.k-icon { width: var(--icon-size); height: var(--icon-size); flex: none; }
.k-icon-btn {
  width: var(--icon-button-size); height: var(--icon-button-size); padding: 0;
  align-items: center; justify-content: center; color: var(--muted);
}
.k-icon-btn:hover, .k-icon-btn.active { color: var(--fg); background: var(--paper); }
.k-nav-item {
  width: 100%; min-height: var(--nav-item-height); padding: 0 var(--sp-2);
  justify-content: flex-start; gap: var(--sp-2); border-color: transparent;
  color: var(--muted); font-weight: 500;
}
.k-nav-item:hover { color: var(--fg); background: var(--paper); }
.k-nav-item.active, .k-nav-item[aria-selected="true"] {
  color: var(--fg); background: var(--accent-soft); border-color: transparent;
}
.k-nav-item.active .k-icon, .k-nav-item[aria-selected="true"] .k-icon {
  color: var(--accent);
}

/* Native hidden state must take precedence over the kit's layout rules.
   Keep until-found content available to browser search and fragment navigation. */
[hidden]:not([hidden="until-found" i]) { display: none !important; }

/* ---- form-control baseline (kit): kill the native look everywhere ---- */
select, textarea, input[type="text"], input[type="search"], input[type="number"],
input[type="date"], input[type="email"], input[type="url"], input[type="password"],
input:not([type]) {
  font: inherit; font-size: var(--fs-body); color: var(--fg);
  background-color: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius-sm); padding: 6px 10px;
  transition: border-color var(--transition), box-shadow var(--transition);
}
select:not([multiple]) {
  appearance: none; -webkit-appearance: none; cursor: pointer;
  background-image: var(--k-chevron); background-repeat: no-repeat;
  background-position: right 9px center; background-size: 14px;
  padding-right: 28px;
}
select[multiple] { padding: 4px; }
select[multiple] option { padding: 3px 8px; border-radius: var(--radius); }
textarea { resize: vertical; font-family: var(--sans); }
select:focus-visible, textarea:focus-visible, input:focus-visible {
  outline: none; border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
}
::placeholder { color: var(--muted); opacity: 1; }

/* ---- own every pixel: no native chrome anywhere the OS would draw its own.
   The kit draws the checkbox/radio, hides the search-cancel/number-spinner/
   resizer widgets, themes the scrollbars, tames autofill, and owns the text
   selection + caret — so a surface never inherits an OS accent it can't match
   the palette to. ---- */

/* themed thin scrollbars (Firefox + WebKit) */
* { scrollbar-width: thin; scrollbar-color: var(--border-2) transparent; }
*::-webkit-scrollbar { width: 10px; height: 10px; }
*::-webkit-scrollbar-track { background: transparent; }
*::-webkit-scrollbar-thumb { background: var(--border-2);
  border-radius: var(--radius-full); border: 2px solid transparent;
  background-clip: padding-box; }
*::-webkit-scrollbar-thumb:hover { background: var(--muted); }

/* kit-drawn checkbox / radio (the native accent-color box is gone) */
input[type="checkbox"], input[type="radio"] {
  appearance: none; -webkit-appearance: none; flex: none;
  width: 15px; height: 15px; margin: 0; vertical-align: -2px; cursor: pointer;
  border: 1px solid var(--border-2); background: var(--paper);
  transition: border-color var(--transition), background var(--transition);
}
input[type="checkbox"] { border-radius: var(--radius); }
input[type="radio"] { border-radius: var(--radius-full); }
input[type="checkbox"]:checked, input[type="radio"]:checked {
  border-color: var(--accent); background-color: var(--accent);
}
input[type="checkbox"]:checked {
  background-image: var(--k-check); background-repeat: no-repeat;
  background-position: center; background-size: 13px;
}
input[type="radio"]:checked { box-shadow: inset 0 0 0 2px var(--surface); }

/* hide the native search-cancel, number spinners, and drag-resize handle */
input[type="search"]::-webkit-search-cancel-button { -webkit-appearance: none; appearance: none; }
input[type="number"]::-webkit-inner-spin-button,
input[type="number"]::-webkit-outer-spin-button { -webkit-appearance: none; appearance: none; margin: 0; }
input[type="number"] { -moz-appearance: textfield; appearance: textfield; }
::-webkit-resizer { display: none; }

/* autofill: repaint the browser's yellow inset over the kit surface */
input:-webkit-autofill, input:-webkit-autofill:hover, input:-webkit-autofill:focus,
textarea:-webkit-autofill, select:-webkit-autofill {
  -webkit-text-fill-color: var(--fg);
  -webkit-box-shadow: 0 0 0 1000px var(--paper) inset;
  caret-color: var(--fg);
}

/* text selection + caret ride the accent */
::selection { background: color-mix(in srgb, var(--accent) 28%, transparent); }
input, textarea, select, [contenteditable] { caret-color: var(--accent); }

/* ---- button hierarchy: primary (one per view) / quiet / danger ---- */
.k-btn {
  display: inline-flex; align-items: center; gap: 6px;
  font: inherit; font-size: var(--fs-body); font-weight: 600; line-height: 1.3;
  border-radius: var(--radius-sm); padding: 6px 12px; cursor: pointer;
  border: 1px solid transparent; background: transparent; color: var(--fg);
  white-space: nowrap;
  transition: color var(--transition), border-color var(--transition),
    background var(--transition);
}
.k-btn-primary { background: var(--accent); border-color: var(--accent); color: var(--accent-contrast); }
.k-btn-primary:hover { background: color-mix(in srgb, var(--accent) 88%, var(--fg)); border-color: color-mix(in srgb, var(--accent) 88%, var(--fg)); }
.k-btn-quiet { background: var(--surface); border-color: var(--border); color: var(--fg-soft); }
.k-btn-quiet:hover { color: var(--fg); border-color: var(--border-2); background: var(--paper); }
.k-btn-danger { border-color: transparent; color: var(--bad); }
.k-btn-danger:hover { border-color: var(--bad); background: color-mix(in srgb, var(--bad) 8%, transparent); }
.k-btn[disabled] { opacity: 0.5; cursor: default; pointer-events: none; }
/* pressed/in-flight state — CCAction.busy() sets aria-busy. Slightly less dim
   than [disabled] so "working" reads apart from "unavailable". */
.k-btn[aria-busy="true"] { opacity: 0.6; pointer-events: none; }
/* min-height 24px (UX audit 2026-07-18): the WCAG/repo hit-target floor —
   fs-caption + the old 3px padding measured ~23px, just under it. */
.k-btn-sm { font-size: var(--fs-caption); padding: 3px 9px; min-height: 24px; }

/* ---- chips: ONE badge shape (radius-full · caption · uppercase) ---- */
.k-chip {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: var(--fs-caption); font-weight: 600; line-height: 1.5;
  text-transform: uppercase; letter-spacing: 0.05em;
  border-radius: var(--radius-full); padding: 1px 8px;
  border: 1px solid var(--border); color: var(--muted); background: transparent;
  white-space: nowrap;
}
.k-chip-ok   { color: var(--ok);   border-color: color-mix(in srgb, var(--ok) 45%, transparent); }
.k-chip-warn { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 45%, transparent); }
.k-chip-bad  { color: var(--bad);  border-color: color-mix(in srgb, var(--bad) 45%, transparent); }
.k-chip-accent { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 45%, transparent); }
.k-chip-mono { font-family: var(--mono); text-transform: none; letter-spacing: 0.02em; }
button.k-chip, .k-chip-btn { cursor: pointer; font: inherit; font-size: var(--fs-caption);
  font-weight: 600; transition: color var(--transition), border-color var(--transition); }
button.k-chip:hover, .k-chip-btn:hover { color: var(--fg); border-color: var(--border-2); }
button.k-chip.is-on, .k-chip-btn.is-on { color: var(--accent); border-color: var(--accent); }

/* ---- chip-tab: the section-nav / pane-switcher variant of a clickable chip
   (owner directive 2026-08-02 — sticky nav bands must never change height
   between active and inactive chips). Same pill shape as any other chip;
   its ACTIVE state is a 2px accent underline (an inset box-shadow, which
   never resizes the box) + accent text, NEVER a filled pill or a
   full-perimeter border recolor. Compose as .k-chip.k-chip-btn.k-chip-tab
   and toggle .is-on exactly like any other chip — every console's jump-nav
   and pane-switcher chips share this ONE primitive instead of each
   reinventing an active-state treatment. ---- */
.k-chip-tab { border-color: transparent; }
.k-chip-tab.is-on {
  color: var(--accent); border-color: transparent;
  box-shadow: inset 0 -2px 0 0 var(--accent);
}
/* button.k-chip.is-on outranks the rule above; restate the no-perimeter rule
   at matching specificity so a <button> tab never gains an accent ring. */
button.k-chip.k-chip-tab.is-on { border-color: transparent; }

/* ---- the canonical ticker label: mono symbol + muted truncated name ---- */
.k-tick { display: inline-flex; align-items: baseline; gap: 7px; min-width: 0;
  max-width: 100%; }
.k-tick-sym { font-family: var(--mono); font-weight: 600; letter-spacing: 0.02em;
  color: var(--fg); text-decoration: none; }
.k-tick-sym-display { font-size: var(--fs-display); }
a.k-tick-sym:hover { color: var(--accent); }
.k-tick-name { font-family: var(--sans); font-weight: 400; font-size: var(--fs-caption);
  color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  max-width: 20ch; }
.k-tick-wide .k-tick-name { max-width: 36ch; }

/* ---- shared popover list (combobox results, palette rows) ---- */
.k-menu { margin: 0; padding: 4px 0; list-style: none;
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius); box-shadow: var(--shadow-pop); }
.k-menu li { padding: 6px 12px; cursor: pointer; font-size: var(--fs-body); }
.k-menu li.sel, .k-menu li:hover { background: var(--paper); }

/* ---- searchable single-select: one app-owned trigger + listbox everywhere ---- */
.k-select-shell { position: relative; display: inline-flex; min-width: 0; max-width: 100%; }
.k-select-native {
  position: absolute !important; inline-size: 1px !important; block-size: 1px !important;
  margin: -1px !important; padding: 0 !important; border: 0 !important;
  overflow: hidden !important; clip: rect(0 0 0 0) !important;
  clip-path: inset(50%) !important; white-space: nowrap !important;
}
.k-select-shell > .k-select-trigger {
  inline-size: 100%; min-inline-size: 0; min-block-size: var(--icon-button-size);
  display: inline-flex; align-items: center; justify-content: space-between; gap: var(--sp-3);
  border: 1px solid var(--border); border-radius: var(--radius);
  padding: 6px 28px 6px 10px; color: var(--fg); background-color: transparent;
  background-image: var(--k-chevron); background-repeat: no-repeat;
  background-position: right 9px center; background-size: 14px;
  font: inherit; font-size: var(--fs-body); text-align: start; cursor: pointer;
  transition: border-color var(--transition), box-shadow var(--transition);
}
.k-select-trigger:hover { border-color: var(--border-2); }
.k-select-trigger:focus-visible, .k-select-trigger[aria-expanded="true"] {
  outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft);
}
.k-select-trigger[aria-expanded="true"] { background-image: none; padding-inline-end: 10px; }
.k-select-trigger-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.k-select-shell > .k-select-menu {
  position: absolute; z-index: var(--z-popover); inset-block-start: calc(100% + var(--sp-1));
  inset-inline-start: 0; min-inline-size: max(100%, 240px);
  max-inline-size: min(340px, calc(100vw - var(--sp-6)));
  max-block-size: min(320px, 48vh); overflow-y: auto; margin: 0; padding: var(--sp-1);
  list-style: none; background: var(--surface); border: 1px solid var(--border-2);
  border-radius: var(--radius); box-shadow: var(--shadow-pop);
}
.k-select-menu[hidden] { display: none !important; }
.k-select-option {
  min-block-size: var(--icon-button-size); display: flex; align-items: center;
  justify-content: space-between; gap: var(--sp-3); padding: 6px 10px;
  border-radius: var(--radius); color: var(--fg-soft); cursor: pointer;
}
.k-select-option[hidden] { display: none !important; }
.k-select-option:hover, .k-select-option[data-active="true"] { color: var(--fg); background: var(--paper); }
.k-select-option[aria-selected="true"] { color: var(--accent); }
.k-select-option[aria-disabled="true"] { opacity: 0.5; cursor: default; }
.k-select-option-count { flex: none; color: var(--muted); font-family: var(--mono); font-size: var(--fs-caption); }
.k-select-empty { padding: var(--sp-3); color: var(--muted); font-size: var(--fs-caption); }
.k-select-live { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }

/* ---- field/section caption. .k-label-mark is the DOCUMENT tone (§6.3): the
   same caption in the editorial ochre, for a research document's section
   labels. A tone modifier, not a new class — same shape, same weight. ---- */
.k-label { font-size: var(--fs-caption); font-weight: 600; color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.07em; }
.k-label-mark { color: var(--mark); letter-spacing: 0.12em; }

/* ---- mobile platform floors: prevent iOS focus zoom and preserve touch reach ---- */
@media (max-width: 768px) {
  input, select, textarea { font-size: var(--mobile-control-font-size); }
  .k-select-trigger { min-block-size: var(--touch-target-size); font-size: var(--mobile-control-font-size); }
  [data-k-select-shell="true"] > .k-select-menu {
    position: fixed; inset-block: auto calc(var(--sp-3) + env(safe-area-inset-bottom));
    inset-inline: var(--sp-3); inline-size: auto; min-inline-size: 0;
    max-inline-size: none; max-block-size: min(52vh, 360px);
  }
  .k-select-option { min-block-size: var(--touch-target-size); }
  .k-icon-btn, .k-nav-item { min-width: var(--touch-target-size);
    min-height: var(--touch-target-size); }
}

/* ---- data table: ONE cell padding (design-sync 2026-07-19 unified .p-table
   with .prose table — both are var(--sp-2) var(--sp-3) now). .p-table is the
   command-center layout; .prose table is rendered-prose. Same rhythm. ---- */
.p-table { width: 100%; border-collapse: collapse; font-size: var(--fs-body); }
.p-table th, .p-table td {
  padding: var(--sp-2) var(--sp-3); border-bottom: 1px solid var(--border);
  text-align: left; vertical-align: top;
}
.p-table td.num, .p-table th.num {
  text-align: right; font-variant-numeric: tabular-nums;
}

/* (The neutral .p-pill inline badge was folded into .k-pill — design-sync
   2026-07-19: a colorless pill is just .k-pill with no tone modifier.) */

/* ---- status/score pills: ONE filled badge — a soft status fill + token ink
   (design_language §3). This is the canonical replacement for the per-panel
   raw-hex pill systems (.ev-score-*, .badge.b-*, the calib/cockpit/memo tone
   pairs): a status pill never freehands a background/foreground hex pair. ---- */
.k-pill {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 8px; border-radius: var(--radius-full);
  font-size: var(--fs-caption); font-weight: 600; line-height: 1.45;
  letter-spacing: 0.02em; white-space: nowrap; font-variant-numeric: tabular-nums;
  background: var(--paper); color: var(--fg-soft);
}
.k-pill-ok     { background: color-mix(in srgb, var(--ok) 11%, transparent);     color: var(--ok); }
.k-pill-warn   { background: color-mix(in srgb, var(--warn) 12%, transparent);   color: var(--warn); }
.k-pill-bad    { background: color-mix(in srgb, var(--bad) 11%, transparent);    color: var(--bad); }
.k-pill-accent { background: color-mix(in srgb, var(--accent) 12%, transparent); color: var(--accent); }

/* ---- status wells: the soft-filled BLOCK sibling of .k-pill (KPI cards,
   callouts, tone rows) — same color-mix family, box radius instead of full.
   Ink stays --fg; a status word inside can take its own .k-pill. ---- */
.k-well { background: var(--paper); border-radius: var(--radius); padding: var(--sp-3) var(--sp-4); }
.k-well-title, .cc-drawer-head, .cc-peek-head {
  margin: 0; font-size: var(--fs-title); font-weight: 600; color: var(--fg);
}
.cc-drawer-head, .cc-peek-head {
  display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2);
}
.k-well-ok     { background: color-mix(in srgb, var(--ok) 16%, transparent); }
.k-well-warn   { background: color-mix(in srgb, var(--warn) 16%, transparent); }
.k-well-bad    { background: color-mix(in srgb, var(--bad) 16%, transparent); }
.k-well-accent { background: color-mix(in srgb, var(--accent) 16%, transparent); }

/* ---- status dot: ONE filled circular tick (design_language §4). THE single
   home of the ok/warn/bad → --ok/--warn/--bad mapping four surfaces duplicated
   under .dot-*, .fdot-*, .ch-dot-*, .cc-system-dot-*. Fill is `currentColor`, so a
   tone modifier only sets `color` (mirrors the .k-prov-tick idiom): the same
   class colors a bg circle here and — where a surface still needs a neutral or
   bespoke shade — takes any local `color`. Diameter comes from the one
   master-owned dot token; surfaces add layout only. ---- */
.k-dot { display: inline-block; width: 6px; height: 6px;
  border-radius: var(--radius-full); background: currentColor; vertical-align: middle; }
.k-dot-ok    { color: var(--ok); }
.k-dot-warn  { color: var(--warn); }
.k-dot-bad   { color: var(--bad); }
.k-dot-muted { color: var(--muted); }

/* ---- green/red number text: the one positive/negative numeric tone
   (P&L cells, deltas, alpha). Status green/red only — the report's .pos
   accent-wayfinding is a separate, local concern and is NOT this. ---- */
.k-num-pos { color: var(--ok); }
.k-num-neg { color: var(--bad); }

/* ---- empty / degraded state (design_language D4): ONE narrative line + the
   chip that fills it. Never an empty shell with explanatory prose, never a
   raw diagnostic string surfaced verbatim — the caller translates an
   engineering diagnostic into owner vocabulary before calling k_empty().
   Replaces the seven bespoke empty-state classes (.cc-empty / .dj-empty /
   .diet-empty / .dq-empty / .jr-empty / .ask-dock-empty / ad hoc .muted
   paragraphs). ---- */
.k-empty { color: var(--muted); font-size: var(--fs-body); padding: var(--sp-4) 0; }
.k-empty-chip { margin-left: var(--sp-2); }

/* ---- overlay primitive (Law 3): one scrim + one elevated panel. S4's
   CCOverlay JS registers/dismisses these (close + Esc + scrim click-out + focus
   trap/restore); the kit owns their look + open motion. Exit is instant — the
   [hidden] toggle can't animate display:none. The scrim is a neutral wash, not
   a palette color. ---- */
.k-scrim { position: fixed; inset: 0; background: var(--scrim);
  z-index: 40; animation: k-overlay-fade var(--transition); }
.k-overlay { position: fixed; z-index: 41; background: var(--surface);
  border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: var(--shadow-pop); animation: k-overlay-rise var(--transition); }
.k-overlay.k-drawer { border-radius: var(--radius); box-shadow: var(--shadow-drawer); }
.k-scrim[hidden], .k-overlay[hidden] { display: none; }
@keyframes k-overlay-fade { from { opacity: 0; } to { opacity: 1; } }
@keyframes k-overlay-rise { from { transform: translateY(6px); opacity: 0; }
  to { transform: none; opacity: 1; } }

/* ---- disclosure (details/summary): the native triangle marker is gone; the
   kit draws the one chevron (--k-chevron), rotating 90deg on [open], and the
   revealed body gets the same 150ms rise as an overlay. One marker, one motion,
   everywhere a <details> appears. A surface that wants no marker (e.g. a custom
   summary row) sets `list-style: none` and its own ::before — but by default,
   this is the disclosure look. ---- */
summary { cursor: pointer; list-style: none; }
summary::-webkit-details-marker { display: none; }
summary::before { content: ""; display: inline-block; width: 12px; height: 12px;
  margin-right: var(--sp-1); vertical-align: -1px; flex: none;
  background-image: var(--k-chevron); background-repeat: no-repeat;
  background-position: center; background-size: 12px;
  transform: rotate(-90deg); transition: transform var(--transition); }
details[open] > summary::before { transform: rotate(0deg); }
details[open] > *:not(summary) { animation: k-overlay-rise var(--transition); }

@media (prefers-reduced-motion: reduce) {
  .k-scrim, .k-overlay, details[open] > *:not(summary) { animation-duration: 0.01ms; }
  summary::before { transition: none; }
}

/* ---- panel toolbar: the ONE operating band (design_language §6.1). Title on
   the left, filters + actions on the SAME flex row to the right — never a
   title band stacked over a filter band. Emitted by panel_toolbar(). ---- */
.k-toolbar { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap;
  margin-bottom: var(--sp-3); }
.k-toolbar-title { font-size: var(--fs-title); font-weight: 600; margin: 0;
  margin-right: auto; }
.k-toolbar-controls { display: flex; align-items: center; gap: var(--sp-2);
  flex-wrap: wrap; margin-left: auto; }

/* ---- sticky chip-tab / section-nav bands (owner directive 2026-08-02):
   "sticky, cut the vertical space, accentuate with a line or shade — not
   height". Pinned just below the master shell header with a background + one hairline so content
   scrolling underneath stays readable, and its own padding trimmed to the
   low end of the --sp scale so pinning it never grows the page.
   .k-toolbar-sticky is the panel_toolbar(sticky=True) modifier (a console's
   jump-nav band); .k-chip-tabs-sticky is the same treatment for a bare chip
   row that isn't a full toolbar (the Health console's per-card pane
   switcher) — ONE offset + one look, two attachment points. ---- */
.k-toolbar-sticky, .k-chip-tabs-sticky {
  position: sticky; top: var(--header-height); z-index: 20;
  background: var(--bg); border-bottom: 1px solid var(--border);
  padding: var(--sp-1) 0; margin-bottom: var(--sp-2);
}

/* ---- rendered prose. It fills its column (max-width: none), so paragraphs, headings,
   stat strips and tables all end at the same right edge. ---- */
.prose { font-family: var(--sans); font-size: var(--fs-prose); line-height: 1.55;
  color: var(--fg-soft); max-width: none; }
.prose > :first-child { margin-top: 0; }
.prose > :last-child { margin-bottom: 0; }
.prose p { margin: 0 0 var(--sp-3); }
.prose h3 { font-family: var(--sans); font-size: var(--fs-title); font-weight: 600; color: var(--fg);
  letter-spacing: -0.01em; margin: var(--sp-4) 0 var(--sp-2); }
.prose h4, .prose h5, .prose h6 { font-family: var(--sans); font-size: var(--fs-body); font-weight: 600;
  color: var(--fg); margin: var(--sp-3) 0 var(--sp-1); }
.prose ul, .prose ol { margin: 0 0 var(--sp-3); padding-left: var(--sp-5); }
.prose li { margin-bottom: var(--sp-1); }
.prose strong { font-weight: 600; color: var(--fg); }
.prose em { font-style: italic; }
.prose code { font-family: var(--mono); font-size: var(--fs-caption);
  background: var(--paper); border-radius: var(--radius-sm); padding: 0.05em 0.35em; }
.prose hr { border: none; border-top: 1px solid var(--border); margin: var(--sp-4) 0; }
.prose table { font-family: var(--sans); width: 100%; border-collapse: collapse; font-size: var(--fs-body);
  margin: 0 0 var(--sp-3); }
.prose .k-table-shell { margin: 0 0 var(--sp-3); }
.prose .k-table-shell table { margin: 0; }
.prose th, .prose td { padding: var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
/* prose table headers are sentence-case (uppercase+tracking is reserved for the
   Label / Chip / Pill kit primitives — design-sync 2026-07-19). */
.prose th { font-size: var(--fs-caption); font-weight: 600; color: var(--muted); }

/* ---- the research document (design_language §6.3). A reading surface, not a
   panel grid: hairline rules and whitespace instead of cards, because a
   document that grows boxes starts reading as a dashboard — which is where a
   research surface loses its seriousness. --mark is ink for labels only, never
   a fill or a rule beside text.

   .k-doc-row is the load-bearing idea. A margin note attaches to the ONE
   section it annotates rather than living in a standing gutter column: a
   reserved rail is empty everywhere a note isn't, which on a long page is a
   dead strip down the whole surface. Sections with nothing to annotate are
   full-bleed and use the entire measure. ---- */
/* One column for the whole document: prose, tables and strips share its right edge. */
.k-doc { max-width: max(var(--reading-measure), var(--page-width)); }
/* A document that takes its host's width (the risk page's wide grids). */
.k-doc-fluid { max-width: none; }
.k-doc-row { display: grid;
  grid-template-columns: minmax(0, 1fr) 13.5rem;
  gap: 0 var(--sp-5); align-items: start; }

/* Masthead: identity and stamps over the page's sections. */
.k-doc-mast { margin-bottom: var(--sp-4); }

/* A side remark: small, muted, set off by a tint and never by a coloured rule. */
.k-note { font-size: var(--fs-caption); line-height: 1.55; color: var(--fg-soft);
  padding: var(--sp-2) var(--sp-3); background: var(--drawer-bg); border-radius: var(--radius); }
.k-note-title { display: block; color: var(--mark); font-size: var(--fs-caption);
  font-weight: 600; text-transform: uppercase; letter-spacing: 0.14em;
  margin-bottom: var(--sp-1); }

/* Footnote marker. Sized in em, not px: a reference mark must scale with the
   prose it sits in rather than pin to a UI step. */
.k-fn { font-size: 10.5px; font-weight: 600; line-height: 0; color: var(--link);
  vertical-align: super; margin-left: 1px; }

/* The stat band: a full-bleed strip of read-only figures between two rules.
   Compose .k-label for each cell's caption — no band-local caption class. */
.k-band { display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0 var(--sp-5); padding: var(--sp-3) 0;
  border-top: 1px solid var(--border); border-bottom: 1px solid var(--border); }
.k-band-v { display: block; font-family: var(--mono); font-size: var(--fs-title);
  font-variant-numeric: tabular-nums; margin-top: var(--sp-1); }
.k-band-x { display: block; font-size: var(--fs-caption); color: var(--muted);
  margin-top: var(--sp-1); line-height: 1.45; }

/* A recorded exchange (management Q&A, an interview). The answer is indented
   under its question by a hairline, so a dodge reads as a dodge. */
.k-qa { border-top: 1px solid var(--hairline); padding: var(--sp-2) 0 var(--sp-1); }
.k-qa:first-child { border-top: 0; padding-top: 0; }
.k-qa-q { font-family: var(--sans); font-size: var(--fs-body); line-height: 1.55;
  color: var(--fg); }
.k-qa-a { font-family: var(--sans); font-size: var(--fs-body); line-height: 1.6;
  color: var(--muted); margin-top: var(--sp-1); padding-left: var(--sp-4);
  border-left: 1px solid var(--hairline); }
.k-qa-who { font-family: var(--sans); font-size: var(--fs-caption); font-weight: 600;
  color: var(--fg-soft); }

/* ---- provenance / data-quality rows (design_language §10; Law: provenance is
   actionable). prov_row()/prov_drawer()/prov_case() are the ONE render boundary
   for any data-quality row — the report Sources tab, the System Validation
   panel, the freshness peek, the evals failed-case drawer. The severity tick is
   the single home of the halt/warn/grey decision: tone resolves through the live
   models.validation.Severity enum (prov_severity_tone), so a writer↔reader drift
   can't mute a halt. ---- */
.k-prov { display: flex; flex-direction: column; gap: var(--sp-1); }
.k-prov-row { display: flex; align-items: baseline; gap: var(--sp-3);
  padding: var(--sp-2) 0; border-bottom: 1px solid var(--hairline); }
.k-prov-row:last-child { border-bottom: none; }
.k-prov-label { flex: 1 1 auto; min-width: 0; font-size: var(--fs-body);
  color: var(--fg); overflow: hidden; text-overflow: ellipsis; }
.k-prov-stamp { flex: none; font-size: var(--fs-caption); color: var(--muted); }
.k-prov-note { flex: none; font-size: var(--fs-caption); color: var(--muted); }
.k-prov-actions { flex: none; display: inline-flex; align-items: center;
  gap: var(--sp-2); }

/* severity tick = Dot + Label (design-sync 2026-07-19: was the bespoke
   .k-prov-tick; now composed from the kit's .k-dot tone + .k-label — prov_
   severity_tick() emits `<span class="k-prov-sev"><span class="k-dot k-dot-
   {tone}"></span><span class="k-label">HALT</span></span>`). The tone rides the
   dot (prov_severity_tone); the uppercase word is a plain .k-label. THE one
   place halt/warn/grey is decided — an unknown severity degrades to a muted
   dot, never the wrong color. .k-prov-sev is layout only. */
.k-prov-sev { display: inline-flex; align-items: center; gap: var(--sp-1);
  white-space: nowrap; }

/* (The bespoke .k-prov-act inline action was folded into the button kit —
   design-sync 2026-07-19: prov_action() now emits `.k-btn .k-btn-quiet
   .k-btn-sm` (a small quiet button, or an `<a>` carrying the same classes for
   the /source deep-link). One button shape, one hover.) */

/* drill-down drawer (generalizes the evals failed-case drawer): a <details>
   whose summary toggles the body; per-case rows nest inside. */
.k-prov-drawer { margin: var(--sp-1) 0; }
.k-prov-drawer > summary, .k-prov-case > summary { cursor: pointer;
  list-style: none; font-size: var(--fs-caption); color: var(--muted);
  padding: var(--sp-1) 0; }
.k-prov-drawer > summary:hover, .k-prov-case > summary:hover { color: var(--fg); }
.k-prov-case { margin: var(--sp-1) 0; padding-left: var(--sp-3);
  border-left: 1px solid var(--border); }
.k-prov-case > summary { display: flex; align-items: baseline; gap: var(--sp-2); }
.k-prov-rationale { font-size: var(--fs-caption); color: var(--fg-soft);
  margin: var(--sp-1) 0; }
.k-prov-evidence { display: grid; grid-template-columns: 1fr 1fr;
  gap: var(--sp-2); margin: var(--sp-1) 0; }
.k-prov-evidence-label { font-size: var(--fs-caption); color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.04em; }
.k-prov-evidence pre { font-family: var(--mono); font-size: var(--fs-caption);
  color: var(--fg-soft); background: var(--paper); border: 1px solid var(--border);
  border-radius: var(--radius); padding: var(--sp-2); margin: var(--sp-1) 0 0;
  white-space: pre-wrap; word-break: break-word; overflow-x: auto; }

/* ---- card surface + compact content roles: hairline planes, no drop shadow ---- */
.k-card {
  min-width: 0; padding: var(--sp-4); overflow: hidden; user-select: text;
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius); box-shadow: var(--shadow-card);
}
.k-card-dense { padding: var(--sp-2) var(--sp-3); }
.k-card-stack { display: flex; flex-direction: column; gap: var(--sp-3); }
.k-card-dense.k-card-stack { gap: var(--sp-2); }
.k-card-head { display: flex; align-items: flex-start; justify-content: space-between;
  gap: var(--sp-3); min-width: 0; }
.k-card-heading { display: flex; flex-direction: column; gap: var(--sp-1); min-width: 0; }
.k-card-section { display: flex; flex-direction: column; gap: var(--sp-3); }
.k-card-stat { padding: 0; }
.k-card-action { padding: var(--sp-2) var(--sp-3); }
.k-card-nav { display: flex; flex-direction: column; gap: var(--sp-1); }
.k-card-title { margin: 0; font-size: var(--fs-title); font-weight: 600; color: var(--fg); letter-spacing: -0.01em; }
.k-card-row-title { margin: 0; font-size: var(--fs-body); font-weight: 600; color: var(--fg); }
.k-card-meta { margin: 0; font-size: var(--fs-caption); color: var(--muted); }
.k-stat-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); }
.k-stat-cell { min-width: 0; padding: var(--sp-4); border-inline-start: 1px solid var(--hairline); }
.k-stat-cell:first-child { border-inline-start: 0; }
.k-section-head { display: flex; align-items: baseline; justify-content: space-between;
  gap: var(--sp-3); min-width: 0; }
.k-section-title { margin: 0; font-size: var(--fs-title); font-weight: 600; color: var(--fg); letter-spacing: -0.01em; }
.k-section-meta { margin: 0; font-size: var(--fs-caption); color: var(--muted); }
.k-table-shell { min-width: 0; overflow: hidden; background: var(--surface);
  border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: var(--shadow-card); }
@media (max-width: 47.5rem) {
  .k-stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .k-stat-cell:nth-child(odd) { border-inline-start: 0; }
  .k-stat-cell:nth-child(n + 3) { border-block-start: 1px solid var(--hairline); }
  .k-card-head, .k-section-head { align-items: stretch; flex-direction: column; }
}
/* ---- Work OS Card Transitions & Zero-Layout-Pop Dismissal ---- */
.k-card-interactive {
  transition: border-color var(--transition), background-color var(--transition);
}
.k-card-interactive:hover {
  border-color: var(--border-2);
  background: color-mix(in srgb, var(--surface) 92%, var(--paper));
}
.card-dismissing {
  transform: scale(0.98) !important;
  opacity: 0 !important;
  max-height: 0 !important;
  padding-top: 0 !important;
  padding-bottom: 0 !important;
  margin-top: 0 !important;
  margin-bottom: 0 !important;
  border-color: transparent !important;
}

/* ---- Card Grid Layouts ---- */
.k-grid-shell, .k-grid-single { display: grid; grid-template-columns: minmax(0, 1fr); }
.k-grid-split-rail { display: grid; grid-template-columns: minmax(0, 1fr) 360px; }
.k-grid-split-rail-lg { display: grid; grid-template-columns: minmax(0, 1fr) 400px; }
.k-grid-matrix { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
.card-grid-action { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: var(--sp-4); }
.card-grid-stat { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: var(--sp-4); }
.card-grid-risk { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: var(--sp-4); }

/* ---- Performance & Stat Numbers ---- */
.stat-heading { font-size: var(--fs-caption); color: var(--muted); font-weight: 600; text-transform: uppercase; letter-spacing: 0.07em; }
.stat-number { font-family: var(--mono); font-size: var(--fs-display); font-weight: 600; line-height: 1.15; letter-spacing: -0.02em; margin-top: var(--sp-1); font-feature-settings: 'tnum', 'zero'; }
.stat-subtext { font-size: var(--fs-caption); color: var(--muted); margin-top: var(--sp-1); }

/* ---- Time Horizon Picker ---- */
.picker-container { display: flex; gap: var(--sp-1); background: var(--paper); padding: var(--sp-1); border-radius: var(--radius); border: 1px solid var(--border); }
.picker-btn { padding: var(--sp-1) var(--sp-2); font-size: var(--fs-caption); }

/* ---- Relative Performance Bar Comparator ---- */
.perf-bar-track { background: var(--paper); height: 8px; border-radius: var(--radius-full); overflow: hidden; display: flex; margin-top: var(--sp-2); }
.perf-bar-fill { height: 100%; border-radius: var(--radius-full); transition: width 400ms cubic-bezier(0.16, 1, 0.3, 1); }

/* ---- Provenance & Drill Handles ---- */
.drill-handle { border-bottom: 1px dotted var(--accent); color: var(--fg); cursor: pointer; padding: 0 var(--sp-half); border-radius: var(--radius-sm); transition: color var(--transition), background-color var(--transition); }
.drill-handle:hover { color: var(--accent); border-bottom-style: solid; background-color: var(--accent-soft); }

/* ---- Generation 3 Work OS Primitives ---- */
.k-desk-hero { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap; padding: var(--sp-3); background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); box-shadow: var(--shadow-card); }
.k-say-do-timeline { display: flex; flex-direction: column; gap: var(--sp-2); padding: var(--sp-3); background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); }
.k-say-do-item { display: grid; grid-template-columns: auto 1fr auto; align-items: baseline; gap: var(--sp-3); padding: var(--sp-2) 0; border-bottom: 1px solid var(--hairline); }
.k-say-do-item:last-child { border-bottom: none; }
.k-matrix-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: var(--sp-3); }
.k-action-card { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); padding: var(--sp-3); background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); box-shadow: var(--shadow-card); }
.desk-stats-strip { display: flex; align-items: center; gap: var(--sp-4); flex-wrap: wrap; }
.desk-tabs-bar { display: flex; gap: var(--sp-2); border-bottom: 1px solid var(--border); padding-bottom: var(--sp-1); margin: var(--sp-2) 0; }
"""


def controls_css(default: str = "paper") -> str:
    """The control kit as a CSS block; compose right after ``palette_css``.

    Mirrors ``palette_css``'s two modes: ``"dark"`` pins a dark
    ``color-scheme`` (native select menus, date pickers, and scrollbars render
    dark) and the dark chevron; ``"paper"`` emits light-scheme defaults plus
    the ``[data-theme="dark"]`` overrides for theme-switching surfaces.
    """
    if default == "dark":
        head = (
            ":root { color-scheme: dark; "
            "--k-chevron: " + _CHEVRON_DARK + "; "
            "--k-check: " + _CHECK_DARK + "; }\n"
        )
    elif default == "paper":
        head = (
            ":root { color-scheme: light; "
            "--k-chevron: " + _CHEVRON_LIGHT + "; "
            "--k-check: " + _CHECK_LIGHT + "; }\n"
            ':root[data-theme="dark"] { color-scheme: dark; '
            "--k-chevron: " + _CHEVRON_DARK + "; "
            "--k-check: " + _CHECK_DARK + "; }\n"
        )
    else:
        raise ValueError(f"default must be 'paper' or 'dark', got {default!r}")
    return head + _CONTROLS_BODY


_CONTROLS_JS = r"""
(function () {
  'use strict';
  if (window.KSelect && window.KSelect.version === '1') return;

  const states = new WeakMap();
  let openState = null;
  let optionSequence = 0;

  function isEditable(target) {
    return target instanceof Element && Boolean(target.closest(
      'input, textarea, [contenteditable="true"], [contenteditable=""]'
    ));
  }

  function optionLabel(option) {
    return String(option.label || option.textContent || '').trim();
  }

  function searchableText(option) {
    return (optionLabel(option) + ' ' + String(option.dataset.searchAliases || ''))
      .trim().toLocaleLowerCase();
  }

  function selectedLabel(state) {
    const option = state.select.selectedOptions && state.select.selectedOptions[0];
    return option ? optionLabel(option) : String(state.select.dataset.placeholder || 'Choose');
  }

  function announce(state, message) {
    state.live.textContent = '';
    window.requestAnimationFrame(function () { state.live.textContent = message; });
  }

  function visibleOptions(state) {
    return state.options.filter(function (entry) { return !entry.node.hidden; });
  }

  function setActive(state, index) {
    const visible = visibleOptions(state);
    if (!visible.length) {
      state.activeIndex = -1;
      state.trigger.removeAttribute('aria-activedescendant');
      return;
    }
    const bounded = ((index % visible.length) + visible.length) % visible.length;
    state.options.forEach(function (entry) { entry.node.dataset.active = 'false'; });
    visible[bounded].node.dataset.active = 'true';
    visible[bounded].node.scrollIntoView({ block: 'nearest' });
    state.activeIndex = bounded;
    state.trigger.setAttribute('aria-activedescendant', visible[bounded].node.id);
  }

  function render(state) {
    const query = state.query.trim().toLocaleLowerCase();
    let matches = 0;
    state.options.forEach(function (entry) {
      const matchesQuery = !query || searchableText(entry.option).includes(query);
      entry.node.hidden = !matchesQuery;
      entry.node.dataset.active = 'false';
      entry.node.setAttribute(
        'aria-selected',
        entry.option.selected ? 'true' : 'false'
      );
      if (matchesQuery) matches += 1;
    });
    state.empty.hidden = matches !== 0;
    state.triggerLabel.textContent = state.query || selectedLabel(state);
    state.trigger.setAttribute(
      'aria-label',
      state.query ? state.name + ' search: ' + state.query : state.name + ': ' + selectedLabel(state)
    );
    state.activeIndex = -1;
    state.trigger.removeAttribute('aria-activedescendant');
    if (state.open) announce(state, matches ? matches + ' options' : 'No matching options');
  }

  function rebuild(state) {
    state.options = [];
    state.menu.replaceChildren();
    Array.from(state.select.options).forEach(function (option) {
      const node = document.createElement('li');
      const label = document.createElement('span');
      node.id = 'k-select-option-' + (++optionSequence);
      node.className = 'k-select-option';
      node.setAttribute('role', 'option');
      node.setAttribute('aria-disabled', option.disabled ? 'true' : 'false');
      label.textContent = optionLabel(option);
      node.append(label);
      const rawCount = String(option.dataset.count || '').trim();
      if (rawCount) {
        const count = document.createElement('span');
        count.className = 'k-select-option-count';
        count.textContent = rawCount;
        node.append(count);
      }
      node.addEventListener('pointerdown', function (event) { event.preventDefault(); });
      node.addEventListener('click', function () {
        if (option.disabled) return;
        commit(state, option);
      });
      state.menu.append(node);
      state.options.push({ option: option, node: node });
    });
    state.menu.append(state.empty);
    render(state);
  }

  function close(state, options) {
    if (!state || !state.open) return;
    const restoreFocus = Boolean(options && options.restoreFocus);
    state.open = false;
    state.query = '';
    state.menu.hidden = true;
    state.trigger.setAttribute('aria-expanded', 'false');
    state.trigger.removeAttribute('aria-activedescendant');
    render(state);
    if (openState === state) openState = null;
    if (restoreFocus) state.trigger.focus();
  }

  function open(state, query) {
    if (state.select.disabled) return;
    if (openState && openState !== state) close(openState);
    state.open = true;
    state.query = query || '';
    state.menu.hidden = false;
    state.trigger.setAttribute('aria-expanded', 'true');
    openState = state;
    render(state);
  }

  function commit(state, option) {
    if (!option || option.disabled) return;
    state.select.value = option.value;
    state.select.dispatchEvent(new Event('input', { bubbles: true }));
    state.select.dispatchEvent(new Event('change', { bubbles: true }));
    close(state, { restoreFocus: true });
  }

  function handleKey(state, event) {
    const printable = event.key.length === 1 && /^[a-z0-9.\- ]$/i.test(event.key);
    if (event.key === 'Escape' && state.open) {
      event.preventDefault();
      close(state, { restoreFocus: true });
      return;
    }
    if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && state.open) {
      event.preventDefault();
      setActive(state, state.activeIndex + (event.key === 'ArrowDown' ? 1 : -1));
      return;
    }
    if ((event.key === 'Enter' || (event.key === ' ' && !state.query)) && state.open) {
      const options = visibleOptions(state);
      const active = state.activeIndex >= 0 ? options[state.activeIndex] : options[0];
      if (active) {
        event.preventDefault();
        commit(state, active.option);
      }
      return;
    }
    if (event.key === 'Backspace' && state.open) {
      event.preventDefault();
      state.query = state.query.slice(0, -1);
      render(state);
      return;
    }
    if (printable) {
      event.preventDefault();
      if (!state.open) open(state, event.key);
      else {
        state.query += event.key;
        render(state);
      }
    }
  }

  function controlName(select) {
    const label = select.labels && select.labels[0]
      ? String(select.labels[0].textContent || '').trim() : '';
    return String(select.getAttribute('aria-label') || select.title || label || select.name || 'Choose');
  }

  function enhance(select) {
    if (!(select instanceof HTMLSelectElement) || select.multiple || states.has(select)) return;
    const shell = document.createElement('span');
    const trigger = document.createElement('button');
    const triggerLabel = document.createElement('span');
    const menu = document.createElement('ul');
    const empty = document.createElement('li');
    const live = document.createElement('span');
    const name = controlName(select);
    const copiedClasses = Array.from(select.classList).join(' ');

    shell.className = ('k-select-shell ' + copiedClasses).trim();
    shell.dataset.kSelectShell = 'true';
    trigger.type = 'button';
    trigger.className = 'k-select-trigger';
    trigger.setAttribute('role', 'combobox');
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    trigger.disabled = select.disabled;
    triggerLabel.className = 'k-select-trigger-label';
    trigger.append(triggerLabel);
    menu.className = 'k-select-menu';
    menu.setAttribute('role', 'listbox');
    menu.hidden = true;
    empty.className = 'k-select-empty';
    empty.textContent = 'No matching options';
    empty.hidden = true;
    live.className = 'k-select-live';
    live.setAttribute('role', 'status');
    live.setAttribute('aria-live', 'polite');
    menu.id = 'k-select-list-' + (++optionSequence);
    trigger.setAttribute('aria-controls', menu.id);

    select.parentNode.insertBefore(shell, select);
    shell.append(select, trigger, menu, live);
    select.classList.add('k-select-native');
    select.tabIndex = -1;
    select.setAttribute('aria-hidden', 'true');

    const state = {
      select: select, shell: shell, trigger: trigger, triggerLabel: triggerLabel,
      menu: menu, empty: empty, live: live, name: name, options: [], query: '',
      activeIndex: -1, open: false, optionObserver: null
    };
    states.set(select, state);
    trigger.addEventListener('click', function () {
      if (state.open) close(state, { restoreFocus: true });
      else open(state);
    });
    trigger.addEventListener('keydown', function (event) { handleKey(state, event); });
    Array.from(select.labels || []).forEach(function (label) {
      label.addEventListener('click', function (event) {
        if (state.shell.contains(event.target)) return;
        event.preventDefault();
        state.trigger.focus();
        open(state);
      });
    });
    select.addEventListener('input', function () { render(state); });
    select.addEventListener('change', function () { render(state); });
    state.optionObserver = new MutationObserver(function () { rebuild(state); });
    state.optionObserver.observe(select, {
      childList: true, subtree: true, attributes: true,
      attributeFilter: ['disabled', 'label', 'selected', 'data-count', 'data-search-aliases']
    });
    rebuild(state);
  }

  function enhanceAll(root) {
    if (root instanceof HTMLSelectElement) enhance(root);
    if (!(root instanceof Element || root instanceof Document)) return;
    root.querySelectorAll('select:not([multiple])').forEach(enhance);
  }

  function sync(select) {
    const state = states.get(select);
    if (!state) {
      enhance(select);
      return;
    }
    state.trigger.disabled = select.disabled;
    rebuild(state);
  }

  document.addEventListener('click', function (event) {
    if (openState && !openState.shell.contains(event.target)) close(openState);
  });

  document.addEventListener('keydown', function (event) {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (openState) {
      if (!isEditable(event.target)) handleKey(openState, event);
      return;
    }
    const printable = event.key.length === 1 && /^[a-z0-9.\-]$/i.test(event.key);
    if (!printable || isEditable(event.target)) return;
    const selected = document.activeElement instanceof HTMLElement
      ? document.activeElement.closest('.k-select-shell') : null;
    const select = selected ? selected.querySelector('select:not([multiple])')
      : document.querySelector('select[data-k-select-default="true"]');
    const state = select ? states.get(select) : null;
    if (!state) return;
    event.preventDefault();
    open(state, event.key);
    state.trigger.focus();
  });

  const documentObserver = new MutationObserver(function (records) {
    records.forEach(function (record) {
      record.addedNodes.forEach(function (node) { enhanceAll(node); });
    });
  });

  function start() {
    enhanceAll(document);
    documentObserver.observe(document.documentElement, { childList: true, subtree: true });
  }

  window.KSelect = { version: '1', enhanceAll: enhanceAll, sync: sync };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
}());
"""


_READ_REQUEST_JS = r"""
/* Bounded UI reads */
(function () {
  'use strict';
  if (window.uiFetch) return;
  window.uiFetch = async function (input, options) {
    const settings = Object.assign({}, options || {});
    const timeoutMs = settings.timeoutMs == null ? 15000 : settings.timeoutMs;
    const allowStatuses = settings.allowStatuses || [];
    delete settings.timeoutMs;
    delete settings.allowStatuses;
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, window.location.href);
    const method = String(settings.method || (input && input.method) || 'GET').toUpperCase();
    const accepts = new Headers(settings.headers || (input && input.headers) || {}).get('Accept') || '';
    // Writes and event streams keep their existing idempotency and lifecycle owners.
    if (method !== 'GET' || url.origin !== window.location.origin || accepts.includes('text/event-stream')) {
      return fetch(input, settings);
    }
    const controller = new AbortController();
    const parent = settings.signal || (input && input.signal);
    const cancel = function () { controller.abort(parent.reason); };
    if (parent && parent.aborted) throw parent.reason || new DOMException('Read cancelled', 'AbortError');
    if (parent) parent.addEventListener('abort', cancel, { once: true });
    const started = performance.now();
    let outcome = 'failed';
    let status = 0;
    const timer = window.setTimeout(function () {
      controller.abort(new DOMException('Read timed out', 'TimeoutError'));
    }, timeoutMs);
    try {
      let response = await fetch(input, Object.assign(settings, { signal: controller.signal }));
      // The panel cache answers "busy" while another request builds this view.
      // That is a loading state, so wait for the build inside this read's deadline.
      for (let busyReads = 0; response.status === 503 && response.headers.get('X-Panel-Cache') === 'busy' && busyReads < 4; busyReads += 1) {
        const waitMs = Math.min(Number(response.headers.get('Retry-After')) || 1, 5) * 1000;
        if (response.body) await response.body.cancel();
        await new Promise(function (resolve, reject) {
          const wait = window.setTimeout(resolve, waitMs);
          controller.signal.addEventListener('abort', function () {
            window.clearTimeout(wait);
            reject(controller.signal.reason);
          }, { once: true });
        });
        response = await fetch(input, settings);
      }
      status = response.status;
      if (!response.ok && status !== 304 && !allowStatuses.includes(status)) {
        const error = new Error('View unavailable (HTTP ' + status + ')');
        error.status = status;
        error.retryAfter = response.headers.get('Retry-After');
        throw error;
      }
      if ((response.headers.get('Content-Type') || '').includes('text/event-stream')) {
        if (response.body) await response.body.cancel();
        throw new Error('Streaming reads require Accept: text/event-stream');
      }
      // Keep the deadline until the body completes, including stalled streaming bodies.
      const body = await response.arrayBuffer();
      const headers = new Headers(response.headers);
      headers.delete('Content-Encoding');
      headers.delete('Content-Length');
      outcome = 'complete';
      const buffered = new Response([204, 205, 304].includes(status) ? null : body, {
        status: status, statusText: response.statusText, headers: headers
      });
      Object.defineProperties(buffered, {
        url: { value: response.url }, redirected: { value: response.redirected }, type: { value: response.type }
      });
      return buffered;
    } catch (error) {
      if (controller.signal.aborted) {
        outcome = controller.signal.reason && controller.signal.reason.name === 'TimeoutError' ? 'timeout' : 'cancelled';
        throw controller.signal.reason;
      }
      throw error;
    } finally {
      window.clearTimeout(timer);
      if (parent) parent.removeEventListener('abort', cancel);
      // Local diagnostics contain neither URLs nor source/financial payloads.
      document.dispatchEvent(new CustomEvent('ui-read-measure', { detail: {
        duration_ms: Math.round(performance.now() - started), status: status, outcome: outcome
      } }));
    }
  };
}());
"""


def controls_js() -> str:
    """Return the one Searchable Single-Select runtime for a page document.

    The runtime progressively enhances every single native ``select`` and any
    dynamically mounted descendants. The native element remains the hidden
    typed/form-value carrier, so existing ``change`` handlers and submissions
    keep their exact behavior.
    """

    return _CONTROLS_JS + _READ_REQUEST_JS


# ---------------------------------------------------------------------------
# The page shell: rail, topbar, report spine, side panel, quiet drawers.
# ---------------------------------------------------------------------------

_SHELL_CSS = """
*, *::before, *::after { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body { margin: 0; line-height: 1.5; font-variant-numeric: tabular-nums; }
a { color: var(--link); text-decoration: none; }
a:hover { text-decoration: underline; }
a.k-btn, a.k-btn:hover, a.k-chip, a.k-chip:hover { text-decoration: none; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.sub { color: var(--muted); font-size: 12px; line-height: 1.45; }
.k-state { color: var(--fg-soft); }
section > .k-section-title { margin-bottom: var(--sp-2); }
p.k-empty { margin: 0; padding: var(--sp-2) 0; }
p.k-label { font-weight: 400; letter-spacing: 0; text-transform: none; }
.prose td.num { white-space: normal; }
.skip { position: absolute; left: -999px; }
.skip:focus { left: var(--sp-2); top: var(--sp-2); z-index: var(--z-modal); padding: var(--sp-2);
  background: var(--surface); }

/* ---- rail and topbar ---- */
.rail { position: fixed; inset: 0 auto 0 0; width: var(--sidebar-width); z-index: 40;
  display: flex; flex-direction: column; background: var(--sidebar-bg); color: var(--sidebar-fg);
  border-right: 1px solid var(--sidebar-on); }
.rail-top { display: flex; align-items: center; justify-content: space-between;
  height: var(--header-height); padding: 0 var(--sp-2) 0 var(--sp-4); }
.rail .brand { font-size: 14px; font-weight: 650; color: var(--sidebar-ink); }
.rail-tog { display: grid; place-items: center; width: 32px; height: 32px; padding: 0; border: 0;
  border-radius: var(--radius-sm); background: none; color: var(--sidebar-fg); cursor: pointer; }
.rail-tog:hover { background: var(--sidebar-on); color: var(--sidebar-ink); }
.rail-tog svg { width: 18px; height: 18px; }
.rail nav { display: grid; gap: 2px; margin-top: var(--sp-2); }
.rail nav a { display: flex; align-items: center; gap: 11px; min-height: 36px;
  margin-inline: 6px; padding: 0 var(--sp-3); border-radius: var(--radius); font-weight: 500;
  color: var(--sidebar-fg); text-decoration: none; }
.rail nav a:hover, .rail nav a[aria-current] { background: var(--sidebar-on); color: var(--sidebar-ink); }
.rail nav svg { width: 18px; height: 18px; flex: none; }
@media (min-width: 761px) {
  :root.rail-min { --sidebar-width: var(--sidebar-collapsed-width); }
  .rail-min .rail .brand, .rail-min .rail nav span { display: none; }
  .rail-min .rail-top { justify-content: center; padding: 0; }
  .rail-min .rail nav a { justify-content: center; gap: 0; padding: 0; }
}
.main { margin-left: var(--sidebar-width); min-width: 0; }
.topbar { position: sticky; top: 0; z-index: 30; display: flex; align-items: center;
  gap: var(--sp-3); height: var(--header-height); padding: 0 var(--sp-5);
  background: var(--surface); border-bottom: 1px solid var(--border); }
.topbar .jump { min-width: 190px; }
.topbar .jump .k-select-trigger { min-block-size: 30px; padding-block: 4px;
  background-color: var(--paper); font-weight: 600; }
.topbar .page-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: 14px; font-weight: 650; }
.topbar .triage { margin-left: auto; white-space: nowrap; }
.topbar .triage a { color: var(--fg-soft); font-weight: 550; }
.ctx { display: flex; align-items: center; gap: 2px; min-width: 0; white-space: nowrap; }
.ctx > * { padding: 3px 10px; border-radius: var(--radius-sm); color: var(--fg-soft); font-weight: 500; }
.ctx a:hover { background: var(--paper); text-decoration: none; }
.ctx a[aria-current] { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
.ctx > span { color: var(--muted); font-weight: 400; }

/* ---- section bar: the page's sections, pinned under the topbar ---- */
.secbar { position: sticky; top: var(--header-height); z-index: 25; display: flex; gap: 4px;
  height: var(--secbar-height); padding: 0 14px; overflow-x: auto; scrollbar-width: none;
  background: var(--surface); border-bottom: 1px solid var(--border); }
.secbar::-webkit-scrollbar { display: none; }
.secbar a { display: flex; flex: none; align-items: center; padding: 0 10px; color: var(--fg-soft);
  font-weight: 500; white-space: nowrap; }
.secbar a:hover { color: var(--fg); text-decoration: none; }
.secbar a[aria-current] { color: var(--accent); font-weight: 600;
  box-shadow: inset 0 -2px 0 var(--accent); }
.secbar ~ .view :is(section, tr, p, details)[id] {
  scroll-margin-top: calc(var(--header-height) + var(--secbar-height) + 12px); }
body.panel-open .secbar { margin-right: var(--panel-width); }
.view > main { padding: 18px var(--sp-5) 36px; }
.k-doc-mast .k-section-title { font-size: 19px; line-height: 1.35; letter-spacing: -0.015em; }
.lede { margin: 3px 0 0; color: var(--muted); }
.k-doc > section:first-of-type { margin-top: 0; }
.sr { position: absolute; width: 1px; height: 1px; margin: 0; overflow: hidden; clip-path: inset(50%);
  white-space: nowrap; }
.note { margin: var(--sp-2) 0 0; color: var(--muted); font-size: 12px; }

/* ---- quiet drawer: a secondary layer, tinted into the canvas, its role stated ---- */
.qdrawer { margin-top: var(--sp-3); background: var(--drawer-bg); border-radius: var(--radius); }
.qdrawer > summary { display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-2) 14px;
  color: var(--fg-soft); font-size: 12.5px; }
.qdrawer summary::before { content: none; }
.qdrawer summary::after { content: ""; width: 12px; height: 12px; margin-left: auto; flex: none;
  background: var(--k-chevron) center / 12px no-repeat; transition: transform var(--transition); }
.qdrawer[open] > summary::after, .qdrawer-pin > details[open] > summary::after {
  transform: rotate(180deg); }
.qdrawer summary:hover { color: var(--fg); }
.qdrawer-body { padding: 10px 14px var(--sp-3); border-top: 1px solid var(--border);
  font-size: 12.5px; color: var(--fg-soft); }
.qdrawer-body > :first-child { margin-top: 0; }
.qdrawer-body > :last-child { margin-bottom: 0; }
.qdrawer .k-table-shell { background: transparent; border: 0; }
.role-tag { flex: none; padding: 1px 6px; border-radius: 3px; background: var(--tint);
  color: var(--fg-soft); font-size: 10.5px; font-weight: 650; line-height: 1.5; letter-spacing: 0.04em;
  text-transform: uppercase; white-space: nowrap; }
.qdrawer-pin > .role-tag { float: left; margin: 9px var(--sp-2) 0 14px; }
.qdrawer-pin > details > summary { display: flex; align-items: center; overflow: hidden;
  padding: var(--sp-2) 14px var(--sp-2) 0; font-size: 12.5px; color: var(--fg-soft);
  text-transform: none; letter-spacing: 0; font-weight: 400; }
.qdrawer-pin > details > :not(summary) { clear: both; }

/* ---- source tags, stat strip, boxed lists ---- */
.src { display: inline-grid; place-items: center; width: 15px; height: 15px; flex: none;
  border-radius: 3px; font-size: 9.5px; font-weight: 700; line-height: 1; }
.src-R { background: var(--info-soft); color: var(--info); }
.src-D { background: var(--accent-soft); color: var(--accent); }
.src-T { background: var(--third-soft); color: var(--third); }
.src-M { background: var(--fg); color: var(--surface); }
.src-K { background: var(--kpi-soft); color: var(--kpi); }
.legend { display: flex; flex-wrap: wrap; gap: var(--sp-1) var(--sp-3); color: var(--muted);
  font-size: 12px; }
.legend > span, .metric { display: inline-flex; align-items: center; gap: 5px; }
.metrics { display: flex; flex-wrap: wrap; gap: 5px; }
.metrics .metric { padding: 2px 6px; background: var(--paper); border: 1px solid var(--hairline);
  border-radius: var(--radius-sm); color: var(--fg-soft); font-size: 11.5px; }
.strip { display: grid; grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr);
  margin: 0 0 var(--sp-4); background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius); overflow: hidden; }
.strip > div { min-width: 0; padding: 10px 14px; box-shadow: 1px 0 0 var(--hairline); }
.strip dt { color: var(--muted); font-size: 11.5px; font-weight: 500; }
.strip dd { margin: 0; font-size: 18px; font-weight: 650; line-height: 1.3; }
.strip dd.sub { font-size: 12px; font-weight: 400; line-height: 1.4; }
.strip dd .k-pill { vertical-align: 2px; }
.strip > [data-filter-trigger] { cursor: pointer; transition: background var(--transition); }
.strip > [data-filter-trigger]:hover { background: var(--paper); }
.strip > [data-filter-trigger][aria-pressed="true"] { background: var(--accent-soft); }
.strip > [data-filter-trigger]:focus-visible { outline-offset: -2px; }
.head-row { display: flex; align-items: flex-end; justify-content: space-between; flex-wrap: wrap;
  gap: var(--sp-2) var(--sp-4); margin-bottom: 14px; }
.head-row .k-doc-mast { margin: 0; }
.sec-head { display: flex; align-items: baseline; flex-wrap: wrap; gap: var(--sp-1) 10px;
  margin: var(--sp-5) 0 var(--sp-2); }
.sec-head h2 { margin: 0; font-size: 14.5px; font-weight: 650; }
section > .sec-head:first-child, .two > section { margin-top: 0; }
.sec-head > form, .sec-head > .search { margin-left: auto; }
.sec-head > .end { margin-left: auto; font-size: 12.5px; }

/* ---- filters and tabs over a table ---- */
.filter-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: var(--sp-2); }
.filter-bar > [data-filter-group] { display: flex; flex-wrap: wrap; gap: 6px; }
input[type="search"].search { width: 210px; min-width: 0; height: 30px; margin-left: auto;
  padding: 0 10px; }
.k-btn[aria-pressed="true"] { background: var(--accent-soft); color: var(--accent);
  border-color: var(--accent); }
.tabs { display: flex; gap: 20px; }
.tabs [role="tab"] { padding: 3px 0; border: 0; background: none; color: var(--muted); font: inherit;
  font-size: 14.5px; font-weight: 600; cursor: pointer; }
.tabs [role="tab"]:hover { color: var(--fg); }
.tabs [role="tab"][aria-selected="true"] { color: var(--fg); box-shadow: 0 2px 0 var(--accent); }
.add-row, form.inline.add-row { margin-top: var(--sp-2); }
.note + .box, .box.notice + .box, .box + .rk-h { margin-top: var(--sp-2); }

/* ---- two sections side by side; the hub's reports beside its brief and model ---- */
.two, .hub-top { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-4);
  align-items: start; }
.two { margin-top: var(--sp-5); }
.two > * { min-width: 0; }
.hub-top { grid-template-columns: minmax(0, 1fr) 250px; align-items: stretch; }
.hub-side { display: grid; gap: var(--sp-2); }
body.panel-open :is(.two, .hub-top) { grid-template-columns: minmax(0, 1fr); }
.hub-card { display: flex; flex-direction: column; justify-content: center; align-items: flex-start;
  gap: 6px; padding: 10px 14px; }
.q4 { width: 100%; border-collapse: collapse; }
.q4 th, .q4 td { padding: 9px var(--sp-3); border-bottom: 1px solid var(--hairline); text-align: left;
  vertical-align: top; }
.q4 thead th { background: var(--paper); border-bottom-color: var(--border); font-size: 12px;
  font-weight: 600; white-space: nowrap; }
.q4 th .sub { font-weight: 400; }
.q4 tbody th { font-weight: 600; white-space: nowrap; }
.q4 tr:last-child > * { border-bottom: 0; }
.notice { padding: 10px 14px; }
.notice + .notice { border-top: 1px solid var(--hairline); }
.notice > p { margin: 0; }
.notice > p + p { margin-top: 4px; }
.notice > .qdrawer { margin-top: var(--sp-2); }
@media (min-width: 1021px) {
  .notice:has(> .qdrawer) { display: grid; grid-template-columns: minmax(0, 1fr) 300px;
    align-items: start; column-gap: var(--sp-4); }
  .notice > .qdrawer { grid-column: 2; grid-row: 1 / span 2; margin-top: 0; }
}
.pad { padding: 10px 14px; }
.pad > :first-child { margin-top: 0; }
.pad > :last-child { margin-bottom: 0; }
[data-href]:not(tr), [data-panel]:not(tr) { cursor: pointer; }
:is(td, div)[data-href]:hover, div[data-panel]:hover { background: var(--paper); }
.box { min-width: 0; background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius); overflow-x: auto; }
.find { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2); padding: var(--sp-3) 14px;
  margin-bottom: 14px; background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius); }
.find form { display: flex; flex: 1 1 320px; gap: var(--sp-2); }
.find input[type="search"] { flex: 1; min-width: 0; height: 34px; background: var(--paper); }
.k-btn[aria-current] { background: var(--accent-soft); color: var(--accent);
  border-color: var(--accent); }
.hits { display: grid; grid-template-columns: minmax(0, 5fr) minmax(0, 7fr); gap: 14px;
  align-items: start; }
.hits > section, .hits .sec-head { margin-top: 0; }
.hit { padding: 11px 14px; border-bottom: 1px solid var(--hairline); }
.hit:last-child { border-bottom: 0; }
.hit-head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2);
  margin-bottom: 4px; }
.hit p { margin: 0; color: var(--fg-soft); line-height: 1.5; overflow-wrap: anywhere; }
mark { padding: 0 2px; border-radius: 2px; background: var(--find); color: var(--fg); }

/* ---- data table: headers and figures share one alignment ---- */
.tbl { width: 100%; border-collapse: collapse; }
.tbl th { padding: var(--sp-2) var(--sp-3); background: var(--paper); color: var(--muted);
  border-bottom: 1px solid var(--border); font-size: 11.5px; font-weight: 600; text-align: left;
  white-space: nowrap; }
.tbl td { padding: 9px var(--sp-3); border-bottom: 1px solid var(--hairline); vertical-align: middle;
  line-height: 1.4; }
.tbl tr:last-child td { border-bottom: 0; }
.tbl tbody th { background: none; color: var(--fg); border-bottom-color: var(--hairline); }
.tbl th.num, .tbl td.num { text-align: right; white-space: nowrap; }
.tbl.text td { vertical-align: top; }
.tbl td.cited { outline: 2px solid var(--accent); outline-offset: -2px; }
.tbl tr:target { background: var(--accent-soft); }
.tbl.dense { font-size: 12.5px; }
.tbl.dense th, .tbl.dense td { padding-inline: 6px; }
.tbl.dense .k-btn-sm { padding-inline: 6px; }
.tbl small.k-label { font-weight: 400; letter-spacing: 0; text-transform: none; }
.tbl.dense :is(th, td):first-child { padding-left: var(--sp-3); }
.tbl .co .sub { max-width: 118px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tbl .clip { max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tbl .nw { white-space: nowrap; }
.tbl tr.grp td { background: var(--paper); font-weight: 600; }
.prose .tbl td.num { white-space: normal; }
.tbl th.act, .tbl td.act { text-align: right; white-space: nowrap; }
.tbl .name { font-weight: 640; color: var(--fg); }
tr[data-href], tr[data-panel] { cursor: pointer; }
tr[data-href]:hover, tr[data-panel]:hover { background: var(--paper); }
tr[data-panel].on { background: var(--accent-soft); }
button.th, button.row { padding: 0; border: 0; background: none; color: inherit; font: inherit;
  text-align: inherit; cursor: pointer; }
button.row { font-weight: 640; color: var(--fg); }
button.row.say { font-weight: 550; line-height: 1.45; }
button.th::after { content: "↕"; margin-left: 4px; font-size: 10px; }
button.th:hover, th[aria-sort="ascending"] button.th, th[aria-sort="descending"] button.th {
  color: var(--fg); }
th[aria-sort="ascending"] button.th::after { content: "↑"; }
th[aria-sort="descending"] button.th::after { content: "↓"; }

/* ---- side panel: one docked panel, closed by default ---- */
.side-panel { position: fixed; top: var(--header-height); right: 0; bottom: 0; z-index: 35;
  width: var(--panel-width); padding: 18px 20px; overflow-y: auto; background: var(--surface);
  border-left: 1px solid var(--border); box-shadow: var(--shadow-side); }
.side-panel:focus { outline: none; }
body.panel-open .view { margin-right: var(--panel-width); }
.panel-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
  padding-bottom: var(--sp-3); border-bottom: 1px solid var(--hairline); }
.panel-head h2 { margin: 0; font-size: 15.5px; font-weight: 650; line-height: 1.35;
  overflow-wrap: anywhere; }
.panel-close { flex: none; width: 28px; height: 28px; padding: 0; border: 0; border-radius: 5px;
  background: none; color: var(--muted); font-size: 18px; line-height: 1; cursor: pointer; }
.panel-close:hover { background: var(--paper); color: var(--fg); }
.panel-nav { display: flex; align-items: center; gap: var(--sp-2); margin: var(--sp-3) 0; }
.side-panel h3, .side-panel section > h2 { margin: 14px 0 6px; color: var(--muted); font-size: 11px;
  font-weight: 650; letter-spacing: 0.05em; text-transform: uppercase; }
.side-panel section { margin-top: 0; }
.side-panel p { margin: 6px 0; }
.side-panel pre.passage { max-height: 24rem; font-size: 12.5px; }
.side-panel .box { border-color: var(--hairline); }
.side-panel textarea { width: 100%; }
.cmd { display: block; padding: 8px 10px; background: var(--paper); border: 1px solid var(--hairline);
  border-radius: var(--radius-sm); font-family: var(--mono); font-size: 12px; overflow-wrap: anywhere; }
.said { padding: 8px 12px; background: var(--paper); border-radius: var(--radius); white-space: pre-line;
  overflow-wrap: anywhere; }
.check-list { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; font-size: 12.5px; }
.check-list li { padding-left: 15px; position: relative; }
.check-list li::before { content: ""; position: absolute; left: 0; top: 7px; width: 6px; height: 6px;
  border-radius: var(--radius-full); background: var(--muted); }
.k-fn.on { padding: 0 3px; border-radius: 3px; background: var(--accent-soft); color: var(--accent); }

/* ---- report: the reading spine beside one column ---- */
.report-shell { display: grid; grid-template-columns: var(--spine-width) minmax(0, 1fr);
  min-height: calc(100vh - var(--header-height)); }
.report-shell.panel-open { grid-template-columns: var(--spine-rail-width) minmax(0, 1fr); }
.spine, .spine-rail { background: var(--paper); border-right: 1px solid var(--border); }
.spine { padding: 0 var(--sp-3); }
.spine-rail { padding: 0 6px; }
.report-shell.panel-open .spine, .report-shell:not(.panel-open) .spine-rail { display: none; }
.spine-stick { position: sticky; top: var(--header-height); display: flex; flex-direction: column;
  justify-content: space-between; gap: var(--sp-4); height: calc(100vh - var(--header-height));
  padding: 16px 0 18px; overflow-y: auto; scrollbar-width: none; }
.spine-label { padding: 0 var(--sp-2) var(--sp-2); color: var(--muted); font-size: 10.5px;
  font-weight: 650; letter-spacing: 0.06em; text-transform: uppercase; }
.spine a, .spine-rail a { text-decoration: none; }
.spine-item { display: flex; align-items: baseline; gap: var(--sp-2); padding: 5px var(--sp-2);
  border-radius: 5px; color: var(--fg-soft); font-size: 12.5px; font-weight: 500; }
.spine-item .n { flex: none; width: 18px; color: var(--muted); font-size: 11px; }
.spine-sub { display: grid; gap: 2px; margin: 2px 0 6px; padding-left: 28px; }
.spine-sub a { padding: 2px 6px; border-radius: var(--radius-sm); color: var(--muted); font-size: 11.5px; }
.spine-item:hover, .spine-sub a:hover, .rail-tick:hover { background: var(--drawer-bg); }
.spine-item.active, .rail-tick.active { background: var(--accent-soft); color: var(--accent);
  font-weight: 640; }
.spine-item.active .n { color: var(--accent); }
.spine-sub a.active { background: var(--tint); color: var(--fg); font-weight: 600; }
.spine-audit { padding-top: var(--sp-3); border-top: 1px solid var(--border); }
.spine-audit dl { margin: 0; }
.audit-row { display: flex; justify-content: space-between; gap: var(--sp-2); padding: 2.5px var(--sp-2);
  color: var(--muted); font-size: 11.5px; }
.audit-row dd { margin: 0; color: var(--fg-soft); font-weight: 600; text-align: right; }
.audit-row dd.flag, .audit-row dd.flag a { color: var(--warn); }
.spine-rail .spine-stick { align-items: center; }
.rail-tick, .rail-expand, .audit-pip { display: grid; place-items: center; width: 34px; height: 28px;
  margin-bottom: 4px; border-radius: 5px; color: var(--muted); font-size: 11.5px; font-weight: 600; }
.rail-expand { padding: 0; border: 0; background: none; cursor: pointer; }
.audit-pip { background: color-mix(in srgb, var(--warn) 12%, transparent); color: var(--warn); }
.report-main { width: 100%; max-width: max(var(--col), var(--page-width)); margin-inline: auto;
  padding: 20px 32px 36px; }
.report-shell.panel-open .report-main { padding: 18px 26px 32px; }
.kicker { margin-bottom: 4px; color: var(--accent); font-size: 11px; font-weight: 650;
  letter-spacing: 0.06em; text-transform: uppercase; }
.rep-h1 { margin: 0 0 6px; font-size: 24px; font-weight: 700; line-height: 1.25; letter-spacing: -0.02em; }
.rep-sec { margin-top: 20px; padding-top: 16px; border-top: 1px solid var(--border); }
.sub-sec { margin-top: 0; }
.prose .rep-sec h2 { margin: 0 0 6px; font-size: 17.5px; font-weight: 700; line-height: 1.3;
  color: var(--fg); letter-spacing: -0.012em; }
.prose .rep-sec h3 { margin: 18px 0 6px; font-size: 14.5px; font-weight: 650; }
.rep-sec h2, .rep-sec h3 { scroll-margin-top: calc(var(--header-height) + 14px); }
.end-mark { height: 1px; }

@media (max-width: 1240px) {
  .strip.six { grid-auto-flow: row; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .strip.six > div { box-shadow: 1px 0 0 var(--hairline), 0 1px 0 var(--hairline); }
}
@media (max-width: 1100px) {
  :root { --panel-width: 340px; --spine-width: 200px; }
  .hits { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 1020px) {
  .two, .hub-top { grid-template-columns: minmax(0, 1fr); }
  .hub-side { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
/* Phone: the rail is a strip, the spine a sticky strip, the panel a bottom sheet. */
@media (max-width: 760px) {
  .rail { position: static; width: auto; flex-direction: row; align-items: center; overflow-x: auto;
    scrollbar-width: none; border-right: 0; }
  .rail-top { height: 44px; padding-right: var(--sp-2); }
  .rail-tog { display: none; }
  .rail nav { display: flex; margin: 0; }
  .rail nav a { min-height: 44px; margin: 0; white-space: nowrap; }
  .rail nav svg { display: none; }
  .main { margin-left: 0; }
  .topbar { gap: var(--sp-2); padding: 0 14px; }
  .topbar .jump { min-width: 0; flex: 0 1 150px; }
  .topbar .jump .k-select-trigger { min-block-size: 36px; }
  .topbar .page-title { display: none; }
  /* a company's links take a second row, and all that sticks under the topbar moves with it */
  :root:has(.topbar .ctx) { --header-height: 88px; }
  .topbar:has(.ctx) { flex-wrap: wrap; align-content: center; row-gap: 4px; }
  .topbar .ctx { order: 5; flex: 1 0 100%; overflow-x: auto; scrollbar-width: none; }
  body.panel-open .secbar { margin-right: 0; }
  input[type="search"].search { width: 100%; height: 40px; margin-left: 0; }
  .view > main { padding: 14px 14px 28px; }
  body.panel-open .view { margin-right: 0; padding-bottom: 62vh; }
  .side-panel { top: auto; left: 0; width: 100%; height: 62vh; border-left: 0;
    border-top: 1px solid var(--border); border-radius: var(--sp-3) var(--sp-3) 0 0; }
  .strip, .strip.six { grid-auto-flow: row; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .strip > div { box-shadow: 1px 0 0 var(--hairline), 0 1px 0 var(--hairline); }
  .strip > div:last-child:nth-child(odd) { grid-column: 1 / -1; }
  .tbl { min-width: 640px; }
  .tbl.slim, .side-panel .tbl { min-width: 0; }
  .k-chip { white-space: normal; }
  .report-shell, .report-shell.panel-open { display: flex; flex-direction: column; }
  .report-shell .spine, .report-shell.panel-open .spine, .spine .spine-stick { display: contents; }
  .report-shell .spine-rail { display: none; }
  .spine-nav { order: 0; position: sticky; top: var(--header-height); z-index: 20; display: flex;
    gap: 4px; padding: 7px 14px; overflow-x: auto; scrollbar-width: none; background: var(--paper);
    border-bottom: 1px solid var(--border); }
  .spine-nav .spine-label, .spine-nav .spine-sub { display: none; }
  .spine-item { flex: none; align-items: center; min-height: 32px; white-space: nowrap; }
  .report-shell .report-main, .report-shell.panel-open .report-main { order: 1;
    padding: 16px 14px 24px; }
  .spine-audit { order: 2; margin: 0 14px 24px; }
  .rep-h1 { font-size: 21px; }
  .prose { overflow-wrap: anywhere; }
  .rep-sec h2, .rep-sec h3 { scroll-margin-top: calc(var(--header-height) + 60px); }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  .qdrawer summary::after { transition: none; }
}
"""


def shell_css() -> str:
    """The Option B v4 page shell; compose after ``controls_css``."""
    return _SHELL_CSS


THEME_KEY = "counterread-theme"
# Runs in the head, before the first paint: the saved choice, else the system's.
THEME_JS = (
    "(()=>{let t=null;try{t=localStorage.getItem('" + THEME_KEY + "')}catch{}"
    "if(t!=='light'&&t!=='dark')t=matchMedia('(prefers-color-scheme: dark)').matches"
    "?'dark':'light';document.documentElement.dataset.theme=t})()"
)
RAIL_KEY = "counterread-rail"
# Also in the head, so a collapsed rail never opens and shuts again while the page loads.
RAIL_JS = (
    "(()=>{try{if(localStorage.getItem('" + RAIL_KEY + "')==='min')"
    "document.documentElement.classList.add('rail-min')}catch{}})()"
)

_SHELL_JS = r"""
(() => {
  'use strict';
  const $ = (q, from = document) => from.querySelector(q);
  const $$ = (q, from = document) => [...from.querySelectorAll(q)];
  const root = document.documentElement, body = document.body;
  const el = (tag, cls, ...kids) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    node.append(...kids);
    return node;
  };

  /* Theme: the choice is kept on this device. */
  const theme = $('.theme');
  const nameTheme = () => {
    const next = root.dataset.theme === 'dark' ? 'Light' : 'Dark';
    theme.textContent = next;
    theme.setAttribute('aria-label', `Use the ${next.toLowerCase()} theme`);
  };
  if (theme) {
    nameTheme();
    theme.addEventListener('click', () => {
      root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
      try { localStorage.setItem('counterread-theme', root.dataset.theme); } catch {}
      nameTheme();
    });
  }

  /* Rail: icons alone, or icons with their names. The choice is kept on this device. */
  const rail = $('.rail-tog');
  if (rail) {
    const name = () => {
      const small = root.classList.contains('rail-min');
      rail.setAttribute('aria-expanded', String(!small));
      rail.setAttribute('aria-label', small ? 'Show the menu names' : 'Collapse the menu');
      rail.title = rail.getAttribute('aria-label');
    };
    name();
    rail.addEventListener('click', () => {
      const small = document.documentElement.classList.toggle('rail-min');
      try { localStorage.setItem('counterread-rail', small ? 'min' : 'full'); } catch {}
      name();
    });
  }

  /* Company jump */
  const jump = $('select.jump');
  if (jump) jump.addEventListener('change', () => {
    if (jump.value) location.href = '/c/' + encodeURIComponent(jump.value);
  });

  /* Copy buttons */
  async function copy(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch {}
    const area = el('textarea');
    area.value = text;
    body.append(area);
    area.select();
    let done = false;
    try { done = document.execCommand('copy'); } catch {}
    area.remove();
    return done;
  }
  async function copied(button) {
    const label = button.dataset.label || (button.dataset.label = button.textContent);
    button.textContent = await copy(button.dataset.copy) ? 'Copied' : 'Copy failed';
    setTimeout(() => { button.textContent = label; }, 1600);
  }

  /* The one side panel: a source, a rule verdict, an automation or an issue. */
  const panel = $('#side-panel'), shell = $('.report-shell');
  const onSource = location.pathname.startsWith('/s/');
  let shown = '', opener = null;
  function kept(id) {
    const held = id && document.getElementById(id);
    return held instanceof HTMLTemplateElement ? held : null;
  }
  const ruleOf = (href) => href.includes('#t-') ? kept('panel-rule-' + href.split('#t-')[1]) : null;
  const opens = (href) => (href.startsWith('/s/') && !onSource) || Boolean(ruleOf(href));
  const cites = shell
    ? [...new Set($$('.report-main a.k-fn').map((a) => a.getAttribute('href')))].filter(opens) : [];

  /* Opening the panel narrows the column: keep the line being read where it was. */
  function hold(node, change) {
    const before = node && node.isConnected ? node.getBoundingClientRect().top : null;
    change();
    if (before !== null) {
      scrollTo({ top: scrollY + node.getBoundingClientRect().top - before, behavior: 'instant' });
    }
  }
  /* A bottom sheet, or a new line break, can cover the line that was pressed. */
  function reveal(node) {
    const at = node.getBoundingClientRect();
    const floor = panel.offsetWidth >= innerWidth ? panel.getBoundingClientRect().top : innerHeight;
    if (at.width && (at.top < 110 || at.bottom > floor - 20)) {
      scrollTo({ top: scrollY + at.top - floor * 0.4, behavior: 'instant' });
    }
  }
  function close() {
    if (!panel || panel.hidden) return;
    const from = opener;
    hold(from, () => {
      panel.hidden = true;
      body.classList.remove('panel-open');
      if (shell) shell.classList.remove('panel-open');
    });
    $$('.on').forEach((n) => { n.classList.remove('on'); n.removeAttribute('aria-current'); });
    if (from && from.isConnected) from.focus({ preventScroll: true });
    shown = '';
    opener = null;
  }
  function draw(kicker, title, ...parts) {
    const shut = el('button', 'panel-close', '\u00d7');
    shut.type = 'button';
    shut.setAttribute('aria-label', 'Close');
    const head = el('div', 'panel-head', el('div', '', el('div', 'sub', kicker), el('h2', '', title)), shut);
    const at = cites.indexOf(shown);
    if (at >= 0) {
      const step = (label, to) => {
        const b = el('button', 'k-btn k-btn-quiet k-btn-sm', label);
        b.type = 'button';
        b.disabled = !cites[to];
        b.addEventListener('click', () => {
          const next = $$('.report-main a.k-fn').find((a) => a.getAttribute('href') === cites[to]);
          open(cites[to], next);
          next.scrollIntoView({ block: 'center' });
        });
        return b;
      };
      parts.unshift(el('div', 'panel-nav', step('← Previous', at - 1),
        el('span', 'sub', `${at + 1} of ${cites.length}`), step('Next →', at + 1)));
    }
    panel.replaceChildren(head, ...parts);
    panel.scrollTop = 0;
  }

  function open(key, from) {
    hold(from, () => {
      panel.hidden = false;
      body.classList.add('panel-open');
      if (shell) shell.classList.add('panel-open');
    });
    if (from && !panel.contains(from)) {
      opener = from;
      reveal(from);
    }
    shown = key;
    $$('.on').forEach((n) => { n.classList.remove('on'); n.removeAttribute('aria-current'); });
    $$('a.k-fn, [data-panel]').forEach((n) => {
      if ((n.dataset.panel || n.getAttribute('href')) !== key) return;
      n.classList.add('on');
      n.setAttribute('aria-current', 'true');
    });
    const held = kept(key) || ruleOf(key);
    if (held) draw(held.dataset.kicker || '', held.dataset.title || '', held.content.cloneNode(true));
    else source(key);
    panel.focus({ preventScroll: true });
  }
  async function source(href) {
    const full = el('a', 'k-btn k-btn-quiet k-btn-sm', 'Open the full source page');
    full.href = href;
    full.dataset.full = '1';
    draw('Source', 'Loading…', el('p', '', full));
    try {
      const answer = await window.uiFetch(href, { headers: { Accept: 'text/html' } });
      const doc = new DOMParser().parseFromString(await answer.text(), 'text/html');
      const found = $('.k-doc', doc);
      if (shown !== href) return;                     /* another source was opened meanwhile */
      const title = $('h1', found), kicker = $('.k-label-mark', found);
      const words = [kicker ? kicker.textContent : 'Source', title ? title.textContent : ''];
      $$('.k-doc-mast, script, style, [data-audit-only]', found).forEach((n) => n.remove());
      draw(words[0], words[1], ...found.childNodes, el('p', '', full));
    } catch {
      if (shown === href) draw('Source', 'This source could not be loaded here', el('p', '', full));
    }
  }

  document.addEventListener('click', (e) => {
    if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (!(e.target instanceof Element)) return;
    const button = e.target.closest('[data-copy]');
    if (button) { copied(button); return; }
    const cancel = e.target.closest('[data-arm-cancel]');
    if (cancel) { cancel.closest('.arm').hidden = true; return; }
    if (e.target.closest('.panel-close, .rail-expand')) { close(); return; }
    const link = e.target.closest('a[href]');
    if (link) {
      const href = link.getAttribute('href');
      if (!panel || link.dataset.full || !opens(href)) return;
      e.preventDefault();
      if (shown === href) close(); else open(href, link);
      return;
    }
    const row = e.target.closest('[data-panel], [data-href]');
    if (!row || (String(getSelection()) && !e.target.closest('button'))) return;
    const control = e.target.closest('button:not(.row), input, select, textarea, form, label, summary');
    if (control && control !== row) return;
    if (row.dataset.href) {
      /* its own link keeps its new tab, or its place in the side panel */
      const own = $$('a[href]', row).find((a) => a.getAttribute('href') === row.dataset.href);
      if (own) own.click(); else location.href = row.dataset.href;
    } else if (shown === row.dataset.panel) close();
    else open(row.dataset.panel, $('button.row', row) || row);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !e.defaultPrevented) close();
  });

  /* A form with a warning asks again: the first press shows it, the second press posts. */
  document.addEventListener('submit', (e) => {
    const warning = $('.arm[hidden]', e.target);
    if (!warning) return;
    e.preventDefault();
    warning.hidden = false;
  });

  /* Sortable tables: ascending, descending, then the order they came in. The column a table
     comes sorted by has no third state. Numbers sort as numbers, below zero too. */
  $$('table[data-sort]').forEach((table) => {
    const rows = [...table.tBodies[0].rows], heads = [...table.tHead.rows[0].cells];
    const home = heads.map((th) => th.getAttribute('aria-sort'));
    const key = (row, i) => {
      const v = row.cells[i].dataset.v ?? row.cells[i].textContent.trim();
      return v === '—' ? '' : v;
    };
    const compare = (a, c, sign) => {
      if (!a || !c) return !a - !c;                 /* an absent value stays last, both ways */
      const x = Number(a), y = Number(c);
      return sign * (Number.isFinite(x) && Number.isFinite(y)
        ? x - y : a.localeCompare(c, 'en', { numeric: true }));
    };
    heads.forEach((th, i) => {
      const b = $('button.th', th);
      if (!b) return;
      b.addEventListener('click', () => {
        const now = th.getAttribute('aria-sort');
        const next = { none: 'ascending', ascending: 'descending',
          descending: home[i] === 'none' ? 'none' : 'ascending' }[now];
        heads.forEach((h, n) => {
          if (home[n]) h.setAttribute('aria-sort', next === 'none' ? home[n] : 'none');
        });
        th.setAttribute('aria-sort', next);
        const sign = next === 'descending' ? -1 : 1;
        table.tBodies[0].append(...(next === 'none' ? rows
          : [...rows].sort((x, y) => compare(key(x, i), key(y, i), sign))));
      });
    });
  });

  /* Table filters: a pill picks a tag, a search box takes words. A row shows when it has both. */
  const picked = {}, typed = {};
  function sift(name) {
    const tag = picked[name] || 'all';
    const words = (typed[name] || '').toLowerCase().split(/\s+/).filter(Boolean);
    $$('table[data-filter-table]').filter((t) => t.dataset.filterTable === name).forEach((table) => {
      let left = 0;
      [...table.tBodies[0].rows].forEach((row) => {
        const text = (row.dataset.words || row.textContent).toLowerCase();
        const on = (tag === 'all' || (row.dataset.tags || '').split(' ').includes(tag))
          && words.every((w) => text.includes(w));
        row.hidden = !on;
        left += on;
      });
      const none = table.parentElement.nextElementSibling;
      if (none && none.matches('[data-filter-empty]')) none.hidden = left > 0;
    });
    $$('[data-filter-group]').filter((g) => g.dataset.filterGroup === name).forEach((group) => {
      $$('[data-filter]', group).forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.filter === tag)));
    });
    $$('[data-filter-trigger]').filter((t) => t.dataset.filterFor === name).forEach((tile) => {
      tile.setAttribute('aria-pressed', String(tile.dataset.filterTrigger === tag));
    });
  }
  $$('[data-filter-group]').forEach((group) => $$('[data-filter]', group).forEach((b) => {
    b.addEventListener('click', () => { picked[group.dataset.filterGroup] = b.dataset.filter; sift(group.dataset.filterGroup); });
  }));
  $$('[data-table-search]').forEach((box) => box.addEventListener('input', () => {
    typed[box.dataset.tableSearch] = box.value;
    sift(box.dataset.tableSearch);
  }));
  $$('[data-filter-trigger]').forEach((tile) => {
    const press = () => {
      const name = tile.dataset.filterFor, tag = tile.dataset.filterTrigger;
      picked[name] = picked[name] === tag ? 'all' : tag;
      sift(name);
    };
    tile.addEventListener('click', press);
    tile.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); press(); }
    });
  });

  /* Tabs: a click, the arrow keys or the page's hash picks one. */
  $$('[role="tablist"]').forEach((list) => {
    const tabs = $$('[role="tab"]', list);
    const show = (tab) => tabs.forEach((t) => {
      t.setAttribute('aria-selected', String(t === tab));
      t.tabIndex = t === tab ? 0 : -1;
      $$('[data-tab-panel]').forEach((p) => { if (p.dataset.tabPanel === t.dataset.tab) p.hidden = t !== tab; });
    });
    tabs.forEach((t, i) => {
      t.addEventListener('click', () => show(t));
      t.addEventListener('keydown', (e) => {
        const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
        if (!step) return;
        e.preventDefault();
        const next = tabs[(i + step + tabs.length) % tabs.length];
        show(next);
        next.focus();
      });
    });
    const named = () => { const t = tabs.find((x) => '#' + x.dataset.tab === location.hash); if (t) show(t); };
    named();
    addEventListener('hashchange', named);
  });

  /* A link to a folded or hidden place opens it first. A section's own drawer opens only when the
     section is marked data-unfold: the section bar must leave the other drawers closed. */
  const target = () => {
    let id = location.hash.slice(1);
    try { id = decodeURIComponent(id); } catch {}   /* a stray % is no escape */
    return id && document.getElementById(id);
  };
  const arrive = () => {
    const spot = target();
    if (!spot) return;
    const own = spot.matches('[data-unfold]') ? $(':scope > details', spot) : null;
    const folds = [spot.closest('details'), own].filter((d) => d && !d.open);
    folds.forEach((d) => { d.open = true; });
    if (folds.length || spot.matches('[data-tab-panel]')) spot.scrollIntoView({ behavior: 'instant' });
  };
  arrive();
  addEventListener('hashchange', arrive);

  /* Section bar: the last section whose top has passed under the bar is the current one. */
  const bar = $('.secbar'), marks = $$('.secbar a[href^="#"]');
  if (bar && marks.length) {
    let due = 0;
    const mark = () => {
      due = 0;
      const line = bar.getBoundingClientRect().bottom + 40;
      const ended = scrollY > 0 && innerHeight + scrollY >= root.scrollHeight - 2;
      const passed = marks.filter((a) => {
        const spot = document.getElementById(a.hash.slice(1));
        return spot && spot.getBoundingClientRect().top <= line;
      });
      const now = ended ? marks[marks.length - 1] : passed.pop() || marks[0];
      marks.forEach((a) => {
        if (a !== now) a.removeAttribute('aria-current');
        else if (!a.hasAttribute('aria-current')) {
          a.setAttribute('aria-current', 'location');
          if (bar.scrollWidth > bar.clientWidth) bar.scrollTo({ left: a.offsetLeft - 14 });
        }
      });
    };
    addEventListener('scroll', () => { due = due || requestAnimationFrame(mark); }, { passive: true });
    mark();
  }

  /* Reading spine: a section is active while it crosses a line 28% down the window. */
  const spots = $$('[data-spy]');
  if (shell && spots.length) {
    const links = $$('.spine-item, .spine-sub a, .rail-tick'), crossing = new Set();
    const last = spots.filter((s) => s.matches('.rep-sec')).pop() || spots[spots.length - 1];
    let held = 0, atEnd = false;
    const mark = (ids) => links.forEach((a) => {
      const on = ids.includes(a.getAttribute('href').slice(1));
      const strip = a.closest('.spine-nav');
      if (on && !a.classList.contains('active') && strip && innerWidth <= 760) {
        strip.scrollTo({ left: a.offsetLeft - 14 });
      }
      a.classList.toggle('active', on);
      if (on) a.setAttribute('aria-current', 'location'); else a.removeAttribute('aria-current');
    });
    const spy = () => {
      if (held) return;
      const ids = atEnd ? [last.dataset.spy]
        : spots.filter((s) => crossing.has(s)).map((s) => s.dataset.spy);
      mark(ids.length ? ids : [spots[0].dataset.spy]);
    };
    const line = new IntersectionObserver((seen) => {
      seen.forEach((x) => { if (x.isIntersecting) crossing.add(x.target); else crossing.delete(x.target); });
      spy();
    }, { rootMargin: '-28% 0px -71.9% 0px' });
    spots.forEach((s) => line.observe(s));
    new IntersectionObserver(([x]) => { atEnd = x.isIntersecting && scrollY > 0; spy(); })
      .observe($('.end-mark'));
    links.forEach((a) => a.addEventListener('click', () => {
      /* keep the chosen link active while the page moves to it */
      const spot = document.getElementById(a.getAttribute('href').slice(1)).closest('[data-spy]');
      const parent = spot.parentElement.closest('[data-spy]');
      mark([spot, parent].filter(Boolean).map((s) => s.dataset.spy));
      clearTimeout(held);
      held = setTimeout(() => { held = 0; }, 1200);
    }));
  }
})();
"""


def shell_js() -> str:
    """The shell's runtime: theme, rail, company jump, copy buttons, forms that ask again,
    sortable and filtered tables, tabs, the section bar, the one side panel and the reading
    spine. Every link it enhances also works without it."""
    return _SHELL_JS


Role = Literal[
    "Methodology", "Supporting data", "Diagnostics", "Technical details", "Coverage note"
]


def drawer(role: Role, label: str, body: str, *, open_: bool = False) -> str:
    """A quiet drawer for a secondary layer, with a pill that says why it is folded. ``label``
    and ``body`` are HTML. Errors, broken checks and owner actions are never put in one."""
    return (
        f"<details class='qdrawer'{' open' if open_ else ''}><summary>"
        f"<span class='role-tag'>{role}</span><span>{label}</span></summary>"
        f"<div class='qdrawer-body'>{body}</div></details>"
    )


def pinned_drawer(role: Role, details: str) -> str:
    """``drawer`` around a ``<details>`` whose own markup other modules' tests pin."""
    return f"<div class='qdrawer qdrawer-pin'><span class='role-tag'>{role}</span>{details}</div>"


SOURCE_TAGS = {
    "R": "Reported",
    "D": "Derived",
    "T": "Third-party",
    "M": "Guidance",
    "K": "Company KPI",
}


def source_tag(letter: str) -> str:
    """The one-letter mark that says where a figure comes from."""
    name = escape(SOURCE_TAGS[letter])
    return f"<span class='src src-{letter}' title='{name}'>{letter}</span>"
