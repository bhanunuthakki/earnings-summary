"""The code-written ``## Drivers`` table of a readout or a pre-earnings brief.

The owner's bar asks for a compact trend-to-bar table so the reader can audit the trend
instead of trusting prose. The writer never builds it (no arithmetic in prose): code lays out
the last five quarters of the core financial lines and of every thesis KPI, each cell with
its cite, and the thesis threshold as the bar. A missing quarter shows ``n/a``, never zero. A
row the save gate would refuse is dropped, so the table cannot cause a refusal. The guidance
shown is what management had given by the table's last quarter, never a later call's.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from kernel import artifacts, calc, facts, issuers, thesis
from kernel.store import KernelStore

if TYPE_CHECKING:
    from kernel.commitments import Claim

HEADING = "## Drivers"
_HEADING_RE = re.compile(rf"^{re.escape(HEADING)}[ \t]*$", re.MULTILINE)
QUARTERS = 5
CORE_ROWS = (
    ("Revenue", "fin:revenue"),
    ("Revenue growth, year over year", "revenue_yoy@1"),
    ("Gross margin", "gross_margin@1"),
    ("Operating income", "fin:operating_income"),
    ("Operating margin", "operating_margin@1"),
    ("Diluted EPS", "fin:eps_diluted"),
    ("Free cash flow", "free_cash_flow@1"),
    ("FCF margin", "fcf_margin@1"),
)
_SIGN = {"USD": "$", "EUR": "€", "GBP": "£"}
_WORD = {"lt": "below", "gt": "above"}
_GUIDE = {"gt": "above ", "ge": "at least ", "lt": "below ", "le": "at most ", "eq": ""}
_CC_QUOTE = re.compile(r"\b(?:constant[- ]currency|fx[- ]neutral|cer|organic)\b", re.IGNORECASE)
_REPORTED_GROWTH_KEYS = frozenset({"calc:revenue_yoy", "calc:operating_income_yoy"})
Cell = tuple[float, str, str | None]  # value, cite, unit or currency


def shown(value: float, unit: str | None) -> str:
    """One value as the gate reads it: ``$4.17bn``, ``BRL5.2bn``, ``83.7%``, ``3.34``."""
    if unit in {"percent", "pct", "%"}:
        return f"{value:.1f}%"
    if unit == "ratio":
        return f"{value * 100:.1f}%"
    if unit == "pp":
        return f"{value:.1f}pp"
    if unit is None or len(unit) != 3 or not unit.isupper():
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    size = abs(value)
    scaled = (
        f"{size / 1e9:.2f}bn"
        if size >= 1e9
        else f"{size / 1e6:.1f}mn"
        if size >= 1e6
        else f"{size:,.2f}"
    )
    return ("-" if value < 0 else "") + _SIGN.get(unit, unit) + scaled


def _guided(forward: Sequence[Claim], keys: set[str], label: str) -> str:
    """Most recent forward management guidance claim for a driver row, cited."""
    matched = [
        c
        for c in forward
        if c.metric_key in keys
        or (c.legacy is not None and str(c.legacy.get("kpi_name") or "").lower() == label.lower())
    ]
    if not matched:
        return ""
    top = max((c.made, c.span == "quarter") for c in matched)
    best = min(
        (c for c in matched if (c.made, c.span == "quarter") == top),
        key=lambda c: (c.target, -c.fact_id),
    )
    prefix = f"FY {best.target}: " if best.span == "year" else f"{best.target}: "
    cc_tag = " (CC)" if (keys & _REPORTED_GROWTH_KEYS) and _CC_QUOTE.search(best.quote) else ""
    if best.comparator == "range":
        if best.high is None or best.passage_id is None:
            return ""
        return (
            f"{prefix}{shown(best.low, best.unit)}-{shown(best.high, best.unit)}"
            f"{cc_tag} [p:{best.passage_id}]"
        )
    if best.comparator not in _GUIDE:
        return ""
    return (
        f"{prefix}{_GUIDE[best.comparator]}{shown(best.low, best.unit)}{cc_tag} [f:{best.fact_id}]"
    )


def _given(claim: Claim, last: str) -> bool:
    """Whether a claim looks past ``last`` and was made by then (a 52/53-week quarter can end a
    few days before the calendar quarter end a claim uses for ``made`` and ``target``). An
    undated claim is left out."""
    known = (dt.date.fromisoformat(last) + dt.timedelta(days=facts.FISCAL_WEEK_DAYS)).isoformat()
    return claim.target > known and "" < claim.made[:10] <= known


def _rows(
    store: KernelStore, ticker: str, ends: Sequence[str], body: str
) -> list[tuple[str, dict[str, Cell], str, str]]:
    """Each driver as (label, cells by quarter end, forward guidance, bar)."""
    from kernel import commitments  # commitments builds on loop, which imports drivers

    said = commitments.claims(store, ticker, every=True)  # a later restatement hides none
    forward = [c for c in said if ends and _given(c, ends[-1])]
    out: list[tuple[str, dict[str, Cell], str, str]] = []
    found = facts.get(
        store, ticker, [k for _, k in CORE_ROWS if "@" not in k], periods=list(ends)
    ).facts
    quarters = [
        f
        for f in found
        if f.dims == "{}"
        and issuers.single_period(ticker, f.period_type, f.metric_key)
        and f.value is not None
    ]
    period_types = {f.period_end: str(f.period_type) for f in reversed(quarters)}
    for label, key in CORE_ROWS:
        if "@" not in key:
            cells = {
                f.period_end: (float(f.value or 0.0), f.cite, f.currency or f.unit)
                for f in quarters
                if f.metric_key == key
            }
            out.append((label, cells, _guided(forward, {key}, label), ""))
        else:
            derived: dict[str, Cell] = {
                end: (got[1].value, f"[f:{got[0]}]", got[1].unit)
                for end, ptype in period_types.items()
                if not isinstance(got := calc.derive(store, ticker, key, end, ptype), calc.Failure)
            }
            out.append((label, derived, _guided(forward, {calc.metric_key(key)}, label), ""))
    owner = thesis.get(ticker)
    kpis: dict[str, tuple[dict[str, Cell], list[str], set[int]]] = {}
    for end in ends if owner else ():
        for verdict in thesis.check(store, ticker, end, owner, write=False):
            rule = owner.rules.get(verdict.rule_id) if owner else None
            if rule is None or rule.children:
                continue
            held, bars, fids = kpis.setdefault(rule.kpi_name, ({}, [], set()))
            for quarter, _, value, fact_id in verdict.quarters:
                held.setdefault(quarter, (value, f"[f:{fact_id}]", verdict.unit))
                fids.add(fact_id)
            cite = f"[t:{rule.rule_id}]"
            word = _WORD.get(rule.comparator, rule.comparator)
            bar = f"{word} {shown(rule.threshold, rule.unit)} {cite}"
            if cite in body and bar not in bars:  # the writer states that rule's verdict
                bars.append(bar)
    all_fids = sorted({fid for _, _, fids in kpis.values() for fid in fids})
    key_by_id = (
        {int(row["id"]): str(row["metric_key"]) for row in store.facts_by_id(all_fids)}
        if all_fids
        else {}
    )
    for name, (held, bars, fids) in kpis.items():
        keys = {key_by_id[fid] for fid in fids if fid in key_by_id}
        out.append((name, held, _guided(forward, keys, name), "; ".join(bars)))
    return out


def section(store: KernelStore, ticker: str, ends: Sequence[str], body: str = "") -> str:
    """The table for the quarters ``ends`` (oldest first), or ``""`` when no driver holds
    two quarters. A threshold is shown only for a rule ``body`` already cites."""
    owner = thesis.get(ticker)
    kept: list[tuple[str, list[str], str, str]] = []
    for label, cells, guided, bar in _rows(store, ticker, ends, body):
        if sum(end in cells for end in ends) < 2:
            continue
        marks = [
            f"{shown(cells[e][0], cells[e][2])} {cells[e][1]}" if e in cells else "n/a"
            for e in ends
        ]
        if (
            guided
            and artifacts.check(store, f"| {label} | {guided} |", owner, require_case=False)[0]
        ):
            guided = ""
        row = f"| {label} | " + " | ".join(marks) + f" | {bar} |"
        if not artifacts.check(store, row, owner, require_case=False)[0]:
            kept.append((label, marks, guided, bar))
    if not kept:
        return ""
    show_guided = any(g for _, _, g, _ in kept)
    lines = [
        f"| {label} | " + " | ".join([*marks, *([guided] if show_guided else []), bar]) + " |"
        for label, marks, guided, bar in kept
    ]
    cols = [*ends, *(["Guided"] if show_guided else []), "Thesis line"]
    head = "| Driver | " + " | ".join(cols) + " |"
    rule = "|" + " --- |" * (len(cols) + 1)
    note = (
        "Built by code from reported and calculated figures. n/a means no stored value, not zero."
    )
    from kernel import segments

    breaks = segments.breaks_overlapping(store, ticker, start=ends[0], end=ends[-1]) if ends else []
    break_lines: list[str] = []
    if breaks:
        parts = [
            f"{'basis break' if b['type'] == segments.BASIS_BREAK else 'segment break'} "
            f"({b['period_end']}, {b['metric']}) {b['cite']}"
            for b in breaks
        ]
        break_lines = [
            "",
            "Active breaks in window (do not smooth across boundary): " + "; ".join(parts) + ".",
        ]
    return "\n".join([HEADING, note, "", head, rule, *lines, *break_lines])


def with_table(body: str, table: str) -> str:
    """``body`` with its drivers section replaced by ``table`` (appended when absent)."""
    found = _HEADING_RE.search(body)
    head = body[: found.start()] if found else body
    rest = body[found.end() :] if found else ""
    tail = rest[rest.find("\n## ") :] if found and "\n## " in rest else ""
    return head.rstrip() + ("\n\n" + table.strip() if table else "") + "\n" + tail
