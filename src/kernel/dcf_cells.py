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
import operator
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

FOLD = 160  # longer formulas are written to their own cell
ATOM = 9  # the rank of a reference, a call or a literal: it never needs parentheses
_RANK = {"^": 4, "*": 3, "/": 3, "+": 2, "-": 2}  # a comparison is 1


class Fault:
    """What an expression without a figure holds: a spreadsheet would show an error there."""


FAULT = Fault()


class X:
    """A spreadsheet expression: formula text, the rank of its outer operator and the figure it
    has now. It has no truth value, so a branch on sheet data goes through ``iff``."""

    __slots__ = ("f", "rank", "v")

    def __init__(self, f: str, rank: int = ATOM, v: Any = FAULT) -> None:
        self.f, self.rank, self.v = f, rank, v

    def __add__(self, o: Any) -> Any:
        return _bin(self, "+", o)

    def __radd__(self, o: Any) -> Any:
        return _bin(o, "+", self)

    def __sub__(self, o: Any) -> Any:
        return _bin(self, "-", o)

    def __rsub__(self, o: Any) -> Any:
        return _bin(o, "-", self)

    def __mul__(self, o: Any) -> Any:
        return _bin(self, "*", o)

    def __rmul__(self, o: Any) -> Any:
        return _bin(o, "*", self)

    def __truediv__(self, o: Any) -> Any:
        return _bin(self, "/", o)

    def __rtruediv__(self, o: Any) -> Any:
        return _bin(o, "/", self)

    def __pow__(self, o: Any) -> Any:
        return _bin(self, "^", o)

    def __rpow__(self, o: Any) -> Any:
        return _bin(o, "^", self)

    def __neg__(self) -> X:
        inner = self.f if self.rank == ATOM else f"({self.f})"
        return _fold(X(f"(-{inner})", ATOM, figure(operator.neg, self)))

    def __abs__(self) -> X:
        return call("ABS", self)

    def __lt__(self, o: Any) -> X:
        return _compare(self, "<", o)

    def __le__(self, o: Any) -> X:
        return _compare(self, "<=", o)

    def __gt__(self, o: Any) -> X:
        return _compare(self, ">", o)

    def __ge__(self, o: Any) -> X:
        return _compare(self, ">=", o)

    def __bool__(self) -> bool:
        raise TypeError("a sheet expression has no truth value; branch with iff")


def now(v: Any) -> Any:
    """The figure a value has now: an expression's own, or the value itself."""
    return v.v if isinstance(v, X) else v


def figure(fn: Callable[..., Any], *args: Any) -> Any:
    """``fn`` on the figures of ``args``; ``FAULT`` where a spreadsheet would show an error."""
    held = [now(a) for a in args]
    if any(v is FAULT for v in held):
        return FAULT
    try:
        got = fn(*held)
    except (ZeroDivisionError, OverflowError, TypeError, ValueError):
        return FAULT
    return FAULT if isinstance(got, complex) else got


def lit(v: Any) -> str:
    """Formula text for a value: a cell expression, a number, a string or a boolean."""
    if isinstance(v, X):
        return v.f
    if v is None:
        return _missing()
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


_MATH: dict[str, Callable[..., Any]] = {
    **{"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv},
    **{"^": operator.pow, "<": operator.lt, "<=": operator.le, ">": operator.gt},
    **{">=": operator.ge, "=": operator.eq, "<>": operator.ne},
}


def _is(v: Any, n: int) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == n


def _bin(a: Any, op: str, b: Any) -> Any:
    """``a op b``. An optional input a run does not have is a plain 0 or 1, and leaves no term."""
    if (op in "+-" and _is(b, 0)) or (op in "*/^" and _is(b, 1)):
        return a
    if (op == "+" and _is(a, 0)) or (op == "*" and _is(a, 1)):
        return b
    if (op == "*" and (_is(a, 0) or _is(b, 0))) or (op == "/" and _is(a, 0)):
        return 0.0
    return _compare(a, op, b)


def _compare(a: Any, op: str, b: Any) -> X:
    rank = _RANK.get(op, 1)
    left, right = lit(a), lit(b)
    if isinstance(a, X) and (a.rank < rank or (op == "^" and a.rank == rank)):
        left = f"({left})"
    if isinstance(b, X) and b.rank <= rank:
        right = f"({right})"
    return _fold(X(f"{left}{op}{right}", rank, figure(_MATH[op], a, b)))


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float))


def _is_known(v: Any) -> bool:
    return v is not None


_CALLS: dict[str, Callable[..., Any]] = {
    "ABS": abs,
    "AND": lambda *v: all(v),
    "OR": lambda *v: any(v),
    "MIN": lambda *v: min(v),
    "MAX": lambda *v: max(v),
    "ISNUMBER": _is_number,
}


def call(name: str, *args: Any) -> X:
    v = figure(_CALLS[name], *args) if name in _CALLS else FAULT
    return _fold(X(f"{name}({','.join(lit(a) for a in args)})", ATOM, v))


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
        a, b = _force(yes), _force(no)
        if sym(a, b) and lit(a) == lit(b):
            return a
        chosen = FAULT if test.v is FAULT else now(a if test.v else b)
        return _fold(X(f"IF({test.f},{lit(a)},{lit(b)})", ATOM, chosen))
    return _force(yes) if test else _force(no)


def vmin(*values: Any) -> Any:
    return call("MIN", *values) if sym(*values) else min(values)


def vmax(*values: Any) -> Any:
    return call("MAX", *values) if sym(*values) else max(values)


def both(*tests: Any) -> Any:
    return call("AND", *tests) if sym(*tests) else all(bool(t) for t in tests)


def either(a: Any, b: Any) -> Any:
    return call("OR", a, b) if sym(a, b) else bool(a) or bool(b)


def same(a: Any, b: Any) -> Any:
    return _compare(a, "=", b) if sym(a, b) else a == b


def known(v: Any) -> Any:
    """Whether a value has a figure: a missing one is None in numbers and ``n/a`` on a sheet."""
    if not isinstance(v, X):
        return v is not None
    if _missing() == "NA()":
        return call("ISNUMBER", v)
    return X(f"{v.f}<>{_missing()}", 1, figure(_is_known, v))


def flag(f: dict[str, Any], key: str) -> Any:
    """An optional 0/1 switch input: absent is off."""
    v = f.get(key)
    return False if v is None else (_compare(v, "<>", 0) if isinstance(v, X) else bool(v))


# --- the tape --------------------------------------------------------------------------------

# the open recordings, innermost last; per thread and task, so concurrent builds never mix
_TAPES: ContextVar[tuple[Tape, ...]] = ContextVar("dcf_cells_tapes", default=())


class Tape:
    """Writes expressions into an openpyxl workbook while an engine runs over ``X`` inputs."""

    missing = "NA()"  # the formula text of a figure that does not exist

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
        if self.sheet is None or not sym(v):  # an unlabelled section: solver steps, the grid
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


_T = TypeVar("_T", bound=Tape)


def _missing() -> str:
    tapes = _TAPES.get()
    return tapes[-1].missing if tapes else "NA()"


def _fold(x: X) -> X:
    tapes = _TAPES.get()
    return tapes[-1].anon(x) if tapes and len(x.f) > FOLD else x


def line(label: str, col: int | None, v: Any) -> Any:
    """A labelled model value (``col`` is the forecast year; ``None`` a scalar)."""
    tapes = _TAPES.get()
    return tapes[-1].line(label, col, v) if tapes else v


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
def recording(tape: _T) -> Generator[_T]:
    token = _TAPES.set((*_TAPES.get(), tape))
    try:
        yield tape
    finally:
        _TAPES.reset(token)
