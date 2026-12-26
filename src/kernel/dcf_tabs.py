"""``dcf_tabs``: the rows of ``Model`` and ``Valuation`` that every model type writes the same way.

``dcf_tabs_driver`` and ``dcf_tabs_other`` build their tabs from these: a figure of each case, the
value lines, the solved levers, the range of values, a table of direct formulas and its tests.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, cast

from kernel.dcf_book import COMPARISON, FORECAST, Look, formula
from kernel.dcf_cells import X, both, iff
from kernel.dcf_draft import ACTIVE, CASE_COL, WEIGHTED, Draft, joined, text, weighed

UNIT_FORMATS = {"pct": "p", "index": "d2", "turns": "x1", "usd_m": "n", "usd_b": "d2", "days": "n"}
CASE_HEADS = {2: "Bear", 3: "Base", 4: "Bull", WEIGHTED: "Weighted", ACTIVE: "In use"}
UNWEIGHTED = {k: v for k, v in CASE_HEADS.items() if k != WEIGHTED}
_V = "Valuation"


def link(d: Draft, name: str, col: int) -> Callable[[], Any]:
    return lambda: x if (x := d.ref(name, col)).v is not None else None


def share_of(d: Draft, top: str, under: str, col: int) -> Callable[[], Any]:
    def cell() -> Any:
        a, b = d.ref(top, col), d.ref(under, col)
        return a / b if a.v is not None and b.v else None

    return cell


def change_of(d: Draft, name: str, col: int) -> Callable[[], Any]:
    def cell() -> Any:
        a, b = d.ref(name, col), d.ref(name, col - 1)
        return a / b - 1 if a.v is not None and b.v else None

    return cell


def scalar(d: Draft, name: str, label: str, fmt: str, **style: Any) -> None:
    """A figure the cases share, worked out by the engine."""
    number = d.line(_V, label, name=name, **style)
    d.slot(_V, number, 2, "", name, None, Look(fmt))


def in_use(d: Draft, name: str) -> Any:
    return d.pick(d.at[name][0], [d.ref(name, c) for c in CASE_COL.values()])


def by_case(
    d: Draft,
    name: str,
    label: str,
    fmt: str,
    *,
    active: bool = True,
    tab: str = _V,
    **style: Any,
) -> int:
    """A figure of each case, worked out by the engine, and the one in use."""
    number = d.line(tab, label, name=name, **style)
    for case, col in CASE_COL.items():
        d.slot(tab, number, col, case, name, None, Look(fmt, fill=COMPARISON))
    if active:
        d.book.set(tab, number, ACTIVE, partial(in_use, d, name), Look(fmt))
    return number


def value_rows(d: Draft) -> None:
    """The value of each case with the weighted one, and each against the price."""
    number = by_case(d, "value_per_share", "Value per share (US$)", "usd", total=True)
    cells = d.book.cells

    def weighted() -> Any:
        held = [d.ref("value_per_share", c) for c in CASE_COL.values()]
        if any(x.v is None for x in held):
            return None
        return weighed(d.span("weight", 2, 4), d.span("value_per_share", 2, 4))

    def over(col: int) -> Any:
        worth, price = d.ref("value_per_share", col), d.ref("price", fixed=True)
        return worth / price - 1 if worth.v is not None and price.v else None

    d.book.set(_V, number, WEIGHTED, weighted, Look("usd"))
    upside = {c: partial(over, c) for c in range(2, ACTIVE + 1) if (_V, number, c) in cells}
    d.line(_V, "Against the price", upside, fmt="p", name="upside")


def headline(d: Draft) -> dict[str, Callable[[], Any]]:
    """The live sentences of ``How to Use`` on the value and the price."""
    tab, number, _ = d.at["value_per_share"]

    def per_share() -> X:
        low, base, high = (text(d.ref("value_per_share", c), "$#,##0.00") for c in (2, 3, 4))
        return joined(["Bear ", low, ", base ", base, ", bull ", high, " per share"])

    def against() -> X:
        price, gap = text(d.ref("price"), "$#,##0.00"), text(d.ref("upside", 3), "0.0%")
        parts = ["The price is ", price, "; the base value differs from it by ", gap]
        if (tab, number, WEIGHTED) not in d.book.cells:
            return joined(parts)
        weighted = text(d.ref("value_per_share", WEIGHTED), "$#,##0.00")
        return joined([*parts, "; the weighted value is ", weighted])

    return {"Value": per_share, "Price": against}


def stored_rows(d: Draft) -> None:
    held = {c: stored(d, case) for case, c in CASE_COL.items()}
    d.line(_V, "Value per share stored with the run", held, fmt="usd", name="stored_value")
    gap = {
        c: lambda c=c: d.ref("value_per_share", c) - d.ref("stored_value", c)
        for c in CASE_COL.values()
        if held[c] is not None
    }
    note = "Zero until an input changes"
    d.line(_V, "Change since the run", gap, fmt="usd", note=note, name="since_run")


def stored(d: Draft, case: str) -> float | None:
    held = cast(dict[str, dict[str, Any]], d.detail.get("scenarios") or {})
    return held.get(case, {}).get("value_per_share")


def solved(d: Draft, without: str | None = None) -> None:
    """The levers the run solved to the price, one at a time."""
    held = cast(list[dict[str, Any]], d.detail.get("levers") or [])
    levers = [x for x in held if x.get("id") != without]
    d.sub(_V, "One lever at a time, base case, stored with the run", {2: "Base", 3: "Implied"})
    for x in levers:
        fmt = UNIT_FORMATS.get(str(x.get("unit")), "n")
        cells = {2: x.get("base_value"), 3: x.get("implied_value")}
        note = {"solved": None, "unreachable": "No value in the tested range gives the price"}.get(
            str(x.get("status")), "Not solved"
        )
        if note is None and x.get("base_value") == 0:
            note = "The base case has no such shift"
        d.line(_V, str(x["label"]), cells, fmt=fmt, note=note)
    if not levers:
        words = "No other lever was solved" if without else "No lever was solved"
        d.line(_V, words, {2: None, 3: None})


def percentiles(d: Draft) -> None:
    ran = cast(dict[str, Any], d.detail.get("monte_carlo") or {})
    held = cast(dict[str, float], ran.get("percentiles") or {})
    names = ("5", "25", "50", "75", "95")
    heads = {n + 2: f"P{p}" for n, p in enumerate(names)}
    d.sub(_V, "Range of values, stored with the run", heads)
    cells = {n + 2: held.get(p) for n, p in enumerate(names)}
    note = (
        f"Percentiles of {int(ran.get('trials') or 0):,} random trials around the base inputs"
        if held
        else "This model type has no random trials"
    )
    d.line(_V, "Value per share (US$)", cells, fmt="usd", note=note)


@dataclass(frozen=True)
class Axis:
    """One side of a table: the row that holds its centre and step, its words and its format."""

    name: str
    words: str
    fmt: str


def table(
    d: Draft,
    title: str,
    across: Axis,
    down: Axis,
    fmt: str,
    cell: Callable[[X, X], Any],
    note: str,
    centre: str | None = None,
) -> None:
    """Five by five direct formulas, the scenario in use in the middle (named ``centre``)."""
    spots, mid = range(3, 8), 5

    def at(axis: Axis, n: int) -> Callable[[], Any]:
        return lambda: d.ref(axis.name, 2, fixed=True) + (n - mid) * d.ref(axis.name, 3, fixed=True)

    d.sub(_V, title)
    cells = {n: at(across, n) for n in spots}
    top = d.line(_V, f"Across: {across.words}", cells, fmt=across.fmt, note=note)
    for n in spots:
        number = d.line(_V, f"Down: {down.words}" if n == 3 else "")
        d.book.set(_V, number, 2, at(down, n), Look(down.fmt))
        for col in spots:
            fill = COMPARISON if (n, col) == (mid, mid) else None
            spot = lambda number=number, col=col: cell(  # noqa: E731
                d.book.ref(_V, top, col, fixed="row"), d.book.ref(_V, number, 2, fixed="col")
            )
            d.book.set(_V, number, col, spot, Look(fmt, fill=fill))
        if n == mid and centre is not None:
            d.name(centre, _V, number)


def discounted(flows: X, rate: X, years: X) -> X:
    """The present value of a row of flows in one formula."""

    def present(flow: Sequence[float], r: float, when: Sequence[float]) -> float:
        return sum(v / (1 + r) ** t for v, t in zip(flow, when, strict=True))

    return formula("SUMPRODUCT({0}/(1+{1})^{2})", present, flows, rate, years)


def allowed_row(d: Draft) -> None:
    label = "Largest difference the table test allows (US$)"
    note = "Half a cent, so the shown figures agree"
    d.line(_V, label, {2: 0.005}, fmt="d3", note=note, name="allowed", fill=FORECAST)


def order_row(d: Draft) -> None:
    def order() -> Any:
        low, base, high = (d.ref("value_per_share", c) for c in CASE_COL.values())
        if any(x.v is None for x in (low, base, high)):
            return None
        return iff(both(low < base, base < high), "OK", "REVIEW")

    words = "Bear is below base and base is below bull"
    d.line(_V, words, {2: order}, fmt="text", name="test:order")
