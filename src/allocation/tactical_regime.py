"""Pure tactical market-regime read from local macro series and ETF price proxies.

Covers:
1. Rates, real yields, 2s10s/2s30s slopes, HY credit spreads + 3y percentile,
   VIX term structure (VIX - VIX3M), USD, oil, and gold.
2. Index & held-ETF technical posture (20/50/200d SMAs, MA slopes, 52w drawdown,
   Wilder RSI-14, 20d realized vol + 1y percentile).
3. Factor & sector relative-strength regimes over 1W / 1M / 3M horizons.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from allocation.price_history import load_daily_closes
from macro_store import fetch_series

__all__ = [
    "MacroBackdropSummary",
    "MacroStripPoint",
    "SpreadReturnRow",
    "TacticalRegimeRead",
    "TechnicalReadRow",
    "build_tactical_regime",
    "classify_trend",
    "ma_slope",
    "simple_moving_average",
    "wilder_rsi",
]

TrendState = Literal[
    "uptrend", "pullback_in_uptrend", "uptrend_at_risk", "downtrend", "unavailable"
]
SlopeState = Literal["rising", "flat", "falling", "unavailable"]
CreditRegime = Literal["calm", "widening", "funding_stress", "unavailable"]
VixCurveState = Literal["contango", "inverted", "unavailable"]
FactorRegime = Literal["defensive", "mixed", "risk_on", "unavailable"]

_STRIP_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("us_2y", "US 2Y", "rates", "bps"),
    ("us_10y", "US 10Y", "rates", "bps"),
    ("us_30y", "US 30Y", "rates", "bps"),
    ("tips_10y", "10Y TIPS Real", "rates", "bps"),
    ("hy_oas", "HY OAS", "credit", "bps"),
    ("dxy", "DXY", "fx", "%"),
    ("brent", "Brent", "commodity", "%"),
    ("gold", "Gold", "commodity", "%"),
    ("vix", "VIX", "index", "%"),
    ("vix3m", "VIX3M", "index", "%"),
)

_CORE_TECH_TICKERS: tuple[tuple[str, str], ...] = (
    ("SPY", "S&P 500"),
    ("QQQ", "Nasdaq 100"),
    ("RSP", "S&P Equal Weight"),
    ("IWM", "Russell 2000"),
    ("AVDV", "Intl Small-Cap Value"),
    ("VWO", "Emerging Markets"),
)

_FACTOR_SPREADS: tuple[tuple[str, str, str, str | None], ...] = (
    ("value_vs_growth", "Value vs Growth (VTV - VUG)", "VTV", "VUG"),
    ("equal_vs_cap", "Equal vs Cap Weight (RSP - SPY)", "RSP", "SPY"),
    ("low_vol_vs_mkt", "Low Vol vs Market (USMV - SPY)", "USMV", "SPY"),
    ("quality_vs_mkt", "Quality vs Market (QUAL - SPY)", "QUAL", "SPY"),
    ("momentum_vs_mkt", "Momentum vs Market (MTUM - SPY)", "MTUM", "SPY"),
    ("small_vs_large", "Small vs Large (IWM - SPY)", "IWM", "SPY"),
    ("long_treasury", "Long Treasuries (TLT)", "TLT", None),
    ("high_yield_etf", "High Yield Credit (HYG)", "HYG", None),
    ("t_bills", "0-3M T-Bills (SGOV)", "SGOV", None),
)

_SECTOR_RS: tuple[tuple[str, str, str], ...] = (
    ("staples_rs", "Staples (XLP - SPY)", "XLP"),
    ("utilities_rs", "Utilities (XLU - SPY)", "XLU"),
    ("healthcare_rs", "Health Care (XLV - SPY)", "XLV"),
    ("financials_rs", "Financials (XLF - SPY)", "XLF"),
    ("energy_rs", "Energy (XLE - SPY)", "XLE"),
    ("tech_rs", "Technology (XLK - SPY)", "XLK"),
)


class MacroStripPoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    series_id: str
    label: str
    category: str
    latest_value: float | None = None
    latest_date: str | None = None
    delta_1w: float | None = None
    delta_1m: float | None = None
    delta_3m: float | None = None
    unit_label: str


class MacroBackdropSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strip: tuple[MacroStripPoint, ...] = ()
    slope_2s10s_bps: float | None = None
    slope_2s30s_bps: float | None = None
    breakeven_10y_pct: float | None = None
    vix_term_slope: float | None = None
    vix_curve_state: VixCurveState = "unavailable"
    hy_oas_pct: float | None = None
    hy_oas_percentile_3y: float | None = None
    credit_regime: CreditRegime = "unavailable"
    notes: tuple[str, ...] = ()


class TechnicalReadRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    label: str
    held_weight_pct: float = 0.0
    spot: float | None = None
    as_of: str | None = None
    sma_20: float | None = None
    sma_50: float | None = None
    sma_200: float | None = None
    pct_vs_50d: float | None = None
    pct_vs_200d: float | None = None
    slope_50d: SlopeState = "unavailable"
    slope_200d: SlopeState = "unavailable"
    drawdown_52w_pct: float | None = None
    rsi_14: float | None = None
    realized_vol_20d_pct: float | None = None
    realized_vol_1y_pctl: float | None = None
    trend_state: TrendState = "unavailable"


class SpreadReturnRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    label: str
    long_ticker: str
    short_ticker: str | None = None
    ret_1w_pct: float | None = None
    ret_1m_pct: float | None = None
    ret_3m_pct: float | None = None
    notes: tuple[str, ...] = ()


class TacticalRegimeRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    as_of: str | None = None
    macro_backdrop: MacroBackdropSummary = Field(default_factory=MacroBackdropSummary)
    technical_reads: tuple[TechnicalReadRow, ...] = ()
    factor_spreads: tuple[SpreadReturnRow, ...] = ()
    sector_rs_vs_spy: tuple[SpreadReturnRow, ...] = ()
    factor_regime: FactorRegime = "unavailable"
    regime_summary: str = "Tactical market indicators unavailable."
    notes: tuple[str, ...] = ()


def simple_moving_average(closes: Sequence[float], window: int) -> float | None:
    if window <= 0 or len(closes) < window:
        return None
    return math.fsum(closes[-window:]) / window


def ma_slope(closes: Sequence[float], window: int, lookback: int = 20) -> SlopeState:
    if len(closes) < window + lookback:
        return "unavailable"
    current = simple_moving_average(closes, window)
    prior = simple_moving_average(closes[:-lookback], window)
    if current is None or prior is None or prior <= 0.0:
        return "unavailable"
    pct_change = (current - prior) / prior
    if abs(pct_change) < 0.0025:
        return "flat"
    return "rising" if pct_change > 0.0 else "falling"


def wilder_rsi(closes: Sequence[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    avg_gain = math.fsum(gains[:period]) / period
    avg_loss = math.fsum(losses[:period]) / period
    for g, loss in zip(gains[period:], losses[period:], strict=True):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def classify_trend(
    spot: float | None,
    sma_50: float | None,
    sma_200: float | None,
    slope_200d: SlopeState,
) -> TrendState:
    if spot is None or sma_50 is None or sma_200 is None:
        return "unavailable"
    if spot >= sma_50 and spot >= sma_200 and sma_50 >= sma_200:
        return "uptrend"
    if spot < sma_50 and spot >= sma_200:
        return "pullback_in_uptrend"
    if spot < sma_200 and slope_200d == "rising":
        return "uptrend_at_risk"
    return "downtrend"


def _realized_vol_stats(closes: Sequence[float]) -> tuple[float | None, float | None]:
    if len(closes) < 22:
        return None, None
    log_rets = [
        math.log(closes[i] / closes[i - 1])
        for i in range(1, len(closes))
        if closes[i - 1] > 0.0 and closes[i] > 0.0
    ]
    if len(log_rets) < 20:
        return None, None
    window = 20
    rolling: list[float] = []
    start = max(0, len(log_rets) - 252 - window + 1)
    for idx in range(start + window, len(log_rets) + 1):
        seg = log_rets[idx - window : idx]
        mean_r = math.fsum(seg) / window
        var_r = math.fsum((x - mean_r) ** 2 for x in seg) / (window - 1)
        rolling.append(math.sqrt(var_r) * math.sqrt(252.0) * 100.0)
    if not rolling:
        return None, None
    current_vol = rolling[-1]
    if len(rolling) < 20:
        return current_vol, None
    rank = sum(1 for v in rolling if v <= current_vol) / len(rolling) * 100.0
    return current_vol, rank


def _series_delta(
    points_newest_first: Sequence[tuple[date, float]],
    *,
    cal_days: int,
    unit_label: str,
) -> float | None:
    if len(points_newest_first) < 2:
        return None
    latest_d, latest_v = points_newest_first[0]
    cutoff = latest_d - timedelta(days=cal_days)
    base = next((pt for pt in points_newest_first if pt[0] <= cutoff), None)
    if base is None:
        return None
    _, base_v = base
    if unit_label == "bps":
        return (latest_v - base_v) * 100.0
    if base_v <= 0.0:
        return None
    return (latest_v / base_v - 1.0) * 100.0


def _build_macro_backdrop(db_path: Path | None) -> MacroBackdropSummary:
    if db_path is None or not db_path.is_file():
        return MacroBackdropSummary(notes=("explicit DB unavailable for macro series",))

    strip: list[MacroStripPoint] = []
    latest_vals: dict[str, float] = {}
    hy_history: list[float] = []
    missing: list[str] = []

    for series_id, label, category, unit_label in _STRIP_SPECS:
        pts = fetch_series(series_id=series_id, lookback_days=1100, db_path=db_path)
        if not pts:
            missing.append(series_id)
            strip.append(
                MacroStripPoint(
                    series_id=series_id,
                    label=label,
                    category=category,
                    unit_label=unit_label,
                )
            )
            continue
        pairs = [(p.rate_date, p.value) for p in pts]
        latest_d, latest_v = pairs[0]
        latest_vals[series_id] = latest_v
        if series_id == "hy_oas":
            hy_history = [v for _, v in pairs]
        strip.append(
            MacroStripPoint(
                series_id=series_id,
                label=label,
                category=category,
                latest_value=round(latest_v, 3),
                latest_date=latest_d.isoformat(),
                delta_1w=_round_opt(_series_delta(pairs, cal_days=7, unit_label=unit_label), 1),
                delta_1m=_round_opt(_series_delta(pairs, cal_days=30, unit_label=unit_label), 1),
                delta_3m=_round_opt(_series_delta(pairs, cal_days=90, unit_label=unit_label), 1),
                unit_label=unit_label,
            )
        )

    us_2y = latest_vals.get("us_2y")
    us_10y = latest_vals.get("us_10y")
    us_30y = latest_vals.get("us_30y")
    tips_10y = latest_vals.get("tips_10y")
    vix = latest_vals.get("vix")
    vix3m = latest_vals.get("vix3m")
    hy_oas = latest_vals.get("hy_oas")

    slope_2s10s = (
        round((us_10y - us_2y) * 100.0, 1) if (us_10y is not None and us_2y is not None) else None
    )
    slope_2s30s = (
        round((us_30y - us_2y) * 100.0, 1) if (us_30y is not None and us_2y is not None) else None
    )
    breakeven_10y = (
        round(us_10y - tips_10y, 2) if (us_10y is not None and tips_10y is not None) else None
    )
    vix_slope = round(vix - vix3m, 2) if (vix is not None and vix3m is not None) else None
    vix_state: VixCurveState = (
        "unavailable" if vix_slope is None else ("inverted" if vix_slope > 0.0 else "contango")
    )

    hy_pctl: float | None = None
    if hy_oas is not None and len(hy_history) >= 20:
        hy_pctl = round(sum(1 for v in hy_history if v <= hy_oas) / len(hy_history) * 100.0, 1)
    credit_regime: CreditRegime = (
        "unavailable"
        if hy_oas is None
        else ("funding_stress" if hy_oas >= 4.00 else "widening" if hy_oas >= 3.25 else "calm")
    )

    notes: list[str] = []
    if missing:
        notes.append("missing macro series: " + ", ".join(missing))

    return MacroBackdropSummary(
        strip=tuple(strip),
        slope_2s10s_bps=slope_2s10s,
        slope_2s30s_bps=slope_2s30s,
        breakeven_10y_pct=breakeven_10y,
        vix_term_slope=vix_slope,
        vix_curve_state=vix_state,
        hy_oas_pct=round(hy_oas, 2) if hy_oas is not None else None,
        hy_oas_percentile_3y=hy_pctl,
        credit_regime=credit_regime,
        notes=tuple(notes),
    )


def _round_opt(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None and math.isfinite(value) else None


def _build_technical_row(
    ticker: str,
    label: str,
    closes_with_dates: Sequence[tuple[date, float]],
    *,
    held_weight_pct: float,
) -> TechnicalReadRow:
    if not closes_with_dates:
        return TechnicalReadRow(ticker=ticker, label=label, held_weight_pct=held_weight_pct)
    dates = [d for d, _ in closes_with_dates]
    closes = [v for _, v in closes_with_dates]
    spot = closes[-1]
    s20 = simple_moving_average(closes, 20)
    s50 = simple_moving_average(closes, 50)
    s200 = simple_moving_average(closes, 200)
    slope50 = ma_slope(closes, 50)
    slope200 = ma_slope(closes, 200)
    trailing_52w = closes[-252:] if len(closes) >= 2 else closes
    high_52w = max(trailing_52w) if trailing_52w else None
    dd_52w = ((spot / high_52w - 1.0) * 100.0) if (high_52w and high_52w > 0.0) else None
    rsi = wilder_rsi(closes, 14)
    rvol, rvol_pctl = _realized_vol_stats(closes)
    return TechnicalReadRow(
        ticker=ticker,
        label=label,
        held_weight_pct=round(held_weight_pct, 2),
        spot=round(spot, 2),
        as_of=dates[-1].isoformat(),
        sma_20=_round_opt(s20, 2),
        sma_50=_round_opt(s50, 2),
        sma_200=_round_opt(s200, 2),
        pct_vs_50d=_round_opt((spot / s50 - 1.0) * 100.0 if s50 else None, 2),
        pct_vs_200d=_round_opt((spot / s200 - 1.0) * 100.0 if s200 else None, 2),
        slope_50d=slope50,
        slope_200d=slope200,
        drawdown_52w_pct=_round_opt(dd_52w, 2),
        rsi_14=_round_opt(rsi, 1),
        realized_vol_20d_pct=_round_opt(rvol, 1),
        realized_vol_1y_pctl=_round_opt(rvol_pctl, 0),
        trend_state=classify_trend(spot, s50, s200, slope200),
    )


def _trailing_return_pct(closes: Sequence[tuple[date, float]], trading_days: int) -> float | None:
    if len(closes) <= trading_days:
        return None
    end_v = closes[-1][1]
    start_v = closes[-1 - trading_days][1]
    if start_v <= 0.0:
        return None
    return (end_v / start_v - 1.0) * 100.0


def _aligned_spread_pct(
    long_series: Sequence[tuple[date, float]],
    short_series: Sequence[tuple[date, float]] | None,
    trading_days: int,
) -> float | None:
    if short_series is None:
        return _trailing_return_pct(long_series, trading_days)
    long_map = dict(long_series)
    short_map = dict(short_series)
    common = sorted(long_map.keys() & short_map.keys())
    if len(common) <= trading_days:
        return None
    end_d = common[-1]
    start_d = common[-1 - trading_days]
    if long_map[start_d] <= 0.0 or short_map[start_d] <= 0.0:
        return None
    r_long = (long_map[end_d] / long_map[start_d] - 1.0) * 100.0
    r_short = (short_map[end_d] / short_map[start_d] - 1.0) * 100.0
    return r_long - r_short


def _build_spread_rows(
    specs: Sequence[tuple[str, str, str, str | None]],
    series_cache: Mapping[str, list[tuple[date, float]]],
) -> tuple[SpreadReturnRow, ...]:
    rows: list[SpreadReturnRow] = []
    for key, label, long_t, short_t in specs:
        long_s = series_cache.get(long_t, [])
        short_s = series_cache.get(short_t, []) if short_t else None
        notes: list[str] = []
        if not long_s:
            notes.append(f"missing {long_t} daily closes")
        if short_t and not short_s:
            notes.append(f"missing {short_t} daily closes")
        rows.append(
            SpreadReturnRow(
                key=key,
                label=label,
                long_ticker=long_t,
                short_ticker=short_t,
                ret_1w_pct=_round_opt(_aligned_spread_pct(long_s, short_s, 5), 2)
                if not notes
                else None,
                ret_1m_pct=_round_opt(_aligned_spread_pct(long_s, short_s, 21), 2)
                if not notes
                else None,
                ret_3m_pct=_round_opt(_aligned_spread_pct(long_s, short_s, 63), 2)
                if not notes
                else None,
                notes=tuple(notes),
            )
        )
    return tuple(rows)


def _classify_factor_regime(
    factor_spreads: Sequence[SpreadReturnRow],
    sector_rs: Sequence[SpreadReturnRow],
) -> tuple[FactorRegime, str]:
    by_key = {row.key: row for row in [*factor_spreads, *sector_rs]}
    defensive_keys = ("value_vs_growth", "low_vol_vs_mkt", "staples_rs")
    def_both = [
        k
        for k in defensive_keys
        if (r := by_key.get(k)) is not None
        and r.ret_1m_pct is not None
        and r.ret_3m_pct is not None
        and r.ret_1m_pct > 0.0
        and r.ret_3m_pct > 0.0
    ]
    mom = by_key.get("momentum_vs_mkt")
    tech = by_key.get("tech_rs")
    available_count = sum(1 for r in by_key.values() if r.ret_1m_pct is not None)
    if available_count == 0:
        return "unavailable", "Factor/sector proxy closes unavailable; run fetch_factor_proxies.py."
    if len(def_both) >= 2 and (
        mom is None or (mom.ret_1m_pct is not None and mom.ret_1m_pct < 0.0)
    ):
        return (
            "defensive",
            f"Defensive factor regime ({', '.join(def_both)} positive over 1M & 3M; momentum lagging).",
        )
    if (
        mom is not None
        and mom.ret_1m_pct is not None
        and mom.ret_3m_pct is not None
        and mom.ret_1m_pct > 0.0
        and mom.ret_3m_pct > 0.0
        and tech is not None
        and tech.ret_1m_pct is not None
        and tech.ret_1m_pct > 0.0
    ):
        return (
            "risk_on",
            "Risk-on / growth-led regime (momentum and technology leading over 1M & 3M).",
        )
    return "mixed", "Mixed factor regime (rotational / non-uniform leadership across 1M & 3M)."


def build_tactical_regime(
    repo_root: Path,
    db_path: Path | None,
    weights: Mapping[str, float] | None = None,
) -> TacticalRegimeRead:
    """Assemble the complete tactical market-regime read from local caches and DB."""
    upper_weights = {t.upper(): float(w) for t, w in (weights or {}).items() if w > 0.0}
    macro_backdrop = _build_macro_backdrop(db_path)

    needed_tickers: set[str] = {t for t, _ in _CORE_TECH_TICKERS}
    for _, _, long_t, short_t in _FACTOR_SPREADS:
        needed_tickers.add(long_t)
        if short_t:
            needed_tickers.add(short_t)
    for _, _, sec_t in _SECTOR_RS:
        needed_tickers.add(sec_t)
    # Also include held non-cash ETFs not in the core benchmark list.
    for t in upper_weights:
        if t not in {"USD", "CASH", "CURRENCY", "CUR:USD", "SGOV", "FDRXX"}:
            needed_tickers.add(t)

    series_cache: dict[str, list[tuple[date, float]]] = {
        t: load_daily_closes(t, repo_root) for t in sorted(needed_tickers)
    }

    tech_specs = list(_CORE_TECH_TICKERS)
    core_set = {t for t, _ in _CORE_TECH_TICKERS}
    for t in sorted(upper_weights):
        if t in core_set or t in {"USD", "CASH", "CURRENCY", "CUR:USD", "SGOV", "FDRXX"}:
            continue
        # Include held tickers that come from factor_proxies (ETFs) in the technical table.
        if (repo_root / "data" / "factor_proxies" / f"{t}.json").is_file():
            tech_specs.append((t, t))

    technical_reads = tuple(
        _build_technical_row(
            t,
            label,
            series_cache.get(t, []),
            held_weight_pct=upper_weights.get(t, 0.0) * 100.0,
        )
        for t, label in tech_specs
    )

    factor_spreads = _build_spread_rows(_FACTOR_SPREADS, series_cache)
    sector_specs = tuple((key, label, sec_t, "SPY") for key, label, sec_t in _SECTOR_RS)
    sector_rs = _build_spread_rows(sector_specs, series_cache)
    factor_regime, regime_summary = _classify_factor_regime(factor_spreads, sector_rs)

    dates = [r.as_of for r in technical_reads if r.as_of is not None] + [
        p.latest_date for p in macro_backdrop.strip if p.latest_date is not None
    ]
    as_of = max(dates) if dates else None

    notes: list[str] = [*macro_backdrop.notes]
    missing_tech = [r.ticker for r in technical_reads if r.spot is None]
    if missing_tech:
        notes.append("missing technical close history: " + ", ".join(missing_tech))

    return TacticalRegimeRead(
        as_of=as_of,
        macro_backdrop=macro_backdrop,
        technical_reads=technical_reads,
        factor_spreads=factor_spreads,
        sector_rs_vs_spy=sector_rs,
        factor_regime=factor_regime,
        regime_summary=regime_summary,
        notes=tuple(dict.fromkeys(notes)),
    )
