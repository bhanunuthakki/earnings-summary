"""``etf.overlap``: what a held ETF owns that the book already owns (look-through).

Holdings snapshots are ``series`` rows (``kind`` ``weight``, key ``holding:<ETF>:<name>``)
copied once from legacy at the K8 cutover; ETF collection is retired
(``directives/etf_data.md``), so no fetcher refreshes them. A snapshot whose weights sum
below 98% is partial: it supports only the matched weight it shows, never a total.
"""

from __future__ import annotations

import json
from typing import Any

from kernel import issuers, portfolio
from kernel.store import KernelStore

COMPLETE = 0.98


def snapshot(store: KernelStore, etf: str) -> tuple[str | None, list[Any]]:
    """The latest holdings date of one ETF and its rows on that date."""
    rows = store.latest_series(etf.upper(), "weight", "holding:")
    day = max((str(r["observed_on"]) for r in rows), default=None)
    return day, [r for r in rows if str(r["observed_on"]) == day]


def overlap(store: KernelStore, etf: str) -> dict[str, Any]:
    """Matched weight in names the book holds, the largest shared names, and the ETF's
    country weights, with whether the snapshot is complete."""
    day, rows = snapshot(store, etf)
    if day is None:
        return {"etf": etf.upper(), "status": "no_holdings"}
    book = {t: float(r["value"]) for t, r in portfolio.book(store)["weights"].items() if r["value"]}
    shared: list[dict[str, Any]] = []
    countries: dict[str, float] = {}
    total = 0.0
    missing_weights = 0
    for row in rows:
        detail = json.loads(row["detail_json"] or "{}")
        raw_value = row["value"]
        if raw_value is None:
            missing_weights += 1
            continue
        weight = float(raw_value)
        total += weight
        country = str(detail.get("country") or "unknown")
        countries[country] = countries.get(country, 0.0) + weight
        raw_ticker = str(detail.get("constituent_ticker") or "").strip().upper()
        held = issuers.kernel_ticker(raw_ticker)
        # M-65: prevent bare foreign tickers (e.g. UK PRU) from colliding with unrelated US holdings.
        is_foreign_country = country.lower() not in {"", "unknown", "united states", "us", "usa"}
        if (
            held in book
            and is_foreign_country
            and "." not in raw_ticker
            and raw_ticker == held
            and issuers.exchange(held) in {"NYSE", "NASDAQ"}
            and issuers.currency(held) == "USD"
            and issuers.adr_ratio(held) is None
        ):
            continue
        if held in book:
            shared.append(
                {
                    "ticker": held,
                    "etf_weight": weight,
                    "book_weight": book[held],
                    "series_id": int(row["id"]),
                }
            )
    return {
        "etf": etf.upper(),
        "as_of": day,
        "status": "complete" if total >= COMPLETE and missing_weights == 0 else "partial",
        "observed_weight": total,
        "missing_weights": missing_weights,
        "matched_weight": sum(s["etf_weight"] for s in shared),
        "shared": sorted(shared, key=lambda s: -s["etf_weight"])[:8],
        "countries": dict(sorted(countries.items(), key=lambda item: -item[1])[:8]),
    }
