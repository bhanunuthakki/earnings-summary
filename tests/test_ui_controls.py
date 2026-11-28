"""Behavioral tests for shared UI helpers in src/ui/controls.py.

Tests helper output, HTML escaping, theme glyph derivation, format()-template
safety, and runtime wiring for the shared searchable single-select without
brittle CSS string-slicing assertions.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ui.controls import (
    controls_css,
    controls_js,
    fact_anchor_attrs,
    icon_svg,
    k_empty,
    panel_section_title,
    panel_toolbar,
    ticker_label,
)
from ui.tokens import PALETTE_DARK, PALETTE_LIGHT

SRC = Path(__file__).resolve().parents[1] / "src"


def test_controls_css_modes_and_format_round_trip() -> None:
    dark = controls_css("dark")
    assert "color-scheme: dark" in dark
    assert "data-theme" not in dark
    assert dark.replace("{", "{{").replace("}", "}}").format() == dark

    paper = controls_css("paper")
    assert "color-scheme: light" in paper
    assert ':root[data-theme="dark"]' in paper
    assert not re.search(r"(?<!%23)#[0-9a-fA-F]{3,8}\b", paper)

    with pytest.raises(ValueError):
        controls_css("sepia")


def test_glyph_ink_tracks_the_palette() -> None:
    """Chevron and check SVG inks derive dynamically from PALETTE_DARK/LIGHT."""

    def enc(value: str) -> str:
        return "%23" + value.lstrip("#")

    dark_css = controls_css("dark")
    light_css = controls_css("paper")
    dark_chevron = re.search(r"--k-chevron:\s*([^;]+);", dark_css)
    light_chevron = re.search(r"--k-chevron:\s*([^;]+);", light_css)
    dark_check = re.search(r"--k-check:\s*([^;]+);", dark_css)
    light_check = re.search(r"--k-check:\s*([^;]+);", light_css)
    assert dark_chevron and light_chevron and dark_check and light_check

    assert enc(PALETTE_DARK["muted"]) in dark_chevron.group(1)
    assert enc(PALETTE_LIGHT["muted"]) in light_chevron.group(1)
    assert enc(PALETTE_DARK["accent-contrast"]) in dark_check.group(1)
    assert enc(PALETTE_LIGHT["accent-contrast"]) in light_check.group(1)


def test_searchable_single_select_runtime_attached_to_standalone_select_documents() -> None:
    js = controls_js()
    assert "select:not([multiple])" in js
    assert "role', 'combobox'" in js
    assert "role', 'listbox'" in js

    standalone_owners: list[Path] = []
    for path in SRC.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "<select" in source and ("<!doctype" in source or "<html" in source):
            standalone_owners.append(path)
            assert "controls_js" in source, path.relative_to(SRC)
            assert "data-k-select-runtime" in source, path.relative_to(SRC)
    assert standalone_owners


def test_icon_svg_renders_known_icons_and_rejects_unknown() -> None:
    icon = icon_svg("portfolio", classes="test-icon")
    assert icon.startswith('<svg class="k-icon test-icon"')
    assert 'aria-hidden="true"' in icon
    assert 'stroke="currentColor"' in icon

    mark = icon_svg("counterread", classes="counterread-mark")
    assert 'data-counterread-observation="true"' in mark

    with pytest.raises(ValueError):
        icon_svg("made-up")


def test_ticker_label_formats_links_and_escapes() -> None:
    plain = ticker_label("nu", "Nu Holdings Ltd.")
    assert plain.startswith('<span class="k-tick"')
    assert 'title="Nu Holdings Ltd."' in plain
    assert '<span class="k-tick-sym">NU</span>' in plain
    assert '<span class="k-tick-name">Nu Holdings Ltd.</span>' in plain

    linked = ticker_label("NU", "Nu Holdings Ltd.", href="/ticker/NU")
    assert '<a class="k-tick-sym" href="/ticker/NU">NU</a>' in linked

    bare = ticker_label("META")
    assert "k-tick-name" not in bare and "title=" not in bare

    escaped = ticker_label("brk.b", 'A "B" & C <Co>', wide=True)
    assert "BRK.B" in escaped
    assert "&quot;B&quot; &amp; C &lt;Co&gt;" in escaped
    assert "k-tick-wide" in escaped


def test_panel_toolbar_and_section_title_behavior() -> None:
    assert panel_section_title("Ask") == '<h2 class="k-toolbar-title">Ask</h2>'
    assert panel_section_title("Ask", suppressed=True) == ""
    assert panel_section_title("") == ""

    tb = panel_toolbar(
        "Discovery", filters='<span class="k-chip">a</span>', actions="<button>Run</button>"
    )
    assert '<h2 class="k-toolbar-title">Discovery</h2>' in tb
    assert tb.count("k-toolbar-controls") == 1
    assert tb.index("k-toolbar-title") < tb.index("k-toolbar-controls")

    sticky = panel_toolbar("Provenance", filters='<span class="k-chip">a</span>', sticky=True)
    assert 'class="k-toolbar k-toolbar-sticky"' in sticky

    suppressed = panel_toolbar("Ask", actions="<button>Go</button>", suppress_title=True)
    assert "k-toolbar-title" not in suppressed
    assert "k-toolbar-controls" in suppressed


def test_k_empty_escapes_message_and_preserves_doorway_chip() -> None:
    line = k_empty("Not derivable yet.")
    assert line == '<p class="k-empty">Not derivable yet.</p>'

    chip = '<button type="button" class="k-chip k-chip-btn">Encode targets</button>'
    with_chip = k_empty("No active target set.", chip)
    assert f'<span class="k-empty-chip">{chip}</span></p>' in with_chip

    escaped = k_empty('Diagnostics: "offline" <raw>', "<b>ok</b>")
    assert "&quot;offline&quot;" in escaped and "&lt;raw&gt;" in escaped
    assert "<b>ok</b>" in escaped


def test_fact_anchor_attrs_emits_handle_precedence_and_escapes() -> None:
    assert fact_anchor_attrs(None, "NPL ratio") == 'data-anchor-key="NPL ratio"'
    both = fact_anchor_attrs("kpi:NU:42", 'Risk "adj" NIM')
    assert 'data-anchor-key="Risk &quot;adj&quot; NIM"' in both
    assert 'data-fact-ref="kpi:NU:42"' in both
    triple = fact_anchor_attrs("kpi:NU:42", "NIM", ask_q="How has NIM trended?")
    assert triple.index("data-fact-ref") < triple.index("data-ask-q")


def test_combobox_renders_two_part_ticker_labels() -> None:
    import pipeline.ticker_command_center as ticker_command_center

    combo = getattr(ticker_command_center, "_combobox")("NU", "Nu Holdings Ltd.")
    assert 'value="NU"' in combo
    assert '<span class="cc-combo-name"' in combo
    assert "NU · Nu Holdings" not in combo
