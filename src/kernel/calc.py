"""``calc.*``: derived facts from admitted inputs, with the formula and inputs recorded.

The agent never does arithmetic. A derived value comes from a registered formula over
facts that ``facts.get`` resolved, and the stored row names every input fact.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from kernel import facts
from kernel.facts import EX_ITEMS, ResolvedFact
from kernel.store import KernelStore

EXTRACTOR = "kernel.calc"
CURRENCY = "currency"  # a formula unit: the inputs' own reporting currency
_ISO_CURRENCY = re.compile(r"[A-Z]{3}")
Series = Mapping[tuple[str, str | None], ResolvedFact]
Inputs = list[tuple[str, ResolvedFact]]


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
    compute: Callable[[Sequence[Series], str, str | None], tuple[float, Inputs] | str]


def _date(text: str) -> dt.date:
    return dt.date.fromisoformat(text[:10])


def _year_ago(series: Series, period_end: str, period_type: str | None) -> ResolvedFact | None:
    target = _date(period_end)
    for (period, kind), fact in series.items():
        if kind == period_type and abs((target - _date(period)).days - 365) <= 12:
            return fact
    return None


def _roe(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    net_income, equity = series
    equity_fact = equity.get((period_end, period_type))
    if equity_fact is None or not equity_fact.value:
        return "no_equity"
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
    return total / float(equity_fact.value) * 100.0, inputs


def _decel(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    """How much year-over-year growth slowed, from three levels a year apart."""
    (level,) = series
    current = level.get((period_end, period_type))
    prior = _year_ago(level, period_end, period_type)
    if current is None or current.value is None:
        return "no_current_value"
    if prior is None or not prior.value:
        return "no_year_ago_value"
    earlier = _year_ago(level, prior.period_end, period_type)
    if earlier is None or not earlier.value:
        return "no_two_years_ago_value"
    growth = current.value / prior.value - 1.0
    growth_before = prior.value / earlier.value - 1.0
    if not growth_before:
        return "no_year_ago_growth"
    return -(growth / growth_before - 1.0) * 100.0, [
        ("value", current),
        ("year_ago", prior),
        ("two_years_ago", earlier),
    ]


def _change_bps(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    (level,) = series
    current = level.get((period_end, period_type))
    prior = _year_ago(level, period_end, period_type)
    if current is None or current.value is None:
        return "no_current_value"
    if prior is None or prior.value is None:
        return "no_year_ago_value"
    return (current.value - prior.value) * 100.0, [("value", current), ("value_year_ago", prior)]


def _yoy(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    (level,) = series
    current = level.get((period_end, period_type))
    prior = _year_ago(level, period_end, period_type)
    if current is None or current.value is None:
        return "no_current_value"
    if prior is None or not prior.value:
        return "no_year_ago_value"
    return (current.value / prior.value - 1.0) * 100.0, [("value", current), ("year_ago", prior)]


def _ratio(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    *numerators, denominator = series
    base = denominator.get((period_end, period_type))
    if base is None or not base.value:
        return "no_denominator"
    used: Inputs = []
    total = 0.0
    for numerator in numerators:
        part = numerator.get((period_end, period_type))
        if part is None or part.value is None:
            return "no_numerator"
        used.append(("numerator", part))
        total += part.value
    return total / base.value * 100.0, [*used, ("denominator", base)]


def _sum(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    used: Inputs = []
    for part in series:
        fact = part.get((period_end, period_type))
        if fact is None or fact.value is None:
            return "no_input"
        used.append(("term", fact))
    return sum(float(fact.value or 0.0) for _, fact in used), used


def _sum_change(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    """Change in a sum of levels over a year, in the levels' own unit (pp for percents)."""
    used: Inputs = []
    total = 0.0
    for part in series:
        current = part.get((period_end, period_type))
        prior = _year_ago(part, period_end, period_type)
        if current is None or current.value is None:
            return "no_current_value"
        if prior is None or prior.value is None:
            return "no_year_ago_value"
        used += [("value", current), ("year_ago", prior)]
        total += current.value - prior.value
    return total, used


def _negated(
    compute: Callable[[Sequence[Series], str, str | None], tuple[float, Inputs] | str],
) -> Callable[[Sequence[Series], str, str | None], tuple[float, Inputs] | str]:
    def run(series: Sequence[Series], period_end: str, period_type: str | None):
        outcome = compute(series, period_end, period_type)
        return outcome if isinstance(outcome, str) else (-outcome[0], outcome[1])

    return run


def _annualized_roe(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    outcome = _ratio(series, period_end, period_type)
    return outcome if isinstance(outcome, str) else (outcome[0] * 4.0, outcome[1])


def _ttm_window(level: Series, period_end: str) -> list[ResolvedFact] | None:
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
    operating, capex, revenue = (_ttm_window(part, period_end) for part in series)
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


FORMULAS: dict[str, Formula] = {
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
    "roe_ttm@1": Formula(
        ("fin:net_income", "fin:total_stockholders_equity"),
        "percent",
        "sum of the last four quarters of net income / period-end stockholders' equity x 100",
        _roe,
    ),
    "gross_margin@1": Formula(
        ("fin:gross_profit", "fin:revenue"), "percent", "gross profit / revenue x 100", _ratio
    ),
    "net_margin@1": Formula(
        ("fin:net_income", "fin:revenue"), "percent", "net income / revenue x 100", _ratio
    ),
    "capex_intensity@1": Formula(
        ("fin:capital_expenditure", "fin:revenue"),
        "percent",
        "capital expenditure / revenue x 100 (capex is stored negative, so the sign flips)",
        _negated(_ratio),
    ),
    "roe_annualized@1": Formula(
        ("fin:net_income", "fin:total_stockholders_equity"),
        "percent",
        "quarter net income x 4 / period-end stockholders' equity x 100",
        _annualized_roe,
    ),
}

# Parametric families: ``<family>@1:<metric>`` (or ``<a>/<b>``, ``<a>+<b>``) over any metric key.
_FAMILIES: dict[
    str,
    tuple[str, str, str, Callable[[Sequence[Series], str, str | None], tuple[float, Inputs] | str]],
] = {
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
}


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
    spec = _FAMILIES.get(family)
    if spec is None or not args:
        return None
    separator, unit, display, compute = spec
    inputs = tuple(args.split(separator)) if separator != ":" else (args,)
    if any(not part for part in inputs) or len(inputs) > 3:
        return None
    text = display.format(*inputs) if separator != "+" else display.format(" + ".join(inputs))
    return Formula(inputs, unit, text, compute)


def metric_key(formula_id: str) -> str:
    """The derived fact's metric key: ``calc:revenue_yoy`` or ``calc:yoy:kpi:AMZN:aws_net_sales``."""
    family, _, args = formula_id.partition(":")
    return f"calc:{family.split('@')[0]}" + (f":{args}" if args else "")


def series(
    store: KernelStore, ticker: str, metric: str
) -> dict[tuple[str, str | None], ResolvedFact]:
    """All admitted periods of one metric. The first metric key wins a shared period.

    For ``ex_items:<metric>`` a period the release states no such figure for takes the
    reported ``<metric>``: without a disclosed item the two are the same figure.
    """
    result: dict[tuple[str, str | None], ResolvedFact] = {}
    for fact in facts.get(store, ticker, [metric]).facts:
        if fact.dims == "{}":
            result.setdefault((fact.period_end, fact.period_type), fact)
    if metric.startswith(EX_ITEMS):
        return {**series(store, ticker, metric.removeprefix(EX_ITEMS)), **result}
    return result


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
    unit = found.unit
    if unit == CURRENCY:  # a money result is in its inputs' currency, never assumed USD
        currencies = {fact.currency or fact.unit for _, fact in used}
        if len(currencies) != 1 or None in currencies:
            return Failure(formula_id, period_end, "mixed_or_unknown_currency")
        unit = str(currencies.pop())
    return Derivation(formula_id, period_end, period_type, value, unit, found.display, tuple(used))


def derived_row(
    derivation: Derivation, target: Mapping[str, Any] | sqlite3.Row, *, supersedes_id: int | None
) -> dict[str, Any]:
    """A ``facts`` row for a derivation. ``target`` supplies issuer, metric and period identity."""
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
        "currency": derivation.unit if _ISO_CURRENCY.fullmatch(derivation.unit) else None,
        "scale": None,
        "basis": None,
        "scope": None,
        "raw_label": None,
        "raw_value_text": None,
        "excerpt": None,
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


def derive(
    store: KernelStore, ticker: str, formula_id: str, period_end: str, period_type: str | None
) -> tuple[int, Derivation] | Failure:
    """``calc.run`` that stores the result as a citable derived fact (``calc:<formula>``).

    Idempotent: the same formula, period and inputs return the stored fact.
    """
    found = formula(formula_id)
    issuer_id = store.issuer_id(ticker)
    if found is None or issuer_id is None:
        return Failure(
            formula_id, period_end, "unknown_formula" if found is None else "unknown_issuer"
        )
    outcome = run(
        formula_id, [series(store, ticker, m) for m in found.inputs], period_end, period_type
    )
    if isinstance(outcome, Failure):
        return outcome
    key = metric_key(formula_id)
    supersedes: int | None = None
    for fact in facts.get(
        store, ticker, [key], periods=[period_end], period_type=period_type
    ).facts:
        stored = store.facts_by_id([fact.fact_id])
        if stored and stored[0]["inputs_json"] == outcome.inputs_json():
            if stored[0]["unit"] == outcome.unit:
                return fact.fact_id, outcome
            supersedes = fact.fact_id  # same inputs, corrected unit: a superseding row
    own = not store.in_transaction  # decide before any write opens an implicit transaction
    if own:
        store.begin()
    store.ensure_metrics(
        [
            {
                "key": key,
                "family": "financial",
                "label": key[5:],
                "unit": found.unit,
                "origin": "kernel.calc",
                "notes": found.display,
            }
        ]
    )
    row = derived_row(
        outcome,
        {"issuer_id": issuer_id, "metric_key": key, "metric_def_version": formula_id},
        supersedes_id=supersedes,
    )
    fact_id = store.insert_one("facts", row)
    if own:
        store.commit()
    return fact_id, outcome
