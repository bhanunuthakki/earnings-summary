"""Tests for headless ex-post positioning accountability (``kernel.audit``)."""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import audit, journal, predictions
from kernel.__main__ import main as cli_main
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "audit.db")
    yield kernel
    kernel.close()


def _row(key: str, ticker: str, day: str, value: float, kind: str = "price") -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "period_end": None,
        "value": value,
        "unit": "ratio",
        "currency": None,
        "publisher": "test",
        "detail_json": None,
        "captured_at": f"{day}T00:00:00+00:00",
        "supersedes_id": None,
    }


def _days(start: str, n: int) -> list[str]:
    d0 = dt.date.fromisoformat(start)
    return [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)]


def test_audit_realized_drawdown_sizing_calls_and_predictions(
    store: KernelStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store.ensure_issuer("AAA", list_type="portfolio")
    store.ensure_issuer("BBB", list_type="portfolio")
    store.ensure_issuer("CCC", list_type="portfolio")

    days = _days("2026-01-01", 120)
    rows: list[dict[str, Any]] = []
    # AAA drops hard in Feb then recovers strongly (great add call); BBB lags SPY (great trim call);
    # SPY drifts gently up.
    p_aaa, p_bbb, p_ccc, p_spy = 100.0, 100.0, 100.0, 100.0
    for idx, day in enumerate(days):
        if 20 <= idx < 40:
            p_aaa *= 0.985  # sharp drawdown in window
            p_bbb *= 0.992
            p_ccc *= 0.998
            p_spy *= 0.996
        else:
            p_aaa *= 1.008
            p_bbb *= 0.998
            p_ccc *= 1.002
            p_spy *= 1.001
        rows += [
            _row("price:AAA", "AAA", day, round(p_aaa, 4)),
            _row("price:BBB", "BBB", day, round(p_bbb, 4)),
            _row("price:CCC", "CCC", day, round(p_ccc, 4)),
            _row("price:SPY", "SPY", day, round(p_spy, 4)),
        ]

    # Dated BOOK weight snapshots: Jan 1 initial book, Mar 1 after adding AAA, trimming BBB, and unlogged CCC shift
    snap1, snap2 = days[0], days[60]
    for t, w in (("AAA", 0.30), ("BBB", 0.40), ("CCC", 0.20), ("SGOV", 0.10)):
        rows.append(_row(f"weight:{t}", "BOOK", snap1, w, "weight"))
    for t, w in (("AAA", 0.40), ("BBB", 0.25), ("CCC", 0.25), ("SGOV", 0.10)):
        rows.append(_row(f"weight:{t}", "BOOK", snap2, w, "weight"))
    store.add_series(rows)

    # Sizing intent: raise AAA from 30% to 40% on day 45 (followed through on day 60, beats SPY)
    call_day = days[45]
    ids = journal.intent(
        store, ticker="AAA", values={"target_weight_pct": 40.0}, body="add on drawdown"
    )
    store.update_journal(ids[0], {"status": "open"})
    # Backdate created_at via clean test helper? Use journal.add for decision with explicit dates instead,
    # and check intent date falls inside window by running audit as_of = days[-1] + moving created_at.
    # Remember: only store.py runs SQL; set created_at by passing on >= today OR inserting via store.insert_one.
    id_add = store.insert_one(
        "journal",
        {
            "issuer_id": store.issuer_id("AAA"),
            "kind": "intent",
            "body": "target 40%",
            "created_at": f"{call_day}T12:00:00+00:00",
            "status": "open",
            "author": "owner",
            "detail_json": json.dumps({"intent_kind": "target_weight_pct", "intent_value": 40.0}),
        },
    )
    id_trim = store.insert_one(
        "journal",
        {
            "issuer_id": store.issuer_id("BBB"),
            "kind": "decision",
            "body": "Trim BBB on margin pressure",
            "created_at": f"{call_day}T12:00:00+00:00",
            "status": "open",
            "author": "owner",
            "detail_json": json.dumps({"action": "trim"}),
        },
    )
    # Predictions: 1 confirmed, 1 refuted, 1 open overdue
    p1 = predictions.add(store, "AAA", "AAA rebounds", due=days[80], author="owner")
    store.update_journal(
        p1,
        {
            "status": "resolved",
            "detail_json": json.dumps(
                {"due": days[80], "outcome": "confirmed", "source": {"kind": "owner"}}
            ),
        },
    )
    p2 = predictions.add(store, "BBB", "BBB expands margin", due=days[80], author="owner")
    store.update_journal(
        p2,
        {
            "status": "resolved",
            "detail_json": json.dumps(
                {"due": days[80], "outcome": "refuted", "source": {"kind": "bear_case"}}
            ),
        },
    )
    predictions.add(store, "CCC", "CCC steady", due=days[90], author="owner")
    store.commit()

    as_of = days[-1]
    res = audit.audit(store, as_of, root=tmp_path, lookback_days=365)

    # 1) Realized vs modeled
    rvm = res["realized_vs_modeled"]
    assert rvm["available"] is True
    assert rvm["realized"]["max_drawdown_pct"] < -10.0
    assert rvm["realized"]["trough_attribution"][0]["ticker"] == "AAA"
    assert rvm["snapshots_used"] == 2

    # 2) Sizing calls & unlogged rotations
    sc = res["sizing_calls"]
    by_id = {c["journal_id"]: c for c in sc["calls"]}
    assert by_id[id_add]["direction"] == "add"
    assert by_id[id_add]["followed_through"] is True
    assert by_id[id_add]["hit_to_date"] is True
    assert by_id[id_trim]["direction"] == "trim"
    assert by_id[id_trim]["followed_through"] is True
    assert by_id[id_trim]["hit_to_date"] is True
    assert sc["summary"]["follow_through_rate_pct"] == 100.0
    assert sc["summary"]["hit_rate_to_date_pct"] == 100.0
    assert sc["summary"]["mean_signed_alpha_bps"] > 0
    # CCC moved +5pp (20% -> 25%) on snap2 with no logged intent or decision
    assert any(
        u["ticker"] == "CCC" and u["weight_delta_pp"] == pytest.approx(5.0)
        for u in sc["unlogged_rotations"]
    )

    # 3) Predictions calibration
    pr = res["predictions"]
    assert pr["counts"]["confirmed"] == 1 and pr["counts"]["refuted"] == 1
    assert pr["counts"]["overdue"] == 1 and pr["hit_rate_pct"] == 50.0
    assert pr["by_source"]["owner"]["hit_rate_pct"] == 100.0
    assert pr["by_source"]["bear_case"]["hit_rate_pct"] == 0.0

    # 4) CLI smoke test (kernel risk audit)
    rc = cli_main(
        [
            "risk",
            "audit",
            "--db",
            str(tmp_path / "audit.db"),
            "--as-of",
            as_of,
            "--root",
            str(tmp_path),
        ]
    )
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["as_of"] == as_of and parsed["realized_vs_modeled"]["available"] is True
    assert math.isfinite(parsed["realized_vs_modeled"]["realized"]["annualized_vol_pct"])


def test_audit_degrades_honestly_with_no_snapshots(store: KernelStore) -> None:
    res = audit.audit(store, "2026-11-30")
    assert res["realized_vs_modeled"]["available"] is False
    assert "no BOOK weight snapshots" in res["realized_vs_modeled"]["reason"]
    assert res["sizing_calls"]["summary"]["total_calls"] == 0
    assert res["predictions"]["hit_rate_pct"] is None
