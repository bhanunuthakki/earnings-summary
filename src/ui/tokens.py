"""Design tokens — the single source of color, type, spacing, radii, and branding.

Surfaces compose their ``<style>`` from :func:`palette_css` and keep layout
dimensions local instead of registering one-off pixels here.

Canonical semantic palette convention: **green = good / red = bad / amber =
watch** everywhere; ``--accent`` is reserved for interactive elements (links,
active tabs, focus, selection); ``--mark`` is reserved for editorial document
furniture (section labels, masthead rules, footnote markers).
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Palettes. Keys become CSS custom properties: "bg" -> --bg.
# ---------------------------------------------------------------------------

PALETTE_LIGHT: dict[str, str] = {
    "bg": "#fafaf7",
    "surface": "#ffffff",
    "paper": "#f4f3ef",
    "fg": "#0d0d0c",
    "fg-soft": "#2d2a23",
    "muted": "#6f6b60",
    "border": "#e4e3dd",
    "border-2": "#d1cfc7",
    "hairline": "#ecebe5",
    "accent": "#1d4ed8",
    "accent-soft": "#eef2ff",
    "accent-contrast": "#ffffff",
    "ok": "#15803d",
    "warn": "#b97c00",
    "bad": "#b91c1c",
    "mark": "#8a5a28",
    "mark-soft": "#c8ad8a",
    "series-spy": "#de8f05",
    "series-qqq": "#5b8def",
    "series-policy": "#949494",
    "seg-1": "#0d0d0c",
    "seg-2": "#443f34",
    "seg-3": "#7d7869",
    "seg-4": "#b5b0a4",
    "seg-5": "#dcdcd7",
    "shadow-pop": "0 12px 32px rgba(15, 15, 20, 0.18)",
    "scrim": "rgba(0, 0, 0, 0.5)",
    "glass-bg": "rgba(255, 255, 255, 0.75)",
    "glass-border": "rgba(0, 0, 0, 0.06)",
}

PALETTE_WHITE_OVERRIDES: dict[str, str] = {
    "bg": "#ffffff",
    "paper": "#fafaf7",
    "hairline": "#efeeea",
}

PALETTE_DARK: dict[str, str] = {
    "bg": "#090a0c",
    "surface": "#121316",
    "paper": "#18191d",
    "fg": "#f4f3ef",
    "fg-soft": "#c5c2b8",
    "muted": "#7c7e87",
    "border": "#22242a",
    "border-2": "#31343e",
    "hairline": "#18191d",
    "accent": "#8aa8ff",
    "accent-soft": "#181f38",
    "accent-contrast": "#090a0c",
    "ok": "#4ade80",
    "warn": "#f5c66a",
    "bad": "#f08a8a",
    "mark": "#b08d5f",
    "mark-soft": "#705737",
    "series-spy": "#de8f05",
    "series-qqq": "#5b8def",
    "series-policy": "#949494",
    "seg-1": "#f4f3ef",
    "seg-2": "#b5b0a4",
    "seg-3": "#7d7869",
    "seg-4": "#443f34",
    "seg-5": "#262219",
    "shadow-pop": "0 16px 48px -8px rgba(0, 0, 0, 0.7)",
    "scrim": "rgba(0, 0, 0, 0.65)",
    "glass-bg": "rgba(18, 19, 22, 0.75)",
    "glass-border": "rgba(255, 255, 255, 0.05)",
}

FONT_TOKENS: dict[str, str] = {
    "sans": "'Inter', -apple-system, BlinkMacSystemFont, system-ui, sans-serif",
    "serif": "'Source Serif 4', 'Source Serif Pro', Georgia, serif",
    "mono": "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace",
}

TYPE_SCALE: dict[str, str] = {
    "fs-display": "20px",
    "fs-title": "15px",
    "fs-body": "13px",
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

# Shared shell, geometry, motion, and elevation tokens (3 radii only).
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
    "radius": "8px",
    "radius-full": "999px",
    "transition": "150ms ease",
    "transition-fluid": "250ms cubic-bezier(0.16, 1, 0.3, 1)",
    "shadow-card": "0 4px 20px -2px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.05)",
    "shadow-card-hover": "0 12px 28px -6px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(255, 255, 255, 0.1)",
    "shadow-drawer": "-16px 0 48px rgba(0, 0, 0, 0.75)",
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

    ``default="paper"`` emits light ``:root`` plus ``[data-theme="white"]`` and
    ``[data-theme="dark"]`` overrides. ``default="dark"`` emits a dark-only
    ``:root`` for single-theme surfaces.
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
    "<rect width='32' height='32' rx='7' fill='%23090a0c'/>"
    "<polyline points='12 7 7 7 7 25 12 25' stroke='%23f4f3ef' stroke-width='2.4' "
    "fill='none' stroke-linecap='round' stroke-linejoin='round'/>"
    "<circle cx='16' cy='16' r='2.2' fill='%23f4f3ef'/>"
    "<polyline points='20 7 25 7 25 25 20 25' stroke='%23f4f3ef' stroke-width='2.4' "
    "fill='none' stroke-linecap='round' stroke-linejoin='round'/>"
    "</svg>"
)

FAVICON_LINK: str = (
    f'<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,{_FAVICON_SVG}">'
)


def page_title(*parts: str) -> str:
    """Browser-tab title: non-empty parts joined with ' · '."""
    return " · ".join(p.strip() for p in parts if p and p.strip())
