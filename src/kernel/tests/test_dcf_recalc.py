"""The workbook of every engine without business drivers recalculates, in a real spreadsheet
engine, as the kernel values, and its edits come back as a run (``test_dcf_workbook`` has the driver
models).

``formulas`` (a dev-only dependency) works out every formula of the five tabs. Each saved figure
must equal its own to 1e-9, and the three cases must equal the kernel's before and after an edit.
The tests that recalculate take minutes, so the kernel run skips them unless ``-m recalc`` selects
them (CI does) or ``KERNEL_RECALC=1`` is set.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_check, dcf_workbook
from kernel.dcf_book import MISSING, TABS
from kernel.dcf_reading import Reading, is_formula, is_number
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

CASES: list[tuple[str, dict[str, Any], dict[str, Any]]] = [  # a run and the owner's edits
    (
        "fcff",
        synthetic.FCFF,
        {"exit_multiple": 9.0, "seg:New:near": 0.4, "bull:growth_near": 0.05, "weight:bear": 0.4},
    ),
    (
        "fcff",
        {**synthetic.FCFF, "terminal_method": "Perpetuity"},
        {"terminal_method": "Exit multiple", "beta": 1.3},
    ),
    (
        "fcff",
        {**synthetic.FCFF, "terminal_basis": "EV/Sales", "wacc_override": 0.09},
        {"consensus_years": 1, "terminal_basis": "EV/FCF", "wacc_override": 0.1},
    ),
    (  # a US depositary share of a foreign reporter: ADR ratio and FX are live cells
        "fcff",
        {**synthetic.FCFF, "adr_ratio": 2.0, "fx_to_usd": 0.15, "price": 9.0},
        {"adr_ratio": 1.0, "fx_to_usd": 0.16, "price": 4.5, "exit_multiple": 10.0},
    ),
    (  # a margin already after stock compensation: the basis is a live cell
        "fcff",
        {**synthetic.FCFF, "margin_basis": "gaap"},
        {"margin_basis": "ex_sbc", "near_sbc_pct": 0.04},
    ),
    (  # mid-year stub discounting, YTD FCF subtraction, and explicit terminal check inputs
        "fcff",
        {
            **synthetic.FCFF,
            "valuation_date": dt.date(2026, 11, 21).toordinal(),
            "balance_date": dt.date(2026, 9, 30).toordinal(),
            "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
            "ytd:quarters": 3.0,
            "ytd:fcf_m": 1_800.0,
            "ronic": 0.28,
            "long_run_g": 0.03,
            "fade_years": 8,
        },
        {"exit_multiple": 10.0, "ytd:fcf_m": 1_650.0, "ronic": 0.25},
    ),
    ("onon_economic_fcff", synthetic.ONON, {"wacc": 0.11, "base_growth_1": 0.2}),
    ("meli_sotp", synthetic.MELI, {"derive_capm": 1, "op_exit_ebitda_mult": 12.0}),
    ("platform_fcfe", synthetic.PLATFORM, {"derive_ke_capm": 1, "gpm_term": 0.55}),
    ("holdco_sotp", synthetic.HOLDCO, {"fre_mult": 20.0, "weight:bull": 0.5}),
    ("bank_excess_return", synthetic.BANK, {"nim_term": 0.08, "bear:margin_term": -0.03}),
    (
        "fintech_sotp",
        synthetic.FINTECH,
        {"derive_ke_capm": 1, "bear:fs_mult": 8.0, "corp_cost": 1_000.0},
    ),
    (  # a legacy rebuild carries a given rate and no CAPM inputs
        "fintech_sotp",
        {k: v for k, v in synthetic.FINTECH.items() if k not in ("risk_free_rate", "beta")},
        {"ke": 0.1},
    ),
]


NAMES = [
    *(
        "fcff",
        "fcff-perpetuity",
        "fcff-sales",
        "fcff-receipt",
        "fcff-basis",
        "fcff-midyear",
        "onon",
        "meli",
    ),
    *("platform", "holdco", "bank", "fintech", "fintech-given-rate"),
]
DAY = "2026-11-21"
Made = tuple[KernelStore, sqlite3.Row, dcf_workbook.Built, Path]


@pytest.fixture(scope="module", params=range(len(CASES)), ids=NAMES)
def case(request: pytest.FixtureRequest) -> int:
    return request.param


@pytest.fixture(scope="module")
def made(case: int, tmp_path_factory: pytest.TempPathFactory) -> Made:
    engine, inputs, _ = CASES[case]
    path = tmp_path_factory.mktemp("recalc")
    store = kit.store_for(path, "ACME")
    row = kit.saved(store, "ACME", engine, inputs)
    built = dcf_workbook.build(row, store, DAY)
    (file := path / "acme.xlsx").write_bytes(built.content)
    return store, row, built, file


def _values(sheet: kit.Recalculated, built: dcf_workbook.Built, edits: Any = None) -> Any:
    solution, cells = sheet.solve(edits), built.cell_map["results"]["cells"]
    return {c: float(sheet.cell(solution, "Valuation", cells[c])) for c in dcf.WEIGHTS}


def test_the_workbook_has_the_five_tabs_and_no_block(made: Made) -> None:
    store, row, built, file = made
    read = Reading(built.content)
    assert tuple(read.book.sheetnames) == TABS
    assert not dcf_check.check(store, row, file).blocks
    assert not [v for v in read.typed.values() if is_formula(v) and re.search(r"RAND|#REF", v)]


def test_each_stated_input_has_one_cell_with_its_value(made: Made) -> None:
    _, row, built, _ = made
    read, inputs = Reading(built.content), json.loads(row["detail_json"])["inputs"]
    entries = {e["key"]: e for e in built.cell_map["entries"]}
    assert len(entries) == len(built.cell_map["entries"]) and inputs.keys() <= entries.keys()
    for key, value in inputs.items():
        at = entries[key]
        got = read.figures[at["tab"], at["row"], at["col"]]
        if not hasattr(got, "year"):  # a date shows as one
            assert got == (pytest.approx(value, rel=1e-15) if is_number(value) else value), key


@pytest.mark.recalc
def test_every_saved_figure_is_what_its_formula_gives(made: Made) -> None:
    assert not kit.differences(made[3])


@pytest.mark.recalc
def test_the_workbook_recalculates_as_the_kernel_values(case: int, made: Made) -> None:
    engine, inputs, edits = CASES[case]
    store, row, built, file = made
    sheet = kit.Recalculated(file)
    assert _values(sheet, built) == pytest.approx(dcf.case_values(engine, inputs), rel=1e-9)
    typed = {kit.cells_of(built, k): v for k, v in edits.items()}
    want = dcf.case_values(engine, {**inputs, **edits})
    assert _values(sheet, built, typed) == pytest.approx(want, rel=1e-9)
    file.with_name("edited.xlsx").write_bytes(kit.edited(row, store, built.content, edits, day=DAY))
    back = dcf.import_sheet(
        store, "ACME", file.with_name("edited.xlsx"), on=DAY, reason="A test of the edit"
    )
    assert float(back["value"]) == pytest.approx(want["base"], rel=1e-9)
    detail = json.loads(back["detail_json"])
    assert detail["source"]["edited"] == sorted(edits)
    assert {k: detail["inputs"][k] for k in edits} == edits


def _saved(path: Path, engine: str, inputs: dict[str, Any]) -> tuple[KernelStore, sqlite3.Row]:
    store = kit.store_for(path, "ACME")
    return store, kit.saved(store, "ACME", engine, inputs)


def test_the_simulation_is_the_kernels_own_figures(tmp_path: Path) -> None:
    store, row = _saved(tmp_path, "fcff", {**synthetic.FCFF, "price": 50.0})
    read = Reading(dcf_workbook.build(row, store, DAY).content)
    ran = json.loads(row["detail_json"])["monte_carlo"]["percentiles"]
    (at,) = read.under("Valuation", "Range of values, stored with the run")
    for col, n in enumerate((5, 25, 50, 75, 95), 2):
        assert read.figures["Valuation", at.number - 1, col] == f"P{n}"
        assert read.typed["Valuation", at.number, col] == pytest.approx(ran[str(n)], rel=1e-12)


def test_a_part_the_model_does_not_have_says_why(tmp_path: Path) -> None:
    store, row = _saved(tmp_path, "holdco_sotp", synthetic.HOLDCO)
    read = Reading(dcf_workbook.build(row, store, DAY).content)
    for label in ("Discount rate", "Cash flow", "Second method", "Yearly return", "Table"):
        (x,) = [x for x in read.lines if (x.tab, x.label) == ("Valuation", label)]
        assert read.figures[x.tab, x.number, 2] == MISSING and read.note(x), label


def test_an_edit_of_what_sets_the_rows_stops_the_import(tmp_path: Path) -> None:
    store, row = _saved(tmp_path, "meli_sotp", synthetic.MELI)
    built = dcf_workbook.build(row, store, DAY)
    at = kit.cells_of(built, "years")
    (file := tmp_path / "acme.xlsx").write_bytes(kit.changed(built.content, {at: 7}))
    with pytest.raises(dcf.DcfError, match="sets the rows of the workbook; change it with"):
        dcf.import_sheet(store, "ACME", file, on=DAY, reason="Longer")
    latest = dcf.latest(store, "ACME")
    assert latest is not None and latest["id"] == row["id"]
