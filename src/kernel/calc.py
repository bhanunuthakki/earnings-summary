"""``calc.*``: derived facts from admitted inputs, with the formula and inputs recorded.

The agent never does arithmetic. A derived value comes from a registered formula over
facts that ``facts.get`` resolved, and the stored row names every input fact.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from kernel import facts
from kernel.facts import ResolvedFact
from kernel.store import KernelStore

EXTRACTOR = "kernel.calc"
LEGACY_TOLERANCE = 0.005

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


def _growth_decel(
    series: Sequence[Series], period_end: str, period_type: str | None
) -> tuple[float, Inputs] | str:
    (growth,) = series
    current = growth.get((period_end, period_type))
    prior = _year_ago(growth, period_end, period_type)
    if current is None or current.value is None:
        return "no_current_growth"
    if prior is None or not prior.value:
        return "no_year_ago_growth"
    return -(current.value / prior.value - 1.0) * 100.0, [
        ("growth", current),
        ("growth_year_ago", prior),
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


FORMULAS: dict[str, Formula] = {
    "roe_ttm@1": Formula(
        ("fin:net_income", "fin:total_stockholders_equity"),
        "percent",
        "sum of the last four quarters of net income / period-end stockholders' equity x 100",
        _roe,
    ),
    "revenue_growth_decel@1": Formula(
        ("Revenue YoY Growth (USD)",),
        "percent",
        "-(revenue growth / revenue growth a year earlier - 1) x 100; positive means growth slowed",
        _growth_decel,
    ),
    "risk_adjusted_nim_change_bps@1": Formula(
        ("Risk-adjusted NIM (NIM minus cost of risk)",),
        "bps",
        "(risk-adjusted NIM - risk-adjusted NIM a year earlier) x 100",
        _change_bps,
    ),
}

# Legacy metrics whose writer stored a calculation without its inputs.
LEGACY_DERIVED: dict[str, str] = {
    "ROE": "roe_ttm@1",
    "Revenue YoY Growth Deceleration (YoY of YoY growth rate)": "revenue_growth_decel@1",
    "Risk-adjusted NIM YoY change (bps)": "risk_adjusted_nim_change_bps@1",
}


def series(
    store: KernelStore, ticker: str, metric: str
) -> dict[tuple[str, str | None], ResolvedFact]:
    """All admitted periods of one metric. The first metric key wins a shared period."""
    result: dict[tuple[str, str | None], ResolvedFact] = {}
    for fact in facts.get(store, ticker, [metric]).facts:
        if fact.dims == "{}":
            result.setdefault((fact.period_end, fact.period_type), fact)
    return result


def run(
    formula_id: str, inputs: Sequence[Series], period_end: str, period_type: str | None
) -> Derivation | Failure:
    formula = FORMULAS.get(formula_id)
    if formula is None:
        return Failure(formula_id, period_end, "unknown_formula")
    outcome = formula.compute(inputs, period_end, period_type)
    if isinstance(outcome, str):
        return Failure(formula_id, period_end, outcome)
    value, used = outcome
    return Derivation(
        formula_id, period_end, period_type, value, formula.unit, formula.display, tuple(used)
    )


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
        "currency": None,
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


@dataclass
class RederiveReport:
    replaced: dict[str, int] = field(default_factory=dict[str, int])
    agree_with_legacy: int = 0
    differ_from_legacy: int = 0
    not_derived: dict[str, int] = field(default_factory=dict[str, int])
    replaced_by_issuer: dict[str, int] = field(default_factory=dict[str, int])

    def to_json(self) -> dict[str, Any]:
        return {
            "replaced": dict(sorted(self.replaced.items())),
            "agree_with_legacy": self.agree_with_legacy,
            "differ_from_legacy": self.differ_from_legacy,
            "not_derived": dict(sorted(self.not_derived.items())),
        }


def rederive_legacy(store: KernelStore) -> RederiveReport:
    """Replace lineage-less legacy calculations with derived facts that name their inputs.

    Runs inside the caller's transaction. A legacy row is replaced only when every input
    resolves to an admitted fact; otherwise it stays a candidate and is counted.
    """
    report = RederiveReport()
    cache: dict[tuple[str, str], dict[tuple[str, str | None], ResolvedFact]] = {}
    rows: list[dict[str, Any]] = []
    replaced_ids: list[int] = []
    for target in store.facts_with_reason("missing_derivation_inputs"):
        formula_id = LEGACY_DERIVED.get(str(target["metric_label"]))
        if formula_id is None:
            key = "no_registered_formula"
            report.not_derived[key] = report.not_derived.get(key, 0) + 1
            continue
        ticker = str(target["ticker"])
        inputs: list[Series] = []
        for metric in FORMULAS[formula_id].inputs:
            if (ticker, metric) not in cache:
                cache[ticker, metric] = series(store, ticker, metric)
            inputs.append(cache[ticker, metric])
        period_end = facts.iso_date(target["period_end"]) or ""
        outcome = run(formula_id, inputs, period_end, target["period_type"])
        if isinstance(outcome, Failure):
            key = f"{formula_id}:{outcome.reason}"
            report.not_derived[key] = report.not_derived.get(key, 0) + 1
            continue
        legacy_value = target["value"]
        if legacy_value is not None and abs(outcome.value - legacy_value) <= max(
            0.05, abs(legacy_value) * LEGACY_TOLERANCE
        ):
            report.agree_with_legacy += 1
        else:
            report.differ_from_legacy += 1
        rows.append(derived_row(outcome, target, supersedes_id=int(target["id"])))
        replaced_ids.append(int(target["id"]))
        report.replaced[formula_id] = report.replaced.get(formula_id, 0) + 1
        report.replaced_by_issuer[ticker] = report.replaced_by_issuer.get(ticker, 0) + 1
    store.insert_rows("facts", rows)
    store.mark_superseded(replaced_ids)
    return report
