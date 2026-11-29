from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, thesis
from kernel.store import KernelStore

_QUARTER = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.insert_rows(
        "documents",
        [{"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar"}],
    )
    kernel.insert_rows(
        "metrics", [{"key": "kpi:g", "issuer_id": 1, "family": "kpi", "label": "growth"}]
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _facts(store: KernelStore, values: dict[str, tuple[float, str]]) -> None:
    rows: list[dict[str, Any]] = [
        {
            "issuer_id": 1,
            "metric_key": "kpi:g",
            "period_end": end,
            "period_type": _QUARTER[end[5:]],
            "dims_json": "{}",
            "value": value,
            "unit": "percent",
            "raw_value_text": raw,
            "kind": "reported",
            "document_id": 1,
            "extractor": "kernel.extract.release_table",
            "status": "admitted",
        }
        for end, (value, raw) in values.items()
    ]
    store.begin()
    store.insert_rows("facts", rows)
    store.commit()


def _rule(threshold: float = 10.0, periods: int = 2) -> thesis.Rule:
    return thesis.Rule("r", "Growth", "lt", threshold, "percent", periods, "")


@pytest.mark.parametrize(
    ("values", "status", "reason"),
    [
        ({"2026-09-30": 8.0, "2026-06-30": 9.0}, "broken", "2_consecutive_quarters_breach"),
        ({"2026-09-30": 8.0, "2026-06-30": 12.0}, "met", "1_of_2_quarters_breach"),
        ({"2026-09-30": 12.0, "2026-06-30": 8.0}, "met", "1_of_2_quarters_breach"),  # legacy WARN
        ({"2026-09-30": 12.0, "2026-06-30": 11.0}, "met", "holds"),
        ({"2026-09-30": 12.0}, "met", "holds"),  # a holding quarter decides alone
        ({"2026-09-30": 8.0}, "cannot_judge", "quarter_2_of_2: quarter_missing"),
        ({"2026-06-30": 8.0}, "cannot_judge", "no_value_for_quarter"),
        ({"2026-09-30": 8.0, "2026-03-31": 8.0}, "cannot_judge", "quarter_2_of_2: quarter_missing"),
    ],
)
def test_rule_verdicts(
    store: KernelStore, values: dict[str, float], status: str, reason: str
) -> None:
    _facts(store, {end: (value, f"{value:g}") for end, value in values.items()})
    verdict = thesis.judge(store, "ACME", _rule(), "2026-09-30", {"fact": "kpi:g"})
    assert (verdict.status, verdict.reason) == (status, reason)
    if status == "broken":
        assert len(verdict.fact_ids) == 2


def test_a_rounded_figure_on_the_threshold_cannot_be_judged(store: KernelStore) -> None:
    _facts(store, {"2026-09-30": (3.0, "3"), "2026-06-30": (2.0, "2")})
    verdict = thesis.judge(store, "ACME", _rule(3.0), "2026-09-30", {"fact": "kpi:g"})
    assert (verdict.status, verdict.reason) == ("cannot_judge", "rounded_value_straddles_threshold")


def test_unreported_rule_and_recorded_verdicts(store: KernelStore) -> None:
    verdict = thesis.judge(store, "ACME", _rule(), "2026-09-30", {"cannot": "not stated"})
    assert (verdict.status, verdict.reason) == ("cannot_judge", "not_reported: not stated")
    assert thesis.record(store, 1, [verdict], "sha") == 1
    assert thesis.record(store, 1, [verdict], "sha") == 0  # unchanged verdicts are not repeated
    assert [row["status"] for row in store.thesis_checks(1, "2026-09-30")] == ["cannot_judge"]


def test_owner_expression_decides_the_formula() -> None:
    rule = thesis.Rule(
        "r", "FCF margin", "lt", 30.0, "percent", 2, "", {"operation": "ttm_fcf_margin"}
    )
    mapping = {"*": {"r": {"calc": "fcf_margin@1"}}}
    assert thesis.spec(rule, "ACME", mapping)["calc"] == "ttm_fcf_margin@1"


def test_gate_requires_the_code_verdict_and_one_table_row(store: KernelStore) -> None:
    _facts(store, {"2026-09-30": (8.0, "8")})
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule()})
    cells = [
        {"row": 0, "label": "Revenue", "section": "", "value": 5.0, "scale": 1.0},
        {"row": 1, "label": "Cost of revenue", "section": "", "value": 5.0, "scale": 1.0},
    ]
    store.begin()
    passage = store.insert_one(
        "passages",
        {
            "document_id": 1,
            "kind": "table",
            "locator_json": "{}",
            "text": "Revenue | Q3: 5\nCost of revenue | Q3: 5",
            "cells_json": json.dumps(cells),
        },
    )
    store.commit()
    fact_id = store.release_facts(1, ["kernel.extract.release_table"])[0]["id"]

    def reasons(body: str) -> list[str]:
        failures, _ = artifacts.check(store, body, owner, {"r": "met"})
        return [failure.reason for failure in failures]

    assert reasons(f"Growth was 8% [f:{fact_id}] and the rule [t:r] is met.") == []
    assert reasons(f"Growth was 8% [f:{fact_id}] and the rule [t:r] is broken.") == [
        "verdict_mismatch: met"
    ]
    assert reasons(f"It was 5 [p:{passage}].") == ["table_cell_ambiguous"]
    assert reasons(f"Revenue was 5 [p:{passage}].") == []
    assert reasons(f"Revenue was 6 [p:{passage}].") == ["figure_not_in_cited_source"]
