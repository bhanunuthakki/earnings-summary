"""Headless ex-post positioning accountability (CLI / skill only, off ``/risk`` HTML).

Audits two loops from stored kernel data without raw USD amounts or account names:
1. Realized book drawdowns, volatility, and sleeve/holding drawdown attribution from
   dated ``BOOK`` weight snapshots vs. prior modeled stress, tail, and crisis envelopes.
2. Sizing/rotation call follow-through and ex-post relative hit rate by joining
   ``journal`` (``intent`` / ``decision``), ``predictions``, dated ``BOOK`` weights, and
   dividend-adjusted closes.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import numpy as np

from kernel import portfolio, predictions, risk
from kernel.store import KernelStore

_ADD_RE = re.compile(r"\b(add|buy|initiat|increas|top up|size up)\w*\b", re.I)
_TRIM_RE = re.compile(r"\b(trim|sell|exit|reduc|cut|pare)\w*\b", re.I)


def _detail(raw: str | None) -> dict[str, Any]:
    loaded: object = json.loads(raw or "{}")
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}


def weight_snapshots(store: KernelStore, on: str) -> list[tuple[str, dict[str, float]]]:
    """Chronological ``(date, {ticker: weight_fraction})`` snapshots from ``BOOK`` series."""
    by_day: dict[str, dict[str, float]] = {}
    for key in store.series_keys("BOOK", "weight"):
        if not key.startswith("weight:"):
            continue
        ticker = key.split(":", 1)[1].upper()
        for row in store.series(key, end=on):
            val = row["value"]
            if val is not None and float(val) > 0:
                by_day.setdefault(str(row["observed_on"]), {})[ticker] = float(val)
    return [(d, by_day[d]) for d in sorted(by_day)]


def _price_on_or_after(series: Sequence[tuple[str, float]], day: str) -> tuple[str, float] | None:
    for d, px in series:
        if d >= day and px > 0:
            return d, px
    return None


def _price_on_or_before(series: Sequence[tuple[str, float]], day: str) -> tuple[str, float] | None:
    found: tuple[str, float] | None = None
    for d, px in series:
        if d <= day and px > 0:
            found = (d, px)
        elif d > day:
            break
    return found


def _rel_return(
    stock: Sequence[tuple[str, float]],
    spy: Sequence[tuple[str, float]],
    start: str,
    end: str,
) -> float | None:
    s0, s1 = _price_on_or_after(stock, start), _price_on_or_before(stock, end)
    b0, b1 = _price_on_or_after(spy, start), _price_on_or_before(spy, end)
    if not s0 or not s1 or not b0 or not b1 or s1[0] <= s0[0] or b1[0] <= b0[0]:
        return None
    r_stock = (s1[1] / s0[1] - 1.0) * 100
    r_spy = (b1[1] / b0[1] - 1.0) * 100
    return round(r_stock - r_spy, 2)


def _realized_vs_modeled(
    store: KernelStore,
    snaps: Sequence[tuple[str, dict[str, float]]],
    on: str,
    lookback_days: int,
    root: Path | None,
) -> dict[str, Any]:
    if not snaps:
        return {"available": False, "reason": "no BOOK weight snapshots stored"}
    cutoff = (dt.date.fromisoformat(on) - dt.timedelta(days=lookback_days)).isoformat()
    start_day = max(cutoff, snaps[0][0])
    all_tickers = sorted({t for _, w in snaps for t in w} | {"SPY"})
    px_map = {t: dict(risk.closes(store, t, on)) for t in all_tickers}
    spy_days = sorted(d for d in px_map.get("SPY", {}) if start_day <= d <= on)
    if len(spy_days) < 20:
        return {
            "available": False,
            "reason": f"only {len(spy_days)} trading days with SPY closes since {start_day} (need ≥ 20)",
            "snapshots": len(snaps),
            "window_start": start_day,
            "window_end": on,
        }

    def snap_for(day: str) -> dict[str, float]:
        chosen = snaps[0][1]
        for sd, sw in snaps:
            if sd <= day:
                chosen = sw
            else:
                break
        return chosen

    nav = [1.0]
    daily_log: list[float] = []
    daily_dates: list[str] = [spy_days[0]]
    daily_contribs: list[dict[str, float]] = []
    for i in range(1, len(spy_days)):
        d_prev, d_cur = spy_days[i - 1], spy_days[i]
        w = snap_for(d_prev)
        total_w = sum(w.values())
        if total_w <= 0:
            continue
        day_ret = 0.0
        covered = 0.0
        c_day: dict[str, float] = {}
        for t, wt in w.items():
            nw = wt / total_w
            if t in risk.CASH and (d_cur not in px_map[t] or d_prev not in px_map[t]):
                covered += nw
                c_day[t] = 0.0
                continue
            p0, p1 = px_map[t].get(d_prev), px_map[t].get(d_cur)
            if p0 and p1 and p0 > 0:
                r = p1 / p0 - 1.0
                covered += nw
                day_ret += nw * r
                c_day[t] = nw * r
        if covered < 0.30:
            continue
        day_ret /= covered
        nav.append(nav[-1] * (1.0 + day_ret))
        daily_log.append(math.log(max(1e-9, 1.0 + day_ret)))
        daily_dates.append(d_cur)
        daily_contribs.append({t: v / covered for t, v in c_day.items()})

    if len(daily_log) < 19:
        return {"available": False, "reason": "insufficient covered trading days in lookback"}

    arr = np.array(nav)
    peaks = np.maximum.accumulate(arr)
    dds = arr / peaks - 1.0
    trough_idx = int(np.argmin(dds))
    peak_idx = int(np.argmax(arr[: trough_idx + 1]))
    max_dd = float(dds[trough_idx]) * 100
    peak_date, trough_date = daily_dates[peak_idx], daily_dates[trough_idx]

    # Holding pain attribution over the peak->trough drawdown window
    attrib: dict[str, float] = {}
    for step in daily_contribs[peak_idx:trough_idx]:
        for t, c in step.items():
            attrib[t] = attrib.get(t, 0.0) + c * 100
    pain_top = sorted(
        ({"ticker": t, "nav_contrib_pct": round(v, 2)} for t, v in attrib.items()),
        key=lambda r: r["nav_contrib_pct"],
    )[:6]

    spy_s0, spy_s1 = px_map["SPY"][daily_dates[0]], px_map["SPY"][daily_dates[-1]]
    spy_ret = (spy_s1 / spy_s0 - 1.0) * 100
    book_ret = (nav[-1] - 1.0) * 100
    spy_dd_win = (px_map["SPY"][trough_date] / px_map["SPY"][peak_date] - 1.0) * 100
    real_vol = float(np.std(daily_log, ddof=0) * math.sqrt(252)) * 100
    worst_1d = float(min(math.exp(x) - 1.0 for x in daily_log)) * 100
    worst_5d = (
        float(min(math.exp(sum(daily_log[i : i + 5])) - 1.0 for i in range(len(daily_log) - 4)))
        * 100
        if len(daily_log) >= 5
        else None
    )

    # Prior modeled envelope evaluated at the start of the audit window (as-of start_day)
    basis_day = (
        snaps[0][0] if snaps[0][0] >= start_day else max(sd for sd, _ in snaps if sd <= start_day)
    )
    held_start = portfolio.book(store, basis_day)
    rows_start = held_start["weights"]
    w_start = {t: float(r["value"]) for t, r in rows_start.items() if float(r["value"]) > 0}
    sl = risk.sleeves(store, rows_start)
    mix = {
        s: sum(w_start[t] for t, k in sl.items() if k == s) * 100
        for s in ("passive", "active", "cash", "unclassified")
    }
    crises = risk.crisis_replays(store, w_start, basis_day)
    macro = risk.macro_shocks(store, w_start, basis_day)
    dur = risk.duration(store, rows_start, basis_day, root)
    grps = risk.clusters(store, rows_start, basis_day, root)
    hy = risk.stresses(rows_start, mix, dur, grps, crises, macro)["hybrid"]
    cma = portfolio.book_cma(store, on=basis_day, n_paths=10_000)
    tail_5th = float(cma["student_t_tail"]["pct_5th"]) if cma else None
    mod_vol = float(cma["annualized_vol_pct"]) if cma else None
    worst_stress = float(hy[0]["book_pct"]) if hy else None
    c22 = next((c for c in crises if c["id"] == "bear_2022" and c.get("available")), None)
    flag = (
        "tail_breach"
        if tail_5th is not None and max_dd < tail_5th
        else "within_envelope"
        if tail_5th is not None
        else "envelope_unavailable"
    )
    return {
        "available": True,
        "window_start": daily_dates[0],
        "window_end": daily_dates[-1],
        "trading_days": len(daily_log),
        "snapshots_used": len(snaps),
        "realized": {
            "book_return_pct": round(book_ret, 2),
            "spy_return_pct": round(spy_ret, 2),
            "active_spread_bps": round((book_ret - spy_ret) * 100),
            "max_drawdown_pct": round(max_dd, 2),
            "peak_date": peak_date,
            "trough_date": trough_date,
            "spy_during_trough_pct": round(spy_dd_win, 2),
            "annualized_vol_pct": round(real_vol, 2),
            "worst_1d_pct": round(worst_1d, 2),
            "worst_5d_pct": round(worst_5d, 2) if worst_5d is not None else None,
            "trough_attribution": pain_top,
        },
        "modeled_prior": {
            "as_of": basis_day,
            "worst_stress_pct": round(worst_stress, 2) if worst_stress is not None else None,
            "worst_stress_name": hy[0]["name"] if hy else None,
            "tail_5th_pct": round(tail_5th, 2) if tail_5th is not None else None,
            "modeled_vol_pct": round(mod_vol, 2) if mod_vol is not None else None,
            "crisis_2022_pct": c22["book_pct"] if c22 else None,
        },
        "comparison": {
            "drawdown_vs_tail_5th_pp": round(max_dd - tail_5th, 2)
            if tail_5th is not None
            else None,
            "vol_surprise_pp": round(real_vol - mod_vol, 2) if mod_vol is not None else None,
            "calibration_flag": flag,
        },
    }


def _weight_at(
    snaps: Sequence[tuple[str, dict[str, float]]], ticker: str, day: str
) -> float | None:
    chosen: dict[str, float] | None = None
    for sd, sw in snaps:
        if sd <= day:
            chosen = sw
        else:
            break
    return round(chosen.get(ticker, 0.0) * 100, 2) if chosen is not None else None


def _sizing_calls(
    store: KernelStore, snaps: Sequence[tuple[str, dict[str, float]]], on: str
) -> dict[str, Any]:
    spy = risk.closes(store, "SPY", on)
    cache: dict[str, list[tuple[str, float]]] = {}

    def px(t: str) -> list[tuple[str, float]]:
        if t not in cache:
            cache[t] = risk.closes(store, t, on)
        return cache[t]

    calls: list[dict[str, Any]] = []
    logged_windows: list[tuple[str, str]] = []
    for row in reversed(store.journal()):
        ticker = str(row["ticker"] or "").upper()
        if not ticker:
            continue
        kind = str(row["kind"])
        det = _detail(row["detail_json"])
        day = str(row["created_at"])[:10]
        if day > on:
            continue
        direction: str | None = None
        target_pct: float | None = None
        if kind == "intent" and det.get("intent_kind") == "target_weight_pct":
            target_pct = float(det["intent_value"])
            w0 = _weight_at(snaps, ticker, day)
            if w0 is not None:
                direction = (
                    "add"
                    if target_pct > w0 + 0.25
                    else "trim"
                    if target_pct < w0 - 0.25
                    else "hold"
                )
            else:
                direction = "add" if target_pct > 0 else "trim"
        elif kind == "decision":
            act = str(det.get("action") or row["body"] or "")
            if _ADD_RE.search(act):
                direction = "add"
            elif _TRIM_RE.search(act):
                direction = "trim"
            else:
                direction = "hold"
        else:
            continue

        logged_windows.append((ticker, day))
        w_before = _weight_at(snaps, ticker, day)
        w_after = _weight_at(snaps, ticker, on)
        delta_pp = (
            round(w_after - w_before, 2) if w_before is not None and w_after is not None else None
        )
        followed: bool | None = None
        if (
            target_pct is not None
            and w_before is not None
            and delta_pp is not None
            and direction in ("add", "trim")
        ):
            gap = target_pct - w_before
            followed = (delta_pp / gap) >= 0.25 if abs(gap) > 1e-6 else None
        elif delta_pp is not None and direction in ("add", "trim"):
            followed = delta_pp >= 0.5 if direction == "add" else delta_pp <= -0.5

        d0 = dt.date.fromisoformat(day)
        r30 = _rel_return(px(ticker), spy, day, min(on, (d0 + dt.timedelta(days=30)).isoformat()))
        r90 = _rel_return(px(ticker), spy, day, min(on, (d0 + dt.timedelta(days=90)).isoformat()))
        r_now = _rel_return(px(ticker), spy, day, on)

        def hit(rel: float | None, side: str = direction) -> bool | None:
            if rel is None or side not in ("add", "trim"):
                return None
            return rel > 0 if side == "add" else rel < 0

        signed_bps = (
            round((r_now if direction == "add" else -r_now) * 100)
            if r_now is not None and direction in ("add", "trim")
            else None
        )
        calls.append(
            {
                "journal_id": int(row["id"]),
                "date": day,
                "kind": kind,
                "ticker": ticker,
                "direction": direction,
                "status": str(row["status"]),
                "target_pct": target_pct,
                "weight_before_pct": w_before,
                "weight_after_pct": w_after,
                "weight_delta_pp": delta_pp,
                "followed_through": followed,
                "rel_vs_spy_30d_pct": r30,
                "rel_vs_spy_90d_pct": r90,
                "rel_vs_spy_to_date_pct": r_now,
                "hit_30d": hit(r30),
                "hit_90d": hit(r90),
                "hit_to_date": hit(r_now),
                "signed_alpha_bps": signed_bps,
            }
        )

    # Detect unlogged rotations >= 2.0pp between consecutive BOOK snapshots
    unlogged: list[dict[str, Any]] = []
    for (d_prev, w_prev), (d_cur, w_cur) in itertools.pairwise(snaps):
        cur_dt = dt.date.fromisoformat(d_cur)
        for t in sorted({*w_prev, *w_cur}):
            if t in risk.CASH:
                continue
            delta = round((w_cur.get(t, 0.0) - w_prev.get(t, 0.0)) * 100, 2)
            if abs(delta) < 2.0:
                continue
            has_log = any(
                lt == t and abs((cur_dt - dt.date.fromisoformat(ld)).days) <= 14
                for lt, ld in logged_windows
            )
            if not has_log:
                direction = "add" if delta > 0 else "trim"
                r_now = _rel_return(px(t), spy, d_cur, on)
                unlogged.append(
                    {
                        "from_date": d_prev,
                        "to_date": d_cur,
                        "ticker": t,
                        "direction": direction,
                        "weight_delta_pp": delta,
                        "rel_vs_spy_to_date_pct": r_now,
                        "hit_to_date": (r_now > 0 if direction == "add" else r_now < 0)
                        if r_now is not None
                        else None,
                    }
                )

    def rate(flags: Sequence[bool | None]) -> float | None:
        valid = [f for f in flags if f is not None]
        return round(sum(valid) / len(valid) * 100, 1) if valid else None

    alphas = [c["signed_alpha_bps"] for c in calls if c["signed_alpha_bps"] is not None]
    return {
        "summary": {
            "total_calls": len(calls),
            "scored_to_date": sum(c["hit_to_date"] is not None for c in calls),
            "follow_through_rate_pct": rate([c["followed_through"] for c in calls]),
            "hit_rate_30d_pct": rate([c["hit_30d"] for c in calls]),
            "hit_rate_90d_pct": rate([c["hit_90d"] for c in calls]),
            "hit_rate_to_date_pct": rate([c["hit_to_date"] for c in calls]),
            "mean_signed_alpha_bps": round(sum(alphas) / len(alphas)) if alphas else None,
            "unlogged_rotations_count": len(unlogged),
        },
        "calls": calls,
        "unlogged_rotations": unlogged,
    }


def _prediction_calibration(store: KernelStore, on: str) -> dict[str, Any]:
    rows = [r for r in store.journal() if r["kind"] == predictions.KIND]
    counts = {
        "total": len(rows),
        "open": 0,
        "overdue": 0,
        "confirmed": 0,
        "refuted": 0,
        "inconclusive": 0,
    }
    by_source: dict[str, dict[str, int]] = {}
    for r in rows:
        det = _detail(r["detail_json"])
        raw_src = det.get("source")
        src_kind = cast(dict[str, Any], raw_src).get("kind") if isinstance(raw_src, dict) else None
        src = str(src_kind or r["author"] or "unknown")
        bucket = by_source.setdefault(src, {"total": 0, "confirmed": 0, "refuted": 0, "open": 0})
        bucket["total"] += 1
        outcome = str(det.get("outcome") or "").lower()
        if r["status"] == "open":
            counts["open"] += 1
            bucket["open"] += 1
            if str(det.get("due") or "9999") <= on:
                counts["overdue"] += 1
        elif outcome in ("confirmed", "refuted", "inconclusive"):
            counts[outcome] += 1
            if outcome in bucket:
                bucket[outcome] += 1
    decided = counts["confirmed"] + counts["refuted"]
    hit_rate = round(counts["confirmed"] / decided * 100, 1) if decided else None
    source_summary = {
        k: v
        | {
            "hit_rate_pct": round(v["confirmed"] / (v["confirmed"] + v["refuted"]) * 100, 1)
            if (v["confirmed"] + v["refuted"])
            else None
        }
        for k, v in sorted(by_source.items())
    }
    return {"counts": counts, "hit_rate_pct": hit_rate, "by_source": source_summary}


def audit(
    store: KernelStore,
    on: str,
    *,
    root: Path | None = None,
    lookback_days: int = 365,
) -> dict[str, Any]:
    """Run the headless ex-post positioning accountability readout (ratios/bps/% only)."""
    snaps = weight_snapshots(store, on)
    return {
        "as_of": on,
        "lookback_days": lookback_days,
        "realized_vs_modeled": _realized_vs_modeled(store, snaps, on, lookback_days, root),
        "sizing_calls": _sizing_calls(store, snaps, on),
        "predictions": _prediction_calibration(store, on),
    }
