from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, ask, calc, facts, passages, thesis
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
        + _quarters("kpi:1", {"2024-09-30": 100.0, "2025-09-30": 120.0, "2026-09-30": 150.0}, 30),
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
    decel = calc.run("decel@1:kpi:1", [calc.series(store, "ACME", "kpi:1")], "2026-09-30", "Q3")
    assert isinstance(decel, calc.Derivation)
    assert decel.value == pytest.approx(-25.0)  # growth sped up from 20% to 25%
    assert [fact.fact_id for _, fact in decel.inputs] == [32, 31, 30]
    missing = calc.run("decel@1:kpi:1", [calc.series(store, "ACME", "kpi:1")], "2025-09-30", "Q3")
    assert missing == calc.Failure("decel@1:kpi:1", "2025-09-30", "no_two_years_ago_value")
    found = calc.formula("ratio@1:kpi:a/kpi:b")
    assert found is not None and found.inputs == ("kpi:a", "kpi:b")
    assert calc.metric_key("yoy@1:kpi:AMZN:aws") == "calc:yoy:kpi:AMZN:aws"
    assert calc.metric_key("revenue_yoy@1") == "calc:revenue_yoy"
    assert calc.formula("yoy@1") is None
    assert calc.run("nope@1", [], "2026-09-30", "Q3") == calc.Failure(
        "nope@1", "2026-09-30", "unknown_formula"
    )


def test_trailing_roe_averages_opening_and_closing_equity(store: KernelStore) -> None:
    store.insert_rows(
        "facts",
        _quarters(
            "fin:net_income",
            {"2025-12-31": 1, "2026-03-31": 2, "2026-06-30": 3, "2026-09-30": 4},
            10,
        )
        + _quarters("fin:total_stockholders_equity", {"2025-09-30": 30, "2026-09-30": 50}, 20),
    )
    inputs = [
        calc.series(store, "ACME", "fin:net_income"),
        calc.series(store, "ACME", "fin:total_stockholders_equity"),
    ]
    roe = calc.run("roe_ttm_avg@1", inputs, "2026-09-30", "Q3")
    assert isinstance(roe, calc.Derivation)
    assert roe.value == pytest.approx(25.0)  # 10 / ((50 + 30) / 2)
    assert [fact.fact_id for _, fact in roe.inputs] == [10, 11, 12, 13, 21, 20]
    assert not isinstance(calc.run("roe_ttm_avg@1", inputs, "2025-09-30", "Q3"), calc.Derivation)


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
    standards = "Reported under IAS 34, IFRS 15 and ASC 606, sales rose 4%."
    assert [f.text for f in artifacts.figures(standards)] == ["4%"]
    glued = "We generated about TWD920 billion and spent USD13.8 billion on TPU7 racks."
    assert [(f.text, f.value) for f in artifacts.figures(glued)] == [
        ("920 billion", 920e9),
        ("13.8 billion", 13.8e9),
    ]
    window = "Over 90 days that estimate rose 0.4% [s:1], and over the past 12 months it fell."
    assert [f.text for f in artifacts.figures(window)] == ["0.4%"]
    assert [f.text for f in artifacts.figures("DSO was 45 days [f:1].")] == ["45"]
    slides = (
        "The phase 3 trial read out; margin was 48% in Q3-26 against 52% in Q3'25 and Sep\u201124."
    )
    assert [f.text for f in artifacts.figures(slides)] == ["48%", "52%"]
    for kept in ("Q3\u201315 points", "Q3\u201350 million", "phase 40%", "phase 250 stores", "Q3-26%",
                 "phase 3%", "26 units", "Q3\u201350 Million", "Q3-50 BPS", "Q3\u201350 Percent"):  # fmt: skip
        assert len(list(artifacts.figures(f"It moved {kept} [f:1]."))) == 1
    for name in ("PP&E", "M&A", "B2B", "Xbox"):  # a capital after the period is not always a unit
        assert list(artifacts.figures(f"Q3-26 {name} spend rose.")) == []


def test_gate_reads_a_numeric_asian_ticker_as_a_name(store: KernelStore) -> None:
    for ticker in ("7974.T", "2330.TW", "2269.HK", "005930.KS", "600519.SS", "9999.HK"):
        peers = (
            f"Valuation: ACME at $38.20 trades on 23.8x [s:1]; peer {ticker} trades on 18.5x [s:2]."
        )
        assert [(f.text, f.value) for f in artifacts.figures(peers)] == [
            ("$38.20", 38.2),
            ("23.8x", 23.8),
            ("18.5x", 18.5),
        ]
        assert list(artifacts.figures(f"Peers: BRK.B, {ticker}, ({ticker}).")) == []
    kept = "The price was $1548.50 on sales of 2330.5 million and 4,269.5 thousand units."
    assert [f.text for f in artifacts.figures(kept)] == ["$1548.50", "2330.5 million", "4,269.5 thousand"]  # fmt: skip
    for number in ("$2330.T", "2330.t", "12.2330.TW", "1,2330.TW", "2330.TX", "123.T"):
        assert len(list(artifacts.figures(f"It was {number} [f:1]."))) >= 1  # not a ticker
    base = {"observed_on": "2026-12-01", "publisher": "test", "captured_at": "2026-12-01T00:00:00Z",
            "currency": "USD", "detail_json": None, "supersedes_id": None}  # fmt: skip
    own, peer = store.add_series(
        [
            base | {"series_key": "price:ACME", "ticker": "ACME", "kind": "price",
                    "value": 38.2, "unit": "per_share"},
            base | {"series_key": "multiples:9999.HK", "ticker": "9999.HK", "kind": "valuation",
                    "value": 18.5, "unit": "ratio"},
        ]
    )  # fmt: skip
    line = f"ACME closed at $38.20 [s:{own}]. Peer 9999.HK trades on 18.5x [s:{peer}]."
    assert artifacts.check(store, line)[0] == []
    failures, _ = artifacts.check(store, line.replace("18.5x", "19.5x"))
    assert [(f.figure, f.reason) for f in failures] == [("19.5x", "figure_not_in_cited_source")]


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
    store.ensure_metrics([{"key": "kpi:NU:npl_15_90", "family": "kpi", "label": "npl"}])
    store.insert_rows("facts", [_fact(4, value=4.9, metric_key="kpi:NU:npl_15_90", unit="percent")])
    named = "The 15-to-90-day NPL ratio was 4.9% [f:4]. The 30-day one was 4.9% [f:4]."
    assert [f.figure for f in artifacts.check(store, named)[0]] == ["30"]  # names, not figures

    # Range management_claim facts carry `low` in value and `low`/`high` in JSON text_value.
    store.ensure_metrics([{"key": "claim:fin:revenue", "family": "financial", "label": "guide"}])
    store.insert_rows(
        "facts",
        [
            _fact(
                5,
                value=61_000_000_000.0,
                metric_key="claim:fin:revenue",
                unit="USD",
                kind="management_claim",
                text_value=json.dumps(
                    {
                        "comparator": "range",
                        "low": 61_000_000_000.0,
                        "high": 64_000_000_000.0,
                        "span": "quarter",
                    }
                ),
            )
        ],
    )
    ok_range = "The Q2 guide for Q3 revenue was between $61 billion and $64 billion [f:5]."
    assert artifacts.check(store, ok_range)[0] == []
    bad_range = "The Q2 guide for Q3 revenue was between $61 billion and $65 billion [f:5]."
    assert [(f.figure, f.reason) for f in artifacts.check(store, bad_range)[0]] == [
        ("$65 billion", "figure_not_in_cited_source")
    ]


def test_gate_reads_the_scale_its_source_declares(store: KernelStore) -> None:
    """Each fault here kept a true readout from being shown; each false twin stays refused."""

    def passage(text: str, cells: list[dict[str, object]] | None = None) -> str:
        kind = "table" if cells else "document_text"
        row = {"document_id": 4, "kind": kind, "locator_json": "{}", "text": text}
        return f"[p:{store.insert_one('passages', row | {'cells_json': json.dumps(cells) if cells else None})}]"

    flows = passage("Cash Flows (in millions, except per share data) Debt 48,102 EPS $ 2.53")
    mixed = passage(
        "Amount ($ millions) Free cash flow $ 822 Amount ($ billions) cRPO $ 13.65 "
        "Amount ($ millions) Net income $ 277"
    )
    coded = passage("DAP was 3.64&#160;billion on average.")
    label = "Loans (less allowance of $61,114)"
    table = passage(
        "Loans",
        [
            {"label": label, "section": "", "value": 1208597.0, "scale": 1000.0},
            {"label": "Margin - Services(1)", "section": "", "value": 50.0, "scale": 1.0},
        ],
    )
    row = {"kind": "dcf", "ticker": "ACME", "observed_on": "2026-12-19", "publisher": "kernel.dcf"}
    part = {"series_key": "part", "value": -14310.7, "unit": "usd_m", "captured_at": "x"}
    dcf = f"[s:{store.insert_one('series', row | part)}]"

    def refused(body: str) -> list[str]:
        return [f.figure for f in artifacts.check(store, body, require_case=False)[0]]

    for true in (
        f"Debt raised was $48,102 million {flows}.",
        f"Debt raised was $48.1 billion {flows}.",
        f"Free cash flow was $822 million and cRPO $13.65 billion {mixed}.",
        f"Net income was $277 million {mixed}.",
        f"DAP was 3.64 billion {coded}.",
        f"The allowance was $61,114 thousand, or $61.1 million {table}.",
        f"In the row Margin - Services(1), the margin was 50 {table}.",
        f"The part is worth negative $14,311 million, or $14.3 billion {dcf}.",
    ):
        assert refused(true) == [], true
    for false, figure in (
        (f"Debt raised was $48,102 billion {flows}.", "$48,102 billion"),
        (f"Debt raised was $48,902 million {flows}.", "$48,902 million"),
        (f"EPS was $2.53 million {flows}.", "$2.53 million"),
        (f"Free cash flow was $822 billion {mixed}.", "$822 billion"),
        (f"cRPO was $13.65 million {mixed}.", "$13.65 million"),
        (f"DAP was 3.64 million {coded}.", "3.64 million"),
        (f"The allowance was $61,114 million {table}.", "$61,114 million"),
        (f"In the row Margin - Services(1), the margin rose 1 {table}.", "1"),
        (f"The part is worth $14,311 billion {dcf}.", "$14,311 billion"),
    ):
        assert refused(false) == [figure], false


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
    body.write_text("The margin of 20.1% [f:1] is below the 35% floor [t:m35].\n")
    assert main(args) == 0  # an edited text on the same cites is a new version
    assert store.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 2


def test_facts_are_append_only(store: KernelStore, tmp_path: Path) -> None:
    store.insert_rows("facts", [_fact(9)])
    store.commit()
    conn = sqlite3.connect(tmp_path / "k.db")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE facts SET value = 1 WHERE id = 9")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM facts WHERE id = 9")
    conn.execute("UPDATE facts SET status = 'rejected' WHERE id = 9")
    conn.close()


def test_store_refuses_existing_file_and_unknown_columns(tmp_path: Path) -> None:
    path = tmp_path / "other.db"
    kernel = KernelStore.create(path)
    with pytest.raises(KeyError, match="unknown columns"):
        kernel.insert_rows("issuers", [{"ticker": "X", "nope": 1}])
    kernel.close()
    with pytest.raises(FileExistsError):
        KernelStore.create(path)


def test_admitted_fact_reads_use_the_issuer_index(store: KernelStore) -> None:
    """Nearly every fact is admitted: the status index would read the whole table per call."""
    ran: list[str] = []
    store.conn.set_trace_callback(ran.append)
    store.admitted_facts(1, ["fin:revenue"])
    store.quarter_ends(1)
    store.issuer_metric_keys(1)
    store.conn.set_trace_callback(None)
    assert len(ran) == 3
    for sql in ran:
        plan = [str(row["detail"]) for row in store.conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
        assert any("facts_lookup (issuer_id=?" in step for step in plan), plan
        assert not any("facts_status" in step for step in plan), plan


def test_only_the_store_runs_sql() -> None:
    kernel_src = Path(artifacts.__file__).parent
    offenders = [
        path.name
        for path in kernel_src.glob("*.py")
        # host_remote.py and deploy_remote.py run read-only inspection SQL on the host itself.
        if path.name not in {"store.py", "host_remote.py", "deploy_remote.py"}
        and re.search(r"\.execute(many|script)?\(", path.read_text())
    ]
    assert offenders == [], (
        f"Add a KernelStore method in store.py and call it; no SQL in {offenders}"
    )


def test_cli_dry_run_refuses_another_issuers_fact_as_the_save_does(
    store: KernelStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from kernel.__main__ import main

    store.insert_rows("issuers", [{"id": 2, "ticker": "BETA"}])
    margin = _fact(1, value=20.1, metric_key="kpi:1", unit="percent")
    store.insert_rows("facts", [margin | {"issuer_id": 2}])
    store.commit()
    body = tmp_path / "body.md"
    body.write_text("Margin was 20.1% [f:1].\n")

    def saved(ticker: str, *more: str) -> tuple[int, list[str]]:
        args = ["save", "--db", str(tmp_path / "k.db"), "--kind", "readout", "--ticker", ticker]
        args += ["--period", "2026-09-30", "--body", str(body), "--thesis-root", str(tmp_path)]
        code = main([*args, *more])
        failures = json.loads(capsys.readouterr().out)["failures"]
        return code, [f["reason"].partition(":")[0] for f in failures]

    refused = (1, [artifacts.ISSUER_MISMATCH])
    assert saved("ACME", "--dry-run") == saved("ACME") == refused
    assert saved("BETA", "--dry-run") == (0, [])


def test_a_refused_answer_keeps_its_draft_under_the_flagged_figures(store: KernelStore) -> None:
    store.insert_rows("facts", [_fact(1, value=20.1, metric_key="kpi:3", unit="percent")])
    store.commit()
    draft = "ROE was {f:1}. It should reach 35% next year."
    got = ask.ask(store, "ACME", "How is ROE?", lambda _: draft, period_end="2026-09-30")
    assert (got.status, got.revisions) == ("refused", 1)
    reply = store.messages(got.conversation_id or 0)[-1]
    shown = "ROE was 20.1% [f:1]. It should reach 35% next year."
    assert reply["role"] == "gate" and reply["body"] == (
        "The gate refused the answer:\n- uncited_figure: 35%\n\n---\n"
        f"Unverified draft (gate refused the figures above):\n\n{shown}"
    )
    assert json.loads(reply["citations_json"])["refused_body"] == got.body == shown
    # A follow-up never shows the writer a refused draft.
    assert [turn["role"] for turn in ask.history(store, got.conversation_id)[1]] == ["user"]


def _searchable(store: KernelStore) -> None:
    """Twelve ACME passages on tariffs and one of BETA on pricing; none matches "ROE"."""
    store.insert_rows("issuers", [{"id": 2, "ticker": "BETA"}])
    store.insert_rows("documents", [{"id": 9, "issuer_id": 2, "kind": "ir_transcript"}])
    said = [(4, f"Tariff cost item {n}.") for n in range(12)] + [(9, "Beta raised its pricing.")]
    rows: list[dict[str, Any]] = [
        {"id": 100 + n, "document_id": doc, "kind": "transcript_turn", "locator_json": "{}",
         "text": text}
        for n, (doc, text) in enumerate(said)
    ]  # fmt: skip
    store.insert_rows("passages", rows)
    store.index_passages()
    store.insert_rows("facts", [_fact(1, value=20.1, metric_key="kpi:3", unit="percent")])
    store.commit()


def _asked(store: KernelStore, *replies: str, scope: str = "ACME") -> tuple[ask.Answer, list[Any]]:
    """The answer to scripted replies, and the searches each prompt carried."""
    said, seen = iter(replies), list[Any]()

    def writer(prompt: str) -> str:
        shown = json.loads(prompt.split("<evidence>\n")[1].split("\n</evidence>")[0])
        seen.append(shown.get("follow_up_searches", []))
        return artifacts.Written(next(said), f"model {len(seen)}")

    got = ask.ask(store, scope, "How is ROE?", writer, period_end="2026-09-30", model="asked")
    assert next(said, None) is None  # every scripted reply was used
    return got, seen


def test_a_follow_up_search_adds_new_passages_and_the_answer_cites_one(store: KernelStore) -> None:
    _searchable(store)
    got, seen = _asked(store, "SEARCH: tariff cost", "Management named a tariff cost [p:100].")
    assert (got.status, len(seen)) == ("answered", 2) and seen[0] == []
    (search,) = seen[1]
    assert (search["search"], search["ticker"]) == ("tariff cost", "ACME")
    assert len(search["passages"]) == ask.FOLLOW_UP_PASSAGES
    question = store.messages(got.conversation_id or 0)[0]
    assert json.loads(question["citations_json"])["model"] == "model 2"  # the one that answered


def test_follow_up_searches_stop_after_two_and_repeat_no_passage(store: KernelStore) -> None:
    _searchable(store)
    got, seen = _asked(store, "SEARCH: tariff", "SEARCH ACME: tariff", "SEARCH: tariff again")
    assert (got.status, len(seen)) == ("no_evidence", 3) and "SEARCH" not in got.body
    first, second = ({p["cite"] for p in search["passages"]} for search in seen[2])
    assert (len(first), len(second), first & second) == (8, 4, set())


@pytest.mark.parametrize(
    ("line", "cites"),
    [
        ("SEARCH BETA: pricing", ["[p:112]"]),
        ("SEARCH beta: pricing", ["[p:112]"]),
        ("SEARCH: pricing", []),  # the question's own issuer
        ("SEARCH ZZZ: pricing", []),  # not on file
        ("SEARCH: ", []),
    ],
)
def test_a_follow_up_search_reads_the_issuer_it_names(
    store: KernelStore, line: str, cites: list[str]
) -> None:
    _searchable(store)
    _, seen = _asked(store, line, "Not in the evidence: pricing.")
    assert [p["cite"] for p in seen[1][0]["passages"]] == cites


def test_a_question_about_the_book_searches_every_issuer(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def book(*_: object, **__: object) -> tuple[dict[str, Any], dict[str, str], set[str]]:
        return {"as_of": "2026-09-30"}, {}, set()

    monkeypatch.setattr(ask.portfolio, "evidence", book)
    _searchable(store)
    _, seen = _asked(store, "SEARCH: pricing", "Not in the evidence: pricing.", scope=ask.PORTFOLIO)
    assert [(p["cite"], p["ticker"]) for p in seen[1][0]["passages"]] == [("[p:112]", "BETA")]
