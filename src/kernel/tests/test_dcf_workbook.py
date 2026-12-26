"""The five-tab workbook: its form, its map back to the inputs, and its formulas in a second engine."""

from __future__ import annotations

import io
import re
import sqlite3
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import dcf, dcf_check, dcf_drivers, dcf_workbook
from kernel.dcf_book import MISSING, TABS, a1
from kernel.dcf_draft import CASE_COL
from kernel.dcf_reading import Reading, is_formula, is_number
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic
from kernel.tests.test_dcf_drivers import by_definition

ENGINE, DAY = "driver:acv", "2026-11-21"
DOLLARS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
# A driver model with evidence, one in another share and currency unit, and one without an overlay.
RUNS = {
    "evidence": ("NOW", DOLLARS),
    "receipts": ("NOW", synthetic.ACV),
    "core": ("VEEV", synthetic.ACV_CORE),
}
CASES = ("bear", "base", "bull")
Made = tuple[KernelStore, sqlite3.Row, dcf_workbook.Built, Path]


@pytest.fixture(scope="module")
def made(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Made]:
    out: dict[str, Made] = {}
    for name, (ticker, inputs) in RUNS.items():
        path = tmp_path_factory.mktemp(name)
        store = kit.store_for(path, ticker)
        if name == "evidence":
            kit.evidence(store, ticker)
        row = kit.saved(store, ticker, ENGINE, inputs)
        built = dcf_workbook.build(row, store, DAY)
        (file := path / "model.xlsx").write_bytes(built.content)
        out[name] = store, row, built, file
    return out


# --- the file ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", RUNS)
def test_the_file_follows_the_house_form(made: dict[str, Made], name: str) -> None:
    content = made[name][2].content
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        assert not [n for n in z.namelist() if re.search("chart|media|drawing", n)]
    read = Reading(content)
    assert tuple(read.book.sheetnames) == TABS
    for ws in read.book.worksheets:
        assert ws.freeze_panes is None and not ws.merged_cells.ranges
        assert not len(ws.conditional_formatting)
        assert {d.height for d in ws.row_dimensions.values()} == {20.0}
        for row in ws.iter_rows():
            for c in row:
                assert c.font.name == "Arial" and not c.alignment.wrap_text
    assert read.book.calculation.fullCalcOnLoad
    own = [
        f"{t}!{a1(r, c)}" for (t, r, c), v in read.typed.items() if is_formula(v) and f"{t}!" in v
    ]
    assert not own  # a link to its own tab names no tab
    amber = [c.value for c in read.book["Model"][4] if c.fill.fgColor.rgb.endswith("BF8F00")]
    assert amber == (["FY2026E"] if name != "core" else [])


@pytest.mark.parametrize("name", RUNS)
def test_each_input_has_one_cell_with_its_value(made: dict[str, Made], name: str) -> None:
    built = made[name][2]
    read, inputs = Reading(built.content), RUNS[name][1]
    entries = [e for e in built.cell_map["entries"] if not e["linked"] and not e["default"]]
    keys = [e["key"] for e in entries]
    assert len(keys) == len(set(keys))
    # A model without the overlay has no switch for it: the workbook counts the input it keeps.
    unseen = set(inputs) - set(keys)
    assert unseen == ({"overlay"} if name == "core" else set())
    (told,) = read.find(
        "Valuation",
        "9. Tests and open points",
        "Tests of the whole model",
        "Inputs of the run that no cell shows",
    )
    assert read.figure(told, 2) == len(unseen)
    places = {(e["tab"], e["section"], e["heading"], e["label"], e["col"]) for e in entries}
    assert len(places) == len(entries)
    for e in entries:
        (line,) = read.find(e["tab"], e["section"], e["heading"], e["label"])
        assert line.number == e["row"]
        got = read.typed[e["tab"], e["row"], e["col"]]
        if e["kind"] == "number" and is_number(got) and e["key"] in inputs:
            assert got == pytest.approx(inputs[e["key"]]), e["key"]
    for case, cell in built.cell_map["results"]["cells"].items():
        at = cast(Any, read.book[built.cell_map["results"]["tab"]])[cell]
        want = dcf.run(ENGINE, inputs, full=False)["scenarios"][case]["value_per_share"]
        assert read.figures["Valuation", at.row, at.column] == pytest.approx(want)


def test_words_that_start_with_an_equals_sign_stay_words(tmp_path: Path) -> None:
    """The owner's reason is text in the file and when it is read back, not a formula."""
    why = "= my view"
    store = kit.store_for(tmp_path, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS)
    row = dcf.edit(store, "NOW", {"base:exit_multiple": "24"}, on=DAY, reason=why)
    assert isinstance(row, sqlite3.Row)
    built = dcf_workbook.build(row, store, DAY)
    read = Reading(built.content)
    shown = [k for k, v in read.typed.items() if isinstance(v, str) and why in v]
    assert shown and not [k for k in shown if is_formula(read.typed[k])]
    assert why in {read.typed[k] for k in shown}  # as the whole text of a cell too
    for tab, r, c in shown:
        cell = cast(Any, read.book[tab]).cell(r, c)
        assert cell.data_type == "s" and read.figures[tab, r, c] == cell.value
    assert is_formula(read.typed["Valuation", *_at(read)])
    (file := tmp_path / "now.xlsx").write_bytes(built.content)
    assert not dcf_check.check(store, row, file).blocks


def _at(read: Reading) -> tuple[int, int]:
    """The row and column of the base value per share."""
    (line,) = read.find(
        "Valuation", "4. Value per share", "From cash flow to value", dcf_workbook.RESULT_LABEL
    )
    return line.number, CASE_COL["base"] + 2


def test_a_run_without_evidence_says_so(made: dict[str, Made]) -> None:
    _, row, _, _ = made["evidence"]
    read = Reading(dcf_workbook.build(row, None, DAY).content)
    held = [x for x in read.lines if x.tab == "Historicals" and x.kind == "line"]
    assert held
    for x in held:
        cells = {read.typed.get(("Historicals", x.number, c)) for c in range(2, 16)}
        assert cells <= {MISSING} and read.note(x), x.label


def test_a_carried_value_shows_itself_and_no_invented_row(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    row = kit.saved(store, "ACME", "legacy_value", {"value_per_share": 5.0, "bull": 7.0})
    built = dcf_workbook.build(row, store, DAY)
    read = Reading(built.content)
    assert tuple(read.book.sheetnames) == TABS and not dcf_workbook.has_model("legacy_value")
    model = [x for x in read.lines if (x.tab, x.kind) == ("Model", "line")]
    assert model and all(read.figure(x, c) is None for x in model for c in range(3, 8))
    value = next(
        x for x in read.lines if (x.tab, x.label) == ("Valuation", "Value per share (US$)")
    )
    assert [read.figure(value, c) for c in (2, 3, 4)] == [None, 5.0, 7.0]
    (file := tmp_path / "acme.xlsx").write_bytes(built.content)
    assert not dcf_check.check(store, row, file).blocks


# --- the formulas in a second engine -----------------------------------------------------------


@pytest.fixture(scope="module")
def sheets(made: dict[str, Made]) -> dict[str, kit.Recalculated]:
    return {name: kit.Recalculated(held[3]) for name, held in made.items()}


def _values(sheet: kit.Recalculated, built: dcf_workbook.Built, edits: Any = None) -> list[float]:
    solution = sheet.solve(edits)
    cells = built.cell_map["results"]["cells"]
    return [float(sheet.cell(solution, "Valuation", cells[c])) for c in CASES]


@pytest.mark.recalc
@pytest.mark.parametrize("name", RUNS)
def test_every_saved_figure_is_what_its_formula_gives(made: dict[str, Made], name: str) -> None:
    assert not kit.differences(made[name][3])


EDITS: dict[str, dict[str, Any]] = {
    "evidence": {"base:expansion:y5": 0.16, "bull:exit_multiple": 40.0, "beta": 1.0},
    "receipts": {"ytd:capex_m": 60.0, "bear:sbc:y2": 0.13, "price": 41.0},
    "core": {"company_class": "growth", "base:lost_customers:y10": 0.03, "price": 35.0},
}


@pytest.mark.recalc
@pytest.mark.parametrize("name", RUNS)
def test_an_edited_cell_gives_the_valueby_definition(
    made: dict[str, Made], sheets: dict[str, kit.Recalculated], name: str
) -> None:
    """The independent calculation of ``test_dcf_drivers`` and the workbook agree on new inputs."""
    built, inputs = made[name][2], RUNS[name][1]
    for edits in ({}, EDITS[name]):
        typed = {kit.cells_of(built, k): v for k, v in edits.items()}
        want = [by_definition({**inputs, **edits}, c)["value"] for c in CASES]
        assert _values(sheets[name], built, typed) == pytest.approx(want, rel=1e-9)


@pytest.mark.recalc
@pytest.mark.parametrize("lever", dcf_drivers.ARCHETYPES["acv"].levers, ids=lambda v: v.key)
def test_each_lever_cell_moves_its_case_the_way_it_says(
    made: dict[str, Made], sheets: dict[str, kit.Recalculated], lever: dcf_drivers.DriverLever
) -> None:
    built = made["evidence"][2]
    step = 1.0 if lever.unit == "turns" else 0.01
    keys = [f"base:{lever.key}:y{a}" for a in lever.anchors] or [f"base:{lever.key}"]
    start = _values(sheets["evidence"], built)
    moved = _values(
        sheets["evidence"], built, {kit.cells_of(built, k): DOLLARS[k] + step for k in keys}
    )
    assert (moved[1] > start[1]) == (lever.better == "up")
    assert (moved[0], moved[2]) == (start[0], start[2])


@pytest.mark.recalc
def test_cross_checks_and_the_scenario_leave_the_value(
    made: dict[str, Made], sheets: dict[str, kit.Recalculated]
) -> None:
    """Peers, consensus, measures and history move by 3%, and the case in use changes."""
    built, sheet = made["evidence"][2], sheets["evidence"]
    read = Reading(built.content)
    lines = {(x.tab, x.number): x for x in read.lines}
    shocks: dict[kit.Place, Any] = {}
    for (tab, row, col), value in read.typed.items():
        section = lines[tab, row].section if (tab, row) in lines else ""
        beside = tab == "Valuation" and section.startswith(("9.", "10.", "11."))
        if is_number(value) and col > 1 and (tab == "Historicals" or beside):
            shocks[tab, a1(row, col)] = value * 1.03
    assert len(shocks) > 100
    start = _values(sheet, built)
    assert _values(sheet, built, shocks) == start
    chosen = {("Valuation", dcf_workbook.SELECTOR_CELL): dcf_workbook.SELECTOR[2]}
    solution = sheet.solve(chosen)
    assert _values(sheet, built, chosen) == start
    (found,) = read.find(
        "Valuation", "4. Value per share", "From cash flow to value", dcf_workbook.RESULT_LABEL
    )
    in_use = sheet.cell(solution, "Valuation", a1(found.number, CASE_COL["bull"] + 2))
    assert in_use == pytest.approx(start[2])


def test_the_value_table_is_the_run_at_each_pair(made: dict[str, Made]) -> None:
    """Each cell of the value table is the case by definition, at that multiple and at the beta
    that gives that cost of capital."""
    read = Reading(made["evidence"][2].content)
    heading = "Value per share by exit multiple and cost of capital"
    head, *rows = read.under("Valuation", heading)
    start = by_definition(DOLLARS, "base")["wacc"]
    cap, debt = DOLLARS["price"] * DOLLARS["diluted_shares_m"], DOLLARS["total_debt_m"]
    per_beta = DOLLARS["equity_risk_premium"] * cap / (cap + debt)
    for col in range(3, 8):
        beta = DOLLARS["beta"] + (read.figure(head, col) - start) / per_beta
        for line in rows[:5]:
            multiple = read.figure(line, 2)
            moved = {**DOLLARS, "base:exit_multiple": multiple, "beta": beta}
            want = by_definition(moved, "base")["value"]
            assert read.figure(line, col) == pytest.approx(want, rel=1e-9)
