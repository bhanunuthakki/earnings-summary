"""End-to-end tests for headless Portfolio Positioning & Risk report + renderers + CLI."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from allocation.index_valuation import refresh_index_valuations
from allocation.positioning_render import (
    render_positioning_fragment_html,
    render_positioning_markdown,
    render_positioning_standalone_html,
)
from allocation.positioning_report import build_portfolio_positioning_report
from execution.build_portfolio_positioning_report import main as cli_main
from factor_proxies import store_proxy_series
from integrations.portfolio_tracker_client import LivePortfolio, LivePosition, TaxLot
from macro_store import SeriesValue, persist_rate_sensitivity, upsert_series_values


def _dates(n: int, end: date = date(2026, 11, 20)) -> list[date]:
    days: list[date] = []
    cur = end - timedelta(days=int(n * 1.6))
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days[-n:]


def _seed_synthetic_workspace(root: Path, db_path: Path) -> None:
    dates = _dates(260)
    # Seed materialized portfolio weights (active + passive ETFs + cash).
    weights_path = root / "data" / "portfolio_weights.json"
    weights_path.parent.mkdir(parents=True, exist_ok=True)
    weights_path.write_text(
        json.dumps(
            {
                "computed_at": "2026-11-25T10:00:00",
                "weights": {
                    "META": 0.25,
                    "MELI": 0.20,
                    "VTI": 0.30,
                    "AVDV": 0.15,
                    "SGOV": 0.10,
                },
            }
        ),
        encoding="utf-8",
    )

    # Seed price histories in factor_proxies for holdings + tactical benchmarks.
    for idx, ticker in enumerate(
        (
            "META",
            "MELI",
            "VTI",
            "AVDV",
            "SGOV",
            "SPY",
            "QQQ",
            "RSP",
            "IWM",
            "VTV",
            "VUG",
            "USMV",
            "QUAL",
            "MTUM",
            "TLT",
            "HYG",
            "XLP",
            "XLK",
        )
    ):
        base = 100.0 + idx * 10.0
        rows = [
            (d, base * (1.0006**i) * (1.0 + 0.004 * ((i + idx) % 5 - 2)))
            for i, d in enumerate(dates)
        ]
        store_proxy_series(root, ticker, rows)

    # Seed macro series.
    macro_rows: list[SeriesValue] = []
    for i, d in enumerate(dates[-220:]):
        macro_rows.extend(
            [
                SeriesValue(
                    series_id="us_2y", rate_date=d, value=4.30 + 0.005 * (i % 9 - 4), source="fred"
                ),
                SeriesValue(
                    series_id="us_10y",
                    rate_date=d,
                    value=4.65 + 0.008 * (i % 7 - 3),
                    source="yfinance",
                ),
                SeriesValue(
                    series_id="us_30y",
                    rate_date=d,
                    value=5.00 + 0.009 * (i % 7 - 3),
                    source="yfinance",
                ),
                SeriesValue(
                    series_id="tips_10y",
                    rate_date=d,
                    value=2.25 + 0.004 * (i % 5 - 2),
                    source="fred",
                ),
                SeriesValue(
                    series_id="hy_oas", rate_date=d, value=3.55 + 0.02 * (i % 5 - 2), source="fred"
                ),
                SeriesValue(
                    series_id="vix", rate_date=d, value=22.0 + 0.5 * (i % 5), source="yfinance"
                ),
                SeriesValue(
                    series_id="vix3m", rate_date=d, value=21.0 + 0.3 * (i % 5), source="yfinance"
                ),
                SeriesValue(series_id="dxy", rate_date=d, value=106.0, source="yfinance"),
            ]
        )
    upsert_series_values(tuple(macro_rows), db_path=db_path)

    # Seed tracked companies, DCF runs, and ETF holdings.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tracked_companies (ticker, name, list_type, instrument_type) VALUES ('META', 'Meta', 'portfolio', 'equity')"
        )
        conn.execute(
            "INSERT INTO tracked_companies (ticker, name, list_type, instrument_type) VALUES ('MELI', 'MercadoLibre', 'portfolio', 'equity')"
        )
        conn.execute(
            "INSERT INTO tracked_companies (ticker, name, list_type, instrument_type) VALUES ('VTI', 'Vanguard Total Stock', 'portfolio', 'etf')"
        )
        conn.execute(
            "INSERT INTO tracked_companies (ticker, name, list_type, instrument_type) VALUES ('AVDV', 'Avantis Intl Small Value', 'portfolio', 'etf')"
        )
        snap = json.dumps(
            {
                "scenarios": {
                    "bear": {"fair_value": 420.0},
                    "base": {"fair_value": 640.0},
                    "bull": {"fair_value": 780.0},
                }
            }
        )
        conn.execute(
            "INSERT INTO dcf_runs ("
            "ticker, valuation_date, horizon_years, revenue_growths_json, fcf_margin, "
            "wacc, terminal_growth, npv, npv_per_share, live_price, live_price_at, "
            "assumption_snapshot_json, is_latest"
            ") VALUES ('META', '2026-11-20', 5, '[0.12]', 0.25, 0.09, 0.03, 1600000000000.0, "
            "640.0, 520.0, '2026-11-20', ?, 1)",
            (snap,),
        )
        conn.execute(
            "INSERT INTO etf_holdings (ticker, as_of_date, constituent_ticker, name, weight_pct, country, source, fetched_at) "
            "VALUES ('AVDV', '2026-11-15', 'ASML', 'ASML', 0.35, 'Japan', 'yfinance', '2026-11-20T12:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    # Seed rate sensitivities for active & passive holdings.
    for ticker, mult in (("META", -4.5), ("VTI", -3.0), ("AVDV", -2.0)):
        t_prices = [
            (d, 100.0 * (1.0 + 0.002 * (i % 7 - 3) * (-1 if mult < 0 else 1)))
            for i, d in enumerate(dates[-220:])
        ]
        rate_pts = [(d, 4.65 + 0.02 * (i % 7 - 3)) for i, d in enumerate(dates[-220:])]
        persist_rate_sensitivity(
            ticker=ticker,
            series_id="us_10y",
            ticker_prices=t_prices,
            series_points=rate_pts,
            lookback_days=252,
            db_path=db_path,
        )

    # Seed dated index valuations.
    def _load_info(t: str) -> dict[str, object]:
        if t in {"SPY", "VTI"}:
            return {"forwardPE": 20.0, "trailingPE": 24.0}
        if t == "QQQ":
            return {"forwardPE": 26.0}
        if t == "AVDV":
            return {"trailingPE": 11.5}
        if t == "SGOV":
            return {"yield": 0.045}
        return {}

    refresh_index_valuations(
        root,
        ["SPY", "QQQ", "VTI", "AVDV", "SGOV"],
        info_loader=_load_info,
        now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
    )


def test_positioning_report_and_renderers_produce_all_sections(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "pos.db")
    _seed_synthetic_workspace(tmp_path, db_path)

    live = LivePortfolio(
        available=True,
        api_url="http://127.0.0.1:8000",
        total_market_value=100_000.0,
        as_of="2026-11-25",
        positions=[
            LivePosition(
                "META",
                "Meta",
                50.0,
                25_000.0,
                15_000.0,
                10_000.0,
                25.0,
                [TaxLot(1, "Brokerage", 50.0, 25_000.0, "taxable", 15_000.0)],
            ),
            LivePosition(
                "VTI",
                "VTI",
                100.0,
                30_000.0,
                20_000.0,
                10_000.0,
                30.0,
                [TaxLot(2, "Roth IRA", 100.0, 30_000.0, "tax_free", 20_000.0)],
            ),
            LivePosition(
                "SGOV",
                "SGOV",
                100.0,
                10_000.0,
                10_000.0,
                0.0,
                10.0,
                [TaxLot(1, "Brokerage", 100.0, 10_000.0, "taxable", 10_000.0)],
            ),
        ],
    )
    report = build_portfolio_positioning_report(
        repo_root=tmp_path,
        db_path=db_path,
        live_portfolio=live,
        now=datetime(2026, 11, 25, 18, 0, tzinfo=UTC),
    )
    assert report.sleeves.active_equity_pct == 25.0
    assert report.sleeves.passive_etf_pct == 30.0
    assert report.sleeves.cash_pct == 10.0
    assert report.tax_ladder.available is True
    assert report.valuation_mos.active_book.weighted_dcf_expected_upside_pct is not None
    assert len(report.macro_shocks.scenarios) == 8
    assert len(report.crisis_replays) == 4
    assert sum(c.weight_pct for c in report.failure_clusters) > 99.0
    assert any(r.section == "crisis_lab" for r in report.data_receipts)

    md = render_positioning_markdown(report)
    assert "# Portfolio Positioning & Risk" in md
    assert "## 1. Valuation & Margin of Safety" in md
    assert "## 2. Historical Crisis Replays & Failure-Mode Clusters" in md
    assert "### Holding Valuation Multiples (P/E, PEG, EV/FCF, P/S)" in md
    assert "## 6. Tax-Smart Funding & Rotation Ladder" in md

    html = render_positioning_standalone_html(report)
    assert "<!doctype html>" in html
    assert "<svg" in html
    assert "Portfolio Positioning &amp; Risk" in html
    assert "Immediate PM Triage Queue" in html
    assert "Macro Stress Blind Spots &amp; Historical Bear Reality Check" in html
    assert "Capital Weight vs. Real Risk Share &amp; Hidden Overlap" in html
    assert "Expectation Risk, Equity Duration &amp; Catalyst Queue" in html
    assert "Graceful Tax Funding Order &amp; Bench Competition" in html
    assert html.count('<svg class="prp-svg" data-prp-crisis-svg') == 1
    assert 'data-prp-crisis-idx="0"' in html
    assert 'data-prp-crisis-idx="3"' in html
    assert "prp-stress-bar-row" in html
    assert "prp-dual-row" in html
    assert "All Portfolio Holdings — Multiples, Valuation &amp; Thesis" in html
    assert "Crisis Drawdown Breakdown by Holding" in html
    assert "data-prp-tax-details" in html
    assert '<details class="prp-fold" data-prp-tax-details>' in html  # collapsed by default
    assert 'data-prp-tip-for="prp-tip-active_risk_share-' in html
    assert 'data-prp-tip-for="prp-tip-stress_structural-' in html
    assert 'data-prp-tip-for="prp-tip-triage_queue-' in html
    # Normalized privacy invariant: never leak raw USD NAV balances or account names in HTML
    assert "$25,000" not in html
    assert "$30,000" not in html
    assert "$100,000" not in html
    assert "Brokerage" not in html
    assert "Roth IRA" not in html


def test_tax_readiness_quarantines_missing_basis_as_unverified_never_zero(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "unverified.db")
    _seed_synthetic_workspace(tmp_path, db_path)
    # Taxable holding with missing cost basis (cost_basis=None) MUST quarantine as tax_unverified
    live = LivePortfolio(
        available=True,
        api_url="http://127.0.0.1:8000",
        total_market_value=100_000.0,
        as_of="2026-11-25",
        positions=[
            LivePosition(
                "META",
                "Meta",
                50.0,
                50_000.0,
                None,
                None,
                50.0,
                [TaxLot(1, "Taxable Acct", 50.0, 50_000.0, "taxable", None)],
            ),
            LivePosition(
                "SGOV",
                "SGOV",
                500.0,
                50_000.0,
                50_000.0,
                0.0,
                50.0,
                [TaxLot(1, "Taxable Acct", 500.0, 50_000.0, "taxable", 50_000.0)],
            ),
        ],
    )
    report = build_portfolio_positioning_report(
        repo_root=tmp_path,
        db_path=db_path,
        live_portfolio=live,
        now=datetime(2026, 11, 25, 18, 0, tzinfo=UTC),
    )
    meta_tax = next(r for r in report.tax_readiness.rows if r.ticker == "META")
    assert meta_tax.tax_status == "tax_unverified"
    assert meta_tax.tax_per_1k_low is None
    assert report.tax_readiness.unverified_pct == 50.0
    assert report.tax_readiness.zero_tax_dry_powder_pct == 50.0

    html = render_positioning_fragment_html(report)
    assert "TAX UNVERIFIED" in html
    assert "UNVERIFIED" in html
    assert "Taxable Acct" not in html
    assert "$50,000" not in html
    meta_triage = next(h for h in report.holding_triage if h.ticker == "META")
    assert meta_triage.dcf_sanity_flagged is False
    assert meta_triage.dcf_base_upside_pct is not None


def test_positioning_cli_writes_all_outputs(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db_path = migrated_db(tmp_path / "cli.db")
    _seed_synthetic_workspace(tmp_path, db_path)
    out_dir = tmp_path / "out"
    rc = cli_main(
        [
            "--repo-root",
            str(tmp_path),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--format",
            "all",
        ]
    )
    assert rc == 0
    assert (out_dir / "positioning_report.json").is_file()
    assert (out_dir / "positioning_report.md").is_file()
    assert (out_dir / "positioning_report.html").is_file()
