"""``dcf_draft``: the workbook of one DCF run while it is laid out.

A ``Draft`` holds the run, the planned ``Book``, the input cells an engine reads and the slots its
lines go to. Each tab's module adds rows through it, so a cell is styled, mapped for the way back
(``entries``) and referred to in one place.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from kernel import dcf_drivers
from kernel.dcf_book import (
    COMPARISON,
    FORECAST,
    Book,
    Key,
    Look,
    Row,
    Tab,
    a1,
    formula,
)
from kernel.dcf_cells import X, now
from kernel.store import KernelStore

CASES = dcf_drivers.CASES
MODEL_NOTES, VALUATION_NOTES, HISTORY_NOTES = 17, 12, 16  # the notes column of each tab
FIRST_FORECAST, LAST_FORECAST = 7, 16  # G to P of Model
CASE_COL = {"bear": 2, "base": 3, "bull": 4}  # of a comparison row
WEIGHTED, ACTIVE = 5, 6


def year_col(year: int) -> int:
    """The Model column of a forecast year."""
    return FIRST_FORECAST - 1 + year


class Draft:
    """The run, its tabs and everything one part of the workbook looks up in another."""

    def __init__(
        self, row: sqlite3.Row, store: KernelStore | None, tabs: Sequence[Tab], on: str
    ) -> None:
        self.row, self.store, self.on = row, store, on
        self.ticker = str(row["ticker"])
        self.detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
        self.engine = str(self.detail["engine"])
        self.inputs = cast(dict[str, Any], self.detail["inputs"])
        self.source = cast(dict[str, Any], self.detail.get("source") or {})
        self.reasons = cast(dict[str, str], self.source.get("reasons") or {})
        self.outputs = cast(dict[str, Any], self.detail.get("outputs") or {})
        self.book = Book(tabs)
        self.refs: dict[str, Any] = {}  # what the engine reads
        self.slots: dict[tuple[str, str, int | None], Key] = {}  # where its lines go
        self.at: dict[str, Key] = {}  # named cells: a row's name with its column
        self.entries: list[dict[str, Any]] = []
        self.out: dict[str, Any] = {}  # the engine's answer in expressions

    @property
    def spec(self) -> dcf_drivers.Spec | None:
        """The company's spec when this run is built on it; a run of an older model has none."""
        held = dcf_drivers.load_spec(self.ticker)
        return held if held and self.engine == dcf_drivers.PREFIX + held.archetype else None

    # --- rows -----------------------------------------------------------------------------

    def section(self, tab: str, title: str) -> None:
        self.book.tabs[tab].add("section", title)

    def sub(self, tab: str, title: str, heads: Mapping[int, Any] | None = None) -> None:
        number = self.book.tabs[tab].add("sub", title)
        for col, head in (heads or {}).items():
            self.book.set(tab, number, col, head)

    def line(
        self,
        tab: str,
        label: str,
        cells: Mapping[int, Any] | None = None,
        *,
        fmt: str = "n",
        note: Any = None,
        name: str | None = None,
        total: bool = False,
        fill: str | None = None,
    ) -> int:
        """A row of values, formulas or functions that give them; ``name`` makes its cells
        available to ``ref``."""
        number = self.book.tabs[tab].add("total" if total else "line", label, note)
        for col, value in (cells or {}).items():
            self.book.set(tab, number, col, value, Look(fmt, fill=fill))
        if name is not None:
            self.name(name, tab, number)
        return number

    def name(self, name: str, tab: str, number: int) -> None:
        if name in self.at:
            raise ValueError(f"the row {name} is named twice")
        self.at[name] = (tab, number, 0)

    def ref(self, name: str, col: int = 2, *, fixed: bool | str = False) -> X:
        tab, number, _ = self.at[name]
        return self.book.ref(tab, number, col, fixed=fixed)

    def span(self, name: str, first: int, last: int, *, fixed: bool | str = False) -> X:
        """The cells of a named row between two columns, as one argument of a formula."""
        cells = [self.ref(name, c, fixed=fixed) for c in range(first, last + 1)]
        return X(f"{cells[0].f}:{cells[-1].f.rpartition('!')[2]}", v=[c.v for c in cells])

    # --- inputs ---------------------------------------------------------------------------

    def input(
        self,
        tab: str,
        number: int,
        col: int,
        key: str,
        *,
        fmt: str = "n",
        owner: bool = False,
        case: str | None = None,
        year: int | None = None,
        default: Any = None,
        fixed: bool = False,
        reads: str | None = None,
        cross: bool = False,
    ) -> None:
        """An input cell of the run. ``reads`` is the name the engine asks for where that is not
        the run's own ``key``; ``default`` is what the engine assumes for a run that states none,
        and an unchanged one is not read back as a statement. ``cross`` marks an input that only
        a test uses."""
        held = self.inputs.get(key)
        value = default if held is None else held
        cell: Any = value
        if fmt == "date" and value is not None:
            cell = dt.date.fromordinal(int(value))
        fill = FORECAST if cross else COMPARISON if case and not owner else None
        self.book.set(tab, number, col, cell, Look(fmt, owner=owner, fill=fill))
        self.entry(tab, number, col, key, fmt, owner=owner, case=case, year=year)
        self.entries[-1] |= {"default": held is None, "value": value}
        if value is not None:
            self.refs[reads or key] = self.book.ref(tab, number, col, fixed=fixed)

    def entry(
        self,
        tab: str,
        number: int,
        col: int,
        key: str,
        fmt: str,
        *,
        owner: bool = False,
        case: str | None = None,
        year: int | None = None,
        linked: bool = False,
    ) -> None:
        """Map a cell for the way back: a typed number in it is the run's input ``key``, now
        ``value``. A ``linked`` cell holds a formula until the owner types over it."""
        row = self._row(tab, number)
        where = {"tab": tab, "section": row.section, "heading": row.heading, "label": row.label}
        self.entries.append(
            {
                "key": key,
                **where,
                "case": case,
                "year": year,
                "cell": a1(number, col),
                "row": number,
                "col": col,
                "kind": fmt if fmt in ("date", "text") else "number",
                "fmt": fmt,
                "owner": owner,
                "default": linked,
                "linked": linked,
                "value": None,
            }
        )

    def _row(self, tab: str, number: int) -> Row:
        rows = self.book.tabs[tab].rows
        return rows[number - rows[0].number]

    # --- engine lines ---------------------------------------------------------------------

    def slot(
        self, tab: str, number: int, col: int, case: str, label: str, year: int | None, look: Look
    ) -> None:
        """Keep a cell for a line of the engine; a line the run does not have shows ``n/a``."""
        self.slots[case, label, year] = (tab, number, col)
        self.book.set(tab, number, col, None, look)

    def got(self, case: str, label: str, year: int | None = None) -> X:
        """An engine line, after the engine has run."""
        key = self.slots.get((case, label, year)) or self.slots["", label, year]
        return self.book.ref(*key, fixed=year is None)

    # --- the scenario in use --------------------------------------------------------------

    def pick(self, tab: str, cells: Sequence[Any]) -> Any:
        """The bear, base or bull cell that the selector names, through the tab's own copy of
        the case number."""
        case = self.book.ref(*self.at[f"case:{tab}"], fixed=True)
        return None if all(now(c) is None for c in cells) else chosen(case, *cells)

    def active(self, label: str, year: int) -> Callable[[], Any]:
        """A yearly engine line in the scenario in use, for a Model cell."""
        return lambda: self.pick("Model", [self.got(c, label, year) for c in CASES])


_WORDS: dict[str, Callable[[float], str]] = {
    "$#,##0.00": lambda v: f"${v:,.2f}",
    "0.0%": lambda v: f"{v:.1%}",
    "0.0": lambda v: f"{v:.1f}",
}


def text(value: X, fmt: str) -> X:
    """A figure as words: ``TEXT`` in one of the forms the workbook uses."""

    def words(held: Any) -> Any:
        return "n/a" if held is None else _WORDS[fmt](held)

    return formula(f'TEXT({{0}},"{fmt}")', words, value)


def _numbers(values: Sequence[Any]) -> list[float]:
    return [float(v) for v in values if isinstance(v, (int, float))]


def added(cells: X) -> X:
    """``SUM`` of a range; it skips a cell that holds ``n/a``."""

    def total(held: Sequence[Any]) -> float:
        return sum(_numbers(held))

    return formula("SUM({0})", total, cells)


def weighed(weights: X, cells: X) -> X:
    """The average of a range by weight."""

    def average(w: Sequence[float], held: Sequence[float]) -> float:
        return sum(a * b for a, b in zip(w, held, strict=True)) / sum(w)

    return formula("SUMPRODUCT({0},{1})/SUM({0})", average, weights, cells)


def middle(cells: X) -> X:
    """``MEDIAN`` of a range."""

    def median(held: Sequence[Any]) -> float:
        return statistics.median(_numbers(held))

    return formula("MEDIAN({0})", median, cells)


def chosen(case: X, *cells: Any) -> X:
    """The first, second or third cell by the case number."""

    def choose(n: float, *held: Any) -> Any:
        return held[int(n) - 1]

    return formula("CHOOSE({0},{1},{2},{3})", choose, case, *cells)


def joined(parts: Iterable[Any]) -> X:
    """Words and figures as one text formula."""
    texts = list(parts)
    held = [f'"{p}"' if isinstance(p, str) else p.f for p in texts]
    return X("&".join(held), 2, "".join(str(now(p)) for p in texts))
