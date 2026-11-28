"""Historical Crisis Replays, Down-Day Correlation, Primary Failure-Mode Clusters,
and Forward Stress Matrix (zero network, disk-cache + read-only DB only).
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

import numpy as np
from pydantic import BaseModel, ConfigDict

from allocation.index_valuation import ValuationMosComparison
from allocation.price_history import build_aligned_returns, daily_log_returns, load_daily_closes
from dcf.latest import latest_dcf_rows
from dcf.scenario_reward import scenario_reward
from sqlite_runtime import SQLiteConnectionRole, connect_sqlite

if TYPE_CHECKING:
    from allocation.positioning_report import SleeveBreakdown

__all__ = [
    "CRISIS_REGIMES",
    "CrisisContributorRow",
    "CrisisReplayResult",
    "DownDayCorrelationRead",
    "FailureClusterRow",
    "ForwardStressRow",
    "build_crisis_replays",
    "build_down_day_correlation",
    "build_failure_mode_clusters",
    "build_forward_stress_matrix",
]

_CASH_TICKERS = frozenset({"SGOV", "FDRXX", "BIL", "SHV", "USD", "CASH", "CURRENCY", "CUR:USD"})

# 4 canonical historical equity drawdown regimes.
CRISIS_REGIMES: tuple[tuple[str, str, date, date, str], ...] = (
    (
        "bear_2022",
        "2022 Rate Bear",
        date(2022, 1, 3),
        date(2022, 10, 12),
        "Fed +300bps tightening shock; long-duration & EM growth de-rated",
    ),
    (
        "covid_2020",
        "Q1 2020 COVID",
        date(2020, 2, 19),
        date(2020, 3, 23),
        "Sudden global liquidity dash & travel/commerce freeze",
    ),
    (
        "q4_2018",
        "Q4 2018 Tightening",
        date(2018, 9, 20),
        date(2018, 12, 24),
        "QT autopilot & global manufacturing PMI slowdown",
    ),
    (
        "yen_2024",
        "Aug 2024 Carry Unwind",
        date(2024, 7, 16),
        date(2024, 8, 5),
        "BoJ hike + crowded momentum/semiconductor deleveraging",
    ),
)

_FACTOR_TO_CLUSTER: dict[str, tuple[str, str]] = {
    "Brazil consumer credit": (
        "LatAm Digital & Credit",
        "Brazil/LatAm credit cycle, Selic rates & local FX",
    ),
    "LatAm consumer/FX": (
        "LatAm Digital & Credit",
        "LatAm e-commerce/payments demand, local rates & FX",
    ),
    "Mexico expansion": (
        "LatAm Digital & Credit",
        "Mexico consumer lending & logistics expansion",
    ),
    "US enterprise IT budgets": (
        "High-Multiple Cloud / SW",
        "Enterprise IT spend, seat growth & duration compression",
    ),
    "cybersecurity/data-resilience": (
        "High-Multiple Cloud / SW",
        "Enterprise cyber/SaaS multiples, SBC & rate sensitivity",
    ),
    "life sciences cloud software": (
        "High-Multiple Cloud / SW",
        "Pharma R&D IT budgets & SaaS multiple sensitivity",
    ),
    "alternative-asset fundraising": (
        "Real Assets, Travel & Energy",
        "CRE/infra carry, fundraising & long-end rates",
    ),
    "global travel demand": (
        "Real Assets, Travel & Energy",
        "Global leisure/mobility demand & take rates",
    ),
    "rides/delivery marketplace": (
        "Real Assets, Travel & Energy",
        "Urban mobility, take rates & AV competition",
    ),
    "GLP-1/obesity reimbursement": (
        "Healthcare / Pharma Single",
        "GLP-1 volume/pricing, payer access & pipeline",
    ),
    "insulin/diabetes pricing": (
        "Healthcare / Pharma Single",
        "Diabetes care pricing & reimbursement policy",
    ),
    "AI capex/data-volume": (
        "AI / Foundry & Data Infra",
        "Global AI capex cycle & data-infrastructure demand",
    ),
    "digital ad spend": (
        "Digital Ads & Platforms",
        "Digital ad budgets & platform engagement",
    ),
    "SMB web/e-commerce": (
        "Digital Ads & Platforms",
        "SMB formation & commerce tooling spend",
    ),
    "rates/duration": (
        "High-Multiple Cloud / SW",
        "Discount-rate duration sensitivity",
    ),
}

_DEFAULT_TICKER_CLUSTER: dict[str, tuple[str, str]] = {
    "VTI": ("US Broad & Cap-Weight Beta", "US nominal growth & cap-weighted beta"),
    "SPY": ("US Broad & Cap-Weight Beta", "US S&P 500 mega-cap concentration & ERP"),
    "VOO": ("US Broad & Cap-Weight Beta", "US S&P 500 mega-cap concentration & ERP"),
    "QQQ": ("US Broad & Cap-Weight Beta", "US mega-cap tech/growth multiple beta"),
    "RSP": ("US Equal-Wt & Cyclical Value", "US equal-weight industrial & mid-cap breadth"),
    "AVUV": ("US Equal-Wt & Cyclical Value", "US small-cap value & refinancing credit spreads"),
    "IWM": ("US Equal-Wt & Cyclical Value", "US small-cap cyclical & credit sensitivity"),
    "AVDV": ("EM & Ex-US Value / Cyclicals", "Int'l developed small-cap value & EUR/JPY/GBP FX"),
    "AVDE": ("EM & Ex-US Value / Cyclicals", "Int'l developed large-cap value & ex-US rates"),
    "FLKR": ("EM & Ex-US Value / Cyclicals", "Korea semis/autos/chaebol export cycle & KRW"),
    "VWO": ("EM & Ex-US Value / Cyclicals", "Broad emerging-market growth & USD cycle"),
    "VDE": ("Real Assets, Travel & Energy", "Crude/natgas curve & upstream energy capex"),
    "XLE": ("Real Assets, Travel & Energy", "Energy commodities & refining margins"),
    "MELI": ("LatAm Digital & Credit", "LatAm e-commerce/payments & fintech credit"),
    "NU": ("LatAm Digital & Credit", "Brazil/MX consumer credit, Selic & BRL FX"),
    "BN": ("Real Assets, Travel & Energy", "CRE/infra asset carry, fundraising & long yields"),
    "BKNG": ("Real Assets, Travel & Energy", "Global leisure travel & consumer discretionary"),
    "UBER": ("Real Assets, Travel & Energy", "Mobility/delivery demand & AV disintermediation"),
    "RBRK": ("High-Multiple Cloud / SW", "Enterprise cyber/SaaS multiples, SBC & rate sensitivity"),
    "NOW": ("High-Multiple Cloud / SW", "Enterprise IT spend & SaaS multiple compression"),
    "VEEV": ("High-Multiple Cloud / SW", "Life-sciences IT spend & multiple sensitivity"),
    "NVO": ("Healthcare / Pharma Single", "GLP-1 volume/pricing & payer reimbursement"),
    "TSM": ("AI / Foundry & Data Infra", "Global AI capex cycle & Taiwan Strait geopolitics"),
}


class CrisisContributorRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    weight_pct: float
    window_return_pct: float | None = None
    nav_contrib_pct: float | None = None
    covered: bool = True


class CrisisReplayResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    crisis_id: str
    label: str
    start_date: str
    end_date: str
    description: str
    available: bool
    coverage_pct: float = 0.0
    missing_tickers: tuple[str, ...] = ()
    book_dd_pct: float | None = None
    spy_dd_pct: float | None = None
    qqq_dd_pct: float | None = None
    spread_vs_spy_bps: int | None = None
    dates: tuple[str, ...] = ()
    book_path: tuple[float, ...] = ()
    spy_path: tuple[float, ...] = ()
    contributors: tuple[CrisisContributorRow, ...] = ()
    reason: str | None = None


class DownDayCorrelationRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    available: bool
    n_stress_days: int = 0
    spy_cutoff_pct: float | None = None
    tickers: tuple[str, ...] = ()
    matrix: tuple[tuple[float | None, ...], ...] = ()
    reason: str | None = None


class FailureClusterRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cluster: str
    weight_pct: float
    bear_nav_hit_pct: float
    driver: str
    members: tuple[tuple[str, float], ...] = ()
    bear_basis: str = "Mixed"


class ForwardStressRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario_id: str
    name: str
    nav_hit_pct: float
    basis: str


def _window_slice(
    closes: Sequence[tuple[date, float]], start_d: date, end_d: date
) -> list[tuple[date, float]]:
    return [(d, v) for d, v in closes if start_d <= d <= end_d and v > 0.0 and math.isfinite(v)]


def _price_on_or_before(series: Sequence[tuple[date, float]], target_d: date) -> float:
    # Series is ascending and has at least 1 row starting within <= 10d of window start.
    px = series[0][1]
    for d, v in series:
        if d <= target_d:
            px = v
        else:
            break
    return px


def build_crisis_replays(
    repo_root: Path, weights: Mapping[str, float]
) -> tuple[CrisisReplayResult, ...]:
    """Compute historical cumulative book-vs-SPY crisis replays off local caches."""
    pos_weights = {t.upper(): float(w) for t, w in weights.items() if w > 0.0}
    if not pos_weights:
        return tuple(
            CrisisReplayResult(
                crisis_id=cid,
                label=lbl,
                start_date=sd.isoformat(),
                end_date=ed.isoformat(),
                description=desc,
                available=False,
                reason="no portfolio weights available",
            )
            for cid, lbl, sd, ed, desc in CRISIS_REGIMES
        )

    total_w = sum(pos_weights.values())
    norm_weights = {t: (w / total_w) * 100.0 for t, w in pos_weights.items()} if total_w > 0 else {}

    all_tickers = sorted({*norm_weights, "SPY", "QQQ"})
    closes_map: dict[str, list[tuple[date, float]]] = {
        t: load_daily_closes(t, repo_root) for t in all_tickers
    }

    results: list[CrisisReplayResult] = []
    for cid, lbl, sd, ed, desc in CRISIS_REGIMES:
        spy_win = _window_slice(closes_map.get("SPY", ()), sd, ed)
        if len(spy_win) < 2 or spy_win[0][0] > sd + timedelta(days=10):
            results.append(
                CrisisReplayResult(
                    crisis_id=cid,
                    label=lbl,
                    start_date=sd.isoformat(),
                    end_date=ed.isoformat(),
                    description=desc,
                    available=False,
                    reason="SPY 10y price history missing for window — run fetch_factor_proxies.py --period 10y",
                )
            )
            continue

        spy_dd = round((spy_win[-1][1] / spy_win[0][1] - 1.0) * 100.0, 1)
        qqq_win = _window_slice(closes_map.get("QQQ", ()), sd, ed)
        qqq_dd = (
            round((qqq_win[-1][1] / qqq_win[0][1] - 1.0) * 100.0, 1)
            if len(qqq_win) >= 2 and qqq_win[0][0] <= sd + timedelta(days=10)
            else None
        )

        contribs: list[CrisisContributorRow] = []
        covered_w = 0.0
        weighted_pain_raw = 0.0
        cov_equity_series: dict[str, list[tuple[date, float]]] = {}
        cash_no_ts_w = 0.0
        missing: list[str] = []

        for t, w_pct in sorted(norm_weights.items(), key=lambda kv: (-kv[1], kv[0])):
            t_win = _window_slice(closes_map.get(t, ()), sd, ed)
            has_full_win = len(t_win) >= 2 and t_win[0][0] <= sd + timedelta(days=10)
            if t in _CASH_TICKERS:
                covered_w += w_pct
                if has_full_win:
                    ret_pct = round((t_win[-1][1] / t_win[0][1] - 1.0) * 100.0, 1)
                    cov_equity_series[t] = t_win
                else:
                    ret_pct = 0.0
                    cash_no_ts_w += w_pct
                nav_bp = round((w_pct / 100.0) * ret_pct, 2)
                weighted_pain_raw += nav_bp
                contribs.append(
                    CrisisContributorRow(
                        ticker=t,
                        weight_pct=round(w_pct, 2),
                        window_return_pct=ret_pct,
                        nav_contrib_pct=nav_bp,
                        covered=True,
                    )
                )
            elif has_full_win:
                ret_pct = round((t_win[-1][1] / t_win[0][1] - 1.0) * 100.0, 1)
                covered_w += w_pct
                cov_equity_series[t] = t_win
                nav_bp = round((w_pct / 100.0) * ret_pct, 2)
                weighted_pain_raw += nav_bp
                contribs.append(
                    CrisisContributorRow(
                        ticker=t,
                        weight_pct=round(w_pct, 2),
                        window_return_pct=ret_pct,
                        nav_contrib_pct=nav_bp,
                        covered=True,
                    )
                )
            else:
                missing.append(t)
                contribs.append(
                    CrisisContributorRow(
                        ticker=t,
                        weight_pct=round(w_pct, 2),
                        window_return_pct=None,
                        nav_contrib_pct=None,
                        covered=False,
                    )
                )

        if covered_w < 30.0 or not cov_equity_series:
            results.append(
                CrisisReplayResult(
                    crisis_id=cid,
                    label=lbl,
                    start_date=sd.isoformat(),
                    end_date=ed.isoformat(),
                    description=desc,
                    available=False,
                    coverage_pct=round(covered_w, 1),
                    missing_tickers=tuple(missing),
                    spy_dd_pct=spy_dd,
                    qqq_dd_pct=qqq_dd,
                    reason=f"covered weight {covered_w:.1f}% below 30% minimum",
                )
            )
            continue

        denom = sum(norm_weights[t] for t in cov_equity_series) + cash_no_ts_w
        if denom <= 0.0:
            continue

        dates_out: list[str] = []
        book_path_out: list[float] = []
        spy_path_out: list[float] = []
        spy_p0 = spy_win[0][1]
        base_px_by_t = {
            t: _price_on_or_before(ser, spy_win[0][0]) for t, ser in cov_equity_series.items()
        }

        for d_pt, spy_px in spy_win:
            spy_ret = (spy_px / spy_p0 - 1.0) * 100.0
            book_num = 0.0
            for t, ser in cov_equity_series.items():
                px = _price_on_or_before(ser, d_pt)
                t_ret = (px / base_px_by_t[t] - 1.0) * 100.0
                book_num += norm_weights[t] * t_ret
            book_val = book_num / denom
            if math.isfinite(book_val) and math.isfinite(spy_ret):
                dates_out.append(d_pt.isoformat())
                book_path_out.append(round(book_val, 2))
                spy_path_out.append(round(spy_ret, 2))

        renorm_dd = round(weighted_pain_raw / (covered_w / 100.0), 1)
        covered_contribs = sorted(
            [c for c in contribs if c.covered and c.nav_contrib_pct is not None],
            key=lambda c: c.nav_contrib_pct if c.nav_contrib_pct is not None else 0.0,
        )
        uncovered_contribs = [c for c in contribs if not c.covered]

        results.append(
            CrisisReplayResult(
                crisis_id=cid,
                label=lbl,
                start_date=sd.isoformat(),
                end_date=ed.isoformat(),
                description=desc,
                available=True,
                coverage_pct=round(covered_w, 1),
                missing_tickers=tuple(missing),
                book_dd_pct=renorm_dd,
                spy_dd_pct=spy_dd,
                qqq_dd_pct=qqq_dd,
                spread_vs_spy_bps=round((renorm_dd - spy_dd) * 100.0),
                dates=tuple(dates_out),
                book_path=tuple(book_path_out),
                spy_path=tuple(spy_path_out),
                contributors=tuple([*covered_contribs, *uncovered_contribs]),
            )
        )

    return tuple(results)


def build_down_day_correlation(
    repo_root: Path,
    weights: Mapping[str, float],
    *,
    max_tickers: int = 10,
    lookback_obs: int = 504,
    quantile: float = 0.10,
    min_stress_days: int = 15,
) -> DownDayCorrelationRead:
    """Pairwise correlation on the worst `quantile` SPY daily sessions."""
    non_cash = sorted(
        [
            (t.upper(), float(w))
            for t, w in weights.items()
            if w > 0.0 and t.upper() not in _CASH_TICKERS
        ],
        key=lambda kv: (-kv[1], kv[0]),
    )
    selected = [t for t, _ in non_cash[:max_tickers]]
    if "SPY" not in selected:
        selected.append("SPY")

    rets_by_t: dict[str, dict[date, float]] = {}
    for t in selected:
        closes = load_daily_closes(t, repo_root)
        rets = daily_log_returns(closes)
        if rets:
            rets_by_t[t] = rets

    if "SPY" not in rets_by_t or len(rets_by_t) < 2:
        return DownDayCorrelationRead(
            available=False,
            reason="need SPY and at least 1 held equity series on disk",
        )

    aligned = build_aligned_returns(rets_by_t, lookback_obs=lookback_obs, min_overlap_obs=120)
    if aligned is None or "SPY" not in aligned.tickers:
        return DownDayCorrelationRead(
            available=False,
            reason="insufficient overlapping daily return history (>=120d) for down-day correlation",
        )

    spy_idx = aligned.tickers.index("SPY")
    spy_col = aligned.matrix[:, spy_idx]
    q_val = float(np.quantile(spy_col, quantile))
    mask = spy_col <= q_val
    stress_mat = aligned.matrix[mask, :]
    n_stress = int(stress_mat.shape[0])
    if n_stress < min_stress_days:
        return DownDayCorrelationRead(
            available=False,
            n_stress_days=n_stress,
            reason=f"only {n_stress} worst-decile SPY sessions (need {min_stress_days})",
        )

    # Order tickers by portfolio weight desc, keeping SPY last, dropping constant columns.
    weight_lookup = dict(non_cash)
    ordered_src_indices = [
        i
        for i, _t in sorted(
            enumerate(aligned.tickers),
            key=lambda kv: (kv[1] == "SPY", -weight_lookup.get(kv[1], 0.0), kv[1]),
        )
    ]
    valid_cols = [idx for idx in ordered_src_indices if float(np.std(stress_mat[:, idx])) > 1e-10]
    if len(valid_cols) < 2:
        return DownDayCorrelationRead(
            available=False,
            n_stress_days=n_stress,
            reason="fewer than 2 non-degenerate series on stress days",
        )

    sub = stress_mat[:, valid_cols]
    corr = np.clip(np.corrcoef(sub, rowvar=False), -1.0, 1.0)
    corr_list = cast("list[list[float]]", corr.tolist())
    out_tickers = tuple(aligned.tickers[i] for i in valid_cols)
    rows_out = tuple(
        tuple(
            round(float(corr_list[r_i][c_i]), 2)
            if math.isfinite(float(corr_list[r_i][c_i]))
            else None
            for c_i in range(len(valid_cols))
        )
        for r_i in range(len(valid_cols))
    )
    spy_cutoff_pct = round((math.exp(q_val) - 1.0) * 100.0, 2)

    return DownDayCorrelationRead(
        available=True,
        n_stress_days=n_stress,
        spy_cutoff_pct=spy_cutoff_pct,
        tickers=out_tickers,
        matrix=rows_out,
    )


def _read_cluster_overrides(repo_root: Path) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    cfg_path = repo_root / "data" / "failure_clusters.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in cast("dict[str, object]", raw).items():
                if isinstance(v, dict):
                    vd = cast("dict[str, object]", v)
                    cl = vd.get("cluster")
                    dr = vd.get("driver") or ""
                    if isinstance(cl, str) and cl.strip():
                        out[k.upper()] = (cl.strip(), str(dr))
                elif isinstance(v, str) and v.strip():
                    out[k.upper()] = (v.strip(), "Owner-assigned cluster")
    except (OSError, ValueError):
        pass

    mt_dir = repo_root / "micro_thesis" / "holdings"
    if mt_dir.is_dir():
        for fp in mt_dir.glob("*.json"):
            try:
                raw_m = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw_m, dict):
                continue
            m = cast("dict[str, object]", raw_m)
            cl = m.get("failure_cluster")
            if isinstance(cl, str) and cl.strip():
                t = fp.stem.upper()
                if t not in out:
                    dr = m.get("key_driver") or "Thesis cluster assignment"
                    out[t] = (cl.strip(), str(dr)[:140])
    return out


def _two_year_max_dd_pct(repo_root: Path, ticker: str) -> float | None:
    closes = load_daily_closes(ticker, repo_root)[-504:]
    if len(closes) < 20:
        return None
    vals = np.array([v for _, v in closes], dtype=np.float64)
    peaks = np.maximum.accumulate(vals)
    dd = np.min((vals / peaks) - 1.0) * 100.0
    return round(float(dd), 1) if math.isfinite(float(dd)) else None


def build_failure_mode_clusters(
    repo_root: Path,
    db_path: Path | None,
    weights: Mapping[str, float],
    sleeves: SleeveBreakdown,
) -> tuple[FailureClusterRow, ...]:
    """Group every holding into one primary failure-mode cluster (weights sum to 100%)."""
    pos = {t.upper(): float(w) for t, w in weights.items() if w > 0.0}
    if not pos:
        return ()
    total_w = sum(pos.values())
    norm_w = {t: (w / total_w) * 100.0 for t, w in pos.items()}

    overrides = _read_cluster_overrides(repo_root)
    top_bf_by_ticker: dict[str, tuple[str, str]] = {}
    dcf_rows = {}

    if db_path is not None and db_path.is_file():
        try:
            conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
            try:
                dcf_rows = latest_dcf_rows(conn)
                rows = conn.execute(
                    "SELECT ticker, factor, loading, rationale FROM business_factor_exposures "
                    "WHERE is_latest = 1 ORDER BY ticker, loading DESC"
                ).fetchall()
                for row in rows:
                    t = str(row[0]).upper()
                    if t in top_bf_by_ticker:
                        continue
                    factor = str(row[1])
                    mapped = _FACTOR_TO_CLUSTER.get(factor)
                    if mapped is not None:
                        top_bf_by_ticker[t] = mapped
                    else:
                        top_bf_by_ticker[t] = (factor, str(row[3] or factor)[:120])
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    passive_set = set(sleeves.passive_tickers)
    cash_set = set(sleeves.cash_tickers) | _CASH_TICKERS

    groups: dict[str, dict[str, object]] = {}
    for t, w_pct in sorted(norm_w.items(), key=lambda kv: (-kv[1], kv[0])):
        if t in overrides:
            cluster_name, driver = overrides[t]
        elif t in cash_set:
            cluster_name, driver = (
                "T-Bills & Liquidity",
                "Front-end Treasury / MMF carry (beta 0)",
            )
        elif t in top_bf_by_ticker:
            cluster_name, driver = top_bf_by_ticker[t]
        elif t in _DEFAULT_TICKER_CLUSTER:
            cluster_name, driver = _DEFAULT_TICKER_CLUSTER[t]
        elif t in passive_set:
            cluster_name, driver = ("Broad Index & Factor ETFs", "Passive index/factor beta")
        else:
            cluster_name, driver = ("Other Single-Name", "Idiosyncratic equity risk")

        # Determine single-name DCF bear or passive 2Y max DD proxy
        bear_pct: float = 0.0
        used_dcf = False
        if t in cash_set:
            bear_pct = 0.0
        elif t in dcf_rows and not dcf_rows[t].sanity_flag:
            rw = scenario_reward(
                price=dcf_rows[t].live_price,
                base_fv=dcf_rows[t].npv_per_share,
                snapshot_json=dcf_rows[t].assumption_snapshot_json,
            )
            if rw is not None and rw.bear_upside is not None:
                bear_pct = rw.bear_upside * 100.0
                used_dcf = True
        if not used_dcf and t not in cash_set:
            dd2y = _two_year_max_dd_pct(repo_root, t)
            bear_pct = dd2y if dd2y is not None else -20.0

        nav_hit = (w_pct / 100.0) * bear_pct
        grp = groups.setdefault(
            cluster_name,
            {
                "weight_pct": 0.0,
                "bear_nav_hit_pct": 0.0,
                "driver": driver,
                "members": [],
                "dcf_members": 0,
                "proxy_members": 0,
            },
        )
        grp["weight_pct"] = float(cast("float", grp["weight_pct"])) + w_pct
        grp["bear_nav_hit_pct"] = float(cast("float", grp["bear_nav_hit_pct"])) + nav_hit
        cast("list[tuple[str, float]]", grp["members"]).append((t, round(w_pct, 1)))
        if used_dcf:
            grp["dcf_members"] = int(cast("int", grp["dcf_members"])) + 1
        elif t not in cash_set:
            grp["proxy_members"] = int(cast("int", grp["proxy_members"])) + 1

    out: list[FailureClusterRow] = []
    for cl_name, g in sorted(
        groups.items(), key=lambda kv: (-float(cast("float", kv[1]["weight_pct"])), kv[0])
    ):
        dcf_n = int(cast("int", g["dcf_members"]))
        prox_n = int(cast("int", g["proxy_members"]))
        if "Liquidity" in cl_name:
            basis = "Cash (0% bear)"
        elif dcf_n > 0 and prox_n == 0:
            basis = "DCF Bear"
        elif dcf_n > 0 and prox_n > 0:
            basis = "DCF Bear + 2Y DD Proxy"
        else:
            basis = "2Y Max DD Proxy"
        out.append(
            FailureClusterRow(
                cluster=cl_name,
                weight_pct=round(float(cast("float", g["weight_pct"])), 1),
                bear_nav_hit_pct=round(float(cast("float", g["bear_nav_hit_pct"])), 1),
                driver=str(g["driver"]),
                members=tuple(cast("list[tuple[str, float]]", g["members"])),
                bear_basis=basis,
            )
        )
    return tuple(out)


def build_forward_stress_matrix(
    *,
    valuation_mos: ValuationMosComparison,
    crisis_replays: Sequence[CrisisReplayResult],
    failure_clusters: Sequence[FailureClusterRow],
) -> tuple[ForwardStressRow, ...]:
    """Build deterministic forward stress scenarios across bear floors, clusters, and P/E compression."""
    out: list[ForwardStressRow] = []

    if failure_clusters:
        all_bear = round(sum(c.bear_nav_hit_pct for c in failure_clusters), 1)
        out.append(
            ForwardStressRow(
                scenario_id="all_bear_floor",
                name="All-Holdings Bear Floor",
                nav_hit_pct=all_bear,
                basis="DCF Bear fair values on active names + 2Y Max DD proxy on ETFs; Cash 0%",
            )
        )

    c_2022 = next((c for c in crisis_replays if c.crisis_id == "bear_2022" and c.available), None)
    if c_2022 is not None and c_2022.book_dd_pct is not None:
        out.append(
            ForwardStressRow(
                scenario_id="replay_2022",
                name="2022 Rate Bear Replay",
                nav_hit_pct=round(c_2022.book_dd_pct, 1),
                basis=f"Actual {c_2022.start_date}->{c_2022.end_date} path (Cov {c_2022.coverage_pct:.1f}%)",
            )
        )

    # Top-3 Active names hit DCF Bear; rest flat.
    active_bears = [
        h
        for h in valuation_mos.holding_multiples
        if h.sleeve == "active" and h.dcf_bear_downside_pct is not None
    ]
    top3_active = sorted(active_bears, key=lambda h: -h.weight_pct)[:3]
    if top3_active:
        top3_hit = sum(
            (h.weight_pct / 100.0) * (h.dcf_bear_downside_pct or 0.0) for h in top3_active
        )
        top3_w = sum(h.weight_pct for h in top3_active)
        out.append(
            ForwardStressRow(
                scenario_id="top3_active_bear",
                name="Top-3 Active Hit Bear",
                nav_hit_pct=round(top3_hit, 1),
                basis=f"{'+'.join(h.ticker for h in top3_active)} ({top3_w:.1f}% wt) hit DCF Bear; rest flat",
            )
        )

    top_eq_cluster = next(
        (c for c in failure_clusters if "T-Bills" not in c.cluster and c.weight_pct > 0.0),
        None,
    )
    if top_eq_cluster is not None:
        out.append(
            ForwardStressRow(
                scenario_id="top_cluster_30",
                name=f"{top_eq_cluster.cluster} -30%",
                nav_hit_pct=round(-0.30 * top_eq_cluster.weight_pct, 1),
                basis=f"{top_eq_cluster.weight_pct:.1f}% cluster drops 30% on shared factor shock",
            )
        )

    bm = valuation_mos.book_multiples
    if bm.pe_compression_5x_nav_hit_pct is not None and bm.duration_gt_25x_pct > 0.0:
        out.append(
            ForwardStressRow(
                scenario_id="pe_compression_5x",
                name="-5x P/E on >25x Names",
                nav_hit_pct=round(bm.pe_compression_5x_nav_hit_pct, 1),
                basis=f"{bm.duration_gt_25x_pct:.1f}% book above 25x Fwd P/E de-rates by 5 turns",
            )
        )

    return tuple(out)
