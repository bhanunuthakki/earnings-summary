"""``dcf_history``: unified run-native historical model builder (5 FYs + LTM + implied Q4).

Reads admitted facts through ``KernelStore`` only, preserves non-USD reporting currency,
attaches epistemic tiers (reported / derived / indicative / inferred / missing), and
propagates accounting breaks so YoY growth never spans a basis break.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import combinations, pairwise
from typing import Any, Literal, NotRequired, TypedDict, cast

from kernel import dcf_drivers, dcf_readiness
from kernel.facts import ResolvedFact
from kernel.facts import get as resolved_facts
from kernel.issuers import currency as issuer_currency
from kernel.issuers import kernel_ticker
from kernel.store import KernelStore

YEARS, LAST_YEAR = 5, 6
QUARTERS, THIS_YEAR = 7, 11


@dataclass(frozen=True)
class Span:
    """The period of a column: its end and the types a stored fact may give it."""

    end: dt.date
    types: tuple[str, ...]


def months_later(day: dt.date, months: int) -> dt.date:
    """The same day of another month; the end of a month stays the end of a month."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    last = calendar.monthrange(year, month + 1)[1]
    whole = day.day == calendar.monthrange(day.year, day.month)[1]
    return dt.date(year, month + 1, last if whole else min(day.day, last))


def spans(first: dt.date) -> dict[int, Span]:
    """The period of each historical column for a first forecast year ending ``first``."""
    ended = months_later(first, -12)
    years = {2 + n: Span(months_later(ended, 12 * (n - YEARS + 1)), ("FY",)) for n in range(YEARS)}
    held = {QUARTERS + q: Span(months_later(ended, 3 * q - 9), (f"Q{q + 1}",)) for q in range(4)}
    now = {THIS_YEAR + q: Span(months_later(ended, 3 * q + 3), (f"Q{q + 1}",)) for q in range(3)}
    return years | held | now


def facts_by_column(
    facts: Sequence[Any], periods: Mapping[int, Span], *, balance: bool
) -> dict[int, Any]:
    """The fact of each column. A balance counts by its date alone."""
    out: dict[int, Any] = {}
    for col, span in periods.items():
        near = [
            f
            for f in facts
            if (balance or f.period_type in span.types)
            and abs((dt.date.fromisoformat(f.period_end) - span.end).days)
            <= dcf_readiness.SAME_END_DAYS
        ]
        if near:
            out[col] = max(near, key=lambda f: (f.period_type in span.types, f.period_end))
    return out


# --- run-native model history (single builder for browser workspace & checks) ----------------

SCHEMA = 1
Tier = Literal["reported", "derived", "indicative", "inferred", "missing"]
Basis = Literal["FY", "LTM", "YTD", "Q", "period_end"]
TIERS: frozenset[str] = frozenset({"reported", "derived", "indicative", "inferred", "missing"})
BASES: frozenset[str] = frozenset({"FY", "LTM", "YTD", "Q", "period_end"})
TIER_RANK: Mapping[str, int] = {
    "missing": 0,
    "inferred": 1,
    "indicative": 2,
    "derived": 3,
    "reported": 4,
}
_RANK_TO_TIER: Mapping[int, Tier] = {
    0: "missing",
    1: "inferred",
    2: "indicative",
    3: "derived",
    4: "reported",
}
FY_COLS: tuple[str, ...] = ("fy_4", "fy_3", "fy_2", "fy_1", "fy_0")
ADMITTED_BREAK_KINDS = ("basis:break", "segment:break")
_XBRL_CONCEPT = re.compile(r"(us-gaap|ifrs-full):[A-Za-z_][\w.-]*")
_NET_REVENUE_TAGS = frozenset(
    f"us-gaap:{tag}"
    for tag in (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    )
)


class BreakRecord(TypedDict):
    id: str
    kind: str
    metric: str
    date: str
    cite: str
    summary: str
    target: NotRequired[str]  # the metric an admitted break in force names, e.g. ``fin:revenue``
    axis: NotRequired[str]  # the axis of a segment break: segment, product or geography


class HistoryCell(TypedDict):
    value: float | None
    tier: Tier
    basis: Basis
    start: str | None
    end: str
    cites: list[str]
    reason: str | None
    break_id: str | None
    basis_verified: NotRequired[bool]


class HistoryRow(TypedDict):
    key: str
    label: str
    definition_id: str
    unit: str
    metric: str | None
    inputs: list[str]
    cells: dict[str, HistoryCell]


class ModelHistory(TypedDict):
    schema: int
    as_of: str
    case: str
    currency: str
    columns: list[str]
    rows: list[HistoryRow]
    breaks: list[BreakRecord]
    warnings: list[BreakRecord]


def computed_tier(*tiers: str) -> Tier:
    """Weakest input tier, capped at ``derived`` (arithmetic never upgrades to ``reported``)."""
    if not tiers:
        return "missing"
    lowest = min(TIER_RANK.get(t, 0) for t in tiers)
    if lowest == 0:
        return "missing"
    return _RANK_TO_TIER[min(lowest, TIER_RANK["derived"])]


def _missing(
    basis: Basis, start: str | None, end: str, reason: str, break_id: str | None = None
) -> HistoryCell:
    return {
        "value": None,
        "tier": "missing",
        "basis": basis,
        "start": start,
        "end": end,
        "cites": [],
        "reason": reason,
        "break_id": break_id,
    }


def _fy_start(end: dt.date) -> str:
    return (months_later(end, -12) + dt.timedelta(days=1)).isoformat()


def _q_start(end: dt.date) -> str:
    return (months_later(end, -3) + dt.timedelta(days=1)).isoformat()


def _load_breaks(store: KernelStore, ticker: str, on: str) -> list[BreakRecord]:
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    rows = store.admitted_facts(issuer_id, ADMITTED_BREAK_KINDS)
    kept = [r for r in rows if r["period_end"] and str(r["period_end"])[:10] <= on]
    kept.sort(key=lambda r: (str(r["period_end"])[:10], int(r["id"])))
    # A break the owner rejected or a later record replaced names no target, so it excuses nothing.
    in_force = (
        {f.fact_id for f in resolved_facts(store, ticker, ADMITTED_BREAK_KINDS).facts}
        if kept
        else set[int]()
    )
    out: list[BreakRecord] = []
    for r in kept:
        summary = str(r["text_value"] or r["excerpt"] or r["metric_key"]).strip()
        record: BreakRecord = {
            "id": f"break:{r['id']}",
            "kind": str(r["metric_key"]),
            "metric": str(r["metric_key"]),
            "date": str(r["period_end"])[:10],
            "cite": f"[f:{r['id']}]",
            "summary": summary[:200],
        }
        if int(r["id"]) in in_force and '"kind": "withdrawn"' not in summary:
            dims = cast(dict[str, Any], json.loads(r["dims_json"] or "{}"))
            if dims.get("metric"):
                record["target"] = str(dims["metric"])
            if dims.get("axis"):
                record["axis"] = str(dims["axis"])
        out.append(record)
    return out


def is_segment_row(row_key: str) -> bool:
    return row_key.startswith("seg_") or row_key in (
        "overlay_revenue",
        "payment_volume",
        "credit_book",
    )


def _crossing_break(
    breaks: Sequence[BreakRecord], start: str | None, end: str, *, row_key: str = ""
) -> BreakRecord | None:
    if not start:
        return None
    for b in breaks:
        if start < b["date"] <= end and _applies(b, row_key):
            return b
    return None


def _applies(brk: BreakRecord, key: str) -> bool:
    return brk["kind"] == "basis:break" or (brk["kind"] == "segment:break" and is_segment_row(key))


def break_names_row(brk: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """Whether an admitted break names this very row as its target. Narrower than ``_applies``:
    a break with no target, or a detected warning, names no row."""
    target, key = brk.get("target"), str(row.get("key") or "")
    if not target or brk.get("kind") not in ADMITTED_BREAK_KINDS:
        return False
    if target == "segment:revenue":  # segment rows hold the issuer's own KPI metric
        return is_segment_row(key) and key.endswith("_revenue") and brk.get("axis") != "geography"
    return target in (key, row.get("metric"))


def _warning(key: str, kind: str, end: str, cite: str, summary: str) -> BreakRecord:
    return {
        "id": f"warning:{kind}:{key}:{end}",
        "kind": kind,
        "metric": key,
        "date": end,
        "cite": cite,
        "summary": summary,
    }


def _definition_mismatch(
    pairs: Iterable[tuple[str, str]], labels: Mapping[str, str]
) -> tuple[str, str] | None:
    for prior, current in pairs:
        before, after = labels.get(prior), labels.get(current)
        if (
            before is not None
            and after is not None
            and before != after
            and before.partition(":")[0] == after.partition(":")[0]
            and not (before in _NET_REVENUE_TAGS and after in _NET_REVENUE_TAGS)
        ):
            return f"Definitions differ: {before} vs {after}", current
    return None


def _ratio_warnings(
    key: str,
    quarters: Mapping[int, Span],
    numerator: Mapping[int, ResolvedFact],
    denominator: Mapping[int, ResolvedFact],
    breaks: Sequence[BreakRecord],
    warnings: list[BreakRecord],
    cost: Mapping[int, ResolvedFact],
) -> None:
    def rate(q: int) -> tuple[float, str] | None:
        if q not in denominator:
            return None
        bottom = scale_millions(denominator[q])
        if bottom <= 0:
            return None
        if q in numerator:
            return scale_millions(numerator[q]) / bottom, numerator[q].cite
        if q in cost:
            return (bottom - scale_millions(cost[q])) / bottom, cost[q].cite
        return None

    for current in quarters:
        prior = current - 4
        if prior not in quarters:
            continue
        prev, cur = rate(prior), rate(current)
        if prev is None or cur is None:
            continue
        before, _ = prev
        after, cite = cur
        start, end = quarters[prior].end.isoformat(), quarters[current].end.isoformat()
        if abs(after - before) >= 0.03 - 1e-12 and not _crossing_break(
            breaks, start, end, row_key=key
        ):
            warnings.append(
                _warning(
                    key,
                    "quarterly_step",
                    end,
                    cite,
                    f"Same-quarter ratio moved from {before:.1%} to {after:.1%} YoY",
                )
            )


def _reporting_currency(found: Mapping[str, Sequence[Any]], ticker: str) -> str:
    """Infer reporting currency from admitted financial facts (avoids mislabeling TWD/CHF as USD)."""
    ordered = [found.get("fin:revenue", ()), *(v for k, v in found.items() if k != "fin:revenue")]
    for group in ordered:
        for f in group:
            ccy = str(getattr(f, "currency", "") or "").strip().upper()
            if re.fullmatch(r"[A-Z]{3}", ccy):
                return ccy
            unit = str(getattr(f, "unit", "") or "").strip().upper()
            if re.fullmatch(r"[A-Z]{3}", unit):
                return unit
            if m := re.fullmatch(r"([A-Z]{3})_[MB]", unit):
                return m[1]
    return issuer_currency(ticker)


_UNSCALED_UNITS = frozenset(
    {
        "pct",
        "percent",
        "%",
        "ratio",
        "bps",
        "pp",
        "percentage_points",
        "x",
        "multiple",
        "days",
        "count",
        "shares",
        "per_share",
    }
)


def scale_millions(fact: Any, sign: int = 1) -> float:
    """Scale a currency-denominated fact into millions without altering ratios or counts."""
    val = float(fact.value) * sign
    unit = str(getattr(fact, "unit", "") or "").strip().lower()
    if unit in _UNSCALED_UNITS or unit.endswith("_per_share"):
        return val
    if unit in ("millions",) or unit.endswith("_m"):
        return val
    if unit in ("billions",) or unit.endswith("_b"):
        return val * 1e3
    if unit in ("thousands",) or unit.endswith("_k"):
        return val * 1e-3
    if (
        not unit
        or re.fullmatch(r"[a-z]{3}", unit)
        or (unit == "actual" and bool(getattr(fact, "currency", None)))
    ):
        return val / 1e6
    return val


_scale_millions = scale_millions


def _reported_row(
    key: str,
    label: str,
    definition_id: str,
    metric: str,
    facts: Sequence[ResolvedFact],
    *,
    periods: Mapping[int, Span],
    breaks: Sequence[BreakRecord],
    warnings: list[BreakRecord],
    labels: Mapping[str, str],
    kind: Literal["flow", "balance"] = "flow",
    sign: int = 1,
    unit: str = "usd_m",
    expected_ytd: int | None = None,
    base_fy1: float | None = None,
    has_implied_q4: bool = False,
) -> HistoryRow:
    held = cast(dict[int, ResolvedFact], facts_by_column(facts, periods, balance=kind == "balance"))
    cells: dict[str, HistoryCell] = {}

    for idx, col_key in enumerate(FY_COLS):
        col_num = 2 + idx
        span_end = periods[col_num].end
        start = None if kind == "balance" else _fy_start(span_end)
        end = span_end.isoformat()
        basis: Basis = "period_end" if kind == "balance" else "FY"
        if col_num in held:
            f = held[col_num]
            cells[col_key] = {
                "value": _scale_millions(f, sign),
                "tier": "reported",
                "basis": basis,
                "start": start,
                "end": end,
                "cites": [f.cite],
                "reason": None,
                "break_id": None,
            }
        elif (
            kind == "flow" and col_num == LAST_YEAR and all(QUARTERS + q in held for q in range(4))
        ):
            if brk := _crossing_break(breaks, start, end, row_key=key):
                cells[col_key] = _missing(
                    basis, start, end, f"FY crosses accounting break: {brk['summary']}", brk["id"]
                )
                continue
            qs = [held[QUARTERS + q] for q in range(4)]
            if mismatch := _definition_mismatch(combinations([f.cite for f in qs], 2), labels):
                summary, cite = mismatch
                warning = _warning(key, "quarter_sum_definition_mismatch", end, cite, summary)
                warnings.append(warning)
                cells[col_key] = _missing(
                    basis, start, end, f"Four-quarter sum: {summary}", warning["id"]
                )
                continue
            cells[col_key] = {
                "value": sum(_scale_millions(f, sign) for f in qs),
                "tier": "derived",
                "basis": "FY",
                "start": start,
                "end": end,
                "cites": list(dict.fromkeys(f.cite for f in qs)),
                "reason": None,
                "break_id": None,
            }
        else:
            cells[col_key] = _missing(basis, start, end, f"No admitted {metric} fact for {col_key}")

    for prior, current in pairwise(cells.values()):
        pairs = ((a, b) for a in prior["cites"] for b in current["cites"])
        if mismatch := _definition_mismatch(pairs, labels):
            summary, cite = mismatch
            warnings.append(_warning(key, "definition_shift", current["end"], cite, summary))

    done = 0
    while THIS_YEAR + done in held and done < 3:
        done += 1
    if expected_ytd is not None and done != expected_ytd:
        done = 0

    fy0 = cells["fy_0"]
    if kind == "flow":
        if done:
            cur_qs = [held[THIS_YEAR + q] for q in range(done)]
            ytd_start = _q_start(periods[THIS_YEAR].end)
            ytd_end = periods[THIS_YEAR + done - 1].end.isoformat()
            ytd_val = sum(_scale_millions(f, sign) for f in cur_qs)
            cells["ytd"] = {
                "value": ytd_val,
                "tier": "derived" if done > 1 else "reported",
                "basis": "YTD" if done > 1 else "Q",
                "start": ytd_start,
                "end": ytd_end,
                "cites": list(dict.fromkeys(f.cite for f in cur_qs)),
                "reason": None,
                "break_id": None,
            }
            if all(QUARTERS + q in held for q in range(done)):
                prior_qs = [held[QUARTERS + q] for q in range(done)]
                py_start = _q_start(periods[QUARTERS].end)
                py_end = periods[QUARTERS + done - 1].end.isoformat()
                py_val = sum(_scale_millions(f, sign) for f in prior_qs)
                cells["prior_ytd"] = {
                    "value": py_val,
                    "tier": "derived" if done > 1 else "reported",
                    "basis": "YTD" if done > 1 else "Q",
                    "start": py_start,
                    "end": py_end,
                    "cites": list(dict.fromkeys(f.cite for f in prior_qs)),
                    "reason": None,
                    "break_id": None,
                }
                ltm_start = _fy_start(dt.date.fromisoformat(ytd_end))
                ltm_cites = list(
                    dict.fromkeys(
                        [*fy0["cites"], *cells["ytd"]["cites"], *cells["prior_ytd"]["cites"]]
                    )
                )
                brk = _crossing_break(breaks, fy0["start"], ytd_end, row_key=key)
                if brk is not None:
                    cells["ltm"] = _missing(
                        "LTM",
                        ltm_start,
                        ytd_end,
                        f"LTM crosses accounting break {brk['cite']}: {brk['summary']}",
                        break_id=brk["id"],
                    )
                elif fy0["value"] is None:
                    cells["ltm"] = _missing(
                        "LTM",
                        ltm_start,
                        ytd_end,
                        (fy0["break_id"] and fy0["reason"]) or "Missing prior fiscal year for LTM",
                        fy0["break_id"],
                    )
                elif mismatch := _definition_mismatch(combinations(ltm_cites, 2), labels):
                    summary, cite = mismatch
                    warning = _warning(key, "ltm_definition_mismatch", ytd_end, cite, summary)
                    warnings.append(warning)
                    cells["ltm"] = _missing(
                        "LTM", ltm_start, ytd_end, f"LTM: {summary}", warning["id"]
                    )
                else:
                    cells["ltm"] = {
                        "value": float(fy0["value"]) + ytd_val - py_val,
                        "tier": computed_tier(
                            fy0["tier"], cells["ytd"]["tier"], cells["prior_ytd"]["tier"]
                        ),
                        "basis": "LTM",
                        "start": ltm_start,
                        "end": ytd_end,
                        "cites": ltm_cites,
                        "reason": None,
                        "break_id": None,
                    }
            else:
                cells["ltm"] = _missing(
                    "LTM", None, ytd_end, "Missing prior-year YTD quarters for LTM"
                )
        elif not expected_ytd and fy0["value"] is not None:
            cells["ltm"] = {
                "value": fy0["value"],
                "tier": fy0["tier"],
                "basis": "LTM",
                "start": fy0["start"],
                "end": fy0["end"],
                "cites": list(fy0["cites"]),
                "reason": None,
                "break_id": None,
            }
        else:
            miss_end = (
                periods[THIS_YEAR + expected_ytd - 1].end.isoformat()
                if expected_ytd
                else fy0["end"]
            )
            miss_start = (
                _fy_start(dt.date.fromisoformat(miss_end)) if expected_ytd else fy0["start"]
            )
            cells["ltm"] = _missing(
                "LTM",
                miss_start,
                miss_end,
                fy0["reason"] or f"No LTM available for {metric}",
                fy0["break_id"],
            )

        if has_implied_q4:
            q4_end = months_later(periods[LAST_YEAR].end, 12).isoformat()
            q4_start = _q_start(dt.date.fromisoformat(q4_end))
            ytd_cell = cells.get("ytd")
            if (
                base_fy1 is not None
                and ytd_cell is not None
                and ytd_cell["value"] is not None
                and done == 3
            ):
                cells["implied_q4"] = {
                    "value": float(base_fy1) - float(ytd_cell["value"]),
                    "tier": "inferred",
                    "basis": "Q",
                    "start": q4_start,
                    "end": q4_end,
                    "cites": list(ytd_cell["cites"]),
                    "reason": "Implied Q4 equals base FY1E minus reported 9M YTD",
                    "break_id": None,
                }
            else:
                cells["implied_q4"] = _missing(
                    "Q", q4_start, q4_end, "Implied Q4 requires matching FY1E definition and 9M YTD"
                )
    else:
        if held:
            newest_col = max((c for c in held if c >= QUARTERS), default=LAST_YEAR)
            if newest_col in held:
                f = held[newest_col]
                end = periods[newest_col].end.isoformat()
                cells["ltm"] = {
                    "value": _scale_millions(f, sign),
                    "tier": "reported",
                    "basis": "period_end",
                    "start": None,
                    "end": end,
                    "cites": [f.cite],
                    "reason": None,
                    "break_id": None,
                }
            else:
                cells["ltm"] = _missing(
                    "period_end", None, fy0["end"], f"No latest balance for {metric}"
                )
        else:
            cells["ltm"] = _missing(
                "period_end", None, fy0["end"], f"No balance facts for {metric}"
            )
        if has_implied_q4:
            q4_end = months_later(periods[LAST_YEAR].end, 12).isoformat()
            cells["implied_q4"] = _missing(
                "period_end", None, q4_end, "Implied Q4 applies to flows only"
            )

    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": unit,
        "metric": metric,
        "inputs": [],
        "cells": cells,
    }


def _derived_sum(
    key: str,
    label: str,
    definition_id: str,
    parts: Sequence[tuple[HistoryRow, int]],
    columns: Sequence[str],
    *,
    unit: str = "usd_m",
) -> HistoryRow:
    cells: dict[str, HistoryCell] = {}
    all_keys = [*columns]
    for extra in ("ytd", "prior_ytd"):
        if all(extra in r["cells"] for r, _ in parts):
            all_keys.append(extra)
    for col in all_keys:
        src = [r["cells"][col] for r, _ in parts]
        basis, start, end = src[0]["basis"], src[0]["start"], src[0]["end"]
        brk = next((c["break_id"] for c in src if c["break_id"]), None)
        if brk is not None:
            cells[col] = _missing(basis, start, end, "Input crosses accounting break", break_id=brk)
        elif any(c["value"] is None for c in src):
            cells[col] = _missing(basis, start, end, "Missing component for derived sum")
        elif len({(c["basis"], c["start"], c["end"]) for c in src}) > 1:
            cells[col] = _missing(basis, start, end, "Input periods do not match for derived sum")
        else:
            val = sum(
                float(c["value"] or 0.0) * sign for (c, (_, sign)) in zip(src, parts, strict=True)
            )
            tier = "inferred" if col == "implied_q4" else computed_tier(*(c["tier"] for c in src))
            cites = list(dict.fromkeys(ci for c in src for ci in c["cites"]))
            cells[col] = {
                "value": val,
                "tier": tier,
                "basis": basis,
                "start": start,
                "end": end,
                "cites": cites,
                "reason": "Implied Q4 derived from base FY1E minus 9M YTD"
                if col == "implied_q4"
                else None,
                "break_id": None,
            }
    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": unit,
        "metric": None,
        "inputs": [r["key"] for r, _ in parts],
        "cells": cells,
    }


def _derived_ratio(
    key: str,
    label: str,
    definition_id: str,
    num_row: HistoryRow,
    den_row: HistoryRow,
    columns: Sequence[str],
) -> HistoryRow:
    cells: dict[str, HistoryCell] = {}
    all_keys = [*columns]
    for extra in ("ytd", "prior_ytd"):
        if extra in num_row["cells"] and extra in den_row["cells"]:
            all_keys.append(extra)
    for col in all_keys:
        top, bot = num_row["cells"][col], den_row["cells"][col]
        basis, start, end = top["basis"], top["start"], top["end"]
        brk = top["break_id"] or bot["break_id"]
        if brk is not None:
            cells[col] = _missing(basis, start, end, "Ratio crosses accounting break", break_id=brk)
        elif top["value"] is None or bot["value"] is None or float(bot["value"]) == 0.0:
            cells[col] = _missing(basis, start, end, "Missing numerator or zero denominator")
        elif (basis, start, end) != (bot["basis"], bot["start"], bot["end"]):
            cells[col] = _missing(
                basis, start, end, "Numerator and denominator periods do not match"
            )
        else:
            tier = "inferred" if col == "implied_q4" else computed_tier(top["tier"], bot["tier"])
            cells[col] = {
                "value": float(top["value"]) / float(bot["value"]),
                "tier": tier,
                "basis": basis,
                "start": start,
                "end": end,
                "cites": list(dict.fromkeys([*top["cites"], *bot["cites"]])),
                "reason": "Implied Q4 ratio" if col == "implied_q4" else None,
                "break_id": None,
            }
            if top.get("basis_verified") is False:
                cells[col]["basis_verified"] = False
                cells[col]["reason"] = top["reason"]
    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": "pct",
        "metric": None,
        "inputs": [num_row["key"], den_row["key"]],
        "cells": cells,
    }


def _growth_row(
    key: str,
    label: str,
    definition_id: str,
    src: HistoryRow,
    columns: Sequence[str],
    breaks: Sequence[BreakRecord],
    warnings: Sequence[BreakRecord],
) -> HistoryRow:
    cells: dict[str, HistoryCell] = {}
    for idx, col in enumerate(FY_COLS):
        cur = src["cells"][col]
        if idx == 0:
            cells[col] = _missing("FY", cur["start"], cur["end"], "No prior fiscal year in window")
            continue
        prev = src["cells"][FY_COLS[idx - 1]]
        brk = _crossing_break(breaks, prev["start"], cur["end"], row_key=src["key"])
        if brk is not None:
            cells[col] = _missing(
                "FY",
                cur["start"],
                cur["end"],
                f"Growth crosses accounting break {brk['cite']}: {brk['summary']}",
                break_id=brk["id"],
            )
        elif shift := next(
            (
                w
                for w in warnings
                if w["kind"] == "definition_shift"
                and w["metric"] == src["key"]
                and w["date"] == cur["end"]
            ),
            None,
        ):
            cells[col] = _missing(
                "FY", cur["start"], cur["end"], f"Growth: {shift['summary']}", shift["id"]
            )
        elif cur["value"] is None or prev["value"] is None or float(prev["value"]) <= 0.0:
            cells[col] = _missing(
                "FY", cur["start"], cur["end"], "Missing current or prior fiscal year"
            )
        else:
            cells[col] = {
                "value": float(cur["value"]) / float(prev["value"]) - 1.0,
                "tier": computed_tier(cur["tier"], prev["tier"]),
                "basis": "FY",
                "start": cur["start"],
                "end": cur["end"],
                "cites": list(dict.fromkeys([*prev["cites"], *cur["cites"]])),
                "reason": None,
                "break_id": None,
            }
    ltm = src["cells"]["ltm"]
    cells["ltm"] = _missing(
        "LTM", ltm["start"], ltm["end"], "Prior-LTM comparator not stored; avoids LTM/FY mismatch"
    )
    if "implied_q4" in columns:
        iq4 = src["cells"]["implied_q4"]
        cells["implied_q4"] = _missing(
            "Q", iq4["start"], iq4["end"], "Prior-Q4 comparator not stored"
        )
    return {
        "key": key,
        "label": label,
        "definition_id": definition_id,
        "unit": "pct",
        "metric": None,
        "inputs": [src["key"]],
        "cells": cells,
    }


def first_forecast_end(inputs: Mapping[str, Any], on: str) -> dt.date:
    """Resolve the historical anchor's first-forecast year-end for any engine.

    ``driver:*`` and ``fcff`` pass ``fiscal_year_end`` (ordinal); ``platform_fcfe`` and similar
    engines pass ``forecast_start_year``. When ``forecast_start_year`` lies after the year of
    ``on`` (e.g. ``2027`` on ``2026-12-30``), anchor historical spans to ``on``'s year so FY
    columns cover completed historical years plus LTM instead of a future unreported fiscal year.
    """
    if isinstance(inputs.get("fiscal_year_end"), (int, float)):
        return dt.date.fromordinal(int(inputs["fiscal_year_end"]))
    on_year = dt.date.fromisoformat(on[:10]).year
    raw_start = inputs.get("forecast_start_year")
    if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool):
        return dt.date(min(int(raw_start), on_year), 12, 31)
    return dt.date(on_year, 12, 31)


def model_history(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    *,
    on: str,
    spec: dcf_drivers.Spec | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> ModelHistory:
    """Build the structured run-native historicals for a DCF run."""
    del engine
    ticker = kernel_ticker(ticker)
    first = first_forecast_end(inputs, on)
    periods = spans(first)
    breaks = _load_breaks(store, ticker, on)
    warnings: list[BreakRecord] = []
    hist_map = dict(spec.historical_metrics) if spec is not None else {}

    base_metrics = [
        "fin:revenue",
        "fin:cost_of_revenue",
        "fin:gross_profit",
        "fin:sales_and_marketing",
        "fin:research_and_development",
        "fin:general_and_administrative",
        "fin:sga",
        "fin:operating_income",
        "fin:net_income",
        "fin:net_cash_from_operating",
        "fin:capital_expenditure",
        "fin:stock_based_compensation",
    ]
    all_keys = list(dict.fromkeys([*base_metrics, *hist_map.values()]))
    found: dict[str, list[ResolvedFact]] = {}
    if store.issuer_id(ticker) is not None:
        for fact in cast(list[ResolvedFact], dcf_readiness.reported(store, ticker, all_keys, on)):
            found.setdefault(fact.metric_key, []).append(fact)

    fact_ids = [f.fact_id for group in found.values() for f in group]
    labels = {
        f"[f:{r['id']}]": label
        for r in store.facts_by_id(fact_ids)
        if _XBRL_CONCEPT.fullmatch(label := str(r["raw_label"] or "").strip())
    }
    report = partial(
        _reported_row, periods=periods, breaks=breaks, warnings=warnings, labels=labels
    )
    currency = _reporting_currency(found, ticker)
    money_unit = f"{currency.lower()}_m"

    rev_held = facts_by_column(found.get("fin:revenue", []), periods, balance=False)
    rev_done = 0
    while THIS_YEAR + rev_done in rev_held and rev_done < 3:
        rev_done += 1

    fy1_row: Mapping[str, Any] = {}
    if outputs and isinstance(outputs.get("rows"), list) and outputs["rows"]:
        fy1_row = cast(Mapping[str, Any], outputs["rows"][0])
    has_implied_q4 = rev_done == 3 and bool(fy1_row)
    columns = [*FY_COLS, "ltm", *(["implied_q4"] if has_implied_q4 else [])]

    def fy1(field_name: str) -> float | None:
        val = fy1_row.get(field_name)
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None

    rows: list[HistoryRow] = []
    by_key: dict[str, HistoryRow] = {}

    def add(row: HistoryRow) -> HistoryRow:
        rows.append(row)
        by_key[row["key"]] = row
        return row

    quarters = {
        q: Span(months_later(first, 3 * (q + 1) - 12 * (YEARS + 1)), (f"Q{1 + q % 4}",))
        for q in range(4 * YEARS + 3)
    }

    def ratio(
        key: str,
        label: str,
        definition: str,
        numerator: HistoryRow,
        denominator: HistoryRow,
        *,
        cost: HistoryRow | None = None,
    ) -> HistoryRow:
        def held(row: HistoryRow) -> dict[int, ResolvedFact]:
            return cast(
                dict[int, ResolvedFact],
                facts_by_column(found.get(row["metric"] or "", []), quarters, balance=False),
            )

        if key == "gross_margin" or key.endswith("_take_rate"):
            _ratio_warnings(
                key,
                quarters,
                held(numerator),
                held(denominator),
                breaks,
                warnings,
                held(cost) if cost else {},
            )
        return _derived_ratio(key, label, definition, numerator, denominator, columns)

    rev = add(
        report(
            "revenue",
            "Revenue",
            "gaap_inc_da",
            "fin:revenue",
            found.get("fin:revenue", []),
            unit=money_unit,
            expected_ytd=None,
            base_fy1=fy1("revenue"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(
        _growth_row(
            "revenue_growth",
            "Revenue growth YoY",
            "gaap_inc_da_ratio",
            rev,
            columns,
            breaks,
            warnings,
        )
    )

    seg_specs: list[tuple[str, str, str, str, str | None]] = []
    for slot in dcf_drivers.SLOTS:
        seg_specs.append(
            (f"{slot}_volume", f"Segment {slot} volume", "flow", "reported_operating", None)
        )
        seg_specs.append(
            (f"{slot}_revenue", f"Segment {slot} revenue", "flow", "reported_operating", slot)
        )
    seg_specs += [
        ("payment_volume", "Payment volume", "flow", "reported_operating", None),
        ("overlay_revenue", "Overlay revenue", "flow", "reported_operating", None),
        ("credit_book", "Gross credit portfolio", "balance", "reported_operating", None),
    ]
    for slot_key, label, kind_t, def_id, fy1_key in seg_specs:
        if metric := hist_map.get(slot_key):
            add(
                report(
                    slot_key,
                    label,
                    def_id,
                    metric,
                    found.get(metric, []),
                    kind=cast(Literal["flow", "balance"], kind_t),
                    unit=money_unit,
                    expected_ytd=rev_done,
                    base_fy1=fy1(fy1_key) if fy1_key else None,
                    has_implied_q4=has_implied_q4,
                )
            )
    if "seg_a_revenue" in by_key and "seg_a_volume" in by_key:
        add(
            ratio(
                "seg_a_take_rate",
                "Primary segment revenue / volume",
                "derived_operating_ratio",
                by_key["seg_a_revenue"],
                by_key["seg_a_volume"],
            )
        )

    cor = add(
        report(
            "cost_of_revenue",
            "Cost of revenue (GAAP, incl. D&A)",
            "gaap_inc_da",
            "fin:cost_of_revenue",
            found.get("fin:cost_of_revenue", []),
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    gp = add(
        report(
            "gross_profit",
            "Gross profit (GAAP, incl. D&A)",
            "gaap_inc_da",
            "fin:gross_profit",
            found.get("fin:gross_profit", []),
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    fallback = _derived_sum(
        "gross_profit",
        gp["label"],
        gp["definition_id"],
        [(rev, 1), (cor, -1)],
        (*FY_COLS, "ltm"),
        unit=money_unit,
    )
    for col in (*FY_COLS, "ltm"):
        current, derived = gp["cells"][col], fallback["cells"][col]
        if (
            current["value"] is None
            and current["break_id"] is None
            and (derived["value"] is not None or derived["break_id"] is not None)
        ):
            gp["cells"][col] = derived
            gp["inputs"] = fallback["inputs"]
            if derived["value"] is not None:
                derived["basis_verified"] = False
                derived["reason"] = (
                    "Derived from revenue less cost of revenue; D&A basis unverified"
                )
    unverified_gp = any(c.get("basis_verified") is False for c in gp["cells"].values())
    if unverified_gp:
        gp["label"] = "Gross profit (D&A basis unverified where derived from cost)"
        gp["definition_id"] = "gross_profit_mixed_verification"
    add(
        ratio(
            "gross_margin",
            "Gross margin (D&A basis unverified where derived from cost)"
            if unverified_gp
            else "Gross margin (GAAP, incl. D&A)",
            "gross_margin_mixed_verification" if unverified_gp else "gaap_inc_da_ratio",
            gp,
            rev,
            cost=cor,
        )
    )

    sm_facts = found.get("fin:sales_and_marketing", [])
    ga_facts = found.get("fin:general_and_administrative", [])
    if sm_facts and ga_facts:
        add(
            report(
                "sales_and_marketing",
                "Sales and marketing (GAAP, incl. D&A)",
                "gaap_inc_da",
                "fin:sales_and_marketing",
                sm_facts,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )
        add(
            report(
                "general_and_administrative",
                "General and administrative (GAAP, incl. D&A)",
                "gaap_inc_da",
                "fin:general_and_administrative",
                ga_facts,
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )
    else:
        add(
            report(
                "sga",
                "Selling, general and administrative (GAAP, incl. D&A)",
                "gaap_inc_da",
                "fin:sga",
                found.get("fin:sga", []),
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )
    add(
        report(
            "research_and_development",
            "Research and development (GAAP, incl. D&A)",
            "gaap_inc_da",
            "fin:research_and_development",
            found.get("fin:research_and_development", []),
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    if prov_metric := hist_map.get("opex_provision"):
        add(
            report(
                "opex_provision",
                "Provision for doubtful accounts",
                "gaap_inc_da",
                prov_metric,
                found.get(prov_metric, []),
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )

    ebit = add(
        report(
            "ebit",
            "GAAP operating income",
            "gaap_inc_da",
            "fin:operating_income",
            found.get("fin:operating_income", []),
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("ebit"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(ratio("ebit_margin", "GAAP operating margin", "gaap_inc_da_ratio", ebit, rev))

    ni = add(
        report(
            "net_income",
            "GAAP net income",
            "gaap_inc_da",
            "fin:net_income",
            found.get("fin:net_income", []),
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("net_income"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(ratio("net_margin", "GAAP net margin", "gaap_inc_da_ratio", ni, rev))

    cfo = add(
        report(
            "cfo",
            "Operating cash flow",
            "gaap_cf",
            "fin:net_cash_from_operating",
            found.get("fin:net_cash_from_operating", []),
            unit=money_unit,
            expected_ytd=rev_done,
            has_implied_q4=has_implied_q4,
        )
    )
    capex = add(
        report(
            "capex",
            "Capital expenditure",
            "gaap_cf",
            "fin:capital_expenditure",
            found.get("fin:capital_expenditure", []),
            sign=-1,
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("capex"),
            has_implied_q4=has_implied_q4,
        )
    )
    sbc = add(
        report(
            "sbc",
            "Stock-based compensation",
            "gaap_cf",
            "fin:stock_based_compensation",
            found.get("fin:stock_based_compensation", []),
            unit=money_unit,
            expected_ytd=rev_done,
            base_fy1=fy1("sbc"),
            has_implied_q4=has_implied_q4,
        )
    )
    add(
        _derived_sum(
            "owner_fcf",
            "Owner levered FCF (CFO - Capex - SBC)",
            "owner_levered_fcf",
            [(cfo, 1), (capex, -1), (sbc, -1)],
            columns,
            unit=money_unit,
        )
    )
    if adj_metric := hist_map.get("adjusted_fcf"):
        add(
            report(
                "adjusted_fcf",
                "Adjusted free cash flow (company non-GAAP)",
                "adjusted_fcf",
                adj_metric,
                found.get(adj_metric, []),
                unit=money_unit,
                expected_ytd=rev_done,
                has_implied_q4=has_implied_q4,
            )
        )

    return {
        "schema": SCHEMA,
        "as_of": on,
        "case": "base",
        "currency": currency,
        "columns": columns,
        "rows": rows,
        "breaks": sorted(breaks, key=lambda b: (b["date"], b["id"])),
        "warnings": sorted(warnings, key=lambda w: (w["date"], w["id"])),
    }
