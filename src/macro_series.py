"""Macro-series registry — 18 macro slugs for scenarios and tactical regime.

Each entry declares default provider metadata in preference order. The macro job
calls timeout-bounded FRED public CSV and Yahoo Finance candidates by default.
The New York Fed EFFR adapter is dormant and must be injected explicitly by an
isolated caller. FMP entries remain declarative metadata for future admission
through the shared FMP circuit/budget/recovery service;
``execution/fetch_macro_series.py`` never calls them directly. A series without
a fresh or explicitly cached-degraded observation is unavailable and prevents the
scheduled sensitivity recompute.

Provider config shape:
    {
      "kind":         "yfinance" | "fmp_*",
      "path":         "<endpoint path, relative to FMP_BASE>",
      "params":       {dict of query string params},
      "row_field":    optional jq-style path inside the response to the list,
      "date_key":     name of the date column in each row (default "date"),
      "value_key":    name of the value column in each row (default "close"),
      "source":       label persisted in macro_series.source (default "FMP")
    }

All declared FMP providers use `/stable`; legacy `/api/v3` fallbacks remain
retired. These entries are not authorization to issue a request. Add or enable
an FMP macro source only through the shared recovery service, which owns circuit
state, provider-call budgets, and durable backlog/receipts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _empty_params() -> dict[str, str]:
    return {}


@dataclass(slots=True, frozen=True)
class ProviderSpec:
    """One declared provider candidate for a series.

    ``kind="yfinance"`` (2026-07-19 review) is the free non-FMP provider: the
    daily FMP fetch had been 429ing on ALL 12 series for weeks ("populated": 0
    logged daily) while betas silently recomputed off frozen series — and five
    series (usd_brl among them, the single most thesis-relevant factor for a
    MELI+NU book) had ZERO rows ever. For yfinance providers ``path`` is the
    Yahoo symbol and ``scale`` multiplies each close (e.g. ^TNX quotes yield
    × 10, so scale=0.1 lands the series in percent like the FMP feed did).
    FMP kinds are inactive metadata until shared-recovery admission; registry
    order never bypasses that boundary.
    """

    kind: str
    path: str
    params: dict[str, str] = field(default_factory=_empty_params)
    row_field: str | None = None
    date_key: str = "date"
    value_key: str = "close"
    source: str = "FMP"
    scale: float = 1.0
    invert: bool = False


class MacroObservation(BaseModel):
    """One provider-neutral, provenance-complete macro observation."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    series_id: str = Field(min_length=1)
    effective_date: date
    observed_at: datetime
    value: float = Field(gt=0)
    units: str = Field(min_length=1)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    source: str = Field(min_length=1)

    @field_validator("value", mode="before")
    @classmethod
    def _exact_finite_value(cls, value: object) -> float:
        if type(value) not in {int, float}:
            raise ValueError("macro value must be a number")
        parsed = float(cast("int | float", value))
        if not math.isfinite(parsed) or parsed <= 0:
            raise ValueError("macro value must be finite and positive")
        return parsed

    @field_validator("observed_at")
    @classmethod
    def _aware_observed_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("macro observed_at must be timezone-aware")
        return value.astimezone(UTC)


def _yf(symbol: str, *, scale: float = 1.0) -> ProviderSpec:
    """Build the timeout-bounded Yahoo candidate used by the macro job."""
    return ProviderSpec(kind="yfinance", path=symbol, source="yfinance", scale=scale)


def _fred(series_code: str, *, invert: bool = False) -> ProviderSpec:
    """Build the timeout-bounded FRED public CSV candidate used by the macro job."""
    return ProviderSpec(kind="fred_csv", path=series_code, source="fred", invert=invert)


@dataclass(slots=True, frozen=True)
class SeriesSpec:
    """One macro series and its declarative provider metadata."""

    series_id: str
    display: str
    units: str  # e.g. "pct", "level", "fx_rate", "usd_per_bbl"
    category: str  # "rates" | "fx" | "commodity" | "index"
    providers: tuple[ProviderSpec, ...]


# ---------------------------------------------------------------------------
# Registry — 12 series mandated by the spec
# ---------------------------------------------------------------------------

# Notes on endpoint choices:
#   - Rates: FMP exposes treasury yields at /stable/treasury-rates. Effective
#     fed funds is declarative FMP economic-indicator metadata only. Treasury
#     maturities are not economic substitutes for the effective fed-funds rate.
#   - FX: USDxxx pairs flow through FMP's historical-price-eod feed which
#     accepts a symbol like "USDBRL" and returns OHLC. The `close` field
#     is the daily fix.
#   - Commodities: Brent (BZUSD), Copper (HGUSD), Gold (GCUSD) on FMP's
#     stable commodities feed. Premium-only on some accounts; the
#     index-quote endpoint can serve as a free fallback.
#   - Indices: ^SOX (Philadelphia Semi) and ^VIX trade via FMP's historical
#     stock price endpoint — symbols carry the caret prefix. NOTE (2026-06-01
#     stable probe): ^VIX resolves on /stable, but ^SOX returns 402 "Premium
#     Query Parameter" on /stable AND its /api/v3 feed is a dead Legacy Endpoint
#     (403), so the `sox` series has no working FMP source on the current
#     subscription and fail-softs (logged + skipped) until the tier includes it.


REGISTRY: dict[str, SeriesSpec] = {
    "fed_funds": SeriesSpec(
        series_id="fed_funds",
        display="Effective Federal Funds Rate",
        units="pct",
        category="rates",
        providers=(
            ProviderSpec(
                kind="fmp_economic",
                path="economic-indicators",
                params={"name": "federalFunds"},
                value_key="value",
            ),
        ),
    ),
    "us_2y": SeriesSpec(
        series_id="us_2y",
        display="US 2-Year Treasury Yield",
        units="pct",
        category="rates",
        providers=(_fred("DGS2"),),
    ),
    "us_10y": SeriesSpec(
        series_id="us_10y",
        display="US 10-Year Treasury Yield",
        units="pct",
        category="rates",
        providers=(
            _fred("DGS10"),
            _yf("^TNX", scale=0.1),  # CBOE 10y-yield index quotes yield x 10
            ProviderSpec(
                kind="fmp_treasury",
                path="treasury-rates",
                params={},
                value_key="year10",
            ),
        ),
    ),
    "us_30y": SeriesSpec(
        series_id="us_30y",
        display="US 30-Year Treasury Yield",
        units="pct",
        category="rates",
        providers=(
            _fred("DGS30"),
            _yf("^TYX", scale=0.1),  # CBOE 30y-yield index quotes yield x 10
        ),
    ),
    "tips_10y": SeriesSpec(
        series_id="tips_10y",
        display="US 10-Year TIPS Real Yield",
        units="pct",
        category="rates",
        providers=(_fred("DFII10"),),
    ),
    "hy_oas": SeriesSpec(
        series_id="hy_oas",
        display="ICE BofA US High Yield OAS",
        units="pct",
        category="credit",
        providers=(_fred("BAMLH0A0HYM2"),),
    ),
    "vix": SeriesSpec(
        series_id="vix",
        display="CBOE Volatility Index",
        units="level",
        category="index",
        providers=(
            _fred("VIXCLS"),
            _yf("^VIX"),
            ProviderSpec(
                kind="fmp_historical",
                path="historical-price-eod/full",
                params={"symbol": "^VIX"},
            ),
        ),
    ),
    "vix3m": SeriesSpec(
        series_id="vix3m",
        display="CBOE 3-Month Volatility Index",
        units="level",
        category="index",
        providers=(_yf("^VIX3M"),),
    ),
    "dxy": SeriesSpec(
        series_id="dxy",
        display="US Dollar Index (DXY)",
        units="level",
        category="fx",
        providers=(_yf("DX-Y.NYB"),),
    ),
    "usd_brl": SeriesSpec(
        series_id="usd_brl",
        display="USD / BRL exchange rate",
        units="fx_rate",
        category="fx",
        providers=(
            _fred("DEXBZUS"),
            _yf("BRL=X"),  # yf "<CCY>=X" = CCY per USD, matching USDBRL
            ProviderSpec(
                kind="fmp_fx",
                path="historical-price-eod/full",
                params={"symbol": "USDBRL"},
            ),
        ),
    ),
    "usd_inr": SeriesSpec(
        series_id="usd_inr",
        display="USD / INR exchange rate",
        units="fx_rate",
        category="fx",
        providers=(
            _fred("DEXINUS"),
            _yf("INR=X"),
            ProviderSpec(
                kind="fmp_fx",
                path="historical-price-eod/full",
                params={"symbol": "USDINR"},
            ),
        ),
    ),
    "usd_eur": SeriesSpec(
        series_id="usd_eur",
        display="USD / EUR exchange rate",
        units="fx_rate",
        category="fx",
        providers=(
            _fred("DEXUSEU", invert=True),
            _yf("EUR=X"),
            ProviderSpec(
                kind="fmp_fx",
                path="historical-price-eod/full",
                params={"symbol": "USDEUR"},
            ),
        ),
    ),
    "usd_cad": SeriesSpec(
        series_id="usd_cad",
        display="USD / CAD exchange rate",
        units="fx_rate",
        category="fx",
        providers=(
            _fred("DEXCAUS"),
            _yf("CAD=X"),
            ProviderSpec(
                kind="fmp_fx",
                path="historical-price-eod/full",
                params={"symbol": "USDCAD"},
            ),
        ),
    ),
    "usd_twd": SeriesSpec(
        series_id="usd_twd",
        display="USD / TWD exchange rate",
        units="fx_rate",
        category="fx",
        providers=(
            _fred("DEXTAUS"),
            _yf("TWD=X"),
            ProviderSpec(
                kind="fmp_fx",
                path="historical-price-eod/full",
                params={"symbol": "USDTWD"},
            ),
        ),
    ),
    "brent": SeriesSpec(
        series_id="brent",
        display="Brent Crude (USD/bbl)",
        units="usd_per_bbl",
        category="commodity",
        providers=(
            _fred("DCOILBRENTEU"),
            _yf("BZ=F"),
            ProviderSpec(
                kind="fmp_historical",
                path="historical-price-eod/full",
                params={"symbol": "BZUSD"},
            ),
        ),
    ),
    "copper": SeriesSpec(
        series_id="copper",
        display="Copper futures (USD/lb)",
        units="usd_per_lb",
        category="commodity",
        providers=(
            _yf("HG=F"),
            ProviderSpec(
                kind="fmp_historical",
                path="historical-price-eod/full",
                params={"symbol": "HGUSD"},
            ),
        ),
    ),
    "gold": SeriesSpec(
        series_id="gold",
        display="Gold (USD/oz)",
        units="usd_per_oz",
        category="commodity",
        providers=(
            _yf("GC=F"),
            ProviderSpec(
                kind="fmp_historical",
                path="historical-price-eod/full",
                params={"symbol": "GCUSD"},
            ),
        ),
    ),
    "sox": SeriesSpec(
        series_id="sox",
        display="Philadelphia Semiconductor Index",
        units="level",
        category="index",
        providers=(
            _yf("^SOX"),  # no working FMP source on the current tier (402/403)
            ProviderSpec(
                kind="fmp_historical",
                path="historical-price-eod/full",
                params={"symbol": "^SOX"},
            ),
        ),
    ),
}


def all_series_ids() -> list[str]:
    """Series ids in registry order."""
    return list(REGISTRY.keys())


def get(series_id: str) -> SeriesSpec | None:
    return REGISTRY.get(series_id)


def by_category(category: str) -> list[SeriesSpec]:
    return [s for s in REGISTRY.values() if s.category == category]
