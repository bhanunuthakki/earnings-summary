"""Tests for whole-book tax-friction funding ladder."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from advisor.position_tax import TaxProfile
from advisor.tax_ladder import build_tax_funding_ladder
from integrations.portfolio_tracker_client import (
    LivePortfolio,
    LivePosition,
    LiveTransaction,
    TaxLot,
)

_PROFILE = TaxProfile(
    federal_ordinary_rate=0.32,
    federal_lt_rate=0.15,
    niit_rate=0.038,
    state_rate=0.093,
    magi_assumption="2026 MFJ CA",
)


def test_tax_ladder_classifies_all_five_tiers(tmp_path: Path) -> None:
    today = date(2026, 11, 25)
    # Lot acquired 350 days ago turns LT in ~16 days (inside 60d wait window).
    near_lt_buy = (today - timedelta(days=350)).isoformat()
    old_lt_buy = (today - timedelta(days=600)).isoformat()
    recent_buy = (today - timedelta(days=10)).isoformat()

    portfolio = LivePortfolio(
        available=True,
        api_url="http://127.0.0.1:8000",
        total_market_value=100_000.0,
        positions=[
            LivePosition(
                ticker="SGOV",
                name="Treasury Bills",
                quantity=100.0,
                market_value=10_000.0,
                cost_basis=10_000.0,
                unrealized_pnl=0.0,
                percent_of_portfolio=10.0,
                accounts=[TaxLot(1, "Brokerage", 100.0, 10_000.0, "taxable", 10_000.0)],
            ),
            LivePosition(
                ticker="AVDV",
                name="Intl Value ETF",
                quantity=200.0,
                market_value=20_000.0,
                cost_basis=15_000.0,
                unrealized_pnl=5_000.0,
                percent_of_portfolio=20.0,
                accounts=[TaxLot(2, "Roth IRA", 200.0, 20_000.0, "tax_free", 15_000.0)],
            ),
            LivePosition(
                ticker="WIX",
                name="Wix",
                quantity=100.0,
                market_value=10_000.0,
                cost_basis=15_000.0,
                unrealized_pnl=-5_000.0,
                percent_of_portfolio=10.0,
                accounts=[TaxLot(1, "Brokerage", 100.0, 10_000.0, "taxable", 15_000.0)],
            ),
            LivePosition(
                ticker="VTI",
                name="Total Market",
                quantity=100.0,
                market_value=30_000.0,
                cost_basis=20_000.0,
                unrealized_pnl=10_000.0,
                percent_of_portfolio=30.0,
                accounts=[TaxLot(1, "Brokerage", 100.0, 30_000.0, "taxable", 20_000.0)],
            ),
            LivePosition(
                ticker="META",
                name="Meta",
                quantity=100.0,
                market_value=30_000.0,
                cost_basis=20_000.0,
                unrealized_pnl=10_000.0,
                percent_of_portfolio=30.0,
                accounts=[TaxLot(1, "Brokerage", 100.0, 30_000.0, "taxable", 20_000.0)],
            ),
        ],
    )
    txns = [
        LiveTransaction(
            date=old_lt_buy,
            ticker="WIX",
            name="Wix",
            type="buy",
            subtype=None,
            quantity=100.0,
            amount=-15_000.0,
            account_name="Brokerage",
            account_id=1,
            price=150.0,
        ),
        LiveTransaction(
            date=recent_buy,
            ticker="WIX",
            name="Wix",
            type="buy",
            subtype=None,
            quantity=0.0,
            amount=0.0,
            account_name="Roth IRA",
            account_id=2,
            price=100.0,
        ),
        LiveTransaction(
            date=old_lt_buy,
            ticker="VTI",
            name="VTI",
            type="buy",
            subtype=None,
            quantity=100.0,
            amount=-20_000.0,
            account_name="Brokerage",
            account_id=1,
            price=200.0,
        ),
        LiveTransaction(
            date=near_lt_buy,
            ticker="META",
            name="Meta",
            type="buy",
            subtype=None,
            quantity=100.0,
            amount=-20_000.0,
            account_name="Brokerage",
            account_id=1,
            price=200.0,
        ),
    ]

    ladder = build_tax_funding_ladder(
        portfolio, txns, repo_root=tmp_path, profile=_PROFILE, today=today
    )
    assert ladder.available is True
    assert [x.ticker for x in ladder.tier0_cash] == ["SGOV"]
    assert [x.ticker for x in ladder.tier1_sheltered] == ["AVDV"]
    assert [x.ticker for x in ladder.tier2_tax_loss] == ["WIX"]
    # VTI (LT gain) ranks cheaper per $1k raised than META (ST gain).
    assert [x.ticker for x in ladder.tier3_low_friction_lt] == ["VTI", "META"]
    vti_tax = ladder.tier3_low_friction_lt[0].tax_per_1k_raised_low
    meta_tax = ladder.tier3_low_friction_lt[1].tax_per_1k_raised_low
    assert vti_tax is not None and meta_tax is not None
    assert vti_tax < meta_tax
    assert [x.ticker for x in ladder.tier4_wait_for_lt] == ["META"]
    assert ladder.tier4_wait_for_lt[0].days_until_lt == pytest.approx(16, abs=2)


def test_tax_ladder_offline_degrades_honestly(tmp_path: Path) -> None:
    offline = LivePortfolio(available=False, api_url="http://127.0.0.1:8000", error="refused")
    ladder = build_tax_funding_ladder(offline, repo_root=tmp_path, profile=_PROFILE)
    assert ladder.available is False
    assert ladder.reason == "refused"
