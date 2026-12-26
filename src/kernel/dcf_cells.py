"""``dcf_cells``: one engine code path that values a run or writes it as live sheet formulas.

The engines in ``dcf`` and ``dcf_onon`` use plain arithmetic plus the helpers here (``iff``,
``vmin``, ``vmax``, ``both``, ``either``, ``same``, ``line``). Called with numbers they value a
run. Called inside a ``Tape`` with ``X`` cell references, the same code, in the same order of
operations, writes Excel formulas into a workbook, so the exported sheet recalculates as the
kernel does. ``line`` places a labelled value on the current sheet (a model row by year); any
other long expression goes to the ``Calc`` sheet, and an expression already written is reused.
"""

from __future__ import annotations

import math
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

FOLD = 160  # longer formulas are written to their own cell


class X:
    """A spreadsheet expression. Arithmetic and comparisons build formula text; it has no
    truth value, so a branch on sheet data goes through ``iff``."""

    __slots__ = ("f",)

    def __init__(self, f: str) -> None:
        self.f = f

    def __add__(self, o: Any) -> X:
        return _bin(self, "+", o)

    def __radd__(self, o: Any) -> X:
        return _bin(o, "+", self)

    def __sub__(self, o: Any) -> X:
        return _bin(self, "-", o)

    def __rsub__(self, o: Any) -> X:
        return _bin(o, "-", self)

    def __mul__(self, o: Any) -> X:
        return _bin(self, "*", o)

    def __rmul__(self, o: Any) -> X:
        return _bin(o, "*", self)

    def __truediv__(self, o: Any) -> X:
        return _bin(self, "/", o)

    def __rtruediv__(self, o: Any) -> X:
        return _bin(o, "/", self)

    def __pow__(self, o: Any) -> X:
        return _bin(self, "^", o)

    def __rpow__(self, o: Any) -> X:
        return _bin(o, "^", self)

    def __neg__(self) -> X:
        return _fold(X(f"(-{self.f})"))

    def __abs__(self) -> X:
        return call("ABS", self)

    def __lt__(self, o: Any) -> X:
        return _bin(self, "<", o)

    def __le__(self, o: Any) -> X:
        return _bin(self, "<=", o)

    def __gt__(self, o: Any) -> X:
        return _bin(self, ">", o)

    def __ge__(self, o: Any) -> X:
        return _bin(self, ">=", o)

    def __bool__(self) -> bool:
        raise TypeError("a sheet expression has no truth value; branch with iff")


def lit(v: Any) -> str:
    """Formula text for a value: a cell expression, a number, a string or a boolean."""
    if isinstance(v, X):
        return v.f
    if v is None:
        return "NA()"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, str):
        return '"' + v.replace('"', '""') + '"'
    if isinstance(v, (int, float)):
        x = float(v)
        if not math.isfinite(x):
            raise ValueError(f"no formula for {x}")
        text = str(int(x)) if x.is_integer() and abs(x) < 1e15 else repr(x).upper()
        return f"({text})" if x < 0 else text
    raise TypeError(f"no formula for {type(v).__name__}")


def _bin(a: Any, op: str, b: Any) -> X:
    return _fold(X(f"({lit(a)}{op}{lit(b)})"))


def call(name: str, *args: Any) -> X:
    return _fold(X(f"{name}({','.join(lit(a) for a in args)})"))


def sym(*values: Any) -> bool:
    return any(isinstance(v, X) for v in values)


def num(v: Any) -> Any:
    """An input as a number (a sheet input stays a cell reference)."""
    return v if isinstance(v, X) else float(v)


def _force(v: Any) -> Any:
    return v() if callable(v) else v


def iff(test: Any, yes: Any, no: Any) -> Any:
    """``yes if test else no``; a branch may be a callable, evaluated only when chosen."""
    if isinstance(test, X):
        return call("IF", test, _force(yes), _force(no))
    return _force(yes) if test else _force(no)


def vmin(*values: Any) -> Any:
    return call("MIN", *values) if sym(*values) else min(values)


def vmax(*values: Any) -> Any:
    return call("MAX", *values) if sym(*values) else max(values)


def both(a: Any, b: Any) -> Any:
    return call("AND", a, b) if sym(a, b) else bool(a) and bool(b)


def either(a: Any, b: Any) -> Any:
    return call("OR", a, b) if sym(a, b) else bool(a) or bool(b)


def same(a: Any, b: Any) -> Any:
    return _bin(a, "=", b) if sym(a, b) else a == b


def flag(f: dict[str, Any], key: str) -> Any:
    """An optional 0/1 switch input: absent is off."""
    v = f.get(key)
    return False if v is None else (_bin(v, "<>", 0) if isinstance(v, X) else bool(v))


# --- the tape --------------------------------------------------------------------------------

# the open recordings, innermost last; per thread and task, so concurrent builds never mix
_TAPES: ContextVar[tuple[Tape, ...]] = ContextVar("dcf_cells_tapes", default=())


class Tape:
    """Writes expressions into an openpyxl workbook while an engine runs over ``X`` inputs."""

    def __init__(self, book: Any) -> None:
        self.book, self.seen = book, dict[str, str]()
        self.sheet: str | None = "Model"
        self.rows: dict[str, dict[str, int]] = {}
        self.calc = 1

    def ref(self, title: str, row: int, col: int) -> str:
        from openpyxl.utils import get_column_letter

        return f"'{title}'!${get_column_letter(col)}${row}"

    def _sheet(self, title: str) -> Any:
        if title not in self.book.sheetnames:
            ws = self.book.create_sheet(title)
            if title != "Calc":
                ws.append(["line", "scalar", *range(1, 11)])
            self.rows[title] = {}
        return self.book[title]

    def put(self, title: str, row: int, col: int, v: Any) -> X:
        """Write ``v`` at a cell; an expression written before is linked, not repeated."""
        ws = self._sheet(title)
        if not isinstance(v, X):
            ws.cell(row, col).value = v
            return X(self.ref(title, row, col))
        if v.f in self.seen:
            ws.cell(row, col).value = "=" + self.seen[v.f]
            return X(self.seen[v.f])
        here = self.ref(title, row, col)
        ws.cell(row, col).value = "=" + v.f
        self.seen[v.f] = here
        return X(here)

    def line(self, label: str, col: int | None, v: Any) -> Any:
        if self.sheet is None:  # an unlabelled section: solver steps, the grid
            return v
        ws = self._sheet(self.sheet)  # first: a new sheet starts its own row map
        rows = self.rows.setdefault(self.sheet, {})
        if label not in rows:
            rows[label] = ws.max_row + 1
            ws.cell(rows[label], 1).value = label
        row, column = rows[label], 2 if col is None else 2 + col
        if ws.cell(row, column).value is not None:
            here = self.ref(self.sheet, row, column)
            if isinstance(v, X) and here in (v.f, self.seen.get(v.f)):
                return X(here)
            raise RuntimeError(f"sheet line {label} is written twice on {self.sheet}")
        return self.put(self.sheet, row, column, v)

    def anon(self, v: X) -> X:
        if v.f in self.seen:
            return X(self.seen[v.f])
        self._sheet("Calc")
        got = self.put("Calc", self.calc, 1, v)
        self.calc += 1
        return got


def _fold(x: X) -> X:
    tapes = _TAPES.get()
    return tapes[-1].anon(x) if tapes and len(x.f) > FOLD else x


def line(label: str, col: int | None, v: Any) -> Any:
    """A labelled model value (``col`` is the forecast year; ``None`` a scalar)."""
    tapes = _TAPES.get()
    return tapes[-1].line(label, col, v) if tapes and sym(v) else v


@contextmanager
def section(title: str, *, labelled: bool = True) -> Generator[None]:
    """Model lines written meanwhile go to sheet ``title``; an unlabelled section keeps only
    the cells its formulas need (a no-op without a tape)."""
    tapes = _TAPES.get()
    if not tapes:
        yield
        return
    tape, before = tapes[-1], tapes[-1].sheet
    tape.sheet = title[:31] if labelled and before is not None else None  # nested stays off
    try:
        yield
    finally:
        tape.sheet = before


@contextmanager
def recording(book: Any) -> Generator[Tape]:
    tape = Tape(book)
    token = _TAPES.set((*_TAPES.get(), tape))
    try:
        yield tape
    finally:
        _TAPES.reset(token)
