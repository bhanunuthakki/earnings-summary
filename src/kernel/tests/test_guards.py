from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, guards, reader, thesis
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


GUARD = {"rule_id": "backlog", "kpi_name": "Widget backlog", "comparator": "lt",
         "threshold": 1.0, "unit": "percent"}  # fmt: skip
USABLE = {**GUARD, "kpi_name": "growth", "threshold": 12.25}  # inside the range: ok
TODAY = dt.date(2026, 11, 30)
NO_BEAR = "no bear case: no DCF run on file"


def _thesis(root: Path, ticker: str, rule: dict[str, Any], updated: str | None) -> None:
    body: dict[str, Any] = {"break_rules": [rule]} | ({"last_updated": updated} if updated else {})
    (root / f"{ticker}.json").write_text(json.dumps(body), encoding="utf-8")


def _bear(store: KernelStore, ticker: str, bear: float, price: float) -> None:
    carried = {"value_per_share": price * 1.2, "bear": bear, "bull": price * 1.5, "price": price}
    dcf.save(store, ticker, "legacy_value", carried, on="2026-11-01", source={})


def _naked(store: KernelStore, names: list[str], root: Path) -> dict[str, str]:
    return guards.naked(store, names, root, guards.audit_all(store, names, root), today=TODAY)


def test_a_held_name_with_no_guard_that_can_fire_is_naked(
    store: KernelStore, tmp_path: Path
) -> None:
    """Legacy morning stage 0h, check (a): a held name needs a downside guard; here at least
    one guard must audit ok. A held name with no thesis file fails all three checks."""
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.ensure_issuer("ZETA", list_type="portfolio")
    store.ensure_issuer("EVAL", list_type="evaluation")
    store.commit()
    _thesis(tmp_path, "ACME", GUARD, dt.date.today().isoformat())
    _thesis(tmp_path, "EVAL", GUARD, None)
    _bear(store, "ACME", 50.0, 100.0)
    names = ["ACME", "ZETA", "EVAL"]
    assert guards.record(store, names, tmp_path) == {
        "ACME:backlog": "not_disclosed",
        "ACME:naked": "no guard is ok (1 not_disclosed)",
        "ZETA:naked": f"no thesis file; {NO_BEAR}; no thesis date on file",
        "EVAL:backlog": "not_disclosed",
    }  # an evaluation name is not a position, so it is never naked
    found = guards.audit_all(store, names, tmp_path)
    bare = guards.naked(store, names, tmp_path, found)
    assert guards.table(found, bare).splitlines()[-2:] == [
        "Naked position: ACME: no guard is ok (1 not_disclosed)",
        f"Naked position: ZETA: no thesis file; {NO_BEAR}; no thesis date on file",
    ]
    assert "naked position" in reader.company(store, "ACME", tmp_path)
    page = reader.company(store, "ZETA", tmp_path)
    assert "naked position" in page and "no thesis file" in page
    _thesis(tmp_path, "ACME", USABLE, dt.date.today().isoformat())
    found = guards.audit_all(store, ["ACME"], tmp_path)
    assert guards.naked(store, ["ACME"], tmp_path, found) == {}


def test_a_held_name_needs_a_bear_case_below_the_price(store: KernelStore, tmp_path: Path) -> None:
    """Check (b), legacy bear_lint: missing or not-a-bear fails; a shallow bear passes."""
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    _thesis(tmp_path, "ACME", USABLE, "2026-11-01")
    assert _naked(store, ["ACME"], tmp_path) == {"ACME": NO_BEAR}
    _bear(store, "ACME", 100.0, 100.0)  # the run's own price: no stored quote
    got = _naked(store, ["ACME"], tmp_path)["ACME"]
    assert got.startswith("bear case 100.00 is at or above the price 100.00 [s:")
    _bear(store, "ACME", 95.0, 100.0)  # 5% below: shallow, which legacy passed
    assert _naked(store, ["ACME"], tmp_path) == {}


def test_a_held_name_needs_a_thesis_updated_within_90_days(
    store: KernelStore, tmp_path: Path
) -> None:
    """Check (c), legacy thesis freshness: over 90 days, or no date, fails. A verdict the
    kernel stored later than the file's date counts, as legacy read its evaluator's stamp."""
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    _bear(store, "ACME", 50.0, 100.0)
    _thesis(tmp_path, "ACME", USABLE, "2026-09-01")  # exactly 90 days
    assert _naked(store, ["ACME"], tmp_path) == {}
    _thesis(tmp_path, "ACME", USABLE, "2026-08-31")
    assert _naked(store, ["ACME"], tmp_path) == {
        "ACME": "thesis stale: last updated or judged 2026-08-31, 91 days ago"
    }
    issuer = store.issuer_id("ACME")
    assert issuer is not None
    verdict = thesis.Verdict(
        rule_id="growth", status="intact", reason="ok", period_end="2026-09-30",
        period_type="quarter", value=12.0, unit="percent", source="",
    )  # fmt: skip
    thesis.record(store, issuer, [verdict], "sha")
    assert _naked(store, ["ACME"], tmp_path) == {}  # judged today (the real clock)


def test_the_gate_skips_small_positions_cash_and_index_funds(
    store: KernelStore, tmp_path: Path
) -> None:
    """Legacy scope: under 0.5% of the book, cash-like and index funds are not naked bets."""
    store.begin()
    for ticker in ("ACME", "TINY", "SPY", "SGOV"):
        store.ensure_issuer(ticker, list_type="portfolio")
    store.commit()
    weights = {"ACME": 0.2, "TINY": 0.004, "SPY": 0.3, "SGOV": 0.1}
    store.add_series(
        [
            {"series_key": f"weight:{t}", "ticker": "BOOK", "kind": "weight",
             "observed_on": "2026-11-30", "period_end": None, "value": w, "unit": "ratio",
             "currency": None, "publisher": "test", "detail_json": "{}",
             "captured_at": "2026-11-30T00:00:00+00:00", "supersedes_id": None}
            for t, w in weights.items()
        ]
    )  # fmt: skip
    assert list(_naked(store, list(weights), tmp_path)) == ["ACME"]


def _entry(store: KernelStore, ticker: str, kind: str, body: str, detail: dict[str, Any]) -> None:
    store.begin()
    store.insert_one(
        "journal",
        {"issuer_id": store.ensure_issuer(ticker), "kind": kind, "body": body,
         "created_at": "2026-11-01T00:00:00+00:00", "detail_json": json.dumps(detail)},
    )  # fmt: skip
    store.commit()


def test_a_high_conviction_name_with_no_add_rung_gets_an_advisory_only(
    store: KernelStore, tmp_path: Path
) -> None:
    """Legacy position_guard add_trigger: a high-conviction held name needs an add rung (an
    add-kind intent, or a below-price rung near a buy verb). It is advisory: never naked."""
    store.begin()
    for ticker in ("ACME", "BETA", "GAMA", "DELT", "LOWC"):
        store.ensure_issuer(ticker, list_type="portfolio")
    store.commit()
    for ticker, level in (("ACME", "high"), ("BETA", "5"), ("GAMA", "high"), ("DELT", "high")):
        _entry(store, ticker, "position", "excerpt", {"entry_conviction": level})
    _entry(store, "LOWC", "position", "excerpt", {"entry_conviction": "medium"})
    _entry(store, "ACME", "intent", "close <$50 -> cut to 2%", {"intent_kind": "target_weight_pct"})
    _entry(store, "BETA", "intent", "hold at 4%", {"intent_kind": "target_weight_pct"})
    _entry(store, "GAMA", "intent", "re-add below $40 if intact", {"intent_kind": "x"})
    _entry(store, "DELT", "intent", "rung", {"intent_kind": "add_rung"})
    _thesis(tmp_path, "ACME", USABLE, TODAY.isoformat())
    _bear(store, "ACME", 50.0, 100.0)
    names = ["ACME", "BETA", "GAMA", "DELT", "LOWC"]
    advisory = {"ACME": guards.NO_ADD_RUNG}  # a cut rung is not an add rung
    advisory["BETA"] = guards.NO_ADD_RUNG  # 5 on the 1-5 scale is high; no rung in the intent
    assert guards.no_add_rung(store, names) == advisory
    assert "ACME" not in _naked(store, names, tmp_path)  # the advisory never makes a name naked
    recorded = guards.record(store, names, tmp_path)
    assert recorded["ACME:add_rung"] == recorded["BETA:add_rung"] == guards.NO_ADD_RUNG
    assert "GAMA:add_rung" not in recorded and "LOWC:add_rung" not in recorded
    found = guards.audit_all(store, ["ACME"], tmp_path)
    last = guards.table(found, {}, advisory).splitlines()[-1]
    assert last == f"Advisory: BETA: {guards.NO_ADD_RUNG}"
    assert f"Advisory: {guards.NO_ADD_RUNG}" in reader.company(store, "ACME", tmp_path)
