"""``dcf_reading``: a five-tab DCF workbook read back from its file.

Rows are found by what they say, a section, a heading under it and a label, so a row the owner
inserts moves nothing. A cell gives what is typed in it and the figure saved beside it. The gate
(``dcf_check``) and the import of an edited Sheet both read through this.
"""

from __future__ import annotations

import datetime as dt
import io
import re
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, TypeGuard

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

from kernel import dcf
from kernel.dcf_book import FIRST_ROW, MISSING, SECTION, SUBSECTION, Formula, a1
from kernel.store import KernelStore

Cell = tuple[str, int, int]  # tab, row, column


@dataclass(frozen=True)
class Line:
    """A row of a tab: its label and where it stands."""

    tab: str
    number: int
    kind: str  # section, sub or line
    section: str
    heading: str
    label: str


_TEXT = re.compile(r'"[^"]*"')
_LINK = re.compile(
    r"(?:(?:'(?P<quoted>[^']+)'|(?P<bare>[A-Za-z_][A-Za-z0-9_.]*))!)?"
    r"(?<![A-Za-z0-9_.$])\$?(?P<col>[A-Z]{1,3})\$?(?P<row>[0-9]+)"
    r"(?::\$?(?P<col2>[A-Z]{1,3})\$?(?P<row2>[0-9]+))?(?![A-Za-z0-9_(])"
)


def bare(formula: str) -> str:
    """A formula without its quoted text."""
    return _TEXT.sub('""', formula)


def unlinked(formula: str) -> str:
    """A formula without its text and links: the functions and typed numbers that are left."""
    return _LINK.sub("", bare(formula))


def links(formula: str, tab: str) -> Iterator[Cell]:
    """Each cell a formula reads; a range gives all of its cells."""
    for m in _LINK.finditer(bare(formula)):
        where = m["quoted"] or m["bare"] or tab
        left, top = column_index_from_string(m["col"]), int(m["row"])
        right = column_index_from_string(m["col2"]) if m["col2"] else left
        end = int(m["row2"]) if m["row2"] else top
        for row in range(min(top, end), max(top, end) + 1):
            for col in range(min(left, right), max(left, right) + 1):
                yield where, row, col


def colour(found: Any) -> str | None:
    """A colour as six digits; None for none or one the file names by theme."""
    rgb = getattr(found, "rgb", None)
    return rgb[-6:].upper() if isinstance(rgb, str) else None


def fill(cell: Any) -> str | None:
    return colour(cell.fill.fgColor) if cell.fill.fill_type == "solid" else None


def is_formula(value: Any) -> TypeGuard[Formula]:
    """Whether a cell of ``Reading.typed`` is a formula: its file says so, not its first letter."""
    return isinstance(value, Formula)


def is_number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class Reading:
    """The cells of a saved workbook: ``typed`` as entered, ``figures`` as last worked out."""

    def __init__(self, source: Path | bytes) -> None:
        body = source.read_bytes() if isinstance(source, Path) else source
        self.body = body
        self.book = load_workbook(io.BytesIO(body))
        self.typed = self._values(self.book)
        self.figures = self._values(load_workbook(io.BytesIO(body), data_only=True))

    @staticmethod
    def _values(book: Any) -> dict[Cell, Any]:
        return {
            (ws.title, c.row, c.column): Formula(c.value) if c.data_type == "f" else c.value
            for ws in book.worksheets
            for row in ws.iter_rows()
            for c in row
            if c.value is not None and c.value != ""
        }

    @cached_property
    def lines(self) -> list[Line]:
        out: list[Line] = []
        for ws in self.book.worksheets:
            section = heading = ""
            for number in range(FIRST_ROW, ws.max_row + 1):
                label = self.typed.get((ws.title, number, 1))
                text = "" if label is None else str(label).strip()
                kind = {SECTION: "section", SUBSECTION: "sub"}.get(
                    fill(ws.cell(number, 1)) or "", "line"
                )
                if ws.title == "Color Code" or not text:  # an inserted row takes the fill above it
                    kind = "line"
                if kind == "section":
                    section, heading = text, ""
                elif kind == "sub":
                    heading = text
                out.append(Line(ws.title, number, kind, section, heading, text))
        return out

    @cached_property
    def _places(self) -> dict[tuple[str, str, str, str], list[Line]]:
        out: dict[tuple[str, str, str, str], list[Line]] = {}
        for x in self.lines:
            if x.kind == "line":
                out.setdefault((x.tab, x.section, x.heading, x.label), []).append(x)
        return out

    def find(self, tab: str, section: str, heading: str, label: str) -> list[Line]:
        """The rows with this label in this place: one, or a fault for the caller to name."""
        return self._places.get((tab, section, heading, label), [])

    def under(self, tab: str, heading: str) -> list[Line]:
        """The rows below a heading, up to the next one."""
        return [x for x in self.lines if (x.tab, x.heading, x.kind) == (tab, heading, "line")]

    def figure(self, line: Line, col: int) -> Any:
        """What a cell shows; ``n/a`` is None."""
        got = self.figures.get((line.tab, line.number, col))
        return None if got == MISSING else got

    def note(self, line: Line) -> str:
        last = max(c for t, r, c in self.typed if t == line.tab and r == FIRST_ROW - 1)
        return str(self.figures.get((line.tab, line.number, last)) or "")

    @cached_property
    def graph(self) -> Mapping[Cell, set[Cell]]:
        """The cells each formula reads."""
        return {k: set(links(v, k[0])) for k, v in self.typed.items() if is_formula(v)}

    def ancestors(self, *cells: Cell) -> set[Cell]:
        """Every cell a figure depends on."""
        seen: set[Cell] = set()
        todo = list(cells)
        while todo:
            for link in self.graph.get(todo.pop(), ()):
                if link not in seen:
                    seen.add(link)
                    todo.append(link)
        return seen


def run_of(store: KernelStore, ticker: str, read: Reading) -> sqlite3.Row:
    """The stored run the workbook names, once it is a run of ``ticker``."""

    def stated(topic: str) -> Any:
        found = read.find("How to Use", "", "", topic)
        return read.figure(found[0], 2) if len(found) == 1 else None

    named, number = stated("Ticker"), stated("Run number")
    if not named or not is_number(number):
        raise dcf.DcfError("not a kernel DCF workbook: How to Use names no ticker and run number")
    if str(named) != ticker:
        raise dcf.DcfError(f"this workbook is for {named}, not {ticker}")
    found = store.series_by_id([int(number)])
    if not found or (found[0]["kind"], found[0]["ticker"]) != ("dcf", ticker):
        raise dcf.DcfError(f"run {int(number)} of the workbook is not a stored DCF run of {ticker}")
    return found[0]


def shown(cell: Cell) -> str:
    return f"{cell[0]}!{a1(cell[1], cell[2])}"


def day_number(value: Any) -> int | None:
    """A date cell as the engines count days."""
    if isinstance(value, dt.datetime):
        return value.date().toordinal()
    return value.toordinal() if isinstance(value, dt.date) else None
