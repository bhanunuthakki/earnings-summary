from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, calc, facts, reader, release, tables, thesis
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
        ({"2026-09-30": 8.0, "2026-06-30": 12.0}, "watch", "1_of_2_quarters_breach"),
        ({"2026-09-30": 12.0, "2026-06-30": 8.0}, "watch", "1_of_2_quarters_breach"),  # WARN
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


@pytest.mark.parametrize(
    ("values", "periods", "status", "reason", "read"),
    [
        # BKNG: the latest quarter is past the line, the one before is not
        ({"2026-09-30": 8.0, "2026-06-30": 12.0}, 2, "met", "1_of_2_quarters_breach", 2),
        (
            {"2026-09-30": 8.0, "2026-06-30": 12.0, "2026-03-31": 9.0},
            3, "met", "2_of_3_quarters_breach", 3,
        ),
        ({"2026-09-30": 8.0, "2026-06-30": 9.0}, 2, "watch", "2_consecutive_quarters_breach", 2),
        ({"2026-09-30": 12.0, "2026-06-30": 8.0}, 2, "met", "holds", 1),
        ({"2026-09-30": 8.0}, 2, "cannot_judge", "quarter_2_of_2: quarter_missing", 1),
        # once a quarter held, a missing or rounded older one cannot change the verdict
        ({"2026-09-30": 8.0, "2026-06-30": 12.0}, 3, "met", "1_of_2_quarters_breach", 2),
        (
            {"2026-09-30": 8.0, "2026-06-30": 12.0, "2026-03-31": 10.0},
            3, "met", "1_of_2_quarters_breach", 2,
        ),
    ],
)  # fmt: skip
def test_a_soft_rule_states_its_breach_count_when_the_latest_quarter_is_past_the_line(
    store: KernelStore,
    values: dict[str, float],
    periods: int,
    status: str,
    reason: str,
    read: int,
) -> None:
    _facts(store, {end: (value, f"{value:g}") for end, value in values.items()})
    rule = replace(_rule(periods=periods), soft=True)
    verdict = thesis.judge(store, "ACME", rule, "2026-09-30", {"fact": "kpi:g"})
    assert (verdict.status, verdict.reason, len(verdict.quarters)) == (status, reason, read)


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


def test_a_verdict_is_stored_with_the_threshold_it_was_judged_against(store: KernelStore) -> None:
    _levels(store, "fin:revenue", {"2026-09-30": 5e6})
    child = thesis.Rule("both.1", "fin:revenue", "lt", 9.0, "millions", 1, "", soft=True)
    rules = {
        "level": thesis.Rule("level", "fin:revenue", "lt", 4.0, "millions", 1, ""),
        "watch": replace(child, rule_id="watch"),
        "rate": thesis.Rule("rate", "fin:revenue", "gt", 0.0, "percent", 1, ""),  # USD: a level
        "both": replace(child, rule_id="both", comparator="or", op="or", children=(child,)),
        "prose": thesis.Rule("prose", "", "", 0.0, "", 1, "", soft=True, unported="prose"),
    }

    def stored() -> dict[str, tuple[Any, ...]]:
        columns = ("status", "value", "unit", "threshold", "comparator", "soft")
        return {
            str(row["line_key"]): tuple(row[c] for c in columns)
            for row in store.thesis_checks(1, "2026-09-30")
        }

    owner = thesis.Thesis("ACME", "sha", {}, rules)
    verdicts = thesis.check(store, "ACME", "2026-09-30", owner)
    want = {
        "level": ("met", 5.0, "millions", 4.0, "lt", 0),
        "watch": ("watch", 5.0, "millions", 9.0, "lt", 1),
        "rate": ("cannot_judge", None, "percent", 0.0, "gt", 0),
        "both": ("watch", None, None, None, None, 1),
        "prose": ("cannot_judge", None, None, None, None, 1),
        "case": ("pressured", None, None, None, None, 0),
    }
    assert stored() == want
    assert thesis.record(store, 1, verdicts, "sha", rules) == 0
    # A row from before schema v8 has no threshold: the next check fills it in.
    store.conn.execute("UPDATE thesis_checks SET unit = NULL, threshold = NULL, comparator = NULL")
    store.commit()
    assert thesis.record(store, 1, verdicts, "sha", rules) == 3
    assert stored() == want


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
        "verdict_mismatch: met",
        "verdict_not_stated: met",
    ]
    # A sentence may cite the threshold alone, once the verdict is stated somewhere.
    assert reasons("Watch Q4 growth against the threshold [t:r].") == ["verdict_not_stated: met"]
    assert reasons("The rule [t:r] is met. Watch Q4 growth against the threshold [t:r].") == []
    assert reasons(f"It was $5 [p:{passage}].") == ["table_cell_ambiguous"]
    assert reasons(f"Revenue was $5 [p:{passage}].") == []
    assert reasons(f"Revenue was $6 [p:{passage}].") == ["figure_not_in_cited_source"]


@pytest.mark.parametrize(
    ("value", "value_unit", "rule_unit", "expected"),
    [
        (12.5, "percent", "percent", 12.5),
        (125.0, "bps", "percent", 1.25),
        (1.5, "pp", "percent", 1.5),
        (-4_129_000_000.0, "USD", "millions", -4129.0),
        (17.7, "USD", "actual", 17.7),
        (3.4, "millions", "millions", 3.4),  # a carried figure stored in millions
        (1.2, "billions", "millions", 1200.0),
        (3.0, "percent", "millions", None),  # a rate against a level: legacy returns None
        (5.0, "USD", "percent", None),
    ],
)
def test_unit_conversion_follows_legacy_families(
    value: float, value_unit: str, rule_unit: str, expected: float | None
) -> None:
    """legacy: src/models/unit_convert.py::convert_unit"""
    got = thesis.convert(value, value_unit, rule_unit)
    assert got == (pytest.approx(expected) if expected is not None else None)


def test_issuer_data_ported_from_legacy() -> None:
    """legacy: sec_fpi_ingest._TICKER_EXHIBIT_HINT, foreign_filers roster, ticker_aliases"""
    from kernel import acquire, issuers

    base = "https://www.sec.gov/Archives/edgar/data/1691493/000129281426005275/"
    assert acquire.filing_kind("NU", [(base + "nufs3q26_6k.htm", b"Balance sheet")]) == (
        acquire.EARNINGS_KIND
    )
    assert acquire.filing_kind("NU", [(base + "nu20261111_6k.htm", b"Notice")]) == (
        acquire.OTHER_FILING_KIND
    )
    assert issuers.currency("NVO") == "DKK"
    assert issuers.currency("AMZN") == "USD"
    assert issuers.thesis_file("GOOGL") == "GOOG"


def _levels(store: KernelStore, metric: str, values: dict[str, float]) -> None:
    store.begin()
    store.ensure_metrics([{"key": metric, "family": "financial", "label": metric}])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": metric,
                "period_end": end,
                "period_type": _QUARTER[end[5:]],
                "dims_json": "{}",
                "value": value,
                "unit": "USD",
                "raw_value_text": f"{value:g}",
                "kind": "reported",
                "document_id": 1,
                "extractor": "kernel.extract.release_table",
                "status": "admitted",
            }
            for end, value in values.items()
        ],
    )
    store.commit()


def test_a_disclosed_one_time_item_is_judged_on_both_bases(store: KernelStore) -> None:
    """Owner decision 2026-11-29: report both the reported and the ex-items verdict."""
    rule = thesis.Rule(
        "universal_operating_loss", "Operating Margin (GAAP)", "lt", 35.0, "percent", 2, ""
    )
    owner = thesis.Thesis("ACME", "sha", {}, {rule.rule_id: rule})
    _levels(store, "fin:revenue", {"2026-09-30": 100.0, "2026-06-30": 100.0})
    _levels(store, "fin:operating_income", {"2026-09-30": 20.0, "2026-06-30": 30.0})
    assert [v.rule_id for v in thesis.check(store, "ACME", "2026-09-30", owner)] == [
        rule.rule_id,
        "case",
    ]  # no disclosed item: one basis
    _levels(store, "ex_items:fin:operating_income", {"2026-09-30": 40.0})
    reported, excluded, case, case_excluded = thesis.check(store, "ACME", "2026-09-30", owner)
    assert (reported.status, reported.reason) == ("broken", "2_consecutive_quarters_breach")
    assert excluded.rule_id == "universal_operating_loss@ex_items"
    assert (excluded.status, excluded.reason) == ("watch", "1_of_2_quarters_breach")
    assert (case.rule_id, case.status) == ("case", "broken")
    assert (case_excluded.rule_id, case_excluded.status) == ("case@ex_items", "pressured")
    assert [round(q[2], 2) for q in excluded.quarters] == [40.0, 30.0]  # Q2 had no item
    stored = {row["line_key"]: row["status"] for row in store.thesis_checks(1, "2026-09-30")}
    assert stored == {
        rule.rule_id: "broken",
        excluded.rule_id: "watch",
        "case": "broken",
        "case@ex_items": "pressured",
    }
    row = store.latest_thesis_check(1, excluded.rule_id, "2026-09-30")
    assert row is not None  # one rule, so one threshold on both bases
    assert (row["unit"], row["threshold"], row["comparator"]) == ("percent", 35.0, "lt")


def test_gate_requires_both_bases_when_both_were_judged(store: KernelStore) -> None:
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule(35.0)})
    verdicts = {"r": "broken", "r@ex_items": "met"}

    def reasons(body: str) -> list[str]:
        failures, _ = artifacts.check(store, body, owner, verdicts)
        return [failure.reason for failure in failures]

    assert reasons("As reported the rule [t:r] is broken.") == ["ex_items_verdict_missing"]
    assert (
        reasons(
            "As reported the rule [t:r] is broken. Excluding the charge [t:r@ex_items] it is met."
        )
        == []
    )
    assert reasons("Excluding the charge the rule [t:r@ex_items] is broken.") == [
        "verdict_mismatch: met",
        "verdict_not_stated: met",
    ]


def test_release_prose_states_the_figure_excluding_a_charge() -> None:
    from kernel import release

    text = (
        "Excluding this charge, the third quarter 2026: • Income from operations of $12.99 "
        "billion would have increased by $9.89 billion to $22.88 billion."
    )
    (row,) = release.facts_from_prose(
        [(7, text)],
        ticker="META",
        issuer_id=1,
        document_id=1,
        captured_at="2026-10-29",
        period_end="2026-09-30",
        fye_month=12,
    )
    assert (row["metric_key"], row["value"], row["scale"], row["scope"]) == (
        "ex_items:fin:operating_income",
        pytest.approx(22.88e9),
        "1e+09",
        "consolidated",
    )


def _thesis_file(tmp_path: Path, document: dict[str, Any]) -> thesis.Thesis:
    (tmp_path / "ACME.json").write_text(json.dumps(document))
    owner = thesis.get("ACME", tmp_path)
    assert owner is not None
    return owner


def test_soft_rules_signal_watch_and_unported_ones_stay_visible(
    store: KernelStore, tmp_path: Path
) -> None:
    """legacy: soft_rule_evaluator._eval_metric_threshold and thesis_evaluator._rollup_with_soft"""
    level = {
        "type": "metric_threshold",
        "params": {
            "expression": {"operation": "level", "name": "Growth"},
            "comparator": "lt",
            "threshold": 10,
            "periods": 2,
        },
    }
    owner = _thesis_file(
        tmp_path,
        {
            "break_rules_soft": [
                {"name": "soft_level", "predicate": level},
                {"name": "soft_ratio", "predicate": {"type": "ratio_breach", "params": {}}},
                {"name": "soft_compound", "predicate": {"type": "compound", "params": {}}},
                "a prose-only soft rule",
            ]
        },
    )
    assert owner.rules["soft_level"].soft and owner.rules["soft_level"].unported is None
    assert "ratio_breach" in (owner.rules["soft_ratio"].unported or "")  # no holding uses it
    assert "compound" in (owner.rules["soft_compound"].malformed or "")
    prose = owner.rules["soft_prose_1"]  # FRVO-style prose rules are kept, as cannot_judge
    assert prose.narrative == "a prose-only soft rule" and "prose" in (prose.unported or "")
    _facts(store, {"2026-09-30": (8.0, "8"), "2026-06-30": (9.0, "9")})
    fired = thesis.judge(store, "ACME", owner.rules["soft_level"], "2026-09-30", {"fact": "kpi:g"})
    assert (fired.status, fired.reason) == ("watch", "2_consecutive_quarters_breach")
    _facts(store, {"2026-12-31": (12.0, "12")})
    early = thesis.judge(store, "ACME", owner.rules["soft_level"], "2026-12-31", {"fact": "kpi:g"})
    assert (early.status, early.reason) == ("met", "holds")  # Q3 is not needed
    held = thesis.judge(store, "ACME", owner.rules["soft_ratio"], "2026-09-30", {})
    assert held.status == "cannot_judge" and held.reason.startswith("not_ported")
    bad = thesis.judge_compound(store, "ACME", owner.rules["soft_compound"], "2026-09-30", [])
    assert (bad.status, bad.reason.split(":")[0]) == ("cannot_judge", "malformed")
    rules = {k: v for k, v in owner.rules.items() if k != "soft_compound"}
    (case,) = thesis.rollup(rules, [fired, held], "2026-09-30")
    assert case.status == "pressured"
    assert case.reason == "pressured: soft_level; soft rules not ported: soft_ratio"
    # owner, 2026-12: a rule the data cannot judge is named, and presses nothing
    (case,) = thesis.rollup(owner.rules, [early, held, bad], "2026-09-30")
    assert (case.status, case.reason) == (
        "intact",
        "intact: nothing broken or on watch; soft rules not judged: soft_compound; "
        "soft rules not ported: soft_ratio",
    )
    (case,) = thesis.rollup(owner.rules, [fired, bad], "2026-09-30")
    assert case.reason == "pressured: soft_level; soft rules not judged: soft_compound"
    assert thesis.rollup(owner.rules, [held, bad], "2026-09-30") == []  # nothing judged: no case


def test_case_rollup_follows_legacy_precedence() -> None:
    rules = {
        "a": _rule(),
        "b": _rule(),
        "s": thesis.Rule("s", "", "lt", 1, "percent", 1, "", soft=True),
    }

    def case(*statuses: tuple[str, str]) -> str:
        made = [
            thesis.Verdict(r, st, "x", "2026-09-30", None, None, None, "t") for r, st in statuses
        ]
        return thesis.rollup(rules, made, "2026-09-30")[0].status

    assert case(("a", "broken"), ("b", "watch")) == "broken"
    assert case(("a", "met"), ("b", "watch")) == "pressured"
    assert case(("a", "met"), ("b", "cannot_judge")) == "intact"  # hard UNRESOLVED ranks as OK
    assert case(("a", "met"), ("s", "watch")) == "pressured"
    assert case(("a", "met"), ("s", "cannot_judge")) == "intact"  # absent evidence is no pressure


def test_a_case_names_the_break_rules_it_could_not_judge() -> None:
    rules = {"a": _rule(), "b": replace(_rule(), rule_id="b")}

    def reason(*statuses: tuple[str, str]) -> str:
        made = [
            thesis.Verdict(r, st, "x", "2026-09-30", None, None, None, "t") for r, st in statuses
        ]
        return thesis.rollup(rules, made, "2026-09-30")[0].reason

    assert reason(("a", "met"), ("b", "met")) == "intact: nothing broken or on watch"
    assert reason(("a", "met"), ("b", "cannot_judge")) == (
        "intact: nothing broken or on watch; break rules not judged: b"
    )
    assert reason(("a", "broken"), ("b", "cannot_judge")) == (
        "broken: a; break rules not judged: b"
    )


def test_a_quarter_no_rule_can_judge_has_no_case_and_stays_out_of_the_reader(
    store: KernelStore,
) -> None:
    """Absent evidence is not a finding: an unreported quarter must not replace the real case."""
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule()})
    _facts(store, {"2026-09-30": (8.0, "8"), "2026-06-30": (9.0, "9")})
    judged = thesis.check(store, "ACME", "2026-09-30", owner)
    assert [(v.rule_id, v.status) for v in judged] == [("r", "broken"), ("case", "broken")]
    unreported = thesis.check(store, "ACME", "2026-12-31", owner)
    assert [(v.rule_id, v.status) for v in unreported] == [("r", "cannot_judge")]
    made = [replace(v, rule_id=r) for v in unreported for r in ("a", "b")]
    assert thesis.rollup({"a": _rule(), "b": _rule()}, made, "2026-12-31") == []
    # the rule verdict is stored (the gate holds a readout to it); the quarter is not listed
    stored = {row["line_key"]: row["status"] for row in store.thesis_checks(1, "2026-12-31")}
    assert stored == {"r": "cannot_judge"}
    assert store.thesis_periods(1) == ["2026-09-30"]  # the reader still shows the real case
    assert reader._changes(store, 1) == ("broken", [])  # pyright: ignore[reportPrivateUsage]
    # a false case stored before this rule (six production quarters, 2026-12-05) is not read
    false_case = thesis.Verdict(
        "case", "intact", "intact: nothing broken or on watch", "2026-12-31", None, None, None, "x"
    )
    assert thesis.record(store, 1, [false_case], "sha") == 1
    assert [row["line_key"] for row in store.thesis_checks(1, "2026-12-31")] == ["r"]
    assert store.thesis_periods(1) == ["2026-09-30"]
    assert artifacts.stored_verdicts(store, 1, "2026-12-31", owner)[0] == {"r": "cannot_judge"}


def test_gate_requires_the_case_and_skips_conditional_sentences(store: KernelStore) -> None:
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule()})
    verdicts = {"r": "met", "case": "pressured"}

    def reasons(body: str) -> list[str]:
        failures, _ = artifacts.check(store, body, owner, verdicts)
        return [failure.reason for failure in failures]

    assert reasons("The rule [t:r] is met.") == ["case_verdict_missing: pressured"]
    assert reasons("The rule [t:r] is met. The case [t:case] is pressured.") == []
    assert reasons("The rule [t:r] is met. The case [t:case] is intact.") == [
        "verdict_mismatch: pressured",
        "verdict_not_stated: pressured",
    ]
    assert (
        reasons(
            "The rule [t:r] is met. A second weak quarter [t:r] would make it broken. "
            "The case [t:case] is pressured."
        )
        == []
    )
    # an Ask answer states the case only when it cites it
    failures, _ = artifacts.check(
        store, "The rule [t:r] is met.", owner, verdicts, require_case=False
    )
    assert failures == []


def test_legacy_units_and_foreign_filers_ported() -> None:
    """legacy: KVYO percent_decel; foreign_filers roster; sec_fpi_ingest._TICKER_EXHIBIT_HINT"""
    from kernel import issuers

    assert thesis.convert(40.0, "percent", "percent_decel") == pytest.approx(40.0)
    assert [issuers.currency(t) for t in ("ASML", "BHP", "BN", "WIX")] == [
        "EUR",
        "USD",
        "USD",
        "USD",
    ]
    assert issuers.results_exhibit("WIX", "https://x/thirdquarter2026results.htm")
    assert issuers.results_exhibit("BN", "https://x/bn-20261112.htm")
    assert issuers.results_exhibit("ASML", "https://x/q3-2026-financialstatements.htm")


def test_gate_requires_unported_soft_rules_named_with_the_case(store: KernelStore) -> None:
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule()})
    verdicts = {"r": "met", "case": "intact"}

    def reasons(body: str) -> list[str]:
        failures, _ = artifacts.check(store, body, owner, verdicts, {"case"})
        return [failure.reason for failure in failures]

    assert reasons("The rule [t:r] is met. The case [t:case] is intact.") == [
        "case_unported_not_stated"
    ]
    assert (
        reasons(
            "The rule [t:r] is met. The case [t:case] is intact; its soft rules were not judged."
        )
        == []
    )


def _money(store: KernelStore, rows: list[tuple[int, str, float, str]]) -> None:
    store.begin()
    store.insert_rows(
        "metrics",
        [
            {"key": "fin:net_cash_from_operating", "family": "financial", "label": "ocf"},
            {"key": "fin:capital_expenditure", "family": "financial", "label": "capex"},
        ],
    )
    store.insert_rows(
        "facts",
        [
            {
                "id": fact_id,
                "issuer_id": 1,
                "metric_key": key,
                "period_end": "2026-09-30",
                "period_type": "Q3",
                "dims_json": "{}",
                "value": value,
                "unit": currency,
                "currency": currency,
                "kind": "reported",
                "document_id": 1,
                "status": "admitted",
            }
            for fact_id, key, value, currency in rows
        ],
    )
    store.commit()


def test_free_cash_flow_keeps_the_inputs_currency(store: KernelStore) -> None:
    """NVO and TSM free cash flow were labelled USD; a money result is in its inputs' currency.
    A row stored before the fix (same inputs, unit USD) is superseded, never edited."""
    _money(
        store,
        [
            (101, "fin:net_cash_from_operating", 40.0e9, "DKK"),
            (102, "fin:capital_expenditure", -13.0e9, "DKK"),
        ],
    )
    derivation = calc.run(
        "free_cash_flow@1",
        [
            calc.series(store, "ACME", "fin:net_cash_from_operating"),
            calc.series(store, "ACME", "fin:capital_expenditure"),
        ],
        "2026-09-30",
        "Q3",
    )
    assert isinstance(derivation, calc.Derivation) and derivation.unit == "DKK"
    old = calc.derived_row(
        derivation,
        {
            "issuer_id": 1,
            "metric_key": "calc:free_cash_flow",
            "metric_def_version": "free_cash_flow@1",
        },
        supersedes_id=None,
    )
    store.begin()
    store.ensure_metrics([{"key": "calc:free_cash_flow", "family": "financial", "label": "fcf"}])
    old_id = store.insert_one("facts", {**old, "unit": "USD", "currency": None})
    store.commit()
    got = calc.derive(store, "ACME", "free_cash_flow@1", "2026-09-30", "Q3")
    assert not isinstance(got, calc.Failure)
    row = store.facts_by_id([got[0]])[0]
    assert (row["unit"], row["currency"], row["value"]) == ("DKK", "DKK", 27.0e9)
    assert row["supersedes_id"] == old_id
    assert store.facts_by_id([old_id])[0]["unit"] == "USD"  # the old row is untouched
    assert calc.derive(store, "ACME", "free_cash_flow@1", "2026-09-30", "Q3") == got  # idempotent


def test_free_cash_flow_refuses_mixed_currencies(store: KernelStore) -> None:
    _money(
        store,
        [
            (101, "fin:net_cash_from_operating", 40.0e9, "DKK"),
            (102, "fin:capital_expenditure", -13.0e9, "USD"),
        ],
    )
    got = calc.derive(store, "ACME", "free_cash_flow@1", "2026-09-30", "Q3")
    assert got == calc.Failure("free_cash_flow@1", "2026-09-30", "mixed_or_unknown_currency")


def test_soft_yoy_pp_over_a_level(store: KernelStore, tmp_path: Path) -> None:
    """legacy soft_rule_evaluator yoy_pp: the level's change from a year earlier, in pp."""

    def yoy_pp(name: str, inner: dict[str, object]) -> dict[str, object]:
        return {
            "name": name,
            "predicate": {
                "type": "metric_threshold",
                "params": {
                    "expression": {"operation": "yoy_pp", "input": inner},
                    "comparator": "le",
                    "threshold": -2,
                    "periods": 2,
                },
            },
        }

    owner = _thesis_file(
        tmp_path,
        {
            "break_rules_soft": [
                yoy_pp("mix_down", {"operation": "level", "name": "growth"}),
                yoy_pp("ratio_up", {"operation": "ttm_ratio"}),  # no operands
                yoy_pp("unknown_kpi", {"operation": "level", "name": "no such kpi"}),
            ]
        },
    )
    _facts(
        store,
        {
            "2026-09-30": (40.0, "40"),
            "2026-06-30": (41.0, "41"),
            "2025-09-30": (43.0, "43"),
            "2025-06-30": (44.0, "44"),
        },
    )
    verdicts = {v.rule_id: v for v in thesis.check(store, "ACME", "2026-09-30", owner)}
    fired = verdicts["mix_down"]
    assert (fired.status, fired.reason, fired.source) == (
        "watch",
        "2_consecutive_quarters_breach",
        "calc:yoy_pp@1:kpi:g",
    )
    assert [round(q[2], 6) for q in fired.quarters] == [-3.0, -3.0]
    assert verdicts["ratio_up"].reason == (
        "not_reported: ttm_ratio needs numerator and denominator"
    )
    assert verdicts["unknown_kpi"].reason == "not_reported: no kernel metric for no such kpi"


def test_the_holdings_folder_comes_from_kernel_thesis_root(tmp_path: Path) -> None:
    """The wrappers set ``KERNEL_THESIS_ROOT``; every module's default root follows it."""
    import os
    import subprocess
    import sys

    (tmp_path / "ZZZZ.json").write_text(json.dumps({"break_rules": []}))
    probe = "from kernel import loop, thesis; print(thesis.DEFAULT_ROOT, thesis.get('ZZZZ') is not None)"
    src = str(Path(thesis.__file__).parents[1])
    env = {**os.environ, "KERNEL_THESIS_ROOT": str(tmp_path), "PYTHONPATH": src}
    out = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, check=True
    ).stdout.split()
    assert out == [str(tmp_path), "True"]


# --- the soft predicates ported from legacy src/compute/soft_rule_evaluator.py ---------------

_ENDS = ["2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30"]
_ENDS += ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]


def _series(
    store: KernelStore,
    key: str,
    label: str,
    unit: str,
    values: list[float],
    *,
    scale: float = 1.0,
    basis: str | None = None,
) -> None:
    """``values`` for the last quarters of ``_ENDS``, oldest first."""
    financial = key.startswith("fin:")
    metric: dict[str, Any] = {"key": key, "family": "financial" if financial else "kpi"}
    metric |= {"label": label} | ({} if financial else {"issuer_id": 1})
    store.begin()
    store.ensure_metrics([metric])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": key,
                "period_end": end,
                "period_type": _QUARTER[end[5:]],
                "dims_json": "{}",
                "value": value,
                "unit": unit,
                "currency": unit if unit == "USD" else None,
                "scale": None if scale == 1 else f"{scale:g}",
                "basis": basis,
                "raw_value_text": f"{value / scale:g}",
                "kind": "reported",
                "document_id": 1,
                "extractor": "kernel.extract.release_table",
                "status": "admitted",
            }
            for end, value in zip(_ENDS[-len(values) :], values, strict=True)
        ],
    )
    store.commit()


def _soft(tmp_path: Path, **predicates: dict[str, Any]) -> thesis.Thesis:
    rules = [
        {"name": name, "predicate": {"type": shape["type"], "params": shape}}
        for name, shape in predicates.items()
    ]
    return _thesis_file(tmp_path, {"break_rules_soft": rules})


Seen = tuple[str, str, list[float]]


def _verdicts(store: KernelStore, owner: thesis.Thesis, end: str = "2026-09-30") -> dict[str, Seen]:
    return {
        v.rule_id: (v.status, v.reason, [round(q[2], 4) for q in v.quarters])
        for v in thesis.check(store, "ACME", end, owner, write=False)
    }


def test_series_below_above_and_net_adds(store: KernelStore, tmp_path: Path) -> None:
    """legacy series_below / series_above, and derived delta: the change from the quarter
    before (net adds), in the millions the metric name states."""
    customers = [100.0, 104.0, 108.5, 112.0, 115.0, 118.0]
    _series(store, "kpi:subs", "Subscribers (millions)", "count", [v * 1e6 for v in customers])
    _series(store, "kpi:nrr", "Net retention", "percent", [118.0, 121.0, 119.0])
    adds = {"metric": "Subscribers (millions)", "source": "kpi", "derived": "delta"}
    nrr = {"type": "series_below", "metric": "Net retention", "source": "kpi"}
    owner = _soft(
        tmp_path,
        adds_low={"type": "series_below", **adds, "threshold": 5, "periods": 2},
        adds_high={"type": "series_above", **adds, "threshold": 3.2, "periods": 2},
        nrr_low={**nrr, "threshold": 120, "periods": 2},
        nrr_wide={**nrr, "threshold": 122, "periods": 3},
        no_periods={**nrr, "threshold": 1},
    )
    got = _verdicts(store, owner)
    assert got["adds_low"] == ("watch", "2_consecutive_quarters_breach", [3.0, 3.0])
    assert got["adds_high"] == ("met", "holds", [3.0])
    assert got["nrr_low"] == ("met", "1_of_2_quarters_breach", [119.0, 121.0])
    assert got["nrr_wide"][:2] == ("watch", "3_consecutive_quarters_breach")
    assert got["no_periods"][:2] == (
        "cannot_judge",
        "malformed: series_below periods must be a whole number >= 1",
    )
    assert got["case"][0] == "pressured"


def test_net_adds_refuse_a_falling_or_rescaled_cumulative_series(
    store: KernelStore, tmp_path: Path
) -> None:
    """legacy _fetch_series_with_derived: a fall or a >1000x step is a data error."""
    _series(store, "kpi:subs", "Subscribers (millions)", "count", [9e6, 8e6, 9e6])
    _series(store, "kpi:users", "Users (millions)", "count", [5.0, 6.0, 6e6])
    delta = {"type": "series_below", "derived": "delta", "threshold": 5, "source": "kpi"}
    owner = _soft(
        tmp_path,
        fell={**delta, "metric": "Subscribers (millions)", "periods": 2},
        jump={**delta, "metric": "Users (millions)", "periods": 1},
    )
    got = _verdicts(store, owner)
    assert got["fell"][:2] == ("cannot_judge", "quarter_2_of_2: cumulative_level_fell")
    assert got["jump"][:2] == ("cannot_judge", "unit_discontinuity")


def test_series_decel_in_basis_points(store: KernelStore, tmp_path: Path) -> None:
    """legacy series_decel: YoY growth a quarter earlier less YoY growth now, in bps."""
    _series(store, "fin:revenue", "revenue", "USD", [100.0] * 4 + [120.0, 118.0, 116.0])
    decel = {"type": "series_decel", "metric": "revenue", "periods": 2}
    owner = _soft(
        tmp_path,
        slowing={**decel, "threshold_bps": 150},
        steady={**decel, "threshold_bps": 250},
    )
    got = _verdicts(store, owner)
    assert got["slowing"] == ("watch", "2_consecutive_quarters_breach", [200.0, 200.0])
    assert got["steady"] == ("met", "holds", [200.0])
    early = _verdicts(store, owner, "2026-03-31")  # no growth a quarter earlier on file
    assert early["slowing"][:2] == ("cannot_judge", "prior_quarter_no_year_ago_value")


def test_trajectory_projects_a_straight_line(store: KernelStore, tmp_path: Path) -> None:
    """legacy trajectory: fit the last lookback prints; fire if a projection trips."""
    _series(store, "kpi:nim", "Margin after losses", "percent", [22.0, 21.0, 20.0, 19.0])
    line = {"type": "trajectory", "kpi_name": "Margin after losses", "lookback_prints": 4}
    owner = _soft(
        tmp_path,
        floor={**line, "comparator": "lt", "threshold": 17.5, "horizon_prints": 2},
        far_floor={**line, "comparator": "lt", "threshold": 16.5, "horizon_prints": 2},
        ceiling={**line, "comparator": "gt", "threshold": 17.5, "horizon_prints": 2},
        long={**line, "comparator": "lt", "threshold": 1, "lookback_prints": 5},
        short={**line, "comparator": "lt", "threshold": 1, "lookback_prints": 2},
    )
    got = _verdicts(store, owner)
    assert got["floor"] == ("watch", "1_consecutive_quarters_breach", [17.0])  # min of 18, 17
    assert got["far_floor"] == ("met", "holds", [17.0])
    assert got["ceiling"] == ("watch", "1_consecutive_quarters_breach", [18.0])  # max
    assert got["long"][:2] == ("cannot_judge", "no_lookback_window")
    assert got["short"][1].startswith("malformed: trajectory needs lookback >= 3")


def _level(name: str, source: str = "financial") -> dict[str, Any]:
    return {"operation": "level", "name": name, "source": source}


def _threshold(expression: dict[str, Any], comparator: str, value: float, periods: int):
    return {
        "type": "metric_threshold",
        "expression": expression,
        "comparator": comparator,
        "threshold": value,
        "periods": periods,
    }


def test_metric_expressions_ttm_ratio_difference_and_yoy_pp(
    store: KernelStore, tmp_path: Path
) -> None:
    """legacy thesis_metric_series: ttm_ratio (bases must agree unless mixed is allowed),
    yoy_pp over it, and difference."""
    _series(store, "fin:revenue", "revenue", "USD", [100.0] * 8)
    margin = [30.0] * 4 + [35.0] * 4
    _series(store, "fin:adj_ebitda", "adj_ebitda", "USD", margin, basis="non-GAAP")
    _series(store, "kpi:own", "Own growth", "percent", [6.0, 4.0, 3.0])
    _series(store, "kpi:market", "Market growth", "percent", [5.0, 5.0, 5.0])

    def ratio(mixed: bool) -> dict[str, Any]:
        return {
            "operation": "ttm_ratio",
            "numerator": _level("adj_ebitda"),
            "denominator": _level("revenue"),
            "allow_mixed_basis": mixed,
        }

    share = {
        "operation": "difference",
        "left": _level("Own growth", "kpi"),
        "right": _level("Market growth", "kpi"),
    }
    owner = _soft(
        tmp_path,
        mixed=_threshold(ratio(True), "lt", 36, 2),
        same_basis=_threshold(ratio(False), "lt", 36, 2),
        widening=_threshold({"operation": "yoy_pp", "input": ratio(True)}, ">=", 4, 1),
        losing_share=_threshold(share, "lt", 0, 2),
    )
    got = _verdicts(store, owner)
    assert got["mixed"] == ("watch", "2_consecutive_quarters_breach", [35.0, 33.75])
    assert got["same_basis"][:2] == ("cannot_judge", "expression_accounting_basis_mismatch")
    assert got["widening"] == ("watch", "1_consecutive_quarters_breach", [5.0])  # 35% vs 30%
    assert got["losing_share"] == ("watch", "2_consecutive_quarters_breach", [-2.0, -1.0])


def test_compound_is_three_valued(store: KernelStore) -> None:
    """legacy _eval_compound: Kleene AND / OR, so an unjudged child is never read as clear."""
    _facts(store, {"2026-09-30": (8.0, "8"), "2026-06-30": (9.0, "9")})
    fires = thesis.Rule("fires", "Growth", "lt", 10.0, "percent", 2, "", soft=True)
    clear = replace(fires, rule_id="clear", threshold=5.0)
    unknown = replace(fires, rule_id="unknown")
    specs = {"fires": {"fact": "kpi:g"}, "clear": {"fact": "kpi:g"}, "unknown": {"cannot": "x"}}

    def status(op: str, *children: thesis.Rule) -> str:
        rule = thesis.Rule("c", "", op, 0.0, "", 1, "", soft=True, op=op, children=children)
        found = [specs[child.rule_id] for child in children]
        return thesis.judge_compound(store, "ACME", rule, "2026-09-30", found).status

    assert status("and", fires, fires) == "watch"
    assert status("and", fires, unknown) == "cannot_judge"
    assert status("and", clear, unknown) == "met"
    assert status("or", fires, unknown) == "watch"
    assert status("or", clear, unknown) == "cannot_judge"
    assert status("or", clear, clear) == "met"


def test_soft_leaves_resolve_like_break_rules_and_keep_populations() -> None:
    """A leaf name resolves through thesis_rules.json like a break rule's kpi_name. A
    required source population (legacy required_dimensions) must be stated there."""
    mix = {"fact": "kpi:mix", "population": "population=B2C"}
    mapping = {"*": thesis.rule_map()["*"], "ACME": {"mix": mix}}

    def spec(expression: dict[str, Any]) -> dict[str, str]:
        rule = thesis.Rule("r", "", "lt", 1, "percent", 1, "", expression, soft=True)
        return thesis.spec(rule, "ACME", mapping)

    fcf = _level("FCF Margin (GAAP)")
    assert spec(fcf) == {"calc": "fcf_margin@1"}
    trend = {"operation": "trend", "input": fcf, "lookback": 4, "horizon": 2, "high": False}
    assert spec(trend)["calc"] == "trend_low@1:4:2:fcf_margin@1"
    stated = {**_level("mix", "kpi"), "required_dimensions": {"population": "B2C"}}
    assert spec(stated) == {"fact": "kpi:mix"}
    assert spec({**stated, "required_dimensions": {"population": "B2B"}}) == {
        "cannot": "required_source_population_unavailable: mix (population=B2B)"
    }
    ratio = {"operation": "ttm_ratio", "numerator": fcf, "denominator": fcf}
    assert "needs two reported metrics" in spec(ratio)["cannot"]
    assert calc.formula("trend_low@1:2:2:kpi:x") is None  # legacy: lookback_prints >= 3
    assert calc.formula("ttm_ratio@1:kpi:a") is None
    assert calc.formula("yoy_pp@1:free_cash_flow@1") is None  # a money amount has no points
    excluded = calc.formula("ex_items@1:yoy_decel_bps@1:fin:revenue")  # one-time items, too
    assert excluded is not None and excluded.inputs == ("ex_items:fin:revenue",)


def test_amzn_na_segment_sales_growth_resolves_to_a_year_on_year_calc() -> None:
    rule = thesis.Rule(
        "na_segment_sales_growth_below_8",
        "North America Segment Net Sales YoY Growth",
        "lt",
        8,
        "percent",
        2,
        "",
    )
    spec = thesis.spec(rule, "AMZN", thesis.rule_map())
    assert spec["calc"] == "yoy@1:kpi:AMZN:na_net_sales"
    assert calc.formula(spec["calc"]) is not None
    assert spec["also"] == "yoy@1:segment:revenue[segment=North America]"  # the SEC member


def test_the_gate_reads_a_52_week_filers_own_quarter_end(store: KernelStore) -> None:
    store.begin()
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": "kpi:g",
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": 8.0,
                "unit": "percent",
                "raw_value_text": "8",
                "kind": "reported",
                "document_id": 1,
                "extractor": "kernel.extract.release_table",
                "status": "admitted",
            }
            for end, kind in (("2026-09-27", "Q3"), ("2026-06-28", "Q2"))
        ],
    )
    store.commit()
    verdict = thesis.judge(store, "ACME", _rule(), "2026-09-27", {"fact": "kpi:g"})
    assert verdict.status == "broken"
    named = thesis.judge(store, "ACME", _rule(), "2026-09-30", {"fact": "kpi:g"})
    assert named == verdict  # the calendar end names the same quarter
    # an earlier pass stored a verdict at the calendar end, with no facts there
    stale = replace(verdict, status="cannot_judge", period_end="2026-09-30", quarters=())
    thesis.record(store, 1, [stale, verdict], "sha")
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule()})
    fact_id = store.release_facts(1, ["kernel.extract.release_table"])[0]["id"]
    saved = artifacts.save(
        store,
        kind="post_earnings_readout",
        ticker="ACME",
        period_end="2026-09-30",  # the calendar quarter the readout is filed under
        body_md=f"Growth was 8% [f:{fact_id}], so the rule [t:r] is broken.",
        input_sha256="x",
        thesis=owner,
    )
    assert saved.saved, saved.failures


def _stated(store: KernelStore, metric: str, unit: str, values: dict[str, float]) -> list[int]:
    store.begin()
    store.ensure_metrics([{"key": metric, "family": "kpi", "label": metric, "unit": unit}])
    ids = [
        store.insert_one(
            "facts",
            {
                "issuer_id": 1,
                "metric_key": metric,
                "period_end": end,
                "period_type": _QUARTER[end[5:]],
                "dims_json": "{}",
                "value": value,
                "unit": unit,
                "scale": "none",  # carried legacy facts name the scale in words
                "raw_value_text": f"{value:g}",
                "kind": "reported",
                "document_id": 1,
                "status": "admitted",
            },
        )
        for end, value in values.items()
    ]
    store.commit()
    return ids


def _with_also(store: KernelStore, primary: str, rule: thesis.Rule) -> dict[str, str]:
    """The spec of ``rule`` mapped to ``primary``; its kpi_name labels ``kpi:g``."""
    mapping = {"*": {}, "ACME": {rule.kpi_name.lower(): {"fact": primary}}}
    return thesis.spec(rule, "ACME", mapping, lambda name: store.metric_keys(1, name))


def test_a_quarter_the_mapped_series_lacks_is_read_from_another_stored_source(
    store: KernelStore,
) -> None:
    """The release series stops a quarter early; the metric labelled with the rule's name
    states the same figure (agreeing where both state it), so its newer quarter is judged."""
    release = _stated(store, "kpi:a", "percent", {"2026-03-31": 11.0, "2026-06-30": 12.0})
    carried = _stated(
        store, "kpi:g", "percent", {"2026-03-31": 11.0, "2026-06-30": 12.04, "2026-09-30": 8.0}
    )
    found = _with_also(store, "kpi:a", _rule())
    assert found == {"fact": "kpi:a", "also": "kpi:g"}
    verdict = thesis.judge(store, "ACME", _rule(), "2026-09-30", found)
    assert (verdict.status, verdict.reason) == ("watch", "1_of_2_quarters_breach")
    assert verdict.fact_ids == [carried[2], release[1]]  # the mapped series keeps its quarters
    assert verdict.source == "fact:kpi:a; fact:kpi:g"
    held = thesis.judge(store, "ACME", _rule(), "2026-06-30", found)
    assert held.fact_ids == [release[1], release[0]] and held.source == "fact:kpi:a"


def test_a_source_that_disagrees_in_any_shared_quarter_is_never_read(store: KernelStore) -> None:
    _stated(store, "kpi:a", "percent", {"2026-03-31": 11.0, "2026-06-30": 12.0})
    _stated(store, "kpi:g", "percent", {"2026-06-30": 30.0, "2026-09-30": 8.0})
    verdict = thesis.judge(
        store, "ACME", _rule(), "2026-09-30", _with_also(store, "kpi:a", _rule())
    )
    assert (verdict.status, verdict.reason) == ("cannot_judge", "no_value_for_quarter")


@pytest.mark.parametrize(("primary", "other"), [("USD", "EUR"), ("USD", "percent")])
def test_a_figure_in_another_currency_or_unit_is_not_the_same_figure(
    store: KernelStore, primary: str, other: str
) -> None:
    rule = thesis.Rule("r", "Growth", "lt", 10.0, "millions", 1, "")
    _stated(store, "kpi:a", primary, {"2026-06-30": 12e6})
    _stated(store, "kpi:g", other, {"2026-06-30": 12e6, "2026-09-30": 8e6})
    verdict = thesis.judge(store, "ACME", rule, "2026-09-30", _with_also(store, "kpi:a", rule))
    assert (verdict.status, verdict.reason) == ("cannot_judge", "no_value_for_quarter")


def _revenue_with_a_stale_derivation(store: KernelStore) -> int:
    """Two stored year-ago figures three days apart (a 52-week filer's two names for a quarter
    end), and a growth row derived from the one that no longer resolves first, whose inputs
    were captured later. Returns the stale row's id."""
    base = {"issuer_id": 1, "metric_key": "fin:revenue", "period_type": "Q3", "dims_json": "{}"}
    base |= {"unit": "USD", "currency": "USD", "kind": "reported", "document_id": 1}
    base |= {"status": "admitted"}
    rows = [
        {"id": 201, "period_end": "2026-09-30", "value": 120.0, "captured_at": "2026-11-01"},
        {"id": 202, "period_end": "2025-09-27", "value": 100.0, "captured_at": "2026-11-01"},
        {"id": 203, "period_end": "2025-09-30", "value": 80.0, "captured_at": "2026-12-01"},
    ]
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "calc:revenue_yoy", "family": "financial", "label": "revenue_yoy"},
        ]
    )
    store.insert_rows("facts", [base | row for row in rows])
    store.commit()
    level = calc.series(store, "ACME", "fin:revenue")
    other = {key: fact for key, fact in level.items() if fact.fact_id != 202}
    stale = calc.run("revenue_yoy@1", [other], "2026-09-30", "Q3")
    assert isinstance(stale, calc.Derivation) and stale.value == pytest.approx(50.0)
    target = {
        "issuer_id": 1,
        "metric_key": "calc:revenue_yoy",
        "metric_def_version": "revenue_yoy@1",
    }
    stale_id = store.insert_one("facts", calc.derived_row(stale, target, supersedes_id=None))
    store.commit()
    return stale_id


def _growth_rows(store: KernelStore) -> list[int]:
    return [int(row["id"]) for row in store.admitted_facts(1, ["calc:revenue_yoy"])]


def test_derive_stores_one_row_beside_an_older_derivation_with_a_later_clock(
    store: KernelStore,
) -> None:
    stale_id = _revenue_with_a_stale_derivation(store)
    first = calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3")
    again = calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3")
    assert not isinstance(first, calc.Failure) and first[1].value == pytest.approx(20.0)
    assert again == first and _growth_rows(store) == [stale_id, first[0]]
    # A reader sees the current derivation; the older one stays visible as a conflict.
    (seen,) = facts.get(store, "ACME", ["calc:revenue_yoy"]).facts
    assert (seen.fact_id, seen.agreement) == (first[0], "conflict")
    assert [other.fact_id for other in seen.alternates] == [stale_id]


def test_readers_follow_inputs_that_change_and_change_back(store: KernelStore) -> None:
    """The owner rejects the year-ago figure in use, then clears it. Each change stores one row,
    and the reader always sees the derivation from the current inputs."""
    _revenue_with_a_stale_derivation(store)

    def derived() -> float:
        got = calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3")
        rows = _growth_rows(store)
        assert calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3") == got
        assert not isinstance(got, calc.Failure) and _growth_rows(store) == rows
        (seen,) = facts.get(store, "ACME", ["calc:revenue_yoy"]).facts
        assert (seen.fact_id, seen.value) == (got[0], got[1].value)
        return got[1].value

    assert derived() == pytest.approx(20.0)
    facts.override(store, 202, "reject", "the figure is for another quarter")
    assert derived() == pytest.approx(50.0)
    facts.override(store, 202, "clear", "the figure is right")
    assert derived() == pytest.approx(20.0)
    assert len(_growth_rows(store)) == 4  # the stale row, then one for each change


def test_derive_finds_its_row_when_another_derivation_wins(store: KernelStore) -> None:
    stale_id = _revenue_with_a_stale_derivation(store)
    first = calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3")
    facts.override(store, stale_id, "pick", "the owner prefers the later comparison")
    (seen,) = facts.get(store, "ACME", ["calc:revenue_yoy"]).facts
    assert seen.fact_id == stale_id
    assert calc.derive(store, "ACME", "revenue_yoy@1", "2026-09-30", "Q3") == first
    assert len(_growth_rows(store)) == 2


def test_stored_verdicts_drops_stale_case_when_all_rules_cannot_be_judged(
    store: KernelStore,
) -> None:
    owner = thesis.Thesis(
        "ACME",
        "sha-x",
        {},
        {"r": thesis.Rule("r", "Growth", "lt", 10.0, "percent", 1, "")},
    )
    store.begin()
    for line_key, status, reason in (
        ("r", "cannot_judge", "no_value_for_quarter"),
        ("case", "intact", "intact: nothing broken or on watch"),
    ):
        store.insert_one(
            "thesis_checks",
            {
                "issuer_id": 1,
                "checked_at": "2026-11-01T00:00:00+00:00",
                "line_key": line_key,
                "status": status,
                "reason": reason,
                "citations_json": "{}",
                "artifact_id": None,
                "period_end": "2026-03-31",
                "period_type": "Q1",
                "value": None,
                "thesis_sha256": "sha-x",
            },
        )
    store.commit()
    verdicts, unported = artifacts.stored_verdicts(store, 1, "2026-03-31", owner)
    assert verdicts == {"r": "cannot_judge"} and unported == set()
    ok, _ = artifacts.check(store, "Growth cannot be judged [t:r].", owner, verdicts, unported)
    assert ok == []


def test_hard_rule_yoy_growth_expression_compiles_and_judges(store: KernelStore) -> None:
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {
                "key": "fin:net_cash_from_operating",
                "family": "financial",
                "label": "operating cash flow",
            },
        ]
    )
    rows: list[dict[str, Any]] = []
    for metric, vals in (
        ("fin:revenue", {"2025-09-30": 100.0, "2026-09-30": 115.0}),
        ("fin:net_cash_from_operating", {"2025-09-30": 50.0, "2026-09-30": 45.0}),
    ):
        for end, value in vals.items():
            rows.append(
                {
                    "issuer_id": 1,
                    "metric_key": metric,
                    "period_end": end,
                    "period_type": "Q3",
                    "dims_json": "{}",
                    "value": value,
                    "unit": "USD",
                    "currency": "USD",
                    "raw_value_text": str(value),
                    "kind": "reported",
                    "document_id": 1,
                    "extractor": "kernel.extract.companyfacts",
                    "status": "admitted",
                }
            )
    store.insert_rows("facts", rows)
    store.commit()

    rev_rule = thesis.Rule(
        "universal_revenue_decline",
        "Revenue YoY Growth (USD)",
        "lt",
        0.0,
        "percent",
        2,
        "",
        {
            "operation": "yoy_growth",
            "input": {"operation": "level", "name": "revenue", "source": "financial"},
        },
    )
    ocf_rule = thesis.Rule(
        "universal_ocf_decline_yoy",
        "Operating Cash Flow YoY Growth (USD)",
        "lt",
        0.0,
        "percent",
        2,
        "",
        {
            "operation": "yoy_growth",
            "input": {"operation": "level", "name": "operating_cash_flow", "source": "financial"},
        },
    )

    def legacy_labels(name: str) -> list[str]:
        return ["fin:operating_cash_flow"] if name == "operating_cash_flow" else []

    rev_spec = thesis.spec(rev_rule, "BKNG", thesis.rule_map(), legacy_labels)
    ocf_spec = thesis.spec(ocf_rule, "BKNG", thesis.rule_map(), legacy_labels)
    assert rev_spec["calc"] == "revenue_yoy@1"
    assert ocf_spec["calc"] == "operating_cash_flow_yoy@1"
    rev_verdict = thesis.judge(store, "ACME", rev_rule, "2026-09-30", rev_spec)
    assert rev_verdict.status == "met" and rev_verdict.value == pytest.approx(15.0)
    ocf_verdict = thesis.judge(store, "ACME", ocf_rule, "2026-09-30", ocf_spec)
    assert ocf_verdict.status == "cannot_judge" and ocf_verdict.value == pytest.approx(-10.0)


def test_rule_of_40_formula_and_soft_trend_compilation(store: KernelStore) -> None:
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "fin:net_cash_from_operating", "family": "financial", "label": "ocf"},
            {"key": "fin:capital_expenditure", "family": "financial", "label": "capex"},
        ]
    )
    quarters = [
        ("2025-03-31", "Q1", 100.0, 20.0, -5.0),
        ("2025-06-30", "Q2", 100.0, 20.0, -5.0),
        ("2025-09-30", "Q3", 100.0, 20.0, -5.0),
        ("2026-03-31", "Q1", 120.0, 30.0, -6.0),  # 20% YoY + 20% FCF margin = 40%
        ("2026-06-30", "Q2", 115.0, 23.0, -5.75),  # 15% YoY + 15% FCF margin = 30%
        ("2026-09-30", "Q3", 110.0, 16.5, -5.5),  # 10% YoY + 10% FCF margin = 20%
    ]
    rows: list[dict[str, Any]] = []
    for end, kind, rev, ocf, capex in quarters:
        for metric, value in (
            ("fin:revenue", rev),
            ("fin:net_cash_from_operating", ocf),
            ("fin:capital_expenditure", capex),
        ):
            rows.append(
                {
                    "issuer_id": 1,
                    "metric_key": metric,
                    "period_end": end,
                    "period_type": kind,
                    "dims_json": "{}",
                    "value": value,
                    "unit": "USD",
                    "currency": "USD",
                    "raw_value_text": str(value),
                    "kind": "reported",
                    "document_id": 1,
                    "extractor": "kernel.extract.companyfacts",
                    "status": "admitted",
                }
            )
    store.insert_rows("facts", rows)
    store.commit()

    derived = calc.derive(store, "ACME", "rule_of_40@1", "2026-09-30", "Q3")
    assert not isinstance(derived, calc.Failure)
    assert derived[1].value == pytest.approx(20.0) and derived[1].unit == "percent"

    soft_rule = thesis.Rule(
        "procore_rule_of_40_warning",
        "Rule of 40",
        "lt",
        30.0,
        "percent",
        1,
        "",
        {
            "operation": "trend",
            "lookback": 3,
            "horizon": 1,
            "high": False,
            "input": {"operation": "level", "name": "Rule of 40"},
        },
        soft=True,
    )
    found = thesis.spec(soft_rule, "PCOR", thesis.rule_map())
    assert found["calc"] == "trend_low@1:3:1:rule_of_40@1"
    verdict = thesis.judge(store, "ACME", soft_rule, "2026-09-30", found)
    assert verdict.status == "watch" and verdict.value == pytest.approx(10.0)


def test_newly_mapped_issuer_rules_and_release_kpi_extractors() -> None:
    mapping = thesis.rule_map()
    expected = [
        (
            "AVGO",
            "AI Semiconductor Revenue (Quarterly)",
            "fact",
            "kpi:AVGO:ai_semiconductor_revenue_yoy",
        ),
        ("BN", "Fee-Bearing Capital Growth", "fact", "kpi:BN:fee_bearing_capital_growth"),
        (
            "BN",
            "Fee-Related Earnings (FRE) Growth (BAM segment)",
            "calc",
            "yoy@1:kpi:BN:fee_related_earnings",
        ),
        ("DLO", "TPV YoY Growth (USD)", "calc", "yoy@1:kpi:DLO:tpv"),
        ("DLO", "Net Revenue Retention (NRR)", "fact", "kpi:DLO:nrr"),
        ("DLO", "Gross Profit over TPV (Take Rate)", "fact", "kpi:DLO:take_rate"),
        ("ONON", "Constant Currency Net Sales YoY", "fact", "kpi:ONON:net_sales_growth_cc"),
        ("ONON", "Gross Profit Margin", "calc", "gross_margin@1"),
        ("SNPS", "RPO YoY Growth", "calc", "yoy@1:fin:remaining_performance_obligations"),
        ("SOFI", "Net Interest Margin (NIM)", "fact", "kpi:SOFI:net_interest_margin"),
        ("SOFI", "Members YoY Growth", "calc", "yoy@1:kpi:SOFI:members"),
        ("SOFI", "Adjusted EBITDA Margin", "fact", "kpi:SOFI:adjusted_ebitda_margin"),
        ("TMO", "Organic Revenue Growth", "fact", "kpi:TMO:organic_revenue_growth"),
    ]
    for ticker, kpi_name, kind, target in expected:
        rule = thesis.Rule("r", kpi_name, "lt", 10.0, "percent", 2, "")
        got = thesis.spec(rule, ticker, mapping)
        assert got.get(kind) == target, (ticker, kpi_name, got)

    bn_cannot = thesis.spec(
        thesis.Rule("r", "Brookfield Wealth Solutions ROE", "lt", 10.0, "percent", 2, ""),
        "BN",
        mapping,
    )
    assert "cannot" in bn_cannot

    prose_cases = [
        (
            "AVGO",
            "AI revenue of $5.2 billion grew 63% year-over-year.",
            "2026-08-02",
            10,
            {"kpi:AVGO:ai_semiconductor_revenue_yoy": 63.0},
        ),
        (
            "BN",
            "Fee-bearing capital increased by $45 billion or 12% over the last twelve months. Fee-related earnings increased to $754 million.",
            "2026-09-30",
            12,
            {"kpi:BN:fee_bearing_capital_growth": 12.0, "kpi:BN:fee_related_earnings": 754e6},
        ),
        (
            "DLO",
            "Net revenue retention rate (NRR) was 145%. Gross profit over TPV was 0.92%.",
            "2026-09-30",
            12,
            {"kpi:DLO:nrr": 145.0, "kpi:DLO:take_rate": 0.92},
        ),
        (
            "ONON",
            "Third quarter net sales increased by 24.9% to CHF 794.4 million, or by 34.5% on a constant currency basis.",
            "2026-09-30",
            12,
            {"kpi:ONON:net_sales_growth_cc": 34.5},
        ),
    ]
    for ticker, text, end, fye, want in prose_cases:
        rows = release.facts_from_prose(
            [(1, text)],
            ticker=ticker,
            issuer_id=1,
            document_id=1,
            captured_at="2026-11-01T00:00:00+00:00",
            period_end=end,
            fye_month=fye,
        )
        got = {str(r["metric_key"]): float(r["value"]) for r in rows}
        assert got == pytest.approx(want), (ticker, got)

    dlo_html = """<html><body>
    <table>
      <tr><th>In millions</th><th>Three Months Ended September 30, 2026</th></tr>
      <tr><td colspan="2">Key Performance Indicators</td></tr>
      <tr><td>TPV</td><td>$18,345</td></tr>
      <tr><td colspan="2">Other Slide</td></tr>
      <tr><td>TPV</td><td>$330</td></tr>
    </table></body></html>"""
    dlo_tables = tables.parse(dlo_html)
    dlo_rows = release.facts_from_tables(
        dlo_tables,
        [10],
        ticker="DLO",
        issuer_id=1,
        document_id=1,
        captured_at="2026-11-01T00:00:00+00:00",
        fye_month=12,
    )
    tpv = [r for r in dlo_rows if r["metric_key"] == "kpi:DLO:tpv"]
    assert len(tpv) == 1 and float(tpv[0]["value"]) == pytest.approx(18_345e6)

    sofi_html = """<html><body>
    <table>
      <tr><th></th><th>Three Months Ended September 30, 2026</th></tr>
      <tr><td>Net Interest Margin</td><td>5.84%</td></tr>
      <tr><td>Adjusted EBITDA Margin (Non-GAAP)</td><td>27%</td></tr>
    </table>
    <table>
      <tr><th></th><th>As of September 30, 2026</th></tr>
      <tr><td>Members</td><td>10,125,000</td></tr>
    </table></body></html>"""
    sofi_tables = tables.parse(sofi_html)
    sofi_rows = release.facts_from_tables(
        sofi_tables,
        [11, 12],
        ticker="SOFI",
        issuer_id=1,
        document_id=1,
        captured_at="2026-11-01T00:00:00+00:00",
        fye_month=12,
    )
    sofi_got = {str(r["metric_key"]): float(r["value"]) for r in sofi_rows}
    assert sofi_got["kpi:SOFI:net_interest_margin"] == pytest.approx(5.84)
    assert sofi_got["kpi:SOFI:members"] == pytest.approx(10_125_000.0)
    assert sofi_got["kpi:SOFI:adjusted_ebitda_margin"] == pytest.approx(27.0)

    tmo_html = """<html><body>
    <table>
      <tr><th></th><th>Three Months Ended September 26, 2026</th></tr>
      <tr><td>Organic Revenue Growth (Non-GAAP Measure)</td><td>4%</td></tr>
    </table></body></html>"""
    tmo_tables = tables.parse(tmo_html)
    tmo_rows = release.facts_from_tables(
        tmo_tables,
        [12],
        ticker="TMO",
        issuer_id=1,
        document_id=1,
        captured_at="2026-11-01T00:00:00+00:00",
        fye_month=12,
    )
    assert [(r["metric_key"], r["value"]) for r in tmo_rows] == [
        ("kpi:TMO:organic_revenue_growth", 4.0)
    ]


def test_prose_kpi_aligns_to_52_53_week_table_end() -> None:
    avgo_html = """<html><body>
    <table>
      <tr><th>In millions</th><th>Three Months Ended November 1, 2026</th></tr>
      <tr><td>Net revenue</td><td>$35,442</td></tr>
    </table></body></html>"""
    avgo_tables = tables.parse(avgo_html, fye_month=10)
    rows = release.facts_from_prose(
        [(1, "AI semiconductor revenue of $22.3 billion increased 245% year-over-year.")],
        ticker="AVGO",
        issuer_id=1,
        document_id=1,
        captured_at="2026-12-17T00:00:00+00:00",
        period_end="2026-10-31",
        fye_month=10,
        tables=avgo_tables,
    )
    assert len(rows) == 1
    assert rows[0]["metric_key"] == "kpi:AVGO:ai_semiconductor_revenue_yoy"
    assert (rows[0]["period_end"], rows[0]["period_type"]) == ("2026-11-01", "Q4")
    assert float(rows[0]["value"]) == pytest.approx(245.0)


def test_metric_aliases_resolve_legacy_duplicates_and_carried_verdicts_tag_or_retire(
    tmp_path: Path,
) -> None:
    """M-69: facts.get resolves canonical + alias keys preferring canonical native facts and
    duplicate OCF/PPE ladders are retired. M-70: carried legacy rows are tagged visibly when
    used (<8 native quarters) and retired as fallbacks once >= 8 native quarters exist."""
    from kernel import extract

    ladder_names = {lad["line_item"] for lad in extract.ladders()}
    assert "operating_cash_flow" not in ladder_names and "investments_in_ppe" not in ladder_names
    assert "net_cash_from_operating" in ladder_names and "capital_expenditure" in ladder_names

    store = KernelStore.create(tmp_path / "m69_m70.db")
    store.begin()
    iid = store.ensure_issuer("ACME")
    store.ensure_metrics(
        [
            {"key": "fin:operating_cash_flow", "family": "financial", "label": "ocf legacy"},
            {"key": "fin:net_cash_from_operating", "family": "financial", "label": "ocf"},
            {"key": "kpi:ACME:arr_growth", "family": "kpi", "label": "ARR growth"},
            {"key": "kpi:ACME:arr_growth_legacy", "family": "kpi", "label": "ARR growth"},
        ]
    )
    # Only legacy alias stored for Q1 -> querying canonical fin:net_cash_from_operating finds it!
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "fin:operating_cash_flow",
            "period_end": "2025-03-31",
            "period_type": "Q1",
            "dims_json": "{}",
            "value": 500e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "captured_at": "2025-05-01",
        },
    )
    # M-70 part 1: < 8 native quarters -> carried fallback is allowed AND explicitly tagged!
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "kpi:ACME:arr_growth_legacy",
            "period_end": "2026-06-30",
            "period_type": "Q2",
            "dims_json": "{}",
            "value": 15.0,
            "unit": "percent",
            "kind": "reported",
            "legacy_ref": "legacy:kpi:1",
            "status": "admitted",
            "captured_at": "2026-08-01",
        },
    )
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "kpi:ACME:arr_growth",
            "period_end": "2026-09-30",
            "period_type": "Q3",
            "dims_json": "{}",
            "value": 18.0,
            "unit": "percent",
            "kind": "reported",
            "extractor": "kernel.extract.release_table",
            "status": "admitted",
            "captured_at": "2026-11-01",
        },
    )
    # Add overlapping Q3 carried row so _agrees passes on Q3
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "kpi:ACME:arr_growth_legacy",
            "period_end": "2026-09-30",
            "period_type": "Q3",
            "dims_json": "{}",
            "value": 18.0,
            "unit": "percent",
            "kind": "reported",
            "legacy_ref": "legacy:kpi:2",
            "status": "admitted",
            "captured_at": "2026-11-01",
        },
    )
    store.commit()
    got = facts.get(store, "ACME", ["fin:net_cash_from_operating"])
    assert got.one("fin:net_cash_from_operating", "2025-03-31", "Q1") is not None

    rule = thesis.Rule("arr_min", "ARR growth", "lt", 20.0, "percent", 2, "", None)
    spec_dict = {"fact": "kpi:ACME:arr_growth", "also": "kpi:ACME:arr_growth_legacy"}
    v_carried = thesis.judge(store, "ACME", rule, "2026-09-30", spec_dict)
    assert v_carried.status == "broken"
    assert v_carried.note is not None and "[carried legacy fact]" in v_carried.note

    # M-70 part 2: once >= 8 native quarters exist, pure carried legacy fallback is retired!
    store.begin()
    for end, pt in (
        ("2024-06-30", "Q2"),
        ("2024-09-30", "Q3"),
        ("2024-12-31", "Q4"),
        ("2025-03-31", "Q1"),
        ("2025-06-30", "Q2"),
        ("2025-09-30", "Q3"),
        ("2025-12-31", "Q4"),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "kpi:ACME:arr_growth",
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": 25.0,
                "unit": "percent",
                "kind": "reported",
                "extractor": "kernel.extract.release_table",
                "status": "admitted",
                "captured_at": "2026-02-01",
            },
        )
    store.commit()
    # Now native_quarters == 8 (Q3 2026 + 7 earlier), Q2 2026 only exists in carried legacy -> retired!
    v_retired = thesis.judge(store, "ACME", rule, "2026-09-30", spec_dict)
    assert v_retired.status == "cannot_judge"
    assert v_retired.note is None or "[carried legacy fact]" not in v_retired.note
    store.close()
