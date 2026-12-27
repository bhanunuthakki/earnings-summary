"""``calc.*``: derived facts from admitted inputs, with the formula and inputs recorded.

The agent never does arithmetic. A derived value comes from a registered formula over
facts that ``facts.get`` resolved, and the stored row names every input fact.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, cast

from kernel import facts
from kernel.facts import EX_ITEMS, ResolvedFact
from kernel.store import KernelStore

EXTRACTOR = "kernel.calc"
CURRENCY = "currency"  # a formula unit: the inputs' own reporting currency
_ISO_CURRENCY = re.compile(r"[A-Z]{3}")
Series = Mapping[tuple[str, str | None], ResolvedFact]
Inputs = list[tuple[str, ResolvedFact]]
Compute = Callable[[Sequence[Series], str, str | None], tuple[float, Inputs] | str]
# One pick: (input index, years back, role, failure reason, the value must be nonzero).
Pick = tuple[int, int, str, str, bool]
# A formula and the input that means something else for a lender: its cost of revenue holds
# funding and credit losses, and loans and deposits move its operating cash flow.
NOT_FOR_LENDERS = {
    "gross_margin@1": "fin:cost_of_revenue",
    "ocf_to_net_income@1": "fin:net_cash_from_operating",
}
# The ``dcf`` engines that value a credit book: they mark a lender its sector does not (MELI).
CREDIT_ENGINES = frozenset({"bank_excess_return", "fintech_sotp", "meli_sotp", "platform_fcfe"})


@dataclass(frozen=True)
class Derivation:
    formula_id: str
    period_end: str
    period_type: str | None
    value: float
    unit: str
    display: str
    inputs: tuple[tuple[str, ResolvedFact], ...]

    @property
    def captured_at(self) -> str | None:
        clocks = [fact.captured_at for _, fact in self.inputs]
        return None if any(clock is None for clock in clocks) else max(str(c) for c in clocks)

    @property
    def currency(self) -> str | None:
        """The result's own currency, or the one currency behind a percentage or ratio."""
        if _ISO_CURRENCY.fullmatch(self.unit):
            return self.unit
        if self.unit not in PROPORTIONS:
            return None
        known = {_iso(fact.currency, fact.unit) for _, fact in self.inputs} - {None}
        return known.pop() if len(known) == 1 else None

    def inputs_json(self) -> str:
        return json.dumps(
            {
                "formula": self.formula_id,
                "display": self.display,
                "inputs": [
                    {
                        "role": role,
                        "fact_id": fact.fact_id,
                        "metric_key": fact.metric_key,
                        "period_end": fact.period_end,
                        "period_type": fact.period_type,
                        "value": fact.value,
                    }
                    for role, fact in self.inputs
                ],
            },
            sort_keys=True,
        )


@dataclass(frozen=True)
class Failure:
    formula_id: str
    period_end: str
    reason: str


@dataclass(frozen=True)
class Formula:
    inputs: tuple[str, ...]
    unit: str
    display: str
    compute: Compute


def _iso(currency: object, unit: object) -> str | None:
    """The ISO code a fact states, in its currency or as its unit."""
    stated = (str(text or "") for text in (currency, unit))
    return next((text for text in stated if _ISO_CURRENCY.fullmatch(text)), None)


def _date(text: str) -> dt.date:
    return dt.date.fromisoformat(text[:10])


def _year_ago(series: Series, period_end: str, period_type: str | None) -> ResolvedFact | None:
    target = _date(period_end)
    for (period, kind), fact in series.items():
        if kind == period_type and abs((target - _date(period)).days - 365) <= 12:
            return fact
    return None


def _roe(
    series: Sequence[Series], period_end: str, period_type: str | None, *, average: bool = False
) -> tuple[float, Inputs] | str:
    net_income, equity = series
    equity_fact = equity.get((period_end, period_type))
    if equity_fact is None or not equity_fact.value:
        return "no_equity"
    opening = _year_ago(equity, period_end, period_type) if average else None
    if average and (opening is None or not opening.value):
        return "no_year_ago_equity"
    end = _date(period_end)
    window = sorted(
        (
            fact
            for (period, kind), fact in net_income.items()
            if (kind or "").startswith("Q") and 0 <= (end - _date(period)).days <= 300
        ),
        key=lambda fact: fact.period_end,
    )[-4:]
    if (
        len(window) < 4
        or window[-1].period_end != period_end
        or any(f.value is None for f in window)
    ):
        return "no_ttm_window"
    total = sum(float(fact.value or 0.0) for fact in window)
    inputs: Inputs = [("net_income", fact) for fact in window] + [("equity", equity_fact)]
    if opening is None:
        return total / float(equity_fact.value) * 100.0, inputs
    mean = (float(equity_fact.value) + float(opening.value or 0.0)) / 2.0
    return total / mean * 100.0, [*inputs, ("equity_year_ago", opening)]


def _roe_average(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    return _roe(series, period_end, period_type, average=True)


def _back(
    level: Series, period_end: str, period_type: str | None, years: int
) -> ResolvedFact | None:
    fact = level.get((period_end, period_type))
    for _ in range(years):
        fact = fact and _year_ago(level, fact.period_end, period_type)
    return fact


def _expression(
    picks: Callable[[int], list[Pick]], combine: Callable[[list[float]], float | str]
) -> Compute:
    """A formula as its picks, checked in order, and one arithmetic step over their values
    (in pick order). Inputs are recorded by input, then by years back."""

    def compute(series: Sequence[Series], period_end: str, period_type: str | None):
        chosen = picks(len(series))
        used: list[tuple[int, int, str, ResolvedFact]] = []
        for index, years, role, reason, nonzero in chosen:
            fact = _back(series[index], period_end, period_type, years)
            if fact is None or fact.value is None or (nonzero and not fact.value):
                return reason
            used.append((index, years, role, fact))
        value = combine([float(fact.value or 0.0) for *_, fact in used])
        if isinstance(value, str):
            return value
        return value, [(role, fact) for *_, role, fact in sorted(used, key=lambda u: u[:2])]

    return compute


_NOW = (0, 0, "value", "no_current_value", False)
_yoy = _expression(
    lambda _: [_NOW, (0, 1, "year_ago", "no_year_ago_value", True)],
    lambda v: (v[0] / v[1] - 1.0) * 100.0,
)
_change_bps = _expression(
    lambda _: [_NOW, (0, 1, "value_year_ago", "no_year_ago_value", False)],
    lambda v: (v[0] - v[1]) * 100.0,
)


def _slowed(v: list[float]) -> float | str:
    """How much year-over-year growth slowed, from three levels a year apart."""
    growth_before = v[1] / v[2] - 1.0
    if not growth_before:
        return "no_year_ago_growth"
    return -((v[0] / v[1] - 1.0) / growth_before - 1.0) * 100.0


_decel = _expression(
    lambda _: [
        _NOW,
        (0, 1, "year_ago", "no_year_ago_value", True),
        (0, 2, "two_years_ago", "no_two_years_ago_value", True),
    ],
    _slowed,
)


def _ratio_picks(count: int) -> list[Pick]:
    denominator: Pick = (count - 1, 0, "denominator", "no_denominator", True)
    return [denominator, *((i, 0, "numerator", "no_numerator", False) for i in range(count - 1))]


def _numerators_over(v: list[float]) -> float:
    return sum(v[1:], 0.0) / v[0] * 100.0


_ratio = _expression(_ratio_picks, _numerators_over)
_negated_ratio = _expression(_ratio_picks, lambda v: -_numerators_over(v))
_annualized_roe = _expression(_ratio_picks, lambda v: _numerators_over(v) * 4.0)
_ratio_over_positive = _expression(  # over a loss the ratio means nothing
    _ratio_picks, lambda v: "nonpositive_denominator" if v[0] <= 0 else _numerators_over(v)
)


_after_cost = _expression(
    lambda _: [
        (1, 0, "denominator", "no_denominator", True),
        (0, 0, "cost_of_revenue", "no_numerator", False),
    ],
    lambda v: "nonpositive_cost_of_revenue" if v[1] <= 0 else (v[0] - v[1]) / v[0] * 100.0,
)


def _gross_margin(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    """The stated gross profit over revenue; with none stated, revenue less cost of revenue."""
    revenue, gross, cost = series
    stated = _ratio((gross, revenue), period_end, period_type)
    if stated != "no_numerator":
        return stated
    return _after_cost((cost, revenue), period_end, period_type)


_sum = _expression(lambda n: [(i, 0, "term", "no_input", False) for i in range(n)], sum)
_sum_change = _expression(  # change in a sum of levels over a year, in the levels' own unit
    lambda n: [
        pick
        for i in range(n)
        for pick in (
            (i, 0, "value", "no_current_value", False),
            (i, 1, "year_ago", "no_year_ago_value", False),
        )
    ],
    lambda v: sum((now - before for now, before in zip(v[::2], v[1::2], strict=True)), 0.0),
)


def ttm_window(level: Series, period_end: str) -> list[ResolvedFact] | None:
    """The four adjacent fiscal quarters ending at ``period_end``, or None."""
    quarters = sorted(
        (fact for (_, kind), fact in level.items() if (kind or "").startswith("Q")),
        key=lambda fact: fact.period_end,
    )
    window = [fact for fact in quarters if fact.period_end <= period_end][-4:]
    if len(window) < 4 or window[-1].period_end[:10] != period_end[:10]:
        return None
    gaps = [(_date(b.period_end) - _date(a.period_end)).days for a, b in pairwise(window)]
    if any(not 80 <= gap <= 100 for gap in gaps) or any(f.value is None for f in window):
        return None
    return window


def _ttm_fcf_margin(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    """Trailing four quarters of (operating cash flow + capex) / revenue, as legacy did."""
    operating, capex, revenue = (ttm_window(part, period_end) for part in series)
    if operating is None or capex is None or revenue is None:
        return "no_ttm_window"
    if any(float(fact.value or 0.0) > 0 for fact in capex):
        return "capital_expenditure_requires_signed_outflow"
    total = sum(float(fact.value or 0.0) for fact in revenue)
    if total <= 0:
        return "nonpositive_denominator"
    cash = sum(float(f.value or 0.0) for f in operating) + sum(float(f.value or 0.0) for f in capex)
    inputs: Inputs = (
        [("operating_cash_flow", f) for f in operating]
        + [("capital_expenditure", f) for f in capex]
        + [("revenue", f) for f in revenue]
    )
    return cash / total * 100.0, inputs


def _ttm_sum(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    """The trailing four quarters of every input, added (free cash flow = OCF + capex)."""
    windows = [ttm_window(part, period_end) for part in series]
    if any(window is None for window in windows):
        return "no_ttm_window"
    used: Inputs = [(f"input{i}", f) for i, window in enumerate(windows) for f in window or []]
    return sum(float(fact.value or 0.0) for _, fact in used), used


# --- Soft-rule operations (legacy src/compute/soft_rule_evaluator.py and thesis_metric_series.py).
# Each wraps an operand: a bare metric key read as stated, or another formula id.

SAME = "same"  # a formula unit: the unit its inputs share
PROPORTIONS = frozenset({"percent", "ratio", "pp", "bps"})
_UNIT_JUMP = 1000.0  # legacy: a larger step between adjacent prints is a scale error
Key = tuple[str, str | None]


def _quarter_before(level: Series, period_end: str) -> Key | None:
    """The adjacent earlier fiscal quarter (80-100 days before) on file."""
    day = _date(period_end)
    for key in sorted(level, reverse=True):
        if (key[1] or "").startswith("Q") and 80 <= (day - _date(key[0])).days <= 100:
            return key
    return None


def _year_before(level: Series, period_end: str, period_type: str | None) -> Key | None:
    fact = _year_ago(level, period_end, period_type)
    return None if fact is None else (fact.period_end, fact.period_type)


def _level(series: Sequence[Series], period_end: str, period_type: str | None):
    fact = series[0].get((period_end, period_type))
    if fact is None or fact.value is None:
        return "no_value"
    return float(fact.value), [("value", fact)]


def _tagged(role: str, used: Inputs) -> Inputs:
    return [(f"{role}:{name}", fact) for name, fact in used]


def _pair(
    inner: Compute, series: Sequence[Series], now: Key, before: Key | None, missing: str
) -> tuple[float, float, Inputs, Inputs] | str:
    """The operand at ``now`` and at ``before``."""
    if before is None:
        return missing
    current, earlier = inner(series, *now), inner(series, *before)
    if isinstance(current, str):
        return current
    if isinstance(earlier, str):
        return f"{missing.removeprefix('no_')}_{earlier}"
    return current[0], earlier[0], current[1], earlier[1]


def _delta(inner: Compute) -> Compute:
    """The change from the adjacent earlier quarter (legacy ``derived: "delta"``, net adds).

    Legacy guards a delta over a cumulative series: a fall, or a step of more than 1000x,
    is a data error, so no delta is computed. The kernel checks the two quarters it uses.
    """

    def compute(series: Sequence[Series], period_end: str, period_type: str | None):
        got = _pair(
            inner,
            series,
            (period_end, period_type),
            _quarter_before(series[0], period_end),
            "no_prior_quarter",
        )
        if isinstance(got, str):
            return got
        now, before, used, earlier = got
        low, high = sorted((abs(now), abs(before)))
        if (high > _UNIT_JUMP) if low == 0 else high / low > _UNIT_JUMP:
            return "unit_discontinuity"
        if now < before:
            return "cumulative_level_fell"
        return now - before, used + _tagged("prior_quarter", earlier)

    return compute


def _yoy_pp(inner: Compute, check_units: bool) -> Compute:
    """A percentage's change from a year earlier, in points (legacy ``yoy_pp``)."""

    def compute(series: Sequence[Series], period_end: str, period_type: str | None):
        got = _pair(
            inner,
            series,
            (period_end, period_type),
            _year_before(series[0], period_end, period_type),
            "no_year_ago_value",
        )
        if isinstance(got, str):
            return got
        now, before, used, earlier = got
        if check_units and any(fact.unit not in PROPORTIONS for _, fact in used + earlier):
            return "yoy_pp_requires_percentage_input"
        return now - before, used + _tagged("year_ago", earlier)

    return compute


def _growth(inner: Compute, series: Sequence[Series], key: Key) -> tuple[float, Inputs] | str:
    got = _pair(inner, series, key, _year_before(series[0], *key), "no_year_ago_value")
    if isinstance(got, str):
        return got
    now, before, used, earlier = got
    if not before:
        return "zero_year_ago_value"
    return (now / before - 1.0) * 100.0, used + _tagged("year_ago", earlier)


def _decel_bps(inner: Compute) -> Compute:
    """How much year-over-year growth slowed from the quarter before, in basis points
    (legacy ``series_decel``: positive means growth slowed)."""

    def compute(series: Sequence[Series], period_end: str, period_type: str | None):
        before = _quarter_before(series[0], period_end)
        if before is None:
            return "no_prior_quarter"
        now, earlier = (
            _growth(inner, series, (period_end, period_type)),
            _growth(inner, series, before),
        )
        if isinstance(now, str):
            return now
        if isinstance(earlier, str):
            return f"prior_quarter_{earlier}"
        return (earlier[0] - now[0]) * 100.0, now[1] + _tagged("prior_quarter", earlier[1])

    return compute


def _trend(inner: Compute, lookback: int, horizon: int, high: bool) -> Compute:
    """Legacy ``trajectory``: a least-squares line through the last ``lookback`` adjacent
    quarters, projected 1..``horizon`` quarters ahead. The value is the lowest projection
    (``high``: the highest), so a comparator against it asks whether any projection trips."""

    def compute(series: Sequence[Series], period_end: str, period_type: str | None):
        keys: list[Key] = [(period_end, period_type)]
        while len(keys) < lookback:
            before = _quarter_before(series[0], keys[-1][0])
            if before is None:
                return "no_lookback_window"
            keys.append(before)
        values: list[float] = []
        used: Inputs = []
        for index, key in enumerate(reversed(keys)):
            got = inner(series, *key)
            if isinstance(got, str):
                return f"lookback_{got}"
            values.append(got[0])
            used += _tagged(f"print{index + 1}", got[1])
        mean_x, mean_y = (lookback - 1) / 2.0, sum(values) / lookback
        spread = sum((x - mean_x) ** 2 for x in range(lookback))
        slope = sum((x - mean_x) * (y - mean_y) for x, y in enumerate(values)) / spread
        projected = [mean_y + slope * (lookback - 1 + h - mean_x) for h in range(1, horizon + 1)]
        return (max(projected) if high else min(projected)), used

    return compute


def _ttm_ratio(mixed_basis: bool) -> Compute:
    """Legacy ``ttm_ratio``: four adjacent quarters of a money numerator over the same
    four quarters of a money denominator, x 100. Bases must agree unless the owner allows
    a mixed basis (a reconciled non-GAAP figure over GAAP revenue)."""

    def compute(series: Sequence[Series], period_end: str, period_type: str | None):
        numerator, denominator = (ttm_window(part, period_end) for part in series)
        if numerator is None or denominator is None:
            return "no_ttm_window"
        if [f.period_end[:10] for f in numerator] != [f.period_end[:10] for f in denominator]:
            return "expression_exact_period_mismatch"
        both = numerator + denominator
        if any(f.unit in PROPORTIONS for f in both):  # a growth rate names its basis currency
            return "ttm_ratio_requires_monetary_inputs"
        if len({f.currency or f.unit for f in both}) != 1 or not all(
            _ISO_CURRENCY.fullmatch(f.currency or f.unit or "") for f in both
        ):
            return "ttm_ratio_requires_monetary_inputs"
        if not mixed_basis and len({f.basis for f in both}) != 1:
            return "expression_accounting_basis_mismatch"
        total = sum(float(f.value or 0.0) for f in denominator)
        if total <= 0:
            return "nonpositive_ttm_denominator"
        value = sum(float(f.value or 0.0) for f in numerator) / total * 100.0
        return value, [("numerator", f) for f in numerator] + [
            ("denominator", f) for f in denominator
        ]

    return compute


def _difference(series: Sequence[Series], period_end: str, period_type: str | None):
    left, right = (part.get((period_end, period_type)) for part in series)
    if left is None or left.value is None:
        return "no_left_value"
    if right is None or right.value is None:
        return "no_right_value"
    return float(left.value) - float(right.value), [("left", left), ("right", right)]


def _operand(formula_id: str) -> Formula | None:
    """A formula, or a bare metric key read as stated."""
    if "@" not in formula_id:
        return Formula((formula_id,), SAME, formula_id, _level) if formula_id else None
    return formula(formula_id)


def _wrapped(formula_id: str) -> Formula | None:
    """``delta@1:``, ``yoy_pp@1:``, ``yoy_decel_bps@1:`` or ``trend_low@1:<L>:<H>:``
    (``trend_high``) over an operand."""
    family, _, rest = formula_id.partition(":")
    lookback = horizon = 0
    if family in ("trend_low@1", "trend_high@1"):
        parts = rest.split(":", 2)
        if len(parts) != 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            return None
        lookback, horizon, rest = int(parts[0]), int(parts[1]), parts[2]
        if lookback < 3 or horizon < 1:
            return None
    inner = _operand(rest)
    if inner is None:
        return None
    if family == "delta@1":
        display = f"({inner.display}) less the quarter before"
        return Formula(inner.inputs, inner.unit, display, _delta(inner.compute))
    if family == "yoy_pp@1":
        if inner.unit not in (SAME, *PROPORTIONS):
            return None
        unit = "pp" if inner.unit == "percent" else inner.unit
        display = f"({inner.display}) less the same a year earlier"
        return Formula(inner.inputs, unit, display, _yoy_pp(inner.compute, inner.unit == SAME))
    if family == "yoy_decel_bps@1":
        display = f"year-over-year growth of ({inner.display}) a quarter earlier less now, in bps"
        return Formula(inner.inputs, "bps", display, _decel_bps(inner.compute))
    high = family == "trend_high@1"
    display = (
        f"{'highest' if high else 'lowest'} of the next {horizon} quarters on a straight line "
        f"through the last {lookback} quarters of ({inner.display})"
    )
    return Formula(
        inner.inputs, inner.unit, display, _trend(inner.compute, lookback, horizon, high)
    )


_WRAPPERS = ("delta@1", "yoy_pp@1", "yoy_decel_bps@1", "trend_low@1", "trend_high@1")


def _combine_rule_of_40(v: list[float]) -> float | str:
    if v[0] <= 0 or v[1] < 0:
        return "nonpositive_denominator" if v[0] <= 0 else "sign_change"
    if v[3] > 0:
        return "capital_expenditure_requires_signed_outflow"
    return (v[0] / v[1] - 1.0 + (v[2] + v[3]) / v[0]) * 100.0


_rule_of_40 = _expression(
    lambda _: [
        (0, 0, "revenue", "no_current_value", False),
        (0, 1, "revenue_year_ago", "no_year_ago_value", True),
        (1, 0, "operating_cash_flow", "no_numerator", False),
        (2, 0, "capital_expenditure", "no_numerator", False),
    ],
    _combine_rule_of_40,
)


FORMULAS: dict[str, Formula] = {
    "rule_of_40@1": Formula(
        ("fin:revenue", "fin:net_cash_from_operating", "fin:capital_expenditure"),
        "percent",
        "((revenue / revenue a year earlier - 1) + (operating cash flow + capital expenditure) / revenue) x 100",
        _rule_of_40,
    ),
    "revenue_yoy@1": Formula(
        ("fin:revenue",), "percent", "(revenue / revenue a year earlier - 1) x 100", _yoy
    ),
    "operating_income_yoy@1": Formula(
        ("fin:operating_income",),
        "percent",
        "(operating income / operating income a year earlier - 1) x 100",
        _yoy,
    ),
    "operating_cash_flow_yoy@1": Formula(
        ("fin:net_cash_from_operating",),
        "percent",
        "(operating cash flow / operating cash flow a year earlier - 1) x 100",
        _yoy,
    ),
    "operating_margin@1": Formula(
        ("fin:operating_income", "fin:revenue"),
        "percent",
        "operating income / revenue x 100",
        _ratio,
    ),
    "free_cash_flow@1": Formula(
        ("fin:net_cash_from_operating", "fin:capital_expenditure"),
        CURRENCY,
        "operating cash flow + capital expenditure (capex is stored negative)",
        _sum,
    ),
    "fcf_margin@1": Formula(
        ("fin:net_cash_from_operating", "fin:capital_expenditure", "fin:revenue"),
        "percent",
        "(operating cash flow + capital expenditure) / revenue x 100",
        _ratio,
    ),
    "ttm_fcf_margin@1": Formula(
        ("fin:net_cash_from_operating", "fin:capital_expenditure", "fin:revenue"),
        "percent",
        "trailing four quarters of (operating cash flow + capital expenditure) / revenue x 100",
        _ttm_fcf_margin,
    ),
    "ttm_free_cash_flow@1": Formula(
        ("fin:net_cash_from_operating", "fin:capital_expenditure"),
        CURRENCY,
        "trailing four quarters of operating cash flow + capital expenditure",
        _ttm_sum,
    ),
    "ttm_revenue@1": Formula(
        ("fin:revenue",), CURRENCY, "trailing four quarters of revenue", _ttm_sum
    ),
    "roe_ttm@1": Formula(
        ("fin:net_income", "fin:total_stockholders_equity"),
        "percent",
        "sum of the last four quarters of net income / period-end stockholders' equity x 100",
        _roe,
    ),
    "roe_ttm_avg@1": Formula(
        ("fin:net_income", "fin:total_stockholders_equity"),
        "percent",
        "sum of the last four quarters of net income / the average of period-end and year-earlier"
        " stockholders' equity x 100",
        _roe_average,
    ),
    "gross_margin@1": Formula(
        ("fin:revenue", "fin:gross_profit", "fin:cost_of_revenue"),
        "percent",
        "gross profit / revenue x 100 (revenue - cost of revenue when no gross profit is stated)",
        _gross_margin,
    ),
    "net_margin@1": Formula(
        ("fin:net_income", "fin:revenue"), "percent", "net income / revenue x 100", _ratio
    ),
    "capex_intensity@1": Formula(
        ("fin:capital_expenditure", "fin:revenue"),
        "percent",
        "capital expenditure / revenue x 100 (capex is stored negative, so the sign flips)",
        _negated_ratio,
    ),
    "sbc_pct_revenue@1": Formula(
        ("fin:stock_based_compensation", "fin:revenue"),
        "percent",
        "stock-based compensation / revenue x 100",
        _ratio,
    ),
    "ocf_to_net_income@1": Formula(
        ("fin:net_cash_from_operating", "fin:net_income"),
        "percent",
        "operating cash flow / net income x 100",
        _ratio_over_positive,
    ),
    "effective_tax_rate@1": Formula(
        ("fin:income_tax_expense", "fin:income_before_tax"),
        "percent",
        "income tax expense / income before tax x 100",
        _ratio_over_positive,
    ),
    "roe_annualized@1": Formula(
        ("fin:net_income", "fin:total_stockholders_equity"),
        "percent",
        "quarter net income x 4 / period-end stockholders' equity x 100",
        _annualized_roe,
    ),
}

# Parametric families: ``<family>@1:<metric>`` (or ``<a>/<b>``, ``<a>+<b>``) over any metric key.
_FAMILIES: dict[str, tuple[str, str, str, Compute]] = {
    "yoy@1": (":", "percent", "({0} / {0} a year earlier - 1) x 100", _yoy),
    "ratio@1": ("/", "percent", "{0} / {1} x 100", _ratio),
    "change_bps@1": (":", "bps", "({0} - {0} a year earlier) x 100", _change_bps),
    "decel@1": (
        ":",
        "percent",
        "-(growth of {0} / its growth a year earlier - 1) x 100; positive means growth slowed",
        _decel,
    ),
    "sum_change_pp@1": ("+", "pp", "({0}) - (the same sum a year earlier)", _sum_change),
    "ttm_ratio@1": (
        "/",
        "percent",
        "trailing four quarters of {0} / the same four quarters of {1} x 100",
        _ttm_ratio(False),
    ),
    "ttm_ratio_mixed@1": (
        "/",
        "percent",
        "trailing four quarters of {0} / the same four quarters of {1} x 100 (mixed basis)",
        _ttm_ratio(True),
    ),
    "difference@1": (",", SAME, "{0} - {1}", _difference),
}
_TWO_INPUTS = ("ttm_ratio@1", "ttm_ratio_mixed@1", "difference@1")


EX_ITEMS_FORMULA = "ex_items@1:"


def formula(formula_id: str) -> Formula | None:
    """A registered formula, or a parametric one such as ``yoy@1:kpi:AMZN:aws_net_sales``.

    ``ex_items@1:<formula>`` is that formula over each financial input excluding the one-time
    items its release discloses (``ex_items:<metric>``); a quarter without one uses the
    reported figure.
    """
    if formula_id in FORMULAS:
        return FORMULAS[formula_id]
    if formula_id.startswith(EX_ITEMS_FORMULA):
        inner = formula(formula_id.removeprefix(EX_ITEMS_FORMULA))
        if inner is None or formula_id.count(EX_ITEMS_FORMULA) > 1:
            return None
        inputs = tuple(EX_ITEMS + m if m.startswith("fin:") else m for m in inner.inputs)
        display = f"{inner.display}, excluding the one-time items the release discloses"
        return Formula(inputs, inner.unit, display, inner.compute)
    family, _, args = formula_id.partition(":")
    if family in _WRAPPERS:
        return _wrapped(formula_id)
    spec = _FAMILIES.get(family)
    if spec is None or not args:
        return None
    separator, unit, display, compute = spec
    inputs = tuple(args.split(separator)) if separator != ":" else (args,)
    if any(not part for part in inputs) or len(inputs) > 3:
        return None
    if family in _TWO_INPUTS and len(inputs) != 2:
        return None
    text = display.format(*inputs) if separator != "+" else display.format(" + ".join(inputs))
    return Formula(inputs, unit, text, compute)


def metric_key(formula_id: str) -> str:
    """The derived fact's metric key: ``calc:revenue_yoy`` or ``calc:yoy:kpi:AMZN:aws_net_sales``."""
    family, _, args = formula_id.partition(":")
    return f"calc:{family.split('@')[0]}" + (f":{args}" if args else "")


def member(metric: str) -> tuple[str, str]:
    """``segment:revenue[product=Subscription And Circulation]`` names one member of a
    dimensioned series: (metric key, its dimensions as stored). A plain key reads the
    undimensioned figure."""
    key, _, rest = metric.partition("[")
    if not rest.endswith("]") or "=" not in rest:
        return metric, "{}"
    pairs = dict(part.split("=", 1) for part in rest[:-1].split(";"))
    return key, json.dumps(pairs, sort_keys=True)


def series(
    store: KernelStore, ticker: str, metric: str, currency: str | None = None
) -> dict[tuple[str, str | None], ResolvedFact]:
    """All admitted periods of one metric. The first metric key wins a shared period.
    ``currency`` reads only the figures stated in that currency.

    For ``ex_items:<metric>`` a period the release states no such figure for takes the
    reported ``<metric>``: without a disclosed item the two are the same figure.
    """
    result: dict[tuple[str, str | None], ResolvedFact] = {}
    key, dims = member(metric)
    for fact in facts.get(store, ticker, [key], currency=currency).facts:
        if fact.dims == dims:
            result.setdefault((fact.period_end, fact.period_type), fact)
    if metric.startswith(EX_ITEMS):
        return {**series(store, ticker, metric.removeprefix(EX_ITEMS), currency), **result}
    return result


# --- The currency a figure is in: a percentage's is that of the money behind it.

BASIS_DEPTH = 3  # how many derivations deep the money behind a figure is looked for
# A growth rate depends on the currency it is measured in; a margin of two amounts does not.
_GROWTH = re.compile(r"(?:^|[:_])(?:yoy(?!_pp)|growth|decel|rule_of_40)")


def currency_sensitive(metric: str, unit: str | None) -> bool:
    """Whether naming another currency would misstate the figure: money, or a growth rate."""
    return unit not in PROPORTIONS or _GROWTH.search(metric) is not None


def measure(unit: str | None, currency: str | None) -> str | None:
    """What a figure is counted in: a proportion's own unit, for the currency stored on it is only
    the one behind it; else the currency; else the unit."""
    return unit if unit in PROPORTIONS else currency or unit


def _input_ids(stored: object) -> list[int]:
    """The fact ids an ``inputs_json`` names; none for a carried derivation without them."""
    try:
        loaded: object = json.loads(str(stored or "null"))
    except ValueError:
        return []
    given = cast(dict[str, Any], loaded).get("inputs") if isinstance(loaded, dict) else None
    named = cast(list[object], given) if isinstance(given, list) else []
    ids = [cast(dict[str, Any], item).get("fact_id") for item in named if isinstance(item, dict)]
    return [i for i in ids if isinstance(i, int)]


def basis_currencies(store: KernelStore, fact_ids: Sequence[int]) -> dict[int, str]:
    """The ISO currency each fact is in, or its percentage rests on. A fact that states none
    takes the one currency its inputs share, up to ``BASIS_DEPTH`` derivations back. A derived
    financial ratio stored with no inputs (a carried legacy row) takes the currency of the
    issuer's revenue for that period. A fact with no currency to name is left out."""
    rows: dict[int, sqlite3.Row] = {}
    behind: dict[int, list[int]] = {}
    wave = set(fact_ids)
    for _ in range(BASIS_DEPTH + 1):
        found = {int(row["id"]): row for row in store.facts_by_id(sorted(wave - rows.keys()))}
        rows |= found
        behind |= {
            i: _input_ids(row["inputs_json"])
            for i, row in found.items()
            if _iso(row["currency"], row["unit"]) is None
        }
        wave = {i for fact_id in found for i in behind.get(fact_id, ())}
    revenue: dict[int, dict[str, str]] = {}  # issuer -> period end -> currency of its revenue

    def reported(row: sqlite3.Row) -> str | None:
        issuer_id = int(row["issuer_id"])
        if issuer_id not in revenue:
            held = series(store, store.ticker(issuer_id), "fin:revenue").values()
            stated = {f.period_end: _iso(f.currency, f.unit) for f in held}
            revenue[issuer_id] = {end: code for end, code in stated.items() if code}
        by_end = revenue[issuer_id]
        end = facts.nearest_end(by_end, str(row["period_end"])[:10]) if row["period_end"] else None
        return by_end[end or max(by_end)] if by_end else None

    def basis(fact_id: int, depth: int) -> str | None:
        row = rows.get(fact_id)
        if row is None:
            return None
        if stated := _iso(row["currency"], row["unit"]):
            return stated
        if behind[fact_id]:
            inputs = behind[fact_id] if depth else []
            known = {basis(i, depth - 1) for i in inputs} - {None}
            return known.pop() if len(known) == 1 else None
        key = str(row["metric_key"])
        financial = key.startswith("calc:") and ":kpi:" not in key and row["unit"] in PROPORTIONS
        return reported(row) if financial else None

    found = {fact_id: basis(fact_id, BASIS_DEPTH) for fact_id in fact_ids}
    return {fact_id: code for fact_id, code in found.items() if code}


def basis_currency(store: KernelStore, fact_id: int) -> str | None:
    """``basis_currencies`` of one fact."""
    return basis_currencies(store, [fact_id]).get(fact_id)


def run(
    formula_id: str, inputs: Sequence[Series], period_end: str, period_type: str | None
) -> Derivation | Failure:
    found = formula(formula_id)
    if found is None:
        return Failure(formula_id, period_end, "unknown_formula")
    outcome = found.compute(inputs, period_end, period_type)
    if isinstance(outcome, str):
        return Failure(formula_id, period_end, outcome)
    value, used = outcome
    monetary = {  # a derived percentage names the currency behind it, but it is not money
        f.currency or f.unit
        for _, f in used
        if (f.currency or _ISO_CURRENCY.fullmatch(f.unit or ""))
        and not (f.kind == "derived" and f.unit in PROPORTIONS)
    }
    if len(monetary) > 1:
        return Failure(formula_id, period_end, "mixed_or_unknown_currency")
    unit = found.unit
    if unit == CURRENCY:  # a money result is in its inputs' currency, never assumed USD
        currencies = {fact.currency or fact.unit for _, fact in used}
        if len(currencies) != 1 or None in currencies:
            return Failure(formula_id, period_end, "mixed_or_unknown_currency")
        unit = str(currencies.pop())
    if unit == SAME:  # a level, change or trend is in its inputs' shared unit
        units = {fact.unit for _, fact in used}
        if len(units) != 1 or None in units:
            return Failure(formula_id, period_end, "mixed_or_unknown_unit")
        unit = str(units.pop())
    return Derivation(formula_id, period_end, period_type, value, unit, found.display, tuple(used))


def derived_row(
    derivation: Derivation,
    target: Mapping[str, Any] | sqlite3.Row,
    *,
    supersedes_id: int | None,
    excerpt: str | None = None,
) -> dict[str, Any]:
    """A ``facts`` row for a derivation. ``target`` supplies issuer, metric and period identity."""
    bases = {f.basis for _, f in derivation.inputs if f.basis}
    basis = next(iter(bases)) if len(bases) == 1 else "mixed" if len(bases) > 1 else None
    return {
        "issuer_id": target["issuer_id"],
        "metric_key": target["metric_key"],
        "metric_def_version": target["metric_def_version"],
        "period_start": None,
        "period_end": derivation.period_end,
        "period_type": derivation.period_type,
        "dims_json": "{}",
        "value": derivation.value,
        "text_value": None,
        "unit": derivation.unit,
        "currency": derivation.currency,
        "scale": None,
        "basis": basis,
        "scope": None,
        "raw_label": None,
        "raw_value_text": None,
        "excerpt": excerpt,
        "speaker": None,
        "kind": "derived",
        "formula_id": derivation.formula_id,
        "inputs_json": derivation.inputs_json(),
        "document_id": None,
        "passage_id": None,
        "evidence_ref": None,
        "locator_json": None,
        "extractor": EXTRACTOR,
        "extractor_version": derivation.formula_id,
        "confidence": None,
        "captured_at": derivation.captured_at,
        "status": "admitted",
        "reason_code": None,
        "supersedes_id": supersedes_id,
        "legacy_ref": None,
    }


def _same_inputs(stored: object, derivation: Derivation) -> bool:
    """Whether a stored row's ``inputs_json`` names the figures ``derivation`` used. Fact ids do
    not count: a figure stored again under a new id is the same input. A row stored before the
    inputs carried a period type matches on the rest."""
    try:
        loaded: object = json.loads(str(stored or "null"))
    except ValueError:
        return False
    if not isinstance(loaded, dict):  # a carried legacy derivation lists its inputs another way
        return False
    spec = cast(dict[str, Any], loaded)
    if spec.get("formula") != derivation.formula_id:
        return False
    given = cast(list[dict[str, Any]], spec.get("inputs") or [])
    return len(given) == len(derivation.inputs) and all(
        (old.get("role"), old.get("metric_key"), old.get("period_end"), old.get("value"))
        == (role, fact.metric_key, fact.period_end, fact.value)
        and old.get("period_type", fact.period_type) == fact.period_type
        for old, (role, fact) in zip(given, derivation.inputs, strict=True)
    )


def _lender(store: KernelStore, issuer_id: int) -> str | None:
    """Why a ratio in ``NOT_FOR_LENDERS`` is withheld, or None for a business that does not
    lend: the engine of its DCF runs, then the publisher's sector (``risk.sync``). With no
    sector on file the business is unknown, and the ratio is withheld too."""
    ticker = store.ticker(issuer_id)
    runs = store.latest_series(ticker, "dcf", f"dcf:{ticker}:")
    quoted = store.series(f"multiples:{ticker}", latest_only=True)
    engines = {json.loads(row["detail_json"] or "{}").get("engine") for row in runs}
    sector = json.loads(quoted[0]["detail_json"] or "{}").get("sector") if quoted else None
    if engines & CREDIT_ENGINES or sector == "Financial Services":
        return "credit_or_financial_business"
    return None if sector else "business_type_unknown"


def derive_in_currency(
    store: KernelStore,
    ticker: str,
    formula: str,
    period_end: str,
    period_type: str | None,
    currency: str,
) -> tuple[int, Derivation] | Failure:
    """``derive`` on the figures the issuer states in ``currency``. When that is not its
    reporting currency, the fact is stored beside the reporting-currency one, apart from it by
    its dims (``{"currency": "USD"}``), so neither ever stands in for the other."""
    return derive(store, ticker, formula, period_end, period_type, currency=currency)


def derive(
    store: KernelStore,
    ticker: str,
    formula_id: str,
    period_end: str,
    period_type: str | None,
    *,
    currency: str | None = None,
) -> tuple[int, Derivation] | Failure:
    """``calc.run`` that stores the result as a citable derived fact (``calc:<formula>``).

    Idempotent: while the input figures stay the same, every call returns the same stored fact.
    ``period_end`` may be any date of the quarter end; the result carries the issuer's own.
    ``currency`` is that of ``derive_in_currency``.
    """
    found = formula(formula_id)
    issuer_id = store.issuer_id(ticker)
    if found is None or issuer_id is None:
        return Failure(
            formula_id, period_end, "unknown_formula" if found is None else "unknown_issuer"
        )
    period_end = facts.fact_end(store, issuer_id, period_end)
    outcome = run(
        formula_id, [series(store, ticker, m) for m in found.inputs], period_end, period_type
    )
    dims = "{}"
    if currency is not None and (isinstance(outcome, Failure) or outcome.currency != currency):
        dims = json.dumps({"currency": currency}, sort_keys=True)
        stated = [series(store, ticker, m, currency) for m in found.inputs]
        outcome = run(formula_id, stated, period_end, period_type)
    if isinstance(outcome, Failure):
        return outcome
    # a wrapper (``yoy_pp@1:``, ``ex_items@1:``) ends with the formula it wraps
    barred = next((m for name, m in NOT_FOR_LENDERS.items() if formula_id.endswith(name)), None)
    if any(fact.metric_key.removeprefix(EX_ITEMS) == barred for _, fact in outcome.inputs) and (
        reason := _lender(store, issuer_id)
    ):
        return Failure(formula_id, period_end, reason)
    key = metric_key(formula_id)
    input_ends = sorted({f.period_end[:10] for _, f in outcome.inputs if f.period_end})
    break_excerpt: str | None = None
    if len(input_ends) >= 2:
        from kernel import segments

        hits = segments.breaks_overlapping(
            store,
            ticker,
            metrics={f.metric_key for _, f in outcome.inputs},
            start=input_ends[0],
            end=input_ends[-1],
        )
        if hits:
            break_excerpt = segments.format_break_warning(hits)
    supersedes: int | None = None
    for fact in facts.get(
        store, ticker, [key], periods=[period_end], period_type=period_type
    ).facts:
        if fact.dims != dims:
            continue
        # Every stored derivation, best ranked first. When the inputs changed back, the match is
        # not the winner: a new row then supersedes the winner, so readers see current inputs.
        # An owner pick, or a carried figure that outranks every derivation, stays the winner, so
        # its match is returned as it is: a new row would lose again on every pass.
        ids = [fact.fact_id, *(other.fact_id for other in fact.alternates)]
        stored = {int(row["id"]): row for row in store.facts_by_id(ids)}
        same = [i for i in ids if _same_inputs(stored[i]["inputs_json"], outcome)]
        match = next(
            (
                i
                for i in same
                if stored[i]["unit"] == outcome.unit and stored[i]["excerpt"] == break_excerpt
            ),
            None,
        )
        stays = fact.override or stored[fact.fact_id]["extractor"] != EXTRACTOR
        if match is not None and (match == fact.fact_id or stays):
            return match, outcome
        if same:  # the winner, or the same inputs with a corrected unit or break warning
            supersedes = fact.fact_id if match is not None else same[0]
    own = not store.in_transaction  # decide before any write opens an implicit transaction
    if own:
        store.begin()
    store.ensure_metrics(
        [
            {
                "key": key,
                "family": "financial",
                "label": key[5:],
                "unit": outcome.unit if found.unit == SAME else found.unit,
                "origin": "kernel.calc",
                "notes": found.display,
            }
        ]
    )
    row = derived_row(
        outcome,
        {"issuer_id": issuer_id, "metric_key": key, "metric_def_version": formula_id},
        supersedes_id=supersedes,
        excerpt=break_excerpt,
    ) | {"dims_json": dims}
    fact_id = store.insert_one("facts", row)
    if own:
        store.commit()
    return fact_id, outcome


# --- Group formulas (``kernel.chain``): one figure over the lines of several issuers. The
# result is stored on the issuer the comparison is for, with ``dims`` naming the segment.


@dataclass(frozen=True)
class Part:
    """One input of a group formula: whose line (``issuer`` or a peer ticker), which year
    (``now`` or ``year_ago``), which measure (``line``, ``operating`` or ``company``), the
    fact, and the rate that puts it in the issuer's currency (1.0, no id, when they agree)."""

    who: str
    when: str
    measure: str
    fact: ResolvedFact
    rate: float = 1.0
    rate_id: int | None = None


def _total(parts: Sequence[Part], who: str | None, when: str, measure: str = "line") -> float:
    """The sum of the matching parts; ``who`` None means every peer (not the issuer)."""
    return sum(
        float(p.fact.value or 0.0) * p.rate
        for p in parts
        if (p.who == who if who else p.who != "issuer") and p.when == when and p.measure == measure
    )


def _peers(parts: Sequence[Part]) -> list[str] | str:
    """The peers, each with a line in both years (the same members both years)."""
    seen = {(p.who, p.when) for p in parts if p.who != "issuer" and p.measure == "line"}
    names = sorted({who for who, _ in seen})
    if any((who, when) not in seen for who in names for when in ("now", "year_ago")):
        return "peer_without_both_years"
    return names or "no_peers"


def _pct_change(now: float, before: float) -> float | str:
    """Growth of a level; an outflow stored negative (capex) grows as its size does."""
    if before == 0:
        return "no_year_ago_value"
    return "sign_change" if (now < 0) != (before < 0) else (now / before - 1.0) * 100.0


def _line_growth(parts: Sequence[Part]) -> float | str:
    return _pct_change(_total(parts, "issuer", "now"), _total(parts, "issuer", "year_ago"))


def _group_growth(parts: Sequence[Part]) -> float | str:
    peers = _peers(parts)
    if isinstance(peers, str):
        return peers
    return _pct_change(_total(parts, None, "now"), _total(parts, None, "year_ago"))


def _gap(parts: Sequence[Part]) -> float | str:
    line, group = _line_growth(parts), _group_growth(parts)
    return line if isinstance(line, str) else group if isinstance(group, str) else line - group


def _share(parts: Sequence[Part], when: str) -> float | str:
    peers = _peers(parts)
    if isinstance(peers, str):
        return peers
    own, total = _total(parts, "issuer", when), _total(parts, None, when)
    return "no_issuer_line" if own <= 0 else own / (own + total) * 100.0


def _share_change(parts: Sequence[Part]) -> float | str:
    now, before = _share(parts, "now"), _share(parts, "year_ago")
    return now if isinstance(now, str) else before if isinstance(before, str) else now - before


def _line_share(parts: Sequence[Part]) -> float | str:
    company = _total(parts, "issuer", "now", "company")
    if company <= 0:
        return "nonpositive_company_revenue"
    return _total(parts, "issuer", "now") / company * 100.0


def _line_margin(parts: Sequence[Part]) -> float | str:
    line = _total(parts, "issuer", "now")
    if line <= 0:
        return "nonpositive_line"
    return _total(parts, "issuer", "now", "operating") / line * 100.0


def _peer_margin_median(parts: Sequence[Part]) -> float | str:
    margins: list[float] = []
    for who in sorted({p.who for p in parts if p.who != "issuer" and p.measure == "operating"}):
        line = _total(parts, who, "now")
        if line > 0:
            margins.append(_total(parts, who, "now", "operating") / line * 100.0)
    return "too_few_peers" if len(margins) < 3 else statistics.median(margins)


GROUP_FORMULAS: dict[str, tuple[str, str, Callable[[Sequence[Part]], float | str]]] = {
    "line_growth@1": ("percent", "(line / line a year earlier - 1) x 100", _line_growth),
    "group_growth@1": (
        "percent",
        "(sum of the peers' lines / the same peers' lines a year earlier - 1) x 100",
        _group_growth,
    ),
    "growth_gap@1": ("pp", "line growth - the peers' aggregate growth", _gap),
    "set_share@1": (
        "percent",
        "line / (line + the peers' lines) x 100",
        lambda p: _share(p, "now"),
    ),
    "set_share_change@1": (
        "pp",
        "share of the tracked set now - the same peers' share a year earlier",
        _share_change,
    ),
    "line_share@1": ("percent", "line / company revenue x 100 (the same quarters)", _line_share),
    "line_margin@1": ("percent", "line operating income / line revenue x 100", _line_margin),
    "peer_margin_median@1": (
        "percent",
        "median of the peers' line operating income / line revenue x 100 (three or more peers)",
        _peer_margin_median,
    ),
}


def derive_group(
    store: KernelStore,
    ticker: str,
    formula_id: str,
    period_end: str,
    period_type: str | None,
    dims: Mapping[str, str],
    parts: Sequence[Part],
) -> tuple[int, float] | Failure:
    """A group formula stored as a citable derived fact on ``ticker`` (``calc:<family>``,
    ``dims`` naming the segment). Idempotent: the same inputs return the stored fact; new
    inputs for the same period and dims supersede it. Each input keeps its rate."""
    spec, issuer_id = GROUP_FORMULAS.get(formula_id), store.issuer_id(ticker)
    if spec is None or issuer_id is None:
        reason = "unknown_formula" if spec is None else "unknown_issuer"
        return Failure(formula_id, period_end, reason)
    unit, display, compute = spec
    value = compute(parts)
    if isinstance(value, str):
        return Failure(formula_id, period_end, value)
    ordered = sorted(parts, key=lambda p: (p.who != "issuer", p.who, p.when, p.measure))
    roles = [(f"{p.who}:{p.when}:{p.measure}", p) for p in ordered]
    inputs = json.dumps(
        {
            "formula": formula_id,
            "display": display,
            "inputs": [
                {
                    "role": role,
                    "fact_id": p.fact.fact_id,
                    "metric_key": p.fact.metric_key,
                    "period_end": p.fact.period_end,
                    "value": p.fact.value,
                    "rate": p.rate,
                    "rate_series_id": p.rate_id,
                }
                for role, p in roles
            ],
        },
        sort_keys=True,
    )
    key, dims_json = metric_key(formula_id), json.dumps(dict(dims), sort_keys=True)
    same = [
        row
        for row in store.admitted_facts(issuer_id, [key])
        if row["dims_json"] == dims_json and str(row["period_end"]) == period_end
    ]
    latest = max(same, key=lambda row: int(row["id"]), default=None)
    if latest is not None and latest["inputs_json"] == inputs and latest["value"] == value:
        return int(latest["id"]), value
    derivation = Derivation(
        formula_id, period_end, period_type, value, unit, display,
        tuple((role, p.fact) for role, p in roles),
    )  # fmt: skip
    target = {"issuer_id": issuer_id, "metric_key": key, "metric_def_version": formula_id}
    row = derived_row(
        derivation, target, supersedes_id=None if latest is None else int(latest["id"])
    ) | {"dims_json": dims_json, "inputs_json": inputs}
    own = not store.in_transaction
    if own:
        store.begin()
    store.ensure_metrics(
        [{"key": key, "family": "financial", "label": key[5:], "unit": unit,
          "origin": "kernel.calc", "notes": display}]
    )  # fmt: skip
    fact_id = store.insert_one("facts", row)
    if own:
        store.commit()
    return fact_id, value
