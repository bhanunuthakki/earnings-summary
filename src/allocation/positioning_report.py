"""Canonical headless Portfolio Positioning & Risk report builder.

Composes five orthogonal analytical dimensions across the FULL book (active
equities + passive ETFs + cash):
1. Economic engines (business-factor taxonomy, ETF look-throughs, correlation
   clusters, and qualitative common-drawdown regimes)
2. Economic revenue geography & currency (disclosed active revenue mixes plus
   distinct ETF basket country weights — never country-of-HQ)
3. Monetary, fiscal, credit & FX macro shock positioning (full-book scenarios)
4. Valuation & margin-of-safety spread (cash vs passive sleeves vs active DCF)
5. Drawdown, volatility, fat-tail risk, tactical market regime & tax-friction
   funding ladder
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from advisor.position_tax import build_position_tax_view, load_tax_profile
from advisor.tax_ladder import TaxFundingLadder, build_tax_funding_ladder
from allocation.book_risk import build_book_risk
from allocation.concentration import TRIM_ASSESSMENT_THRESHOLD_PCT, classify_zone
from allocation.crisis_lab import (
    CrisisReplayResult,
    DownDayCorrelationRead,
    FailureClusterRow,
    ForwardStressRow,
    build_crisis_replays,
    build_down_day_correlation,
    build_failure_mode_clusters,
    build_forward_stress_matrix,
)
from allocation.exposure import BookExposure, book_exposure, currency_exposure
from allocation.index_valuation import ValuationMosComparison, build_valuation_comparison
from allocation.model import MACRO_BETA_LOOKBACK, MACRO_MIN_N_OBS, MACRO_MIN_R_SQUARED
from allocation.tactical_regime import TacticalRegimeRead, build_tactical_regime
from compute import valuation_basis
from compute.thesis_evaluation_episodes import EpisodeStoreError, episode_history_source
from dcf.latest import latest_dcf_rows
from dcf.scenario_reward import scenario_reward
from etf_overlap import compute_lookthrough_overlap
from identity import DEFAULT_USER_ID
from instrument_store import get_etf_holdings, get_instrument_kind
from integrations.portfolio_allocation import PortfolioAllocationProjection
from integrations.portfolio_tracker_client import (
    LivePortfolio,
    LiveTransaction,
    PortfolioAnalytics,
)
from macro_scenarios import SCENARIOS
from macro_store import (
    RATE_SERIES_IDS,
    SENSITIVITY_METRIC_VERSION,
    Sensitivity,
    fetch_sensitivities,
    rate_shock_log_return,
)
from pipeline.work_os_briefs import latest_brief_urls_for_tickers
from portfolio_correlation import build_holdings_correlation_from_disk
from portfolio_montecarlo import EVENT_SCENARIOS, build_book_monte_carlo, build_event_stress
from portfolio_risk import compute_drawdown, factor_exposure_rollup
from portfolio_style_factors import build_style_rollup_from_disk
from portfolio_weights import read_materialized_weight_snapshot, weights_from_portfolio
from research.qualitative_stress import read_common_drawdown
from risk_factors import book_factor_vector
from sources.earnings_calendar import next_earnings_date
from sqlite_runtime import SQLiteConnectionRole, connect_sqlite
from user_state.sizing import list_intents

__all__ = [
    "BenchCandidateItem",
    "CorrelationClusterItem",
    "CoverageSummary",
    "DataReceipt",
    "DrawdownTailSummary",
    "EconomicEnginesSection",
    "EffectiveExposureItem",
    "EtfCountryRow",
    "EventStressRow",
    "HoldingTriageRow",
    "LookThroughOverlapRow",
    "MacroShockImpactRow",
    "MacroShockScenarioRow",
    "MacroShocksSection",
    "PortfolioPositioningReport",
    "QualitativeRegimeRow",
    "ReconciliationNote",
    "RevenueGeographySection",
    "RiskContributionRow",
    "SleeveBreakdown",
    "StressScenarioSummaryRow",
    "StyleLoadingRow",
    "TaxFrictionRow",
    "TaxReadinessSummary",
    "TriageActionItem",
    "build_portfolio_positioning_report",
]

_CASH_TICKERS = frozenset({"USD", "CASH", "CURRENCY", "CUR:USD", "SGOV", "FDRXX"})
_KNOWN_ETF_TICKERS = frozenset(
    {
        "SPY",
        "QQQ",
        "VTI",
        "VOO",
        "RSP",
        "IWM",
        "AVDV",
        "AVDE",
        "AVUV",
        "VWO",
        "FLKR",
        "VDE",
        "VTV",
        "VUG",
        "MTUM",
        "QUAL",
        "USMV",
        "TLT",
        "HYG",
        "XLP",
        "XLU",
        "XLK",
        "XLV",
        "XLE",
        "XLF",
    }
)


class CoverageSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    weights_source: str
    weights_as_of: str | None = None
    holdings_count: int = 0
    non_cash_weight_pct: float = 0.0
    cash_weight_pct: float = 0.0
    live_tracker_available: bool = False


class SleeveBreakdown(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    active_equity_pct: float = 0.0
    passive_etf_pct: float = 0.0
    cash_pct: float = 0.0
    unclassified_pct: float = 0.0
    active_tickers: tuple[str, ...] = ()
    passive_tickers: tuple[str, ...] = ()
    cash_tickers: tuple[str, ...] = ()
    unclassified_tickers: tuple[str, ...] = ()


class BusinessFactorRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    factor: str
    book_weight_pct: float
    top_contributors: tuple[tuple[str, float], ...] = ()


class CorrelationClusterItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tickers: tuple[str, ...]
    combined_weight_pct: float
    avg_corr: float
    min_corr: float


class QualitativeRegimeRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    regime_id: str
    regime_name: str
    rating: str
    raw_score: float
    coverage_pct: float
    availability: str


class EconomicEnginesSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    factor_availability: str = "unavailable"
    factor_coverage_pct: float = 0.0
    business_factors: tuple[BusinessFactorRow, ...] = ()
    avg_pairwise_corr: float | None = None
    correlation_clusters: tuple[CorrelationClusterItem, ...] = ()
    qualitative_regimes: tuple[QualitativeRegimeRow, ...] = ()
    notes: tuple[str, ...] = ()


class EtfCountryRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    held_weight_pct: float
    as_of_date: str | None = None
    covered_basket_pct: float = 0.0
    top_countries: tuple[tuple[str, float], ...] = ()
    notes: tuple[str, ...] = ()


class RevenueGeographySection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    active_revenue_shares_pct: dict[str, float] = Field(default_factory=dict)
    active_currency_shares_pct: dict[str, float] = Field(default_factory=dict)
    active_unattributed_weight_pct: float = 0.0
    active_unattributed_reasons: dict[str, str] = Field(default_factory=dict)
    etf_country_baskets: tuple[EtfCountryRow, ...] = ()
    notes: tuple[str, ...] = ()


class MacroShockImpactRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    weight_pct: float
    implied_return_pct: float
    book_contribution_pct: float
    shock_details: tuple[str, ...] = ()


class MacroShockScenarioRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario_id: str
    title: str
    description: str
    historical_analog: str
    book_impact_pct: float | None = None
    modeled_weight_pct: float = 0.0
    top_detractors: tuple[MacroShockImpactRow, ...] = ()
    top_offsets: tuple[MacroShockImpactRow, ...] = ()
    notes: tuple[str, ...] = ()


class MacroShocksSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenarios: tuple[MacroShockScenarioRow, ...] = ()
    missing_sensitivity_tickers: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


class RiskContributionRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    weight_pct: float
    risk_share_pct: float
    marginal_vol_pct: float
    corr_to_book: float


class StyleLoadingRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    label: str
    spread_label: str
    book_beta: float | None = None
    names_priced: int = 0


class EventStressRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario_id: str
    title: str
    book_return_pct: float
    modeled_weight_pct: float
    notes: tuple[str, ...] = ()


class DrawdownTailSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    realized_current_dd_pct: float | None = None
    realized_max_dd_pct: float | None = None
    realized_peak_date: str | None = None
    realized_trough_date: str | None = None
    realized_days_to_recovery: int | None = None
    tracker_spy_beta: float | None = None
    tracker_qqq_beta: float | None = None
    tracker_growth_tilt: float | None = None
    tracker_rate_beta_10y: float | None = None
    shrunk_book_vol_pct: float | None = None
    cov_obs: int | None = None
    shrinkage_delta: float | None = None
    mc_modeled_weight_pct: float = 0.0
    mc_normal_5th_pct: float | None = None
    mc_normal_prob_below: dict[str, float] = Field(default_factory=dict)
    mc_student_t_5th_pct: float | None = None
    mc_student_t_1st_pct: float | None = None
    mc_student_t_prob_below: dict[str, float] = Field(default_factory=dict)
    risk_contributions: tuple[RiskContributionRow, ...] = ()
    style_loadings: tuple[StyleLoadingRow, ...] = ()
    event_stresses: tuple[EventStressRow, ...] = ()
    notes: tuple[str, ...] = ()


class ReconciliationNote(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    available: bool = False
    is_reconciled: bool = False
    position_total_usd: float | None = None
    covered_calls_count: int = 0
    covered_call_summaries: tuple[str, ...] = ()
    unclassified_positions: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


class DataReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    section: str
    status: Literal["ok", "partial", "stale", "unavailable"]
    detail: str


class LookThroughOverlapRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    etf_ticker: str
    held_weight_pct: float
    observed_overlap_pct: float
    holdings_count: int = 0
    as_of: str | None = None
    source: str | None = None
    top_shared: tuple[tuple[str, float, float], ...] = ()


class EffectiveExposureItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    direct_weight_pct: float
    indirect_etf_pct: float
    total_lookthrough_pct: float
    etf_sources: tuple[tuple[str, float], ...] = ()


class StressScenarioSummaryRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario_id: str
    name: str
    provenance_kind: Literal["structural_assumption", "empirical_macro_beta"]
    book_impact_pct: float
    stabilizer_offset_pct: float = 0.0
    is_blind_spot: bool = False
    dominant_hit: str = ""
    historical_analog: str = ""
    modeled_weight_pct: float = 0.0


class HoldingTriageRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    sleeve: Literal["active", "passive", "cash"]
    weight_pct: float
    lookthrough_weight_pct: float
    risk_share_pct: float | None = None
    multiple_name: str | None = None
    current_multiple: float | None = None
    hist_percentile_pct: float | None = None
    dcf_base_upside_pct: float | None = None
    dcf_sanity_flagged: bool = False
    priced_in_summary: str | None = None
    thesis_verdict: Literal["OK", "WARN", "BREACH", "UNSCORED"] = "UNSCORED"
    breached_rules_count: int = 0
    soft_warnings_count: int = 0
    target_weight_pct: float | None = None
    sizing_gap_pp: float | None = None
    concentration_zone: str = "ordinary"
    catalyst_days_away: int | None = None
    catalyst_label: str | None = None
    attention_reasons: tuple[str, ...] = ()
    brief_url: str | None = None
    dcf_url: str | None = None


TaxVerificationStatus = Literal[
    "tier0_cash",
    "sheltered_only",
    "tax_loss",
    "exact_fifo",
    "approx_basis_band",
    "tax_unverified",
]


class TaxFrictionRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    sleeve: Literal["active", "passive", "cash"]
    weight_pct: float
    tax_status: TaxVerificationStatus
    sheltered_share_pct: float | None = None
    tax_per_1k_low: float | None = None
    tax_per_1k_high: float | None = None
    hurdle_bps_low: float | None = None
    hurdle_bps_high: float | None = None
    days_until_lt: int | None = None
    wash_sale_risk: bool = False
    note: str = ""


class TaxReadinessSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    available: bool = False
    zero_tax_dry_powder_pct: float = 0.0
    cash_pct: float = 0.0
    sheltered_pct: float = 0.0
    tax_loss_pct: float = 0.0
    exact_fifo_pct: float = 0.0
    approx_band_pct: float = 0.0
    unverified_pct: float = 0.0
    profile_footnote: str = ""
    rows: tuple[TaxFrictionRow, ...] = ()


class BenchCandidateItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    list_type: str = "evaluation"
    dcf_expected_upside_pct: float
    dcf_bear_pct: float | None = None
    dcf_bull_pct: float | None = None
    valuation_date: str | None = None


class TriageActionItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: Literal["bad", "warn", "ok"]
    category: str
    headline: str
    detail: str


class PortfolioPositioningReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["portfolio-positioning-report/v1"] = "portfolio-positioning-report/v1"
    as_of: str
    generated_at: str
    coverage: CoverageSummary
    sleeves: SleeveBreakdown
    economic_engines: EconomicEnginesSection
    revenue_geography: RevenueGeographySection
    macro_shocks: MacroShocksSection
    valuation_mos: ValuationMosComparison
    drawdown_risk: DrawdownTailSummary
    tactical_regime: TacticalRegimeRead
    tax_ladder: TaxFundingLadder
    reconciliation: ReconciliationNote
    crisis_replays: tuple[CrisisReplayResult, ...] = ()
    down_day_corr: DownDayCorrelationRead = Field(
        default_factory=lambda: DownDayCorrelationRead(available=False, reason="not computed")
    )
    failure_clusters: tuple[FailureClusterRow, ...] = ()
    forward_stresses: tuple[ForwardStressRow, ...] = ()
    lookthrough_overlaps: tuple[LookThroughOverlapRow, ...] = ()
    effective_exposures: tuple[EffectiveExposureItem, ...] = ()
    hybrid_stresses: tuple[StressScenarioSummaryRow, ...] = ()
    holding_triage: tuple[HoldingTriageRow, ...] = ()
    tax_readiness: TaxReadinessSummary = Field(default_factory=TaxReadinessSummary)
    bench_candidates: tuple[BenchCandidateItem, ...] = ()
    triage_queue: tuple[TriageActionItem, ...] = ()
    data_receipts: tuple[DataReceipt, ...] = ()


def _resolve_weights(
    repo_root: Path, live_portfolio: LivePortfolio | None
) -> tuple[dict[str, float], str, str | None]:
    if live_portfolio is not None and live_portfolio.available and live_portfolio.positions:
        w = weights_from_portfolio(live_portfolio)
        if w:
            return w, "live_tracker", live_portfolio.as_of
    snap = read_materialized_weight_snapshot(repo_root)
    if snap is not None and snap.weights:
        return (
            dict(snap.weights),
            "materialized_cache",
            snap.source_as_of or snap.computed_at.date().isoformat(),
        )
    return {}, "unavailable", None


def _classify_sleeves(weights: Mapping[str, float], db_path: Path | None) -> SleeveBreakdown:
    kinds: dict[str, str] = {}
    etf_profile_tickers: set[str] = set()
    portfolio_equities: set[str] = set()
    if db_path is not None and db_path.is_file():
        try:
            conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
            try:
                for t in weights:
                    kind = get_instrument_kind(conn, t)
                    if kind is not None:
                        kinds[t.upper()] = kind.value
                etf_profile_tickers = {
                    str(r[0]).upper()
                    for r in conn.execute("SELECT ticker FROM etf_profile").fetchall()
                }
                portfolio_equities = {
                    str(r[0]).upper()
                    for r in conn.execute(
                        "SELECT ticker FROM tracked_companies WHERE archived_at IS NULL"
                    ).fetchall()
                }
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    active_pct = passive_pct = cash_pct = unclass_pct = 0.0
    active_t: list[str] = []
    passive_t: list[str] = []
    cash_t: list[str] = []
    unclass_t: list[str] = []
    for raw_t, w in sorted(weights.items()):
        if w <= 0.0:
            continue
        t = raw_t.upper()
        pct = w * 100.0
        kind = kinds.get(t)
        if t in _CASH_TICKERS:
            cash_pct += pct
            cash_t.append(t)
        elif kind == "etf" or t in etf_profile_tickers or t in _KNOWN_ETF_TICKERS:
            passive_pct += pct
            passive_t.append(t)
        elif kind == "equity" or t in portfolio_equities:
            active_pct += pct
            active_t.append(t)
        else:
            unclass_pct += pct
            unclass_t.append(t)

    return SleeveBreakdown(
        active_equity_pct=round(active_pct, 2),
        passive_etf_pct=round(passive_pct, 2),
        cash_pct=round(cash_pct, 2),
        unclassified_pct=round(unclass_pct, 2),
        active_tickers=tuple(active_t),
        passive_tickers=tuple(passive_t),
        cash_tickers=tuple(cash_t),
        unclassified_tickers=tuple(unclass_t),
    )


def _build_economic_engines(
    db_path: Path | None,
    repo_root: Path,
    non_cash_weights: Mapping[str, float],
) -> EconomicEnginesSection:
    notes: list[str] = []
    bf = book_factor_vector(db_path, repo_root)
    factors = tuple(
        BusinessFactorRow(
            factor=factor,
            book_weight_pct=round(val * 100.0, 2),
            top_contributors=tuple(
                (t, round(contrib * 100.0, 2)) for t, contrib in bf.top_contributors.get(factor, ())
            ),
        )
        for factor, val in sorted(bf.vector.items(), key=lambda kv: -kv[1])
    )
    notes.extend(bf.freshness_reasons)

    cd = read_common_drawdown(db_path, repo_root)
    regimes = tuple(
        QualitativeRegimeRow(
            regime_id=r.regime_id,
            regime_name=r.regime_name,
            rating=r.rating,
            raw_score=round(r.raw_score, 3),
            coverage_pct=r.coverage_pct,
            availability=r.availability,
        )
        for r in sorted(cd.regimes, key=lambda r: r.raw_score)
    )
    notes.extend(cd.reasons)

    corr_read = (
        build_holdings_correlation_from_disk(
            repo_root, list(non_cash_weights), weights=non_cash_weights
        )
        if len(non_cash_weights) >= 2
        else None
    )
    clusters = (
        tuple(
            CorrelationClusterItem(
                tickers=tuple(c.tickers),
                combined_weight_pct=round(c.combined_weight_pct, 2),
                avg_corr=round(c.avg_corr, 3),
                min_corr=round(c.min_corr, 3),
            )
            for c in corr_read.clusters
        )
        if corr_read is not None
        else ()
    )
    if corr_read and corr_read.dropped:
        notes.append(
            "correlation excluded: "
            + ", ".join(f"{t} ({r})" for t, r in sorted(corr_read.dropped.items()))
        )

    return EconomicEnginesSection(
        factor_availability=bf.availability,
        factor_coverage_pct=bf.coverage_pct,
        business_factors=factors,
        avg_pairwise_corr=(
            round(corr_read.avg_pairwise_corr, 3)
            if corr_read and corr_read.avg_pairwise_corr is not None
            else None
        ),
        correlation_clusters=clusters,
        qualitative_regimes=regimes,
        notes=tuple(dict.fromkeys(notes)),
    )


def _build_revenue_geography(
    db_path: Path | None,
    repo_root: Path,
    sleeves: SleeveBreakdown,
    weights: Mapping[str, float],
) -> RevenueGeographySection:
    notes: list[str] = []
    if db_path is not None and db_path.is_file():
        exp: BookExposure = book_exposure(
            dim_type="geography", db_path=db_path, repo_root=repo_root
        )
    else:
        exp = BookExposure(dim_type="geography", shares={})
        notes.append("explicit DB unavailable for segment revenue exposure")

    active_set = set(sleeves.active_tickers)
    active_w_total = sum(weights.get(t, 0.0) for t in active_set)
    # Re-express active shares as % of total book (matching BookExposure) and aggregate currency.
    rev_shares_pct = {
        dim: round(val * 100.0, 2) for dim, val in sorted(exp.shares.items(), key=lambda kv: -kv[1])
    }
    ccy_totals: dict[str, float] = {}
    for ticker, mix in exp.by_name.items():
        w = weights.get(ticker, 0.0)
        if w <= 0.0:
            continue
        for ccy, share in currency_exposure(mix).items():
            ccy_totals[ccy] = ccy_totals.get(ccy, 0.0) + w * share
    ccy_shares_pct = {
        ccy: round(val * 100.0, 2) for ccy, val in sorted(ccy_totals.items(), key=lambda kv: -kv[1])
    }
    active_unattr_reasons = {t: r for t, r in exp.unattributed.items() if t in active_set}
    active_unattr_pct = round(sum(weights.get(t, 0.0) for t in active_unattr_reasons) * 100.0, 2)

    etf_rows: list[EtfCountryRow] = []
    if db_path is not None and db_path.is_file() and sleeves.passive_tickers:
        try:
            conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
            conn.row_factory = sqlite3.Row
            try:
                for etf in sleeves.passive_tickers:
                    held_w = weights.get(etf, 0.0) * 100.0
                    holdings = get_etf_holdings(conn, etf)
                    if not holdings:
                        etf_rows.append(
                            EtfCountryRow(
                                ticker=etf,
                                held_weight_pct=round(held_w, 2),
                                notes=("no ETF holdings rows persisted",),
                            )
                        )
                        continue
                    as_of_d = min(h.as_of_date for h in holdings).isoformat()
                    by_country: dict[str, float] = {}
                    covered = 0.0
                    for h in holdings:
                        if h.weight_pct is None or h.weight_pct <= 0.0:
                            continue
                        covered += h.weight_pct
                        country = (h.country or "Unmapped").strip() or "Unmapped"
                        by_country[country] = by_country.get(country, 0.0) + h.weight_pct
                    top_countries = tuple(
                        (c, round(val * 100.0, 1))
                        for c, val in sorted(by_country.items(), key=lambda kv: -kv[1])[:6]
                    )
                    etf_notes: list[str] = []
                    if covered < 0.99:
                        etf_notes.append(
                            f"partial basket coverage ({covered * 100.0:.1f}%); unmapped weight not rescaled"
                        )
                    etf_rows.append(
                        EtfCountryRow(
                            ticker=etf,
                            held_weight_pct=round(held_w, 2),
                            as_of_date=as_of_d,
                            covered_basket_pct=round(covered * 100.0, 1),
                            top_countries=top_countries,
                            notes=tuple(etf_notes),
                        )
                    )
            finally:
                conn.close()
        except sqlite3.Error:
            notes.append("ETF holdings lookup failed")

    if active_w_total > 0.0 and not rev_shares_pct:
        notes.append("no disclosed active-equity segment geography rows in DB")

    return RevenueGeographySection(
        active_revenue_shares_pct=rev_shares_pct,
        active_currency_shares_pct=ccy_shares_pct,
        active_unattributed_weight_pct=active_unattr_pct,
        active_unattributed_reasons=active_unattr_reasons,
        etf_country_baskets=tuple(etf_rows),
        notes=tuple(notes),
    )


def _pick_sensitivities(sens: Sequence[Sensitivity]) -> dict[str, Sensitivity]:
    by_sid: dict[str, list[Sensitivity]] = {}
    for s in sens:
        if s.r_squared is None or s.r_squared < MACRO_MIN_R_SQUARED:
            continue
        if s.n_obs is not None and s.n_obs < MACRO_MIN_N_OBS:
            continue
        by_sid.setdefault(s.series_id, []).append(s)
    chosen: dict[str, Sensitivity] = {}
    for sid, items in by_sid.items():
        preferred = next((i for i in items if i.lookback_window_days == MACRO_BETA_LOOKBACK), None)
        chosen[sid] = (
            preferred if preferred is not None else min(items, key=lambda i: i.lookback_window_days)
        )
    return chosen


def _build_macro_shocks(
    db_path: Path | None,
    weights: Mapping[str, float],
) -> MacroShocksSection:
    non_cash = {
        t.upper(): w for t, w in weights.items() if w > 0.0 and t.upper() not in _CASH_TICKERS
    }
    if db_path is None or not db_path.is_file() or not non_cash:
        return MacroShocksSection(notes=("explicit DB or non-cash weights unavailable",))

    sens_by_ticker: dict[str, dict[str, Sensitivity]] = {}
    missing_tickers: list[str] = []
    conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
    try:
        for t in sorted(non_cash):
            raw_sens = fetch_sensitivities(ticker=t, conn=conn)
            picked = _pick_sensitivities(raw_sens)
            if picked:
                sens_by_ticker[t] = picked
            else:
                missing_tickers.append(t)
    finally:
        conn.close()

    scenario_rows: list[MacroShockScenarioRow] = []
    for scenario in SCENARIOS.values():
        impacts: list[MacroShockImpactRow] = []
        modeled_w = 0.0
        for t, w in sorted(non_cash.items()):
            beta_map = sens_by_ticker.get(t)
            if not beta_map:
                continue
            holding_pct = 0.0
            details: list[str] = []
            for shock in scenario.shocks:
                est = beta_map.get(shock.series_id)
                if est is None:
                    continue
                sign = 1.0 if shock.direction == "up" else -1.0
                if shock.unit == "bps":
                    if (
                        est.series_id not in RATE_SERIES_IDS
                        or est.metric_version != SENSITIVITY_METRIC_VERSION
                    ):
                        continue
                    leg_pct = (
                        rate_shock_log_return(est, basis_points=sign * shock.magnitude) * 100.0
                    )
                elif shock.unit == "pct":
                    leg_pct = est.beta * (sign * shock.magnitude / 100.0) * 100.0
                else:
                    continue
                holding_pct += leg_pct
                details.append(f"{shock.series_id}: {leg_pct:+.1f}% (β={est.beta:+.2f})")
            if not details:
                continue
            modeled_w += w
            contrib = w * holding_pct
            impacts.append(
                MacroShockImpactRow(
                    ticker=t,
                    weight_pct=round(w * 100.0, 2),
                    implied_return_pct=round(holding_pct, 2),
                    book_contribution_pct=round(contrib, 2),
                    shock_details=tuple(details),
                )
            )

        book_impact = (
            round(sum(row.book_contribution_pct for row in impacts), 2) if impacts else None
        )
        detractors = tuple(
            sorted(
                [r for r in impacts if r.book_contribution_pct < 0.0],
                key=lambda r: r.book_contribution_pct,
            )[:3]
        )
        offsets = tuple(
            sorted(
                [r for r in impacts if r.book_contribution_pct > 0.0],
                key=lambda r: -r.book_contribution_pct,
            )[:3]
        )
        scen_notes: list[str] = []
        if not impacts:
            scen_notes.append(
                f"no qualified sensitivities (r² >= {MACRO_MIN_R_SQUARED}, n >= {MACRO_MIN_N_OBS}); run compute_macro_sensitivities.py --full-book"
            )
        scenario_rows.append(
            MacroShockScenarioRow(
                scenario_id=scenario.id,
                title=scenario.title,
                description=scenario.description,
                historical_analog=scenario.historical_analog,
                book_impact_pct=book_impact,
                modeled_weight_pct=round(modeled_w * 100.0, 2),
                top_detractors=detractors,
                top_offsets=offsets,
                notes=tuple(scen_notes),
            )
        )

    notes = (
        "betas use trailing 252d weekly OLS regressions (r² >= "
        f"{MACRO_MIN_R_SQUARED}, n >= {MACRO_MIN_N_OBS}); historical betas are backward-looking",
    )
    return MacroShocksSection(
        scenarios=tuple(scenario_rows),
        missing_sensitivity_tickers=tuple(missing_tickers),
        notes=notes,
    )


def _build_drawdown_tail(
    repo_root: Path,
    db_path: Path | None,
    weights: Mapping[str, float],
    analytics: PortfolioAnalytics | None,
) -> DrawdownTailSummary:
    notes: list[str] = []
    non_cash = {
        t.upper(): w for t, w in weights.items() if w > 0.0 and t.upper() not in _CASH_TICKERS
    }
    non_cash_tickers = sorted(non_cash)

    # Realized drawdown & tracker betas (when analytics passed).
    dd = (
        compute_drawdown(analytics.performance.points)
        if analytics is not None and analytics.performance is not None
        else None
    )
    rate_betas: dict[str, float] = {}
    if db_path is not None and db_path.is_file():
        conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
        try:
            for t in non_cash_tickers:
                for s in fetch_sensitivities(ticker=t, conn=conn):
                    if s.series_id == "us_10y" and s.lookback_window_days == MACRO_BETA_LOOKBACK:
                        rate_betas[t] = s.beta
                        break
        finally:
            conn.close()
    rollup = (
        factor_exposure_rollup(analytics.positioning.correlations, rate_beta_by_ticker=rate_betas)
        if analytics is not None and analytics.positioning is not None
        else None
    )
    if analytics is None:
        notes.append("live tracker analytics not attached; realized TWR drawdown omitted")

    # Shrunk covariance & Euler risk contributions.
    br = (
        build_book_risk(repo_root, non_cash_tickers, non_cash)
        if len(non_cash_tickers) >= 2
        else None
    )
    risk_rows: list[RiskContributionRow] = []
    if br is not None and br.hidden_reason is None:
        for t in sorted(br.tickers, key=lambda k: -br.risk_share.get(k, 0.0)):
            risk_rows.append(
                RiskContributionRow(
                    ticker=t,
                    weight_pct=round(non_cash.get(t, 0.0) * 100.0, 2),
                    risk_share_pct=round(br.risk_share[t] * 100.0, 2),
                    marginal_vol_pct=round(br.marginal_vol_ann[t] * 100.0, 2),
                    corr_to_book=round(br.corr_to_book[t], 3),
                )
            )
    elif br is not None and br.hidden_reason:
        notes.append(f"book covariance unavailable: {br.hidden_reason}")

    # Fat-tail Monte Carlo & named event stresses.
    mc = build_book_monte_carlo(repo_root, weights) if weights else None
    if mc is None:
        notes.append("Monte Carlo unavailable (need >= 2 risky holdings with aligned daily prices)")

    events: list[EventStressRow] = []
    if db_path is not None and db_path.is_file() and weights:
        for scen in EVENT_SCENARIOS:
            res = build_event_stress(scen, db_path, weights)
            if res is not None:
                events.append(
                    EventStressRow(
                        scenario_id=res.scenario_id,
                        title=res.title,
                        book_return_pct=round(res.book_return_pct, 2),
                        modeled_weight_pct=round(res.modeled_weight_pct, 2),
                        notes=tuple(res.notes),
                    )
                )

    style_read = (
        build_style_rollup_from_disk(repo_root, non_cash_tickers, non_cash)
        if non_cash_tickers
        else None
    )
    style_rows = (
        tuple(
            StyleLoadingRow(
                key=leg.key,
                label=leg.label,
                spread_label=leg.spread_label,
                book_beta=round(leg.book_beta, 3) if leg.book_beta is not None else None,
                names_priced=leg.names_priced,
            )
            for leg in style_read.legs
        )
        if style_read is not None
        else ()
    )

    return DrawdownTailSummary(
        realized_current_dd_pct=round(dd.current_drawdown_pct, 2) if dd else None,
        realized_max_dd_pct=round(dd.max_drawdown_pct, 2) if dd else None,
        realized_peak_date=dd.peak_date if dd else None,
        realized_trough_date=dd.trough_date if dd else None,
        realized_days_to_recovery=dd.days_to_recovery if dd else None,
        tracker_spy_beta=round(rollup.spy_beta, 2)
        if rollup and rollup.spy_beta is not None
        else None,
        tracker_qqq_beta=round(rollup.qqq_beta, 2)
        if rollup and rollup.qqq_beta is not None
        else None,
        tracker_growth_tilt=(
            round(rollup.growth_tilt, 2) if rollup and rollup.growth_tilt is not None else None
        ),
        tracker_rate_beta_10y=(
            round(rollup.rate_beta_10y, 2) if rollup and rollup.rate_beta_10y is not None else None
        ),
        shrunk_book_vol_pct=(
            round(br.portfolio_vol_ann * 100.0, 2)
            if br and br.portfolio_vol_ann is not None
            else None
        ),
        cov_obs=br.cov_obs if br else None,
        shrinkage_delta=round(br.shrinkage, 3) if br and br.shrinkage is not None else None,
        mc_modeled_weight_pct=round(mc.modeled_weight_pct, 2) if mc else 0.0,
        mc_normal_5th_pct=round(mc.normal.pct_5th, 2) if mc else None,
        mc_normal_prob_below=(
            {k: round(v * 100.0, 2) for k, v in mc.normal.prob_below.items()} if mc else {}
        ),
        mc_student_t_5th_pct=round(mc.student_t.pct_5th, 2) if mc else None,
        mc_student_t_1st_pct=round(mc.student_t.pct_1st, 2) if mc else None,
        mc_student_t_prob_below=(
            {k: round(v * 100.0, 2) for k, v in mc.student_t.prob_below.items()} if mc else {}
        ),
        risk_contributions=tuple(risk_rows),
        style_loadings=style_rows,
        event_stresses=tuple(events),
        notes=tuple(dict.fromkeys(notes)),
    )


def _build_reconciliation(allocation: PortfolioAllocationProjection | None) -> ReconciliationNote:
    if allocation is None or allocation.state == "unavailable":
        return ReconciliationNote(
            available=False,
            notes=("v1 allocation reconciliation unavailable (tracker offline or omitted)",),
        )
    cc_summaries = tuple(
        f"{cc.underlying_ticker}: net {cc.net_weight_pct:.2f}% (long stock {cc.stock_weight_pct:.2f}%, short calls {cc.option_weight_pct:.2f}%)"
        for cc in allocation.covered_calls
    )
    unclass = tuple(
        f"{p.ticker or p.name or p.security_id} ({p.weight_pct:.1f}%, {p.reason_code})"
        for p in allocation.unclassified_positions
    )
    return ReconciliationNote(
        available=True,
        is_reconciled=allocation.reconciliation.is_reconciled,
        position_total_usd=(
            float(allocation.reconciliation.position_total)
            if allocation.reconciliation.position_total is not None
            else None
        ),
        covered_calls_count=len(allocation.covered_calls),
        covered_call_summaries=cc_summaries,
        unclassified_positions=unclass,
        notes=allocation.reason_codes,
    )


def _receipt(
    section: str, status: Literal["ok", "partial", "stale", "unavailable"], detail: str
) -> DataReceipt:
    return DataReceipt(section=section, status=status, detail=detail)


def _finite_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _build_lookthrough_overlaps(
    db_path: Path | None,
    sleeves: SleeveBreakdown,
    weights: Mapping[str, float],
) -> tuple[tuple[LookThroughOverlapRow, ...], tuple[EffectiveExposureItem, ...]]:
    """Observed N-PORT / issuer ETF look-through overlap without rescaling missing rows."""
    if db_path is None or not db_path.is_file() or not sleeves.passive_tickers:
        return (), ()

    active_book_w = {
        t.upper(): float(weights.get(t, weights.get(t.upper(), 0.0)))
        for t in sleeves.active_tickers
        if float(weights.get(t, weights.get(t.upper(), 0.0))) > 0.0
    }
    overlap_rows: list[LookThroughOverlapRow] = []
    indirect_by_ticker: dict[str, list[tuple[str, float]]] = {}

    try:
        conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
    except (OSError, sqlite3.Error):
        return (), ()
    try:
        for etf in sleeves.passive_tickers:
            held_frac = float(weights.get(etf, weights.get(etf.upper(), 0.0)))
            if held_frac <= 0.0:
                continue
            ov = compute_lookthrough_overlap(conn, etf, active_book_w)
            if ov is None:
                continue
            top_shared = tuple(
                (
                    row.constituent.upper(),
                    round(row.etf_weight * 100.0, 2),
                    round(row.book_weight * 100.0, 2),
                )
                for row in ov.top_overlaps[:5]
            )
            overlap_rows.append(
                LookThroughOverlapRow(
                    etf_ticker=etf.upper(),
                    held_weight_pct=round(held_frac * 100.0, 2),
                    observed_overlap_pct=round(ov.direct_overlap_pct * 100.0, 2),
                    holdings_count=ov.holdings_count,
                    as_of=ov.as_of.isoformat() if ov.as_of else None,
                    source=ov.source,
                    top_shared=top_shared,
                )
            )
            for row in ov.top_overlaps:
                constituent = row.constituent.upper()
                indirect_pct = round(held_frac * row.etf_weight * 100.0, 2)
                if indirect_pct >= 0.05:
                    indirect_by_ticker.setdefault(constituent, []).append(
                        (etf.upper(), indirect_pct)
                    )
    except sqlite3.Error:
        pass
    finally:
        conn.close()

    effective_items: list[EffectiveExposureItem] = []
    all_tickers = set(active_book_w) | set(indirect_by_ticker)
    for t in sorted(all_tickers):
        direct_pct = round(active_book_w.get(t, 0.0) * 100.0, 2)
        sources = tuple(sorted(indirect_by_ticker.get(t, ()), key=lambda kv: (-kv[1], kv[0])))
        indirect_pct = round(sum(v for _, v in sources), 2)
        if indirect_pct <= 0.0:
            continue
        effective_items.append(
            EffectiveExposureItem(
                ticker=t,
                direct_weight_pct=direct_pct,
                indirect_etf_pct=indirect_pct,
                total_lookthrough_pct=round(direct_pct + indirect_pct, 2),
                etf_sources=sources,
            )
        )
    effective_items.sort(key=lambda x: (-x.total_lookthrough_pct, -x.indirect_etf_pct, x.ticker))
    overlap_rows.sort(key=lambda x: (-x.observed_overlap_pct, -x.held_weight_pct, x.etf_ticker))
    return tuple(overlap_rows), tuple(effective_items[:10])


def _build_hybrid_stresses(
    *,
    sleeves: SleeveBreakdown,
    valuation_mos: ValuationMosComparison,
    failure_clusters: Sequence[FailureClusterRow],
    forward_stresses: Sequence[ForwardStressRow],
    macro_shocks: MacroShocksSection,
) -> tuple[StressScenarioSummaryRow, ...]:
    """Unify deterministic structural shocks + empirical OLS macro shocks with stabilizer offsets."""
    rows: list[StressScenarioSummaryRow] = []
    cash_w = max(0.0, sleeves.cash_pct)
    non_cash_w = max(0.0, 100.0 - cash_w)

    def _cash_ballast(book_hit_pct: float) -> float:
        if book_hit_pct >= 0.0 or cash_w <= 0.0 or non_cash_w <= 0.0:
            return 0.0
        risky_avg = book_hit_pct / (non_cash_w / 100.0)
        return round((cash_w / 100.0) * (-risky_avg), 2)

    # Structural scenarios from deterministic duration & failure-cluster tiers
    bm = valuation_mos.book_multiples
    dur_total = (
        bm.duration_gt_25x_pct
        + bm.duration_15_25x_pct
        + bm.duration_lt_15x_pct
        + bm.cash_zero_dur_pct
    )
    if dur_total > 0.0:
        ry_hit = round(
            -(
                bm.duration_gt_25x_pct * 0.18
                + bm.duration_15_25x_pct * 0.08
                + bm.duration_lt_15x_pct * 0.04
            ),
            2,
        )
        ry_offset = _cash_ballast(ry_hit)
        rows.append(
            StressScenarioSummaryRow(
                scenario_id="real_yield_plus_100bp",
                name="+100bp Real Yields / Duration",
                provenance_kind="structural_assumption",
                book_impact_pct=ry_hit,
                stabilizer_offset_pct=ry_offset,
                is_blind_spot=(ry_hit <= -8.0 and ry_offset < 1.0),
                dominant_hit=f">25x P/E tier ({bm.duration_gt_25x_pct:.1f}% wt)",
                historical_analog="2022 Rate Bear / 2023 term-premium selloff",
                modeled_weight_pct=round(dur_total, 1),
            )
        )

    for fs in forward_stresses:
        if fs.scenario_id == "replay_2022":
            continue
        offset = _cash_ballast(fs.nav_hit_pct)
        rows.append(
            StressScenarioSummaryRow(
                scenario_id=fs.scenario_id,
                name=fs.name,
                provenance_kind="structural_assumption",
                book_impact_pct=round(fs.nav_hit_pct, 2),
                stabilizer_offset_pct=offset,
                is_blind_spot=(fs.nav_hit_pct <= -8.0 and offset < 1.0),
                dominant_hit=fs.basis[:72],
                historical_analog="Structural cluster / valuation shock",
                modeled_weight_pct=round(sum(c.weight_pct for c in failure_clusters), 1),
            )
        )

    # Empirical trailing OLS macro scenarios
    for ms in macro_shocks.scenarios:
        if ms.book_impact_pct is None or not math.isfinite(ms.book_impact_pct):
            continue
        if ms.book_impact_pct >= 0.0 and ms.scenario_id not in (
            "fed_hikes_25bps",
            "recession_2026",
        ):
            continue
        pos_offsets = sum(max(0.0, o.book_contribution_pct) for o in ms.top_offsets)
        total_offset = round(pos_offsets + _cash_ballast(ms.book_impact_pct), 2)
        det = ", ".join(x.ticker for x in ms.top_detractors[:3]) or "broad book"
        rows.append(
            StressScenarioSummaryRow(
                scenario_id=ms.scenario_id,
                name=ms.title,
                provenance_kind="empirical_macro_beta",
                book_impact_pct=round(ms.book_impact_pct, 2),
                stabilizer_offset_pct=total_offset,
                is_blind_spot=(ms.book_impact_pct <= -8.0 and total_offset < 1.0),
                dominant_hit=f"Drags: {det}",
                historical_analog=ms.historical_analog,
                modeled_weight_pct=round(ms.modeled_weight_pct, 1),
            )
        )

    rows.sort(key=lambda r: (0 if r.is_blind_spot else 1, r.book_impact_pct, r.scenario_id))
    return tuple(rows[:8])


def _parse_priced_in_summary(snapshot_json: str | None) -> str | None:
    if not snapshot_json:
        return None
    try:
        decoded: object = json.loads(snapshot_json)
    except ValueError:
        return None
    if not isinstance(decoded, dict):
        return None
    snap = cast("dict[str, object]", decoded)
    raw = snap.get("priced_in") or snap.get("reverse_valuation")
    if not isinstance(raw, dict):
        return None
    block = cast("dict[str, object]", raw)
    raw_levers = block.get("levers")
    if isinstance(raw_levers, list):
        for item in cast("list[object]", raw_levers):
            if not isinstance(item, dict):
                continue
            lv = cast("dict[str, object]", item)
            imp = _finite_float(lv.get("implied_value"))
            base = _finite_float(lv.get("base_value"))
            unit = str(lv.get("unit") or "").lower()
            label = str(lv.get("label") or lv.get("id") or "").strip()
            if imp is not None and base is not None and unit == "pct":
                gap_pp = (imp - base) * 100.0
                return f"{gap_pp:+.1f}pp vs DCF ({imp * 100.0:.1f}% implied)"
            if imp is not None and base is not None and label:
                return f"{label}: {imp:.1f} vs {base:.1f}"
    for key in ("growth", "margin", "terminal"):
        sub = block.get(key)
        if not isinstance(sub, dict):
            continue
        lv = cast("dict[str, object]", sub)
        imp = _finite_float(lv.get("implied_value"))
        base = _finite_float(lv.get("base_value"))
        if imp is not None and base is not None:
            gap_pp = (imp - base) * 100.0
            return f"{gap_pp:+.1f}pp {key} vs DCF"
    return None


def _hist_percentile_from_basis(res: valuation_basis.ValuationBasisResult) -> float | None:
    cur = _finite_float(res.current_value)
    if cur is None or not res.history:
        return None
    pts = [
        v
        for p in res.history
        if (v := _finite_float(p.value)) is not None
        and (
            (p.basis == res.current_basis and p.method == res.current_method)
            or res.comparison_unavailable_reason is None
        )
    ]
    if len(pts) < 4:
        return None
    return round(sum(1 for v in pts if v <= cur) / len(pts) * 100.0, 1)


def _is_dcf_sanity_flagged(raw: object) -> bool:
    if raw is None or raw is False or raw == 0:
        return False
    if isinstance(raw, str):
        return raw.strip().lower() not in {"", "0", "false", "none", "ok"}
    return bool(raw)


def _normalize_verdict(raw: object) -> Literal["OK", "WARN", "BREACH", "UNSCORED"]:
    if not isinstance(raw, str):
        return "UNSCORED"
    norm = raw.strip().upper()
    if norm == "OK":
        return "OK"
    if norm in {"WARN", "WATCH"}:
        return "WARN"
    if norm in {"BREACH", "BROKEN"}:
        return "BREACH"
    return "UNSCORED"


def _build_holding_triage(
    *,
    repo_root: Path,
    db_path: Path | None,
    sleeves: SleeveBreakdown,
    weights: Mapping[str, float],
    drawdown_risk: DrawdownTailSummary,
    valuation_mos: ValuationMosComparison,
    effective_exposures: Sequence[EffectiveExposureItem],
    today: date,
) -> tuple[HoldingTriageRow, ...]:
    """Read-only thesis, sizing-discipline, valuation-percentile & catalyst triage for active holdings."""
    if not sleeves.active_tickers:
        return ()

    risk_by_t = {rc.ticker.upper(): rc.risk_share_pct for rc in drawdown_risk.risk_contributions}
    lt_by_t = {e.ticker.upper(): e.total_lookthrough_pct for e in effective_exposures}
    mult_by_t = {m.ticker.upper(): m for m in valuation_mos.holding_multiples}

    dcf_map: dict[str, object] = {}
    thesis_map: dict[str, tuple[Literal["OK", "WARN", "BREACH", "UNSCORED"], int, int]] = {}
    brief_urls: dict[str, str] = {}
    target_wt_by_t: dict[str, float] = {}

    if db_path is not None and db_path.is_file():
        try:
            intents = list_intents(user_id=DEFAULT_USER_ID, db_path=db_path)
            for intent in intents:
                if (
                    intent.intent_kind in {"target_weight_pct", "target_weight"}
                    and intent.intent_value is not None
                ):
                    val = float(intent.intent_value)
                    target_wt_by_t[intent.ticker.upper()] = round(
                        val * 100.0 if val <= 1.0 else val, 2
                    )
        except (sqlite3.Error, OSError, RuntimeError):
            pass

        try:
            conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
        except (OSError, sqlite3.Error):
            conn = None
        if conn is not None:
            try:
                conn.row_factory = sqlite3.Row
                active_list = [t.upper() for t in sleeves.active_tickers]
                dcf_rows = latest_dcf_rows(conn, active_list)
                for k, v in dcf_rows.items():
                    dcf_map[k.upper()] = v
                try:
                    brief_urls = latest_brief_urls_for_tickers(
                        repo_root, conn, set(active_list), coverage_role="portfolio"
                    )
                except (sqlite3.Error, OSError, ValueError):
                    brief_urls = {}

                # Read canonical owner-facing thesis episode history, then thesis_state fallback
                ts_tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                    ).fetchall()
                }
                placeholders = ",".join("?" for _ in active_list)
                try:
                    ep_src = episode_history_source(conn)
                except (EpisodeStoreError, sqlite3.Error):
                    ep_src = None
                if ep_src is not None:
                    rel = ep_src.relation
                    cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({rel})")}
                    order_col = (
                        ep_src.latest_checked_column
                        if ep_src.latest_checked_column in cols
                        else "evaluated_at"
                    )
                    if {"ticker", order_col, "overall_status"}.issubset(cols):
                        re_col = (
                            "rule_evaluations_json"
                            if "rule_evaluations_json" in cols
                            else "NULL AS rule_evaluations_json"
                        )
                        sr_col = (
                            "soft_rule_results_json"
                            if "soft_rule_results_json" in cols
                            else "NULL AS soft_rule_results_json"
                        )
                        sql = (
                            f"SELECT UPPER(ticker) AS ticker, overall_status, {re_col}, {sr_col} "
                            f"FROM {rel} WHERE UPPER(ticker) IN ({placeholders}) "
                            f"ORDER BY UPPER(ticker), {order_col} DESC"
                        )
                        for r in conn.execute(sql, active_list).fetchall():
                            tk = str(r["ticker"]).upper()
                            if tk in thesis_map:
                                continue
                            b_cnt = 0
                            s_cnt = 0
                            for raw_j, target_set, is_b in (
                                (r["rule_evaluations_json"], {"breach"}, True),
                                (r["soft_rule_results_json"], {"yellow", "warn"}, False),
                            ):
                                if isinstance(raw_j, str) and raw_j:
                                    try:
                                        parsed = json.loads(raw_j)
                                    except ValueError:
                                        parsed = []
                                    if isinstance(parsed, list):
                                        cnt = sum(
                                            1
                                            for item in cast("list[object]", parsed)
                                            if isinstance(item, dict)
                                            and str(
                                                cast("dict[str, object]", item).get("status") or ""
                                            ).lower()
                                            in target_set
                                        )
                                        if is_b:
                                            b_cnt = cnt
                                        else:
                                            s_cnt = cnt
                            thesis_map[tk] = (_normalize_verdict(r["overall_status"]), b_cnt, s_cnt)
                if "thesis_state" in ts_tables:
                    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(thesis_state)")}
                    if {"ticker", "breach_status"}.issubset(cols):
                        sql = (
                            "SELECT UPPER(ticker) AS ticker, breach_status FROM thesis_state "
                            f"WHERE UPPER(ticker) IN ({placeholders})"
                        )
                        for r in conn.execute(sql, active_list).fetchall():
                            tk = str(r["ticker"]).upper()
                            if tk not in thesis_map:
                                thesis_map[tk] = (_normalize_verdict(r["breach_status"]), 0, 0)

                val_basis_by_t: dict[str, valuation_basis.ValuationBasisResult] = {}
                for tk in active_list:
                    try:
                        res = valuation_basis.load(repo_root, tk, conn=conn)
                    except (OSError, ValueError, TypeError, sqlite3.Error):
                        res = None
                    if res is not None and res.skipped_reason is None and res.multiple_name:
                        val_basis_by_t[tk] = res
            finally:
                conn.close()
        else:
            val_basis_by_t = {}
    else:
        val_basis_by_t = {}

    rows: list[HoldingTriageRow] = []
    for raw_t in sleeves.active_tickers:
        t = raw_t.upper()
        wt_pct = round(float(weights.get(raw_t, weights.get(t, 0.0))) * 100.0, 2)
        if wt_pct <= 0.0:
            continue
        lt_pct = lt_by_t.get(t, wt_pct)
        verdict, b_cnt, s_cnt = thesis_map.get(t, ("UNSCORED", 0, 0))
        zone_assmt = classify_zone(wt_pct)
        zone = zone_assmt.zone if zone_assmt is not None else "ordinary"
        target_wt = target_wt_by_t.get(t)
        sizing_gap = round(wt_pct - target_wt, 2) if target_wt is not None else None

        vb = val_basis_by_t.get(t)
        hm = mult_by_t.get(t)
        mult_name = (
            vb.multiple_name if vb is not None else (hm.primary_metric if hm is not None else None)
        )
        cur_mult = (
            _finite_float(vb.current_value)
            if vb is not None
            else (hm.primary_value if hm is not None else None)
        )
        pctl = _hist_percentile_from_basis(vb) if vb is not None else None

        dcf_row = dcf_map.get(t)
        dcf_sanity = (
            _is_dcf_sanity_flagged(getattr(dcf_row, "sanity_flag", None))
            if dcf_row is not None
            else False
        )
        dcf_base_pct: float | None = None
        priced_in: str | None = None
        if dcf_row is not None and not dcf_sanity:
            rew = scenario_reward(
                price=getattr(dcf_row, "live_price", None),
                base_fv=getattr(dcf_row, "npv_per_share", None),
                snapshot_json=getattr(dcf_row, "assumption_snapshot_json", None),
            )
            if rew is not None:
                dcf_base_pct = round(rew.base_upside * 100.0, 1)
            priced_in = _parse_priced_in_summary(getattr(dcf_row, "assumption_snapshot_json", None))
        elif hm is not None and hm.dcf_base_upside_pct is not None and not dcf_sanity:
            dcf_base_pct = round(hm.dcf_base_upside_pct, 1)

        cat_days: int | None = None
        cat_label: str | None = None
        try:
            nxt = next_earnings_date(repo_root, t)
        except (OSError, ValueError):
            nxt = None
        if nxt is not None:
            delta = (nxt.expected_date - today).days
            if 0 <= delta <= 90:
                cat_days = delta
                cat_label = f"{delta}d · Earn{' (conf)' if nxt.confirmed else ''}"

        reasons: list[str] = []
        if verdict == "BREACH":
            reasons.append("Thesis BREACH")
        elif verdict == "WARN":
            reasons.append("Thesis WARN")
        if wt_pct >= TRIM_ASSESSMENT_THRESHOLD_PCT or lt_pct >= TRIM_ASSESSMENT_THRESHOLD_PCT:
            reasons.append(f"Concentrated ({lt_pct:.1f}% LT)")
        if sizing_gap is not None and abs(sizing_gap) > 1.5:
            reasons.append(f"{sizing_gap:+.1f}pp vs intent")
        if pctl is not None and pctl >= 85.0:
            reasons.append(f"{pctl:.0f}th pctl mult")
        if dcf_sanity:
            reasons.append("DCF withheld")
        elif dcf_base_pct is not None and dcf_base_pct < 0.0:
            reasons.append(f"DCF {dcf_base_pct:+.0f}%")
        if cat_days is not None and cat_days <= 30:
            reasons.append(f"Catalyst {cat_days}d")

        rows.append(
            HoldingTriageRow(
                ticker=t,
                sleeve="active",
                weight_pct=wt_pct,
                lookthrough_weight_pct=lt_pct,
                risk_share_pct=risk_by_t.get(t),
                multiple_name=mult_name,
                current_multiple=round(cur_mult, 2) if cur_mult is not None else None,
                hist_percentile_pct=pctl,
                dcf_base_upside_pct=dcf_base_pct,
                dcf_sanity_flagged=dcf_sanity,
                priced_in_summary=priced_in,
                thesis_verdict=verdict,
                breached_rules_count=b_cnt,
                soft_warnings_count=s_cnt,
                target_weight_pct=target_wt,
                sizing_gap_pp=sizing_gap,
                concentration_zone=zone,
                catalyst_days_away=cat_days,
                catalyst_label=cat_label,
                attention_reasons=tuple(reasons),
                brief_url=brief_urls.get(t),
                dcf_url=f"/dcf/{t}" if dcf_row is not None else None,
            )
        )

    def _sort_key(r: HoldingTriageRow) -> tuple[int, int, float, str]:
        sev = (
            0
            if r.thesis_verdict == "BREACH"
            else (1 if r.thesis_verdict == "WARN" else (2 if r.attention_reasons else 3))
        )
        return (sev, -len(r.attention_reasons), -r.weight_pct, r.ticker)

    rows.sort(key=_sort_key)
    return tuple(rows)


def _build_tax_readiness(
    *,
    repo_root: Path,
    weights: Mapping[str, float],
    sleeves: SleeveBreakdown,
    live_portfolio: LivePortfolio | None,
    transactions: Sequence[LiveTransaction] | None,
    tax_ladder: TaxFundingLadder,
    today: date,
) -> TaxReadinessSummary:
    """Graceful 3-tier normalized tax readiness — NEVER assumes $0 tax on missing lots/basis."""
    if not weights:
        return TaxReadinessSummary(available=False)

    profile = load_tax_profile(repo_root)
    pos_by_t = (
        {(p.ticker or "").strip().upper(): p for p in live_portfolio.positions if p.ticker}
        if live_portfolio is not None and live_portfolio.available
        else {}
    )
    txns = (
        transactions
        if transactions is not None
        else (live_portfolio.transactions if live_portfolio else None)
    )
    passive_set = {t.upper() for t in sleeves.passive_tickers}
    cash_set = {t.upper() for t in sleeves.cash_tickers} | set(_CASH_TICKERS)

    rows: list[TaxFrictionRow] = []
    cash_pct = sheltered_pct = loss_pct = exact_pct = approx_pct = unverified_pct = 0.0

    for raw_t, w in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])):
        if w <= 0.0:
            continue
        t = raw_t.upper()
        wt_pct = round(w * 100.0, 2)
        sleeve: Literal["active", "passive", "cash"] = (
            "cash" if t in cash_set else ("passive" if t in passive_set else "active")
        )
        if sleeve == "cash":
            cash_pct += wt_pct
            rows.append(
                TaxFrictionRow(
                    ticker=t,
                    sleeve="cash",
                    weight_pct=wt_pct,
                    tax_status="tier0_cash",
                    tax_per_1k_low=0.0,
                    tax_per_1k_high=0.0,
                    hurdle_bps_low=0.0,
                    hurdle_bps_high=0.0,
                    note="Cash / T-bill dry powder ($0 tax drag)",
                )
            )
            continue

        pos = pos_by_t.get(t)
        if pos is None:
            unverified_pct += wt_pct
            rows.append(
                TaxFrictionRow(
                    ticker=t,
                    sleeve=sleeve,
                    weight_pct=wt_pct,
                    tax_status="tax_unverified",
                    note="Tracker positions offline — verify tax lots/basis before trim",
                )
            )
            continue

        view = build_position_tax_view(
            pos,
            txns,
            profile=profile,
            at_price=None,
            trim_fraction=0.25,
            trim_rationale="25% rotation tranche",
            today=today,
        )
        mv = float(pos.market_value or 0.0)
        sh_mv = float(view.sheltered_mv_usd or 0.0) if view.available else 0.0
        tx_mv = float(view.taxable_mv_usd or 0.0) if view.available else 0.0
        sh_share = round(100.0 * sh_mv / mv, 1) if mv > 0.0 and view.available else None

        if view.available and (
            (tx_mv <= 1e-6 and sh_mv > 0.0) or (sh_mv >= mv * 0.25 - 1e-6 and sh_mv > 0.0)
        ):
            sheltered_pct += wt_pct
            rows.append(
                TaxFrictionRow(
                    ticker=t,
                    sleeve=sleeve,
                    weight_pct=wt_pct,
                    tax_status="sheltered_only",
                    sheltered_share_pct=sh_share,
                    tax_per_1k_low=0.0,
                    tax_per_1k_high=0.0,
                    hurdle_bps_low=0.0,
                    hurdle_bps_high=0.0,
                    note=f"{sh_share:.0f}% sheltered covers 25% trim ($0 drag)"
                    if sh_share
                    else "Sheltered ($0 drag)",
                )
            )
            continue

        if not view.available or view.trim is None or view.trim.trim_usd <= 0.0:
            unverified_pct += wt_pct
            sh_note = (
                f"; {sh_share:.0f}% sheltered available" if sh_share and sh_share > 0.0 else ""
            )
            rows.append(
                TaxFrictionRow(
                    ticker=t,
                    sleeve=sleeve,
                    weight_pct=wt_pct,
                    tax_status="tax_unverified",
                    sheltered_share_pct=sh_share,
                    note=f"Cost basis/lots missing — never assume $0 tax{sh_note}",
                )
            )
            continue

        trim = view.trim
        if trim.realized_gain_usd < 0.0:
            loss_pct += wt_pct
            wash_txt = " · 30d WASH-SALE RISK" if trim.wash_sale_risk else ""
            rows.append(
                TaxFrictionRow(
                    ticker=t,
                    sleeve=sleeve,
                    weight_pct=wt_pct,
                    tax_status="tax_loss",
                    sheltered_share_pct=sh_share,
                    tax_per_1k_low=0.0,
                    tax_per_1k_high=0.0,
                    hurdle_bps_low=0.0,
                    hurdle_bps_high=0.0,
                    wash_sale_risk=trim.wash_sale_risk,
                    note=f"Unrealized loss ($0 tax drag){wash_txt}",
                )
            )
            continue

        drag_lo = max(0.0, min(0.95, trim.tax_low_usd / trim.trim_usd))
        drag_hi = max(0.0, min(0.95, trim.tax_high_usd / trim.trim_usd))
        lo, hi = min(drag_lo, drag_hi), max(drag_lo, drag_hi)
        bps_lo = round(((1.0 / (1.0 - lo)) - 1.0) * 10000.0, 0)
        bps_hi = round(((1.0 / (1.0 - hi)) - 1.0) * 10000.0, 0)
        if view.approximate:
            approx_pct += wt_pct
            status: TaxVerificationStatus = "approx_basis_band"
            note = f"Approx [LT-ST] band (${lo * 1000:.0f}-${hi * 1000:.0f}/$1k)"
        else:
            exact_pct += wt_pct
            status = "exact_fifo"
            lt_note = f" · LT in {trim.days_until_lt}d" if trim.days_until_lt else ""
            note = f"Exact FIFO (${lo * 1000:.0f}/$1k){lt_note}"
        rows.append(
            TaxFrictionRow(
                ticker=t,
                sleeve=sleeve,
                weight_pct=wt_pct,
                tax_status=status,
                sheltered_share_pct=sh_share,
                tax_per_1k_low=round(lo * 1000.0, 0),
                tax_per_1k_high=round(hi * 1000.0, 0),
                hurdle_bps_low=bps_lo,
                hurdle_bps_high=bps_hi,
                days_until_lt=trim.days_until_lt,
                wash_sale_risk=trim.wash_sale_risk,
                note=note,
            )
        )

    order_map = {
        "tier0_cash": 0,
        "sheltered_only": 1,
        "tax_loss": 2,
        "exact_fifo": 3,
        "approx_basis_band": 4,
        "tax_unverified": 5,
    }
    rows.sort(
        key=lambda r: (order_map[r.tax_status], r.tax_per_1k_low or 9999.0, -r.weight_pct, r.ticker)
    )
    zero_tax = round(cash_pct + sheltered_pct + loss_pct, 1)
    return TaxReadinessSummary(
        available=bool(rows),
        zero_tax_dry_powder_pct=zero_tax,
        cash_pct=round(cash_pct, 1),
        sheltered_pct=round(sheltered_pct, 1),
        tax_loss_pct=round(loss_pct, 1),
        exact_fifo_pct=round(exact_pct, 1),
        approx_band_pct=round(approx_pct, 1),
        unverified_pct=round(unverified_pct, 1),
        profile_footnote=tax_ladder.profile_footnote or profile.footnote(),
        rows=tuple(rows),
    )


def _build_bench_candidates(
    db_path: Path | None,
    held_tickers: set[str],
) -> tuple[BenchCandidateItem, ...]:
    """Top unheld tracked/evaluation equity candidates ranked by present fair-value DCF upside."""
    if db_path is None or not db_path.is_file():
        return ()
    try:
        conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
    except (OSError, sqlite3.Error):
        return ()
    try:
        rows = conn.execute(
            "SELECT UPPER(ticker), COALESCE(list_type, 'evaluation'), COALESCE(instrument_type, 'equity') "
            "FROM tracked_companies WHERE archived_at IS NULL"
        ).fetchall()
        bench_meta = {
            str(r[0]): str(r[1])
            for r in rows
            if str(r[0]) not in held_tickers and str(r[2]).lower() != "etf"
        }
        if not bench_meta:
            return ()
        dcfs = latest_dcf_rows(conn, list(bench_meta))
    except sqlite3.Error:
        return ()
    finally:
        conn.close()

    out: list[BenchCandidateItem] = []
    for t, row in dcfs.items():
        if _is_dcf_sanity_flagged(getattr(row, "sanity_flag", None)):
            continue
        rew = scenario_reward(
            price=row.live_price,
            base_fv=row.npv_per_share,
            snapshot_json=row.assumption_snapshot_json,
        )
        if rew is None:
            continue
        out.append(
            BenchCandidateItem(
                ticker=t.upper(),
                list_type=bench_meta.get(t.upper(), "evaluation"),
                dcf_expected_upside_pct=round(rew.expected_upside * 100.0, 1),
                dcf_bear_pct=round(rew.bear_upside * 100.0, 1)
                if rew.bear_upside is not None
                else None,
                dcf_bull_pct=round(rew.bull_upside * 100.0, 1)
                if rew.bull_upside is not None
                else None,
                valuation_date=row.valuation_date,
            )
        )
    out.sort(key=lambda c: (-c.dcf_expected_upside_pct, c.ticker))
    return tuple(out[:5])


def _build_triage_queue(
    *,
    hybrid_stresses: Sequence[StressScenarioSummaryRow],
    holding_triage: Sequence[HoldingTriageRow],
    tax_readiness: TaxReadinessSummary,
    lookthrough_overlaps: Sequence[LookThroughOverlapRow],
) -> tuple[TriageActionItem, ...]:
    """Synthesize top 3-6 concise immediate PM triage items from live findings."""
    items: list[TriageActionItem] = []
    for h in holding_triage:
        if h.thesis_verdict == "BREACH":
            items.append(
                TriageActionItem(
                    severity="bad",
                    category="Thesis Breach",
                    headline=f"Resolve {h.ticker} ({h.weight_pct:.1f}% wt) BREACH",
                    detail=f"{h.breached_rules_count or 1} breached rule(s) — explicit exit or re-underwrite review.",
                )
            )
    blind_spots = [s for s in hybrid_stresses if s.is_blind_spot]
    if blind_spots:
        worst = blind_spots[0]
        items.append(
            TriageActionItem(
                severity="bad",
                category="Macro Blind Spot",
                headline=f"{len(blind_spots)} unhedged stress blind spot(s): {worst.name}",
                detail=f"{worst.book_impact_pct:+.1f}% NAV hit with only +{worst.stabilizer_offset_pct:.1f}% stabilizer offset.",
            )
        )
    for h in holding_triage:
        if h.thesis_verdict == "WARN" or (
            h.hist_percentile_pct is not None
            and h.hist_percentile_pct >= 85.0
            and (h.dcf_base_upside_pct or 0.0) < 0.0
        ):
            items.append(
                TriageActionItem(
                    severity="warn",
                    category="Expectation / Thesis",
                    headline=f"Underwrite {h.ticker} ({h.weight_pct:.1f}% wt)",
                    detail=" · ".join(h.attention_reasons[:3])
                    or "Flagged valuation or thesis watch.",
                )
            )
    for h in holding_triage:
        if (
            h.lookthrough_weight_pct >= TRIM_ASSESSMENT_THRESHOLD_PCT
            and h.thesis_verdict != "BREACH"
        ):
            items.append(
                TriageActionItem(
                    severity="warn",
                    category="Concentration",
                    headline=f"Assess {h.ticker} {h.lookthrough_weight_pct:.1f}% look-through vs 12% cap",
                    detail=f"Direct {h.weight_pct:.1f}% wt ({h.concentration_zone}); confirm hold-vs-trim.",
                )
            )
    for ov in lookthrough_overlaps:
        if ov.observed_overlap_pct >= 15.0:
            items.append(
                TriageActionItem(
                    severity="warn",
                    category="ETF Overlap",
                    headline=f"{ov.etf_ticker} carries {ov.observed_overlap_pct:.1f}% observed active overlap",
                    detail="Verify whether passive sleeve duplicates active bets.",
                )
            )
    if tax_readiness.unverified_pct > 0.0:
        unv_names = [r.ticker for r in tax_readiness.rows if r.tax_status == "tax_unverified"][:3]
        items.append(
            TriageActionItem(
                severity="warn",
                category="Tax Verification",
                headline=f"Verify cost basis on {tax_readiness.unverified_pct:.1f}% of book",
                detail=f"Quarantined ({', '.join(unv_names)}) — never assume $0 tax before taxable trim.",
            )
        )
    if not items:
        items.append(
            TriageActionItem(
                severity="ok",
                category="Posture",
                headline="No acute thesis breaches or unhedged blind spots flagged",
                detail="Verify data receipts for any partial/unavailable coverage.",
            )
        )
    return tuple(items[:6])


def build_portfolio_positioning_report(
    *,
    repo_root: Path,
    db_path: Path | None,
    live_portfolio: LivePortfolio | None = None,
    transactions: Sequence[LiveTransaction] | None = None,
    analytics: PortfolioAnalytics | None = None,
    allocation: PortfolioAllocationProjection | None = None,
    as_of: date | None = None,
    now: datetime | None = None,
) -> PortfolioPositioningReport:
    """Assemble the complete headless Portfolio Positioning & Risk report."""
    stamp = now or datetime.now(UTC)
    stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)

    weights, weights_source, weights_as_of = _resolve_weights(repo_root, live_portfolio)
    sleeves = _classify_sleeves(weights, db_path)
    non_cash = {
        t.upper(): w for t, w in weights.items() if w > 0.0 and t.upper() not in _CASH_TICKERS
    }

    coverage = CoverageSummary(
        weights_source=weights_source,
        weights_as_of=weights_as_of,
        holdings_count=sum(1 for w in weights.values() if w > 0.0),
        non_cash_weight_pct=round(sum(non_cash.values()) * 100.0, 2),
        cash_weight_pct=round(sleeves.cash_pct, 2),
        live_tracker_available=bool(live_portfolio is not None and live_portfolio.available),
    )

    economic_engines = _build_economic_engines(db_path, repo_root, non_cash)
    revenue_geography = _build_revenue_geography(db_path, repo_root, sleeves, weights)
    macro_shocks = _build_macro_shocks(db_path, weights)
    valuation_mos = build_valuation_comparison(repo_root, db_path, weights)
    drawdown_risk = _build_drawdown_tail(repo_root, db_path, weights, analytics)
    tactical_regime = build_tactical_regime(repo_root, db_path, weights)
    crisis_replays = build_crisis_replays(repo_root, weights)
    down_day_corr = build_down_day_correlation(repo_root, weights)
    failure_clusters = build_failure_mode_clusters(repo_root, db_path, weights, sleeves)
    forward_stresses = build_forward_stress_matrix(
        valuation_mos=valuation_mos,
        crisis_replays=crisis_replays,
        failure_clusters=failure_clusters,
    )

    if live_portfolio is not None:
        tax_ladder = build_tax_funding_ladder(
            live_portfolio, transactions, repo_root=repo_root, today=as_of or stamp.date()
        )
    else:
        tax_ladder = TaxFundingLadder(
            available=False,
            reason="live tracker positions/accounts not attached (run with --api-url to include lot tax ladder)",
        )
    reconciliation = _build_reconciliation(allocation)

    eval_day = as_of or stamp.date()
    lookthrough_overlaps, effective_exposures = _build_lookthrough_overlaps(
        db_path, sleeves, weights
    )
    hybrid_stresses = _build_hybrid_stresses(
        sleeves=sleeves,
        valuation_mos=valuation_mos,
        failure_clusters=failure_clusters,
        forward_stresses=forward_stresses,
        macro_shocks=macro_shocks,
    )
    holding_triage = _build_holding_triage(
        repo_root=repo_root,
        db_path=db_path,
        sleeves=sleeves,
        weights=weights,
        drawdown_risk=drawdown_risk,
        valuation_mos=valuation_mos,
        effective_exposures=effective_exposures,
        today=eval_day,
    )
    tax_readiness = _build_tax_readiness(
        repo_root=repo_root,
        weights=weights,
        sleeves=sleeves,
        live_portfolio=live_portfolio,
        transactions=transactions,
        tax_ladder=tax_ladder,
        today=eval_day,
    )
    bench_candidates = _build_bench_candidates(
        db_path, {t.upper() for t, w in weights.items() if w > 0.0}
    )
    triage_queue = _build_triage_queue(
        hybrid_stresses=hybrid_stresses,
        holding_triage=holding_triage,
        tax_readiness=tax_readiness,
        lookthrough_overlaps=lookthrough_overlaps,
    )

    receipts = (
        _receipt(
            "weights",
            "ok" if weights else "unavailable",
            f"source={weights_source}, holdings={coverage.holdings_count}, as_of={weights_as_of or 'n/a'}",
        ),
        _receipt(
            "economic_engines",
            "ok"
            if economic_engines.factor_availability == "full" and economic_engines.business_factors
            else "partial"
            if economic_engines.business_factors or economic_engines.correlation_clusters
            else "unavailable",
            f"factor_coverage={economic_engines.factor_coverage_pct:.1f}%, clusters={len(economic_engines.correlation_clusters)}",
        ),
        _receipt(
            "revenue_geography",
            "ok"
            if revenue_geography.active_revenue_shares_pct
            and revenue_geography.active_unattributed_weight_pct == 0
            else "partial"
            if revenue_geography.active_revenue_shares_pct or revenue_geography.etf_country_baskets
            else "unavailable",
            f"active_dims={len(revenue_geography.active_revenue_shares_pct)}, etf_baskets={len(revenue_geography.etf_country_baskets)}",
        ),
        _receipt(
            "macro_shocks",
            "ok"
            if macro_shocks.scenarios
            and not macro_shocks.missing_sensitivity_tickers
            and any(s.book_impact_pct is not None for s in macro_shocks.scenarios)
            else "partial"
            if any(s.book_impact_pct is not None for s in macro_shocks.scenarios)
            else "unavailable",
            f"scenarios={len(macro_shocks.scenarios)}, missing_tickers={len(macro_shocks.missing_sensitivity_tickers)}",
        ),
        _receipt(
            "valuation_mos",
            "ok"
            if valuation_mos.passive_sleeves
            and valuation_mos.active_book.weighted_dcf_expected_upside_pct is not None
            else "partial"
            if valuation_mos.passive_sleeves
            or valuation_mos.active_book.weighted_dcf_expected_upside_pct is not None
            else "unavailable",
            f"sleeves={len(valuation_mos.passive_sleeves)}, active_modeled={valuation_mos.active_book.modeled_weight_pct:.1f}%",
        ),
        _receipt(
            "tactical_regime",
            "ok"
            if tactical_regime.factor_regime != "unavailable"
            and tactical_regime.macro_backdrop.credit_regime != "unavailable"
            else "partial"
            if tactical_regime.factor_regime != "unavailable"
            or any(p.latest_value is not None for p in tactical_regime.macro_backdrop.strip)
            else "unavailable",
            f"factor_regime={tactical_regime.factor_regime}, credit={tactical_regime.macro_backdrop.credit_regime}",
        ),
        _receipt(
            "tax_ladder",
            "ok" if tax_ladder.available else "unavailable",
            "live tracker positions + lots evaluated"
            if tax_ladder.available
            else (tax_ladder.reason or "unavailable"),
        ),
        _receipt(
            "crisis_lab",
            "ok"
            if any(c.available for c in crisis_replays) and down_day_corr.available
            else "partial"
            if any(c.available for c in crisis_replays) or failure_clusters
            else "unavailable",
            f"replays={sum(1 for c in crisis_replays if c.available)}/{len(crisis_replays)}, "
            f"down_corr={'ok' if down_day_corr.available else 'unavailable'}, "
            f"clusters={len(failure_clusters)}",
        ),
    )

    as_of_str = (as_of or stamp.date()).isoformat()
    if weights_as_of and as_of is None:
        as_of_str = weights_as_of
    elif tactical_regime.as_of and as_of is None:
        as_of_str = tactical_regime.as_of

    return PortfolioPositioningReport(
        as_of=as_of_str,
        generated_at=stamp.isoformat(timespec="seconds"),
        coverage=coverage,
        sleeves=sleeves,
        economic_engines=economic_engines,
        revenue_geography=revenue_geography,
        macro_shocks=macro_shocks,
        valuation_mos=valuation_mos,
        drawdown_risk=drawdown_risk,
        tactical_regime=tactical_regime,
        tax_ladder=tax_ladder,
        reconciliation=reconciliation,
        crisis_replays=crisis_replays,
        down_day_corr=down_day_corr,
        failure_clusters=failure_clusters,
        forward_stresses=forward_stresses,
        lookthrough_overlaps=lookthrough_overlaps,
        effective_exposures=effective_exposures,
        hybrid_stresses=hybrid_stresses,
        holding_triage=holding_triage,
        tax_readiness=tax_readiness,
        bench_candidates=bench_candidates,
        triage_queue=triage_queue,
        data_receipts=receipts,
    )
