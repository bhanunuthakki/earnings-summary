"""``risk.*``: the Positioning & Risk page (legacy ``allocation.positioning_report``).

Every reading is a ratio or a percent of the book; this module never stores, logs or prints a
market value, cost or quantity. The tax funding ladder reads live tracker positions and
transactions in memory and returns tax per $1,000 raised, never an amount held.

Sections, each with its legacy owner:
- margin of safety (``index_valuation``): passive sleeve earnings yield less the 10-year
  (nominal and real), cash yield, and the active book's weighted DCF expected upside;
- crisis replays and down-day correlation (``crisis_lab``);
- macro shocks (``macro_store`` weekly OLS, ``macro_scenarios``);
- risk share (``book_risk``: Ledoit–Wolf shrunk covariance, Euler contributions);
- ETF look-through and revenue geography (``exposure``), when the data is stored;
- the tax funding ladder (``advisor.tax_ladder``, ``advisor.position_tax``);
- the rotation queue and what-if at a weight (``what_if``, ``candidate_fit``).

``sync`` adds what the page needs and the kernel lacks: closes back to 2018 for the crisis
windows (``price:<T>``), macro series (``macro:<id>``, publisher FRED or Yahoo) and ETF P/E
and yield (``etf_pe:<T>``). Not ported: the tactical regime, failure-mode clusters, the forward
stress matrix and the sector mix in what-if (they need business factors and sectors).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import itertools
import json
import math
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import numpy as np
import numpy.typing as npt

from kernel import dcf, market, portfolio, roster, thesis
from kernel.store import KernelStore

Arr = npt.NDArray[np.float64]
TRADING_DAYS = 252
HISTORY_START, HISTORY_NEED = "2018-01-02", "2018-09-10"
CASH = frozenset({"SGOV", "FDRXX", "BIL", "SHV", "USD", "CASH", "CURRENCY", "CUR:USD"})
BENCHMARKS = (
    ("SPY", "S&P 500 (cap weight)"),
    ("QQQ", "Nasdaq 100 (growth)"),
    ("RSP", "S&P 500 equal weight"),
    ("IWM", "Russell 2000 (small cap)"),
    ("AVDV", "Intl small-cap value"),
    ("VWO", "Emerging markets"),
    ("VTI", "US total market"),
    ("VOO", "S&P 500 (VOO)"),
    ("FLKR", "South Korea"),
    ("SGOV", "0-3M Treasury bills (cash)"),
)
ETFS = frozenset(
    {t for t, _ in BENCHMARKS}
    | {"AVDE", "AVUV", "VDE", "VTV", "VUG", "MTUM", "QUAL", "USMV", "TLT", "HYG", "QNDX"}
    | {"XLP", "XLU", "XLK", "XLV", "XLE", "XLF"}
)
CRISES = (
    ("bear_2022", "2022 rate bear", "2022-01-03", "2022-10-12"),
    ("covid_2020", "Q1 2020 COVID", "2020-02-19", "2020-03-23"),
    ("q4_2018", "Q4 2018 tightening", "2018-09-20", "2018-12-24"),
    ("yen_2024", "Aug 2024 carry unwind", "2024-07-16", "2024-08-05"),
)
# id: (publisher, code, invert); rate series regress on first differences in points.
MACRO = {
    "fed_funds": ("fred", "DFF", False),
    "us_2y": ("fred", "DGS2", False),
    "us_10y": ("fred", "DGS10", False),
    "us_30y": ("fred", "DGS30", False),
    "tips_10y": ("fred", "DFII10", False),
    "hy_oas": ("fred", "BAMLH0A0HYM2", False),
    "vix": ("fred", "VIXCLS", False),
    "usd_brl": ("fred", "DEXBZUS", False),
    "usd_eur": ("fred", "DEXUSEU", True),
    "brent": ("fred", "DCOILBRENTEU", False),
    "dxy": ("yahoo", "DX-Y.NYB", False),
    "copper": ("yahoo", "HG=F", False),
    "gold": ("yahoo", "GC=F", False),
    "sox": ("yahoo", "^SOX", False),
}
RATES = frozenset({"fed_funds", "us_2y", "us_10y", "us_30y", "tips_10y", "hy_oas"})
MIN_R2, MIN_N, MACRO_LOOKBACK_DAYS, MIN_WEEKS = 0.05, 30, 252, 12
# (id, title, ((series, signed magnitude, unit), ...)) — legacy src/macro_scenarios.py
SCENARIOS: tuple[tuple[str, str, tuple[tuple[str, float, str], ...]], ...] = (
    ("fed_cuts_50bps", "Fed cuts 50bps in one move",
     (("fed_funds", -50, "bps"), ("us_10y", -25, "bps"), ("usd_eur", -2.5, "pct"),
      ("gold", 4.0, "pct"))),
    ("fed_hikes_25bps", "Fed hikes 25bps unexpectedly",
     (("fed_funds", 25, "bps"), ("us_10y", 15, "bps"), ("usd_eur", 2.0, "pct"),
      ("usd_brl", 3.0, "pct"))),
    ("usd_brl_up_15pct", "BRL devalues 15% vs USD",
     (("usd_brl", 15.0, "pct"), ("usd_eur", 3.0, "pct"))),
    ("oil_to_50", "Brent crashes to ~$50/bbl",
     (("brent", -30.0, "pct"), ("us_10y", -20, "bps"), ("usd_brl", 5.0, "pct"))),
    ("copper_doubles", "Copper doubles on a supply squeeze",
     (("copper", 100.0, "pct"), ("gold", 15.0, "pct"), ("usd_eur", -3.0, "pct"))),
    ("recession_2026", "US recession in 2026",
     (("fed_funds", -100, "bps"), ("us_10y", -60, "bps"), ("brent", -25.0, "pct"),
      ("copper", -30.0, "pct"), ("vix", 50.0, "pct"), ("sox", -25.0, "pct"))),
    ("fiscal_term_premium_steepener", "Fiscal / term-premium bear steepener",
     (("us_10y", 50, "bps"), ("us_30y", 65, "bps"), ("tips_10y", 35, "bps"),
      ("us_2y", 10, "bps"))),
    ("credit_funding_stress", "Credit and funding-chain stress",
     (("hy_oas", 150, "bps"), ("vix", 60.0, "pct"), ("us_10y", -40, "bps"),
      ("us_2y", -60, "bps"), ("dxy", 3.0, "pct"))),
)  # fmt: skip
TAX_DEFAULT = {
    "federal_ordinary_rate": 0.32,
    "federal_lt_rate": 0.15,
    "niit_rate": 0.038,
    "state_rate": 0.093,
}
SHELTERED = frozenset({"pretax", "roth", "hsa", "tax_free", "tax_deferred"})
TRIM_FRACTION, TRIM_THRESHOLD_PCT, WAIT_DAYS, WASH_DAYS, QTY_TOL = 0.20, 12.0, 60, 30, 0.01
WHAT_IF_PRESETS = (1, 2, 3, 5, 8, 10, 12, 15, 20, 25)


def _stamp() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")


def _row(
    key: str,
    ticker: str,
    kind: str,
    day: str,
    value: float | None,
    unit: str,
    publisher: str,
    detail: Mapping[str, Any] | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "period_end": None,
        "value": value,
        "unit": unit,
        "currency": currency,
        "publisher": publisher,
        "detail_json": json.dumps(dict(detail), sort_keys=True) if detail else None,
        "captured_at": _stamp(),
        "supersedes_id": None,
    }


# --- sync: long closes, macro series, ETF valuations ------------------------------------------


def _fred(code: str, start: str) -> list[tuple[str, float]]:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}&cosd={start}"
    request = urllib.request.Request(url, headers={"User-Agent": "kernel-risk/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        text = response.read().decode("utf-8")
    out: list[tuple[str, float]] = []
    for line in list(csv.reader(io.StringIO(text)))[1:]:
        if len(line) == 2 and line[1] not in ("", "."):
            out.append((line[0][:10], float(line[1])))
    return out


def _etf_info(ticker: str) -> dict[str, Any]:
    import yfinance

    return cast(dict[str, Any], yfinance.Ticker(ticker).info or {})


def sync(
    store: KernelStore,
    source: market.Source,
    *,
    today: dt.date,
    fred: Callable[[str, str], list[tuple[str, float]]] = _fred,
    info: Callable[[str], dict[str, Any]] = _etf_info,
) -> dict[str, Any]:
    """Add closes back to 2018 for the book and benchmarks, macro series and ETF P/E. A failed
    name or series is reported and skipped; stored days are never stored again."""
    weights = portfolio.book(store, today.isoformat())["weights"]
    listed = {str(r["ticker"]) for name in roster.LISTS for r in store.owner_list(name)}
    names = sorted({*weights, *listed, "SPY", "QQQ", *(t for t, _ in BENCHMARKS)} - CASH)
    failed: list[str] = []
    added = 0
    for t in names:
        stored = store.series(f"price:{t}")
        days = {str(r["observed_on"]) for r in stored}
        start = HISTORY_START if not days or min(days) > HISTORY_NEED else max(days)
        currency = str(stored[-1]["currency"]) if stored and stored[-1]["currency"] else None
        try:
            closes = source.history(t, start)
        except Exception as error:  # an unofficial API: the failure is this name's alone
            failed.append(f"price:{t}:{type(error).__name__}")
            continue
        rows = [
            _row(f"price:{t}", t, "price", d, c, "per_share", market.PUBLISHER, None, currency)
            for d, c in closes
            if d not in days and math.isfinite(c) and c > 0
        ]
        added += len(store.add_series(rows))
    start = (today - dt.timedelta(days=3 * 366)).isoformat()
    for sid, (publisher, code, invert) in MACRO.items():
        last = store.series(f"macro:{sid}", latest_only=True)
        since = max(start, str(last[0]["observed_on"]) if last else "")
        try:
            points = fred(code, since) if publisher == "fred" else source.history(code, since)
        except Exception as error:  # a public feed: the failure is this series' alone
            failed.append(f"macro:{sid}:{type(error).__name__}")
            continue
        unit = "pct" if sid in RATES else "level"
        rows = [
            _row(
                f"macro:{sid}",
                "MACRO",
                "price",
                d,
                1 / v if invert else v,
                unit,
                "fred" if publisher == "fred" else market.PUBLISHER,
                {"code": code},
            )
            for d, v in points
            if d > since and math.isfinite(v) and (v > 0 or sid in RATES)
        ]
        added += len(store.add_series(rows))
    held_etfs = {t for t, r in weights.items() if is_etf(t, r)}
    for t in sorted(held_etfs | {t for t, _ in BENCHMARKS}):
        try:
            got = info(t)
        except Exception as error:  # an unofficial API
            failed.append(f"etf_pe:{t}:{type(error).__name__}")
            continue
        forward, trailing = _positive(got.get("forwardPE")), _positive(got.get("trailingPE"))
        raw_yield = _positive(got.get("yield")) or _positive(got.get("trailingAnnualDividendYield"))
        yield_pct = (raw_yield * 100 if raw_yield <= 0.25 else raw_yield) if raw_yield else None
        detail = {
            "forward_pe": forward,
            "trailing_pe": trailing,
            "yield_pct": yield_pct,
            "basis": "forward_pe" if forward else "trailing_pe" if trailing else None,
        }
        last = store.series(f"etf_pe:{t}", end=today.isoformat(), latest_only=True)
        if last and last[0]["detail_json"] == json.dumps(detail, sort_keys=True):
            continue
        row = _row(
            f"etf_pe:{t}",
            t,
            "valuation",
            today.isoformat(),
            forward or trailing,
            "multiple",
            market.PUBLISHER,
            detail,
        )
        added += len(store.add_series([row]))
    return {"status": "ok" if not failed else "partial", "rows": added, "failed": failed}


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def is_etf(ticker: str, row: Mapping[str, Any] | None = None) -> bool:
    detail = json.loads(row["detail_json"] or "{}") if row is not None else None
    return ticker in ETFS or (
        isinstance(detail, dict) and bool(cast(dict[str, Any], detail).get("fund"))
    )


def sleeves(store: KernelStore, weights: Mapping[str, Any]) -> dict[str, str]:
    """Each held name as cash, passive (an ETF or fund), active (a kernel issuer) or
    unclassified."""
    return {
        t: "cash"
        if t in CASH
        else "passive"
        if is_etf(t, r)
        else "active"
        if store.issuer_id(t) is not None
        else "unclassified"
        for t, r in weights.items()
    }


# --- returns ---------------------------------------------------------------------------------


def closes(store: KernelStore, ticker: str, on: str) -> list[tuple[str, float]]:
    return [
        (str(r["observed_on"]), float(r["value"]))
        for r in store.series(f"price:{ticker}", end=on)
        if r["value"] is not None and float(r["value"]) > 0
    ]


def log_returns(points: Sequence[tuple[str, float]]) -> dict[str, float]:
    return {d: math.log(c / p) for (_, p), (d, c) in itertools.pairwise(points)}


def aligned(
    returns: Mapping[str, Mapping[str, float]], *, lookback: int = 252, min_overlap: int = 120
) -> tuple[list[str], list[str], Arr, dict[str, str]] | None:
    """Tickers, dates and the day-by-ticker matrix on the common calendar. A name with too
    little history is dropped first, then the shortest until the overlap clears the bar."""
    dropped = {
        t: f"only {len(r)} daily returns on file (need {min_overlap})"
        for t, r in returns.items()
        if len(r) < min_overlap
    }
    kept = {t: r for t, r in returns.items() if t not in dropped}
    while len(kept) >= 2:
        calendars = [set(r) for r in kept.values()]
        common: set[str] = calendars[0].intersection(*calendars[1:])
        if len(common) >= min_overlap:
            dates, tickers = sorted(common)[-lookback:], sorted(kept)
            matrix = np.array([[kept[t][d] for t in tickers] for d in dates], dtype=np.float64)
            return tickers, dates, matrix, dropped
        shortest = min(kept, key=lambda t: (len(kept[t]), t))
        dropped[shortest] = f"calendar overlap with the rest of the book below {min_overlap} days"
        del kept[shortest]
    return None


def ledoit_wolf(x: Arr) -> tuple[Arr, float]:
    """Σ* = δ·μI + (1−δ)·S with the Ledoit–Wolf (2004) intensity δ."""
    t_obs, n = x.shape
    xc = x - x.mean(axis=0)
    s = (xc.T @ xc) / t_obs
    target = float(np.trace(s)) / n * np.eye(n)
    d2 = float(((s - target) ** 2).sum())
    if d2 <= 0.0:
        return s, 0.0
    b2 = sum(float(((np.outer(row, row) - s) ** 2).sum()) for row in xc) / t_obs**2
    delta = min(1.0, b2 / d2)
    return delta * target + (1.0 - delta) * s, delta


def _stats(series: Arr, risk_free: float | None) -> tuple[float, float | None]:
    """Annualized volatility and Sharpe of a daily log-return series (population moments)."""
    sd = float(series.std())
    vol = sd * math.sqrt(TRADING_DAYS)
    if sd <= 0 or risk_free is None:
        return vol, None
    return vol, (float(series.mean()) * TRADING_DAYS - risk_free) / vol


def _beta(asset: Sequence[float], bench: Sequence[float]) -> float | None:
    a, b = np.asarray(asset), np.asarray(bench)
    var = float(b.var())
    return float(((a - a.mean()) * (b - b.mean())).mean()) / var if var > 0 else None


def growth_tilt(store: KernelStore, ticker: str, on: str, min_overlap: int = 120) -> float | None:
    """The beta to QQQ less the beta to SPY on daily log returns."""
    mine = log_returns(closes(store, ticker, on))
    betas: list[float] = []
    for bench in ("QQQ", "SPY"):
        other = log_returns(closes(store, bench, on))
        days = sorted(set(mine) & set(other))
        got = (
            _beta([mine[d] for d in days], [other[d] for d in days])
            if len(days) >= min_overlap
            else None
        )
        if got is None:
            return None
        betas.append(got)
    return betas[0] - betas[1]


# --- sections --------------------------------------------------------------------------------


def risk_share(store: KernelStore, weights: Mapping[str, float], on: str) -> dict[str, Any]:
    """Each risky name's share of book volatility from a shrunk one-year covariance."""
    risky = {t: w for t, w in weights.items() if t not in CASH and w > 0}
    got = aligned({t: log_returns(closes(store, t, on)) for t in sorted(risky)})
    if got is None:
        return {"available": False, "reason": "fewer than two holdings share 120 trading days"}
    tickers, dates, matrix, dropped = got
    sigma, delta = ledoit_wolf(matrix)
    w = np.array([risky[t] for t in tickers])
    w = w / w.sum()
    var = float(w @ sigma @ w)
    if var <= 0:
        return {"available": False, "reason": "degenerate covariance"}
    vol = math.sqrt(var)
    marginal = sigma @ w / vol
    asset_vol = np.sqrt(np.clip(np.diag(sigma), 0, None))
    rows: list[dict[str, Any]] = [
        {
            "ticker": t,
            "weight_pct": float(w[i]) * 100,
            "risk_share_pct": float(w[i] * marginal[i] / vol) * 100,
            "marginal_vol_pct": float(marginal[i]) * math.sqrt(TRADING_DAYS) * 100,
            "corr_to_book": float((sigma @ w)[i] / (asset_vol[i] * vol)) if asset_vol[i] else 0.0,
        }
        for i, t in enumerate(tickers)
    ]
    return {
        "available": True,
        "book_vol_pct": vol * math.sqrt(TRADING_DAYS) * 100,
        "shrinkage": delta,
        "observations": len(dates),
        "prices_through": dates[-1],
        "rows": sorted(rows, key=lambda r: -r["risk_share_pct"]),
        "dropped": dropped,
    }


def crisis_replays(
    store: KernelStore, weights: Mapping[str, float], on: str
) -> list[dict[str, Any]]:
    """Today's book through four past drawdowns, against SPY and QQQ. Names without a close
    within ten days of the start are left out and the result renormalizes over the rest;
    cash is flat when it has no closes. Under 30% covered weight, no result."""
    positive = {t: w for t, w in weights.items() if w > 0}
    total = sum(positive.values())
    pct = {t: w / total * 100 for t, w in positive.items()} if total else {}
    history = {t: closes(store, t, on) for t in sorted({*pct, "SPY", "QQQ"})}
    out: list[dict[str, Any]] = []
    for cid, label, start, end in CRISES:
        late = (dt.date.fromisoformat(start) + dt.timedelta(days=10)).isoformat()

        def window(
            t: str, start: str = start, end: str = end, late: str = late
        ) -> list[tuple[str, float]]:
            got = [(d, c) for d, c in history.get(t, []) if start <= d <= end]
            return got if len(got) >= 2 and got[0][0] <= late else []

        spy, qqq = window("SPY"), window("QQQ")
        head: dict[str, Any] = {"id": cid, "label": label, "start": start, "end": end}
        if not spy:
            out.append(head | {"available": False, "reason": "no SPY closes for the window"})
            continue
        spy_dd = round((spy[-1][1] / spy[0][1] - 1) * 100, 1)
        qqq_dd = round((qqq[-1][1] / qqq[0][1] - 1) * 100, 1) if qqq else None
        covered, pain = 0.0, 0.0
        missing: list[str] = []
        legs: list[dict[str, Any]] = []
        paths: dict[str, list[tuple[str, float]]] = {}
        flat_cash = 0.0
        for t, w in sorted(pct.items(), key=lambda kv: (-kv[1], kv[0])):
            win = window(t)
            if t in CASH and not win:
                ret, flat_cash = 0.0, flat_cash + w
            elif win:
                ret, paths[t] = round((win[-1][1] / win[0][1] - 1) * 100, 1), win
            else:
                missing.append(t)
                continue
            covered += w
            pain += round(w / 100 * ret, 2)
            legs.append(
                {
                    "ticker": t,
                    "weight_pct": w,
                    "return_pct": ret,
                    "nav_pct": round(w / 100 * ret, 2),
                }
            )
        head |= {
            "coverage_pct": round(covered, 1),
            "missing": missing,
            "spy_pct": spy_dd,
            "qqq_pct": qqq_dd,
        }
        if covered < 30.0 or not paths:
            out.append(
                head | {"available": False, "reason": f"covered weight {covered:.1f}% below 30%"}
            )
            continue
        book_dd = round(pain / (covered / 100), 1)
        denom = sum(pct[t] for t in paths) + flat_cash
        base = {t: _on_or_before(p, spy[0][0]) for t, p in paths.items()}
        path = [
            (
                d,
                round(
                    sum(
                        pct[t] * (_on_or_before(p, d) / base[t] - 1) * 100 for t, p in paths.items()
                    )
                    / denom,
                    2,
                ),
                round((c / spy[0][1] - 1) * 100, 2),
            )
            for d, c in spy
        ]
        out.append(
            head
            | {
                "available": True,
                "book_pct": book_dd,
                "spread_bps": round((book_dd - spy_dd) * 100),
                "worst": sorted(legs, key=lambda leg: leg["nav_pct"])[:5],
                "path": path,
            }
        )
    return out


def _on_or_before(points: Sequence[tuple[str, float]], day: str) -> float:
    price = points[0][1]
    for d, c in points:
        if d > day:
            break
        price = c
    return price


def down_days(store: KernelStore, weights: Mapping[str, float], on: str) -> dict[str, Any]:
    """Correlations among the ten largest risky names and SPY on SPY's worst 10% of days."""
    top = [
        t
        for t, _ in sorted(
            ((t, w) for t, w in weights.items() if t not in CASH and w > 0),
            key=lambda kv: (-kv[1], kv[0]),
        )[:10]
    ]
    names = [*top, "SPY"] if "SPY" not in top else top
    got = aligned({t: log_returns(closes(store, t, on)) for t in names}, lookback=504)
    if got is None or "SPY" not in got[0]:
        return {"available": False, "reason": "need SPY and a held name with 120 shared days"}
    tickers, _, matrix, _ = got
    spy = matrix[:, tickers.index("SPY")]
    cut = float(np.quantile(spy, 0.10))
    stress = matrix[spy <= cut, :]
    if stress.shape[0] < 15:
        return {"available": False, "reason": f"only {stress.shape[0]} worst-decile SPY days"}
    order = sorted(
        range(len(tickers)),
        key=lambda i: (tickers[i] == "SPY", -weights.get(tickers[i], 0.0), tickers[i]),
    )
    order = [i for i in order if float(stress[:, i].std()) > 1e-10]
    corr = np.clip(np.corrcoef(stress[:, order], rowvar=False), -1, 1)
    return {
        "available": True,
        "stress_days": int(stress.shape[0]),
        "spy_cutoff_pct": round((math.exp(cut) - 1) * 100, 2),
        "tickers": [tickers[i] for i in order],
        "matrix": [[round(float(v), 2) for v in row] for row in corr],
    }


def _weekly(points: Sequence[tuple[str, float]], rate: bool) -> dict[tuple[int, int], float]:
    last: dict[tuple[int, int], tuple[str, float]] = {}
    for d, v in points:
        if not rate and v <= 0:
            continue
        iso = dt.date.fromisoformat(d).isocalendar()
        if (iso.year, iso.week) not in last or d > last[(iso.year, iso.week)][0]:
            last[(iso.year, iso.week)] = (d, v)
    weeks = sorted(last.items(), key=lambda kv: kv[1][0])
    return {
        k: (v - p) if rate else math.log(v / p)
        for (_, (_, p)), (k, (_, v)) in itertools.pairwise(weeks)
    }


def sensitivities(store: KernelStore, ticker: str, on: str) -> dict[str, tuple[float, float, int]]:
    """Weekly OLS beta, r² and weeks of the name on each macro series over one year."""
    prices = closes(store, ticker, on)
    if not prices:
        return {}
    cutoff = (
        dt.date.fromisoformat(prices[-1][0]) - dt.timedelta(days=MACRO_LOOKBACK_DAYS)
    ).isoformat()
    mine = _weekly([p for p in prices if p[0] >= cutoff], rate=False)
    if len(mine) < MIN_WEEKS:
        return {}
    out: dict[str, tuple[float, float, int]] = {}
    for sid in MACRO:
        points = [
            (str(r["observed_on"]), float(r["value"]))
            for r in store.series(f"macro:{sid}", start=cutoff, end=on)
            if r["value"] is not None
        ]
        theirs = _weekly(points, rate=sid in RATES)
        common = sorted(set(mine) & set(theirs))
        if len(theirs) < MIN_WEEKS or len(common) < MIN_WEEKS:
            continue
        xs, ys = np.array([theirs[k] for k in common]), np.array([mine[k] for k in common])
        var_x, var_y = float(((xs - xs.mean()) ** 2).sum()), float(((ys - ys.mean()) ** 2).sum())
        if var_x <= 0:
            continue
        cov = float(((xs - xs.mean()) * (ys - ys.mean())).sum())
        r2 = min(max(cov * cov / (var_x * var_y), 0.0), 1.0) if var_y > 0 else 0.0
        out[sid] = (cov / var_x, r2, len(common))
    return out


def macro_shocks(store: KernelStore, weights: Mapping[str, float], on: str) -> dict[str, Any]:
    """Book return under each scenario from the qualified betas (r² ≥ 0.05, 30 weeks)."""
    risky = {t: w for t, w in weights.items() if t not in CASH and w > 0}
    betas = {
        t: {
            s: b for s, b in sensitivities(store, t, on).items() if b[1] >= MIN_R2 and b[2] >= MIN_N
        }
        for t in sorted(risky)
    }
    rows: list[dict[str, Any]] = []
    for sid, title, legs in SCENARIOS:
        impacts: list[dict[str, Any]] = []
        for t, w in sorted(risky.items()):
            total, used = 0.0, []
            for series, magnitude, _unit in legs:
                if series not in betas[t]:
                    continue
                beta = betas[t][series][0]
                leg = beta * magnitude  # bps on a points beta and pct both land in percent
                total += leg
                used.append(f"{series} {leg:+.1f}% (β {beta:+.2f})")
            if used:
                impacts.append(
                    {"ticker": t, "return_pct": total, "book_pct": w * total, "legs": used}
                )
        rows.append(
            {
                "id": sid,
                "title": title,
                "book_pct": sum(i["book_pct"] for i in impacts) if impacts else None,
                "modeled_weight_pct": sum(risky[i["ticker"]] for i in impacts) * 100,
                "detractors": sorted(
                    (i for i in impacts if i["book_pct"] < 0), key=lambda i: i["book_pct"]
                )[:3],
                "offsets": sorted(
                    (i for i in impacts if i["book_pct"] > 0), key=lambda i: -i["book_pct"]
                )[:3],
            }
        )
    have = sorted(s for s in MACRO if store.series(f"macro:{s}", end=on, latest_only=True))
    return {
        "scenarios": rows,
        "series_stored": have,
        "unmodeled": sorted(t for t, b in betas.items() if not b),
    }


def _latest(store: KernelStore, key: str, on: str) -> dict[str, Any] | None:
    got = store.series(key, end=on, latest_only=True)
    return dict(got[0]) if got else None


def upside(store: KernelStore, ticker: str, on: str) -> dict[str, Any] | None:
    """Expected, base, bull and bear DCF upside to the latest close: Σ p_s (fv_s / price − 1)."""
    run = dcf.latest(store, ticker, on)
    if run is None:
        return None
    detail = json.loads(run["detail_json"])
    price_row = _latest(store, f"price:{ticker}", on)
    price = (
        float(price_row["value"])
        if price_row and price_row["value"]
        else _positive(detail.get("inputs", {}).get("price"))
    )
    scenarios = cast(dict[str, Any], detail.get("scenarios") or {})
    weights = cast(dict[str, float], detail.get("weights") or dcf.WEIGHTS)
    if not price or any(
        (scenarios.get(k) or {}).get("value_per_share") is None for k in dcf.WEIGHTS
    ):
        return None
    moves = {k: float(scenarios[k]["value_per_share"]) / price - 1 for k in dcf.WEIGHTS}
    return {
        "cite": f"[s:{run['id']}]",
        **{f"{k}_pct": v * 100 for k, v in moves.items()},
        "expected_pct": sum(weights[k] * moves[k] for k in dcf.WEIGHTS) * 100,
    }


def margin_of_safety(store: KernelStore, weights: Mapping[str, Any], on: str) -> dict[str, Any]:
    """Passive sleeves' earnings yield less the 10-year (nominal and TIPS), cash yield, and the
    active book's weighted DCF expected upside."""
    us10, tips = _latest(store, "macro:us_10y", on), _latest(store, "macro:tips_10y", on)
    r10 = float(us10["value"]) if us10 else None
    real = float(tips["value"]) if tips else None
    labels = dict(BENCHMARKS)
    sleeve = sleeves(store, weights)
    tickers = [*labels, *sorted(t for t, s in sleeve.items() if s == "passive" and t not in labels)]
    rows: list[dict[str, Any]] = []
    spy_ey: float | None = None
    cash_yield: float | None = None
    for t in tickers:
        held = float(weights[t]["value"]) * 100 if t in weights else 0.0
        found = _latest(store, f"etf_pe:{t}", on)
        detail = cast(dict[str, Any], json.loads(found["detail_json"] or "{}") if found else {})
        pe = float(found["value"]) if found and found["value"] else None
        dist = _num(detail.get("yield_pct"))
        row: dict[str, Any] = {
            "ticker": t,
            "label": labels.get(t, t),
            "held_pct": held,
            "pe": pe,
            "basis": detail.get("basis"),
            "cite": f"[s:{found['id']}]" if found else None,
        }
        if t in CASH:
            cash_yield = dist if cash_yield is None else cash_yield
            row |= {
                "ey_pct": dist,
                "erp_pct": dist - r10 if dist is not None and r10 is not None else None,
                "real_erp_pct": dist - (r10 - real)
                if dist is not None and r10 is not None and real is not None
                else None,
            }
        else:
            ey = 100 / pe if pe else None
            spy_ey = ey if t == "SPY" else spy_ey
            row |= {
                "ey_pct": ey,
                "erp_pct": ey - r10 if ey is not None and r10 is not None else None,
                "real_erp_pct": ey - real if ey is not None and real is not None else None,
            }
        rows.append(row)
    active = {t: float(r["value"]) for t, r in weights.items() if sleeve[t] == "active"}
    got = {t: upside(store, t, on) for t in sorted(active)}
    modeled = {t: active[t] for t, u in got.items() if u is not None}
    weight = sum(modeled.values())
    expected = (
        sum(w * cast(dict[str, float], got[t])["expected_pct"] for t, w in modeled.items()) / weight
        if weight
        else None
    )
    bear = (
        sum(w * cast(dict[str, float], got[t])["bear_pct"] for t, w in modeled.items()) / weight
        if weight
        else None
    )
    return {
        "us_10y_pct": r10,
        "tips_10y_pct": real,
        "rates_cite": " ".join(f"[s:{r['id']}]" for r in (us10, tips) if r),
        "cash_yield_pct": cash_yield,
        "cash_real_yield_pct": cash_yield - (r10 - real)
        if cash_yield is not None and r10 is not None and real is not None
        else None,
        "passive": rows,
        "active": {
            "weight_pct": sum(active.values()) * 100,
            "modeled_pct": weight * 100,
            "expected_upside_pct": expected,
            "bear_pct": bear,
            "spread_vs_spy_ey_pp": expected - spy_ey
            if expected is not None and spy_ey is not None
            else None,
            "names": {t: u for t, u in got.items() if u},
        },
    }


def look_through(store: KernelStore, weights: Mapping[str, Any], on: str) -> dict[str, Any]:
    """ETF look-through from stored constituent weights (``holding:<ETF>:<name>``), and the
    revenue geography gap (kernel facts carry no geography dimension yet)."""
    direct = {t: float(r["value"]) for t, r in weights.items()}
    through: dict[str, float] = {}
    countries: dict[str, float] = {}
    covered: list[str] = []
    for etf, w in direct.items():
        keys = [k for k in store.series_keys(etf, "weight") if k.startswith(f"holding:{etf}:")]
        if not keys:
            continue
        covered.append(etf)
        rows = {key: _latest(store, key, on) for key in keys}
        # Only the ETF's latest snapshot counts: a holding absent from it has left the fund.
        snapshot = max((r["observed_on"] for r in rows.values() if r), default="")
        for key, row in rows.items():
            if row and row["value"] and row["observed_on"] == snapshot:
                name = key.split(":", 2)[2]
                through[name] = through.get(name, 0.0) + w * float(row["value"])
                country = str(json.loads(row["detail_json"] or "{}").get("country") or "unknown")
                countries[country] = countries.get(country, 0.0) + w * float(row["value"])
    overlap: list[dict[str, Any]] = [
        {"ticker": t, "direct_pct": direct.get(t, 0.0) * 100, "via_etf_pct": v * 100}
        for t, v in sorted(through.items(), key=lambda kv: -(direct.get(kv[0], 0.0) + kv[1]))[:15]
    ]
    passive = [t for t in direct if is_etf(t, weights[t]) and t not in CASH]
    return {
        "etfs_covered": covered,
        "etfs_missing": sorted(set(passive) - set(covered)),
        "overlap": overlap,
        "countries_pct": {k: v * 100 for k, v in sorted(countries.items(), key=lambda kv: -kv[1])},
        "revenue_geography": "not available: kernel facts carry no geography dimension",
    }


# --- tax funding ladder ----------------------------------------------------------------------


def tax_profile(root: Path | None) -> dict[str, Any]:
    profile: dict[str, Any] = dict(TAX_DEFAULT) | {"source": "default"}
    path = root / "data" / "tax_profile.json" if root else None
    if path and path.is_file():
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return profile | {"source": "default (tax_profile.json unreadable)"}
        if isinstance(raw, dict):
            for key in TAX_DEFAULT:
                value = _num(cast(dict[str, object], raw).get(key))
                profile[key] = value if value is not None else profile[key]
            profile["source"] = "data/tax_profile.json"
    profile["st"] = profile["federal_ordinary_rate"] + profile["niit_rate"] + profile["state_rate"]
    profile["lt"] = profile["federal_lt_rate"] + profile["niit_rate"] + profile["state_rate"]
    return profile


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        got = float(value)
    except ValueError:
        return None
    return got if math.isfinite(got) else None


def long_term_date(acquired: dt.date) -> dt.date:
    try:
        anniversary = acquired.replace(year=acquired.year + 1)
    except ValueError:
        anniversary = dt.date(acquired.year + 1, 3, 1)
    return anniversary + dt.timedelta(days=1)


def _lots(fills: Sequence[Mapping[str, Any]], live: float) -> tuple[list[list[Any]], list[str]]:
    """Open FIFO lots ``[acquired, quantity, cost per share]`` of one account, with the reasons
    the rebuild cannot be trusted (it must land on the live share count)."""
    reasons: list[str] = []
    lots: list[list[Any]] = []
    keyed = sorted(
        (f for f in fills if str(f.get("type") or "").lower() in ("buy", "sell", "transfer")),
        key=lambda f: (str(f.get("date")), 0 if str(f.get("type")).lower() == "buy" else 1),
    )
    for f in keyed:
        kind, qty = str(f.get("type")).lower(), abs(_num(f.get("quantity")) or 0.0)
        if qty <= 0:
            continue
        if kind == "transfer":
            reasons.append("share transfer (no basis carried)")
        elif kind == "buy":
            price = _num(f.get("price")) or (abs(_num(f.get("amount")) or 0.0) / qty or None)
            if not price:
                reasons.append("buy with no price")
                continue
            basis = price * qty + abs(_num(f.get("fees")) or 0.0)
            lots.append([dt.date.fromisoformat(str(f["date"])[:10]), qty, basis / qty])
        else:
            while qty > QTY_TOL and lots:
                take = min(lots[0][1], qty)
                qty, lots[0][1] = qty - take, lots[0][1] - take
                if lots[0][1] <= 1e-9:
                    lots.pop(0)
            if qty > QTY_TOL:
                reasons.append("a sell predates the history window")
    if abs(sum(lot[1] for lot in lots) - live) > QTY_TOL:
        reasons.append("rebuilt lots miss the live share count")
    return lots, reasons


def tax_ladder(
    positions: Mapping[str, Any],
    transactions: Sequence[Mapping[str, Any]] | None,
    *,
    today: dt.date,
    root: Path | None = None,
) -> dict[str, Any]:
    """Rank each holding by tax per $1,000 raised from a standard trim. Amounts stay in memory;
    the result holds weights, fractions, days and tax per $1,000 only."""
    profile = tax_profile(root)
    tiers: dict[str, list[dict[str, Any]]] = {
        k: [] for k in ("cash", "sheltered", "tax_loss", "low_friction", "wait_for_lt")
    }
    notes = (
        []
        if transactions is not None
        else ["no transaction history: position-level basis, an [LT, ST] range"]
    )
    floor = (today - dt.timedelta(days=WASH_DAYS)).isoformat()
    for p in roster.records(positions, "positions"):
        t, mv = str(p.get("ticker") or "").upper(), _num(p.get("market_value")) or 0.0
        weight = _num(p.get("percent_of_portfolio")) or 0.0
        if not t or mv <= 0 or p.get("option_contract"):
            continue
        if t in CASH:
            tiers["cash"].append({"ticker": t, "weight_pct": weight, "per_1k": (0.0, 0.0)})
            continue
        accounts = cast(list[dict[str, Any]], p.get("accounts") or [])
        sheltered = sum(
            _num(a.get("market_value")) or 0.0
            for a in accounts
            if a.get("tax_treatment") in SHELTERED
        )
        if sheltered > 0:
            tiers["sheltered"].append(
                {
                    "ticker": t,
                    "weight_pct": weight,
                    "sheltered_share": sheltered / mv,
                    "per_1k": (0.0, 0.0),
                }
            )
        taxable = [a for a in accounts if a.get("tax_treatment") not in SHELTERED]
        shares = sum(_num(a.get("quantity")) or 0.0 for a in taxable)
        if shares <= 0:
            continue
        price = sum(_num(a.get("market_value")) or 0.0 for a in taxable) / shares
        fraction = (
            (weight - TRIM_THRESHOLD_PCT) / weight if weight > TRIM_THRESHOLD_PCT else TRIM_FRACTION
        )
        trim = fraction * shares
        mine = [f for f in transactions or [] if str(f.get("ticker") or "").upper() == t]
        wash = any(
            str(f.get("type")).lower() == "buy" and str(f.get("date"))[:10] >= floor for f in mine
        )
        lots: list[list[Any]] = []
        reasons: list[str] = [] if transactions is not None else ["no transaction history"]
        for a in taxable:
            got, why = _lots(
                [f for f in mine if f.get("account_id") == a.get("account_id")],
                _num(a.get("quantity")) or 0.0,
            )
            lots += got
            reasons += why
        item: dict[str, Any] = {
            "ticker": t,
            "weight_pct": weight,
            "trim_fraction": fraction,
            "approximate": bool(reasons),
            "reasons": sorted(set(reasons)),
        }
        if not reasons:
            remaining, st, lt, st_pos, days = trim, 0.0, 0.0, 0.0, None
            for acquired, qty, cost in sorted(lots, key=lambda lot: lot[0]):
                if remaining <= 1e-9:
                    break
                take = min(qty, remaining)
                remaining -= take
                gain = (price - cost) * take
                if today >= long_term_date(acquired):
                    lt += gain
                else:
                    st += gain
                    st_pos += max(gain, 0.0)
                    days = max(days or 0, (long_term_date(acquired) - today).days)
            tax = max(st, 0.0) * profile["st"] + max(lt, 0.0) * profile["lt"]
            realized, low = st + lt, tax
            high = tax
            savings = st_pos * (profile["st"] - profile["lt"]) if st_pos > 0 else None
        else:
            basis = sum(_num(a.get("cost_basis")) or 0.0 for a in taxable)
            realized = (shares * price - basis) * fraction
            low, high = max(realized, 0.0) * profile["lt"], max(realized, 0.0) * profile["st"]
            savings, days = None, None
        raised = trim * price
        item |= {
            "per_1k": (low / raised * 1000, high / raised * 1000),
            "wash_sale_risk": wash and realized < 0,
            "gain_share": realized / raised,
            "days_until_lt": days,
            "wait_savings_per_1k": savings / raised * 1000 if savings else None,
        }
        if realized < 0:
            tiers["tax_loss"].append(item | {"per_1k": (0.0, 0.0)})
            continue
        tiers["low_friction"].append(item)
        if days is not None and 0 < days <= WAIT_DAYS and savings:
            tiers["wait_for_lt"].append(item)
    tiers["cash"].sort(key=lambda i: -i["weight_pct"])
    tiers["tax_loss"].sort(key=lambda i: i["gain_share"])
    tiers["low_friction"].sort(key=lambda i: i["per_1k"])
    tiers["wait_for_lt"].sort(key=lambda i: -(i["wait_savings_per_1k"] or 0))
    footnote = (
        f"ST {profile['st'] * 100:.1f}%, LT {profile['lt'] * 100:.1f}% ({profile['source']}); "
        "FIFO lots from the tracker; wash-sale window 30 days across accounts."
    )
    return {"available": True, "tiers": tiers, "notes": notes, "profile": footnote}


def live_tax_ladder(
    base: str | None,
    *,
    today: dt.date,
    root: Path | None,
    get: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The ladder from the tracker's live positions and full transaction history."""
    url = base or roster.TRACKER_URL

    def tracker(path: str) -> dict[str, Any]:
        return roster.fetch(url, path)

    fetch = get or tracker
    try:
        positions = fetch("/api/v1/portfolio/positions")
        fills: list[dict[str, Any]] = []
        cursor: str | None = ""
        while cursor is not None:
            page = fetch(
                "/api/v1/transactions?limit=1000&start_date=1990-01-01"
                + (f"&cursor={cursor}" if cursor else "")
            )
            fills += roster.records(page, "transactions")
            cursor = str(page["next_cursor"]) if page.get("next_cursor") else None
    except roster.TrackerError as error:
        return {"available": False, "reason": f"tracker unreachable: {error}"}
    return tax_ladder(positions, fills, today=today, root=root)


# --- rotation queue and what-if --------------------------------------------------------------


def rotation(store: KernelStore, weights: Mapping[str, Any], on: str, root: Path) -> dict[str, Any]:
    """The weakest held names (a broken case first, then the lowest DCF base upside) against
    the best unheld evaluation and watchlist names by DCF expected upside."""
    from kernel import artifacts, ask

    held: list[dict[str, Any]] = []
    for t, s in sleeves(store, weights).items():
        if s != "active":
            continue
        issuer_id = cast(int, store.issuer_id(t))
        period = ask.latest_period(store, issuer_id)
        verdict = (
            artifacts.stored_verdicts(store, issuer_id, period, thesis.get(t))[0].get(thesis.CASE)
            if period
            else None
        )
        held.append(
            {
                "ticker": t,
                "weight_pct": float(weights[t]["value"]) * 100,
                "case": verdict,
                "upside": upside(store, t, on),
            }
        )
    held.sort(
        key=lambda r: (r["case"] != "broken", r["upside"]["base_pct"] if r["upside"] else math.inf)
    )
    bench: list[dict[str, Any]] = []
    for name in roster.LISTS:
        for r in roster.owner_list(store, name, root):
            t = str(r["ticker"]).upper()
            got = (
                upside(store, t, on)
                if t not in weights and t not in {b["ticker"] for b in bench}
                else None
            )
            if got:
                bench.append({"ticker": t, "list": name, "upside": got})
    bench.sort(key=lambda r: -r["upside"]["expected_pct"])
    return {"weakest": held[:5], "best_unheld": bench[:5]}


def what_if(store: KernelStore, ticker: str, weight: float, on: str) -> dict[str, Any]:
    """The book with ``ticker`` at ``weight`` of it, funded pro rata: volatility, Sharpe, the
    top correlations, the resulting weight and zone and the growth tilt before and after."""
    if not 0 < weight <= 0.25:
        raise ValueError("weight must be above 0 and at most 25%")
    ticker = ticker.upper()
    held = portfolio.book(store, on)
    weights = {t: float(r["value"]) for t, r in held["weights"].items()}
    w0 = weights.get(ticker, 0.0)
    resulting = w0 * (1 - weight) + weight
    risk_free_row = held["posture"].get("book:risk_free")
    risk_free = (
        float(risk_free_row["value"])
        if risk_free_row and risk_free_row["value"] is not None
        else None
    )
    tilt_row = held["posture"].get("book:growth_tilt")
    book_tilt = float(tilt_row["value"]) if tilt_row and tilt_row["value"] is not None else None
    out: dict[str, Any] = {
        "ticker": ticker,
        "weight_pct": weight * 100,
        "resulting_pct": resulting * 100,
        "zone": portfolio.zone(resulting)[0],
        "degraded": [],
    }
    risky = {t: w for t, w in weights.items() if t not in CASH and w > 0}
    got = aligned({t: log_returns(closes(store, t, on)) for t in {*risky, ticker}})
    if got is None or ticker not in got[0] or len(got[0]) < 2:
        out["degraded"].append(f"no 120 shared days of closes for {ticker} against the book")
    else:
        tickers, dates, matrix, _ = got
        cols = [i for i, t in enumerate(tickers) if t != ticker]
        bw = np.array([risky.get(tickers[i], 0.0) for i in cols])
        book_r = matrix[:, cols] @ (bw / bw.sum())
        cand = matrix[:, tickers.index(ticker)]
        vol0, sharpe0 = _stats(book_r, risk_free)
        vol1, sharpe1 = _stats((1 - weight) * book_r + weight * cand, risk_free)
        corrs = sorted(
            (
                (tickers[i], float(np.corrcoef(cand, matrix[:, i])[0, 1]))
                for i in cols
                if matrix[:, i].std() > 0
            ),
            key=lambda kv: -abs(kv[1]),
        )[:5]
        out |= {
            "vol_before_pct": vol0 * 100,
            "vol_after_pct": vol1 * 100,
            "sharpe_before": sharpe0,
            "sharpe_after": sharpe1,
            "observations": len(dates),
            "top_correlations": corrs,
            "sharpe_delta_bps": (sharpe1 - sharpe0) * 1e4
            if sharpe0 is not None and sharpe1 is not None
            else None,
        }
        if risk_free is None:
            out["degraded"].append("risk-free rate not stored: Sharpe not scored")
    tilt = growth_tilt(store, ticker, on)
    out["tilt_before"], out["tilt_candidate"] = book_tilt, tilt
    out["tilt_after"] = (
        (1 - weight) * book_tilt + weight * tilt
        if book_tilt is not None and tilt is not None
        else None
    )
    return out


def report(
    store: KernelStore,
    on: str,
    root: Path,
    *,
    tracker: str | None = None,
    get: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Every section of the page for the weights stored on or before ``on``."""
    held = portfolio.book(store, on)
    rows = held["weights"]
    weights = {t: float(r["value"]) for t, r in rows.items()}
    sleeve = sleeves(store, rows)
    mix = {
        s: sum(weights[t] for t, k in sleeve.items() if k == s) * 100
        for s in ("passive", "active", "cash", "unclassified")
    }
    return {
        "as_of": held["as_of"],
        "sleeves": mix,
        "margin_of_safety": margin_of_safety(store, rows, on),
        "crises": crisis_replays(store, weights, on),
        "down_days": down_days(store, weights, on),
        "macro": macro_shocks(store, weights, on),
        "risk_share": risk_share(store, weights, on),
        "look_through": look_through(store, rows, on),
        "tax": live_tax_ladder(tracker, today=dt.date.fromisoformat(on), root=root, get=get),
        "rotation": rotation(store, rows, on, root),
    }
