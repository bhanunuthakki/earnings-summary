"""Tests for historical crisis replays, down-day correlation, failure-mode clusters, and stress matrix."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import pytest

from allocation.crisis_lab import (
    build_crisis_replays,
    build_down_day_correlation,
    build_failure_mode_clusters,
    build_forward_stress_matrix,
)
from allocation.index_valuation import build_valuation_comparison, refresh_index_valuations
from allocation.positioning_report import SleeveBreakdown
from factor_proxies import store_proxy_series


def _trading_days(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def test_crisis_replays_guard_unlisted_tickers_and_zero_nans(tmp_path: Path) -> None:
    days = _trading_days(date(2018, 8, 1), date(2024, 9, 1))
    # SPY drops in each crisis window, grows elsewhere.
    spy_rows: list[tuple[date, float]] = []
    meli_rows: list[tuple[date, float]] = []
    vti_rows: list[tuple[date, float]] = []
    px_spy = 100.0
    px_meli = 200.0
    for d in days:
        in_2020 = date(2020, 2, 20) <= d <= date(2020, 3, 23)
        in_2022 = date(2022, 1, 4) <= d <= date(2022, 10, 12)
        in_2018 = date(2018, 9, 21) <= d <= date(2018, 12, 24)
        in_2024 = date(2024, 7, 17) <= d <= date(2024, 8, 5)
        r = (
            -0.012
            if in_2020
            else (-0.002 if in_2022 else (-0.003 if in_2018 else (-0.006 if in_2024 else 0.0007)))
        )
        px_spy *= 1.0 + r
        px_meli *= 1.0 + (r * 1.4)
        spy_rows.append((d, round(px_spy, 4)))
        vti_rows.append((d, round(px_spy * 0.9, 4)))
        meli_rows.append((d, round(px_meli, 4)))

    store_proxy_series(tmp_path, "SPY", spy_rows)
    store_proxy_series(tmp_path, "VTI", vti_rows)
    store_proxy_series(tmp_path, "MELI", meli_rows)
    # RBRK IPO'd late -> only present in 2024, missing in 2018/2020/2022.
    store_proxy_series(tmp_path, "RBRK", [(d, 50.0) for d in days if d >= date(2024, 5, 1)])
    # SGOV (cash) starts mid-2020 -> missing in Q1 2020 COVID (must not produce NaNs!).
    store_proxy_series(tmp_path, "SGOV", [(d, 100.0) for d in days if d >= date(2020, 6, 1)])

    replays = build_crisis_replays(
        tmp_path,
        {"VTI": 0.45, "MELI": 0.35, "RBRK": 0.10, "SGOV": 0.10},
    )
    by_id = {c.crisis_id: c for c in replays}

    c20 = by_id["covid_2020"]
    assert c20.available is True
    assert "RBRK" in c20.missing_tickers
    assert "SGOV" not in c20.missing_tickers
    assert c20.coverage_pct == pytest.approx(90.0)
    assert c20.book_path and all(math.isfinite(x) for x in c20.book_path)
    assert c20.spy_path and all(math.isfinite(x) for x in c20.spy_path)

    c22 = by_id["bear_2022"]
    assert c22.available is True
    assert c22.book_dd_pct is not None and c22.book_dd_pct < 0.0
    assert c22.missing_tickers == ("RBRK",)

    c24 = by_id["yen_2024"]
    assert c24.available is True
    assert c24.coverage_pct == pytest.approx(100.0)
    assert c24.missing_tickers == ()


def test_down_day_correlation_filters_worst_decile_spy_sessions(tmp_path: Path) -> None:
    days = _trading_days(date(2024, 1, 2), date(2025, 12, 31))
    spy_rows: list[tuple[date, float]] = []
    vti_rows: list[tuple[date, float]] = []
    vde_rows: list[tuple[date, float]] = []
    p_spy, p_vti, p_vde = 100.0, 100.0, 100.0
    for idx, d in enumerate(days):
        # Create periodic sharp down days with non-constant variance where VTI drops with SPY and VDE offsets.
        if idx % 10 == 0:
            step = (idx // 10) % 5
            r_spy = -0.015 - 0.005 * step
            r_vti = r_spy * 0.96 - 0.001 * ((idx // 10) % 3)
            r_vde = -0.7 * r_spy + 0.002 * step
        else:
            r_spy = 0.002 if idx % 2 == 0 else -0.001
            r_vti = r_spy * 0.95
            r_vde = -r_spy * 0.5
        p_spy *= 1.0 + r_spy
        p_vti *= 1.0 + r_vti
        p_vde *= 1.0 + r_vde
        spy_rows.append((d, p_spy))
        vti_rows.append((d, p_vti))
        vde_rows.append((d, p_vde))

    store_proxy_series(tmp_path, "SPY", spy_rows)
    store_proxy_series(tmp_path, "VTI", vti_rows)
    store_proxy_series(tmp_path, "VDE", vde_rows)

    dc = build_down_day_correlation(tmp_path, {"VTI": 0.60, "VDE": 0.40}, min_stress_days=15)
    assert dc.available is True
    assert dc.n_stress_days >= 15
    assert dc.tickers == ("VTI", "VDE", "SPY")
    # VTI vs SPY positively correlated; VDE vs SPY negative.
    i_vti = dc.tickers.index("VTI")
    i_vde = dc.tickers.index("VDE")
    i_spy = dc.tickers.index("SPY")
    assert (dc.matrix[i_vti][i_spy] or 0.0) > 0.7
    assert (dc.matrix[i_vde][i_spy] or 0.0) < -0.5


def test_failure_mode_clusters_sum_to_100_and_stress_matrix(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "cl.db")
    # Seed one business factor loading + one DCF bear scenario + custom override.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO business_factor_exposures "
            "(ticker, factor, loading, rationale, provenance, input_sha, owner_edited, is_latest, created_at, updated_at) "
            "VALUES ('NU', 'Brazil consumer credit', 0.9, 'Brazil lending', 'llm', 'sha1', 0, 1, '2026-11-20', '2026-11-20')"
        )
        snap = json.dumps(
            {
                "scenarios": {
                    "bear": {"fair_value_per_share_usd": 50.0},
                    "base": {"fair_value_per_share_usd": 120.0},
                    "bull": {"fair_value_per_share_usd": 180.0},
                }
            }
        )
        conn.execute(
            "INSERT INTO dcf_runs (ticker, valuation_date, horizon_years, revenue_growths_json, fcf_margin, wacc, terminal_growth, npv, npv_per_share, live_price, assumption_snapshot_json, is_latest) "
            "VALUES ('NU', '2026-11-20', 5, '[0.2]', 0.2, 0.1, 0.03, 1000.0, 120.0, 100.0, ?, 1)",
            (snap,),
        )
        conn.commit()
    finally:
        conn.close()

    override_path = tmp_path / "data" / "failure_clusters.json"
    override_path.parent.mkdir(parents=True, exist_ok=True)
    override_path.write_text(
        json.dumps({"CUSTOM1": {"cluster": "Special Situations", "driver": "Event"}})
    )

    weights = {"NU": 0.30, "VTI": 0.40, "CUSTOM1": 0.20, "SGOV": 0.10}
    sleeves = SleeveBreakdown(
        active_equity_pct=50.0,
        passive_etf_pct=40.0,
        cash_pct=10.0,
        active_tickers=("NU", "CUSTOM1"),
        passive_tickers=("VTI",),
        cash_tickers=("SGOV",),
    )
    clusters = build_failure_mode_clusters(tmp_path, db_path, weights, sleeves)
    assert round(sum(c.weight_pct for c in clusters), 1) == pytest.approx(100.0)
    by_name = {c.cluster: c for c in clusters}
    assert "LatAm Digital & Credit" in by_name
    assert by_name["LatAm Digital & Credit"].bear_nav_hit_pct == pytest.approx(-15.0)
    assert "Special Situations" in by_name
    assert by_name["T-Bills & Liquidity"].bear_nav_hit_pct == pytest.approx(0.0)

    def _load_info(t: str) -> dict[str, object]:
        return {"forwardPE": 30.0, "pegRatio": 0.45} if t == "NU" else {"forwardPE": 21.0}

    refresh_index_valuations(
        tmp_path,
        ["NU", "VTI"],
        info_loader=_load_info,
    )
    val = build_valuation_comparison(tmp_path, db_path, weights)
    stresses = build_forward_stress_matrix(
        valuation_mos=val, crisis_replays=(), failure_clusters=clusters
    )
    names = {s.scenario_id for s in stresses}
    assert {"all_bear_floor", "top3_active_bear", "top_cluster_30", "pe_compression_5x"} <= names
