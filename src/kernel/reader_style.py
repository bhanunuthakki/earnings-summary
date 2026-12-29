"""The reader's page style (Option B v4): palette tokens, and the static files that use them.

``static/app.css`` holds the control kit, the page shell (rail, topbar, section bar, report
spine, side panel, quiet drawers) and page details; ``static/app.js`` drives them;
``static/theme.js`` runs before the first paint. Edit those files directly.

Every colour is a token here; pages use the tokens and the small HTML helpers below
(``drawer``, ``pinned_drawer``, ``source_tag``) and define no colour of their own.
"""

from __future__ import annotations

import re
from functools import cache
from html import escape
from pathlib import Path
from typing import Literal

STATIC = Path(__file__).with_name("static")
_SECTION = re.compile(r"^/\* @section (\w+) \*/\n", re.MULTILINE)


@cache
def static_text(name: str) -> str:
    """A file of ``static/``, read once: a changed file is served after a restart."""
    return (STATIC / name).read_text(encoding="utf-8")


@cache
def _sections(name: str) -> dict[str, str]:
    """A static file's parts by the name on their ``@section`` line."""
    _, *parts = _SECTION.split(static_text(name))
    return dict(zip(parts[::2], parts[1::2], strict=True))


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


# The two theme-dependent glyphs take their ink from the palette, so a palette edit repaints
# them (``test_glyph_ink_tracks_the_palette``).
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


def _glyph_css(default: str) -> str:
    if default == "dark":
        return (
            ":root { color-scheme: dark; "
            "--k-chevron: " + _CHEVRON_DARK + "; "
            "--k-check: " + _CHECK_DARK + "; }\n"
        )
    if default != "paper":
        raise ValueError(f"default must be 'paper' or 'dark', got {default!r}")
    return (
        ":root { color-scheme: light; "
        "--k-chevron: " + _CHEVRON_LIGHT + "; "
        "--k-check: " + _CHECK_LIGHT + "; }\n"
        ':root[data-theme="dark"] { color-scheme: dark; '
        "--k-chevron: " + _CHEVRON_DARK + "; "
        "--k-check: " + _CHECK_DARK + "; }\n"
    )


def app_css() -> str:
    """The whole style sheet: the palette and glyph tokens, then ``static/app.css``."""
    return palette_css() + _glyph_css("paper") + static_text("app.css")


def controls_css(default: str = "paper") -> str:
    """The control kit as a CSS block; compose right after ``palette_css``.

    Mirrors ``palette_css``'s two modes: ``"dark"`` pins a dark
    ``color-scheme`` (native select menus, date pickers, and scrollbars render
    dark) and the dark chevron; ``"paper"`` emits light-scheme defaults plus
    the ``[data-theme="dark"]`` overrides for theme-switching surfaces.
    """
    return _glyph_css(default) + _sections("app.css")["kit"]


def shell_css() -> str:
    """The Option B v4 page shell; compose after ``controls_css``."""
    return _sections("app.css")["shell"]


def controls_js() -> str:
    """The searchable single-select runtime and the read request.

    The runtime progressively enhances every single native ``select`` and any
    dynamically mounted descendants. The native element remains the hidden
    typed/form-value carrier, so existing ``change`` handlers and submissions
    keep their exact behavior.
    """
    return _sections("app.js")["kit"]


def shell_js() -> str:
    """The shell's runtime: theme, rail, company jump, copy buttons, forms that ask again,
    sortable and filtered tables, tabs, the section bar, the one side panel and the reading
    spine. Every link it enhances also works without it."""
    return _sections("app.js")["shell"]


def theme_js() -> str:
    """The head script: the theme and the rail, before the first paint."""
    return static_text("theme.js")


THEME_JS = _sections("theme.js")["theme"]
RAIL_JS = _sections("theme.js")["rail"]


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
