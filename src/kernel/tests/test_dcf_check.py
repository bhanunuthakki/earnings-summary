"""The workbook gate: a right file passes, one fault for each block, and the limits it states."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from openpyxl.chart import LineChart
from openpyxl.formatting.rule import Rule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.workbook.defined_name import DefinedName

from kernel import __main__ as cli
from kernel import dcf, dcf_check, dcf_readiness, dcf_terminal, dcf_workbook
from kernel.dcf_book import INPUT, TABS, a1
from kernel.dcf_reading import Reading
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ENGINE = "driver:acv"
DOLLARS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
DAY = "2026-11-21"
ROOT = Path(__file__).resolve().parents[3]
Sample = tuple[KernelStore, sqlite3.Row, bytes, Reading]


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> Sample:
    """A driver model with evidence around it, and its workbook."""
    store = kit.store_for(tmp_path_factory.mktemp("check"), "NOW")
    kit.evidence(store, "NOW")
    row = kit.saved(store, "NOW", ENGINE, DOLLARS)
    content = dcf_workbook.build(row, store, DAY).content
    return store, row, content, Reading(content)


def _verdict(sample: Sample, content: bytes, path: Path, row: Any = None) -> dcf_check.Report:
    (file := path / "now.xlsx").write_bytes(content)
    return dcf_check.check(sample[0], row or sample[1], file)


def _with(row: sqlite3.Row, **detail: Any) -> sqlite3.Row:
    """The run with other detail, as the gate reads one."""
    held = {**json.loads(row["detail_json"]), **detail}
    return cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(held)})


def _spot(read: Reading, tab: str, heading: str, label: str, col: int = 3) -> kit.Place:
    (found,) = [x for x in read.under(tab, heading) if x.label == label]
    return tab, a1(found.number, col)


VALUE = ("Valuation", "From cash flow to value")
JUDGED = ("Valuation", "Rests on judgment, largest first")


def test_a_right_workbook_has_no_block(sample: Sample, tmp_path: Path) -> None:
    report = _verdict(sample, sample[2], tmp_path)
    assert report.ok and not report.blocks
    assert {f.id for f in report.flags} == {"A4", "R2", "R3", "R4", "R5"}
    # The helper that edits a workbook adds no fault of its own.
    assert _verdict(sample, kit.changed(sample[2]), tmp_path).findings == report.findings


# --- one fault for each block ------------------------------------------------------------------


def _styles(tab: str, cell: str, **style: Any) -> Callable[[Any], None]:
    def work(book: Any) -> None:
        for name, value in style.items():
            setattr(book[tab][cell], name, value)

    return work


def _shade(colour: str) -> PatternFill:
    return PatternFill("solid", fgColor=colour)


def _each(tab: str, act: Callable[[Any], None]) -> Callable[[Any], None]:
    return lambda book: act(book[tab])


def _reorder(book: Any) -> None:
    book.move_sheet("Historicals", offset=-1)


def _chart(ws: Any) -> None:
    ws.add_chart(LineChart(), "D40")


def _condition(ws: Any) -> None:
    ws.conditional_formatting.add("B65", Rule(type="expression", formula=["1"]))


def _name(book: Any) -> None:
    book.defined_names["wacc"] = DefinedName("wacc", attr_text="Valuation!$B$32")


def _hide(ws: Any) -> None:
    ws.row_dimensions[9].hidden = True


def _unlink(book: Any) -> None:
    ws = book["Valuation"]
    cells = (c for row in ws.iter_rows() for c in row)
    next(c for c in cells if str(c.value).startswith("=Model!")).font = Font(color="FF000000")


def _low(ws: Any) -> None:
    ws.row_dimensions[9].height = 15


FORMS: list[tuple[str, str, Callable[[Any], None]]] = [
    ("S1", "The tabs are", _reorder),
    ("S1", "Hidden tabs", _each("Historicals", lambda ws: setattr(ws, "sheet_state", "hidden"))),
    ("S2", "merged", _each("Valuation", lambda ws: ws.merge_cells("B2:D2"))),
    ("S2", "conditional", _each("Valuation", _condition)),
    ("S2", "wrapped", _styles("Valuation", "L6", alignment=Alignment(wrap_text=True))),
    ("S2", "charts", _each("Valuation", _chart)),
    ("S2", "defined names", _name),
    ("S2", "hidden rows", _each("Model", _hide)),
    ("S3", "frozen", _each("Model", lambda ws: setattr(ws, "freeze_panes", "B5"))),
    ("S4", "not 20 points", _each("Model", _low)),
    ("S5", "fill ABCDEF", _styles("Valuation", "H12", fill=_shade("ABCDEF"))),
    ("S5", "font colour FF0000", _styles("Valuation", "B32", font=Font(color="FFFF0000"))),
    ("S6", "blue font", _styles("Valuation", "B12", font=Font(color="FF000000"))),
    ("S6", "green font", _unlink),
    ("S7", "cross-check is cream", _styles("Valuation", "B198", fill=_shade(INPUT))),
    ("S7", "holds a formula", _styles("Valuation", "B32", fill=_shade(INPUT))),
]


@pytest.mark.parametrize(("test", "words", "work"), FORMS, ids=[f"{t}-{w}" for t, w, _ in FORMS])
def test_a_fault_of_form_blocks(
    sample: Sample, tmp_path: Path, test: str, words: str, work: Callable[[Any], None]
) -> None:
    report = _verdict(sample, kit.changed(sample[2], work=work), tmp_path)
    assert any(f.id == test and words in f.words for f in report.blocks), report.findings


Edit = Callable[[Reading], tuple[dict[kit.Place, Any], dict[kit.Place, Any]]]


def _figure(heading: tuple[str, str], label: str, value: Any, col: int = 3) -> Edit:
    """The saved figure of a formula changes; the formula stays."""
    return lambda read: ({}, {_spot(read, *heading, label, col): value})


def _more(tail: str, heading: tuple[str, str] = VALUE, label: str = "Equity value") -> Edit:
    """Text is added to a formula."""

    def edit(read: Reading) -> tuple[dict[kit.Place, Any], dict[kit.Place, Any]]:
        tab, cell = _spot(read, *heading, label)
        at = read.book[tab][cell]
        return {(tab, cell): f"{at.value}{tail}"}, {
            (tab, cell): read.figures[tab, at.row, at.column]
        }

    return edit


def _typed(
    heading: tuple[str, str], label: str, value: Any, col: int = 2, figure: Any = None
) -> Edit:
    def edit(read: Reading) -> tuple[dict[kit.Place, Any], dict[kit.Place, Any]]:
        at = _spot(read, *heading, label, col)
        return {at: value}, {} if figure is None else {at: figure}

    return edit


def _peer_in_value(read: Reading) -> tuple[dict[kit.Place, Any], dict[kit.Place, Any]]:
    _, peer = _spot(read, "Valuation", "Peers, price over forward earnings", "CRM", 2)
    return _more(f"+{peer}*0")(read)


def _swapped(read: Reading) -> tuple[dict[kit.Place, Any], dict[kit.Place, Any]]:
    label = dcf_workbook.RESULT_LABEL
    low, high = (_spot(read, *VALUE, label, c) for c in (2, 4))
    held = {at: read.book[at[0]][at[1]] for at in (low, high)}
    shown = {at: read.figures[at[0], c.row, c.column] for at, c in held.items()}
    return {}, {low: shown[high], high: shown[low]}


def _fourth_quarter(read: Reading) -> tuple[dict[kit.Place, Any], dict[kit.Place, Any]]:
    (row,) = [x for x in read.lines if x.tab == "Historicals" and x.label == "Revenue"]
    return {}, {("Historicals", a1(row.number, 10)): 999.0}


LARGEST = dcf_readiness.GROUPS[dcf_readiness.OPEX_AND_SBC]
PEERS = ("Valuation", "Peers, price over forward earnings")
BASE = ("Model", "Base case")
FAULTS: list[tuple[str, str, Edit]] = [
    ("S9", "must say n/a", _typed(PEERS, "VEEV", "-")),
    ("S9", "typed 0 needs", _typed(("Model", "Base case"), "Revenue", 0, 2)),
    ("F1", "function ROUND", _more("+ROUND(0,0)")),
    ("F1", "function OR", _more("+IF(OR(B7=1,B7=2),0,0)")),
    ("F2", "loop", _more("+C65*0")),
    ("F3", "error #REF!", _figure(VALUE, "Equity value", "#REF!")),
    ("F3", "no saved figure", _figure(VALUE, "Equity value", None)),
    ("F3", "empty cell", _more("+K400*0")),
    ("F4", "typed number, 1.07", _more("*1.07")),
    ("F5", "but the run's is", _figure(VALUE, dcf_workbook.RESULT_LABEL, 70.0)),
    ("F6", "cross-check feeds", _peer_in_value),
    ("F6", "cross-check feeds", _more("+Historicals!F6*0")),
    ("F9", "scenario choice moves", _more("*(1+B7*0)")),
    ("F10", "rising order", _swapped),
    ("A1", "stock compensation once", _figure(BASE, "GAAP operating income", 500.0, 9)),
    ("A5", "fourth quarter", _fourth_quarter),
    ("A6", "do not add up", _fourth_quarter),
    ("A7", "not the cash spent", _figure(BASE, "Share buybacks", 9_000.0, 9)),
    ("R7", "excluded sector", _typed(PEERS, "CRM", "CRWD", 1)),
    ("R7", "not in the curated", _typed(PEERS, "CRM", "XYZ", 1)),
    ("R9", "is not in the list", _typed(JUDGED, LARGEST, "Other", 1)),
    ("R9", "a share, not", _typed(JUDGED, LARGEST, 1.0)),
]


@pytest.mark.parametrize(("test", "words", "edit"), FAULTS, ids=[f"{t}-{w}" for t, w, _ in FAULTS])
def test_a_fault_of_content_blocks(
    sample: Sample, tmp_path: Path, test: str, words: str, edit: Edit
) -> None:
    typed, figures = edit(sample[3])
    report = _verdict(sample, kit.changed(sample[2], typed, figures=figures), tmp_path)
    assert any(f.id == test and words in f.words for f in report.blocks), report.findings


def test_every_block_has_a_fault_here() -> None:
    of_the_run = {"A3", "R6", "R10", "R11"}
    tried = {t for t, *_ in FORMS} | {t for t, *_ in FAULTS} | of_the_run
    assert tried == {name for name, severity, _ in dcf_check.CHECKS if severity == "block"}


def test_debt_with_leases_beside_a_rent_cost_blocks(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dcf, "lease_check", _gives("the debt holds operating leases"))
    (found,) = _verdict(sample, sample[2], tmp_path).blocks
    assert (found.id, found.words) == ("A3", "The debt holds operating leases")


def _gives(answer: Any) -> Callable[..., Any]:
    def stand_in(*_: Any) -> Any:
        return answer

    return stand_in


def _limits(
    monkeypatch: pytest.MonkeyPatch, crossed: Mapping[str, tuple[int, float]]
) -> dcf_readiness.Limit:
    limit = dcf_readiness.Limit(
        "r1", "Margin", "Operating margin under 15%", dict(crossed), tested=True
    )
    monkeypatch.setattr(dcf_readiness, "thesis_limits", _gives([limit]))
    return limit


def test_a_crossed_thesis_limit_the_workbook_hides_blocks(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits(monkeypatch, {"bear": (3, 0.12)})
    (found,) = _verdict(sample, sample[2], tmp_path).blocks
    assert found.id == "R6" and "does not say so" in found.words
    told = dcf_workbook.build(sample[1], sample[0], DAY).content
    assert _verdict(sample, told, tmp_path).ok
    _limits(monkeypatch, {"bear": (4, 0.11)})
    (found,) = _verdict(sample, told, tmp_path).blocks
    assert found.id == "R6" and "not as found" in found.words


@pytest.mark.parametrize(
    ("wrong", "words"), [(0.5, "without a cause"), (0.0, None)], ids=["gap", "whole"]
)
def test_steps_that_do_not_add_up_block(
    sample: Sample, tmp_path: Path, wrong: float, words: str | None
) -> None:
    store, row, *_ = sample
    end = float(row["value"])
    steps = [
        {"label": "Price and discount rate", "effect": 2.0, "why": "The price moved"},
        {"label": "Revenue levers", "effect": -5.0 + wrong, "why": "The owner changed one"},
    ]
    held = {"from_on": "2026-10-30", "before": end + 3.0, "after": end, "steps": steps}
    changed = _with(row, changes=held)
    content = dcf_workbook.build(changed, store, DAY).content
    blocks = _verdict(sample, content, tmp_path, changed).blocks
    assert [f.id for f in blocks] == (["R10"] if words else [])
    assert not words or words in blocks[0].words
    if not words:  # the steps are right but end at another run's value
        later = cast(sqlite3.Row, {**dict(changed), "value": end + 1.0})
        ids = [f.id for f in _verdict(sample, content, tmp_path, later).blocks]
        assert "R10" in ids


def test_an_owner_number_the_run_lost_blocks(sample: Sample, tmp_path: Path) -> None:
    _, row, content, _ = sample
    key = "base:expansion:y5"
    held = float(DOLLARS[key])
    source = json.loads(row["detail_json"])["source"]

    def judged(*values: float) -> list[dcf_check.Finding]:
        marks = [{"key": key, "from": held, "to": v} for v in values]
        run = _with(row, source={**source, "overrides": marks})
        return _verdict(sample, content, tmp_path, run).blocks

    (found,) = judged(held + 0.02)
    assert found.id == "R11" and key in found.words
    assert not judged(held + 0.02, held)  # only the last number the owner set counts


# --- flags --------------------------------------------------------------------------------------


NOTES: list[tuple[str, str, str]] = [
    ("S8", "Word " * 60, "cut off"),
    ("S10", "As you asked, from build.py", "chat wording"),
    ("S11", "The base case uses 91.37% here", "no cell shows: 91.37%"),
]


@pytest.mark.parametrize(("test", "note", "words"), NOTES, ids=[n[0] for n in NOTES])
def test_loose_words_flag_and_do_not_block(
    sample: Sample, tmp_path: Path, test: str, note: str, words: str
) -> None:
    col = 1 if test == "S8" else 12
    at = _spot(sample[3], *VALUE, "Operating value", col)
    report = _verdict(sample, kit.changed(sample[2], {at: note}), tmp_path)
    assert report.ok
    assert any(f.id == test and words in f.words for f in report.flags), report.findings


def test_readiness_flags_name_what_the_owner_must_know(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, row, *_ = sample
    late = dcf_workbook.build(row, store, "2027-04-01").content
    flags = {f.id for f in _verdict(sample, late, tmp_path).flags}
    assert "R1" in flags
    monkeypatch.setattr(dcf, "debt_check", _gives("the debt may leave out commercial paper"))
    monkeypatch.setattr(dcf_readiness, "MIN_PEERS", 9)
    found = {f.id: f for f in _verdict(sample, sample[2], tmp_path).flags}
    assert {"A2", "R8"} <= found.keys()
    assert str(found["R8"]) == "flag R8: 3 peers have a multiple; the median needs 9"


def test_a_stored_reason_closes_the_gap_flags(sample: Sample, tmp_path: Path) -> None:
    store, row, *_ = sample
    source = json.loads(row["detail_json"])["source"]
    why = "The base case includes a product the estimates leave out"
    names = ("consensus:revenue", "consensus:eps", "guidance:revenue")
    told = _with(row, source={**source, "reasons": dict.fromkeys(names, why)})
    content = dcf_workbook.build(told, store, DAY).content
    report = _verdict(sample, content, tmp_path, told)
    assert report.ok and not {"R4", "A4"} & {f.id for f in report.flags}
    assert why in str(Reading(content).figures.values())


# --- a model without business drivers ----------------------------------------------------------


def _other(
    path: Path, inputs: dict[str, Any], source: dict[str, Any] | None = None
) -> dict[str, dcf_check.Finding]:
    store = kit.store_for(path, "ACME")
    kit.evidence(store, "ACME")
    row = kit.saved(store, "ACME", "fcff", inputs, source=source)
    (file := path / "acme.xlsx").write_bytes(dcf_workbook.build(row, store, DAY).content)
    return {f.id: f for f in dcf_check.check(store, row, file).findings}


def test_cases_out_of_order_flag_a_model_with_shifted_cases(tmp_path: Path) -> None:
    """The steps of its cases can offset; only a driver model states each case by itself."""
    crossed = {f"bear:{k}": -v for k, v in dcf.BEAR_SEED.items()}
    found = _other(tmp_path, {**synthetic.FCFF, **crossed})
    assert found["R12"].severity == "flag" and "F10" not in found
    assert not [f for f in found.values() if f.severity == "block"]


def test_a_doubtful_stock_compensation_basis_flags(tmp_path: Path) -> None:
    said = "near_op_margin 12.0% is not clear of the GAAP operating margin 20.0%"
    found = _other(tmp_path, synthetic.FCFF, {"sbc_check": [said]})
    assert found["A8"].severity == "flag"


def test_the_levers_of_a_shifted_model_are_ranked(tmp_path: Path) -> None:
    got = dcf_readiness.judgments("fcff", synthetic.FCFF)
    effects = [abs(j.effect) for j in got]
    assert effects and effects == sorted(effects, reverse=True)
    start = dcf.value_of("fcff", synthetic.FCFF)
    (exit_,) = [j for j in got if j.key == "exit_multiple"]
    moved = [
        dcf.value_of(
            "fcff", {**synthetic.FCFF, "exit_multiple": synthetic.FCFF["exit_multiple"] + d}
        )
        for d in (-2.0, 2.0)
    ]
    assert start is not None and None not in moved
    assert abs(exit_.effect) == pytest.approx(max(abs(cast(float, m) - start) for m in moved))


# --- the verb and the directive ----------------------------------------------------------------


def test_the_verb_prints_the_findings_and_fails_on_a_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    row = kit.saved(store, "NOW", ENGINE, DOLLARS)
    good, bad = tmp_path / "good.xlsx", tmp_path / "bad.xlsx"
    dcf_workbook.write(row, good, store)
    bad.write_bytes(kit.changed(good.read_bytes(), work=_reorder))
    store.close()
    verb = ["dcf", "check", "--db", str(tmp_path / "k.db"), "--ticker", "NOW"]
    assert cli.main(verb) == 0
    assert "NOW: 0 blocks" in capsys.readouterr().out
    assert cli.main([*verb, "--path", str(good)]) == 0
    capsys.readouterr()
    assert cli.main([*verb, "--path", str(bad)]) == 1
    said = capsys.readouterr().out
    assert "block S1: The tabs are" in said and "NOW: 1 blocks" in said


def test_the_directive_states_the_limits_the_code_uses() -> None:
    policy = (ROOT / "directives" / "dcf_valuation.md").read_text()
    modules: dict[str, Any] = {
        "dcf": dcf,
        "dcf_check": dcf_check,
        "dcf_readiness": dcf_readiness,
        "dcf_terminal": dcf_terminal,
    }
    rows = re.findall(r"^\| `(\w+)\.(\w+)(?:\.(\w+))?` \| ([^|]+) \|", policy, re.MULTILINE)
    assert len(rows) > 10
    for module, name, part, stated in rows:
        held = getattr(modules[module], name)
        held = held[part] if part else held
        want = tuple(float(v) for v in stated.split(","))
        assert (held if isinstance(held, tuple) else (held,)) == want, name
    days = {part for _, name, part, _ in rows if name == "FRESH_DAYS"}
    assert days == dcf_readiness.FRESH_DAYS.keys()

    listed = policy.partition("Approved functions:")[2].partition("\n\n")[0]
    assert set(re.findall(r"`(\w+)`", listed)) == dcf_check.APPROVED
    assert all(f"`{tab}`" in policy for tab in TABS)
