from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, calc, facts, passages, thesis
from kernel.store import KernelStore

_FACT: dict[str, Any] = {
    "issuer_id": 1,
    "metric_key": "fin:revenue",
    "metric_def_version": None,
    "period_start": None,
    "period_end": "2026-09-30",
    "period_type": "Q3",
    "dims_json": "[]",
    "value": 100.0,
    "text_value": None,
    "unit": "USD",
    "currency": "USD",
    "scale": None,
    "basis": None,
    "scope": None,
    "raw_label": None,
    "raw_value_text": None,
    "excerpt": None,
    "speaker": None,
    "kind": "reported",
    "formula_id": None,
    "inputs_json": None,
    "document_id": 1,
    "passage_id": None,
    "evidence_ref": None,
    "locator_json": None,
    "extractor": "xbrl",
    "extractor_version": None,
    "confidence": None,
    "captured_at": "2026-10-30T00:00:00",
    "status": "admitted",
    "reason_code": None,
    "supersedes_id": None,
    "legacy_ref": None,
}


def _fact(fact_id: int, **overrides: Any) -> dict[str, Any]:
    return {"id": fact_id, **_FACT, **overrides}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    doc: dict[str, Any] = {
        "issuer_id": 1,
        "kind": "sec_10q",
        "source": "sec_xbrl",
        "filed_at": "2026-10-30",
    }
    kernel.insert_rows(
        "documents",
        [
            {"id": 1, **doc},
            {"id": 2, **doc, "filed_at": "2027-02-01"},  # later filing (restatement)
            {
                "id": 3,
                **doc,
                "source": "fmp",
                "kind": "fmp_income_statement",
                "filed_at": "2027-03-01",
            },
            {"id": 4, **doc, "source": "transcript_audio", "kind": "earnings_call_transcript"},
        ],
    )
    kernel.insert_rows(
        "metrics",
        [
            {"key": "fin:revenue", "issuer_id": None, "family": "financial", "label": "revenue"},
            {
                "key": "fin:net_income",
                "issuer_id": None,
                "family": "financial",
                "label": "net_income",
            },
            {
                "key": "fin:total_stockholders_equity",
                "issuer_id": None,
                "family": "financial",
                "label": "equity",
            },
            {"key": "kpi:1", "issuer_id": 1, "family": "kpi", "label": "Revenue YoY Growth (USD)"},
            {
                "key": "kpi:2",
                "issuer_id": 1,
                "family": "kpi",
                "label": "Revenue YoY Growth Deceleration (YoY of YoY growth rate)",
            },
            {"key": "kpi:3", "issuer_id": 1, "family": "kpi", "label": "ROE"},
        ],
    )
    yield kernel
    kernel.close()


def test_resolution_ranks_issuer_documents_then_the_latest_filing(store: KernelStore) -> None:
    store.insert_rows(
        "facts",
        [
            _fact(1, value=100.0, document_id=1),
            _fact(2, value=101.0, document_id=2),  # restated in a later issuer filing
            _fact(3, value=150.0, document_id=3),  # vendor, even later
            _fact(4, value=7.0, period_end="2026-06-30 00:00:00", period_type="Q2"),
        ],
    )
    result = facts.get(store, "acme", ["revenue"], periods=["2026-09-30", "2026-03-31"])
    winner = result.one("fin:revenue", "2026-09-30")
    assert winner is not None
    assert (winner.fact_id, winner.agreement, winner.cite) == (2, "conflict", "[f:2]")
    assert [alt.fact_id for alt in winner.alternates] == [1, 3]
    assert (winner.basis, winner.scope, winner.dims) == ("unknown", "unknown", "{}")
    assert result.missing == [facts.Missing("revenue", "2026-03-31", "no_admitted_fact")]
    # Legacy period text is normalized to an ISO date on read.
    assert (
        facts.get(store, "ACME", ["revenue"], period_type="Q2").facts[0].period_end == "2026-06-30"
    )
    assert facts.get(store, "NOPE", ["revenue"]).missing[0].reason == "unknown_issuer"
    assert facts.get(store, "ACME", ["nope"]).missing[0].reason == "unknown_metric"


def test_rounding_differences_agree_and_as_of_hides_later_captures(store: KernelStore) -> None:
    store.insert_rows(
        "facts",
        [
            _fact(1, value=11.789, document_id=3),
            _fact(2, value=11.77, document_id=1, captured_at="2027-01-01T00:00:00"),
        ],
    )
    winner = facts.get(store, "ACME", ["revenue"]).facts[0]
    assert (winner.fact_id, winner.agreement) == (2, "agree")
    before = facts.get(store, "ACME", ["revenue"], as_of="2026-12-31").facts[0]
    assert (before.fact_id, before.agreement) == (1, "single")


def _quarters(metric: str, values: dict[str, float], first_id: int) -> list[dict[str, Any]]:
    types = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}
    return [
        _fact(
            first_id + n,
            metric_key=metric,
            period_end=period,
            period_type=types[period[5:]],
            value=value,
        )
        for n, (period, value) in enumerate(values.items())
    ]


def test_formulas_name_their_inputs(store: KernelStore) -> None:
    store.insert_rows(
        "facts",
        _quarters(
            "fin:net_income",
            {"2025-12-31": 1, "2026-03-31": 2, "2026-06-30": 3, "2026-09-30": 4},
            10,
        )
        + _quarters("fin:total_stockholders_equity", {"2026-09-30": 50}, 20)
        + _quarters("kpi:1", {"2025-09-30": 20.0, "2026-09-30": 25.0}, 30),
    )
    roe = calc.run(
        "roe_ttm@1",
        [
            calc.series(store, "ACME", "fin:net_income"),
            calc.series(store, "ACME", "fin:total_stockholders_equity"),
        ],
        "2026-09-30",
        "Q3",
    )
    assert isinstance(roe, calc.Derivation)
    assert roe.value == pytest.approx(20.0)
    assert [fact.fact_id for _, fact in roe.inputs] == [10, 11, 12, 13, 20]
    decel = calc.run(
        "revenue_growth_decel@1", [calc.series(store, "ACME", "kpi:1")], "2026-09-30", "Q3"
    )
    assert isinstance(decel, calc.Derivation)
    assert decel.value == pytest.approx(-25.0)  # growth sped up from 20% to 25%
    missing = calc.run(
        "revenue_growth_decel@1", [calc.series(store, "ACME", "kpi:1")], "2025-09-30", "Q3"
    )
    assert missing == calc.Failure("revenue_growth_decel@1", "2025-09-30", "no_year_ago_growth")
    assert calc.run("nope@1", [], "2026-09-30", "Q3") == calc.Failure(
        "nope@1", "2026-09-30", "unknown_formula"
    )


def test_rederive_replaces_lineage_less_legacy_calculations(store: KernelStore) -> None:
    lineage_less: dict[str, Any] = {
        "status": "candidate",
        "reason_code": "missing_derivation_inputs",
        "kind": "derived",
        "document_id": None,
        "extractor": "kpi_transform_derived",
        "unit": "percent",
    }
    store.insert_rows(
        "facts",
        [
            *_quarters("kpi:1", {"2025-09-30": 20.0, "2026-09-30": 25.0}, 30),
            _fact(40, metric_key="kpi:2", value=-25.0, legacy_ref="kpi_facts:40", **lineage_less),
            _fact(41, metric_key="kpi:3", value=9.0, legacy_ref="kpi_facts:41", **lineage_less),
        ],
    )
    report = calc.rederive_legacy(store)
    assert report.to_json() == {
        "replaced": {"revenue_growth_decel@1": 1},
        "agree_with_legacy": 1,
        "differ_from_legacy": 0,
        "not_derived": {"roe_ttm@1:no_equity": 1},
    }
    (row,) = store.conn.execute("SELECT * FROM facts WHERE supersedes_id = 40").fetchall()
    assert (row["status"], row["kind"], row["formula_id"], row["extractor"]) == (
        "admitted",
        "derived",
        "revenue_growth_decel@1",
        "kernel.calc",
    )
    assert [item["fact_id"] for item in json.loads(row["inputs_json"])["inputs"]] == [31, 30]
    status = dict(
        store.conn.execute("SELECT id, status FROM facts WHERE id IN (40, 41)").fetchall()
    )
    assert status == {40: "superseded", 41: "candidate"}
    assert facts.get(store, "ACME", ["kpi:2"]).facts[0].fact_id == row["id"]


def test_passage_search_quotes_user_text(store: KernelStore) -> None:
    turn: dict[str, Any] = {"document_id": 4, "kind": "transcript_turn", "cells_json": None}
    store.insert_rows(
        "passages",
        [
            {
                **turn,
                "locator_json": '{"seq": 2, "current": true}',
                "speaker": "CFO",
                "text": "We raised 2026 capex guidance to $135-145 billion.",
                "legacy_ref": "s:1",
            },
            {
                **turn,
                "locator_json": '{"seq": 1, "current": true}',
                "speaker": "CEO",
                "text": "Good afternoon.",
                "legacy_ref": "s:2",
            },
        ],
    )
    assert store.index_passages() == 2
    (hit,) = passages.search(store, 'capex "guidance', ticker="ACME")  # unbalanced quote
    assert passages.search(store, "capex OR NEAR(", ticker="ACME") == []  # operators stay words
    assert (hit.speaker, hit.seq, hit.current, hit.cite) == (
        "CFO",
        2,
        True,
        f"[p:{hit.passage_id}]",
    )
    assert passages.search(store, "capex", ticker="OTHER") == []
    assert passages.search(store, "  ") == []
    assert [p.speaker for p in passages.document(store, 4)] == ["CEO", "CFO"]


def test_gate_parses_figures_and_skips_years_and_quarters() -> None:
    found = [
        (figure.value, figure.tolerance)
        for figure in artifacts.figures(
            "In Q3 FY2026 capex guidance was $135\u2013145 billion, up 26.36% in 2026."
        )
    ]
    assert found == [(135e9, 0.5e9), (145e9, 0.5e9), (26.36, 0.005)]
    assert [f.text for f in artifacts.figures("Revenue [f:12] rose 1.7 percentage points.")] == [
        "1.7 percentage points"
    ]


def test_gate_refuses_unsupported_figures_and_reuses_unchanged_inputs(store: KernelStore) -> None:
    store.insert_rows(
        "facts",
        [
            _fact(1, value=64_601_000_000.0),
            _fact(2, value=26.36, metric_key="kpi:1", unit="percent"),
            _fact(3, value=5.0, status="candidate", reason_code="missing_unit"),
        ],
    )
    store.insert_rows(
        "passages",
        [
            {
                "document_id": 4,
                "kind": "transcript_turn",
                "locator_json": "{}",
                "speaker": "CFO",
                "text": "Expenses rose 68% year over year.",
                "cells_json": None,
                "legacy_ref": None,
            }
        ],
    )
    (passage_id,) = [row["id"] for row in store.conn.execute("SELECT id FROM passages")]
    good = (
        "Revenue was $64.6 billion [f:1], and growth was 26.4% [f:2]. "
        f"Expenses rose 68% (CFO) [p:{passage_id}].\n- In 2026, two quarters matter."
    )
    result = artifacts.save(
        store,
        kind="readout",
        ticker="ACME",
        period_end="2026-09-30",
        body_md=good,
        input_sha256="abc",
    )
    assert (result.saved, result.reused, result.failures) == (True, False, [])
    assert [c["cite"] for c in result.citations] == ["[f:1]", "[f:2]", f"[p:{passage_id}]"]
    again = artifacts.save(
        store,
        kind="readout",
        ticker="ACME",
        period_end="2026-09-30",
        body_md=good,
        input_sha256="abc",
    )
    assert (again.saved, again.reused, again.artifact_id) == (True, True, result.artifact_id)
    bad = "Revenue was $65.1 billion [f:1]. Margin was 20%. Other [f:3] was 5. Ghost [f:99]."
    refused = artifacts.save(
        store,
        kind="readout",
        ticker="ACME",
        period_end="2026-09-30",
        body_md=bad,
        input_sha256="def",
    )
    assert not refused.saved
    assert sorted((f.figure, f.reason) for f in refused.failures) == [
        ("$65.1 billion", "figure_not_in_cited_source"),
        ("20%", "uncited_figure"),
        ("5", "figure_not_in_cited_source"),
        ("[f:3]", "citation_candidate"),
        ("[f:99]", "unknown_citation"),
    ]
    assert store.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 1


def test_gate_checks_thesis_thresholds(store: KernelStore, tmp_path: Path) -> None:
    (tmp_path / "ACME.json").write_text(
        json.dumps(
            {
                "break_rules": [
                    {
                        "rule_id": "margin_35",
                        "kpi_name": "Operating margin",
                        "comparator": "lt",
                        "threshold": 35,
                        "unit": "percent",
                        "consecutive_periods": 2,
                    },
                    {"rule_id": "npl_7", "kpi_name": "NPL 90d+", "threshold": 7},
                ]
            }
        )
    )
    owner = thesis.get("acme", tmp_path)
    assert owner is not None and owner.rules["margin_35"].threshold == 35.0
    failures, citations = artifacts.check(store, "The rule floor is 35% [t:margin_35].", owner)
    assert failures == []
    assert citations[0]["cite"] == "[t:margin_35]"
    failures, _ = artifacts.check(store, "The floor is 30% [t:margin_35]. Other [t:nope].", owner)
    assert sorted(f.reason for f in failures) == ["figure_not_in_cited_source", "unknown_citation"]
    # A number in the rule's KPI label is the metric's name, not a claim.
    assert artifacts.check(store, "NPL 90+ above 7.0% meets it [t:npl_7].", owner)[0] == []
    failures, _ = artifacts.check(store, "NPL 90+ was 8.2% [t:npl_7].", owner)
    assert [f.figure for f in failures] == ["8.2%"]
    assert thesis.get("missing", tmp_path) is None
    (tmp_path / "GOOG.json").write_text(json.dumps({"break_rules": []}))
    googl = thesis.get("GOOGL", tmp_path)
    assert googl is not None and googl.ticker == "GOOGL"


def test_cli_save_uses_the_thesis_and_reuses_unchanged_inputs(
    store: KernelStore, tmp_path: Path
) -> None:
    from kernel.__main__ import main

    store.insert_rows("facts", [_fact(1, value=20.1, metric_key="kpi:1", unit="percent")])
    store.commit()
    (tmp_path / "ACME.json").write_text(
        json.dumps({"break_rules": [{"rule_id": "m35", "threshold": 35, "unit": "percent"}]})
    )
    body = tmp_path / "body.md"
    body.write_text("Margin was 20.1% [f:1], below the 35% floor [t:m35].\n")
    args = [
        "save",
        "--db",
        str(tmp_path / "k.db"),
        "--kind",
        "readout",
        "--ticker",
        "ACME",
        "--period",
        "2026-09-30",
        "--body",
        str(body),
        "--thesis-root",
        str(tmp_path),
    ]
    assert main([*args, "--dry-run"]) == 0
    assert main(args) == 0
    assert main(args) == 0
    rows = store.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
    assert rows == 1
