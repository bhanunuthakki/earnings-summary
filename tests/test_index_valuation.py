"""Tests for dated index/ETF valuation store and MoS comparison."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from allocation.index_valuation import (
    build_valuation_comparison,
    load_index_valuations,
    refresh_index_valuations,
)
from macro_store import SeriesValue, upsert_series_values


def test_refresh_index_valuations_preserves_last_good_and_does_not_fake_forward_pe(
    tmp_path: Path,
) -> None:
    def loader(ticker: str) -> dict[str, object]:
        if ticker == "SPY":
            return {"trailingPE": 25.0, "forwardPE": 20.0, "yield": 0.013}
        if ticker == "AVDV":
            return {"trailingPE": 12.5, "yield": 0.032}
        if ticker == "SGOV":
            return {"yield": 0.045}
        return {}

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    snap = refresh_index_valuations(tmp_path, ["SPY", "AVDV", "SGOV"], info_loader=loader, now=now)
    assert snap is not None
    assert snap.entries["SPY"].forward_pe == pytest.approx(20.0)
    assert snap.entries["SPY"].earnings_yield_pct == pytest.approx(5.0)
    assert snap.entries["SPY"].earnings_yield_basis == "forward_pe"
    assert snap.entries["AVDV"].forward_pe is None
    assert snap.entries["AVDV"].trailing_pe == pytest.approx(12.5)
    assert snap.entries["AVDV"].earnings_yield_basis == "trailing_pe"
    assert snap.entries["SGOV"].distribution_yield_pct == pytest.approx(4.5)

    # Subsequent failure for SPY preserves SPY's prior entry while updating AVDV.
    def partial_loader(ticker: str) -> dict[str, object]:
        if ticker == "AVDV":
            return {"trailingPE": 12.0, "yield": 0.034}
        return {}

    snap2 = refresh_index_valuations(tmp_path, ["SPY", "AVDV"], info_loader=partial_loader, now=now)
    assert snap2 is not None
    loaded = load_index_valuations(tmp_path)
    assert loaded is not None
    assert loaded.entries["SPY"].forward_pe == pytest.approx(20.0)
    assert loaded.entries["AVDV"].trailing_pe == pytest.approx(12.0)


def test_build_valuation_comparison_computes_erp_and_override(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "val.db")
    upsert_series_values(
        (
            SeriesValue(
                series_id="us_10y", rate_date=date(2026, 11, 20), value=4.5, source="yfinance"
            ),
            SeriesValue(
                series_id="tips_10y", rate_date=date(2026, 11, 20), value=2.2, source="fred"
            ),
        ),
        db_path=db_path,
    )

    def _load_info(t: str) -> dict[str, object]:
        if t == "SPY":
            return {"forwardPE": 20.0, "trailingPE": 24.0}
        if t == "SGOV":
            return {"yield": 0.046}
        return {}

    refresh_index_valuations(
        tmp_path,
        ["SPY", "SGOV"],
        info_loader=_load_info,
        now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
    )
    # Override QQQ with owner-supplied forward P/E.
    override_path = tmp_path / "data" / "index_valuation_overrides.json"
    override_path.parent.mkdir(parents=True, exist_ok=True)
    override_path.write_text(
        json.dumps({"QQQ": {"forward_pe": 25.0, "as_of": "2026-11-20"}}),
        encoding="utf-8",
    )

    comp = build_valuation_comparison(tmp_path, db_path, {"SPY": 0.4, "QQQ": 0.3, "SGOV": 0.3})
    by_t = {r.ticker: r for r in comp.passive_sleeves}
    assert by_t["SPY"].erp_vs_10y_pct == pytest.approx(0.5)  # 5.0% - 4.5%
    assert by_t["SPY"].real_erp_vs_tips10y_pct == pytest.approx(2.8)  # 5.0% - 2.2%
    assert by_t["QQQ"].source == "owner_override"
    assert by_t["QQQ"].earnings_yield_pct == pytest.approx(4.0)
    # Breakeven = 4.5 - 2.2 = 2.3; cash real = 4.6 - 2.3 = 2.3%
    assert comp.cash_nominal_yield_pct == pytest.approx(4.6)
    assert comp.cash_real_yield_pct == pytest.approx(2.3)


def test_holding_multiples_extract_peg_ps_ev_fcf_and_promote_non_pe(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "mult.db")
    # Seed micro_thesis override for NOW -> EV/FCF (NTM)
    mt_dir = tmp_path / "micro_thesis" / "holdings"
    mt_dir.mkdir(parents=True, exist_ok=True)
    (mt_dir / "NOW.json").write_text(
        json.dumps({"ticker": "NOW", "valuation_multiple_override": "EV/FCF (NTM)"}),
        encoding="utf-8",
    )

    def info_loader(ticker: str) -> dict[str, object]:
        if ticker == "NOW":
            return {
                "quoteType": "EQUITY",
                "forwardPE": 19.2,
                "pegRatio": 1.46,
                "priceToSalesTrailing12Months": 6.2,
                "enterpriseValue": 173_000_000_000,
                "freeCashflow": 10_000_000_000,
                "revenueGrowth": 0.205,
            }
        if ticker == "RBRK":
            # Distorted >60x Fwd P/E with no override -> auto-promote EV/FCF
            return {
                "quoteType": "EQUITY",
                "forwardPE": 140.4,
                "priceToSalesTrailing12Months": 14.4,
                "enterpriseValue": 45_400_000_000,
                "freeCashflow": 1_000_000_000,
                "revenueGrowth": 0.379,
            }
        if ticker == "MELI":
            return {
                "quoteType": "EQUITY",
                "forwardPE": 27.7,
                "trailingPegRatio": 0.74,
                "priceToSalesTrailing12Months": 1.93,
                "revenueGrowth": 0.451,
            }
        if ticker == "SPY":
            return {"quoteType": "ETF", "forwardPE": 22.8}
        if ticker == "SGOV":
            return {"quoteType": "ETF", "yield": 0.04}
        return {}

    snap = refresh_index_valuations(
        tmp_path,
        ["NOW", "RBRK", "MELI", "SPY", "SGOV"],
        info_loader=info_loader,
        now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
    )
    assert snap is not None
    assert snap.entries["NOW"].ev_to_fcf == pytest.approx(17.3)
    assert snap.entries["MELI"].peg_ratio == pytest.approx(0.74)
    assert snap.entries["MELI"].peg_basis == "trailing_peg"
    assert snap.entries["RBRK"].price_to_sales == pytest.approx(14.4)

    comp = build_valuation_comparison(
        tmp_path,
        db_path,
        {"NOW": 0.20, "RBRK": 0.15, "MELI": 0.30, "SPY": 0.25, "SGOV": 0.10},
    )
    by_t = {r.ticker: r for r in comp.holding_multiples}
    assert by_t["NOW"].primary_metric == "EV/FCF"
    assert by_t["NOW"].primary_value == pytest.approx(17.3)
    assert by_t["RBRK"].primary_metric == "EV/FCF"
    assert by_t["RBRK"].primary_value == pytest.approx(45.4)
    assert by_t["MELI"].primary_metric == "Fwd P/E"
    assert by_t["MELI"].peg_ratio == pytest.approx(0.74)
    assert by_t["SGOV"].primary_metric == "Yield"

    bm = comp.book_multiples
    assert bm.duration_gt_25x_pct == pytest.approx(45.0)  # MELI 30% + RBRK 15%
    assert bm.duration_15_25x_pct == pytest.approx(45.0)  # NOW 20% + SPY 25%
    assert bm.cash_zero_dur_pct == pytest.approx(10.0)
    assert bm.pe_compression_5x_nav_hit_pct is not None and bm.pe_compression_5x_nav_hit_pct < 0.0


def test_build_valuation_comparison_tolerates_legacy_etf_profile_field_evidence(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    import sqlite3

    db_path = migrated_db(tmp_path / "legacy_etf.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO etf_profile (
                ticker, name, distribution_yield, pe_ratio,
                characteristics_as_of, characteristics_source,
                source, profile_fetched_at, field_evidence_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "AVDV",
                "Avantis International Small Cap Value ETF",
                3.1,
                12.4,
                "2026-11-20",
                "issuer_factsheet",
                "issuer",
                "2026-11-20T12:00:00+00:00",
                json.dumps(
                    {
                        "benchmarks": {"SPY": {"pe": 24.2}},
                        "relative_discounts": {"pe_vs_spy": -0.49},
                    }
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    comp = build_valuation_comparison(tmp_path, db_path, {"AVDV": 0.15, "SPY": 0.85})
    by_t = {r.ticker: r for r in comp.passive_sleeves}
    assert "AVDV" in by_t
    assert by_t["AVDV"].pe_ratio == pytest.approx(12.4)
    assert by_t["AVDV"].distribution_yield_pct == pytest.approx(3.1)
    assert by_t["AVDV"].source == "issuer_factsheet"
    assert by_t["AVDV"].as_of == "2026-11-20"


def test_fetch_index_valuations_defaults_state_root_from_db_env_and_is_wired_into_macro_cron(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import execution.fetch_index_valuations as cli

    state_root = tmp_path / "scratch-state"
    db_path = state_root / "data" / "portfolio.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EARNINGS_SUMMARY_DB_PATH", str(db_path))
    assert cli.default_state_root() == state_root.resolve()

    repo_root = Path(__file__).resolve().parents[1]
    bat = (repo_root / "cron" / "run_fetch_macro_series.bat").read_text(encoding="utf-8")
    assert (
        '"fetch-index-valuations" "market-data-refresh" execution\\fetch_index_valuations.py' in bat
    )
    assert "--full-book" in bat
