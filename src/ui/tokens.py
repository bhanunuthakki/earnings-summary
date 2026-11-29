"""Design tokens — Editorial Ledger (Warm Institutional Paper + Warm Charcoal Ink).

Single source of color, typography, spacing, radii, and branding. Surfaces
compose their ``<style>`` from :func:`palette_css` and keep layout dimensions
local instead of registering one-off pixels here.

Semantic conventions:
- **Green / amber / red** (``--ok`` / ``--warn`` / ``--bad``): financial
  direction or data/thesis status only.
- **Cobalt** (``--accent``): interactive controls, active navigation, links,
  selection, and focus only.
- **Bronze** (``--mark`` / ``--mark-soft``): editorial document furniture
  (section labels, masthead accent rule, footnote markers, margin keylines).
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Palettes. Keys become CSS custom properties: "bg" -> --bg.
# ---------------------------------------------------------------------------

# Light ("paper") — default Editorial Ledger reading & decision surface.
PALETTE_LIGHT: dict[str, str] = {
    "bg": "#f6f4ee",
    "surface": "#ffffff",
    "paper": "#efece4",
    "sidebar-bg": "#f1efe8",
    "fg": "#141311",
    "fg-soft": "#3d3a33",
    "muted": "#635e54",
    "border": "#dfdcd2",
    "border-2": "#c9c4b6",
    "hairline": "#ece9e0",
    "accent": "#1d4ed8",
    "accent-soft": "#eaf0ff",
    "accent-contrast": "#ffffff",
    "ok": "#15803d",
    "warn": "#a16207",
    "bad": "#b91c1c",
    "mark": "#7c5129",
    "mark-soft": "#cbb396",
    "series-spy": "#de8f05",
    "series-qqq": "#5b8def",
    "series-policy": "#949494",
    "seg-1": "#141311",
    "seg-2": "#443f34",
    "seg-3": "#7d7869",
    "seg-4": "#b5b0a4",
    "seg-5": "#dcdcd7",
    "shadow-pop": "0 10px 28px rgba(20, 19, 17, 0.14)",
    "scrim": "rgba(20, 19, 17, 0.42)",
    "glass-bg": "rgba(255, 255, 255, 0.94)",
    "glass-border": "rgba(20, 19, 17, 0.08)",
}

PALETTE_WHITE_OVERRIDES: dict[str, str] = {
    "bg": "#ffffff",
    "paper": "#f6f4ee",
    "hairline": "#efeeea",
}

# Dark ("ink") — warm charcoal counterpart for evening review.
PALETTE_DARK: dict[str, str] = {
    "bg": "#121210",
    "surface": "#191815",
    "paper": "#22201c",
    "sidebar-bg": "#151412",
    "fg": "#f2efe8",
    "fg-soft": "#cbc6ba",
    "muted": "#8e897d",
    "border": "#2b2924",
    "border-2": "#3d3a33",
    "hairline": "#23211d",
    "accent": "#7ba4ff",
    "accent-soft": "#1c263b",
    "accent-contrast": "#121210",
    "ok": "#4ade80",
    "warn": "#fbbf24",
    "bad": "#f87171",
    "mark": "#c49a6c",
    "mark-soft": "#6c553c",
    "series-spy": "#de8f05",
    "series-qqq": "#5b8def",
    "series-policy": "#949494",
    "seg-1": "#f2efe8",
    "seg-2": "#b5b0a4",
    "seg-3": "#7d7869",
    "seg-4": "#443f34",
    "seg-5": "#262219",
    "shadow-pop": "0 14px 36px rgba(0, 0, 0, 0.55)",
    "scrim": "rgba(0, 0, 0, 0.62)",
    "glass-bg": "rgba(25, 24, 21, 0.94)",
    "glass-border": "rgba(255, 255, 255, 0.06)",
}

FONT_TOKENS: dict[str, str] = {
    "sans": "'Inter', -apple-system, BlinkMacSystemFont, system-ui, sans-serif",
    "serif": "'Source Serif 4', 'Iowan Old Style', Georgia, serif",
    "mono": "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace",
}

TYPE_SCALE: dict[str, str] = {
    "fs-display": "24px",
    "fs-title": "16px",
    "fs-body": "13.5px",
    "fs-caption": "11px",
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
    "sidebar-width": "240px",
    "sidebar-collapsed-width": "72px",
    "main-max-width": "1240px",
    "drawer-width": "540px",
    "header-height": "48px",
    "nav-item-height": "32px",
    "icon-size": "16px",
    "icon-button-size": "32px",
    "mobile-control-font-size": "16px",
    "touch-target-size": "44px",
    "reading-measure": "66ch",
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
    "shadow-drawer": "-12px 0 32px rgba(20, 19, 17, 0.18)",
}

_SCALE_TOKENS: dict[str, str] = {
    **TYPE_SCALE,
    **SPACING_SCALE,
    **CHROME_TOKENS,
}

# Categorical chart series (Okabe-Ito, colorblind-safe).
CHART_SERIES: tuple[str, ...] = (
    "#0173b2",  # blue
    "#de8f05",  # orange
    "#029e73",  # green
    "#cc78bc",  # purple
    "#ca9161",  # brown
    "#949494",  # gray
)


def _vars(palette: dict[str, str], indent: str = "  ") -> str:
    return "\n".join(f"{indent}--{name}: {value};" for name, value in palette.items())


def palette_css(default: str = "paper") -> str:
    """Emit the shared palette and scale tokens as CSS custom-property blocks.

    ``default="paper"`` emits Editorial Ledger light paper ``:root`` plus
    ``[data-theme="white"]`` and ``[data-theme="dark"]`` overrides.
    ``default="dark"`` emits a warm-charcoal dark-only ``:root``.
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


# ---------------------------------------------------------------------------
# Branding: favicon + title convention.
# ---------------------------------------------------------------------------

_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='6' fill='%23121210'/>"
    "<polyline points='12 7 7 7 7 25 12 25' stroke='%23f2efe8' stroke-width='2.4' "
    "fill='none' stroke-linecap='round' stroke-linejoin='round'/>"
    "<circle cx='16' cy='16' r='2.2' fill='%23c49a6c'/>"
    "<polyline points='20 7 25 7 25 25 20 25' stroke='%23f2efe8' stroke-width='2.4' "
    "fill='none' stroke-linecap='round' stroke-linejoin='round'/>"
    "</svg>"
)

FAVICON_LINK: str = (
    f'<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,{_FAVICON_SVG}">'
)


# Standalone pages and embedded documents follow the Work OS Paper/Ink choice.
# The shell's toggle writes ``localStorage['counterread:theme']``; this head
# script applies it before first paint and tracks later changes from the shell.
THEME_SYNC_SCRIPT: str = (
    "<script data-counterread-theme>(function(){var k='counterread:theme',"
    "r=document.documentElement;function a(v){if(v==='dark')"
    "r.setAttribute('data-theme','dark');else r.removeAttribute('data-theme');}"
    "try{a(localStorage.getItem(k));addEventListener('storage',function(e){"
    "if(e.key===k)a(e.newValue);});}catch(e){}})();</script>"
)


def page_title(*parts: str) -> str:
    """Browser-tab title: non-empty parts joined with ' · '."""
    return " · ".join(p.strip() for p in parts if p and p.strip())
