"""``portfolio.*``: the owner's book as dated weights, its risk posture, and the evidence for
next-dollar and swap questions (asked through ``ask`` with the ``PORTFOLIO`` scope).

The Portfolio Tracker is the authority for holdings. This module reads only percentages and
ratios from its read-only API (weights, concentration, correlation, drawdown, beta); it never
stores, logs or prints a market value, cost or quantity. Each reading is a ``weight`` series row
under the ticker ``BOOK``, so an answer can cite it as ``[s:id]``.

Wealth-plan parity (legacy Performance & Risk):
- "Capacity / liquidity": the cash-need band from the wealthplan plan file (labels only:
  ``elevated`` when a life event falls within two years, else ``normal``).
- The chip "wealthplan CMA assumes 16% vol · this book N%".
- ``book_cma``: the ``book_cma.json`` hand-off of realized volatility in the legacy schema
  (normal and Student-t one-shot annual simulation, the joint LatAm stress).
"""

from __future__ import annotations

import datetime as dt
import functools
import itertools
import json
import math
import os
import statistics
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from kernel import artifacts, dcf, issuers, market, roster, thesis, valuation
from kernel.store import KernelStore

if TYPE_CHECKING:
    from kernel import audit

PUBLISHER = "portfolio_tracker"
CALC = "kernel.portfolio"
BOOK = "BOOK"
CASH_LIKE = frozenset({"SGOV", "FDRXX", "CUR:USD"})
CASH_RETURN = 0.04
CMA_VOL_PCT = 16.0  # the wealthplan project's assumed book volatility
TRADING_DAYS, LOOKBACK, MIN_OVERLAP = 252, 252, 120
CURVE_DAYS = 365  # the window of a drawdown rebuilt from holdings, as ``audit``'s
DRAWDOWN_KEYS = frozenset({"book:max_drawdown", "book:current_drawdown"})
STOCK_CORR = "book:weighted_avg_stock_corr_spy"  # an average over names, not the book's own
BOOK_CORR = "book:portfolio_corr_spy"
REBUILT_R2, REBUILT_BETA = "book:r_squared_rebuilt", "book:beta_rebuilt"
TRACKER_CURVE = frozenset({"book:r_squared", "book:beta", "book:sharpe", "book:sortino"})
R2_CONFLICT = 0.20  # a wider gap between the tracker's and the rebuilt R² is a conflict
MIN_COVERED = 0.80  # the median day's priced weight a rebuilt regression needs
POSTURE_LABELS = {
    STOCK_CORR: "weighted avg stock corr vs SPY",
    BOOK_CORR: "portfolio corr (r) vs SPY",
    "book:r_squared": "portfolio R² vs SPY, tracker",
    "book:beta": "beta, tracker",
    REBUILT_R2: "portfolio R² vs SPY, rebuilt from holdings",
    REBUILT_BETA: "beta vs SPY, rebuilt from holdings",
    "book:gross_long_weight": "gross long weight, share of NAV",
    "book:short_option_margin_offset": "short option and margin offset, share of NAV",
    "book:sector:Unclassified": "outside the sector mix (short option and margin offset), share of NAV",
}
DRAWDOWNS = (("-20%", -0.20), ("-30%", -0.30), ("-40%", -0.40), ("-50%", -0.50))
LATAM = {"MELI": -38.0, "NU": -52.0}  # legacy fallbacks when no bear DCF is stored
OTHER_EQUITY_STRESS = -15.0
ZONES = (
    (20.0, "exceptional", "full hold/trim/diversify comparison"),
    (15.0, "highly_concentrated", "a high evidence hurdle for any add"),
    (12.0, "concentrated", "triggers an explicit hold-versus-trim assessment"),
    (10.0, "meaningful", "show risk contribution when adding; no trim implication"),
    (0.0, "ordinary", "weight alone creates no concern"),
)
PLAN_EVENTS = {
    "baby": ("birth_date", "baby window"),
    "buy_house": ("purchase_date", "home purchase"),
    "move": ("move_date", "relocation"),
    "work_break": ("start_date", "work break"),
    "startup": ("start_date", "startup transition"),
    "exit_payout": ("payout_date", "liquidity event"),
}


def _stamp() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        got = float(value)
    except ValueError:
        return None
    return got if math.isfinite(got) else None


def _row(
    key: str, day: str, value: float | None, unit: str, publisher: str, detail: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": BOOK,
        "kind": "weight",
        "observed_on": day,
        "period_end": None,
        "value": value,
        "unit": unit,
        "currency": None,
        "publisher": publisher,
        "detail_json": json.dumps(dict(detail), sort_keys=True),
        "captured_at": _stamp(),
        "supersedes_id": None,
    }


def sync(
    store: KernelStore,
    base: str | None = None,
    *,
    today: dt.date,
    get: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Store the tracker's weights and posture ratios for its snapshot date. ``get`` reads
    one API path (the tracker over loopback by default). An option symbol or a negative weight
    is never a holding (``book:short_option_margin_offset`` sums them), and an issuer's share
    classes are one weight under the kernel's ticker. A drawdown the tracker withholds is
    rebuilt from the stored holdings and says so. The book's R² and beta to SPY are always
    rebuilt beside the tracker's; on a conflict the tracker's rows are flagged and the rebuilt
    correlation is kept."""
    url = base or os.environ.get("PORTFOLIO_TRACKER_URL") or roster.TRACKER_URL

    def tracker(path: str) -> dict[str, Any]:
        return roster.fetch(url, path)

    fetch = get or tracker
    try:
        positions = fetch("/api/v1/portfolio/positions")
    except roster.TrackerError as error:
        return {"status": "failed", "reason": str(error)}
    day = str(positions.get("snapshot_date") or today.isoformat())[:10]
    weights: dict[str, float] = {}
    funds: set[str] = set()
    left_out = {"options": 0.0, "short_or_margin": 0.0}
    for p in roster.records(positions, "positions"):
        pct = _num(p.get("percent_of_portfolio"))
        symbol = str(p.get("ticker") or "")
        option = bool(p.get("option_contract")) or issuers.is_option_symbol(symbol)
        if option or (pct is not None and pct < 0):
            left_out["options" if option else "short_or_margin"] += (pct or 0.0) / 100.0
            continue
        if symbol and pct is not None and pct > 0:
            ticker = issuers.kernel_ticker(symbol)
            weights[ticker] = weights.get(ticker, 0.0) + pct / 100.0
            funds |= {ticker} if " ETF" in f" {p.get('name') or ''} ".upper() else set()
    source = {"source": "/api/v1/portfolio/positions"}
    rows = [
        _row(
            f"weight:{t}",
            day,
            w,
            "ratio",
            PUBLISHER,
            source | ({"fund": True} if t in funds else {}),
        )
        for t, w in sorted(weights.items())
    ]
    # A weight stored today under another share class is now part of the kernel ticker's.
    rows += [
        _row(f"weight:{alias}", day, None, "ratio", PUBLISHER, source | {"merged_into": t})
        for t in sorted(weights)
        for alias in issuers.ticker_aliases(t)[1:]
        if (held := store.series(f"weight:{alias}", start=day, end=day))
        and held[-1]["value"] is not None
    ]
    # What the holdings leave out of the tracker's 100% of NAV, so 102% long is never unexplained.
    parts = source | {"field": "percent_of_portfolio", "weight_basis": "nav"}
    for key, value, detail in (
        ("book:gross_long_weight", sum(weights.values()), parts),
        ("book:short_option_margin_offset", sum(left_out.values()), parts | left_out),
    ):
        rows += [_row(key, day, value, "ratio", CALC, detail)] if weights else []
    store.add_series(rows)  # first: the rebuilt curve below reads this snapshot too
    rows = list[dict[str, Any]]()
    reasons: list[str] = []
    values: dict[str, float] = {}
    risk_read = False

    @functools.cache
    def curve() -> audit.Curve | None:
        from kernel import audit  # audit builds on this module

        got = audit.holdings_curve(store, audit.weight_snapshots(store, day), day, CURVE_DAYS)
        return None if isinstance(got, dict) else got

    for path, picks in (
        (
            "/api/v1/analytics/positioning",
            {
                "positioning.concentration.top1_weight_pct": ("book:top1_weight", "ratio", 100.0),
                "positioning.concentration.top5_weight_pct": ("book:top5_weight", "ratio", 100.0),
                "positioning.concentration.top10_weight_pct": ("book:top10_weight", "ratio", 100.0),
                "positioning.concentration.hhi": ("book:hhi", "index", 1.0),
                "positioning.concentration.effective_holdings": (
                    "book:effective_holdings",
                    "count",
                    1.0,
                ),
                "positioning.weighted_avg_correlation_spy": (
                    STOCK_CORR,
                    "coefficient",
                    1.0,
                ),
            },
        ),
        (
            "/api/v1/analytics/risk",
            {
                "drawdown.max_drawdown_pct": ("book:max_drawdown", "ratio", 100.0),
                "drawdown.current_drawdown_pct": ("book:current_drawdown", "ratio", 100.0),
                "beta.beta": ("book:beta", "coefficient", 1.0),
                "beta.sharpe": ("book:sharpe", "coefficient", 1.0),
                "beta.sortino": ("book:sortino", "coefficient", 1.0),
                "beta.r_squared": ("book:r_squared", "coefficient", 1.0),
                "beta.risk_free_annual": ("book:risk_free", "ratio", 1.0),
            },
        ),
    ):
        try:
            payload = fetch(path)
        except roster.TrackerError as error:
            reasons.append(str(error))
            continue
        risk_read = risk_read or path.endswith("/risk")
        meta = cast(dict[str, Any], payload.get("meta") or {})
        nested = payload.get("positioning")  # the live API nests the cuts under "positioning"
        tilt = growth_tilt(cast(dict[str, Any], nested)) if isinstance(nested, dict) else None
        if tilt is not None:
            detail = {"source": path, "field": "correlations[].beta_qqq - beta_spy"}
            rows.append(_row("book:growth_tilt", day, tilt, "coefficient", CALC, detail))
        for bucket in (
            roster.records(cast(dict[str, Any], nested), "by_sector")
            if isinstance(nested, dict)
            else []
        ):
            pct = _num(bucket.get("weight_pct"))
            if bucket.get("label") and pct is not None:  # the candidate-fit sector weights
                detail = {"source": path, "field": "positioning.by_sector[].weight_pct"}
                key = f"book:sector:{bucket['label']}"
                rows.append(_row(key, day, pct / 100.0, "ratio", PUBLISHER, detail))
        for dotted, (key, unit, scale) in picks.items():
            node: object = payload
            parent: object = None  # the leaf's section, which carries its reason codes
            for part in dotted.split("."):
                parent = node
                node = cast(dict[str, object], node).get(part) if isinstance(node, dict) else None
            value = _num(node)
            if value is None:
                section = cast(dict[str, object], parent) if isinstance(parent, dict) else {}
                codes = cast(list[str], section.get("calculation_reason_codes") or [])
                reasons.append(f"{key}:unavailable" + (f" ({', '.join(codes)})" if codes else ""))
                rebuilt = curve() if key in DRAWDOWN_KEYS else None
                if rebuilt is not None:
                    rows.append(_rebuilt_drawdown(key, day, rebuilt, codes))
                    continue
                status = {"status": "unavailable", "reason_codes": codes, "source": path}
                rows.append(_row(key, day, None, unit, PUBLISHER, status))  # shown, never dropped
                continue
            values[key] = value / scale
            rows.append(
                _row(
                    key,
                    day,
                    value / scale,
                    unit,
                    PUBLISHER,
                    {"source": path, "field": dotted, "as_of": meta.get("as_of")},
                )
            )
    if risk_read:
        r2, beta = values.get("book:r_squared"), values.get("book:beta")
        fit = _spy_fit(store, day, weights, curve)
        conflict = _r2_conflict(r2, beta, fit)
        for row in rows if conflict else []:
            if row["series_key"] in TRACKER_CURVE and row["value"] is not None:
                detail = json.loads(row["detail_json"]) | conflict
                row["detail_json"] = json.dumps(detail, sort_keys=True)
        rows += _rebuilt_fit_rows(day, fit)
        rows.append(_book_correlation(day, r2, beta, fit, conflict))
    store.add_series(rows)
    return {
        "status": "ok" if weights else "failed",
        "snapshot_date": day,
        "names": len(weights),
        "reasons": reasons,
    }


def _rebuilt_drawdown(
    key: str, day: str, curve: audit.Curve, codes: Sequence[str]
) -> dict[str, Any]:
    """A drawdown the tracker withheld, from the stored weight snapshots and adjusted closes."""
    falls = curve.drawdowns
    detail = {
        "basis": "holdings_reconstructed_fallback",
        "label": "rebuilt from stored holdings weights and adjusted closes; the tracker gave none",
        "tracker_reason_codes": list(codes),
        "window_start": curve.dates[0],
        "window_end": curve.dates[-1],
        "trading_days": len(curve.log_returns),
        "least_covered_weight": round(min(curve.covered), 4),
    }
    return _row(key, day, min(falls) if "max" in key else falls[-1], "ratio", CALC, detail)


def _spy_fit(
    store: KernelStore,
    day: str,
    weights: Mapping[str, float],
    curve: Callable[[], audit.Curve | None],
) -> dict[str, Any] | None:
    """The book against SPY from its own holdings: correlation, beta and R² of daily log
    returns. The dated weight snapshots when they span ``MIN_OVERLAP`` days, else today's
    weights held over the year; ``None`` without that much price history."""
    from kernel import audit  # audit builds on this module

    def held_today() -> audit.Curve | None:
        since = (dt.date.fromisoformat(day) - dt.timedelta(days=CURVE_DAYS)).isoformat()
        got = audit.holdings_curve(store, [(since, dict(weights))], day, CURVE_DAYS)
        return None if isinstance(got, dict) else got

    for basis, build in (("dated_weight_snapshots", curve), ("current_weights", held_today)):
        got = build()
        if (
            got is None
            or len(got.log_returns) < MIN_OVERLAP
            or statistics.median(got.covered) < MIN_COVERED
        ):
            continue
        try:
            r = statistics.correlation(got.log_returns, got.spy_log_returns)
            slope = statistics.linear_regression(got.spy_log_returns, got.log_returns).slope
        except statistics.StatisticsError:  # a flat series has none
            continue
        return {
            "correlation": r,
            "beta": slope,
            "r_squared": r * r,
            "detail": {
                "basis": "holdings_reconstructed",
                "weights": basis,
                "window_start": got.dates[0],
                "window_end": got.dates[-1],
                "trading_days": len(got.log_returns),
                "least_covered_weight": round(min(got.covered), 4),
            },
        }
    return None


def _r2_conflict(
    r_squared: float | None, beta: float | None, fit: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The flag for a tracker R² the holdings do not support, else empty. Each R² carries the
    sign of its beta, so a book said to move against SPY conflicts with one that follows it."""
    if r_squared is None or fit is None:
        return {}
    r, rebuilt = float(fit["correlation"]), float(fit["r_squared"])
    gap = math.copysign(r_squared, r if beta is None else beta) - math.copysign(rebuilt, r)
    if abs(gap) <= R2_CONFLICT and 0.0 <= r_squared <= 1.0:
        return {}
    return {
        "label": f"the tracker's return series is in doubt: its R² to SPY is {r_squared:.2f}, "
        f"the holdings rebuild gives {rebuilt:.2f}",
        "tracker_conflict": {
            "tracker_r_squared": r_squared,
            "tracker_beta": beta,
            "rebuilt_r_squared": rebuilt,
            "rebuilt_beta": fit["beta"],
        },
    }


def _rebuilt_fit_rows(day: str, fit: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The rebuilt R² and beta, stored on every sync so an old one never outlives its day."""
    missing = {"status": "unavailable", "reason_codes": ["insufficient_price_history"]}
    detail = fit["detail"] if fit else missing
    return [
        _row(key, day, fit[field] if fit else None, "coefficient", CALC, detail)
        for key, field in ((REBUILT_R2, "r_squared"), (REBUILT_BETA, "beta"))
    ]


def _book_correlation(
    day: str,
    r_squared: float | None,
    beta: float | None,
    fit: Mapping[str, Any] | None,
    conflict: Mapping[str, Any],
) -> dict[str, Any]:
    """The whole book's correlation to SPY: the root of the tracker's R² with the sign of its
    beta, so the two never disagree. The holdings rebuild gives a sign the tracker lacks, and
    the correlation itself when there is no R² or the tracker's conflicts with it."""
    r: float | None = None
    detail: dict[str, Any] = {"basis": "sign(beta) * sqrt(r_squared)"}
    if fit is not None and (r_squared is None or conflict):
        r, detail = float(fit["correlation"]), {**fit["detail"], **conflict}
    elif r_squared is not None and 0.0 <= r_squared <= 1.0:
        slope = beta if beta is not None else fit["correlation"] if fit else None
        r = math.copysign(math.sqrt(r_squared), slope) if slope is not None else None
    if r is None:
        codes = ["no_beta_sign" if r_squared is not None else "no_r_squared_or_price_history"]
        detail = {"status": "unavailable", "reason_codes": codes}
    return _row(BOOK_CORR, day, r, "coefficient", CALC, detail)


def normalized_weights(weights: Mapping[str, float]) -> dict[str, float]:
    """Each long holding's share of the gross long book, summing to 1: the one weight convention
    of every risk reading. The tracker's percent of NAV sums past 100% when a short option or a
    margin debit offsets it (``book:short_option_margin_offset``)."""
    held = {t: w for t, w in weights.items() if w > 0}
    total = math.fsum(held.values())
    return {t: w / total for t, w in held.items()}


def normalized_rows(rows: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``book`` weight rows on the ``normalized_weights`` convention; the detail keeps the raw
    share of NAV as ``raw_nav_weight``."""
    raw = {t: float(r["value"] or 0.0) for t, r in rows.items()}
    out: dict[str, dict[str, Any]] = {}
    for t, w in normalized_weights(raw).items():
        detail = {"raw_nav_weight": raw[t]} | json.loads(rows[t]["detail_json"] or "{}")
        out[t] = dict(rows[t]) | {"value": w, "detail_json": json.dumps(detail, sort_keys=True)}
    return out


def growth_tilt(positioning: Mapping[str, Any]) -> float | None:
    """The weighted beta to QQQ less the weighted beta to SPY, each leg renormalized over the
    names with that estimate (legacy ``portfolio_risk.factor_exposure_rollup``)."""
    rows = roster.records(positioning, "correlations")
    legs: list[float] = []
    for field in ("beta_qqq", "beta_spy"):
        pairs = [
            (w, b)
            for r in rows
            if (w := _num(r.get("weight_pct")) or 0) > 0 and (b := _num(r.get(field))) is not None
        ]
        total = sum(w for w, _ in pairs)
        if not total:
            return None
        legs.append(sum(w * b for w, b in pairs) / total)
    return legs[0] - legs[1]


def book(store: KernelStore, on: str | None = None) -> dict[str, Any]:
    """The latest stored readings on or before ``on``: weights and posture ratios with cites."""
    latest: dict[str, Any] = {}
    for key in store.series_keys(BOOK, "weight"):
        found = store.series(key, end=on, latest_only=True)
        if found and (found[0]["value"] is not None or key.startswith("book:")):
            latest[key] = found[0]
    day = max(
        (str(r["observed_on"]) for k, r in latest.items() if k.startswith("weight:")), default=None
    )
    weights = {
        k.split(":", 1)[1]: r
        for k, r in latest.items()
        if k.startswith("weight:") and str(r["observed_on"]) == day
    }
    weights = {  # a day stored before share classes were merged
        t if (name := issuers.kernel_ticker(t)) in weights else name: r for t, r in weights.items()
    }
    posture = {k: r for k, r in latest.items() if k.startswith("book:")}
    if (older := posture.pop("book:correlation_spy", None)) is not None:
        posture.setdefault(STOCK_CORR, older)  # stored before the key said what it averages
    return {"as_of": day, "weights": weights, "posture": posture}


def posture_label(key: str) -> str:
    return POSTURE_LABELS.get(key) or key.split(":", 1)[1].replace("_", " ")


def zone(weight: float) -> tuple[str, str]:
    pct = weight * 100.0
    return next((name, treatment) for floor, name, treatment in ZONES if pct >= floor)


def cash_need(root: Path | None = None, today: dt.date | None = None) -> dict[str, Any]:
    """The wealthplan cash-need band: labels only, never an amount."""
    roots = [Path(os.environ["WEALTHPLAN_ROOT"])] if os.environ.get("WEALTHPLAN_ROOT") else []
    roots += [
        Path.home() / ".gemini/antigravity/scratch/wealthplan",
        Path("/Applications/wealthplan"),
    ]
    found = [r for r in roots if (r / "data" / "plan.local.json").is_file()]
    root = root or (found[0] if found else roots[0])
    path, today = root / "data" / "plan.local.json", today or dt.date.today()
    try:
        plan = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {"band": None, "reason": "no wealthplan plan file", "as_of": None}
    events = (
        cast(list[object], (plan.get("baseline") or {}).get("events") or [])
        if isinstance(plan, dict)
        else []
    )
    reasons: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = PLAN_EVENTS.get(str(cast(dict[str, object], event).get("type")))
        when = str(cast(dict[str, object], event).get(kind[0]) or "")[:10] if kind else ""
        try:
            days = (dt.date.fromisoformat(when) - today).days
        except ValueError:
            continue
        if kind and 0 <= days <= 730 and kind[1] not in reasons:
            reasons.append(kind[1])
    stamp = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.UTC).date().isoformat()
    return {"band": "elevated" if reasons else "normal", "reasons": reasons, "as_of": stamp}


# --- realized volatility and the book_cma.json hand-off ---------------------------------------


def _returns(store: KernelStore, ticker: str, on: str) -> dict[str, float]:
    closes = market.adjusted(store, ticker, on)  # legacy portfolio_montecarlo: FMP adjClose
    return {d: math.log(c / p) for (_, p), (d, c) in itertools.pairwise(closes)}


def book_cma(
    store: KernelStore, *, on: str, n_paths: int = 50_000, seed: int = 42, t_df: int = 4
) -> dict[str, Any] | None:
    """Realized book volatility and tails in the legacy ``BookCmaExport`` schema, or ``None``
    with too little shared daily history (two names, 120 common days)."""
    import numpy as np

    held = book(store, on)
    raw = {t: float(r["value"]) for t, r in held["weights"].items()}
    weights = normalized_weights(raw)
    cash = {t: w for t, w in weights.items() if t in CASH_LIKE}
    risky = {t: w for t, w in weights.items() if t not in CASH_LIKE}
    series = {t: _returns(store, t, on) for t in sorted(risky)}
    dropped = {
        t: f"only {len(r)} daily returns on file (need {MIN_OVERLAP})"
        for t, r in series.items()
        if len(r) < MIN_OVERLAP
    }
    kept = [t for t in series if t not in dropped]
    shared: set[str] = set(series[kept[0]]) if kept else set()
    for t in kept[1:]:
        shared &= set(series[t])
    common = sorted(shared)[-LOOKBACK:]
    if len(kept) < 2 or len(common) < MIN_OVERLAP:
        return None
    matrix = np.array([[series[t][d] for t in kept] for d in common])
    mean, cov = matrix.mean(axis=0) * TRADING_DAYS, np.cov(matrix, rowvar=False) * TRADING_DAYS
    chol = np.linalg.cholesky(cov + 1e-12 * np.eye(len(kept)))
    rng = np.random.default_rng(seed)
    shock = rng.standard_normal(size=(n_paths, len(kept))) @ chol.T
    scale = np.sqrt(t_df / rng.chisquare(df=t_df, size=n_paths))
    w = np.array([risky[t] for t in kept])
    cash_part = sum(cash.values()) * CASH_RETURN
    paths = {
        "normal": np.expm1(mean + shock) @ w + cash_part,
        "student_t": np.expm1(mean + shock * scale[:, None]) @ w + cash_part,
    }

    def tail(method: str) -> dict[str, Any]:
        raw = paths[method]
        clipped = np.clip(raw, -1.0, 50.0)
        return {
            "method": method,
            "mean_pct": float(clipped.mean()) * 100,
            "vol_pct": float(clipped.std(ddof=1)) * 100,
            "pct_5th": float(np.percentile(raw, 5)) * 100,
            "pct_1st": float(np.percentile(raw, 1)) * 100,
            "prob_below": {label: float((raw < cut).mean()) for label, cut in DRAWDOWNS},
        }

    modeled = 100.0 * (sum(risky[t] for t in kept) + sum(cash.values()))
    return {
        "computed_at": dt.datetime.now(dt.UTC).replace(tzinfo=None).isoformat(timespec="seconds"),
        "weights_as_of": held["as_of"],
        "tickers_modeled": kept,
        "n_tickers_modeled": len(kept),
        "modeled_weight_pct": modeled,
        "unmodeled_weight_pct": max(0.0, 100.0 - modeled),
        "weight_basis": "share of gross long holdings",
        "raw_nav_weight_pct": {t: w * 100 for t, w in sorted(raw.items())},
        "dropped": dropped,
        "wealthplan_cma_assumed_vol_pct": CMA_VOL_PCT,
        "book_vol": {
            "cov_based_pct": math.sqrt(max(float(w @ cov @ w), 0.0)) * 100,
            "simulated_normal_pct": tail("normal")["vol_pct"],
        },
        "normal_tail": tail("normal"),
        "student_t_tail": tail("student_t"),
        "t_df": t_df,
        "n_paths": n_paths,
        "seed": seed,
        "drift_source": "sample mean of the aligned daily log returns, annualized (x252) — "
        "regime-biased by the lookback window, treat as low-confidence",
        "joint_latam_stress": latam_stress(store, weights, on),
    }


def latam_stress(
    store: KernelStore, weights: Mapping[str, float], on: str
) -> dict[str, Any] | None:
    """MELI and NU at their stored bear-case DCF value at once (the fallback when that DCF is not
    reviewed); other equities -15%; cash flat."""
    legs: list[dict[str, Any]] = []
    notes: list[str] = []
    total = 0.0
    for t, w in sorted(weights.items()):
        if t in CASH_LIKE:
            ret, label = 0.0, "cash-like (flat)"
        elif t in LATAM:
            run, why = dcf.latest(store, t), "no bear DCF stored"
            review = dcf.review_state(store, run, on) if run is not None else None
            if review is not None and review.state == "unreviewed":
                run, why = None, "the DCF is not reviewed"
            elif review is not None and review.price is None:
                run, why = None, review.why
            bear = (
                json.loads(run["detail_json"])["scenarios"]["bear"]["value_per_share"]
                if run
                else None
            )
            if run is not None and bear is not None and review is not None and review.price:
                ret = max(-1.0, float(bear) / review.price - 1) * 100
                label = f"stored bear-case DCF [s:{run['id']}]"
            else:
                ret, label = LATAM[t], f"fallback {LATAM[t]:+.0f}% ({why})"
                notes.append(f"fallback used for {t}: {why}")
        else:
            ret, label = OTHER_EQUITY_STRESS, "other equities (generic macro drag)"
        total += w * ret
        legs.append({"ticker": t, "weight_pct": w * 100, "return_pct": ret, "label": label})
    if not legs:
        return None
    return {
        "scenario_id": "joint_latam",
        "title": "Joint LatAm credit/macro shock",
        "book_return_pct": total,
        "legs": sorted(legs, key=lambda leg: leg["return_pct"]),
        "notes": notes,
    }


def save_vol(store: KernelStore, export: Mapping[str, Any], on: str) -> dict[str, int]:
    """Store the realized volatility beside the wealthplan constant, so answers cite both."""
    detail = {
        "n_paths": export["n_paths"],
        "seed": export["seed"],
        "tickers": export["tickers_modeled"],
    }
    ids = store.add_series(
        [
            _row(
                "book:realized_vol",
                on,
                export["book_vol"]["cov_based_pct"] / 100,
                "ratio",
                CALC,
                detail,
            ),
            _row(
                "book:wealthplan_cma_vol",
                on,
                CMA_VOL_PCT / 100,
                "ratio",
                "wealthplan_cma (constant)",
                {"note": "the wealthplan plan's assumed book volatility"},
            ),
        ]
    )
    return {"book:realized_vol": ids[0], "book:wealthplan_cma_vol": ids[1]}


def chip(store: KernelStore, on: str | None = None) -> str:
    vol = book(store, on)["posture"].get("book:realized_vol")
    mine = (
        f"{float(vol['value']) * 100:.0f}%"
        if vol is not None and vol["value"] is not None
        else "not computed"
    )
    return f"wealthplan CMA assumes {CMA_VOL_PCT:.0f}% vol · this book {mine}"


# --- evidence for portfolio questions --------------------------------------------------------


def evidence(store: KernelStore, *, on: dt.date) -> tuple[dict[str, Any], dict[str, str], set[str]]:
    """Weights, posture, each held name's valuation and code case verdict, as cited rows; plus
    the verdicts and unported cases the gate holds an answer to (keys ``<TICKER>.case``)."""
    day = on.isoformat()
    held = book(store, day)

    cite = valuation.cited

    names: list[dict[str, Any]] = []
    verdicts: dict[str, str] = {}
    unported: set[str] = set()
    for t, w in sorted(held["weights"].items(), key=lambda kv: -float(kv[1]["value"])):
        entry: dict[str, Any] = {"ticker": t, "weight": cite(w), "zone": zone(float(w["value"]))}
        issuer_id = store.issuer_id(t)
        if issuer_id is not None:
            from kernel import ask

            period = ask.latest_period(store, issuer_id)
            owner = thesis.get(t)
            if period is not None:
                found, gaps = artifacts.stored_verdicts(store, issuer_id, period, owner)
                if thesis.CASE in found:
                    verdicts[f"{t}.{thesis.CASE}"] = found[thesis.CASE]
                    entry["case"] = {
                        "cite": f"[t:{t}.{thesis.CASE}]",
                        "verdict": found[thesis.CASE],
                        "period_end": period,
                    }
                    unported |= {f"{t}.{thesis.CASE}"} if thesis.CASE in gaps else set()
            v = valuation.compute(store, t, on)
            entry["valuation"] = v.evidence()
            entry["valuation_gaps"] = v.gaps
        names.append(entry)
    posture = {k.split(":", 1)[1]: cite(r) for k, r in held["posture"].items()}
    return (
        {
            "as_of": held["as_of"],
            "holdings": names,
            "posture": posture,
            "cash_need": cash_need(),
            "cma_chip": chip(store, day),
        },
        verdicts,
        unported,
    )
