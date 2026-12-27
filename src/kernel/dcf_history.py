"""``dcf_history``: the reported years and quarters of a DCF workbook.

Five fiscal years, the quarters of the last one, the quarters reported since, and the last twelve
months. A fourth quarter is the year less nine months, so the quarters always add up to the year.
A line without a stored figure is ``n/a``; it is not taken from another measure.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import pairwise
from typing import Any

from kernel import dcf_readiness, market, thesis
from kernel.dcf_book import FORECAST, Look
from kernel.dcf_cells import X
from kernel.dcf_draft import Draft, added
from kernel.issuers import kernel_ticker

_H = "Historicals"
YEARS, LAST_YEAR = 5, 6  # five fiscal years, the last in column F
QUARTERS, THIS_YEAR = 7, 11  # the first quarter of the last year and of the year in progress
YEAR_TO_DATE, LAST_TWELVE = 14, 15
FIGURES = range(2, LAST_TWELVE + 1)
# The reported years add back two costs only, so they are not the company's own non-GAAP figure.
EX_COSTS, EX_COSTS_MARGIN = (f"Operating {x} (ex-SBC & amort.)" for x in ("income", "margin"))
EX_COSTS_NOTE = (
    "GAAP plus SBC and acquired amortization; excludes other one-off items, "
    "so a one-off cost lowers a reported year"
)


@dataclass(frozen=True)
class Item:
    """A reported line. A ``flow`` adds up over a year, a ``balance`` is a date's figure and an
    ``average`` (a share count, a per-share figure) does neither."""

    name: str
    label: str
    kind: str = "flow"
    fmt: str = "n"
    sign: int = 1  # -1 shows a stored payment as a positive figure
    scale: float = 1e6


EPS = "eps_diluted"
SHARE_COUNT = "weighted_avg_shares_diluted"
INCOME = (
    Item("revenue", "Revenue"),
    Item("cost_of_revenue", "Cost of revenue"),
    Item("gross_profit", "Gross profit"),
    Item("research_and_development", "Research and development"),
    Item("sga", "Selling, general and administrative"),
    Item("operating_income", "GAAP operating income"),
    Item("interest_income", "Interest income"),
    Item("interest_expense", "Interest expense"),
    Item("income_before_tax", "Income before tax"),
    Item("income_tax_expense", "Income tax"),
    Item("net_income", "Net income"),
    Item(SHARE_COUNT, "Diluted shares, average (millions)", "average", "d1"),
    Item(EPS, "GAAP earnings per share, diluted", "average", "d2", scale=1.0),
)
COSTS = (
    Item("stock_based_compensation", "Stock compensation"),
    Item("amortization_of_intangible_assets", "Amortization of acquired intangibles"),
    Item("depreciation_and_amortization", "Depreciation and amortization"),
)
FLOWS = (
    Item("net_cash_from_operating", "Operating cash flow"),
    Item("capital_expenditure", "Capital expenditure", sign=-1),
    Item("common_stock_repurchased", "Share buybacks", sign=-1),
)
BALANCES = (
    Item("cash_and_equivalents", "Cash and equivalents", "balance"),
    Item("short_term_investments", "Short-term investments", "balance"),
    Item("cash_and_short_term_investments", "Cash and short-term investments", "balance"),
    Item("net_receivables", "Receivables", "balance"),
    Item("deferred_revenue", "Deferred revenue, current", "balance"),
    Item("deferred_revenue_non_current", "Deferred revenue, non-current", "balance"),
    Item("remaining_performance_obligations", "Remaining performance obligations", "balance"),
    Item("commercial_paper", "Commercial paper", "balance"),
    Item("short_term_debt", "Short-term debt", "balance"),
    Item("long_term_debt", "Long-term debt", "balance"),
    Item("total_debt", "Total debt", "balance"),
    Item("operating_lease_liability", "Operating lease liability", "balance"),
)
# The names the Model tab asks for, where they differ from the stored line.
NAMES = {
    "stock_based_compensation": "sbc",
    "amortization_of_intangible_assets": "amortization",
    "capital_expenditure": "capex",
    "common_stock_repurchased": "buybacks",
    SHARE_COUNT: "diluted_shares",
    "net_receivables": "receivables",
}


@dataclass(frozen=True)
class Span:
    """The period of a column: its end and the types a stored fact may give it."""

    end: dt.date
    types: tuple[str, ...]


def months_later(day: dt.date, months: int) -> dt.date:
    """The same day of another month; the end of a month stays the end of a month."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    last = calendar.monthrange(year, month + 1)[1]
    whole = day.day == calendar.monthrange(day.year, day.month)[1]
    return dt.date(year, month + 1, last if whole else min(day.day, last))


def spans(first: dt.date) -> dict[int, Span]:
    """The period of each column of typed figures, for a first forecast year that ends ``first``."""
    ended = months_later(first, -12)
    years = {2 + n: Span(months_later(ended, 12 * (n - YEARS + 1)), ("FY",)) for n in range(YEARS)}
    held = {QUARTERS + q: Span(months_later(ended, 3 * q - 9), (f"Q{q + 1}",)) for q in range(4)}
    now = {THIS_YEAR + q: Span(months_later(ended, 3 * q + 3), (f"Q{q + 1}",)) for q in range(3)}
    return years | held | now


def history(d: Draft, first: dt.date) -> None:
    """The rows of ``Historicals``; the names the Model tab links to start with ``hist:``."""
    periods = spans(first)
    items = (*INCOME, *COSTS, *FLOWS, *BALANCES)
    keys = [f"fin:{x.name}" for x in items]
    found = _facts(d, keys)
    counts = _held(found.get(f"fin:{SHARE_COUNT}", []), periods, balance=False)
    filed = _older_shares(d, {c: float(f.value) for c, f in counts.items()}, periods)

    income = {
        (f.period_end, f.period_type): float(f.value) for f in found.get("fin:net_income", [])
    }
    found[f"fin:{EPS}"], wrong = _per_share(found.get(f"fin:{EPS}", []), income)

    rev_held = _held(found.get("fin:revenue", []), periods, balance=False)
    rev_done = 0
    while THIS_YEAR + rev_done in rev_held and rev_done < 3:
        rev_done += 1

    def put(items: Sequence[Item]) -> None:
        for item in items:
            words = filed if item.name in (SHARE_COUNT, EPS) else ""
            words = f"{words} {wrong}".strip() if item.name == EPS else words
            _reported(
                d,
                item,
                found.get(f"fin:{item.name}", []),
                periods,
                words,
                expected_ytd=0 if item.name == "revenue" else rev_done,
            )

    d.section(_H, "1. Income statement")
    put(INCOME)
    _ratio(d, "Revenue, growth over the year before", "revenue", None)
    _ratio(d, "Gross margin", "gross_profit", "revenue")
    _ratio(d, "GAAP operating margin", "operating_income", "revenue")
    d.section(_H, "2. Operating income before stock compensation and amortization")
    put(COSTS)
    parts = ("operating_income", "sbc", "amortization")
    _sum(d, EX_COSTS, "adjusted_operating_income", parts, (1, 1, 1), EX_COSTS_NOTE)
    _ratio(d, EX_COSTS_MARGIN, "adjusted_operating_income", "revenue")
    d.section(_H, "3. Cash flow")
    put(FLOWS)
    parts = ("net_cash_from_operating", "capex", "sbc")
    note = "Operating cash flow less capital expenditure and stock compensation"
    _sum(d, "Owner free cash flow", "owner_fcf", parts, (1, -1, -1), note)
    d.section(_H, "4. Balance sheet")
    put(BALANCES)
    parts = ("cash_and_equivalents", "short_term_investments")
    note = "Long-term investments are not in this line"
    _sum(d, "Cash and short-term investments, added up", "cash_total", parts, (1, 1), note)
    parts = ("deferred_revenue", "deferred_revenue_non_current")
    note = "Both parts of the balance"
    _sum(d, "Deferred revenue, total", "deferred_revenue_total", parts, (1, 1), note)
    d.section(_H, "5. Operating measures")
    _measures(d, periods)


def _facts(d: Draft, keys: Sequence[str]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    ticker = kernel_ticker(d.ticker)
    if d.store is not None and d.store.issuer_id(ticker) is not None:
        for fact in dcf_readiness.reported(d.store, ticker, keys, d.on):
            out.setdefault(fact.metric_key, []).append(fact)
    return out


def _held(facts: Sequence[Any], periods: Mapping[int, Span], *, balance: bool) -> dict[int, Any]:
    """The fact of each column. A balance counts by its date alone."""
    out: dict[int, Any] = {}
    for col, span in periods.items():
        near = [
            f
            for f in facts
            if (balance or f.period_type in span.types)
            and abs((dt.date.fromisoformat(f.period_end) - span.end).days)
            <= dcf_readiness.SAME_END_DAYS
        ]
        if near:
            out[col] = max(near, key=lambda f: (f.period_type in span.types, f.period_end))
    return out


def _cites(held: Mapping[int, Any]) -> str:
    return " ".join(dict.fromkeys(f.cite for f in held.values()))


def _absent(d: Draft) -> str:
    return "No figure is stored" if d.store is not None else "This copy was made without the store"


FEWEST_SHARES = 1e5  # no listed company has fewer; an EPS that implies it is not one


def _per_share(
    facts: Sequence[Any], income: Mapping[tuple[str, str | None], float]
) -> tuple[list[Any], str]:
    """The stored figures that can be earnings per share, and a note on the others. A filer can
    tag its share count as the per-share figure, and the source then repeats it."""
    kept: list[Any] = []
    wrong: list[Any] = []
    for f in facts:
        earned = income.get((f.period_end, f.period_type))
        bad = earned is not None and abs(float(f.value)) * FEWEST_SHARES > abs(earned) > 0
        (wrong if bad else kept).append(f)
    if not wrong:
        return kept, ""
    shown = ", ".join(f"{float(f.value):,.0f} for {f.period_end} {f.cite}" for f in wrong)
    return kept, f"Left out, as the source gives a share count for it: {shown}."


SHARE_JUMP = 1.8  # a larger change of the count between two periods is another share basis


def _older_shares(d: Draft, counts: Mapping[int, float], periods: Mapping[int, Span]) -> str:
    """Which columns state shares on an earlier basis than the newest one, and why. A filing
    restates only the periods it shows, so an older one keeps the count from before a split. Last
    year's quarters can be restated before their year is, so each is held against the newest."""

    def jump(old: int, new: int) -> float | None:
        ratio = counts[new] / counts[old] if counts[old] > 0 else 1.0
        return None if 1 / SHARE_JUMP <= ratio <= SHARE_JUMP else ratio

    line = [c for c in (*range(2, LAST_YEAR + 1), *range(THIS_YEAR, YEAR_TO_DATE)) if c in counts]
    found: list[tuple[list[int], float]] = []
    for n, (old, new) in enumerate(pairwise(line), 1):
        if (ratio := jump(old, new)) is not None:
            found.append((line[:n], ratio))
    for col in range(QUARTERS, THIS_YEAR) if line else ():
        if col not in counts or (ratio := jump(col, line[-1])) is None:
            continue
        same = next((cols for cols, held in found if _near(ratio, held)), None)
        if same is None:
            found.append(([col], ratio))
        else:
            same.append(col)
    heads = d.book.tabs[_H].heads
    return " ".join(
        f"{_listed(sorted(cols), heads)} as filed, "
        f"{_split_of(d, ratio, max(periods[c].end for c in cols))}."
        for cols, ratio in found
    )


def _near(ratio: float, split: float) -> bool:
    """Whether a change of the count is that split, with room for buybacks and new shares."""
    return 0.75 <= ratio / split <= 1.33


def _listed(cols: Sequence[int], heads: Sequence[str]) -> str:
    """The columns in words, with three or more in a row as a range."""
    runs: list[list[int]] = []
    for col in cols:
        if runs and col == runs[-1][-1] + 1 and col not in (QUARTERS, THIS_YEAR):
            runs[-1].append(col)
        else:
            runs.append([col])
    words: list[str] = []
    for run in runs:
        names = [heads[c - 1] for c in run]
        words += [f"{names[0]} to {names[-1]}"] if len(run) > 2 else names
    if len(cols) == 1:
        return f"{words[0]} is"
    return f"{', '.join(words[:-1])} and {words[-1]} are" if words[1:] else f"{words[0]} are"


def _split_of(d: Draft, ratio: float, after: dt.date) -> str:
    """The stored split that explains a change of the count, or what else can."""
    held = market.splits(d.store, kernel_ticker(d.ticker)) if d.store is not None else []
    for day, split in reversed(held):
        if day > after.isoformat() and _near(ratio, split):
            words = f"{split:g}-for-1" if split > 1 else f"1-for-{1 / split:g}"
            return f"before the {words} split of {day}"
    return "on another share basis: a split or a large share issue came after"


def _reported(
    d: Draft,
    item: Item,
    facts: Sequence[Any],
    periods: Mapping[int, Span],
    words: str = "",
    *,
    expected_ytd: int = 0,
) -> None:
    held = _held(facts, periods, balance=item.kind == "balance")
    name = f"hist:{NAMES.get(item.name, item.name)}"
    note = f"{words} {_cites(held)}".strip() if held else _absent(d)
    number = d.line(_H, item.label, name=name, note=note)
    look = Look(item.fmt)
    cells: dict[int, Any] = dict.fromkeys(FIGURES)
    cells |= {c: item.sign * float(f.value) / item.scale for c, f in held.items()}
    last = QUARTERS + 3
    if item.kind == "flow" and {LAST_YEAR, QUARTERS, QUARTERS + 1, QUARTERS + 2} <= set(held):
        cells[last] = partial(_fourth, d, name)
    done = 0
    while THIS_YEAR + done in held:
        done += 1
    done = min(done, 3)
    if expected_ytd and done != expected_ytd:
        done = 0
    if item.kind == "flow" and done:
        end = THIS_YEAR + done - 1
        cells[YEAR_TO_DATE] = lambda: added(d.span(name, THIS_YEAR, end))
        if all(c in held for c in (LAST_YEAR, *range(QUARTERS, QUARTERS + done))):
            cells[LAST_TWELVE] = partial(_last_twelve, d, name, done)
    elif item.kind == "flow" and not expected_ytd and LAST_YEAR in held:
        cells[LAST_TWELVE] = lambda: d.ref(name, LAST_YEAR)
    elif item.kind == "balance" and held:
        newest = max((c for c in held if c >= QUARTERS), default=LAST_YEAR)
        if done or newest == last or LAST_YEAR in held:
            cells[LAST_TWELVE] = lambda: d.ref(name, newest)
    for col, value in cells.items():
        d.book.set(_H, number, col, value, look)


def _fourth(d: Draft, name: str) -> X:
    return d.ref(name, LAST_YEAR) - added(d.span(name, QUARTERS, QUARTERS + 2))


def _last_twelve(d: Draft, name: str, done: int) -> X:
    before = added(d.span(name, QUARTERS, QUARTERS + done - 1))
    return d.ref(name, LAST_YEAR) + d.ref(name, YEAR_TO_DATE) - before


def _sum(
    d: Draft, label: str, name: str, parts: Sequence[str], signs: Sequence[int], note: str
) -> None:
    """A line made of others; ``n/a`` where one of them has no figure."""

    def cell(col: int) -> Any:
        held = [d.ref(f"hist:{p}", col) for p in parts]
        if any(x.v is None for x in held):
            return None
        got: Any = held[0]
        for x, sign in zip(held[1:], signs[1:], strict=True):
            got = got + x if sign > 0 else got - x
        return got

    cells = {c: partial(cell, c) for c in FIGURES}
    d.line(_H, label, cells, name=f"hist:{name}", note=note, total=True)


def _ratio(d: Draft, label: str, top: str, under: str | None) -> None:
    """``top`` over ``under``, or its growth over the year before."""

    def cell(col: int) -> Any:
        a = d.ref(f"hist:{top}", col)
        b = d.ref(f"hist:{under}", col) if under else _year_before(d, f"hist:{top}", col)
        if b is None or a.v is None or not b.v:
            return None
        return a / b if under else a / b - 1

    d.line(_H, label, {c: partial(cell, c) for c in FIGURES}, fmt="p")


def _year_before(d: Draft, name: str, col: int) -> X | None:
    if 2 < col <= LAST_YEAR:
        return d.ref(name, col - 1)
    return d.ref(name, col - THIS_YEAR + QUARTERS) if THIS_YEAR <= col < YEAR_TO_DATE else None


_MILLIONS = {"usd_m": 1.0, "millions": 1.0, "thousands": 1e-3, "usd_b": 1e3, "billions": 1e3}


UNIT_PRICE = 1e4  # money under this is a price or a figure per customer, not a total


def in_units(value: float, unit: str | None) -> tuple[float, str, str]:
    """A stored measure in the units of the tab, its format and, for a figure that is not in
    millions, what the note says. A share is told apart before a three-letter currency."""
    name = "percent" if unit == "pct" else str(unit or "").lower()
    if (share := thesis.convert(value, name, "ratio")) is not None:
        return share, "p", ""
    if name in _MILLIONS:
        return value * _MILLIONS[name], "n", ""
    if re.fullmatch(r"[a-z]{3}", name):
        if 0 < abs(value) < UNIT_PRICE:
            return value, "d2", "In single units of the currency, not in millions"
        return value / 1e6, "n", ""
    return value, "n", "A count, not in millions" if name == "count" else "As stored, not scaled"


def _measures(d: Draft, periods: Mapping[int, Span]) -> None:
    """The measures the company's spec names as cross-checks. None of them feeds a value."""
    spec = d.spec
    checks = spec.cross_checks if spec else ()
    found = _facts(d, [metric for _, metric in checks])
    for label, metric in checks:
        held = _held(found.get(metric, []), periods, balance=False)
        read = {col: in_units(float(fact.value), fact.unit) for col, fact in held.items()}
        said = ". ".join(dict.fromkeys(words for _, _, words in read.values() if words))
        note = f"{said}. {_cites(held)}" if said else _cites(held) or _absent(d)
        number = d.line(_H, label, note=note)
        for col in FIGURES:
            value, fmt, _ = read.get(col, (None, "p", ""))
            d.book.set(_H, number, col, value, Look(fmt, fill=FORECAST))
    if not checks:
        d.line(_H, "Measures", {2: None}, note="No cross-check measure is named for this company")
