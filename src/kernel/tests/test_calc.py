"""The unit and the currency a calculation gives its result. A stored proportion keeps the currency
of the money behind it, and no reader may take that for an amount. Synthetic issuer; no network,
no LLM."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import calc
from kernel.store import KernelStore

END, YEAR_AGO = "2026-09-30", "2025-09-30"
MARGIN = "ratio@1:fin:gross_profit/fin:revenue"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    """Revenue and gross profit in TWD for six quarters; a margin of 52%, 50% a year earlier."""
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.ensure_metrics(
        [
            {"key": f"fin:{m}", "family": "financial", "label": m}
            for m in ("revenue", "gross_profit")
        ]
    )
    base: dict[str, Any] = {"issuer_id": 1, "dims_json": "{}", "kind": "reported"}
    base |= {"status": "admitted", "unit": "TWD", "currency": "TWD"}
    held = {"2025-06-30": (90e9, 45e9), YEAR_AGO: (100e9, 50e9), "2026-06-30": (117e9, 60e9),
            END: (120e9, 62.4e9)}  # fmt: skip
    quarter = {"06": "Q2", "09": "Q3"}
    kernel.insert_rows(
        "facts",
        [
            base
            | {"metric_key": metric, "period_end": end, "period_type": quarter[end[5:7]]}
            | {"value": value}
            for end, pair in held.items()
            for metric, value in zip(("fin:revenue", "fin:gross_profit"), pair, strict=True)
        ],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _derived(store: KernelStore, formula: str) -> tuple[int, calc.Derivation]:
    got = calc.derive(store, "ACME", formula, END, "Q3")
    assert not isinstance(got, calc.Failure), got
    return got


@pytest.mark.parametrize(
    ("unit", "currency", "counted_in"),
    [
        *((unit, "TWD", unit) for unit in sorted(calc.PROPORTIONS)),
        ("percent", None, "percent"),
        ("TWD", "TWD", "TWD"),
        ("actual", "USD", "USD"),  # a carried KPI amount
        ("USD/shares", "USD", "USD"),
        ("EUR", None, "EUR"),
        ("count", None, "count"),
        (None, None, None),
    ],
)
def test_a_proportion_is_counted_in_its_own_unit(
    unit: str | None, currency: str | None, counted_in: str | None
) -> None:
    assert calc.measure(unit, currency) == counted_in


def test_every_proportion_is_stored_with_the_currency_behind_it(store: KernelStore) -> None:
    margin_id, margin = _derived(store, MARGIN)
    calc.derive(store, "ACME", MARGIN, YEAR_AGO, "Q3")
    wanted = {
        MARGIN: ("percent", 52.0),
        "revenue_yoy@1": ("percent", 20.0),
        f"yoy_pp@1:{MARGIN}": ("pp", 2.0),
        f"change_bps@1:{calc.metric_key(MARGIN)}": ("bps", 200.0),
        "yoy_decel_bps@1:fin:revenue": ("bps", 1000.0),  # growth of 30%, then 20%
    }
    for formula, (unit, value) in wanted.items():
        fact_id, outcome = _derived(store, formula)
        row = store.facts_by_id([fact_id])[0]
        assert outcome.value == pytest.approx(value), formula
        assert (row["unit"], row["currency"]) == (unit, "TWD"), formula
        assert calc.measure(row["unit"], row["currency"]) == unit, formula
    assert _derived(store, MARGIN) == (margin_id, margin)  # the same inputs, the same fact


def test_money_stays_in_its_currency_and_a_count_has_none(store: KernelStore) -> None:
    change = _derived(store, "delta@1:fin:revenue")[1]
    assert (change.unit, change.currency) == ("TWD", "TWD")
    store.begin()
    store.ensure_metrics(
        [{"key": "kpi:ACME:seats", "family": "kpi", "issuer_id": 1, "label": "seats"}]
    )
    base: dict[str, Any] = {"issuer_id": 1, "metric_key": "kpi:ACME:seats", "period_type": "Q3"}
    base |= {"dims_json": "{}", "kind": "reported", "status": "admitted", "unit": "count"}
    store.insert_rows(
        "facts",
        [base | {"period_end": end, "value": v} for end, v in ((YEAR_AGO, 100.0), (END, 125.0))],
    )
    store.commit()
    growth = _derived(store, "yoy@1:kpi:ACME:seats")[1]
    assert (growth.value, growth.unit, growth.currency) == (pytest.approx(25.0), "percent", None)


def test_the_currency_is_looked_for_three_derivations_back(store: KernelStore) -> None:
    """A chain of carried rows with no currency, each named as the input of the next."""
    (row,) = [r for r in store.admitted_facts(1, ["fin:revenue"]) if r["period_end"] == END]
    behind, chain = int(row["id"]), list[int]()
    store.begin()
    for depth in range(calc.BASIS_DEPTH + 1):
        key = f"calc:step_{depth}"
        store.ensure_metrics([{"key": key, "family": "financial", "label": key}])
        behind = store.insert_one(
            "facts",
            {"issuer_id": 1, "metric_key": key, "period_end": END, "period_type": "Q3",
             "dims_json": "{}", "value": 1.0, "unit": "percent", "kind": "derived",
             "status": "admitted",
             "inputs_json": json.dumps({"inputs": [{"fact_id": behind}]})},
        )  # fmt: skip
        chain.append(behind)
    store.commit()
    found = calc.basis_currencies(store, chain)
    assert [found.get(i) for i in chain] == [*["TWD"] * calc.BASIS_DEPTH, None]
