from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kernel import guards, reader, thesis
from kernel.store import KernelStore

# Eight synthetic quarters, newest first, and a slowly rising growth series (10 to 13.5).
ENDS = [
    "2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31",
    "2025-09-30", "2025-06-30", "2025-03-31", "2024-12-31",
]  # fmt: skip
_TYPE = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.insert_rows(
        "documents",
        [
            {"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing", "period_end": "2026-06-30"},
            {"id": 2, "issuer_id": 1, "kind": "sec_earnings_filing", "period_end": "2022-06-30"},
        ],
    )
    kernel.insert_rows(
        "metrics", [{"key": "kpi:g", "issuer_id": 1, "family": "kpi", "label": "growth"}]
    )
    rows: list[dict[str, Any]] = [
        {
            "issuer_id": 1,
            "metric_key": "kpi:g",
            "period_end": end,
            "period_type": _TYPE[end[5:]],
            "dims_json": "{}",
            "value": 13.5 - index * 0.5,
            "unit": "percent",
            "raw_value_text": f"{13.5 - index * 0.5:.1f}",
            "kind": "reported",
            "document_id": 1,
            "status": "admitted",
        }
        for index, end in enumerate(ENDS)
    ]
    kernel.insert_rows("facts", rows)
    kernel.commit()
    yield kernel
    kernel.close()


def _passage(store: KernelStore, document_id: int, text: str) -> int:
    store.begin()
    passage_id = store.insert_one(
        "passages",
        {"document_id": document_id, "kind": "page", "locator_json": '{"page": 3}', "text": text},
    )
    store.index_passages(document_id)
    store.commit()
    return passage_id


def _rule(rule_id: str, kpi: str, comparator: str, threshold: float) -> thesis.Rule:
    return thesis.Rule(rule_id, kpi, comparator, threshold, "percent", 1, "")


def _audit(store: KernelStore, *rules: thesis.Rule) -> dict[str, guards.Audit]:
    owner = thesis.Thesis("ACME", "sha", {}, {rule.rule_id: rule for rule in rules})
    return {found.rule_id: found for found in guards.audit(store, "ACME", owner)}


def test_quarter_ends_merge_a_52_week_calendar(store: KernelStore) -> None:
    """Ends a few days apart are one quarter; the end most facts use stands for it."""
    store.begin()
    store.insert_rows("metrics", [{"key": "kpi:h", "issuer_id": 1, "family": "kpi", "label": "h"}])
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": key,
                "period_end": end,
                "period_type": "Q3",
                "dims_json": "{}",
                "value": 1.0,
                "unit": "percent",
                "kind": "reported",
                "status": "admitted",
            }
            for key, end in (
                ("kpi:h", "2026-09-30"),
                ("kpi:h", "2026-09-27"),
                ("kpi:h", "2099-09-30"),
            )
        ],
    )
    store.commit()
    assert guards.quarter_ends(store, "ACME", 3) == ENDS[:3]  # a future end is never judged


def test_a_metric_named_in_stored_text_is_a_parse_gap(store: KernelStore) -> None:
    found = _passage(store, 1, "Widget backlog rose to 1.2 billion units in the quarter.")
    _passage(store, 2, "Widget backlog was 0.4 billion units.")  # outside the 8 quarters
    got = _audit(store, _rule("backlog", "Widget backlog (units)", "lt", 1.0))["backlog"]
    assert (got.verdict, got.with_value, len(got.quarters)) == ("parse_gap", 0, 8)
    assert got.cannot == {"not_reported: no mapping from this rule to a fact or formula": 8}
    assert [(hit.ref, hit.where) for hit in got.hits] == [
        (f"p{found}", "sec_earnings_filing 2026-06-30")
    ]
    assert "Widget backlog rose" in got.hits[0].text


def test_a_metric_no_text_names_is_not_disclosed(store: KernelStore) -> None:
    _passage(store, 1, "Revenue grew; the widget count is not reported.")
    got = _audit(store, _rule("backlog", "Widget backlog", "lt", 1.0))["backlog"]
    assert (got.verdict, got.hits) == ("not_disclosed", ())
    assert got.why.startswith("no value in 8 of 8 quarters")


def test_an_and_rule_over_a_missing_metric_is_unreachable(store: KernelStore) -> None:
    children = (
        replace(_rule("both.1", "growth", "lt", 50.0), soft=True),
        replace(
            _rule("both.2", "Product penetration by country (% of customers)", "lt", 0.0), soft=True
        ),
    )
    compound = thesis.Rule(
        "both", "growth and penetration", "and", 0.0, "percent", 1, "", soft=True, op="and",
        children=children,
    )  # fmt: skip
    got = _audit(store, compound)["both"]
    assert got.verdict == "unreachable"
    assert got.why.startswith("AND needs Product penetration by country")
    assert [child.verdict for child in got.children] == ["always_breached", "not_disclosed"]
    assert set(got.statuses) == {"cannot_judge"}


def test_a_unit_that_cannot_match_the_series_is_unreachable(store: KernelStore) -> None:
    rule = thesis.Rule("level", "growth", "lt", 5.0, "millions", 1, "")
    got = _audit(store, rule)["level"]
    assert got.verdict == "unreachable"
    assert "unit_mismatch" in got.why


def test_a_threshold_far_outside_the_range_is_flagged_as_a_heuristic(store: KernelStore) -> None:
    got = _audit(store, _rule("floor", "growth", "lt", -20.0))["floor"]
    assert got.verdict == "far_from_range"
    assert got.observed == (10.0, 13.5, 13.5)
    assert got.why == "threshold -20 is 30 outside the 8-quarter range 10 to 13.5 (span 3.5)"


def test_a_rule_breached_in_every_quarter_is_always_breached(store: KernelStore) -> None:
    got = _audit(store, _rule("floor", "growth", "lt", 15.0))["floor"]
    assert (got.verdict, got.statuses) == ("always_breached", ("broken",) * 8)


def test_a_rule_inside_the_range_is_ok(store: KernelStore) -> None:
    got = _audit(store, _rule("floor", "growth", "lt", 12.25))["floor"]
    assert (got.verdict, got.why, got.with_value) == ("ok", "", 8)
    assert guards.table([got]).splitlines()[1].split()[:4] == ["ACME", "floor", "ok", "8/8"]


def test_the_company_page_lists_only_flagged_guards(store: KernelStore, tmp_path: Path) -> None:
    found = _passage(store, 1, "Widget backlog rose to 1.2 billion units.")
    document = {
        "break_rules": [
            {"rule_id": "fine", "kpi_name": "growth", "comparator": "lt", "threshold": 12.25,
             "unit": "percent"},
            {"rule_id": "backlog", "kpi_name": "Widget backlog", "comparator": "lt",
             "threshold": 1.0, "unit": "percent"},
        ]
    }  # fmt: skip
    (tmp_path / "ACME.json").write_text(json.dumps(document), encoding="utf-8")
    assert "Not audited yet" in reader.company(store, "ACME", tmp_path)
    assert guards.record(store, ["ACME"], tmp_path) == {"ACME:backlog": "parse_gap"}
    html = reader.company(store, "ACME", tmp_path)  # reads the stored audit, judges nothing
    section = html.split("Guard check (1)")[1].split("</section>")[0]
    assert "backlog" in section and "parse gap" in section and "fine" not in section
    assert f"href='/s/p{found}'" in section and "0 of 8 quarters with a value" in section


def test_a_series_stored_only_with_dimensions_is_unreachable(store: KernelStore) -> None:
    """The rule reads the plain figure; a series kept only under a dimension never reaches it."""
    store.begin()
    store.insert_rows(
        "metrics", [{"key": "kpi:p", "issuer_id": 1, "family": "kpi", "label": "pen"}]
    )
    store.insert_rows(
        "facts",
        [
            {"issuer_id": 1, "metric_key": "kpi:p", "period_end": end, "period_type": _TYPE[end[5:]],
             "dims_json": '{"metric_nature":"qualitative"}', "value": 58.0, "unit": "percent",
             "kind": "reported", "status": "admitted"}
            for end in ENDS
        ],
    )  # fmt: skip
    store.commit()
    got = _audit(store, _rule("pen", "pen", "lt", 50.0))["pen"]
    assert got.verdict == "unreachable"
    assert got.why == (
        'kpi:p is stored only with dimensions {"metric_nature": "qualitative"}; '
        "the rule reads the plain figure"
    )


def test_a_universal_tail_guard_far_from_the_range_is_ok(store: KernelStore) -> None:
    """A catastrophe floor (revenue below 0) is far from the range on purpose."""
    got = _audit(store, _rule("universal_revenue_decline", "growth", "lt", -20.0))
    assert (got["universal_revenue_decline"].verdict, got["universal_revenue_decline"].why) == (
        "ok",
        "a universal tail guard: far from the range by design",
    )


def test_a_held_name_with_no_guard_that_can_fire_is_naked(
    store: KernelStore, tmp_path: Path
) -> None:
    """Legacy morning stage 0h (position_guard check a): a held name needs a downside
    guard; here at least one guard must audit ok. A held name with no thesis file is naked too."""
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.ensure_issuer("ZETA", list_type="portfolio")
    store.ensure_issuer("EVAL", list_type="evaluation")
    store.commit()
    rule = {"rule_id": "backlog", "kpi_name": "Widget backlog", "comparator": "lt",
            "threshold": 1.0, "unit": "percent"}  # fmt: skip
    (tmp_path / "ACME.json").write_text(json.dumps({"break_rules": [rule]}), encoding="utf-8")
    (tmp_path / "EVAL.json").write_text(json.dumps({"break_rules": [rule]}), encoding="utf-8")
    names = ["ACME", "ZETA", "EVAL"]
    assert guards.record(store, names, tmp_path) == {
        "ACME:backlog": "not_disclosed",
        "ACME:naked": "no guard is ok (1 not_disclosed)",
        "ZETA:naked": "no thesis file",
        "EVAL:backlog": "not_disclosed",
    }  # an evaluation name is not a position, so it is never naked
    found = guards.audit_all(store, names, tmp_path)
    bare = guards.naked(store, names, tmp_path, found)
    assert guards.table(found, bare).splitlines()[-2:] == [
        "Naked position: ACME: no guard is ok (1 not_disclosed)",
        "Naked position: ZETA: no thesis file",
    ]
    assert "naked position" in reader.company(store, "ACME", tmp_path)
    page = reader.company(store, "ZETA", tmp_path)
    assert "naked position" in page and "no thesis file" in page
    usable = {**rule, "kpi_name": "growth", "threshold": 12.25}  # inside the range: ok
    (tmp_path / "ACME.json").write_text(json.dumps({"break_rules": [usable]}), encoding="utf-8")
    found = guards.audit_all(store, ["ACME"], tmp_path)
    assert guards.naked(store, ["ACME"], tmp_path, found) == {}
