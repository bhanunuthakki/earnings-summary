"""``dcf_cells``: one engine code path that values a run or writes it as live sheet formulas.

The engines in ``dcf``, ``dcf_onon`` and ``dcf_drivers`` use plain arithmetic plus the helpers
here (``iff``, ``vmin``, ``vmax``, ``both``, ``same``, ``line``). Called with numbers they value a
run. Called while a ``Tape`` records, with ``X`` cell references, the same code, in the same order
of operations, gives Excel formulas, so the workbook recalculates as the kernel does. ``line``
hands a labelled value to the tape, which has a cell for it (``dcf_book.Layout``).
"""

from __future__ import annotations

import math
import operator
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

MISSING = "n/a"  # what a cell without a figure shows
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
        return X(f"(-{inner})", ATOM, figure(operator.neg, self))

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
        return f'"{MISSING}"'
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
    return X(f"{left}{op}{right}", rank, figure(_MATH[op], a, b))


def _is_known(v: Any) -> bool:
    return v is not None


_CALLS: dict[str, Callable[..., Any]] = {
    "ABS": abs,
    "AND": lambda *v: all(v),
    "MIN": lambda *v: min(v),
    "MAX": lambda *v: max(v),
}


def call(name: str, *args: Any) -> X:
    return X(f"{name}({','.join(lit(a) for a in args)})", ATOM, figure(_CALLS[name], *args))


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
        return X(f"IF({test.f},{lit(a)},{lit(b)})", ATOM, chosen)
    return _force(yes) if test else _force(no)


def vmin(*values: Any) -> Any:
    return call("MIN", *values) if sym(*values) else min(values)


def vmax(*values: Any) -> Any:
    return call("MAX", *values) if sym(*values) else max(values)


def both(*tests: Any) -> Any:
    return call("AND", *tests) if sym(*tests) else all(bool(t) for t in tests)


def same(a: Any, b: Any) -> Any:
    return _compare(a, "=", b) if sym(a, b) else a == b


def known(v: Any) -> Any:
    """Whether a value has a figure: a missing one is None in numbers and ``n/a`` on a sheet."""
    if not isinstance(v, X):
        return v is not None
    return X(f"{v.f}<>{lit(None)}", 1, figure(_is_known, v))


def part(a: int, b: int) -> Any:
    """``a / b`` of two counts. A formula shows the division, not its rounded result."""
    return X(f"{a}/{b}", 3, a / b) if _TAPES.get() else a / b


def flag(f: dict[str, Any], key: str) -> Any:
    """An optional 0/1 switch input: absent is off."""
    v = f.get(key)
    return False if v is None else (_compare(v, "<>", 0) if isinstance(v, X) else bool(v))


# --- the tape --------------------------------------------------------------------------------

# the open recordings, innermost last; per thread and task, so concurrent builds never mix
_TAPES: ContextVar[tuple[Tape, ...]] = ContextVar("dcf_cells_tapes", default=())


class Tape(ABC):
    """Takes the labelled lines of an engine while it runs over ``X`` inputs."""

    sheet: str | None = "Model"  # the section that is open; None: an unlabelled one

    @abstractmethod
    def line(self, label: str, col: int | None, v: Any) -> Any:
        """What the engine goes on with: the cell the line was written to, or ``v`` itself."""


_T = TypeVar("_T", bound=Tape)


def line(label: str, col: int | None, v: Any) -> Any:
    """A labelled model value (``col`` is the forecast year; ``None`` a scalar)."""
    tapes = _TAPES.get()
    return tapes[-1].line(label, col, v) if tapes else v


@contextmanager
def section(title: str, *, labelled: bool = True) -> Generator[None]:
    """Lines written meanwhile belong to ``title``, a case of the model; those of an unlabelled
    section have no cell (a no-op without a tape)."""
    tapes = _TAPES.get()
    if not tapes:
        yield
        return
    tape, before = tapes[-1], tapes[-1].sheet
    tape.sheet = title if labelled and before is not None else None  # nested stays off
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
