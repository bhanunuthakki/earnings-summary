"""Unit tests for shared design tokens (src/ui/tokens.py).

Checks structural invariants (light/dark token parity, WCAG AA contrast on text
and interactive accent pairings, brace-free favicon for str.format templates,
and helper formatting) without pinning brittle aesthetic hex/px literals.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ui.tokens import (
    CHART_SERIES,
    FAVICON_LINK,
    FONT_TOKENS,
    PALETTE_DARK,
    PALETTE_LIGHT,
    PALETTE_WHITE_OVERRIDES,
    SPACING_SCALE,
    THEME_SYNC_SCRIPT,
    page_title,
    palette_css,
)


def _relative_luminance(hex_color: str) -> float:
    raw = hex_color.lstrip("#")
    channels = [int(raw[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(a: str, b: str) -> float:
    """WCAG 2.1 contrast ratio between two #rrggbb colors."""
    la, lb = _relative_luminance(a), _relative_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_light_and_dark_define_the_same_token_set() -> None:
    assert set(PALETTE_LIGHT) == set(PALETTE_DARK)
    assert set(PALETTE_WHITE_OVERRIDES) <= set(PALETTE_LIGHT)


def test_core_text_and_accent_pairings_clear_wcag_aa() -> None:
    for name, palette in (("light", PALETTE_LIGHT), ("dark", PALETTE_DARK)):
        assert palette["accent"] != palette["ok"], f"{name}: accent must stay distinct from ok"
        assert contrast_ratio(palette["fg"], palette["bg"]) >= 7.0, name
        assert contrast_ratio(palette["muted"], palette["bg"]) >= 4.5, name
        assert contrast_ratio(palette["accent-contrast"], palette["accent"]) >= 4.5, name
        assert contrast_ratio(palette["mark"], palette["bg"]) >= 4.5, name
        assert contrast_ratio(palette["mark-soft"], palette["bg"]) < 4.5, (
            f"{name}: --mark-soft is a keyline shade, not text ink"
        )


def test_palette_css_modes_and_validation() -> None:
    paper = palette_css("paper")
    assert paper.startswith(":root {")
    assert ':root[data-theme="white"]' in paper
    assert ':root[data-theme="dark"]' in paper
    for font in FONT_TOKENS:
        assert f"--{font}:" in paper

    dark = palette_css("dark")
    assert dark.startswith(":root {")
    assert "data-theme" not in dark

    with pytest.raises(ValueError):
        palette_css("sepia")


def test_spacing_scale_ascends() -> None:
    steps = [float(v.removesuffix("px")) for v in SPACING_SCALE.values()]
    assert steps == sorted(steps)


def test_chart_series_is_six_unique_colors() -> None:
    assert len(CHART_SERIES) == 6
    assert len(set(CHART_SERIES)) == 6
    assert all(c.startswith("#") for c in CHART_SERIES)


def test_favicon_is_brace_free_svg_data_uri() -> None:
    assert FAVICON_LINK.startswith('<link rel="icon"')
    assert "data:image/svg+xml," in FAVICON_LINK
    assert "{" not in FAVICON_LINK and "}" not in FAVICON_LINK


def test_page_title_joins_with_middle_dots_and_drops_empties() -> None:
    assert page_title("NU", "workspace") == "NU · workspace"
    assert page_title("Portfolio", "", "  ", "command center") == "Portfolio · command center"
    assert page_title() == ""


def test_theme_sync_script_follows_the_shell_paper_ink_choice() -> None:
    """Standalone pages read the same key the Work OS toggle writes."""
    shell = (Path(__file__).resolve().parent.parent / "templates" / "work_os_shell.html").read_text(
        encoding="utf-8"
    )
    assert "'counterread:theme'" in shell
    assert "'counterread:theme'" in THEME_SYNC_SCRIPT
    assert "setAttribute('data-theme','dark')" in THEME_SYNC_SCRIPT
    assert "removeAttribute('data-theme')" in THEME_SYNC_SCRIPT
    assert "addEventListener('storage'" in THEME_SYNC_SCRIPT
