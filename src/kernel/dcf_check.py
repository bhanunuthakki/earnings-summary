"""``dcf_check``: the deterministic gate on a five-tab DCF workbook (``directives/dcf_valuation.md``).

``check`` reads the saved file, the run it came from and the store. A **block** says the file is
wrong: it must not reach the owner. A **flag** says the file is right and the owner must know
something. Each finding names its test, the cells and one plain sentence. Nothing is recalculated
here: the figures are the saved ones, and the recalculation tests prove those in another engine.
"""

from __future__ import annotations

import datetime as dt
import graphlib
import json
import re
import sqlite3
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from io import BytesIO
from pathlib import Path
from typing import Any, cast

from openpyxl.utils import get_column_letter

from kernel import (
    dcf,
    dcf_drivers,
    dcf_history,
    dcf_readiness,
    valuation,
)
from kernel.dcf_book import (
    BLACK,
    BLUE,
    FIRST_ROW,
    GREEN,
    GREY,
    HEAD_ROW,
    INPUT,
    MISSING,
    TABS,
)
from kernel.dcf_draft import CASE_COL, HISTORY_NOTES, MODEL_NOTES, VALUATION_NOTES, year_col
from kernel.dcf_history import COSTS, FLOWS, INCOME, LAST_YEAR, QUARTERS
from kernel.dcf_reading import (
    Cell,
    Line,
    Reading,
    bare,
    colour,
    fill,
    is_formula,
    is_number,
    shown,
    unlinked,
)
from kernel.dcf_tabs_driver import LINES, lines_of
from kernel.dcf_workbook import BRIDGE, RESULT_LABEL, SELECTOR_CELL
from kernel.store import KernelStore

APPROVED = frozenset(
    {"ABS", "AND", "AVERAGE", "CHOOSE", "IF", "LEFT", "MAX", "MEDIAN", "MIN", "SUM"}
    | {"SUMPRODUCT", "TEXT", "VALUE"}
)
ROW_HEIGHTS = (19.5, 20.0)  # Google Sheets rounds 20 points down
CLOSE = 1e-6  # how far a saved figure may be from the run's own, as a share of it
WHOLE = 0.5  # how far sums of rounded reported millions may be apart
PRICE_ROOM = 0.01  # how far the price of a run may be from the row it cites
RATE_ROOM_BPS = 10  # the same for its Treasury yield, in basis points
_V, _M, _H = "Valuation", "Model", "Historicals"
_NOTES = {_M: MODEL_NOTES, _V: VALUATION_NOTES, _H: HISTORY_NOTES}
_VALUE = ("4. Value per share", "From cash flow to value")
_REVERSE = "Reverse check of the terminal value"
_CASES = tuple(CASE_COL)
_MARKET = {  # a market input: the labels of its cell and of the row that cites its source
    "price": ("Price per share (US$)", "Price in the run"),
    "risk_free_rate": ("Treasury yield",),
}

Found = Iterator[tuple[Iterable[Cell], str]]


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str  # block or flag
    cells: tuple[str, ...]
    words: str

    def __str__(self) -> str:
        where = ", ".join(self.cells[:4]) + (
            f" and {n} more" if (n := len(self.cells) - 4) > 0 else ""
        )
        return f"{self.severity} {self.id}: {self.words}" + (f" ({where})" if where else "")


@dataclass(frozen=True)
class Report:
    findings: tuple[Finding, ...]

    @property
    def blocks(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "block"]

    @property
    def flags(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "flag"]

    @property
    def ok(self) -> bool:
        return not self.blocks


@dataclass
class _Subject:
    """The file with the run and the store behind it."""

    store: KernelStore
    row: sqlite3.Row
    read: Reading
    on: str
    detail: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        self.detail = cast(dict[str, Any], json.loads(self.row["detail_json"] or "{}"))

    @property
    def ticker(self) -> str:
        return str(self.row["ticker"])

    @property
    def engine(self) -> str:
        return str(self.detail["engine"])

    @property
    def inputs(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.detail.get("inputs") or {})

    @property
    def source(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.detail.get("source") or {})

    @cached_property
    def values(self) -> dict[str, Cell]:
        """The value per share cell of each case."""
        found = self.read.find(_V, *_VALUE, RESULT_LABEL)
        return {c: (_V, found[0].number, n) for c, n in CASE_COL.items()} if found else {}

    @cached_property
    def behind(self) -> set[Cell]:
        return self.read.ancestors(*self.values.values())

    def rows(self, tab: str, heading: str) -> list[Line]:
        return self.read.under(tab, heading)

    def case(self, case: str) -> dict[str, dict[int, float]]:
        """The yearly figures of one case by the engine's name of the line; ``n/a`` is left out."""
        names = {words: label for label, (words, _) in self.lines.items()}
        out: dict[str, dict[int, float]] = {}
        for x in self.rows(_M, f"{case.title()} case"):
            held = {y: self.read.figure(x, year_col(y)) for y in range(1, dcf_drivers.YEARS + 1)}
            if x.label in names:
                out[names[x.label]] = {y: float(v) for y, v in held.items() if is_number(v)}
        return out

    @cached_property
    def lines(self) -> dict[str, tuple[str, str]]:
        """The yearly lines a driver run has, with the words they show as."""
        return lines_of(self.ticker, self.engine, self.inputs) if self.is_driver else {}

    @cached_property
    def by_case(self) -> dict[str, dict[str, dict[int, float]]]:
        return {c: self.case(c) for c in _CASES}

    @property
    def is_driver(self) -> bool:
        return self.engine in dcf_drivers.ENGINES


def _apart(a: float, b: float) -> bool:
    return abs(a - b) > CLOSE * max(1.0, abs(a), abs(b))


def _figures(read: Reading) -> Iterator[tuple[Cell, Any, Any]]:
    """Each content cell of a planned row: its place, what is typed and the styled cell. Labels,
    headings and notes are left out."""
    kinds = {(x.tab, x.number): x.kind for x in read.lines}
    for (tab, row, col), value in read.typed.items():
        last = _NOTES.get(tab, 3)
        inside = tab in TABS and tab != "Color Code" and 1 < col < last
        if inside and (row == HEAD_ROW - 1 or kinds.get((tab, row)) == "line"):
            yield (tab, row, col), value, read.book[tab].cell(row, col)


def _styled(ws: Any) -> Iterator[tuple[Cell, Any]]:
    for row in ws.iter_rows():
        for c in row:
            yield (str(ws.title), int(c.row), int(c.column)), c


def _words(read: Reading) -> Iterator[tuple[Cell, str]]:
    """Every text of the workbook, also the words inside formulas."""
    for cell, value in read.typed.items():
        if is_formula(value):
            for part in re.findall(r'"([^"]*)"', value):
                yield cell, part
        elif isinstance(value, str):
            yield cell, value


# --- presentation ----------------------------------------------------------------------------


def _tabs(s: _Subject) -> Found:
    held = [ws.title for ws in s.read.book.worksheets]
    if tuple(held) != TABS or len(s.read.book.sheetnames) != len(TABS):
        yield (
            (),
            f"The tabs are {', '.join(s.read.book.sheetnames)}; they must be {', '.join(TABS)}",
        )
    hidden = [ws.title for ws in s.read.book.worksheets if ws.sheet_state != "visible"]
    if hidden:
        yield (), f"Hidden tabs: {', '.join(hidden)}"


_PARTS = ("xl/charts/", "xl/media/", "xl/externalLinks/", "xl/vbaProject", "xl/comments")


def _plain(s: _Subject) -> Found:
    with zipfile.ZipFile(BytesIO(s.read.body)) as z:
        parts = [n for n in z.namelist() if any(p in n for p in _PARTS)]
        parts += [  # a Google export has an empty drawing for every tab
            n for n in z.namelist() if "xl/drawings/" in n and b"Anchor" in z.read(n)
        ]
    if parts:
        yield (), f"The file has charts, images, comments, macros or outside links: {parts[0]}"
    if s.read.book.defined_names:
        yield (), f"The file has defined names: {', '.join(s.read.book.defined_names)}"
    for ws in s.read.book.worksheets:
        if ws.merged_cells.ranges:
            yield (), f"{ws.title} has merged cells"
        if len(ws.conditional_formatting):
            yield (), f"{ws.title} has conditional formats"
        if any(x.hidden for x in (*ws.row_dimensions.values(), *ws.column_dimensions.values())):
            yield (), f"{ws.title} has hidden rows or columns"
        wrapped = [cell for cell, c in _styled(ws) if c.alignment.wrap_text]
        if wrapped:
            yield wrapped, f"{ws.title} has wrapped cells"


def _frozen(s: _Subject) -> Found:
    for ws in s.read.book.worksheets:
        if ws.freeze_panes is not None:
            yield (), f"{ws.title} has frozen panes"


def _heights(s: _Subject) -> Found:
    low, high = ROW_HEIGHTS
    uneven = sorted(
        {
            (tab, row, 1)
            for tab, row, _ in s.read.typed
            if not low <= (s.read.book[tab].row_dimensions[row].height or 0) <= high
        }
    )
    if uneven:
        yield uneven, f"{len(uneven)} rows are not {high:g} points high"


def _legend(s: _Subject) -> Found:
    if "Color Code" not in s.read.book.sheetnames:
        return
    legend = s.read.book["Color Code"]
    named = [
        legend.cell(n, 1)
        for n in range(FIRST_ROW, legend.max_row + 1)
        if s.read.typed.get(("Color Code", n, 1)) and s.read.typed.get(("Color Code", n, 2))
    ]
    fills, fonts = {fill(c) for c in named}, {colour(c.font.color) or BLACK for c in named}
    used: dict[str, Cell] = {}
    for ws in s.read.book.worksheets:
        for cell, c in _styled(ws):
            if (shade := fill(c)) and shade not in fills:
                used.setdefault(shade, cell)
    for shade, cell in used.items():
        yield [cell], f"The fill {shade} is not in Color Code"
    seen: dict[str, Cell] = {}
    for cell, _, c in _figures(s.read):
        ink = colour(c.font.color) or BLACK
        if ink not in fonts:
            seen.setdefault(ink, cell)
    for ink, cell in seen.items():
        yield [cell], f"The font colour {ink} is not in Color Code"


_INKS = {BLUE: "blue", BLACK: "black", GREEN: "green", GREY: "grey"}


def _ink(value: Any, shade: str | None) -> str | None:
    if value == MISSING:
        return GREY
    if is_formula(value):
        return GREEN if "!" in value else BLACK
    if is_number(value) or isinstance(value, dt.date) or shade == INPUT:
        return BLUE
    return None


def _inks(s: _Subject) -> Found:
    wrong: dict[str, list[Cell]] = {}
    for cell, value, c in _figures(s.read):
        want = _ink(value, fill(c))
        if value == MISSING and fill(c) == INPUT:
            continue  # an input the run does not state yet
        if want and (colour(c.font.color) or BLACK) != want:
            wrong.setdefault(want, []).append(cell)
        elif value == MISSING and c.alignment.horizontal != "right":
            wrong.setdefault("right", []).append(cell)
    for want, cells in wrong.items():
        if want == "right":
            yield cells, "A missing figure is not aligned right"
        else:
            yield cells, f"{len(cells)} cells must have a {_INKS[want]} font"


def _yellow(s: _Subject) -> Found:
    ends = [(_V, r, c) for _, r, c in s.values.values() for c in range(2, 7)][:5]
    for x in s.read.lines:
        if x.kind == "line" and (
            x.section.startswith("5. Return if you buy")
            or x.label == LINES["owner_fcf_per_share"][0]
        ):
            ends += [(x.tab, x.number, c) for c in range(2, _NOTES.get(x.tab, 2))]
    feeds = s.read.ancestors(*ends) if s.is_driver else s.read.ancestors(*ends[:5])
    for cell, value, c in _figures(s.read):
        if fill(c) != INPUT or value == MISSING or shown(cell) == f"{_V}!{SELECTOR_CELL}":
            continue
        if cell[0] not in (_M, _V):
            yield [cell], "A yellow cell stands outside Model and Valuation"
        elif is_formula(value):
            yield [cell], "A yellow cell holds a formula, not an input"
        elif cell not in feeds:
            yield [cell], "A yellow cell changes no value and no return; a cross-check is cream"


# Widths of Arial letters in thousandths of the font size; every other letter counts as 556.
_WIDTHS = {
    **dict.fromkeys("ijl'", 222),
    **dict.fromkeys(" ftI.,:;/!()[]\\-|r", 300),
    **dict.fromkeys('kcsvxyzJ"*', 500),
    **dict.fromkeys("ABEFKPSTVXYZ&", 667),
    **dict.fromkeys("CDHNRUwGOQ", 750),
    **dict.fromkeys("mMW%@", 889),
}


def text_width(text: str, size: float = 10.0, *, bold: bool = False) -> float:
    """The width of a text in Arial, in pixels."""
    units = sum(_WIDTHS.get(c, 556) for c in text)
    return units / 1000 * size * 96 / 72 * (1.06 if bold else 1.0)


def _clipped(s: _Subject) -> Found:
    """A text runs over the empty cells to its right and is cut at the first one in use."""
    cut: list[Cell] = []
    for (tab, row, col), value in s.read.figures.items():
        if not isinstance(value, str) or value == MISSING or row < HEAD_ROW:
            continue
        ws, room, at = s.read.book[tab], 0.0, col
        while at == col or (tab, row, at) not in s.read.typed:
            if at > ws.max_column:
                break
            room += (ws.column_dimensions[get_column_letter(at)].width or 8.43) * 7 + 5
            at += 1
        font = cast(Any, ws.cell(row, col).font)
        ends = at <= ws.max_column or col == ws.max_column
        if ends and text_width(value, font.size or 10.0, bold=bool(font.bold)) > room:
            cut.append((tab, row, col))
    if cut:
        yield cut, f"{len(cut)} texts can be cut off at the column edge"


_NO_FIGURE = frozenset({"-", "--", "\u2013", "\u2014", "na", "#n/a", "tbd", "?"})


def _zeros(s: _Subject) -> Found:
    lines = {(x.tab, x.number): x for x in s.read.lines}
    for cell, value, _ in _figures(s.read):
        if isinstance(value, str) and value != MISSING and value.strip().lower() in _NO_FIGURE:
            yield [cell], f"A missing figure must say {MISSING}, not {value!r}"
        line = lines.get(cell[:2])
        zero = is_number(value) and value == 0 and cell[0] in _NOTES
        if zero and line and not s.read.note(line):
            yield [cell], "A typed 0 needs a source or a reason in its note"


_LOOSE = re.compile(
    r"\.(?:py|json|md|xlsx|csv)\b|\bscratch\b|\bas (?:you )?(?:asked|requested)\b|\bper your\b"
    r"|\bkernel \w|\bopenpyxl\b|\b(?:claude|gemini|chatgpt|codex)\b|\bTODO\b|\bprompt\b",
    re.IGNORECASE,
)


def _loose(s: _Subject) -> Found:
    found = {cell: text for cell, text in _words(s.read) if _LOOSE.search(text)}
    if found:
        yield found, "A text has chat wording or a file, script or tool name"


_CITED = re.compile(r"\[[a-z]+:[^\]]*\]")
_NOT_A_FIGURE = re.compile(
    r"allowed -?[\d.]+ to -?[\d.]+ \w+|\d{4}-\d{2}-\d{2}|\b(?:FY|Q)\s?\d+|\b(?:19|20)\d{2}\b"
    r"|\b[\d,]+ (?:random trials|dates|are needed|days?|years?|quarters?|months?)\b|\bsection \d+"
)
_FIGURE = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?%?")


def _unmatched(s: _Subject) -> Found:
    """A note without a citation that states a figure no cell shows. The change section tells what
    an earlier run held, so its figures are of no cell."""
    held = {round(abs(float(v)), 6) for v in s.read.figures.values() if is_number(v)}
    odd: dict[Cell, str] = {}
    for x in s.read.lines:
        note = s.read.note(x) if x.kind == "line" and x.tab in _NOTES else ""
        if not note or _CITED.search(note) or x.section.startswith("11."):
            continue
        for text in _FIGURE.findall(_NOT_A_FIGURE.sub("", note)):
            digits = text.rstrip("%").replace(",", "").lstrip("-")
            places = len(digits.partition(".")[2])
            value = float(digits)
            scale = 100 if text.endswith("%") else 1
            if value > 12 and not any(round(v * scale, places) == value for v in held):
                odd[x.tab, x.number, _NOTES[x.tab]] = text
    if odd:
        figures = ", ".join(dict.fromkeys(odd.values()))
        yield odd, f"Notes state figures that no cell shows: {figures}"


# --- formulas --------------------------------------------------------------------------------


def _functions(s: _Subject) -> Found:
    odd: dict[str, list[Cell]] = {}
    for cell in s.read.graph:
        for name in re.findall(r"([A-Za-z_][A-Za-z0-9_.]*)\(", bare(s.read.typed[cell])):
            if name.upper() not in APPROVED:
                odd.setdefault(name.upper(), []).append(cell)
    for name, cells in odd.items():
        yield cells, f"The function {name} is not on the approved list"


def _loops(s: _Subject) -> Found:
    try:
        graphlib.TopologicalSorter(s.read.graph).prepare()
    except graphlib.CycleError as e:
        yield cast(Sequence[Cell], e.args[1]), "The formulas refer to each other in a loop"


def _broken(s: _Subject) -> Found:
    faults: dict[str, list[Cell]] = {}
    for cell, links in s.read.graph.items():
        held = s.read.figures.get(cell)
        if held is None:
            faults.setdefault("A formula has no saved figure", []).append(cell)
        elif isinstance(held, str) and held.startswith("#"):
            faults.setdefault(f"A formula gives the error {held}", []).append(cell)
        if any(x not in s.read.typed for x in links):
            faults.setdefault("A formula reads an empty cell", []).append(cell)
    for words, cells in faults.items():
        yield cells, words


def _typed_in(s: _Subject) -> Found:
    """A small count or a half is arithmetic; any other number in a formula is an assumption."""
    found: dict[Cell, str] = {}
    for cell in s.read.graph:
        for text in re.findall(r"(?<![\w.])\d+(?:\.\d+)?%?", unlinked(s.read.typed[cell])):
            value = float(text.rstrip("%")) / (100 if text.endswith("%") else 1)
            if not (value == 365 or (value <= 12 and value * 2 == int(value * 2))):
                found[cell] = text
    if found:
        numbers = ", ".join(sorted(set(found.values())))
        yield found, f"A formula has a typed number, {numbers}, that must be an input cell"


_SAME_ENGINE = "today's engine gives the run's value, so an input has no cell or another figure"


def _agrees(s: _Subject) -> Found:
    if not s.values:
        yield (), f"The row {RESULT_LABEL!r} is not in section 4 of Valuation"
    for case, want in dcf_readiness.cases(s.row).items():
        if (cell := s.values.get(case)) is None or want is None:
            continue
        got = s.read.figures.get(cell)
        if not is_number(got) or _apart(float(got), want):
            drift = dcf.engine_drift(s.row)
            why = f"the workbook does not follow the run: {_SAME_ENGINE}"
            why = why if drift is None else str(drift["why"])
            shows = f"{got:.2f}" if is_number(got) else "not a number"
            yield [cell], f"The {case} value is {shows}, but the run's is {want:.2f}; {why}"


def _leaks(s: _Subject) -> Found:
    """Peers, consensus, guidance, measures and the reverse check only test the value."""
    lines = {(x.tab, x.number): x for x in s.read.lines}
    leaks: list[Cell] = []
    for cell in s.behind:
        x = lines.get(cell[:2])
        number = re.match(r"(\d+)\.", x.section) if x else None
        late = x is not None and x.tab == _V and number is not None and 6 <= int(number[1]) <= 11
        if cell[0] == _H or late or (x is not None and x.heading == _REVERSE):
            leaks.append(cell)
    if leaks:
        yield sorted(leaks), "A cross-check feeds the value per share"


def _steady(s: _Subject) -> Found:
    if any(shown(c) == f"{_V}!{SELECTOR_CELL}" for c in s.behind):
        yield s.values.values(), "The scenario choice moves the value of a case"


def _rising(s: _Subject) -> bool:
    held = [v for v in (s.read.figures.get(c) for c in s.values.values()) if is_number(v)]
    return len(held) < len(CASE_COL) or held[0] < held[1] < held[2]


def _ordered(s: _Subject) -> Found:
    if s.is_driver and not _rising(s):
        yield s.values.values(), "The bear, base and bull values are not in rising order"


def _crossing(s: _Subject) -> Found:
    """Another model type moves its base by fixed steps, which can cross in a correct file."""
    if not s.is_driver and not _rising(s):
        yield s.values.values(), "The case steps of this run do not give rising values"


# --- accounting ------------------------------------------------------------------------------


def _case_cell(s: _Subject, case: str, label: str, year: int) -> Cell:
    (x,) = [x for x in s.rows(_M, f"{case.title()} case") if x.label == s.lines[label][0]][:1]
    return _M, x.number, year_col(year)


def _charged_once(s: _Subject) -> Found:
    """From the figures of each case: stock compensation is a cost of GAAP operating income and
    does not come back in the cash flow."""
    if not s.is_driver:
        return
    for case, lines in s.by_case.items():

        def at(label: str, y: int, lines: Mapping[str, dict[int, float]] = lines) -> float:
            return lines.get(label, {}).get(y, 0.0)

        for y in lines.get("revenue", {}):
            room = CLOSE * max(1.0, at("revenue", y))
            costs = sum(at(k, y) for k in ("sbc_cost", "one_offs", "amortization"))
            left = at("non_gaap_operating_income", y) - costs - at("gaap_operating_income", y)
            if abs(left) > room:
                cell = _case_cell(s, case, "gaap_operating_income", y)
                yield [cell], "GAAP operating income does not carry stock compensation once"
            cash = at("gaap_operating_income", y) - at("cash_tax", y) + at("depreciation", y)
            cash += at("amortization", y) + at("working_capital", y) - at("capital_expenditure", y)
            if abs(cash - at("owner_unlevered_fcf", y)) > room:
                cell = _case_cell(s, case, "owner_unlevered_fcf", y)
                yield [cell], "Owner free cash flow adds back a cost it must keep"


def _twice(s: _Subject) -> Found:
    for words in cast(list[str], s.source.get("sbc_check") or []) if not s.is_driver else ():
        yield (), words[:1].upper() + words[1:]


def _paper(s: _Subject) -> Found:
    if "total_debt_m" in s.inputs and (
        words := dcf.debt_check(s.store, s.ticker, s.inputs, str(s.row["observed_on"])[:10])
    ):
        yield (), words[:1].upper() + words[1:]


def _funding(s: _Subject) -> Found:
    if s.is_driver and (
        words := dcf.funding_check(s.store, s.ticker, s.inputs, str(s.row["observed_on"])[:10])
    ):
        yield (), words[:1].upper() + words[1:]


def _leases(s: _Subject) -> Found:
    if {"total_debt_m", "financial_debt"} & set(s.inputs) and (
        words := dcf.lease_check(
            s.store, s.ticker, s.engine, s.inputs, str(s.row["observed_on"])[:10]
        )
    ):
        yield (), words[:1].upper() + words[1:]


def _guided(s: _Subject) -> Found:
    reasons = cast(dict[str, str], s.source.get("reasons") or {})
    for x in s.rows(_V, "Company guidance for the first forecast year"):
        if s.read.figure(x, 6) == "REVIEW" and not any(k.startswith("guidance:") for k in reasons):
            yield [(_V, x.number, 6)], f"{x.label} is outside the guidance and no reason is stored"


def _flow_rows(s: _Subject) -> Iterator[tuple[Line, float, list[Any]]]:
    """Each reported flow with a figure for the last fiscal year, and its four quarters."""
    names = {i.label for i in (*INCOME, *COSTS, *FLOWS) if i.kind == "flow"}
    for x in s.read.lines:
        year = s.read.figure(x, LAST_YEAR) if x.tab == _H and x.label in names else None
        if is_number(year):
            yield x, float(year), [s.read.figure(x, QUARTERS + q) for q in range(4)]


def _fourth(s: _Subject) -> Found:
    for x, year, quarters in _flow_rows(s):
        if all(is_number(v) for v in quarters[:3]):
            last = quarters[3]
            if not is_number(last) or abs(year - sum(quarters[:3]) - last) > WHOLE:
                cell = (_H, x.number, QUARTERS + 3)
                yield [cell], f"{x.label}: the fourth quarter is not the year less nine months"


def _adds_up(s: _Subject) -> Found:
    for x, year, quarters in _flow_rows(s):
        stated = re.search(r"\b(?:break|restated)\b", s.read.note(x), re.IGNORECASE)
        whole = all(is_number(v) for v in quarters)
        if whole and not stated and abs(year - sum(quarters)) > WHOLE:
            cell = (_H, x.number, LAST_YEAR)
            yield [cell], f"{x.label}: the quarters do not add up to the year"


def _parity(s: _Subject) -> Found:
    if not s.is_driver:
        return
    for case, lines in s.by_case.items():
        shares, price = lines.get("basic_shares", {}), lines.get("buyback_price", {})
        for y, spent in lines.get("buybacks", {}).items():
            if y - 1 not in shares or y not in shares or y not in price:
                continue
            taken = (shares[y - 1] - shares[y]) * price[y]
            if abs(taken - spent) > CLOSE * max(1.0, lines["revenue"][y]):
                cell = _case_cell(s, case, "buybacks", y)
                yield [cell], "The shares bought back times their price are not the cash spent"


def _floored(s: _Subject) -> Found:
    """A case whose buybacks reach the least share count: its return per share is a limit."""
    held = float(s.inputs.get("basic_shares_m") or s.inputs.get("diluted_shares_m") or 0.0)
    floor = held * dcf_drivers.SHARE_FLOOR
    for case, lines in s.by_case.items() if s.is_driver and held else ():
        years = [y for y, v in lines.get("basic_shares", {}).items() if v <= floor * (1 + CLOSE)]
        if years:
            cell = _case_cell(s, case, "basic_shares", min(years))
            words = f"The {case} case would buy back over half of the shares; its buybacks stop"
            words += " and the rest of the cash stays in the company"
            yield [cell], f"{words}. The case's yearly return leaves out that unspent cash"


# --- readiness -------------------------------------------------------------------------------


def _fresh(s: _Subject) -> Found:
    for x in s.rows(_V, "Data freshness"):
        state = s.read.figure(x, 5)
        if state in ("STALE", "MISSING"):
            yield [(_V, x.number, 5)], f"{x.label} is {state.lower()}"


def _against_cites(s: _Subject) -> Iterator[tuple[str, list[Cell], str]]:
    """Each market input of the run that is not the figure of the row the workbook cites for it."""
    rows = dcf_readiness.cited(s.store, s.row, s.detail)
    for key, row in rows.items():
        held = s.inputs.get(key)
        if row is None or not is_number(held):
            continue
        if key == "price":
            stored = float(row["value"])
            wrong = abs(held - stored) > PRICE_ROOM * abs(stored)
            words = f"The run values the stock against a price of {held:,.2f}, but its cited row"
            words += f" [s:{row['id']}] says {stored:,.2f}"
        else:
            stored = float(row["value"]) / 100
            gap = round(abs(held - stored) * 1e4, 2)
            wrong = gap > RATE_ROOM_BPS
            words = f"The run uses a Treasury yield of {held:.2%}, but its cited row"
            words += f" [s:{row['id']}] says {stored:.2%}: {gap:.0f} basis points apart"
        if wrong:
            cells = [
                (_V, x.number, 2) for x in s.read.lines if x.tab == _V and x.label in _MARKET[key]
            ]
            yield key, cells, words


def _chosen(s: _Subject) -> dict[str, str]:
    """The market inputs the owner chose, and for what: one company, or every one through the
    shared set the run records. A price is never a choice."""
    held = cast(dict[str, Any], s.source.get("shared") or {})
    sets = {v["version"]: v["values"] for v in dcf.shared_history(s.store)} if held else {}
    out = {
        key: "all companies"
        for key, value in sets.get(held.get("version"), {}).items()
        if s.inputs.get(key) == value
    }
    out |= dict.fromkeys(dcf.owned(s.source), "this company")
    return {k: v for k, v in out.items() if k != "price"}


def _miscited(s: _Subject) -> Found:
    own = _chosen(s)
    for key, cells, words in _against_cites(s):
        if key not in own:
            yield cells, words


def _own_rate(s: _Subject) -> Found:
    """The owner can choose another rate; the conflict stays visible."""
    own = _chosen(s)
    for key, cells, words in _against_cites(s):
        if key in own:
            yield cells, f"{words}. The owner set it for {own[key]}"


def _reviewed(label: str, words: str) -> Callable[[_Subject], Found]:
    def test(s: _Subject) -> Found:
        for x in s.rows(_V, _REVERSE):
            if x.label != label:
                continue
            for case, col in CASE_COL.items():
                if s.read.figure(x, col) == "REVIEW":
                    yield [(_V, x.number, col)], f"The {case} case {words}"

    return test


def _gaps(s: _Subject) -> Found:
    reasons = cast(dict[str, str], s.source.get("reasons") or {})
    for x in s.rows(_V, "Consensus against the base case"):
        wide = [c for c in range(2, VALUATION_NOTES) if s.read.figure(x, c) == "REVIEW"]
        measure = "eps" if "earnings" in x.label else "revenue"
        if wide and f"consensus:{measure}" not in reasons:
            words = f"{x.label.partition(',')[0]} is over {dcf_readiness.CONSENSUS_GAP:.0%} from"
            yield [(_V, x.number, c) for c in wide], f"{words} consensus and no reason is stored"


def _unreviewed(s: _Subject) -> Found:
    review = dcf.review_state(s.store, s.row, s.on)
    words = {"unreviewed": "has no owner review", "cannot_judge": "has no usable price to test it"}
    if review.state in words:
        yield (), f"The value {words[review.state]}: {review.why}"


def _crossed(s: _Subject) -> Found:
    rows = {x.label: x for x in s.rows(_V, "Thesis limits a case crosses")}
    heads = {n: s.read.typed.get((_M, HEAD_ROW, year_col(n))) for n in range(1, 11)}
    for limit in dcf_readiness.thesis_limits(s.ticker, s.engine, s.inputs):
        if not limit.crossed:
            continue
        x = rows.get(limit.text)
        if x is None or s.read.figure(x, 6) != "CROSSED":
            yield (
                (),
                f"A case crosses the thesis limit {limit.text!r} and the workbook does not say so",
            )
            continue
        for case, col in (("bear", 2), ("base", 4)):
            if case not in limit.crossed:
                continue
            year, value = limit.crossed[case]
            got = s.read.figure(x, col + 1)
            if s.read.figure(x, col) != heads[year] or not is_number(got) or _apart(got, value):
                yield (
                    [(_V, x.number, col)],
                    f"The {case} crossing of {limit.text!r} is not as found",
                )


def _members(s: _Subject) -> Found:
    group = valuation.peer_set(s.ticker)
    curated, sectors = set(group["median"]), group["excluded_sectors"]
    barred = {t: k for k in sectors for t in valuation.sector_names(k)}
    members: dict[str, Cell] = {}
    for x in s.rows(_V, "Peers, price over forward earnings"):
        if x.label == "Median":
            used = {t for t, c in members.items() if is_number(s.read.figures.get(c))}
            said = dcf_readiness.members_of(s.read.note(x))
            if is_number(s.read.figure(x, 2)):
                if s.read.graph.get((_V, x.number, 2)) != set(members.values()):
                    yield [(_V, x.number, 2)], "The median does not read exactly the peer rows"
                if said != used:
                    yield [(_V, x.number, 2)], "The note on the median does not name its members"
            break
        members[x.label] = (_V, x.number, 2)
    for ticker, cell in members.items():
        if ticker in barred:
            yield [cell], f"{ticker} is in the excluded sector {barred[ticker]}"
        elif ticker not in curated:
            yield [cell], f"{ticker} is not in the curated peer list"


def _few(s: _Subject) -> Found:
    held, _ = dcf_readiness.peers(s.store, s.ticker, s.on)
    usable = sum(p.multiple is not None for p in held)
    if usable < dcf_readiness.MIN_PEERS:
        yield (), f"{usable} peers have a multiple; the median needs {dcf_readiness.MIN_PEERS}"


def _judged(s: _Subject) -> Found:
    ranked = dcf_readiness.judgments(s.engine, s.inputs)
    if not ranked:
        return
    rows = {x.label: x for x in s.rows(_V, "Rests on judgment, largest first")}
    first = ranked[0]
    x = rows.get(first.label)
    if x is None:
        yield (), f"The largest judgment, {first.label!r}, is not in the list"
        return
    got = s.read.figure(x, 2)
    if not is_number(got) or _apart(got, first.effect):
        yield [(_V, x.number, 2)], f"{first.label} is worth {first.effect:.2f} a share, not {got}"
    if next(iter(rows)) != first.label:
        yield [(_V, x.number, 1)], f"{first.label} is the largest judgment and is not first"


def _steps(s: _Subject) -> Found:
    rows = s.rows(_V, BRIDGE)
    held = [(x, s.read.figure(x, 2)) for x in rows]
    if not held:
        return
    if not all(is_number(v) for _, v in held):
        yield [(_V, x.number, 2) for x, v in held if not is_number(v)], "A step has no figure"
        return
    start, *steps, end = [float(v) for _, v in held]
    if _apart(start + sum(steps), end):
        words = f"The steps leave {end - start - sum(steps):.4f} a share without a cause"
        yield [(_V, held[-1][0].number, 2)], words
    if _apart(end, float(s.row["value"])):
        yield [(_V, held[-1][0].number, 2)], "The steps do not end at the value of this run"


def _kept(s: _Subject) -> Found:
    last: dict[str, Any] = {}
    for x in cast(list[dict[str, Any]], s.source.get("overrides") or []):
        last[str(x["key"])] = x["to"]
    for key, value in last.items():
        if s.inputs.get(key) != value:
            words = f"The owner set {key} to {value} and the run has {s.inputs.get(key)}"
            yield (), words


# --- the gate --------------------------------------------------------------------------------

CHECKS: tuple[tuple[str, str, Callable[[_Subject], Found]], ...] = (
    ("S1", "block", _tabs),
    ("S2", "block", _plain),
    ("S3", "block", _frozen),
    ("S4", "block", _heights),
    ("S5", "block", _legend),
    ("S6", "block", _inks),
    ("S7", "block", _yellow),
    ("S8", "flag", _clipped),
    ("S9", "block", _zeros),
    ("S10", "flag", _loose),
    ("S11", "flag", _unmatched),
    ("F1", "block", _functions),
    ("F2", "block", _loops),
    ("F3", "block", _broken),
    ("F4", "block", _typed_in),
    ("F5", "block", _agrees),
    ("F6", "block", _leaks),
    ("F9", "block", _steady),
    ("F10", "block", _ordered),
    ("A1", "block", _charged_once),
    ("A2", "flag", _paper),
    ("A3", "block", _leases),
    ("A4", "flag", _guided),
    ("A5", "block", _fourth),
    ("A6", "block", _adds_up),
    ("A7", "block", _parity),
    ("A8", "flag", _twice),
    ("A9", "flag", _floored),
    ("A10", "flag", _funding),
    ("R1", "flag", _fresh),
    ("R2", "flag", _reviewed("Implied growth test", "implies growth above the Treasury yield")),
    ("R3", "flag", _reviewed("Fade range test", "ends at a multiple outside the fade range")),
    ("R4", "flag", _gaps),
    ("R5", "flag", _unreviewed),
    ("R6", "block", _crossed),
    ("R7", "block", _members),
    ("R8", "flag", _few),
    ("R9", "block", _judged),
    ("R10", "block", _steps),
    ("R11", "block", _kept),
    ("R12", "flag", _crossing),
    ("R13", "block", _miscited),
    ("R14", "flag", _own_rate),
    ("R15", "flag", _reviewed("New capital test", "adds capital that earns under the return used")),
)


def check(store: KernelStore, row: sqlite3.Row, path: Path, *, on: str | None = None) -> Report:
    """Every finding on the workbook at ``path``, made from the stored run ``row``. The ages are
    those on the date the workbook gives, unless ``on`` says another."""
    read = Reading(path)
    found = read.find(_V, "9. Tests and open points", "Data freshness", "Date of this check")
    made = read.figure(found[0], 2) if found else None
    day = made.date().isoformat() if isinstance(made, dt.datetime) else str(row["observed_on"])[:10]
    subject = _Subject(store, row, read, on or day)
    return Report(
        tuple(
            Finding(name, severity, tuple(shown(c) for c in cells), words)
            for name, severity, test in CHECKS
            for cells, words in test(subject)
        )
    )


# --- run-native gate (9 lean checks: M1-M4 math, E1-E2 evidence, W1-W3 warnings) ------------

STALE_BRIEF_GAP = 0.05  # >5% gap between a brief's cited [s:id] DCF value and the current run
_FACT_CITE = re.compile(r"^\[f:(\d+)\]$")
_PASSAGE_CITE = re.compile(r"^\[p:(\d+)\]$")
_BRIEF_KINDS = ("post_earnings_readout", "pre_earnings_brief", "research_memo")


def _scenario_value(scenarios: Mapping[str, Any], case: str) -> float | None:
    entry = scenarios.get(case)
    if isinstance(entry, Mapping):
        val = cast(Mapping[str, Any], entry).get("value_per_share")
        return float(val) if is_number(val) else None
    return float(entry) if is_number(entry) else None


def _check_bridge(
    engine: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    scenarios: Mapping[str, Any],
    source: Mapping[str, Any],
    stored_value: float,
) -> list[Finding]:
    """M1: value bridge adds up, case order holds, and owner overrides are preserved."""
    findings: list[Finding] = []
    vps = outputs.get("value_per_share")
    if is_number(vps) and _apart(float(vps), stored_value):
        findings.append(
            Finding(
                "M1",
                "block",
                ("run:outputs:value_per_share",),
                f"Stored value {stored_value:.2f} disagrees with outputs.value_per_share {float(vps):.2f}",
            )
        )
    pv_flows = outputs.get("pv_flows_m")
    pv_term = outputs.get("pv_terminal_m")
    op_val = outputs.get("operating_value_m")
    eq_val = outputs.get("equity_value_m")
    if (
        is_number(pv_flows)
        and is_number(pv_term)
        and is_number(op_val)
        and _apart(float(pv_flows) + float(pv_term), float(op_val))
    ):
        findings.append(
            Finding(
                "M1",
                "block",
                ("run:outputs:operating_value_m",),
                "PV of flows plus PV of terminal value does not equal operating value",
            )
        )
    if is_number(op_val) and is_number(eq_val) and is_number(inputs.get("cash_m")):
        cash = float(inputs["cash_m"])
        strategic = float(inputs.get("strategic_investments_m") or 0.0)
        debt = float(inputs.get("total_debt_m") or 0.0)
        if _apart(float(op_val) + cash + strategic - debt, float(eq_val)):
            findings.append(
                Finding(
                    "M1",
                    "block",
                    ("run:outputs:equity_value_m",),
                    "Operating value plus net cash does not equal equity value",
                )
            )
    if is_number(eq_val) and is_number(vps) and is_number(inputs.get("diluted_shares_m")):
        traded = float(inputs.get("adr_ratio") or 1.0) * float(inputs.get("fx_to_usd") or 1.0)
        expected = float(eq_val) / float(inputs["diluted_shares_m"]) * traded
        if _apart(expected, float(vps)):
            findings.append(
                Finding(
                    "M1",
                    "block",
                    ("run:outputs:value_per_share",),
                    "Equity value divided by diluted shares does not equal value per share",
                )
            )
    if engine in dcf_drivers.ENGINES:
        vals = [_scenario_value(scenarios, c) for c in _CASES]
        if all(v is not None for v in vals):
            bear, base, bull = (cast(float, v) for v in vals)
            if not (bear <= base <= bull):
                findings.append(
                    Finding(
                        "M1",
                        "block",
                        ("run:scenarios",),
                        f"Cases do not rise in order: bear {bear:.2f}, base {base:.2f}, bull {bull:.2f}",
                    )
                )
    last_override: dict[str, Any] = {}
    for entry in cast(list[dict[str, Any]], source.get("overrides") or []):
        last_override[str(entry["key"])] = entry["to"]
    for key, val in last_override.items():
        if inputs.get(key) != val:
            findings.append(
                Finding(
                    "M1",
                    "block",
                    (f"run:inputs:{key}",),
                    f"Owner override {key}={val} was lost (run has {inputs.get(key)})",
                )
            )
    return findings


def _check_wacc_and_exit(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[Finding]:
    """M2: WACC/Ke match inputs, and any stored Exit IRR solves its own dated cash flows."""
    if engine not in dcf_drivers.ENGINES:
        return []
    findings: list[Finding] = []
    if is_number(outputs.get("wacc")):
        want_wacc = float(dcf_drivers.driver_wacc(inputs))
        if _apart(want_wacc, float(outputs["wacc"])):
            findings.append(
                Finding(
                    "M2",
                    "block",
                    ("run:outputs:wacc",),
                    f"WACC {float(outputs['wacc']):.4%} does not match inputs ({want_wacc:.4%})",
                )
            )
    if is_number(outputs.get("cost_of_equity")):
        want_ke = float(dcf_drivers.cost_of_equity(inputs))
        if _apart(want_ke, float(outputs["cost_of_equity"])):
            findings.append(
                Finding(
                    "M2",
                    "block",
                    ("run:outputs:cost_of_equity",),
                    f"Cost of equity {float(outputs['cost_of_equity']):.4%} disagrees with inputs",
                )
            )
    exit_data = outputs.get("exit")
    if isinstance(exit_data, dict):
        traded = float(inputs.get("adr_ratio") or 1.0) * float(inputs.get("fx_to_usd") or 1.0)
        want_purchase = -(float(inputs["price"]) / traded) * float(inputs["diluted_shares_m"])
        for case, horizons in cast(dict[str, Any], exit_data).items():
            if not isinstance(horizons, dict):
                continue
            for h_key, entry in cast(dict[str, Any], horizons).items():
                if not isinstance(entry, dict):
                    continue
                item = cast(dict[str, Any], entry)
                addr = (f"run:exit:{case}:{h_key}",)
                irr = item.get("irr")
                flows = cast(list[list[float]], item.get("flows") or [])
                if irr is None:
                    if not item.get("irr_reason"):
                        findings.append(
                            Finding(
                                "M2",
                                "block",
                                addr,
                                f"Exit {case} year {h_key} has null IRR with no irr_reason",
                            )
                        )
                elif is_number(irr):
                    if not flows:
                        findings.append(
                            Finding(
                                "M2",
                                "block",
                                addr,
                                f"Exit {case} year {h_key} has an IRR without dated flows",
                            )
                        )
                    else:
                        first_t, first_a = float(flows[0][0]), float(flows[0][1])
                        if abs(first_t) > 1e-4 or _apart(first_a, want_purchase):
                            findings.append(
                                Finding(
                                    "M2",
                                    "block",
                                    addr,
                                    f"Exit {case} year {h_key} purchase flow disagrees with price times shares",
                                )
                            )
                        purchase = abs(first_a)
                        residual = sum(float(a) / (1.0 + float(irr)) ** float(t) for t, a in flows)
                        if purchase > 0 and abs(residual) > 1e-4 * purchase:
                            findings.append(
                                Finding(
                                    "M2",
                                    "block",
                                    addr,
                                    f"Exit {case} year {h_key} IRR does not solve its own dated flows",
                                )
                            )
    return findings


def _check_history(
    store: KernelStore,
    ticker: str,
    engine: str,
    detail: Mapping[str, Any],
) -> list[Finding]:
    """M3 (segments sum to revenue), M4 (EBIT tie-out), E1 (reported facts resolve), W1 (implied Q4)."""
    raw_hist = detail.get("history")
    if not isinstance(raw_hist, dict):
        return []
    hist = cast(dict[str, Any], raw_hist)
    columns = cast(list[str], hist.get("columns") or [])
    rows = cast(list[dict[str, Any]], hist.get("rows") or [])
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    spec = dcf_drivers.load_spec(ticker) if engine in dcf_drivers.ENGINES else None
    hist_map = dict(spec.historical_metrics) if spec is not None else {}
    findings: list[Finding] = []

    by_key: dict[str, dict[str, Any]] = {}
    cited_fact_ids: set[int] = set()
    for r in rows:
        rk = str(r.get("key") or "")
        by_key[rk] = r
        for cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values():
            for cite in cast(list[str], cell.get("cites") or []):
                if m := _FACT_CITE.fullmatch(str(cite)):
                    cited_fact_ids.add(int(m[1]))

    issuer_id = store.issuer_id(ticker)
    known_facts = {int(f["id"]): f for f in store.facts_by_id(sorted(cited_fact_ids))}

    # E1: every reported history cell resolves to an admitted filing fact of the right issuer/metric
    for r in rows:
        rk = str(r.get("key") or "")
        row_metric = r.get("metric")
        for col, cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).items():
            if cell.get("tier") != "reported":
                continue
            addr = (f"run:history:{rk}:{col}",)
            cites = cast(list[str], cell.get("cites") or [])
            if not cites:
                findings.append(
                    Finding("E1", "block", addr, "Reported history cell has no fact cite")
                )
                continue
            for cite in cites:
                m = _FACT_CITE.fullmatch(str(cite))
                fact_row = known_facts.get(int(m[1])) if m is not None else None
                if fact_row is None:
                    findings.append(
                        Finding(
                            "E1",
                            "block",
                            addr,
                            f"Reported history cell cite {cite!r} does not resolve",
                        )
                    )
                elif (issuer_id is not None and int(fact_row["issuer_id"]) != issuer_id) or (
                    isinstance(row_metric, str) and str(fact_row["metric_key"]) != row_metric
                ):
                    findings.append(
                        Finding(
                            "E1",
                            "block",
                            addr,
                            f"Reported history cell cite {cite!r} disagrees with issuer or metric",
                        )
                    )

    # M3: segments sum to total revenue
    rev_row = by_key.get("revenue")
    seg_keys = [
        k
        for k in (
            "seg_a_revenue",
            "seg_b_revenue",
            "seg_c_revenue",
            "seg_d_revenue",
            "overlay_revenue",
        )
        if k in by_key
    ]
    if rev_row is not None and seg_keys:
        sev_m3 = "block" if any(k in hist_map for k in seg_keys) else "flag"
        rev_cells = cast(dict[str, dict[str, Any]], rev_row.get("cells") or {})
        for col in (*dcf_history.FY_COLS, "ltm"):
            rv = rev_cells.get(col, {}).get("value")
            parts = [
                cast(dict[str, dict[str, Any]], by_key[k].get("cells") or {})
                .get(col, {})
                .get("value")
                for k in seg_keys
            ]
            if is_number(rv) and all(is_number(p) for p in parts):
                tot = sum(float(p) for p in parts if is_number(p))
                tol = max(1.0, 0.001 * abs(float(rv)))
                if abs(tot - float(rv)) > tol:
                    findings.append(
                        Finding(
                            "M3",
                            sev_m3,
                            (f"run:history:revenue:{col}",),
                            f"Segments sum to {tot:,.1f}m vs total revenue {float(rv):,.1f}m",
                        )
                    )

    # M4: EBIT ties out (GP - OpEx [- opex_provision if declared] == EBIT)
    gp_row, ebit_row = by_key.get("gross_profit"), by_key.get("ebit")
    rd_row = by_key.get("research_and_development")
    sm_row, ga_row, sga_row = (
        by_key.get("sales_and_marketing"),
        by_key.get("general_and_administrative"),
        by_key.get("sga"),
    )
    prov_row = by_key.get("opex_provision") if "opex_provision" in hist_map else None
    if rev_row is not None and gp_row is not None and ebit_row is not None:
        sev_m4 = "block" if "opex_provision" in hist_map else "flag"
        for col in (*dcf_history.FY_COLS, "ltm"):
            rv = cast(dict[str, dict[str, Any]], rev_row["cells"]).get(col, {}).get("value")
            gpv = cast(dict[str, dict[str, Any]], gp_row["cells"]).get(col, {}).get("value")
            ebv = cast(dict[str, dict[str, Any]], ebit_row["cells"]).get(col, {}).get("value")
            rdv = (
                cast(dict[str, dict[str, Any]], rd_row["cells"]).get(col, {}).get("value")
                if rd_row
                else None
            )
            if not (is_number(rv) and is_number(gpv) and is_number(ebv) and is_number(rdv)):
                continue
            smv = (
                cast(dict[str, dict[str, Any]], sm_row["cells"]).get(col, {}).get("value")
                if sm_row
                else None
            )
            gav = (
                cast(dict[str, dict[str, Any]], ga_row["cells"]).get(col, {}).get("value")
                if ga_row
                else None
            )
            sgav = (
                cast(dict[str, dict[str, Any]], sga_row["cells"]).get(col, {}).get("value")
                if sga_row
                else None
            )
            if is_number(smv) and is_number(gav):
                opex = float(smv) + float(gav) + float(rdv)
            elif is_number(sgav):
                opex = float(sgav) + float(rdv)
            else:
                continue
            if prov_row is not None:
                pv = cast(dict[str, dict[str, Any]], prov_row["cells"]).get(col, {}).get("value")
                if not is_number(pv):
                    continue
                opex += float(pv)
            implied_ebit = float(gpv) - opex
            tol = max(1.0, 0.001 * abs(float(rv)))
            if abs(implied_ebit - float(ebv)) > tol:
                findings.append(
                    Finding(
                        "M4",
                        sev_m4,
                        (f"run:history:ebit:{col}",),
                        f"GP minus OpEx gives EBIT {implied_ebit:,.1f}m vs reported {float(ebv):,.1f}m",
                    )
                )

    # W1: implied Q4 shown when 3 YTD quarters and FY1E forecast exist, labeled inferred
    if rev_row is not None:
        rev_cells = cast(dict[str, dict[str, Any]], rev_row.get("cells") or {})
        ytd_c = rev_cells.get("ytd")
        has_3q = (
            ytd_c is not None
            and ytd_c.get("basis") == "YTD"
            and ytd_c.get("value") is not None
            and len(cast(list[str], ytd_c.get("cites") or [])) >= 3
        )
        has_fy1 = isinstance(outputs.get("rows"), list) and bool(outputs["rows"])
        if has_3q and has_fy1 and "implied_q4" not in columns:
            findings.append(
                Finding(
                    "W1",
                    "flag",
                    ("run:history:columns",),
                    "9M YTD and FY1E forecast exist but implied_q4 column is not shown",
                )
            )
        if "implied_q4" in columns:
            iq4 = rev_cells.get("implied_q4")
            if iq4 is not None and iq4.get("value") is not None and iq4.get("tier") != "inferred":
                findings.append(
                    Finding(
                        "W1",
                        "flag",
                        ("run:history:revenue:implied_q4",),
                        f"implied_q4 must be labeled inferred, got {iq4.get('tier')!r}",
                    )
                )
    return findings


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _check_quotes(store: KernelStore, detail: Mapping[str, Any]) -> list[Finding]:
    """E2: quotes attached to a DCF run are exact substrings with the right speaker."""
    raw = detail.get("quotes")
    if raw is None:
        source = cast(dict[str, Any], detail.get("source") or {})
        raw = source.get("quotes")
    if not isinstance(raw, list) or not raw:
        return []
    quotes = cast(list[dict[str, Any]], raw)
    ids: list[int] = []
    for item in quotes:
        pid = item.get("passage_id")
        if isinstance(pid, int):
            ids.append(pid)
        elif isinstance(item.get("cite"), str) and (
            m := _PASSAGE_CITE.fullmatch(str(item["cite"]))
        ):
            ids.append(int(m[1]))
    passages = {int(p["id"]): p for p in store.passages(ids=sorted(set(ids)))}
    findings: list[Finding] = []
    for idx, item in enumerate(quotes):
        addr = (f"run:quotes:{idx}",)
        pid = item.get("passage_id")
        if not isinstance(pid, int) and isinstance(item.get("cite"), str):
            m = _PASSAGE_CITE.fullmatch(str(item["cite"]))
            pid = int(m[1]) if m else None
        row = passages.get(pid) if isinstance(pid, int) else None
        if row is None:
            findings.append(
                Finding(
                    "E2", "block", addr, f"Quote cites unknown passage {item.get('cite') or pid!r}"
                )
            )
            continue
        wanted_speaker = _norm_ws(str(item.get("speaker") or "")).lower()
        actual_speaker = _norm_ws(str(row["speaker"] or "")).lower()
        if wanted_speaker and actual_speaker and wanted_speaker != actual_speaker:
            findings.append(
                Finding(
                    "E2",
                    "block",
                    addr,
                    f"Quote speaker {item.get('speaker')!r} disagrees with passage speaker {row['speaker']!r}",
                )
            )
        excerpt = _norm_ws(str(item.get("quote") or ""))
        if not excerpt or excerpt not in _norm_ws(str(row["text"] or "")):
            findings.append(
                Finding("E2", "block", addr, f"Quote is not an exact match in passage [p:{pid}]")
            )
    return findings


def _check_brief_links(
    store: KernelStore, ticker: str, row: sqlite3.Row, current_value: float
) -> list[Finding]:
    """W2 (ungraded DCF cited by a brief) & W3 (brief cites an old DCF via citations_json [s:id])."""
    from kernel import dcf_judge

    findings: list[Finding] = []
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return findings
    current_cite = f"[s:{int(row['id'])}]"
    cleared = dcf_judge.is_cleared(store, ticker)
    for kind in _BRIEF_KINDS:
        listed = store.artifacts_for(issuer_id, kind)
        if not listed:
            continue
        art = store.artifact_by_id(int(listed[0]["id"]))
        if art is None:
            continue
        raw_cites = json.loads(art["citations_json"] or "[]")
        if not isinstance(raw_cites, list):
            continue
        for entry in cast(list[Any], raw_cites):
            if not isinstance(entry, dict):
                continue
            item = cast(dict[str, Any], entry)
            series_key = str(item.get("series_key") or "")
            if not series_key.startswith("dcf:"):
                continue
            cited = str(item.get("cite") or "")
            if cited == current_cite and not cleared:
                findings.append(
                    Finding(
                        "W2",
                        "flag",
                        (f"artifact:{art['id']}",),
                        f"Latest {kind} ({art['period_end']}) cites ungraded DCF {cited}",
                    )
                )
                break
            if cited and cited != current_cite:
                val = item.get("value")
                gap = (
                    abs(float(val) - current_value) / current_value
                    if is_number(val) and current_value > 0
                    else 1.0
                )
                if gap > STALE_BRIEF_GAP or not is_number(val):
                    shown_old = f"{float(val):,.2f}" if is_number(val) else "n/a"
                    findings.append(
                        Finding(
                            "W3",
                            "flag",
                            (f"artifact:{art['id']}",),
                            f"Latest {kind} ({art['period_end']}) cites older DCF {cited} ({shown_old}) "
                            f"vs current {current_cite} ({current_value:,.2f})",
                        )
                    )
                    break
    return findings


def check_run(store: KernelStore, row: sqlite3.Row, *, on: str | None = None) -> Report:
    """Run-native deterministic gate (9 lean checks directly on a stored DCF run)."""
    del on
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    engine = str(detail.get("engine") or "")
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    scenarios = cast(dict[str, Any], detail.get("scenarios") or {})
    source = cast(dict[str, Any], detail.get("source") or {})
    stored_value = float(row["value"])
    ticker = str(row["ticker"])
    findings: list[Finding] = []
    findings += _check_bridge(engine, inputs, outputs, scenarios, source, stored_value)
    findings += _check_wacc_and_exit(engine, inputs, outputs)
    findings += _check_history(store, ticker, engine, detail)
    findings += _check_quotes(store, detail)
    findings += _check_brief_links(store, ticker, row, stored_value)
    return Report(tuple(findings))
