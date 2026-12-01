"""Management commitments: admitted only when the source supports them; judged in code."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import commitments, loop, prebrief
from kernel.store import KernelStore

GUIDE = "For the fourth quarter we expect revenue between $1.3 billion and $1.4 billion."


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.insert_rows(
        "documents",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "sec_earnings_filing",
                "sha256": "a" * 64,
                "period_end": "2026-09-30",
            }
        ],
    )
    kernel.insert_rows(
        "passages",
        [
            {
                "id": 1,
                "document_id": 1,
                "kind": "transcript_turn",
                "speaker": "CFO",
                "locator_json": "{}",
                "text": GUIDE,
            }
        ],
    )
    kernel.insert_rows(
        "metrics", [{"key": "fin:revenue", "family": "financial", "label": "revenue"}]
    )
    kernel.insert_rows(
        "facts",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "metric_key": "fin:revenue",
                "period_end": "2026-09-30",
                "period_type": "Q3",
                "value": 1.2e9,
                "unit": "USD",
                "kind": "reported",
                "status": "admitted",
                "document_id": 1,
            }
        ],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _claim(**overrides: object) -> dict[str, object]:
    return {
        "passage_id": 1,
        "quote": "we expect revenue between $1.3 billion and $1.4 billion",
        "metric": "fin:revenue",
        "comparator": "range",
        "low": 1.3e9,
        "high": 1.4e9,
        "unit": "USD",
        "target_period_end": "2026-12-31",
    } | overrides


def test_extract_admits_only_supported_claims_once(store: KernelStore) -> None:
    raw = [
        _claim(),
        _claim(quote="we expect revenue of $2 billion"),  # not the passage's words
        _claim(low=1.5e9),  # a number the quote does not hold
        _claim(metric="fin:made_up"),
        _claim(target_period_end="2026-09-30"),  # not forward-looking
        _claim(comparator="range", high=None),
    ]
    calls: list[str] = []

    def writer(prompt: str) -> str:
        calls.append(prompt)
        return "```json\n" + json.dumps(raw) + "\n```"

    done = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert done["status"] == "extracted" and done["admitted"] == 1
    assert done["rejected"] == {
        "quote_not_in_passage": 1,
        "number_not_in_quote": 1,
        "unknown_metric": 1,
        "not_forward_looking": 1,
        "bad_comparator": 1,
    }
    again = commitments.extract(store, "ACME", "2026-09-30", writer, model="fake")
    assert again["status"] == "reused" and len(calls) == 1
    (claim,) = commitments.claims(store, "ACME")
    assert (claim.metric_key, claim.made, claim.target) == (
        "fin:revenue",
        "2026-09-30",
        "2026-12-31",
    )
    assert (claim.low, claim.high, claim.speaker) == (1.3e9, 1.4e9, "CFO")
    assert commitments.judge(store, "ACME", "2026-12-31")[0].status == "cannot_judge"
    assert [c["cite"] for c in commitments.open_claims(store, "ACME", "2026-12-31")] == [
        f"[f:{claim.fact_id}]"
    ]

    store.begin()
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": "fin:revenue",
                "period_end": "2026-12-31",
                "period_type": "Q4",
                "value": 1.35e9,
                "unit": "USD",
                "kind": "reported",
                "status": "admitted",
            }
        ],
    )
    store.commit()
    (outcome,) = commitments.judge(store, "ACME", "2026-12-31")
    assert (outcome.status, outcome.reported) == ("met", 1.35e9)
    bundle = loop.evidence(store, "ACME", "2026-12-31")
    assert bundle["claims_due"][0]["outcome"] == "met"
    assert "claims_due" not in loop.evidence(store, "ACME", "2026-09-30")  # hash unchanged
    plan = prebrief.Schedule("ACME", "2026-12-31", "2026-09-30", "x", "2027-01-28", "2027-01-25")
    day = dt.date(2027, 1, 25)
    assert prebrief.bundle(store, plan, day)["open_claims"][0]["quote"].startswith("we")


@pytest.mark.parametrize(
    ("comparator", "low", "high", "reported", "status"),
    [
        ("ge", 10.0, None, 10.0, "met"),
        ("ge", 10.0, None, 11.0, "beat"),
        ("ge", 10.0, None, 9.9, "missed"),
        ("gt", 10.0, None, 10.0, "missed"),
        ("le", 10.0, None, 9.5, "met"),
        ("le", 10.0, None, 8.9, "beat"),
        ("lt", 10.0, None, 10.0, "missed"),
        ("eq", 100.0, None, 104.0, "met"),
        ("eq", 100.0, None, 106.0, "missed"),
        ("range", 1.3, 1.4, 1.35, "met"),
        ("range", 1.3, 1.4, 1.2, "below_range"),
        ("range", 1.3, 1.4, 1.6, "above_range"),
    ],
)
def test_judging_keeps_legacy_say_do_semantics(
    comparator: str, low: float, high: float | None, reported: float, status: str
) -> None:
    claim = commitments.Claim(1, "m", "q", "t", comparator, low, high, None, "", None)
    assert commitments.judge_value(claim, reported) == status


def test_import_legacy_keeps_every_row_once(store: KernelStore, tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.executescript(
        "CREATE TABLE transcript_segments (id INTEGER PRIMARY KEY, speaker TEXT, "
        "speaker_role TEXT, text TEXT);"
        "INSERT INTO transcript_segments VALUES (7, 'CEO', 'executive', 'Growth of 20% or more.');"
        "CREATE TABLE management_commitments (id INTEGER PRIMARY KEY, ticker TEXT, period_made TEXT,"
        " transcript_segment_id INTEGER, period_target TEXT, kpi_name TEXT, comparator TEXT,"
        " target_value NUMERIC, unit TEXT, narrative TEXT, realized_value NUMERIC, outcome TEXT,"
        " created_at TEXT);"
        "INSERT INTO management_commitments VALUES"
        " (1, 'ACME', '2026-06-30 00:00:00', 7, '2026-12-31 00:00:00', 'Revenue YoY Growth (USD)',"
        "  'ge', 20, 'percent', 'Growth of at least 20%', NULL, NULL, '2026-07-01'),"
        " (2, 'ACME', '2025-06-30', 7, '2025-12-31', 'Widgets shipped', 'ge', 5, 'millions',"
        "  'Ship 5 million widgets', 6, 'beat', '2025-07-01');"
    )
    conn.close()
    before = legacy.read_bytes()
    assert commitments.import_legacy(store, legacy) == {"copied": 2, "kept_legacy_metric": 1}
    assert commitments.import_legacy(store, legacy)["copied"] == 0
    assert legacy.read_bytes() == before
    growth, widgets = sorted(commitments.claims(store, "ACME"), key=lambda c: c.made, reverse=True)
    assert (growth.metric_key, growth.formula, growth.speaker) == (
        "calc:revenue_yoy",
        "revenue_yoy@1",
        "CEO",
    )
    assert growth.quote == "Growth of 20% or more."
    assert (widgets.metric_key, widgets.low) == ("legacy:ACME:widgets_shipped", 5e6)
    (old,) = commitments.judge(store, "ACME", "2025-12-31")
    assert (old.status, old.reported, old.reason) == (
        "beat",
        6e6,
        "legacy outcome (say-do matcher)",
    )


def test_a_claim_is_judged_only_on_its_span_and_unit(store: KernelStore) -> None:
    def claim(fact_id: int, unit: str, span: str) -> dict[str, object]:
        bounds = {"comparator": "ge", "low": 1.0e9, "high": None, "span": span}
        return {
            "id": fact_id,
            "issuer_id": 1,
            "metric_key": "claim:fin:revenue",
            "period_end": "2026-09-30",
            "dims_json": json.dumps({"made": f"2026-0{fact_id}-30", "span": span}),
            "value": 1.0e9,
            "text_value": json.dumps(bounds),
            "unit": unit,
            "kind": "management_claim",
            "status": "admitted",
        }

    store.begin()
    store.ensure_metrics([{"key": "claim:fin:revenue", "family": "kpi", "label": "guidance"}])
    store.insert_rows(
        "facts", [claim(4, "USD", "quarter"), claim(5, "TWD", "quarter"), claim(6, "USD", "year")]
    )
    store.commit()
    outcomes = {o.claim.fact_id: o for o in commitments.judge(store, "ACME", "2026-09-30")}
    assert (outcomes[4].status, outcomes[4].reported) == ("beat", 1.2e9)  # 20% over
    assert (outcomes[5].status, outcomes[5].reason) == (
        "cannot_judge",
        "guided in TWD, reported in USD",
    )
    assert outcomes[6].reason == "no reported year figure for the period"


def _legacy_commitments_db(path: Path, rows: list[tuple[object, ...]]) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE transcript_segments (id INTEGER PRIMARY KEY, speaker TEXT, "
        "speaker_role TEXT, text TEXT);"
        "INSERT INTO transcript_segments VALUES (1, 'CFO', 'executive', 'Guidance quote.');"
        "CREATE TABLE management_commitments (id INTEGER PRIMARY KEY, ticker TEXT, period_made TEXT,"
        " transcript_segment_id INTEGER, period_target TEXT, kpi_name TEXT, comparator TEXT,"
        " target_value NUMERIC, unit TEXT, narrative TEXT, realized_value NUMERIC, outcome TEXT,"
        " created_at TEXT);"
    )
    conn.executemany(
        "INSERT INTO management_commitments VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, NULL, NULL, "
        "'2026-07-01')",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def test_import_legacy_normalizes_portfolio_metrics_aliases_spans_and_scale(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        legacy = _legacy_commitments_db(
            tmp_path / "legacy.db",
            [
                (
                    1,
                    "GOOG",
                    "2025-12-31",
                    "2026-12-31",
                    "Capital Expenditures",
                    "ge",
                    195,
                    "actual",
                    "Our full year 2026 CapEx guidance is $195 billion to $205 billion.",
                ),
                (
                    2,
                    "BKNG",
                    "2025-09-30",
                    "2025-12-31",
                    "Room nights growth (Q4)",
                    "ge",
                    4,
                    "percent",
                    "Fourth quarter room night growth between 4% and 6%.",
                ),
                (
                    3,
                    "BKNG",
                    "2025-03-31",
                    "2025-12-31",
                    "Gross bookings growth (constant currency, FY)",
                    "ge",
                    8,
                    "percent",
                    "Full year constant currency growth of at least 8%.",
                ),
                (
                    4,
                    "BKNG",
                    "2025-09-30",
                    "2025-12-31",
                    "Adjusted EBITDA (Q4)",
                    "ge",
                    2,
                    "actual",
                    "Fourth quarter adjusted EBITDA between $2 billion and $2.1 billion.",
                ),
                (
                    5,
                    "VEEV",
                    "2025-04-30",
                    "2025-07-31",
                    "Total Revenue",
                    "ge",
                    902,
                    "actual",
                    "For Q2, we expect total revenue between $902 and $905 million.",
                ),
                (
                    6,
                    "VEEV",
                    "2025-04-30",
                    "2026-01-31",
                    "Total Revenue",
                    "ge",
                    3635,
                    "actual",
                    "For fiscal year 2026, we now expect total revenue of $3.635 to $3.645 billion.",
                ),
                (
                    7,
                    "VEEV",
                    "2025-04-30",
                    "2025-07-31",
                    "Subscription Services Revenue",
                    "eq",
                    571,
                    "millions",
                    "We anticipate subscription revenue of about $571 million in Q2.",
                ),
                (
                    8,
                    "TSM",
                    "2025-09-30",
                    "2025-12-31",
                    "Gross margin, Q4 2025",
                    "ge",
                    59,
                    "percent",
                    "Gross margin is expected to be between 59% and 61%.",
                ),
                (
                    9,
                    "TSM",
                    "2025-09-30",
                    "2025-12-31",
                    "Revenue, Q4 2025",
                    "ge",
                    32.2,
                    "actual",
                    "Fourth quarter revenue between USD32.2 billion and USD33.4 billion.",
                ),
                (
                    10,
                    "AMZN",
                    "2025-09-30",
                    "2025-12-31",
                    "AWS revenue growth (YoY)",
                    "ge",
                    20,
                    "percent",
                    "AWS growing at least 20% year over year.",
                ),
                (
                    11,
                    "NU",
                    "2025-09-30",
                    "2025-12-31",
                    "Risk-adjusted Net Interest Margin",
                    "ge",
                    10.5,
                    "percent",
                    "Risk-adjusted NIM at least 10.5%.",
                ),
                (
                    12,
                    "UBER",
                    "2025-09-30",
                    "2025-12-31",
                    "Constant currency gross bookings growth",
                    "ge",
                    17,
                    "percent",
                    "17% to 21% constant currency gross bookings growth.",
                ),
                (
                    13,
                    "AMZN",
                    "2025-09-30",
                    "2025-12-31",
                    "Total Net Sales",
                    "ge",
                    240,
                    "actual",
                    "Net sales without a unit mention.",
                ),
                (
                    14,
                    "AMZN",
                    "2025-09-30",
                    "2025-12-31",
                    "Project Kuiper deployment cadence",
                    "ge",
                    20,
                    "count",
                    "Over 20 launches planned.",
                ),
            ],
        )
        before = legacy.read_bytes()
        done = commitments.import_legacy(store, legacy)
        assert done == {"copied": 14, "kept_legacy_metric": 1}
        assert commitments.import_legacy(store, legacy) == {"copied": 0, "kept_legacy_metric": 0}
        assert legacy.read_bytes() == before

        assert store.issuer_id("GOOG") == store.issuer_id("GOOGL")  # one issuer, no GOOG row
        (goog_capex,) = commitments.claims(store, "GOOGL")
        assert (goog_capex.metric_key, goog_capex.low, goog_capex.unit, goog_capex.span) == (
            "fin:capital_expenditure",
            195e9,
            "USD",
            "year",
        )

        bkng = {c.metric_key: c for c in commitments.claims(store, "BKNG")}
        assert (
            bkng["kpi:BKNG:room_nights_growth"].span,
            bkng["kpi:BKNG:room_nights_growth"].low,
        ) == (
            "quarter",
            4.0,
        )
        assert bkng["kpi:BKNG:gross_bookings_growth_cc"].span == "year"
        assert (bkng["kpi:BKNG:adjusted_ebitda"].low, bkng["kpi:BKNG:adjusted_ebitda"].unit) == (
            2e9,
            "USD",
        )

        veev = {(c.metric_key, c.span): c for c in commitments.claims(store, "VEEV")}
        assert (veev[("fin:revenue", "quarter")].low, veev[("fin:revenue", "quarter")].unit) == (
            902e6,
            "USD",
        )
        assert (veev[("fin:revenue", "year")].low, veev[("fin:revenue", "year")].unit) == (
            3.635e9,
            "USD",
        )
        sub = veev[("segment:revenue[product=Subscription And Circulation]", "quarter")]
        assert (sub.low, sub.unit) == (571e6, "USD")

        tsm = {c.metric_key: c for c in commitments.claims(store, "TSM")}
        assert (tsm["calc:gross_margin"].formula, tsm["calc:gross_margin"].span) == (
            "gross_margin@1",
            "quarter",
        )
        assert (tsm["fin:revenue"].low, tsm["fin:revenue"].unit) == (pytest.approx(32.2e9), "USD")

        amzn = {c.metric_key: c for c in commitments.claims(store, "AMZN")}
        assert amzn["calc:yoy:kpi:AMZN:aws_net_sales"].formula == "yoy@1:kpi:AMZN:aws_net_sales"
        # Unproven scale on monetary `actual` fails closed with unit "actual".
        assert (amzn["fin:revenue"].low, amzn["fin:revenue"].unit) == (240.0, "actual")
        assert "legacy:AMZN:project_kuiper_deployment_cadence" in amzn

        assert commitments.claims(store, "NU")[0].metric_key == "kpi:NU:risk_adjusted_nim"
        assert (
            commitments.claims(store, "UBER")[0].metric_key == "kpi:UBER:gross_bookings_growth_cc"
        )
    finally:
        store.close()


def test_judge_handles_outflows_dimensioned_metrics_calc_inputs_and_unscaled_guard(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        legacy = _legacy_commitments_db(
            tmp_path / "legacy.db",
            [
                (
                    1,
                    "GOOG",
                    "2025-12-31",
                    "2026-12-31",
                    "Capital Expenditures",
                    "ge",
                    195,
                    "actual",
                    "Full year 2026 CapEx of at least $195 billion.",
                ),
                (
                    2,
                    "VEEV",
                    "2025-04-30",
                    "2025-07-31",
                    "Subscription Services Revenue",
                    "eq",
                    571,
                    "millions",
                    "Subscription revenue of about $571 million in Q2.",
                ),
                (
                    3,
                    "AMZN",
                    "2025-09-30",
                    "2025-12-31",
                    "AWS revenue growth (YoY)",
                    "ge",
                    20,
                    "percent",
                    "AWS growing at least 20% year over year.",
                ),
                (
                    4,
                    "AMZN",
                    "2025-09-30",
                    "2025-12-31",
                    "Total Net Sales",
                    "ge",
                    240,
                    "actual",
                    "Unscaled net sales without currency mention.",
                ),
                (
                    5,
                    "TSM",
                    "2025-09-30",
                    "2025-12-31",
                    "Revenue, Q4 2025",
                    "ge",
                    32.2,
                    "actual",
                    "Fourth quarter revenue between USD32.2 billion and USD33.4 billion.",
                ),
            ],
        )
        commitments.import_legacy(store, legacy)

        store.begin()
        goog_id = store.ensure_issuer("GOOGL")
        veev_id = store.ensure_issuer("VEEV")
        amzn_id = store.ensure_issuer("AMZN")
        tsm_id = store.ensure_issuer("TSM")
        store.ensure_metrics(
            [
                {"key": "fin:capital_expenditure", "family": "financial", "label": "capex"},
                {"key": "fin:revenue", "family": "financial", "label": "revenue"},
                {"key": "segment:revenue", "family": "financial", "label": "segment revenue"},
                {
                    "key": "kpi:AMZN:aws_net_sales",
                    "issuer_id": amzn_id,
                    "family": "kpi",
                    "label": "AWS net sales",
                },
            ]
        )
        store.insert_rows(
            "facts",
            [
                {
                    "issuer_id": goog_id,
                    "metric_key": "fin:capital_expenditure",
                    "period_end": "2026-12-31",
                    "period_type": "FY",
                    "dims_json": "{}",
                    "value": -200e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": veev_id,
                    "metric_key": "segment:revenue",
                    "period_end": "2025-07-31",
                    "period_type": "Q2",
                    "dims_json": json.dumps({"product": "Subscription And Circulation"}),
                    "value": 575e6,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": amzn_id,
                    "metric_key": "kpi:AMZN:aws_net_sales",
                    "period_end": "2024-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 25e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": amzn_id,
                    "metric_key": "kpi:AMZN:aws_net_sales",
                    "period_end": "2025-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 31e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": amzn_id,
                    "metric_key": "fin:revenue",
                    "period_end": "2025-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 245e9,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "status": "admitted",
                },
                {
                    "issuer_id": tsm_id,
                    "metric_key": "fin:revenue",
                    "period_end": "2025-12-31",
                    "period_type": "Q4",
                    "dims_json": "{}",
                    "value": 1000e9,
                    "unit": "TWD",
                    "currency": "TWD",
                    "kind": "reported",
                    "status": "admitted",
                },
            ],
        )
        store.commit()

        (goog_out,) = commitments.judge(store, "GOOGL", "2026-12-31")
        assert (goog_out.status, goog_out.reported) == ("met", 200e9)

        (veev_out,) = commitments.judge(store, "VEEV", "2025-07-31")
        assert (veev_out.status, veev_out.reported) == ("met", 575e6)

        amzn_out = {o.claim.metric_key: o for o in commitments.judge(store, "AMZN", "2025-12-31")}
        assert amzn_out["calc:yoy:kpi:AMZN:aws_net_sales"].status == "beat"
        assert amzn_out["calc:yoy:kpi:AMZN:aws_net_sales"].reported == pytest.approx(24.0)
        assert amzn_out["fin:revenue"].status == "cannot_judge"
        assert amzn_out["fin:revenue"].reason == "guided in actual, reported in USD"

        (tsm_out,) = commitments.judge(store, "TSM", "2025-12-31")
        assert (tsm_out.status, tsm_out.reason) == (
            "cannot_judge",
            "guided in USD, reported in TWD",
        )
    finally:
        store.close()


def test_import_legacy_guards_foreign_currencies_bare_numbers_and_spans(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        legacy = _legacy_commitments_db(
            tmp_path / "legacy.db",
            [
                (
                    1,
                    "TSM",
                    "2025-09-30",
                    "2025-12-31",
                    "Revenue",
                    "ge",
                    900,
                    "actual",
                    "Fourth quarter revenue of NT$900 billion.",
                ),
                (
                    2,
                    "NU",
                    "2025-09-30",
                    "2025-12-31",
                    "Revenue",
                    "ge",
                    5,
                    "actual",
                    "Local revenue of R$5 billion.",
                ),
                (
                    3,
                    "TSM",
                    "2025-09-30",
                    "2025-12-31",
                    "Revenue",
                    "ge",
                    32.2,
                    "actual",
                    "TWD 1,030 billion ($32.2 billion) in revenue.",
                ),
                (
                    4,
                    "GOOG",
                    "2025-12-31",
                    "2026-12-31",
                    "Capital Expenditures",
                    "ge",
                    195,
                    "actual",
                    "CapEx between $195 and roughly $205 billion.",
                ),
                (
                    5,
                    "AMZN",
                    "2025-09-30",
                    "2025-12-31",
                    "Operating Income",
                    "ge",
                    20,
                    "actual",
                    "20% margin and $20.5 billion operating income.",
                ),
                (
                    6,
                    "TSM",
                    "2025-09-30",
                    "2025-12-31",
                    "Capex (USD bn annualized)",
                    "ge",
                    38,
                    "actual",
                    "Capital budget between USD38 billion and USD42 billion.",
                ),
                (
                    7,
                    "AMZN",
                    "2025-09-30",
                    "2026-12-31",
                    "Revenue (FY2026)",
                    "ge",
                    700,
                    "actual",
                    "Expected revenue of $700 billion.",
                ),
                (
                    8,
                    "AMZN",
                    "2024-12-31",
                    "2025-03-31",
                    "Quarterly capex",
                    "eq",
                    26.3,
                    "actual",
                    "We spent $26.3 billion, representative for full-year 2025.",
                ),
            ],
        )
        done = commitments.import_legacy(store, legacy)
        assert done == {"copied": 8, "kept_legacy_metric": 1}

        tsm = {(c.metric_key, c.unit): c for c in commitments.claims(store, "TSM")}
        assert tsm[("fin:revenue", "TWD")].low == 900e9
        assert tsm[("fin:revenue", "actual")].low == 32.2  # multi-currency fails closed
        assert ("legacy:TSM:capex_usd_bn_annualized", "USD") in tsm

        (nu_rev,) = commitments.claims(store, "NU")
        assert (nu_rev.unit, nu_rev.low) == ("BRL", 5e9)

        (goog_capex,) = commitments.claims(store, "GOOGL")
        assert (goog_capex.unit, goog_capex.low) == ("actual", 195.0)  # bare 195 fails closed

        amzn = {c.metric_key: c for c in commitments.claims(store, "AMZN")}
        assert (amzn["fin:operating_income"].unit, amzn["fin:operating_income"].low) == (
            "actual",
            20.0,
        )
        assert (amzn["fin:revenue"].span, amzn["fin:revenue"].low) == ("year", 700e9)
        assert (
            amzn["fin:capital_expenditure"].span,
            amzn["fin:capital_expenditure"].low,
            amzn["fin:capital_expenditure"].unit,
        ) == ("quarter", 26.3e9, "USD")
    finally:
        store.close()
