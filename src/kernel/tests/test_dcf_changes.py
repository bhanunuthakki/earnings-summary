"""The owner's edits: read back from the five tabs, kept through later runs and explained by the
change bridge. Every figure is invented."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_assume, dcf_changes, dcf_check, dcf_sheets, dcf_workbook, reader
from kernel.dcf_book import a1
from kernel.dcf_reading import Reading, is_formula
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ENGINE, DAY, LATER = "driver:acv", kit.ON, "2026-11-23"
DOLLARS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
ANCHOR, MIDDLE = "base:expansion:y5", "base:expansion:y3"
EDITS = {ANCHOR: 0.17, MIDDLE: 0.21, "bull:exit_multiple": 31.0}
NOTES = {ANCHOR: "Usage prices last longer"}  # the note of a row covers its middle years
Sent = tuple[KernelStore, sqlite3.Row, kit.Drive]


@pytest.fixture
def sent(tmp_path: Path) -> Sent:
    """A driver model on a (fake) Google Sheet."""
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    row = kit.saved(store, "NOW", ENGINE, DOLLARS)
    drive = kit.Drive()
    dcf_sheets.push(store, "NOW", drive, media=str)
    return store, row, drive


def _detail(row: Any) -> dict[str, Any]:
    return json.loads(row["detail_json"])


def _pull(sent: Sent, data: bytes, **how: Any) -> Any:
    store, _, drive = sent
    drive.data = data
    drive.owner_edits()
    row = dcf_sheets.pull(store, "NOW", drive, on=LATER, **how)
    store.commit()
    return row


def _edited(sent: Sent, values: dict[str, Any], notes: dict[str, str] | None = None) -> bytes:
    store, row, drive = sent
    today = dt.datetime.now(dt.UTC).date().isoformat()  # the push dates its tests so
    return kit.edited(row, store, drive.data, values, notes, day=today)


# --- the round trip --------------------------------------------------------------------------


def test_edits_go_to_the_sheet_and_back_and_survive_a_rebuild(sent: Sent, tmp_path: Path) -> None:
    store, row, drive = sent
    (record,) = store.runs("dcf_sheet:NOW")
    kept = json.loads(record["detail_json"])
    assert kept["layout_version"] == dcf_workbook.LAYOUT_VERSION and kept["cell_map"]["entries"]

    data = _edited(sent, EDITS, NOTES)
    moved = next(e for e in kept["cell_map"]["entries"] if e["key"] == ANCHOR)
    data = kit.with_a_row(data, "Model", moved["row"])
    got = _pull(sent, data, reason="A slower fade")
    detail = _detail(got)
    assert detail["inputs"] == {**_detail(row)["inputs"], **EDITS}
    assert detail["source"]["edited"] == sorted(EDITS)
    told = {x["key"]: x for x in detail["source"]["overrides"]}
    assert set(told) == set(EDITS)
    assert told[ANCHOR] == {
        "key": ANCHOR,
        "from": DOLLARS[ANCHOR],
        "to": 0.17,
        "actor": "owner (Sheet)",
        "at": LATER,
        "reason": "Usage prices last longer",
        "from_run": f"[s:{row['id']}]",
    }
    assert told[MIDDLE]["from"] is None and told[MIDDLE]["reason"] == NOTES[ANCHOR]
    assert told["bull:exit_multiple"]["reason"] == "A slower fade"

    changes = detail["changes"]
    assert changes["before"] == row["value"] and changes["after"] == got["value"]
    assert sum(x["effect"] for x in changes["steps"]) == pytest.approx(
        got["value"] - row["value"], abs=1e-9
    )
    assert [x["label"] for x in changes["steps"]] == [
        "Revenue drivers",
        "End value and case weights",
    ]

    built = dcf.rebuild(store, "NOW", on=LATER)
    assert not isinstance(built, dict)
    store.commit()
    after = _detail(built)
    assert {k: after["inputs"][k] for k in EDITS} == EDITS
    assert {x["key"] for x in after["source"]["overrides"]} == set(EDITS)

    dcf_sheets.push(store, "NOW", drive, media=str)
    read = Reading(drive.data)
    owned = read.under("Valuation", "Numbers the owner set")
    assert {read.note(x) for x in owned} >= {"Usage prices last longer", "A slower fade"}
    steps = [read.figure(x, 2) for x in read.under("Valuation", dcf_workbook.BRIDGE)]
    assert steps[0] + sum(steps[1:-1]) == pytest.approx(steps[-1])
    (file := tmp_path / "again.xlsx").write_bytes(drive.data)
    assert dcf_check.check(store, built, file).ok
    assert _pull(sent, drive.data)["id"] == built["id"]  # no edit, no run


def test_an_unchanged_sheet_and_a_second_pull_make_no_run(sent: Sent) -> None:
    _, row, drive = sent
    clean = drive.data
    assert _pull(sent, clean)["id"] == row["id"]
    data = _edited(sent, {ANCHOR: 0.17}, {ANCHOR: "Usage"})
    first = _pull(sent, data)
    assert _pull(sent, data)["id"] == first["id"]
    back = _pull(sent, clean)  # the owner typed the old number again
    assert _detail(back)["inputs"] == _detail(row)["inputs"]
    assert "overrides" not in _detail(back)["source"]


def test_an_edit_joins_the_latest_run(sent: Sent) -> None:
    """A change stored after the push stays, and the Sheet then shows an older run."""
    store, _, _ = sent
    dcf.edit(store, "NOW", {"price": "44"}, on=LATER, reason="Test price")
    store.commit()
    got = _pull(sent, _edited(sent, {ANCHOR: 0.17}, {ANCHOR: "Usage"}))
    inputs = _detail(got)["inputs"]
    assert (inputs["price"], inputs[ANCHOR]) == (44.0, 0.17)
    assert dcf_sheets.sheet_status(store, "NOW")["status"] == "behind"


def test_a_later_edit_in_the_editor_is_not_undone_by_the_same_sheet(sent: Sent) -> None:
    store, _, _ = sent
    data = _edited(sent, {ANCHOR: 0.17}, {ANCHOR: "Usage"})
    _pull(sent, data)
    last = dcf.edit(store, "NOW", {ANCHOR: "0.15"}, on=LATER, reason="Second thought")
    store.commit()
    assert not isinstance(last, dict)
    assert _pull(sent, data)["id"] == last["id"]


def test_a_formula_with_a_figure_is_a_number_and_its_text_is_kept(sent: Sent) -> None:
    store, row, drive = sent
    data = _edited(sent, {ANCHOR: 0.17})
    tab, cell = kit.cells_of(dcf_workbook.build(row, store), ANCHOR)
    read = Reading(data)
    held = {(t, a1(r, c)): v for (t, r, c), v in read.figures.items()}
    data = kit.changed(data, {(tab, cell): "=0.1+0.07"}, figures={**held, (tab, cell): 0.17})
    (told,) = _detail(_pull(sent, data, reason="Two parts"))["source"]["overrides"]
    assert (told["to"], told["formula"]) == (0.17, "=0.1+0.07")
    assert drive.calls == ["create"]


# --- what stops an import --------------------------------------------------------------------


def _at(entry_key: str, value: Any, figure: Any = None) -> Callable[[Sent], bytes]:
    def work(sent: Sent) -> bytes:
        store, row, drive = sent
        place = kit.cells_of(dcf_workbook.build(row, store), entry_key)
        return kit.changed(drive.data, {place: value}, figures={place: figure})

    return work


def _row(tab: str, label: str, column: int, value: Any) -> Callable[[Sent], bytes]:
    def work(sent: Sent) -> bytes:
        line = next(x for x in Reading(sent[2].data).lines if (x.tab, x.label) == (tab, label))
        return kit.changed(sent[2].data, {(tab, a1(line.number, column)): value})

    return work


def _doubled(sent: Sent) -> bytes:
    line = next(x for x in Reading(sent[2].data).lines if x.label == "Beta")
    data = kit.with_a_row(sent[2].data, line.tab, line.number)
    return kit.changed(data, {(line.tab, f"A{line.number}"): "Beta"})


STOPS: dict[str, tuple[Callable[[Sent], bytes], str]] = {
    "a label was changed": (_row("Valuation", "Beta", 1, "Market beta"), "'Beta'.*missing"),
    "a label is there twice": (_doubled, "'Beta'.*2 times"),
    "an input is empty": (_at(ANCHOR, None), "is empty"),
    "an input holds words": (_at(ANCHOR, "about 17%"), "must be a number"),
    "a formula has no figure": (_at(ANCHOR, "=0.1+0.07"), "without a figure"),
    "a middle year has a formula without a figure": (_at(MIDDLE, "=0.1"), "without a figure"),
    "a lever is out of its range": (_at(ANCHOR, 17.0), "must be from"),
    "a weight is negative": (_at("weight:bear", -0.5), "weights"),
    "a result was typed over": (
        _row("Valuation", dcf_workbook.RESULT_LABEL, 3, 99.0),
        "is a result",
    ),
    "a formula of the model was typed over": (_row("Model", "Revenue", 8, 99.0), "a result"),
    "the figures are not worked out again": (_at(ANCHOR, 0.17), "out of date"),
    "another ticker": (_row("How to Use", "Ticker", 2, "VEEV"), "is for VEEV"),
    "another run": (_row("How to Use", "Run number", 2, 99999), "not a stored DCF run"),
    "another layout": (_row("How to Use", "Layout version", 2, 99), "layout 99"),
}


@pytest.mark.parametrize("name", STOPS)
def test_a_doubtful_workbook_stops_loud_and_saves_nothing(sent: Sent, name: str) -> None:
    work, words = STOPS[name]
    before = len(sent[0].runs("dcf_sheet:NOW")), dcf.latest(sent[0], "NOW")
    with pytest.raises(dcf.DcfError, match=words):
        _pull(sent, work(sent), reason="Test")
    after = len(sent[0].runs("dcf_sheet:NOW")), dcf.latest(sent[0], "NOW")
    assert before[0] == after[0] and before[1] and after[1] and before[1]["id"] == after[1]["id"]


def test_a_moved_column_stops(sent: Sent) -> None:
    def work(book: Any) -> None:
        book["Model"].insert_cols(8)

    with pytest.raises(dcf.DcfError, match="column headings of Model"):
        _pull(sent, kit.changed(sent[2].data, work=work), reason="Test")


def test_an_edit_without_a_reason_stops(sent: Sent) -> None:
    with pytest.raises(dcf.DcfError, match="no reason for Model!"):
        _pull(sent, _edited(sent, {ANCHOR: 0.17}))


def test_the_sheet_of_an_earlier_push_stops(sent: Sent) -> None:
    store, _, drive = sent
    old = drive.data
    dcf.edit(store, "NOW", {"cash_m": "123"}, on=LATER, reason="Cash held for a purchase")
    store.commit()
    dcf_sheets.push(store, "NOW", drive, media=str)
    with pytest.raises(dcf.DcfError, match="the last push was run"):
        _pull(sent, old)


# --- owner numbers through later runs --------------------------------------------------------


def test_an_owner_number_holds_until_it_is_released(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS)
    dcf.edit(store, "NOW", {"cash_m": "123"}, on=LATER, reason="Cash held for a purchase")
    store.commit()
    built = dcf.rebuild(store, "NOW", on=LATER)
    assert not isinstance(built, dict)
    store.commit()
    detail = _detail(built)
    assert detail["inputs"]["cash_m"] == 123.0
    (held,) = detail["source"]["overrides"]
    assert (held["key"], held["from"], held["reason"]) == (
        "cash_m",
        DOLLARS["cash_m"],
        "Cash held for a purchase",
    )
    page = reader.dcf_panel(store, "NOW")
    for words in ("Numbers the owner set", "Cash held for a purchase", "Tests of the end value"):
        assert words in page
    dcf.edit(store, "NOW", {}, on=LATER, release=["cash_m"])
    store.commit()
    free = dcf.latest(store, "NOW")
    assert free is not None and "overrides" not in _detail(free)["source"]
    with pytest.raises(dcf.DcfError, match="not a number the owner set"):
        dcf.edit(store, "NOW", {}, on=LATER, release=["cash_m"])


def _shared_rate(store: KernelStore) -> Any:
    rates = {"risk_free_rate": 0.05, "equity_risk_premium": 0.05, "tax_rate": 0.2}
    dcf.set_shared(store, rates, on=LATER)
    dcf.reprice_all(store, on=LATER, save_runs=True)
    return dcf.latest(store, "NOW")


def _assumed(store: KernelStore) -> Any:
    """A proposal that moves an owner number and another one: only the other one is stored."""
    base = dcf.latest(store, "NOW")
    assert base is not None
    moves = {"cash_m": "9", "bear:expansion:y5": "0.1"}
    return dcf_assume.save(
        store, "NOW", {"from_run": f"[s:{base['id']}]", "changes": moves}, on=LATER
    )


def _taxed(store: KernelStore) -> Any:
    return dcf.edit(store, "NOW", {"tax_rate": "0.2"}, on=LATER, reason="Test")


LATER_RUNS: dict[str, Callable[[KernelStore], Any]] = {
    "refresh": partial(dcf.refresh, ticker="NOW", on=LATER),
    "rebuild": partial(dcf.rebuild, ticker="NOW", on=LATER),
    "edit": _taxed,
    "reprice_all": _shared_rate,
    "assume": _assumed,
}


@pytest.mark.parametrize("name", LATER_RUNS)
def test_every_later_run_keeps_the_owner_number_and_its_record(tmp_path: Path, name: str) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(store, "NOW", ENGINE, DOLLARS)
    first = dcf.edit(store, "NOW", {"cash_m": "123"}, on=DAY, reason="Cash held")
    store.commit()
    assert not isinstance(first, dict)
    (record,) = _detail(first)["source"]["overrides"]
    then = LATER_RUNS[name](store)
    store.commit()
    assert then["id"] != first["id"] and _detail(then)["inputs"]["cash_m"] == 123.0
    assert record in _detail(then)["source"]["overrides"]


# --- the bridge ------------------------------------------------------------------------------

MODELS: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {
    "driver": (
        ENGINE,
        DOLLARS,
        {"price": 41.0, "cash_m": 700.0, ANCHOR: 0.2, "base:sbc:y5": 0.1, "ronic": 0.3},
    ),
    "fcff": (
        "fcff",
        synthetic.FCFF,
        {"beta": 1.3, "cash_m": 10.0, "tax_rate": 0.3, "exit_multiple": 9.0},
    ),
    "bank": ("bank_excess_return", synthetic.BANK, {"g_term": 0.02}),
}


@pytest.mark.parametrize("name", MODELS)
def test_the_steps_add_up_in_their_order(tmp_path: Path, name: str) -> None:
    engine, inputs, moved = MODELS[name]
    store = kit.store_for(tmp_path, "ACME")
    first = kit.saved(store, "ACME", engine, inputs)
    then = kit.saved(store, "ACME", engine, {**inputs, **moved}, on=LATER)
    held = dcf_changes.bridge(first, then)
    assert held is not None
    order = [label for label, _ in dcf_changes.STEPS]
    places = [order.index(x["label"]) for x in held["steps"]]
    assert places == sorted(set(places)) and len(places) >= min(len(moved), 4)
    total = sum(x["effect"] for x in held["steps"])
    assert held["before"] + total == pytest.approx(held["after"], abs=1e-9)
    assert (held["before"], held["after"]) == (first["value"], then["value"])


def test_another_engine_is_one_step(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "ACME")
    first = kit.saved(store, "ACME", "fcff", synthetic.FCFF)
    then = kit.saved(store, "ACME", "bank_excess_return", synthetic.BANK, on=LATER)
    held = dcf_changes.bridge(first, then)
    assert held is not None
    (step,) = held["steps"]
    assert step["label"] == dcf_changes.ENGINE_STEP
    assert step["effect"] == pytest.approx(then["value"] - first["value"])


# --- a second engine -------------------------------------------------------------------------


@pytest.mark.recalc
def test_the_sheet_recalculated_by_another_program_imports(sent: Sent, tmp_path: Path) -> None:
    """The figures come from ``formulas``, so the check of the three values is a real one."""
    store, row, drive = sent
    built = dcf_workbook.build(row, store)
    typed = {kit.cells_of(built, k): v for k, v in EDITS.items()}
    (file := tmp_path / "sheet.xlsx").write_bytes(drive.data)
    sheet = kit.Recalculated(file)
    solution = sheet.solve(typed)
    read = Reading(drive.data)
    figures = {
        (t, a1(r, c)): sheet.cell(solution, t, a1(r, c))
        for (t, r, c), v in read.typed.items()
        if is_formula(v) and (t, a1(r, c)) not in typed
    }
    figures = {k: v.item() if hasattr(v, "item") else v for k, v in figures.items()}
    got = _pull(sent, kit.changed(drive.data, typed, figures=figures), reason="A slower fade")
    assert _detail(got)["inputs"] == {**_detail(row)["inputs"], **EDITS}
