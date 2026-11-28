"""Dated index & ETF valuation store + passive-vs-active-vs-cash MoS comparison.

Respects ``directives/etf_data.md``:
- Point-in-time ETF multiples retain their exact source, date, and basis
  (``forward_pe``, ``trailing_pe``, or ``etf_profile``).
- Never fabricates forward P/E from trailing P/E, and never builds a corporate
  DCF for an ETF.
- Failed refreshes preserve the last-good ``data/index_valuations.json`` file.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from dcf.latest import latest_dcf_rows
from dcf.scenario_reward import scenario_reward
from instrument_store import get_etf_profile
from macro_store import latest_series_value
from portfolio_tail_stress import build_tail_stress
from sqlite_runtime import SQLiteConnectionRole, connect_sqlite

__all__ = [
    "DEFAULT_BENCHMARK_SLEEVES",
    "ActiveBookValuationSummary",
    "BookMultiplesSummary",
    "HoldingMultipleRow",
    "IndexValuationEntry",
    "IndexValuationSnapshot",
    "ValuationComparisonRow",
    "ValuationMosComparison",
    "build_valuation_comparison",
    "fetch_etf_valuation_info",
    "load_index_valuation_overrides",
    "load_index_valuations",
    "refresh_index_valuations",
    "store_index_valuations",
    "valuation_cache_path",
    "valuation_override_path",
]

DEFAULT_BENCHMARK_SLEEVES: tuple[tuple[str, str, str], ...] = (
    ("SPY", "S&P 500 (Cap-Weight)", "us_cap_weight"),
    ("QQQ", "Nasdaq 100 (Tech/Growth)", "us_growth"),
    ("RSP", "S&P 500 Equal Weight", "us_equal_weight"),
    ("IWM", "Russell 2000 (Small Cap)", "us_small_cap"),
    ("AVDV", "Intl Small-Cap Value", "intl_value"),
    ("VWO", "Emerging Markets", "emerging_markets"),
    ("VTI", "US Total Market", "us_total_market"),
    ("VOO", "S&P 500 (VOO)", "us_cap_weight"),
    ("FLKR", "South Korea (FLKR)", "single_country_etf"),
    ("SGOV", "0-3M Treasury Bills (Cash)", "cash_proxy"),
)

_BENCHMARK_META: dict[str, tuple[str, str]] = {
    ticker: (label, role) for ticker, label, role in DEFAULT_BENCHMARK_SLEEVES
}
_CASH_PROXY_TICKERS = frozenset(
    {"SGOV", "FDRXX", "BIL", "SHV", "USD", "CASH", "CURRENCY", "CUR:USD"}
)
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
_REL_CACHE = ("data", "index_valuations.json")
_REL_OVERRIDE = ("data", "index_valuation_overrides.json")

InfoLoader = Callable[..., Mapping[str, object]]


class IndexValuationEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    label: str
    sleeve_role: str
    trailing_pe: float | None = None
    forward_pe: float | None = None
    peg_ratio: float | None = None
    peg_basis: Literal["peg_ratio", "trailing_peg"] | None = None
    price_to_sales: float | None = None
    ev_to_fcf: float | None = None
    revenue_growth_pct: float | None = None
    earnings_growth_pct: float | None = None
    distribution_yield_pct: float | None = None
    earnings_yield_pct: float | None = None
    earnings_yield_basis: Literal["forward_pe", "trailing_pe"] | None = None
    source: str
    as_of: date
    captured_at: datetime
    notes: tuple[str, ...] = ()


class IndexValuationSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["index-valuation-snapshot/v1"] = "index-valuation-snapshot/v1"
    captured_at: datetime
    entries: dict[str, IndexValuationEntry] = Field(default_factory=dict)


class ValuationComparisonRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    label: str
    sleeve_role: str
    held_weight_pct: float = 0.0
    pe_ratio: float | None = None
    pe_basis: Literal["forward_pe", "trailing_pe", "etf_profile"] | None = None
    earnings_yield_pct: float | None = None
    distribution_yield_pct: float | None = None
    erp_vs_10y_pct: float | None = None
    real_erp_vs_tips10y_pct: float | None = None
    source: str
    as_of: str | None = None
    notes: tuple[str, ...] = ()


class HoldingMultipleRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    label: str
    sleeve: Literal["active", "passive", "cash"]
    weight_pct: float
    primary_metric: Literal["Fwd P/E", "Trl P/E", "EV/FCF", "P/S", "PEG", "Yield", "N/A"] = "N/A"
    primary_value: float | None = None
    primary_reason: str = ""
    forward_pe: float | None = None
    trailing_pe: float | None = None
    peg_ratio: float | None = None
    peg_basis: Literal["peg_ratio", "trailing_peg"] | None = None
    ev_to_fcf: float | None = None
    price_to_sales: float | None = None
    revenue_growth_pct: float | None = None
    dcf_base_upside_pct: float | None = None
    dcf_bear_downside_pct: float | None = None
    source: str = "unavailable"
    as_of: str | None = None


class BookMultiplesSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    book_harmonic_pe: float | None = None
    active_harmonic_pe: float | None = None
    active_median_peg: float | None = None
    duration_gt_25x_pct: float = 0.0
    duration_15_25x_pct: float = 0.0
    duration_lt_15x_pct: float = 0.0
    cash_zero_dur_pct: float = 0.0
    pe_compression_5x_nav_hit_pct: float | None = None


class ActiveBookValuationSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    modeled_weight_pct: float = 0.0
    weighted_dcf_expected_upside_pct: float | None = None
    all_bears_drawdown_pct: float | None = None
    bears_modeled_weight_pct: float = 0.0
    names_modeled: int = 0
    names_total: int = 0
    spread_vs_spy_earnings_yield_pct: float | None = None
    notes: tuple[str, ...] = ()


class ValuationMosComparison(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    us_10y_pct: float | None = None
    us_10y_as_of: str | None = None
    tips_10y_pct: float | None = None
    tips_10y_as_of: str | None = None
    cash_nominal_yield_pct: float | None = None
    cash_real_yield_pct: float | None = None
    passive_sleeves: tuple[ValuationComparisonRow, ...] = ()
    active_book: ActiveBookValuationSummary = Field(default_factory=ActiveBookValuationSummary)
    holding_multiples: tuple[HoldingMultipleRow, ...] = ()
    book_multiples: BookMultiplesSummary = Field(default_factory=BookMultiplesSummary)
    notes: tuple[str, ...] = ()


def valuation_cache_path(repo_root: Path) -> Path:
    return repo_root.joinpath(*_REL_CACHE)


def valuation_override_path(repo_root: Path) -> Path:
    return repo_root.joinpath(*_REL_OVERRIDE)


def _positive_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def _bounded_float(raw: object, lo: float, hi: float) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < lo or val > hi:
        return None
    return val


def _extract_peg_and_multiples(
    info: Mapping[str, object],
) -> tuple[
    float | None,
    Literal["peg_ratio", "trailing_peg"] | None,
    float | None,
    float | None,
    float | None,
    float | None,
]:
    peg_ratio = _bounded_float(info.get("pegRatio"), 0.05, 20.0)
    peg_basis: Literal["peg_ratio", "trailing_peg"] | None = (
        "peg_ratio" if peg_ratio is not None else None
    )
    if peg_ratio is None:
        trl_peg = _bounded_float(info.get("trailingPegRatio"), 0.05, 20.0)
        if trl_peg is not None:
            peg_ratio = trl_peg
            peg_basis = "trailing_peg"
    price_to_sales = _bounded_float(info.get("priceToSalesTrailing12Months"), 0.05, 200.0)
    ev = _positive_float(info.get("enterpriseValue"))
    fcf = _positive_float(info.get("freeCashflow"))
    ev_to_fcf = (
        round(ev / fcf, 1)
        if (ev is not None and fcf is not None and 0.5 <= (ev / fcf) <= 300.0)
        else None
    )
    rev_g_raw = _bounded_float(info.get("revenueGrowth"), -1.0, 5.0)
    earn_g_raw = _bounded_float(info.get("earningsGrowth"), -2.0, 10.0)
    return (
        round(peg_ratio, 2) if peg_ratio is not None else None,
        peg_basis,
        round(price_to_sales, 2) if price_to_sales is not None else None,
        ev_to_fcf,
        round(rev_g_raw * 100.0, 1) if rev_g_raw is not None else None,
        round(earn_g_raw * 100.0, 1) if earn_g_raw is not None else None,
    )


def _yield_pct(raw: object) -> float | None:
    val = _positive_float(raw)
    if val is None:
        return None
    # yfinance reports `yield` as fraction (0.045) and `dividendYield` often as % (4.5) or fraction.
    # Anything <= 0.25 is fractional yield; convert to percent points.
    return val * 100.0 if val <= 0.25 else val


def _compute_earnings_yield(
    forward_pe: float | None, trailing_pe: float | None
) -> tuple[float | None, Literal["forward_pe", "trailing_pe"] | None]:
    if forward_pe is not None and forward_pe > 0.0:
        return 100.0 / forward_pe, "forward_pe"
    if trailing_pe is not None and trailing_pe > 0.0:
        return 100.0 / trailing_pe, "trailing_pe"
    return None, None


def fetch_etf_valuation_info(ticker: str, *, timeout_seconds: float = 10.0) -> Mapping[str, object]:
    """Fetch Yahoo Finance summary info for an ETF/index proxy; ``{}`` on failure."""
    del timeout_seconds  # yfinance Ticker.info has no direct per-call timeout arg in all versions
    try:
        import yfinance as yf  # type: ignore[import-untyped]
    except ImportError:
        return {}
    try:
        raw = cast("Any", yf).Ticker(ticker.upper()).info
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return cast("dict[str, object]", raw)


def store_index_valuations(repo_root: Path, snapshot: IndexValuationSnapshot) -> Path | None:
    """Persist ``IndexValuationSnapshot`` atomically; no-op on empty entries."""
    if not snapshot.entries:
        return None
    path = valuation_cache_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp", prefix="index_valuations.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(snapshot.model_dump_json(indent=2))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def load_index_valuations(repo_root: Path) -> IndexValuationSnapshot | None:
    path = valuation_cache_path(repo_root)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return IndexValuationSnapshot.model_validate_json(raw)
    except ValueError:
        return None


def load_index_valuation_overrides(repo_root: Path) -> dict[str, IndexValuationEntry]:
    """Load optional owner-supplied dated valuation overrides from ``data/index_valuation_overrides.json``."""
    path = valuation_override_path(repo_root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, IndexValuationEntry] = {}
    now = datetime.now(UTC)
    for key, val in cast("dict[str, object]", raw).items():
        if not isinstance(val, dict):
            continue
        upper = key.upper()
        meta_label, meta_role = _BENCHMARK_META.get(upper, (upper, "passive_etf"))
        payload = cast("dict[str, object]", val)
        forward_pe = _positive_float(payload.get("forward_pe"))
        trailing_pe = _positive_float(payload.get("trailing_pe"))
        peg_ratio = _bounded_float(payload.get("peg_ratio"), 0.05, 20.0)
        price_to_sales = _bounded_float(payload.get("price_to_sales"), 0.05, 200.0)
        ev_to_fcf = _bounded_float(payload.get("ev_to_fcf"), 0.5, 300.0)
        rev_growth = _bounded_float(payload.get("revenue_growth_pct"), -100.0, 500.0)
        dist_yield = _positive_float(payload.get("distribution_yield_pct"))
        ey, basis = _compute_earnings_yield(forward_pe, trailing_pe)
        as_of_raw = payload.get("as_of")
        try:
            as_of_d = date.fromisoformat(str(as_of_raw)[:10]) if as_of_raw else now.date()
        except ValueError:
            as_of_d = now.date()
        out[upper] = IndexValuationEntry(
            ticker=upper,
            label=str(payload.get("label") or meta_label),
            sleeve_role=str(payload.get("sleeve_role") or meta_role),
            trailing_pe=trailing_pe,
            forward_pe=forward_pe,
            peg_ratio=peg_ratio,
            peg_basis="peg_ratio" if peg_ratio is not None else None,
            price_to_sales=price_to_sales,
            ev_to_fcf=ev_to_fcf,
            revenue_growth_pct=rev_growth,
            distribution_yield_pct=dist_yield,
            earnings_yield_pct=ey,
            earnings_yield_basis=basis,
            source="owner_override",
            as_of=as_of_d,
            captured_at=now,
            notes=(str(payload.get("note")),) if payload.get("note") else (),
        )
    return out


def refresh_index_valuations(
    repo_root: Path,
    tickers: Sequence[str] | None = None,
    *,
    info_loader: InfoLoader = fetch_etf_valuation_info,
    now: datetime | None = None,
) -> IndexValuationSnapshot | None:
    """Fetch point-in-time multiples/yields and merge with last-good cache entries."""
    stamp = now or datetime.now(UTC)
    stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)

    existing = load_index_valuations(repo_root)
    merged: dict[str, IndexValuationEntry] = dict(existing.entries) if existing else {}

    target_tickers = tuple(
        dict.fromkeys(
            [t.upper() for t in (tickers or [row[0] for row in DEFAULT_BENCHMARK_SLEEVES])]
        )
    )
    refreshed_any = False
    for upper in target_tickers:
        info = info_loader(upper)
        if not info:
            continue
        trailing_pe = _positive_float(info.get("trailingPE"))
        forward_pe = _positive_float(info.get("forwardPE"))
        peg_ratio, peg_basis, price_to_sales, ev_to_fcf, rev_growth, earn_growth = (
            _extract_peg_and_multiples(info)
        )
        dist_yield = _yield_pct(info.get("yield")) or _yield_pct(
            info.get("trailingAnnualDividendYield")
        )
        if (
            trailing_pe is None
            and forward_pe is None
            and dist_yield is None
            and price_to_sales is None
            and ev_to_fcf is None
        ):
            continue
        quote_type = str(info.get("quoteType") or "").upper()
        default_role = (
            "cash_proxy"
            if upper in _CASH_PROXY_TICKERS
            else (
                "passive_etf"
                if upper in _KNOWN_ETF_TICKERS or quote_type == "ETF"
                else "active_equity"
            )
        )
        label, role = _BENCHMARK_META.get(
            upper,
            (str(info.get("shortName") or info.get("longName") or upper), default_role),
        )
        ey, basis = _compute_earnings_yield(forward_pe, trailing_pe)
        notes: list[str] = []
        if upper not in _CASH_PROXY_TICKERS and forward_pe is None and trailing_pe is not None:
            notes.append("forward P/E unavailable from source; using trailing P/E")
        merged[upper] = IndexValuationEntry(
            ticker=upper,
            label=label,
            sleeve_role=role,
            trailing_pe=trailing_pe,
            forward_pe=forward_pe,
            peg_ratio=peg_ratio,
            peg_basis=peg_basis,
            price_to_sales=price_to_sales,
            ev_to_fcf=ev_to_fcf,
            revenue_growth_pct=rev_growth,
            earnings_growth_pct=earn_growth,
            distribution_yield_pct=dist_yield,
            earnings_yield_pct=ey,
            earnings_yield_basis=basis,
            source="yfinance",
            as_of=stamp.date(),
            captured_at=stamp,
            notes=tuple(notes),
        )
        refreshed_any = True

    if not merged or not refreshed_any:
        return existing
    snapshot = IndexValuationSnapshot(captured_at=stamp, entries=merged)
    store_index_valuations(repo_root, snapshot)
    return snapshot


def _read_etf_profile_metrics(
    conn: sqlite3.Connection,
    ticker: str,
) -> tuple[float | None, float | None, str | None, str] | None:
    """Read `(pe_ratio, distribution_yield, as_of, source)` for an ETF.

    Prefers `get_etf_profile` so typed validation runs on current rows, and
    falls back to a narrow scalar read when legacy `field_evidence_json`
    payloads fail strict `EtfProfile` Pydantic validation.
    """
    try:
        prof = get_etf_profile(conn, ticker)
        if prof is None:
            return None
        if prof.pe_ratio is None and prof.distribution_yield is None:
            return None
        return (
            prof.pe_ratio,
            prof.distribution_yield,
            prof.characteristics_as_of.isoformat()
            if prof.characteristics_as_of
            else prof.profile_fetched_at.date().isoformat(),
            prof.characteristics_source or prof.source,
        )
    except ValueError:
        pass

    row = conn.execute(
        """
        SELECT
            pe_ratio,
            distribution_yield,
            characteristics_as_of,
            profile_fetched_at,
            characteristics_source,
            source
        FROM etf_profile
        WHERE ticker = ?
        LIMIT 1
        """,
        (ticker.upper(),),
    ).fetchone()
    if row is None:
        return None
    raw_pe = row["pe_ratio"]
    raw_yield = row["distribution_yield"]
    pe_ratio = (
        float(raw_pe) if isinstance(raw_pe, int | float) and not isinstance(raw_pe, bool) else None
    )
    dist_yield = (
        float(raw_yield)
        if isinstance(raw_yield, int | float) and not isinstance(raw_yield, bool)
        else None
    )
    if pe_ratio is None and dist_yield is None:
        return None
    raw_as_of = row["characteristics_as_of"]
    raw_fetched = row["profile_fetched_at"]
    as_of: str | None = None
    if isinstance(raw_as_of, str) and raw_as_of.strip():
        as_of = raw_as_of.strip()[:10]
    elif isinstance(raw_fetched, str) and len(raw_fetched.strip()) >= 10:
        as_of = raw_fetched.strip()[:10]
    raw_char_source = row["characteristics_source"]
    raw_source = row["source"]
    source = (
        raw_char_source
        if isinstance(raw_char_source, str) and raw_char_source.strip()
        else raw_source
        if isinstance(raw_source, str) and raw_source.strip()
        else "etf_profile"
    )
    return (pe_ratio, dist_yield, as_of, source)


def _load_etf_profile_metrics_map(
    db_path: Path | None,
    ordered_tickers: list[str],
) -> dict[str, tuple[float | None, float | None, str | None, str]]:
    """Best-effort read-only lookup of ETF valuation metrics from `etf_profile`."""
    etf_profiles: dict[str, tuple[float | None, float | None, str | None, str]] = {}
    if db_path is None or not db_path.is_file():
        return etf_profiles
    try:
        conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
        try:
            for t in ordered_tickers:
                try:
                    metrics = _read_etf_profile_metrics(conn, t)
                except (sqlite3.Error, ValueError):
                    continue
                if metrics is not None:
                    etf_profiles[t] = metrics
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return etf_profiles


def build_valuation_comparison(
    repo_root: Path,
    db_path: Path | None,
    weights: Mapping[str, float],
    *,
    snapshot: IndexValuationSnapshot | None = None,
) -> ValuationMosComparison:
    """Compare passive index/ETF valuation & ERP against cash yield and active-book DCF upside."""
    us_10y_pt = (
        latest_series_value(series_id="us_10y", db_path=db_path)
        if db_path is not None and db_path.is_file()
        else None
    )
    tips_10y_pt = (
        latest_series_value(series_id="tips_10y", db_path=db_path)
        if db_path is not None and db_path.is_file()
        else None
    )
    us_10y = us_10y_pt.value if us_10y_pt is not None else None
    tips_10y = tips_10y_pt.value if tips_10y_pt is not None else None

    snap = snapshot if snapshot is not None else load_index_valuations(repo_root)
    overrides = load_index_valuation_overrides(repo_root)

    entries: dict[str, IndexValuationEntry] = dict(snap.entries) if snap else {}
    entries.update(overrides)

    upper_weights = {t.upper(): float(w) for t, w in weights.items() if w > 0.0}
    ordered_tickers = list(
        dict.fromkeys([t for t, _, _ in DEFAULT_BENCHMARK_SLEEVES] + sorted(entries))
    )

    etf_profiles = _load_etf_profile_metrics_map(db_path, ordered_tickers)

    rows: list[ValuationComparisonRow] = []
    cash_nominal_yield: float | None = None
    spy_ey: float | None = None

    for t in ordered_tickers:
        entry = entries.get(t)
        prof = etf_profiles.get(t)
        held_w = upper_weights.get(t, 0.0)
        # Show default benchmarks plus any held ETF with valuation data.
        if entry is None and prof is None:
            if t not in _BENCHMARK_META and held_w <= 0.0:
                continue
            label, role = _BENCHMARK_META.get(t, (t, "passive_etf"))
            rows.append(
                ValuationComparisonRow(
                    ticker=t,
                    label=label,
                    sleeve_role=role,
                    held_weight_pct=round(held_w * 100.0, 2),
                    source="unavailable",
                    notes=("valuation snapshot unavailable (run fetch_index_valuations.py)",),
                )
            )
            continue

        if entry is not None:
            if entry.sleeve_role == "active_equity":
                continue
            pe_ratio = entry.forward_pe or entry.trailing_pe
            pe_basis: Literal["forward_pe", "trailing_pe", "etf_profile"] | None = (
                entry.earnings_yield_basis
            )
            ey = entry.earnings_yield_pct
            dist_yield = entry.distribution_yield_pct
            source = entry.source
            as_of = entry.as_of.isoformat()
            notes = list(entry.notes)
            label = entry.label
            role = entry.sleeve_role
        else:
            assert prof is not None
            prof_pe, prof_yield, prof_date, prof_src = prof
            label, role = _BENCHMARK_META.get(t, (t, "passive_etf"))
            pe_ratio = prof_pe if prof_pe and prof_pe > 0.0 else None
            pe_basis = "etf_profile" if pe_ratio is not None else None
            ey = (100.0 / pe_ratio) if pe_ratio is not None else None
            dist_yield = prof_yield
            source = prof_src
            as_of = prof_date
            notes = []

        # Cash proxies report yield rather than equity P/E.
        if t in _CASH_PROXY_TICKERS:
            if dist_yield is not None and cash_nominal_yield is None:
                cash_nominal_yield = dist_yield
            erp_10y = (
                (dist_yield - us_10y) if (dist_yield is not None and us_10y is not None) else None
            )
            real_erp = (
                dist_yield - (us_10y - tips_10y)
                if (dist_yield is not None and us_10y is not None and tips_10y is not None)
                else None
            )
            rows.append(
                ValuationComparisonRow(
                    ticker=t,
                    label=label,
                    sleeve_role=role,
                    held_weight_pct=round(held_w * 100.0, 2),
                    pe_ratio=None,
                    pe_basis=None,
                    earnings_yield_pct=dist_yield,
                    distribution_yield_pct=dist_yield,
                    erp_vs_10y_pct=erp_10y,
                    real_erp_vs_tips10y_pct=real_erp,
                    source=source,
                    as_of=as_of,
                    notes=("yield vs implied 10Y breakeven", *notes),
                )
            )
            continue

        if t == "SPY" and ey is not None:
            spy_ey = ey
        erp_10y = (ey - us_10y) if (ey is not None and us_10y is not None) else None
        real_erp = (ey - tips_10y) if (ey is not None and tips_10y is not None) else None
        rows.append(
            ValuationComparisonRow(
                ticker=t,
                label=label,
                sleeve_role=role,
                held_weight_pct=round(held_w * 100.0, 2),
                pe_ratio=pe_ratio,
                pe_basis=pe_basis,
                earnings_yield_pct=ey,
                distribution_yield_pct=dist_yield,
                erp_vs_10y_pct=erp_10y,
                real_erp_vs_tips10y_pct=real_erp,
                source=source,
                as_of=as_of,
                notes=tuple(notes),
            )
        )

    cash_real_yield: float | None = None
    if cash_nominal_yield is not None and us_10y is not None and tips_10y is not None:
        breakeven_10y = us_10y - tips_10y
        cash_real_yield = cash_nominal_yield - breakeven_10y

    active_summary = _build_active_book_summary(
        db_path=db_path, weights=upper_weights, spy_earnings_yield_pct=spy_ey
    )
    holding_multiples, book_multiples = _build_holding_multiples_and_summary(
        repo_root=repo_root,
        db_path=db_path,
        weights=upper_weights,
        entries=entries,
        etf_profiles=etf_profiles,
    )
    comp_notes: list[str] = []
    if us_10y is None or tips_10y is None:
        comp_notes.append("us_10y or tips_10y missing in macro_series; ERP legs partially omitted")

    return ValuationMosComparison(
        us_10y_pct=us_10y,
        us_10y_as_of=us_10y_pt.rate_date.isoformat() if us_10y_pt else None,
        tips_10y_pct=tips_10y,
        tips_10y_as_of=tips_10y_pt.rate_date.isoformat() if tips_10y_pt else None,
        cash_nominal_yield_pct=cash_nominal_yield,
        cash_real_yield_pct=cash_real_yield,
        passive_sleeves=tuple(rows),
        active_book=active_summary,
        holding_multiples=holding_multiples,
        book_multiples=book_multiples,
        notes=tuple(comp_notes),
    )


def _read_micro_thesis_override(repo_root: Path, ticker: str) -> str | None:
    path = repo_root / "micro_thesis" / "holdings" / f"{ticker.upper()}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    val = cast("dict[str, object]", raw).get("valuation_multiple_override")
    return str(val).strip() if isinstance(val, str) and val.strip() else None


def _select_primary_multiple(
    *,
    sleeve: Literal["active", "passive", "cash"],
    forward_pe: float | None,
    trailing_pe: float | None,
    peg_ratio: float | None,
    ev_to_fcf: float | None,
    price_to_sales: float | None,
    dist_yield: float | None,
    override_text: str | None,
) -> tuple[
    Literal["Fwd P/E", "Trl P/E", "EV/FCF", "P/S", "PEG", "Yield", "N/A"],
    float | None,
    str,
]:
    if sleeve == "cash":
        return (
            ("Yield", dist_yield, "0-3M T-bill / MMF yield")
            if dist_yield is not None
            else ("N/A", None, "cash proxy")
        )
    if sleeve == "passive":
        if forward_pe is not None:
            return "Fwd P/E", round(forward_pe, 1), "ETF forward consensus P/E"
        if trailing_pe is not None:
            return "Trl P/E", round(trailing_pe, 1), "ETF trailing P/E"
        if dist_yield is not None:
            return "Yield", round(dist_yield, 2), "ETF distribution yield"
        return "N/A", None, "ETF valuation unavailable"

    # Active equity: honor explicit micro_thesis override first when data is available.
    if override_text:
        norm = override_text.upper()
        if "EV/FCF" in norm and ev_to_fcf is not None:
            return "EV/FCF", round(ev_to_fcf, 1), f"thesis override ({override_text})"
        if "P/S" in norm and price_to_sales is not None:
            return "P/S", round(price_to_sales, 2), f"thesis override ({override_text})"
        if "PEG" in norm and peg_ratio is not None:
            return "PEG", round(peg_ratio, 2), f"thesis override ({override_text})"
        if ("P/E" in norm or "PE" in norm) and (forward_pe is not None or trailing_pe is not None):
            if forward_pe is not None:
                return "Fwd P/E", round(forward_pe, 1), f"thesis override ({override_text})"
            return "Trl P/E", round(trailing_pe or 0.0, 1), f"thesis override ({override_text})"

    # When GAAP P/E is missing or distorted (>60x on high-reinvestment growth names),
    # promote EV/FCF first, then P/S.
    if forward_pe is None or forward_pe > 60.0:
        if ev_to_fcf is not None:
            why = (
                "P/E >60x; EV/FCF primary"
                if forward_pe is not None
                else "no Fwd P/E; EV/FCF primary"
            )
            return "EV/FCF", round(ev_to_fcf, 1), why
        if price_to_sales is not None:
            why = "P/E >60x; P/S primary" if forward_pe is not None else "no Fwd P/E; P/S primary"
            return "P/S", round(price_to_sales, 2), why

    if forward_pe is not None:
        return "Fwd P/E", round(forward_pe, 1), "forward earnings multiple"
    if trailing_pe is not None:
        return "Trl P/E", round(trailing_pe, 1), "trailing earnings multiple"
    if peg_ratio is not None:
        return "PEG", round(peg_ratio, 2), "PEG multiple"
    return "N/A", None, "run fetch_index_valuations.py"


def _build_holding_multiples_and_summary(
    *,
    repo_root: Path,
    db_path: Path | None,
    weights: Mapping[str, float],
    entries: Mapping[str, IndexValuationEntry],
    etf_profiles: Mapping[str, tuple[float | None, float | None, str | None, str]],
) -> tuple[tuple[HoldingMultipleRow, ...], BookMultiplesSummary]:
    if not weights:
        return (), BookMultiplesSummary()

    dcf_rows = {}
    instrument_kinds: dict[str, str] = {}
    if db_path is not None and db_path.is_file():
        try:
            conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
            try:
                dcf_rows = latest_dcf_rows(conn)
                for row in conn.execute(
                    "SELECT ticker, COALESCE(instrument_type, 'equity') FROM tracked_companies WHERE archived_at IS NULL"
                ).fetchall():
                    instrument_kinds[str(row[0]).upper()] = str(row[1]).lower()
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    holding_rows: list[HoldingMultipleRow] = []
    pe_pairs_book: list[tuple[float, float]] = []
    pe_pairs_active: list[tuple[float, float]] = []
    active_pegs: list[float] = []
    dur_gt_25 = dur_15_25 = dur_lt_15 = cash_w = 0.0
    pe_shock_hit = 0.0

    for raw_t, w_frac in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])):
        if w_frac <= 0.0:
            continue
        t = raw_t.upper()
        w_pct = round(w_frac * 100.0, 2)
        entry = entries.get(t)
        prof = etf_profiles.get(t)

        if t in _CASH_PROXY_TICKERS:
            sleeve: Literal["active", "passive", "cash"] = "cash"
        elif (
            t in _KNOWN_ETF_TICKERS
            or t in etf_profiles
            or instrument_kinds.get(t) == "etf"
            or (entry is not None and entry.sleeve_role not in ("active_equity", ""))
        ):
            sleeve = "passive"
        else:
            sleeve = "active"

        forward_pe = entry.forward_pe if entry else None
        trailing_pe = (
            entry.trailing_pe if entry else (prof[0] if prof and prof[0] and prof[0] > 0 else None)
        )
        peg_ratio = entry.peg_ratio if entry else None
        peg_basis = entry.peg_basis if entry else None
        ev_to_fcf = entry.ev_to_fcf if entry else None
        price_to_sales = entry.price_to_sales if entry else None
        rev_growth = entry.revenue_growth_pct if entry else None
        dist_yield = entry.distribution_yield_pct if entry else (prof[1] if prof else None)
        label = entry.label if entry else _BENCHMARK_META.get(t, (t, ""))[0]
        source = entry.source if entry else (prof[3] if prof else "unavailable")
        as_of = entry.as_of.isoformat() if entry else (prof[2] if prof else None)

        dcf_base_pct: float | None = None
        dcf_bear_pct: float | None = None
        dcf_row = dcf_rows.get(t)
        if dcf_row is not None and not dcf_row.sanity_flag:
            reward = scenario_reward(
                price=dcf_row.live_price,
                base_fv=dcf_row.npv_per_share,
                snapshot_json=dcf_row.assumption_snapshot_json,
            )
            if reward is not None:
                dcf_base_pct = round(reward.base_upside * 100.0, 1)
                if reward.bear_upside is not None:
                    dcf_bear_pct = round(reward.bear_upside * 100.0, 1)

        override_text = _read_micro_thesis_override(repo_root, t) if sleeve == "active" else None
        prim_metric, prim_val, prim_reason = _select_primary_multiple(
            sleeve=sleeve,
            forward_pe=forward_pe,
            trailing_pe=trailing_pe,
            peg_ratio=peg_ratio,
            ev_to_fcf=ev_to_fcf,
            price_to_sales=price_to_sales,
            dist_yield=dist_yield,
            override_text=override_text,
        )

        holding_rows.append(
            HoldingMultipleRow(
                ticker=t,
                label=label,
                sleeve=sleeve,
                weight_pct=w_pct,
                primary_metric=prim_metric,
                primary_value=prim_val,
                primary_reason=prim_reason,
                forward_pe=round(forward_pe, 1) if forward_pe is not None else None,
                trailing_pe=round(trailing_pe, 1) if trailing_pe is not None else None,
                peg_ratio=round(peg_ratio, 2) if peg_ratio is not None else None,
                peg_basis=peg_basis,
                ev_to_fcf=round(ev_to_fcf, 1) if ev_to_fcf is not None else None,
                price_to_sales=round(price_to_sales, 2) if price_to_sales is not None else None,
                revenue_growth_pct=round(rev_growth, 1) if rev_growth is not None else None,
                dcf_base_upside_pct=dcf_base_pct,
                dcf_bear_downside_pct=dcf_bear_pct,
                source=source,
                as_of=as_of,
            )
        )

        if sleeve == "cash":
            cash_w += w_pct
            continue

        pe_eff = forward_pe or trailing_pe
        if pe_eff is not None and pe_eff > 0.0:
            pe_pairs_book.append((w_pct, pe_eff))
            if sleeve == "active":
                pe_pairs_active.append((w_pct, pe_eff))
            if pe_eff > 25.0:
                dur_gt_25 += w_pct
                pe_shock_hit += w_pct * (-5.0 / pe_eff)
            elif pe_eff >= 15.0:
                dur_15_25 += w_pct
            else:
                dur_lt_15 += w_pct
        if sleeve == "active" and peg_ratio is not None:
            active_pegs.append(peg_ratio)

    book_pe = (
        round(sum(w for w, _ in pe_pairs_book) / sum(w / pe for w, pe in pe_pairs_book), 1)
        if pe_pairs_book
        else None
    )
    active_pe = (
        round(sum(w for w, _ in pe_pairs_active) / sum(w / pe for w, pe in pe_pairs_active), 1)
        if pe_pairs_active
        else None
    )
    med_peg: float | None = None
    if active_pegs:
        s_pegs = sorted(active_pegs)
        mid = len(s_pegs) // 2
        med_peg = round(
            s_pegs[mid] if len(s_pegs) % 2 == 1 else 0.5 * (s_pegs[mid - 1] + s_pegs[mid]),
            2,
        )

    summary = BookMultiplesSummary(
        book_harmonic_pe=book_pe,
        active_harmonic_pe=active_pe,
        active_median_peg=med_peg,
        duration_gt_25x_pct=round(dur_gt_25, 1),
        duration_15_25x_pct=round(dur_15_25, 1),
        duration_lt_15x_pct=round(dur_lt_15, 1),
        cash_zero_dur_pct=round(cash_w, 1),
        pe_compression_5x_nav_hit_pct=round(pe_shock_hit, 1) if pe_pairs_book else None,
    )
    return tuple(holding_rows), summary


def _build_active_book_summary(
    *,
    db_path: Path | None,
    weights: Mapping[str, float],
    spy_earnings_yield_pct: float | None,
) -> ActiveBookValuationSummary:
    if db_path is None or not db_path.is_file() or not weights:
        return ActiveBookValuationSummary(notes=("explicit DB or portfolio weights unavailable",))
    try:
        conn = connect_sqlite(db_path, role=SQLiteConnectionRole.READ_ONLY)
        try:
            dcf_rows = latest_dcf_rows(conn)
            active_tickers = {
                str(r[0]).upper()
                for r in conn.execute(
                    "SELECT ticker FROM tracked_companies "
                    "WHERE archived_at IS NULL AND COALESCE(instrument_type, 'equity') != 'etf'"
                ).fetchall()
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return ActiveBookValuationSummary(notes=("DCF table unavailable",))

    active_weights = {
        t: w for t, w in weights.items() if w > 0.0 and (t in active_tickers or t in dcf_rows)
    }
    if not active_weights:
        return ActiveBookValuationSummary(notes=("no active-equity weights with DCF scope",))

    weighted_upside = 0.0
    modeled_w = 0.0
    names_modeled = 0
    for t, w in sorted(active_weights.items()):
        row = dcf_rows.get(t)
        if row is None or row.sanity_flag:
            continue
        reward = scenario_reward(
            price=row.live_price,
            base_fv=row.npv_per_share,
            snapshot_json=row.assumption_snapshot_json,
        )
        if reward is None:
            continue
        weighted_upside += w * (reward.expected_upside * 100.0)
        modeled_w += w
        names_modeled += 1

    avg_upside_pct = (weighted_upside / modeled_w) if modeled_w > 0.0 else None
    tail = build_tail_stress(db_path, active_weights)
    all_bears = tail.book_drawdown_pct if tail is not None and tail.names_with_bear > 0 else None
    bears_w = tail.modeled_weight_pct if tail is not None else 0.0

    # Compare active DCF expected upside against SPY implied earnings yield (spread in pp).
    spread_vs_spy = (
        (avg_upside_pct - spy_earnings_yield_pct)
        if (avg_upside_pct is not None and spy_earnings_yield_pct is not None)
        else None
    )
    notes: list[str] = []
    if modeled_w * 100.0 < sum(active_weights.values()) * 100.0 - 1.0:
        notes.append(
            f"DCF expected upside covers {modeled_w * 100.0:.1f}% of {sum(active_weights.values()) * 100.0:.1f}% active equity book"
        )
    if tail is not None and tail.notes:
        notes.extend(tail.notes)

    return ActiveBookValuationSummary(
        modeled_weight_pct=round(modeled_w * 100.0, 2),
        weighted_dcf_expected_upside_pct=(
            round(avg_upside_pct, 2) if avg_upside_pct is not None else None
        ),
        all_bears_drawdown_pct=round(all_bears, 2) if all_bears is not None else None,
        bears_modeled_weight_pct=round(bears_w, 2),
        names_modeled=names_modeled,
        names_total=len(active_weights),
        spread_vs_spy_earnings_yield_pct=(
            round(spread_vs_spy, 2) if spread_vs_spy is not None else None
        ),
        notes=tuple(notes),
    )
