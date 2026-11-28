"""Tests for pure tactical market-regime calculations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import pytest

from allocation.tactical_regime import (
    build_tactical_regime,
    classify_trend,
    simple_moving_average,
    wilder_rsi,
)
from factor_proxies import store_proxy_series
from macro_store import SeriesValue, upsert_series_values


def _trading_dates(n: int, end: date = date(2026, 11, 20)) -> list[date]:
    days: list[date] = []
    cur = end - timedelta(days=int(n * 1.6))
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days[-n:]


def test_rsi_and_trend_classification() -> None:
    up_series = [100.0 + i * 0.5 for i in range(60)]
    rsi = wilder_rsi(up_series, 14)
    assert rsi is not None and rsi > 90.0
    assert simple_moving_average(up_series, 20) == pytest.approx(sum(up_series[-20:]) / 20.0)
    assert classify_trend(150.0, 140.0, 120.0, "rising") == "uptrend"
    assert classify_trend(130.0, 140.0, 120.0, "rising") == "pullback_in_uptrend"
    assert classify_trend(115.0, 125.0, 120.0, "rising") == "uptrend_at_risk"
    assert classify_trend(110.0, 125.0, 120.0, "falling") == "downtrend"


def test_build_tactical_regime_detects_defensive_and_credit_stress(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "tactical.db")
    dates = _trading_dates(260)

    # Defensive spreads rising: VTV, USMV, XLP climb while VUG, MTUM, SPY, QQQ decline in last 65d.
    def make_series(drift_early: float, drift_late: float) -> list[tuple[date, float]]:
        price = 100.0
        out: list[tuple[date, float]] = []
        split = len(dates) - 65
        for i, d in enumerate(dates):
            price *= 1.0 + (drift_early if i < split else drift_late)
            out.append((d, price))
        return out

    store_proxy_series(tmp_path, "SPY", make_series(0.001, -0.0015))
    store_proxy_series(tmp_path, "QQQ", make_series(0.0015, -0.0025))
    store_proxy_series(tmp_path, "RSP", make_series(0.0005, -0.0005))
    store_proxy_series(tmp_path, "IWM", make_series(0.0005, -0.0012))
    store_proxy_series(tmp_path, "VTV", make_series(0.0004, 0.0008))
    store_proxy_series(tmp_path, "VUG", make_series(0.0012, -0.0022))
    store_proxy_series(tmp_path, "USMV", make_series(0.0003, 0.0005))
    store_proxy_series(tmp_path, "QUAL", make_series(0.0005, -0.0002))
    store_proxy_series(tmp_path, "MTUM", make_series(0.0010, -0.0025))
    store_proxy_series(tmp_path, "TLT", make_series(0.0, 0.0006))
    store_proxy_series(tmp_path, "HYG", make_series(0.0001, -0.0003))
    store_proxy_series(tmp_path, "SGOV", make_series(0.00015, 0.00015))
    store_proxy_series(tmp_path, "XLP", make_series(0.0002, 0.0007))
    store_proxy_series(tmp_path, "XLK", make_series(0.0014, -0.0030))

    macro_rows: list[SeriesValue] = []
    for i, d in enumerate(dates[-120:]):
        macro_rows.append(SeriesValue(series_id="us_2y", rate_date=d, value=4.50, source="fred"))
        macro_rows.append(
            SeriesValue(series_id="us_10y", rate_date=d, value=4.90, source="yfinance")
        )
        macro_rows.append(SeriesValue(series_id="tips_10y", rate_date=d, value=2.40, source="fred"))
        macro_rows.append(
            SeriesValue(
                series_id="hy_oas", rate_date=d, value=3.0 + (i / 120.0) * 1.15, source="fred"
            )
        )
        macro_rows.append(SeriesValue(series_id="vix", rate_date=d, value=28.0, source="yfinance"))
        macro_rows.append(
            SeriesValue(series_id="vix3m", rate_date=d, value=24.0, source="yfinance")
        )
    upsert_series_values(tuple(macro_rows), db_path=db_path)

    read = build_tactical_regime(tmp_path, db_path, {"SPY": 0.5, "SGOV": 0.5})
    assert read.factor_regime == "defensive"
    assert read.macro_backdrop.credit_regime == "funding_stress"
    assert read.macro_backdrop.vix_curve_state == "inverted"
    assert read.macro_backdrop.slope_2s10s_bps == pytest.approx(40.0)
    assert read.macro_backdrop.breakeven_10y_pct == pytest.approx(2.50)
    spy_row = next(r for r in read.technical_reads if r.ticker == "SPY")
    assert spy_row.trend_state in {"uptrend_at_risk", "downtrend"}
    assert spy_row.rsi_14 is not None
