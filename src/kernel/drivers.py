"""The code-written ``## Drivers`` table of a readout or a pre-earnings brief.

The owner's bar asks for a compact trend-to-bar table so the reader can audit the trend
instead of trusting prose. The writer never builds it (no arithmetic in prose): code lays out
the last five quarters of the core financial lines and of every thesis KPI, each cell with
its cite, and the thesis threshold as the bar. A missing quarter shows ``n/a``, never zero. A
row the save gate would refuse is dropped, so the table cannot cause a refusal.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from kernel import artifacts, calc, facts, thesis
from kernel.store import KernelStore

HEADING = "## Drivers"
_HEADING_RE = re.compile(rf"^{re.escape(HEADING)}[ \t]*$", re.MULTILINE)
QUARTERS = 5
LINES = (("Revenue", "fin:revenue"),)
FORMULAS = (
    ("Revenue growth, year over year", "revenue_yoy@1"),
    ("Operating margin", "operating_margin@1"),
    ("Free cash flow", "free_cash_flow@1"),
)
_SIGN = {"USD": "$", "EUR": "€", "GBP": "£"}
_WORD = {"lt": "below", "gt": "above"}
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


def _rows(
    store: KernelStore, ticker: str, ends: Sequence[str], body: str
) -> list[tuple[str, dict[str, Cell], str]]:
    """Each driver as (label, cells by quarter end, bar)."""
    out: list[tuple[str, dict[str, Cell], str]] = []
    for label, metric in LINES:
        found = facts.get(store, ticker, [metric], periods=list(ends)).facts
        quarters = [
            f
            for f in found
            if f.dims == "{}" and (f.period_type or "").startswith("Q") and f.value is not None
        ]
        cells: dict[str, Cell] = {
            f.period_end: (float(f.value or 0.0), f.cite, f.currency or f.unit) for f in quarters
        }
        out.append((label, cells, ""))
        for name, formula in FORMULAS:
            derived: dict[str, Cell] = {}
            for f in quarters:
                got = calc.derive(store, ticker, formula, f.period_end, str(f.period_type))
                if not isinstance(got, calc.Failure):
                    derived[f.period_end] = (got[1].value, f"[f:{got[0]}]", got[1].unit)
            out.append((name, derived, ""))
    owner = thesis.get(ticker)
    kpis: dict[str, tuple[dict[str, Cell], list[str]]] = {}
    for end in ends if owner else ():
        for verdict in thesis.check(store, ticker, end, owner, write=False):
            rule = owner.rules.get(verdict.rule_id) if owner else None
            if rule is None or rule.children:
                continue
            held, bars = kpis.setdefault(rule.kpi_name, ({}, []))
            for quarter, _, value, fact_id in verdict.quarters:
                held.setdefault(quarter, (value, f"[f:{fact_id}]", verdict.unit))
            cite = f"[t:{rule.rule_id}]"
            word = _WORD.get(rule.comparator, rule.comparator)
            bar = f"{word} {shown(rule.threshold, rule.unit)} {cite}"
            if cite in body and bar not in bars:  # the writer states that rule's verdict
                bars.append(bar)
    out += [(name, held, "; ".join(bars)) for name, (held, bars) in kpis.items()]
    return out


def section(store: KernelStore, ticker: str, ends: Sequence[str], body: str = "") -> str:
    """The table for the quarters ``ends`` (oldest first), or ``""`` when no driver holds
    two quarters. A threshold is shown only for a rule ``body`` already cites."""
    owner = thesis.get(ticker)
    lines: list[str] = []
    for label, cells, bar in _rows(store, ticker, ends, body):
        if sum(end in cells for end in ends) < 2:
            continue
        marks = [
            f"{shown(cells[e][0], cells[e][2])} {cells[e][1]}" if e in cells else "n/a"
            for e in ends
        ]
        row = f"| {label} | " + " | ".join(marks) + f" | {bar} |"
        if not artifacts.check(store, row, owner, require_case=False)[0]:
            lines.append(row)
    if not lines:
        return ""
    head = "| Driver | " + " | ".join(ends) + " | Thesis line |"
    rule = "|" + " --- |" * (len(ends) + 2)
    note = (
        "Built by code from reported and calculated figures. n/a means no stored value, not zero."
    )
    return "\n".join([HEADING, note, "", head, rule, *lines])


def with_table(body: str, table: str) -> str:
    """``body`` with its drivers section replaced by ``table`` (appended when absent)."""
    found = _HEADING_RE.search(body)
    head = body[: found.start()] if found else body
    rest = body[found.end() :] if found else ""
    tail = rest[rest.find("\n## ") :] if found and "\n## " in rest else ""
    return head.rstrip() + ("\n\n" + table.strip() if table else "") + "\n" + tail
