"""Whole-book tax-friction funding ladder (zero-LLM, deterministic).

Wraps :func:`advisor.position_tax.build_position_tax_view` across every held
stock, ETF, and cash-like position in a :class:`LivePortfolio` and ranks funding
sources by tax friction per dollar raised:

1. ``tier0_cash`` — settled cash and cash-like ETFs/money markets (SGOV/FDRXX/USD)
2. ``tier1_sheltered`` — sheltered (Roth/HSA/401k/IRA) market value ($0 tax)
3. ``tier2_tax_loss`` — taxable positions with unrealized losses (wash-sale flagged)
4. ``tier3_low_friction_lt`` — taxable gain trims ranked by estimated tax per $1k raised
5. ``tier4_wait_for_lt`` — taxable ST lots crossing into LT within ``wait_window_days``
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from advisor.position_tax import (
    DEFAULT_TRIM_FRACTION,
    TaxProfile,
    build_position_tax_view,
    load_tax_profile,
)
from integrations.portfolio_tracker_client import LivePortfolio, LiveTransaction

__all__ = [
    "CASH_LIKE_TICKERS",
    "DEFAULT_WAIT_WINDOW_DAYS",
    "TaxFundingLadder",
    "TaxLadderItem",
    "build_tax_funding_ladder",
]

CASH_LIKE_TICKERS: frozenset[str] = frozenset(
    {"USD", "CASH", "CURRENCY", "CUR:USD", "SGOV", "FDRXX"}
)
DEFAULT_WAIT_WINDOW_DAYS = 60

TaxTier = Literal[
    "tier0_cash",
    "tier1_sheltered",
    "tier2_tax_loss",
    "tier3_low_friction_lt",
    "tier4_wait_for_lt",
]


class TaxLadderItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    tier: TaxTier
    market_value_usd: float
    weight_pct: float
    sheltered_mv_usd: float
    taxable_mv_usd: float
    proposed_trim_usd: float
    proposed_trim_rationale: str
    realized_gain_usd: float | None = None
    tax_low_usd: float | None = None
    tax_high_usd: float | None = None
    tax_per_1k_raised_low: float | None = None
    tax_per_1k_raised_high: float | None = None
    days_until_lt: int | None = None
    wait_savings_usd: float | None = None
    wash_sale_risk: bool = False
    approximate: bool = False
    notes: tuple[str, ...] = ()


class TaxFundingLadder(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    available: bool
    reason: str | None = None
    total_nav_usd: float = 0.0
    profile_footnote: str = ""
    tier0_cash: tuple[TaxLadderItem, ...] = ()
    tier1_sheltered: tuple[TaxLadderItem, ...] = ()
    tier2_tax_loss: tuple[TaxLadderItem, ...] = ()
    tier3_low_friction_lt: tuple[TaxLadderItem, ...] = ()
    tier4_wait_for_lt: tuple[TaxLadderItem, ...] = ()
    notes: tuple[str, ...] = ()


def build_tax_funding_ladder(
    portfolio: LivePortfolio,
    transactions: Sequence[LiveTransaction] | None = None,
    *,
    repo_root: Path | None = None,
    profile: TaxProfile | None = None,
    trim_fraction: float = DEFAULT_TRIM_FRACTION,
    trim_fractions_by_ticker: Mapping[str, tuple[float, str]] | None = None,
    history_truncated: bool = False,
    wait_window_days: int = DEFAULT_WAIT_WINDOW_DAYS,
    today: date | None = None,
) -> TaxFundingLadder:
    """Rank every held position in ``portfolio`` by tax friction per dollar raised."""
    if not portfolio.available:
        return TaxFundingLadder(
            available=False,
            reason=portfolio.error or "live portfolio tracker unavailable",
        )
    if profile is None:
        if repo_root is None:
            raise ValueError("repo_root or profile is required")
        profile = load_tax_profile(repo_root)
    eval_today = today or date.today()
    txns = transactions if transactions is not None else portfolio.transactions
    overrides = {k.upper(): v for k, v in (trim_fractions_by_ticker or {}).items()}

    tier0: list[TaxLadderItem] = []
    tier1: list[TaxLadderItem] = []
    tier2: list[TaxLadderItem] = []
    tier3: list[TaxLadderItem] = []
    tier4: list[TaxLadderItem] = []
    notes: list[str] = []

    if transactions is None and not portfolio.transactions:
        notes.append("transaction history not provided; taxable estimates use position-level basis")

    for pos in portfolio.positions:
        ticker = (pos.ticker or "").strip().upper()
        mv = float(pos.market_value or 0.0)
        if not ticker or mv <= 0.0:
            continue
        weight_pct = (
            float(pos.percent_of_portfolio)
            if pos.percent_of_portfolio is not None
            else (
                100.0 * mv / portfolio.total_market_value
                if portfolio.total_market_value > 0
                else 0.0
            )
        )

        if ticker in CASH_LIKE_TICKERS:
            tier0.append(
                TaxLadderItem(
                    ticker=ticker,
                    tier="tier0_cash",
                    market_value_usd=round(mv, 2),
                    weight_pct=round(weight_pct, 2),
                    sheltered_mv_usd=0.0,
                    taxable_mv_usd=round(mv, 2),
                    proposed_trim_usd=round(mv, 2),
                    proposed_trim_rationale="available cash / cash-equivalent liquidity",
                    realized_gain_usd=0.0,
                    tax_low_usd=0.0,
                    tax_high_usd=0.0,
                    tax_per_1k_raised_low=0.0,
                    tax_per_1k_raised_high=0.0,
                )
            )
            continue

        frac, rationale = overrides.get(
            ticker, (trim_fraction, f"illustrative {trim_fraction * 100:.0f}% tranche")
        )
        view = build_position_tax_view(
            pos,
            txns,
            profile=profile,
            at_price=None,
            trim_fraction=frac,
            trim_rationale=rationale,
            history_truncated=history_truncated,
            today=eval_today,
        )
        if not view.available:
            notes.append(f"{ticker}: {view.reason or 'tax view unavailable'}")
            continue

        sheltered_mv = float(view.sheltered_mv_usd or 0.0)
        taxable_mv = float(view.taxable_mv_usd or 0.0)
        if sheltered_mv > 0.0:
            trim_sheltered = min(mv * frac, sheltered_mv)
            tier1.append(
                TaxLadderItem(
                    ticker=ticker,
                    tier="tier1_sheltered",
                    market_value_usd=round(mv, 2),
                    weight_pct=round(weight_pct, 2),
                    sheltered_mv_usd=round(sheltered_mv, 2),
                    taxable_mv_usd=round(taxable_mv, 2),
                    proposed_trim_usd=round(trim_sheltered, 2),
                    proposed_trim_rationale=f"sheltered slice ({rationale})",
                    realized_gain_usd=0.0,
                    tax_low_usd=0.0,
                    tax_high_usd=0.0,
                    tax_per_1k_raised_low=0.0,
                    tax_per_1k_raised_high=0.0,
                    notes=(view.sheltered_note,) if view.sheltered_note else (),
                )
            )

        if taxable_mv > 0.0 and view.trim is not None and view.trim.trim_usd > 0.0:
            trim = view.trim
            per_1k_low = (trim.tax_low_usd / trim.trim_usd) * 1000.0
            per_1k_high = (trim.tax_high_usd / trim.trim_usd) * 1000.0
            item_notes = list(view.approx_reasons)
            if trim.wash_sale_risk:
                item_notes.append("30-day cross-account wash-sale risk")

            if trim.realized_gain_usd < 0.0:
                tier2.append(
                    TaxLadderItem(
                        ticker=ticker,
                        tier="tier2_tax_loss",
                        market_value_usd=round(mv, 2),
                        weight_pct=round(weight_pct, 2),
                        sheltered_mv_usd=round(sheltered_mv, 2),
                        taxable_mv_usd=round(taxable_mv, 2),
                        proposed_trim_usd=round(trim.trim_usd, 2),
                        proposed_trim_rationale=trim.trim_rationale,
                        realized_gain_usd=round(trim.realized_gain_usd, 2),
                        tax_low_usd=0.0,
                        tax_high_usd=0.0,
                        tax_per_1k_raised_low=0.0,
                        tax_per_1k_raised_high=0.0,
                        wash_sale_risk=trim.wash_sale_risk,
                        approximate=view.approximate,
                        notes=tuple(item_notes),
                    )
                )
            else:
                tier3.append(
                    TaxLadderItem(
                        ticker=ticker,
                        tier="tier3_low_friction_lt",
                        market_value_usd=round(mv, 2),
                        weight_pct=round(weight_pct, 2),
                        sheltered_mv_usd=round(sheltered_mv, 2),
                        taxable_mv_usd=round(taxable_mv, 2),
                        proposed_trim_usd=round(trim.trim_usd, 2),
                        proposed_trim_rationale=trim.trim_rationale,
                        realized_gain_usd=round(trim.realized_gain_usd, 2),
                        tax_low_usd=round(trim.tax_low_usd, 2),
                        tax_high_usd=round(trim.tax_high_usd, 2),
                        tax_per_1k_raised_low=round(per_1k_low, 2),
                        tax_per_1k_raised_high=round(per_1k_high, 2),
                        days_until_lt=trim.days_until_lt,
                        wait_savings_usd=(
                            round(trim.wait_savings_usd, 2)
                            if trim.wait_savings_usd is not None
                            else None
                        ),
                        wash_sale_risk=trim.wash_sale_risk,
                        approximate=view.approximate,
                        notes=tuple(item_notes),
                    )
                )
                if (
                    trim.days_until_lt is not None
                    and 0 < trim.days_until_lt <= wait_window_days
                    and trim.wait_savings_usd is not None
                    and trim.wait_savings_usd > 0.0
                ):
                    tier4.append(
                        TaxLadderItem(
                            ticker=ticker,
                            tier="tier4_wait_for_lt",
                            market_value_usd=round(mv, 2),
                            weight_pct=round(weight_pct, 2),
                            sheltered_mv_usd=round(sheltered_mv, 2),
                            taxable_mv_usd=round(taxable_mv, 2),
                            proposed_trim_usd=round(trim.trim_usd, 2),
                            proposed_trim_rationale=trim.trim_rationale,
                            realized_gain_usd=round(trim.realized_gain_usd, 2),
                            tax_low_usd=round(trim.tax_low_usd, 2),
                            tax_high_usd=round(trim.tax_high_usd, 2),
                            tax_per_1k_raised_low=round(per_1k_low, 2),
                            tax_per_1k_raised_high=round(per_1k_high, 2),
                            days_until_lt=trim.days_until_lt,
                            wait_savings_usd=round(trim.wait_savings_usd, 2),
                            wash_sale_risk=trim.wash_sale_risk,
                            approximate=view.approximate,
                            notes=tuple(item_notes),
                        )
                    )

    tier0.sort(key=lambda item: -item.market_value_usd)
    tier1.sort(key=lambda item: -item.sheltered_mv_usd)
    tier2.sort(key=lambda item: item.realized_gain_usd or 0.0)
    tier3.sort(
        key=lambda item: (
            item.tax_per_1k_raised_low if item.tax_per_1k_raised_low is not None else 1e9,
            item.tax_per_1k_raised_high if item.tax_per_1k_raised_high is not None else 1e9,
            -item.proposed_trim_usd,
        )
    )
    tier4.sort(key=lambda item: -(item.wait_savings_usd or 0.0))

    return TaxFundingLadder(
        available=True,
        total_nav_usd=round(float(portfolio.total_market_value), 2),
        profile_footnote=profile.footnote(),
        tier0_cash=tuple(tier0),
        tier1_sheltered=tuple(tier1),
        tier2_tax_loss=tuple(tier2),
        tier3_low_friction_lt=tuple(tier3),
        tier4_wait_for_lt=tuple(tier4),
        notes=tuple(notes),
    )
