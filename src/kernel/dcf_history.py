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
from typing import Any, Literal, TypedDict, cast

from kernel import dcf_drivers, dcf_readiness, market, thesis
from kernel.dcf_book import FORECAST, Look
from kernel.dcf_cells import X
from kernel.dcf_draft import Draft, added
from kernel.issuers import kernel_ticker
from kernel.store import KernelStore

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


def facts_by_column(
    facts: Sequence[Any], periods: Mapping[int, Span], *, balance: bool
) -> dict[int, Any]:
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


_held = facts_by_column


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


# --- run-native model history (single builder for browser workspace & checks) ----------------

SCHEMA = 1
Tier = Literal["reported", "derived", "indicative", "inferred", "missing"]
Basis = Literal["FY", "LTM", "YTD", "Q", "period_end"]
TIERS: frozenset[str] = frozenset({"reported", "derived", "indicative", "inferred", "missing"})
BASES: frozenset[str] = frozenset({"FY", "LTM", "YTD", "Q", "period_end"})
TIER_RANK: Mapping[str, int] = {
    "missing": 0,
    "inferred": 1,
    "indicative": 2,
    "derived": 3,
    "reported": 4,
}
_RANK_TO_TIER: Mapping[int, Tier] = {
    0: "missing",
    1: "inferred",
    2: "indicative",
    3: "derived",
    4: "reported",
}
FY_COLS: tuple[str, ...] = ("fy_4", "fy_3", "fy_2", "fy_1", "fy_0")


class BreakRecord(TypedDict):
    id: str
    kind: str
    metric: str
    date: str
    cite: str
    summary: str


class HistoryCell(TypedDict):
    value: float | None
    tier: Tier
    basis: Basis
    start: str | None
    end: str
    cites: list[str]
    reason: str | None
    break_id: str | None


class HistoryRow(TypedDict):
    key: str
    label: str
    definition_id: str
    unit: str
    metric: str | None
    inputs: list[str]
    cells: dict[str, HistoryCell]


class ModelHistory(TypedDict):
    schema: int
    as_of: str
    case: str
    currency: str
    columns: list[str]
    rows: list[HistoryRow]
    breaks: list[BreakRecord]


def computed_tier(*tiers: str) -> Tier:
    """Weakest input tier, capped at ``derived`` (arithmetic never upgrades to ``reported``)."""
    if not tiers:
        return "missing"
    lowest = min(TIER_RANK.get(t, 0) for t in tiers)
    if lowest == 0:
        return "missing"
    return _RANK_TO_TIER[min(lowest, TIER_RANK["derived"])]


def _missing(
    basis: Basis, start: str | None, end: str, reason: str, break_id: str | None = None
) -> HistoryCell:
    return {
        "value": None,
        "tier": "missing",
        "basis": basis,
        "start": start,
        "end": end,
        "cites": [],
        "reason": reason,
        "break_id": break_id,
    }


def _fy_start(end: dt.date) -> str:
    return (months_later(end, -12) + dt.timedelta(days=1)).isoformat()


def _q_start(end: dt.date) -> str:
    return (months_later(end, -3) + dt.timedelta(days=1)).isoformat()


def _load_breaks(store: KernelStore, ticker: str, on: str) -> list[BreakRecord]:
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    rows = store.admitted_facts(issuer_id, ("basis:break", "segment:break"))
    kept = [r for r in rows if r["period_end"] and str(r["period_end"])[:10] <= on]
    kept.sort(key=lambda r: (str(r["period_end"])[:10], int(r["id"])))
    out: list[BreakRecord] = []
    for r in kept:
        summary = str(r["text_value"] or r["excerpt"] or r["metric_key"]).strip()
        out.append(
            {
                "id": f"break:{r['id']}",
                "kind": str(r["metric_key"]),
                "metric": str(r["metric_key"]),
                "date": str(r["period_end"])[:10],
                "cite": f"[f:{r['id']}]",
                "summary": summary[:200],
            }
        )
    return out


def is_segment_row(row_key: str) -> bool:
    return row_key.startswith("seg_") or row_key in (
        "overlay_revenue",
        "payment_volume",
        "credit_book",
    )


def _crossing_break(
    breaks: Sequence[BreakRecord], start: str | None, end: str, *, row_key: str = ""
) -> BreakRecord | None:
    if not start:
        return None
    seg_row = is_segment_row(row_key)
    for b in breaks:
        if b["kind"] == "segment:break" and not seg_row:
            continue
        if start < b["date"] <= end:
            return b
    return None


def _reporting_currency(found: Mapping[str, Sequence[Any]]) -> str:
    """Infer reporting currency from admitted financial facts (avoids mislabeling TWD/CHF as USD)."""
    ordered = [found.get("fin:revenue", ()), *(v for k, v in found.items() if k != "fin:revenue")]
    for group in ordered:
        for f in group:
            ccy = str(getattr(f, "currency", "") or "").strip().upper()
            if re.fullmatch(r"[A-Z]{3}", ccy):
                return ccy
            unit = str(getattr(f, "unit", "") or "").strip().upper()
            if re.fullmatch(r"[A-Z]{3}", unit):
                return unit
            if m := re.fullmatch(r"([A-Z]{3})_[MB]", unit):
                return m[1]
    return "USD"


def _scale_millions(fact: Any, sign: int = 1) -> float:
    val = float(fact.value) * sign
    unit = str(getattr(fact, "unit", "") or "").lower()
    if unit in ("millions",) or unit.endswith("_m"):
        return val
    if unit in ("billions",) or unit.endswith("_b"):
        return val * 1e3
    if unit == "thousands":
        return val * 1e-3
    return val / 1e6


def _reported_row(
    key: str,
    label: str,
    definition_id: str,
    metric: str,
    facts: Sequence[Any],
    periods: Mapping[int, Span],
    breaks: Sequence[BreakRecord],
    *,
    kind: Literal["flow", "balance"] = "flow",
    sign: int = 1,
    unit: str = "usd_m",
    expected_ytd: int | None = None,
    base_fy1: float | None = None,
    has_implied_q4: bool = False,
) -> HistoryRow:
    held = facts_by_column(facts, periods, balance=kind == "balance")
    cells: dict[str, HistoryCell] = {}

    for idx, col_key in enumerate(FY_COLS):
        col_num = 2 + idx
        span_end = periods[col_num].end
        start = None if kind == "balance" else _fy_start(span_end)
        end = span_end.isoformat()
        basis: Basis = "period_end" if kind == "balance" else "FY"
        if col_num in held:
            f = held[col_num]
            cells[col_key] = {
                "value": _scale_millions(f, sign),
                "tier": "reported",
                "basis": basis,
                "start": start,
                "end": end,
                "cites": [f.cite],
                "reason": None,
                "break_id": None,
            }
        elif (
            kind == "flow" and col_num == LAST_YEAR and all(QUARTERS + q in held for q in range(4))
        ):
            qs = [held[QUARTERS + q] for q in range(4)]
            cells[col_key] = {
                "value": sum(_scale_millions(f, sign) for f in qs),
                "tier": "derived",
                "basis": "FY",
                "start": start,
                "end": end,
                "cites": list(dict.fromkeys(f.cite for f in qs)),
                "reason": None,
                "break_id": None,
            }
        else:
            cells[col_key] = _missing(basis, start, end, f"No admitted {metric} fact for {col_key}")

    done = 0
    while THIS_YEAR + done in held and done < 3:
        done += 1
    if expected_ytd is not None and done != expected_ytd:
        done = 0

    fy0 = cells["fy_0"]
    if kind == "flow":
        if done:
            cur_qs = [held[THIS_YEAR + q] for q in range(done)]
            ytd_start = _q_start(periods[THIS_YEAR].end)
            ytd_end = periods[THIS_YEAR + done - 1].end.isoformat()
            ytd_val = sum(_scale_millions(f, sign) for f in cur_qs)
            cells["ytd"] = {
                "value": ytd_val,
                "tier": "derived" if done > 1 else "reported",
                "basis": "YTD" if done > 1 else "Q",
                "start": ytd_start,
                "end": ytd_end,
                "cites": list(dict.fromkeys(f.cite for f in cur_qs)),
                "reason": None,
                "break_id": None,
            }
            if all(QUARTERS + q in held for q in range(done)):
                prior_qs = [held[QUARTERS + q] for q in range(done)]
                py_start = _q_start(periods[QUARTERS].end)
                py_end = periods[QUARTERS + done - 1].end.isoformat()
                py_val = sum(_scale_millions(f, sign) for f in prior_qs)
                cells["prior_ytd"] = {
                    "value": py_val,
                    "tier": "derived" if done > 1 else "reported",
                    "basis": "YTD" if done > 1 else "Q",
                    "start": py_start,
                    "end": py_end,
                    "cites": list(dict.fromkeys(f.cite for f in prior_qs)),
                    "reason": None,
                    "break_id": None,
                }
                ltm_start = _fy_start(dt.date.fromisoformat(ytd_end))
                brk = _crossing_break(breaks, fy0["start"], ytd_end, row_key=key)
                if brk is not None:
                    cells["ltm"] = _missing(
                        "LTM",
                        ltm_start,
                        ytd_end,
                        f"LTM crosses accounting break {brk['cite']}: {brk['summary']}",
                        break_id=brk["id"],
                    )
                elif fy0["value"] is not None:
                    ltm_cites = list(
                        dict.fromkeys(
                            [*fy0["cites"], *cells["ytd"]["cites"], *cells["prior_ytd"]["cites"]]
                        )
                    )
                    cells["ltm"] = {
                        "value": float(fy0["value"]) + ytd_val - py_val,
                        "tier": computed_tier(
                            fy0["tier"], cells["ytd"]["tier"], cells["prior_ytd"]["tier"]
                        ),
                        "basis": "LTM",
                        "start": ltm_start,
                        "end": ytd_end,
                        "cites": ltm_cites,
                        "reason": None,
                        "break_id": None,
                    }
                else:
                    cells["ltm"] = _missing(
                        "LTM", ltm_start, ytd_end, "Missing prior fiscal year for LTM"
                    )
            else:
                cells["ltm"] = _missing(
                    "LTM", None, ytd_end, "Missing prior-year YTD quarters for LTM"
                )
        elif not expected_ytd and fy0["value"] is not None:
            cells["ltm"] = {
                "value": fy0["value"],
                "tier": fy0["tier"],
                "basis": "LTM",
                "start": fy0["start"],
                "end": fy0["end"],
                "cites": list(fy0["cites"]),
                "reason": None,
                "break_id": None,
            }
        else:
            miss_end = (
                periods[THIS_YEAR + expected_ytd - 1].end.isoformat()
                if expected_ytd
                else fy0["end"]
            )
            miss_start = (
                _fy_start(dt.date.fromisoformat(miss_end)) if expected_ytd else fy0["start"]
            )
            cells["ltm"] = _missing("LTM", miss_start, miss_end, f"No LTM available for {metric}")

        if has_implied_q4:
            q4_end = months_later(periods[LAST_YEAR].end, 12).isoformat()
            q4_start = _q_start(dt.date.fromisoformat(q4_end))
            ytd_cell = cells.get("ytd")
            if (
                base_fy1 is not None
                and ytd_cell is not None
                and ytd_cell["value"] is not None
                and done == 3
            ):
                cells["implied_q4"] = {
                    "value": float(base_fy1) - float(ytd_cell["value"]),
                    "tier": "inferred",
                    "basis": "Q",
                    "start": q4_start,
                    "end": q4_end,
                    "cites": list(ytd_cell["cites"]),
                    "reason": "Implied Q4 equals base FY1E minus reported 9M YTD",
                    "break_id": None,
                }
            else:
                cells["implied_q4"] = _missing(
                    "Q", q4_start, q4_end, "Implied Q4 requires matching FY1E definition and 9M YTD"
                )
    else:
        if held:
            newest_col = max((c for c in held if c >= QUARTERS), default=LAST_YEAR)
            if newest_col in held:
                f = held[newest_col]
                end = periods[newest_col].end.isoformat()
                cells["ltm"] = {
                    "value": _scale_millions(f, sign),
                    "tier": "reported",
                    "basis": "period_end",
                    "start": None,
                    "end": end,
                    "cites": [f.cite],
                    "reason": None,
                    "break_id": None,
                }
            else:
                cells["ltm"] = _missing(
                    "period_end", None, fy0["end"], f"No latest balance for {metric}"
                )
        else:
            cells["ltm"] = _missing(
                "period_end", None, fy0["end"], f"No balance facts for {metric}"
            )
        if has_implied_q4:
            q4_end = months_later(periods[LAST_YEAR].end, 12).isoformat()
            cells["implied_q4"] = _missing(
                "period_end", None, q4_end, "Implied Q4 applies to flows only"
            )

    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": unit,
        "metric": metric,
        "inputs": [],
        "cells": cells,
    }


def _derived_sum(
    key: str,
    label: str,
    definition_id: str,
    parts: Sequence[tuple[HistoryRow, int]],
    columns: Sequence[str],
    *,
    unit: str = "usd_m",
) -> HistoryRow:
    cells: dict[str, HistoryCell] = {}
    all_keys = [*columns]
    for extra in ("ytd", "prior_ytd"):
        if all(extra in r["cells"] for r, _ in parts):
            all_keys.append(extra)
    for col in all_keys:
        src = [r["cells"][col] for r, _ in parts]
        basis, start, end = src[0]["basis"], src[0]["start"], src[0]["end"]
        brk = next((c["break_id"] for c in src if c["break_id"]), None)
        if brk is not None:
            cells[col] = _missing(basis, start, end, "Input crosses accounting break", break_id=brk)
        elif any(c["value"] is None for c in src):
            cells[col] = _missing(basis, start, end, "Missing component for derived sum")
        elif len({(c["start"], c["end"]) for c in src}) > 1:
            cells[col] = _missing(basis, start, end, "Input periods do not match for derived sum")
        else:
            val = sum(
                float(c["value"] or 0.0) * sign for (c, (_, sign)) in zip(src, parts, strict=True)
            )
            tier = "inferred" if col == "implied_q4" else computed_tier(*(c["tier"] for c in src))
            cites = list(dict.fromkeys(ci for c in src for ci in c["cites"]))
            cells[col] = {
                "value": val,
                "tier": tier,
                "basis": basis,
                "start": start,
                "end": end,
                "cites": cites,
                "reason": "Implied Q4 derived from base FY1E minus 9M YTD"
                if col == "implied_q4"
                else None,
                "break_id": None,
            }
    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": unit,
        "metric": None,
        "inputs": [r["key"] for r, _ in parts],
        "cells": cells,
    }


def _derived_ratio(
    key: str,
    label: str,
    definition_id: str,
    num_row: HistoryRow,
    den_row: HistoryRow,
    columns: Sequence[str],
) -> HistoryRow:
    cells: dict[str, HistoryCell] = {}
    for col in columns:
        top, bot = num_row["cells"][col], den_row["cells"][col]
        basis, start, end = top["basis"], top["start"], top["end"]
        brk = top["break_id"] or bot["break_id"]
        if brk is not None:
            cells[col] = _missing(basis, start, end, "Ratio crosses accounting break", break_id=brk)
        elif top["value"] is None or bot["value"] is None or float(bot["value"]) == 0.0:
            cells[col] = _missing(basis, start, end, "Missing numerator or zero denominator")
        elif (top["start"], top["end"]) != (bot["start"], bot["end"]):
            cells[col] = _missing(
                basis, start, end, "Numerator and denominator periods do not match"
            )
        else:
            tier = "inferred" if col == "implied_q4" else computed_tier(top["tier"], bot["tier"])
            cells[col] = {
                "value": float(top["value"]) / float(bot["value"]),
                "tier": tier,
                "basis": basis,
                "start": start,
                "end": end,
                "cites": list(dict.fromkeys([*top["cites"], *bot["cites"]])),
                "reason": "Implied Q4 ratio" if col == "implied_q4" else None,
                "break_id": None,
            }
    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": "pct",
        "metric": None,
        "inputs": [num_row["key"], den_row["key"]],
        "cells": cells,
    }


def _growth_row(
    key: str,
    label: str,
    definition_id: str,
    src: HistoryRow,
    columns: Sequence[str],
    breaks: Sequence[BreakRecord],
) -> HistoryRow:
    cells: dict[str, HistoryCell] = {}
    for idx, col in enumerate(FY_COLS):
        cur = src["cells"][col]
        if idx == 0:
            cells[col] = _missing("FY", cur["start"], cur["end"], "No prior fiscal year in window")
            continue
        prev = src["cells"][FY_COLS[idx - 1]]
        brk = _crossing_break(breaks, prev["start"], cur["end"], row_key=src["key"])
        if brk is not None:
            cells[col] = _missing(
                "FY",
                cur["start"],
                cur["end"],
                f"Growth crosses accounting break {brk['cite']}: {brk['summary']}",
                break_id=brk["id"],
            )
        elif cur["value"] is None or prev["value"] is None or float(prev["value"]) <= 0.0:
            cells[col] = _missing(
                "FY", cur["start"], cur["end"], "Missing current or prior fiscal year"
            )
        else:
            cells[col] = {
                "value": float(cur["value"]) / float(prev["value"]) - 1.0,
                "tier": computed_tier(cur["tier"], prev["tier"]),
                "basis": "FY",
                "start": cur["start"],
                "end": cur["end"],
                "cites": list(dict.fromkeys([*prev["cites"], *cur["cites"]])),
                "reason": None,
                "break_id": None,
            }
    ltm = src["cells"]["ltm"]
    cells["ltm"] = _missing(
        "LTM", ltm["start"], ltm["end"], "Prior-LTM comparator not stored; avoids LTM/FY mismatch"
    )
    if "implied_q4" in columns:
        iq4 = src["cells"]["implied_q4"]
        cells["implied_q4"] = _missing(
            "Q", iq4["start"], iq4["end"], "Prior-Q4 comparator not stored"
        )
    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": "pct",
        "metric": None,
        "inputs": [src["key"]],
        "cells": cells,
    }


def model_history(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    *,
    on: str,
    spec: dcf_drivers.Spec | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> ModelHistory:
    """Build the structured run-native historicals for a DCF run."""
    del engine
    ticker = kernel_ticker(ticker)
    first = dt.date.fromordinal(int(inputs["fiscal_year_end"]))
    periods = spans(first)
    breaks = _load_breaks(store, ticker, on)
    hist_map = dict(spec.historical_metrics) if spec is not None else {}

    base_metrics = [
        "fin:revenue",
        "fin:cost_of_revenue",
        "fin:gross_profit",
        "fin:sales_and_marketing",
        "fin:research_and_development",
        "fin:general_and_administrative",
        "fin:sga",
        "fin:operating_income",
        "fin:net_cash_from_operating",
        "fin:capital_expenditure",
        "fin:stock_based_compensation",
    ]
    all_keys = list(dict.fromkeys([*base_metrics, *hist_map.values()]))
    found: dict[str, list[Any]] = {}
    if store.issuer_id(ticker) is not None:
        for fact in dcf_readiness.reported(store, ticker, all_keys, on):
            found.setdefault(fact.metric_key, []).append(fact)

    currency = _reporting_currency(found)
    money_unit = f"{currency.lower()}_m"

    rev_held = facts_by_column(found.get("fin:revenue", []), periods, balance=False)
    rev_done = 0
    while THIS_YEAR + rev_done in rev_held and rev_done < 3:
        rev_done += 1

    fy1_row: Mapping[str, Any] = {}
    if outputs and isinstance(outputs.get("rows"), list) and outputs["rows"]:
        fy1_row = cast(Mapping[str, Any], outputs["rows"][0])
    has_implied_q4 = rev_done == 3 and bool(fy1_row)
    columns = [*FY_COLS, "ltm", *(["implied_q4"] if has_implied_q4 else [])]

    def fy1(field_name: str) -> float | None:
        val = fy1_row.get(field_name)
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None

    rows: list[HistoryRow] = []
    by_key: dict[str, HistoryRow] = {}

    def add(row: HistoryRow) -> HistoryRow:
        rows.append(row)
        by_key[row["key"]] = row
        return row

    rev = add(
        _reported_row(
            "revenue",
            "Revenue",
            "gaap_inc_da",
            "fin:revenue",
            found.get("fin:revenue", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=None,
            base_fy1=fy1("revenue"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(
        _growth_row(
            "revenue_growth", "Revenue growth YoY", "gaap_inc_da_ratio", rev, columns, breaks
        )
    )

    seg_specs: list[tuple[str, str, str, str, str | None]] = []
    for slot in dcf_drivers.SLOTS:
        seg_specs.append(
            (f"{slot}_volume", f"Segment {slot} volume", "flow", "reported_operating", None)
        )
        seg_specs.append(
            (f"{slot}_revenue", f"Segment {slot} revenue", "flow", "reported_operating", slot)
        )
    seg_specs += [
        ("payment_volume", "Payment volume", "flow", "reported_operating", None),
        ("overlay_revenue", "Overlay revenue", "flow", "reported_operating", None),
        ("credit_book", "Gross credit portfolio", "balance", "reported_operating", None),
    ]
    for slot_key, label, kind_t, def_id, fy1_key in seg_specs:
        if metric := hist_map.get(slot_key):
            add(
                _reported_row(
                    slot_key,
                    label,
                    def_id,
                    metric,
                    found.get(metric, []),
                    periods,
                    breaks,
                    kind=cast(Literal["flow", "balance"], kind_t),
                    unit=money_unit,
                    expected_ytd=rev_done,
                    base_fy1=fy1(fy1_key) if fy1_key else None,
                    has_implied_q4=has_implied_q4,
                )
            )
    if "seg_a_revenue" in by_key and "seg_a_volume" in by_key:
        add(
            _derived_ratio(
                "seg_a_take_rate",
                "Primary segment revenue / volume",
                "derived_operating_ratio",
                by_key["seg_a_revenue"],
                by_key["seg_a_volume"],
                columns,
            )
        )

    add(
        _reported_row(
            "cost_of_revenue",
            "Cost of revenue (GAAP, incl. D&A)",
            "gaap_inc_da",
            "fin:cost_of_revenue",
            found.get("fin:cost_of_revenue", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    gp = add(
        _reported_row(
            "gross_profit",
            "Gross profit (GAAP, incl. D&A)",
            "gaap_inc_da",
            "fin:gross_profit",
            found.get("fin:gross_profit", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    add(
        _derived_ratio(
            "gross_margin", "Gross margin (GAAP, incl. D&A)", "gaap_inc_da_ratio", gp, rev, columns
        )
    )

    sm_facts = found.get("fin:sales_and_marketing", [])
    ga_facts = found.get("fin:general_and_administrative", [])
    if sm_facts and ga_facts:
        add(
            _reported_row(
                "sales_and_marketing",
                "Sales and marketing (GAAP, incl. D&A)",
                "gaap_inc_da",
                "fin:sales_and_marketing",
                sm_facts,
                periods,
                breaks,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )
        add(
            _reported_row(
                "general_and_administrative",
                "General and administrative (GAAP, incl. D&A)",
                "gaap_inc_da",
                "fin:general_and_administrative",
                ga_facts,
                periods,
                breaks,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )
    else:
        add(
            _reported_row(
                "sga",
                "Selling, general and administrative (GAAP, incl. D&A)",
                "gaap_inc_da",
                "fin:sga",
                found.get("fin:sga", []),
                periods,
                breaks,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )
    add(
        _reported_row(
            "research_and_development",
            "Research and development (GAAP, incl. D&A)",
            "gaap_inc_da",
            "fin:research_and_development",
            found.get("fin:research_and_development", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    if prov_metric := hist_map.get("opex_provision"):
        add(
            _reported_row(
                "opex_provision",
                "Provision for doubtful accounts",
                "gaap_inc_da",
                prov_metric,
                found.get(prov_metric, []),
                periods,
                breaks,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )

    ebit = add(
        _reported_row(
            "ebit",
            "GAAP operating income",
            "gaap_inc_da",
            "fin:operating_income",
            found.get("fin:operating_income", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("ebit"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(
        _derived_ratio(
            "ebit_margin", "GAAP operating margin", "gaap_inc_da_ratio", ebit, rev, columns
        )
    )

    cfo = add(
        _reported_row(
            "cfo",
            "Operating cash flow",
            "gaap_cf",
            "fin:net_cash_from_operating",
            found.get("fin:net_cash_from_operating", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    capex = add(
        _reported_row(
            "capex",
            "Capital expenditure",
            "gaap_cf",
            "fin:capital_expenditure",
            found.get("fin:capital_expenditure", []),
            periods,
            breaks,
            sign=-1,
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("capex"),
            has_implied_q4=has_implied_q4,
        )
    )
    sbc = add(
        _reported_row(
            "sbc",
            "Stock-based compensation",
            "gaap_cf",
            "fin:stock_based_compensation",
            found.get("fin:stock_based_compensation", []),
            periods,
            breaks,
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("sbc"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(
        _derived_sum(
            "owner_fcf",
            "Owner levered FCF (CFO - Capex - SBC)",
            "owner_levered_fcf",
            [(cfo, 1), (capex, -1), (sbc, -1)],
            columns,
            unit=money_unit,
        )
    )
    if adj_metric := hist_map.get("adjusted_fcf"):
        add(
            _reported_row(
                "adjusted_fcf",
                "Adjusted free cash flow (company non-GAAP)",
                "adjusted_fcf",
                adj_metric,
                found.get(adj_metric, []),
                periods,
                breaks,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )

    return {
        "schema": SCHEMA,
        "as_of": on,
        "case": "base",
        "currency": currency,
        "columns": columns,
        "rows": rows,
        "breaks": breaks,
    }
