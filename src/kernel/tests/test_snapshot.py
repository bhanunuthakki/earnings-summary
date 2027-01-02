"""Tests for ``kernel.snapshot`` — single deterministic ``IssuerSnapshot`` compiler."""

from __future__ import annotations

import json
from pathlib import Path

from kernel import commitments, journal, snapshot
from kernel.store import KernelStore


def _seed_issuer(store: KernelStore) -> int:
    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "Revenue"},
            {"key": "fin:cash_and_equivalents", "family": "financial", "label": "Cash"},
            {"key": "fin:short_term_investments", "family": "financial", "label": "STI"},
            {"key": "fin:long_term_debt", "family": "financial", "label": "Long-term debt"},
            {
                "key": "fin:weighted_avg_shares_diluted",
                "family": "financial",
                "label": "Diluted shares",
            },
        ]
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:revenue",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "dims_json": "{}",
                "value": 100e9,
                "unit": "USD",
                "currency": "USD",
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-02-01T00:00:00Z",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:revenue",
                "period_end": "2026-03-31",
                "period_type": "Q1",
                "dims_json": "{}",
                "value": 27e9,
                "unit": "USD",
                "currency": "USD",
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-05-01T00:00:00Z",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:revenue",
                "period_end": "2026-06-30",
                "period_type": "Q2",
                "dims_json": "{}",
                "value": 29e9,
                "unit": "USD",
                "currency": "USD",
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-08-01T00:00:00Z",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:cash_and_equivalents",
                "period_end": "2026-06-30",
                "period_type": "Q2",
                "dims_json": "{}",
                "value": 12e9,
                "unit": "USD",
                "currency": "USD",
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-08-01T00:00:00Z",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:short_term_investments",
                "period_end": "2026-06-30",
                "period_type": "Q2",
                "dims_json": "{}",
                "value": 3e9,
                "unit": "USD",
                "currency": "USD",
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-08-01T00:00:00Z",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:long_term_debt",
                "period_end": "2026-06-30",
                "period_type": "Q2",
                "dims_json": "{}",
                "value": 8e9,
                "unit": "USD",
                "currency": "USD",
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-08-01T00:00:00Z",
                "status": "admitted",
            },
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:weighted_avg_shares_diluted",
                "period_end": "2026-06-30",
                "period_type": "Q2",
                "dims_json": "{}",
                "value": 1_000e6,
                "unit": "shares",
                "currency": None,
                "basis": "gaap",
                "kind": "reported",
                "captured_at": "2026-08-01T00:00:00Z",
                "status": "admitted",
            },
        ],
    )
    store.insert_one(
        "guidance",
        {
            "issuer_id": issuer_id,
            "metric_key": "fin:revenue",
            "segment_dim": "",
            "made_period_end": "2026-06-30",
            "made_at": "2026-08-01T00:00:00Z",
            "target_period_end": "2026-12-31",
            "target_span": "year",
            "comparator": "range",
            "low": 115e9,
            "high": 118e9,
            "unit": "USD",
            "currency": "USD",
            "accounting_basis": "gaap",
            "fx_basis": "reported",
            "speaker": "CFO",
            "quote": "Full-year 2026 revenue of $115B to $118B",
            "status": "active",
            "created_at": "2026-08-01T00:00:00Z",
        },
    )
    store.commit()
    journal.add(
        store,
        ticker="ACME",
        kind="question",
        body="Can gross margin hold above 45% if memory costs rise?",
    )
    return issuer_id


def test_compile_snapshot_populates_calendar_balance_sheet_guidance_and_hash(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "snap.db")
    try:
        _seed_issuer(store)
        snap1 = snapshot.build(store, "ACME", as_of="2026-08-15", root=tmp_path)
        snap2 = snapshot.build(store, "ACME", as_of="2026-08-15", root=tmp_path)

        assert snap1.snapshot_sha256 == snap2.snapshot_sha256
        assert snap1.calendar.latest_fy_end == "2025-12-31"
        assert snap1.calendar.latest_quarter_end == "2026-06-30"
        assert snap1.calendar.current_fy_end == "2026-12-31"
        assert snap1.calendar.ytd_quarters == ("2026-03-31", "2026-06-30")
        assert snap1.calendar.stub_quarters == ("2026-09-30", "2026-12-31")

        assert snap1.balance_sheet.period_end == "2026-06-30"
        assert snap1.balance_sheet.cash_m == 15000.0
        assert snap1.balance_sheet.total_debt_m == 8000.0
        assert snap1.balance_sheet.net_debt_m == -7000.0
        assert snap1.balance_sheet.diluted_shares_m == 1000.0
        assert "cash_m" in snap1.balance_sheet.cites
        assert "total_debt_m" in snap1.balance_sheet.cites

        assert len(snap1.standing_guidance) == 1
        assert snap1.standing_guidance[0]["low"] == 115e9
        assert snap1.standing_guidance[0]["target_period_end"] == "2026-12-31"

        assert len(snap1.open_loops.red_team_questions) == 1
        assert "gross margin" in snap1.open_loops.red_team_questions[0]["body"]
        assert snap1.model.status == "none"
        assert snap1.model.fair_value is None

        # Serializes cleanly to JSON
        roundtrip = json.loads(json.dumps(snap1.to_dict()))
        assert roundtrip["ticker"] == "ACME"
        assert roundtrip["snapshot_sha256"] == snap1.snapshot_sha256
    finally:
        store.close()


def test_compile_snapshot_handles_unknown_issuer_cleanly(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "empty.db")
    try:
        snap = snapshot.build(store, "NOPE", as_of="2026-08-15", root=tmp_path)
        assert snap.ticker == "NOPE"
        assert snap.model.status == "none"
        assert snap.standing_guidance == ()
        assert snap.balance_sheet.cash_m is None
        assert len(snap.snapshot_sha256) == 64
    finally:
        store.close()


def test_standing_guidance_respects_as_of_cutoff(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "asof.db")
    try:
        _seed_issuer(store)
        before = commitments.standing_guidance(store, "ACME", as_of="2026-07-01")
        after = commitments.standing_guidance(store, "ACME", as_of="2026-08-15")
        assert before == []
        assert len(after) == 1
    finally:
        store.close()
