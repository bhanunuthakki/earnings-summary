"""``style.*``: the book's value, size and momentum loadings, and the style-drift eval.

Ported from legacy ``portfolio_style_factors`` (the function, not the structure). Each factor
is a long-minus-short daily log-return spread of two ETFs (VTV - VUG value, IWM - SPY size,
MTUM - SPY momentum). A name's loading is the univariate OLS beta (with intercept) of its
daily log returns on the spread over the latest 252 common days, none below 120 or when a
value is not finite. The book's beta on each leg is the weight-renormalized mean over the
names that have one; the three largest |weight x beta| names are its top contributors. Both
the names and the ETFs use dividend-adjusted closes (``market.adjusted``), as legacy did.

``book`` stores each book beta as a ``book:style_<factor>`` series row, so the book red team
cites it (``[s:id]``) when it judges drift from the stated strategy. The fixed eval cases
(``src/kernel/evals/golden/style_drift.json``) and the rubric (``src/kernel/evals/rubrics/
red_team_cross_book.md``) are data files beside the code; ``kernel eval style`` runs the cases
through this module and grades the latest style-drift attack against the rubric.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from kernel import market, portfolio
from kernel.store import KernelStore

FACTORS = (  # key, label, long, short
    ("value", "Value", "VTV", "VUG"),
    ("size", "Size (small)", "IWM", "SPY"),
    ("momentum", "Momentum", "MTUM", "SPY"),
)
PROXIES = frozenset(etf for _, _, long, short in FACTORS for etf in (long, short))
LOOKBACK, MIN_OBS, TOP_N = 252, 120, 3
MIN_WEIGHT = 0.005  # legacy red team: names above 0.5% of the book
INDEX_ETFS = frozenset({"VTI", "SPY", "VOO"})  # legacy: the passive sleeve is not a style bet
PUBLISHER = "kernel.style@1"
EVALS = Path(__file__).resolve().parent / "evals"
CASES = EVALS / "golden" / "style_drift.json"
RUBRIC = EVALS / "rubrics" / "red_team_cross_book.md"
Returns = Mapping[str, float]


def loading(asset: Returns, factor: Returns) -> tuple[float, float, int] | None:
    """(beta, r squared, observations) of ``asset`` on ``factor``, or ``None``."""
    common = sorted(asset.keys() & factor.keys())[-LOOKBACK:]
    if len(common) < MIN_OBS:
        return None
    xs, ys = [factor[d] for d in common], [asset[d] for d in common]
    if not all(math.isfinite(v) for v in (*xs, *ys)):
        return None
    n = len(common)
    mx, my = math.fsum(xs) / n, math.fsum(ys) / n
    sxx = math.fsum((x - mx) ** 2 for x in xs)
    syy = math.fsum((y - my) ** 2 for y in ys)
    sxy = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    if sxx <= 0 or not math.isfinite(sxx):
        return None
    return sxy / sxx, (sxy * sxy) / (sxx * syy) if syy > 0 else 0.0, n


def rollup(
    holdings: Mapping[str, Returns],
    proxies: Mapping[str, Returns],
    weights: Mapping[str, float] | None = None,
) -> dict[str, Any] | None:
    """The book's leg per factor. Names without a weight fall back to equal weight (legacy).
    ``None`` with no holdings or no spread at all."""
    held = {t.upper(): r for t, r in holdings.items() if r}
    if not held:
        return None
    positive = {t: w for t, w in (weights or {}).items() if w > 0}
    legs: list[dict[str, Any]] = []
    used: set[str] = set()
    for key, label, long, short in FACTORS:
        if not proxies.get(long) or not proxies.get(short):
            continue
        spread = {
            d: proxies[long][d] - proxies[short][d]
            for d in proxies[long].keys() & proxies[short].keys()
        }
        used |= {long, short}
        pairs: list[tuple[str, float, float]] = []
        for t in sorted(held):
            got = loading(held[t], spread)
            if got is not None:
                pairs.append((t, positive.get(t, 0.0) if positive else 1 / len(held), got[0]))
        total = sum(w for _, w, _ in pairs if w > 0)
        top = sorted((p for p in pairs if p[1] > 0), key=lambda p: -abs(p[1] * p[2]))[:TOP_N]
        legs.append(
            {
                "key": key,
                "label": label,
                "spread": f"{long} - {short}",
                "book_beta": sum(w * b for _, w, b in pairs if w > 0) / total if total else None,
                "names_priced": len(pairs),
                "top": [{"ticker": t, "weight_pct": w * 100, "beta": b} for t, w, b in top],
            }
        )
    if not legs:
        return None
    return {
        "legs": legs,
        "names_total": len(held),
        "lookback": LOOKBACK,
        "proxies_through": min(max(proxies[p]) for p in used),
        "missing_proxies": sorted(p for p in PROXIES if not proxies.get(p)),
    }


def _returns(store: KernelStore, ticker: str, on: str) -> dict[str, float]:
    closes = market.adjusted(store, ticker, on)
    return {d: math.log(c / p) for (_, p), (d, c) in itertools.pairwise(closes)}


def book(store: KernelStore, on: str) -> dict[str, Any]:
    """The book's style legs from stored adjusted closes, each book beta stored and cited."""
    weights = {
        t: float(r["value"])
        for t, r in portfolio.book(store, on)["weights"].items()
        if r["value"]
        and float(r["value"]) > MIN_WEIGHT
        and t not in portfolio.CASH_LIKE | INDEX_ETFS
    }
    got = rollup(
        {t: _returns(store, t, on) for t in weights},
        {p: _returns(store, p, on) for p in sorted(PROXIES)},
        weights,
    )
    if got is None:
        return {"available": False, "reason": "no held name or factor ETF has adjusted closes"}
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")
    rows: list[dict[str, Any]] = []
    for leg in got["legs"]:
        detail = {k: leg[k] for k in ("spread", "names_priced", "top")}
        detail |= {"names_total": got["names_total"], "lookback": LOOKBACK}
        detail |= {"proxies_through": got["proxies_through"], "prices": "dividend-adjusted"}
        rows.append(
            {
                "series_key": f"book:style_{leg['key']}",
                "ticker": portfolio.BOOK,
                "kind": "weight",
                "observed_on": on,
                "period_end": None,
                "value": leg["book_beta"],
                "unit": "coefficient",
                "currency": None,
                "publisher": PUBLISHER,
                "detail_json": json.dumps(detail, sort_keys=True),
                "captured_at": stamp,
                "supersedes_id": None,
            }
        )
    fresh: list[dict[str, Any]] = []
    ids: list[int] = []
    for row in rows:  # an unchanged reading on the same day keeps its row (and its cite)
        same = store.series(row["series_key"], start=on, end=on, latest_only=True)
        if same and (same[0]["value"], same[0]["detail_json"]) == (
            row["value"],
            row["detail_json"],
        ):
            ids.append(int(same[0]["id"]))
        else:
            fresh.append(row)
            ids.append(-1)
    made = iter(store.add_series(fresh))
    ids = [i if i >= 0 else next(made) for i in ids]
    for leg, sid in zip(got["legs"], ids, strict=True):
        leg["cite"] = f"[s:{sid}]"
    return {"available": True} | got


# --- the eval: fixed cases and the rubric ------------------------------------------------------


def _days(n: int) -> list[str]:
    out: list[str] = []
    day = dt.date(2025, 1, 6)
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


def _series(
    spec: Mapping[str, Any], base: Mapping[str, float], days: list[str]
) -> dict[str, float]:
    """``beta`` x base + ``alpha`` (or a constant ``flat``) over the first ``days`` days, with
    ``nan_at`` set to NaN."""
    kept = days[: int(spec.get("days", len(days)))]
    out = {
        d: float(spec["flat"])
        if "flat" in spec
        else float(spec.get("alpha", 0)) + float(spec["beta"]) * base[d]
        for d in kept
    }
    if "nan_at" in spec:
        out[kept[int(spec["nan_at"])]] = math.nan
    return out


def run_cases(path: Path = CASES) -> dict[str, Any]:
    """Every fixed case through ``loading`` and ``rollup``; a case passes when every expected
    value matches within its tolerance."""
    loaded = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    results: list[dict[str, Any]] = []
    for case in cast(list[dict[str, Any]], loaded["cases"]):
        days = _days(int(case["days"]))
        base = {d: 0.01 * math.sin(i * 0.7) + 0.002 * math.cos(i * 1.3) for i, d in enumerate(days)}
        proxies = {t: _series(s, base, days) for t, s in loaded["proxies"].items()}
        proxies = {t: s for t, s in proxies.items() if t not in case.get("drop_proxies", [])}
        for t, s in case.get("proxies", {}).items():
            proxies[t] = _series(s, base, days)
        holdings = {t: _series(s, base, days) for t, s in case.get("holdings", {}).items()}
        tol = float(case.get("tolerance", 1e-9))
        got = rollup(holdings, proxies, case.get("weights"))
        actual: dict[str, Any] = {"none": got is None}
        if got is not None:
            legs = {leg["key"]: leg for leg in got["legs"]}
            actual |= {"legs": sorted(legs), "missing": got["missing_proxies"]}
            actual |= {f"{k}.beta": legs[k]["book_beta"] for k in legs}
            actual |= {f"{k}.names_priced": legs[k]["names_priced"] for k in legs}
            actual |= {f"{k}.top": [x["ticker"] for x in legs[k]["top"]] for k in legs}
        if "loading" in case:
            spec = case["loading"]
            spread = {d: proxies["VTV"][d] - proxies["VUG"][d] for d in proxies["VTV"]}
            one = loading(_series(spec, base, days), spread)
            actual["loading"] = None if one is None else {"beta": one[0], "r2": one[1], "n": one[2]}
        misses = [k for k, want in case["expect"].items() if not _close(actual.get(k), want, tol)]
        results.append({"id": case["id"], "passed": not misses, "misses": misses})
    return {
        "set": str(path.name),
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "results": results,
    }


def _close(got: Any, want: Any, tol: float) -> bool:
    if isinstance(want, dict):
        table = cast(dict[str, Any], want)
        return isinstance(got, dict) and all(
            _close(cast(dict[str, Any], got).get(k), v, tol) for k, v in table.items()
        )
    if isinstance(want, str) and want.startswith(">"):
        return isinstance(got, (int, float)) and got > float(want[1:])
    if isinstance(want, float):
        return isinstance(got, (int, float)) and abs(got - want) <= tol
    return bool(got == want)


def grade(
    store: KernelStore, judge: Callable[[str], str], *, meta: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Grade the newest book ``style_drift`` attack against the legacy cross-book rubric
    (one judge call). The result is a ``runs`` row (job ``style_drift_grade``). It keeps ``meta``
    (who judged: the marks of two model families are not one series), read after the call so
    ``judge`` may fill it in; ``meta`` never replaces a key of the grade."""
    attacks = [
        r
        for r in store.journal()
        if r["kind"] == "question"
        and r["ticker"] is None
        and json.loads(r["detail_json"] or "{}").get("lens") == "style_drift"
    ]
    if not attacks:
        return {"status": "no_attack", "reason": "no book style_drift attack is on file"}
    row = max(attacks, key=lambda r: int(r["id"]))
    detail = json.loads(row["detail_json"] or "{}")
    rubric = RUBRIC.read_text(encoding="utf-8")
    shown = {k: detail.get(k) for k in ("title", "attack", "question", "proposed_change")}
    found = re.search(r"Pass threshold: ([0-9.]+)", rubric)
    threshold = float(found.group(1)) if found else 1.0
    facets = re.findall(r"^## Facet: (\w+)", rubric, re.MULTILINE)
    reply = judge(
        f"{rubric}\n\nPROMPT (the evidence the attack was written from):\n"
        f"{json.dumps(detail.get('style') or {}, indent=1, default=str)}\n\n"
        f"RESPONSE (the attack):\n{json.dumps(shown, indent=1)}\n\n"
        'Return only JSON: {"scores": {"<facet>": 0.0 | 0.5 | 1.0, ...}, "rationale": "<one sentence>"}'
    )
    start, end = reply.find("{"), reply.rfind("}")
    parsed: object = json.loads(reply[start : end + 1]) if 0 <= start < end else {}
    raw = cast(dict[str, object], parsed).get("scores") if isinstance(parsed, dict) else None
    scores = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    marks = [float(v) for f in facets if isinstance(v := scores.get(f), (int, float))]
    status = "graded" if len(marks) == len(facets) else "judge_degraded"
    score = sum(marks) / len(facets) if status == "graded" else None
    result: dict[str, Any] = dict(meta or {}) | {
        "status": status,
        "journal_id": int(row["id"]),
        "rubric": RUBRIC.name,
        "scores": scores,
        "score": score,
        "threshold": threshold,
        "passed": score is not None and score >= threshold,
    }
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    store.insert_one(
        "runs",
        {
            "job": "style_drift_grade",
            "started_at": stamp,
            "ended_at": stamp,
            "status": status,
            "detail_json": json.dumps(result, sort_keys=True),
        },
    )
    store.commit()
    return result
