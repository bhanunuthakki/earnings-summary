"""``scale.scan``: admitted figures off their own history by a scale step (legacy
``run_validation_engine --gate``, morning stage 3; a daily duty of the loop).

Legacy halted the morning pipeline when a figure sat three orders of magnitude off. The kernel
does not stop: it marks the figure suspect. For each issuer, each series of reported figures
(metric, period type, dimensions and unit) with at least ``MIN_POINTS`` values of one sign is
read; a figure ``RATIO`` times above or below the median of the series' other figures is a unit
or scale error (thousands against units, a per-share value stored as a count). The mark is a
kernel ``reject`` decision (``facts.override``, ``decided_by`` ``kernel.scale``): the fact is
never changed, the resolver leaves it out, so readouts, calculations and thesis guards do not
judge on it, and the decision shows on the company page with its reason. The owner clears a
mark with ``kernel facts override <id> clear``; a fact with any decision on record, live or
retired, is not marked again.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Sequence
from typing import Any

from kernel import facts
from kernel.store import KernelStore

RATIO = 1000.0  # legacy halt multiplier (validation engine) and calc._UNIT_JUMP
MIN_POINTS = 4
KINDS = frozenset({"reported", "management_claim"})
BY = "kernel.scale"


def suspects(store: KernelStore, issuer_id: int) -> list[dict[str, Any]]:
    """The admitted figures of one issuer that sit ``RATIO`` off their series' median."""
    rows = store.admitted_facts(issuer_id, store.issuer_metric_keys(issuer_id))
    series: dict[tuple[Any, ...], list[Any]] = {}
    for row in rows:
        if row["kind"] in KINDS and row["value"] is not None and row["value"] != 0:
            key = (row["metric_key"], row["period_type"], row["dims_json"] or "", row["unit"])
            series.setdefault(key, []).append(row)
    found: list[dict[str, Any]] = []
    for members in series.values():
        values = [float(r["value"]) for r in members]
        if len(values) < MIN_POINTS or (min(values) < 0 < max(values)):
            continue  # too short, or it crosses zero (net income, equity): ratios mean nothing
        for index, row in enumerate(members):
            others = values[:index] + values[index + 1 :]
            median = statistics.median(abs(v) for v in others)
            ratio = abs(values[index]) / median
            if ratio >= RATIO or ratio <= 1 / RATIO:
                found.append(
                    {
                        "fact_id": int(row["id"]),
                        "metric_key": str(row["metric_key"]),
                        "period_end": str(row["period_end"])[:10],
                        "value": values[index],
                        "median": median,
                        "ratio": ratio,
                        "points": len(values),
                    }
                )
    return found


def scan(store: KernelStore, tickers: Sequence[str]) -> dict[str, Any]:
    """Mark each new suspect figure of ``tickers``; return the marks and the ones kept."""
    marked: list[dict[str, Any]] = []
    known = 0
    for ticker in tickers:
        issuer_id = store.issuer_id(ticker)
        if issuer_id is None:
            continue
        decided = {
            given
            for row in store.fact_decisions(issuer_id)
            if isinstance(given := json.loads(row["payload_json"] or "{}").get("fact_id"), int)
        }
        for hit in suspects(store, issuer_id):
            if hit["fact_id"] in decided:
                known += 1
                continue
            reason = (
                f"suspect scale: {hit['value']:.6g} is {hit['ratio']:.3g}x the median "
                f"{hit['median']:.6g} of its {hit['points']} figures (unit or scale error?)"
            )
            facts.override(store, hit["fact_id"], "reject", reason, by=BY)
            marked.append({"ticker": ticker, **hit})
    return {"marked": marked, "already_decided": known}
