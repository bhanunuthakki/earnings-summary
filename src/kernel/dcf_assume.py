"""``dcf_assume``: the LLM assumption pass (legacy ``refresh_dcf_assumptions``).

One membership call through ``kernel.llm`` proposes the owner-set drivers from the run's reported
facts and stored consensus. The method is the live skill ``skills/dcf``; the evidence, the margin
basis and the answer's shape are built here, because they follow the engine. An FCFF run sets
segment growth, margins, tax, capex and the terminal method, basis, multiple and g. A driver run
sets each lever of the issuer's spec (``dcf_specs``) for three cases.

The answer also holds the story (``narrative``), the key judgments (``reasoning``), the gap to
consensus (``consensus_comparison``) and one record per driver (anchor class, anchor,
counter-argument, confidence, observable; legacy ``DcfAssumptionRecord``). The proposal is analyst
inference. Numbers in range become ``--set`` edits, each with its record beside it (``why``). An
explicit null keeps the current value (``unproposed``). A number the owner set is never changed: a
different one is shown as a conflict and stored with the run. Each prose piece passes the citation
gate (``artifacts.check``) or is withheld with its failures. Only the ``llm_call`` row is stored
until the owner saves the reviewed proposal (``save``): a new run whose source keeps the prose and
the records. As legacy's guard did, a proposal with a missing record for a value-deciding driver,
or an empty consensus comparison, cannot be saved. Nor can one whose margins look like GAAP ones
although the model charges stock compensation itself. For an FCFF run whose ``margin_basis`` is
``gaap`` the call still works before stock compensation; the run's own rates are added to the
margins it reads and taken from the margins it proposes. The rest of ``dcf.sbc_check`` (a rate the
pass cannot set) is shown and does not block.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, cast

from kernel import (
    artifacts,
    commitments,
    dcf,
    dcf_archetypes,
    dcf_check,
    dcf_drivers,
    dcf_history,
    dcf_readiness,
    facts,
    issuers,
    llm,
    loop,
    market,
)
from kernel.store import KernelStore

PURPOSE = "dcf_assumptions"
REVENUE, OPERATING, SBC = "fin:revenue", "fin:operating_income", "fin:stock_based_compensation"
HISTORY = tuple(
    f"fin:{k}"
    for k in (
        "revenue",
        "operating_income",
        "depreciation_and_amortization",
        "capital_expenditure",
        "stock_based_compensation",
    )
)
HISTORY_EXTRA = tuple(
    f"fin:{k}"
    for k in (
        "cost_of_revenue",
        "gross_profit",
        "research_and_development",
        "sales_and_marketing",
        "general_and_administrative",
        "selling_general_and_administrative",
        "provision_for_doubtful_accounts",
    )
)
HISTORY_YEARS = 6  # fiscal years shown for every metric
CLAIMED = ("fin:capital_expenditure", "fin:revenue")  # management statements the pass reads
MAX_CLAIMS = 24
BOUNDS = {  # a proposal outside these is refused, never clipped
    "near": (-0.5, 1.0),
    "term": (-0.05, 0.08),
    "near_op_margin": (-0.5, 0.8),
    "terminal_op_margin": (-0.5, 0.8),
    "tax_rate": (0.0, 0.5),
    "capex_pct_revenue": (0.0, 0.6),
    "terminal_capex_da": (0.3, 3.0),
    "exit_multiple": (0.5, 75.0),
    "terminal_growth_g": (-0.02, 0.06),
}
METHODS, BASES = ("Exit multiple", "Perpetuity"), ("EV/EBITDA", "EV/Sales", "EV/EBIT", "EV/FCF")
CLASSES = ("reported_fact", "management_statement", "calculation", "external_estimate", "judgment")
CONFIDENCE = ("high", "medium", "low")
PROSE = {"narrative": 4_000, "reasoning": 4_000, "consensus_comparison": 2_500}  # legacy caps
RECORD_TEXT = {"anchor": 800, "counter_argument": 600, "observable": 400}
CONFLICT_TEXT = 600
_FIELD = {  # a record's field (the response key) -> the run input it explains
    "near_term_op_margin": "near_op_margin",
    "terminal_op_margin": "terminal_op_margin",
    "tax_rate": "tax_rate",
    "capex_pct_revenue": "capex_y1_m",
    "terminal_capex_da": "terminal_capex_da",
    "terminal_method": "terminal_method",
    "exit_basis": "terminal_basis",
    "exit_multiple": "exit_multiple",
    "terminal_growth_g": "terminal_growth_g",
}


def _years_before(day: str, years: int) -> str:
    return f"{int(day[:4]) - years:04d}{day[4:10]}"


def _reported(store: KernelStore, ticker: str, on: str) -> tuple[list[str], dict[str, str]]:
    """For every ``HISTORY`` metric: its latest fiscal years, then the quarters and year-to-date
    figures after the last one, then the operating margin before stock compensation (the model's
    margin basis) of each period that has all three figures. Also the day each metric's fiscal
    years stop, so a metric with a long history never pushes out another."""
    lines: list[str] = []
    periods: dict[tuple[str, str], dict[str, facts.ResolvedFact]] = {}
    closed: dict[str, str] = {}
    stale_cutoff = _years_before(on, 3)
    for key in HISTORY:
        found = sorted(
            (f for f in facts.get(store, ticker, [key]).facts if f.dims == "{}"),
            key=lambda f: (f.period_end, f.period_type or ""),
        )
        years = [f for f in found if f.period_type == "FY" and f.value is not None]
        # With no fiscal year of the last two years on file, only two years of quarters show.
        closed[key] = max([_years_before(on, 2), *(f.period_end for f in years)])
        first = _years_before(years[-1].period_end, HISTORY_YEARS) if years else ""
        newer = [
            f
            for f in found
            if f.period_type != "FY" and f.value is not None and f.period_end > closed[key]
        ]
        shown = [f for f in years if f.period_end > first] + newer
        for f in shown:
            periods.setdefault((f.period_end, f.period_type or "period"), {})[key] = f
        lines += [
            f"{key} {f.period_type or 'period'} {f.period_end}: {f.value:,.0f} {f.unit or ''} "
            f"{f.cite}{' [STALE — older than 3 years; do not cite as recent]' if f.period_end < stale_cutoff else ''}"
            for f in shown
        ] or [f"{key}: no reported figure on file"]
    for key in HISTORY_EXTRA:
        found = sorted(
            (f for f in facts.get(store, ticker, [key]).facts if f.dims == "{}"),
            key=lambda f: (f.period_end, f.period_type or ""),
        )
        years = [f for f in found if f.period_type == "FY" and f.value is not None]
        if not years and not found:
            continue
        extra_closed = max([_years_before(on, 2), *(f.period_end for f in years)])
        first = _years_before(years[-1].period_end, HISTORY_YEARS) if years else ""
        newer = [
            f
            for f in found
            if f.period_type != "FY" and f.value is not None and f.period_end > extra_closed
        ]
        shown = [f for f in years if f.period_end > first] + newer
        lines += [
            f"{key} {f.period_type or 'period'} {f.period_end}: {f.value:,.0f} {f.unit or ''} "
            f"{f.cite}{' [STALE — older than 3 years; do not cite as recent]' if f.period_end < stale_cutoff else ''}"
            for f in shown
        ]
    for (end, kind), got in sorted(periods.items()):
        if {REVENUE, OPERATING, SBC} <= got.keys() and got[REVENUE].value:
            op, sbc, rev = got[OPERATING], got[SBC], got[REVENUE]
            margin = (float(op.value or 0) + abs(float(sbc.value or 0))) / float(rev.value or 1)
            lines.append(
                f"ex-SBC operating margin {kind} {end}: {margin:.1%} = (operating income {op.cite} "
                f"+ stock compensation {sbc.cite}) / revenue {rev.cite}"
            )
    return lines, closed


def _stated(store: KernelStore, ticker: str, closed: Mapping[str, str]) -> list[str]:
    """Management's stored statements on ``CLAIMED`` about a period after the last reported
    fiscal year, newest first. A carried legacy claim has no recorded scale (73 for $73
    billion), so it is left out."""
    found = [
        c
        for c in commitments.claims(store, ticker)
        if c.metric_key in CLAIMED and not c.legacy and c.target > closed[c.metric_key]
    ]
    found.sort(key=lambda c: (c.made, c.target, c.metric_key), reverse=True)
    return [
        f"management statement on {c.metric_key} for the {c.span} ending {c.target}, made in the "
        f"quarter ended {c.made} by {c.speaker or 'the company (no speaker recorded)'}: "
        f"{c.comparator} {c.low:,.0f}{'' if c.high is None else f' to {c.high:,.0f}'} "
        f'{c.unit or ""} [f:{c.fact_id}] "{c.quote}"'
        for c in found[:MAX_CLAIMS]
    ]


_MARGINS = {"near_op_margin": "near_sbc_pct", "terminal_op_margin": "terminal_sbc_pct"}


def _moved(inputs: Mapping[str, Any], sign: int) -> dict[str, float]:
    """The run's margins with its stock compensation rates added (+1) or taken away (-1)."""
    return {
        m: round(float(inputs[m]) + sign * float(inputs.get(s, 0.0)), 10)
        for m, s in _MARGINS.items()
    }


def _owner_lines(held: Mapping[str, Any], reasons: Mapping[str, Any]) -> list[str]:
    return [
        f"owner override (keep it): {key} = {value}"
        + (f"; the owner's reason: {reasons[key]}" if reasons.get(key) else "")
        for key, value in held.items()
    ]


def _history_lines(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    on: str,
) -> list[str]:
    """Compact like-for-like historicals from ``dcf_history.model_history`` (FYs, LTM, and
    matching YTD vs prior_YTD), plus accounting breaks."""
    if "fiscal_year_end" not in inputs:
        return []
    try:
        hist = dcf_history.model_history(store, ticker, engine, inputs, on=on, spec=spec)
    except (KeyError, ValueError, TypeError):
        return []
    lines: list[str] = [
        f"Historical table ({hist['currency']}; millions except pct; compare like-for-like FY vs FY "
        "or YTD vs prior_YTD only; items marked [derived] are computed ratios/sums — use them for "
        "modeling direction, and cite single-fact [f:ID] levels in prose):"
    ]
    for brk in hist.get("breaks") or ():
        lines.append(f"accounting break {brk['date']} {brk['cite']}: {brk['summary']}")
    cols = [*dcf_history.FY_COLS, "ltm", "prior_ytd", "ytd"]
    for row in hist.get("rows") or ():
        cells = cast(dict[str, Any], row.get("cells") or {})
        parts: list[str] = []
        for col in cols:
            cell = cells.get(col)
            if not cell or cell.get("value") is None:
                continue
            val = float(cell["value"])
            unit = str(row.get("unit") or "")
            if unit == "pct":
                fmt = f"{val:.1%}"
            elif unit in ("", "m", "usd_m", "millions", "currency"):
                fmt = f"{val:,.1f}m"
            else:
                fmt = f"{val:,.2f} {unit}".strip()
            raw_cites = cast(list[str], cell.get("cites") or ())
            derived = unit == "pct" or len(raw_cites) != 1
            cites = "[derived]" if derived else raw_cites[0]
            end_str = str(cell.get("end") or "")[:7]
            label_col = (
                f"{col}({end_str})" if col in ("ytd", "prior_ytd", "ltm") and end_str else col
            )
            parts.append(f"{label_col}={fmt} {cites}".strip())
        if parts:
            lines.append(f"history {row['key']} ({row['label']}): " + "; ".join(parts))
    return lines


def _carried_source_lines(source: Mapping[str, Any], *, hide_price: bool = False) -> list[str]:
    """Carried input notes (YTD OCF adjustments, opening balances, WACC, credit funding) so
    the writer knows how non-lever inputs are grounded."""
    lines: list[str] = []
    reasons = cast(dict[str, Any], source.get("reasons") or {})
    for key in sorted(reasons):
        if hide_price and "price" in key.lower():
            continue
        if not key.startswith(("base:", "bear:", "bull:")):
            lines.append(f"carried input note {key}: {reasons[key]}")
    for key, text in sorted(cast(dict[str, Any], source.get("missing_facts") or {}).items()):
        if hide_price and "price" in key.lower():
            continue
        lines.append(f"known disclosure limit ({key}): {text}")
    return lines


def context(
    store: KernelStore,
    ticker: str,
    inputs: dict[str, Any],
    *,
    on: str,
    spec: dcf_drivers.Spec | None = None,
    source: Mapping[str, Any] | None = None,
    engine: str = "fcff",
    hide_price: bool = False,
) -> str:
    """Reported history and management's statements with fact cites, stored consensus,
    structured model historicals, a driver model's own evidence, carried input notes,
    the owner's overrides, and the current inputs."""
    lines, closed = _reported(store, ticker, on)
    lines += _stated(store, ticker, closed)
    for measure, label in (("revenue", "revenue"), ("eps", "EPS"), ("ebit", "EBIT")):
        for end, row in market.current_consensus(store, ticker, measure, on).items():
            val = float(row["value"])
            fmt = f"{val:,.2f}" if measure == "eps" or abs(val) < 1_000 else f"{val:,.0f}"
            detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
            ago = cast(dict[str, Any], detail.get("trend") or {}).get("90")
            trend = ""
            if isinstance(ago, (int, float)) and ago > 0:
                chg = val / float(ago) - 1.0
                trend = f" (90d change {chg:+.1%} [derived])"
            lines.append(
                f"consensus {label} {end}: {fmt} {row['currency'] or ''} [s:{row['id']}]{trend}"
            )
    if spec is not None:
        lines += _history_lines(store, ticker, engine, inputs, spec, on)
        lines += _driver_evidence(store, ticker, inputs, spec, on)
    if source:
        lines += _carried_source_lines(source, hide_price=hide_price)
    if spec is None and inputs.get("margin_basis") == "gaap":
        inputs = {**inputs, **_moved(inputs, 1)}  # the pass works before stock compensation
    stored = cast(list[dict[str, Any]], (source or {}).get("overrides") or [])
    held = {
        k: inputs.get(k, v)
        for k, v in dcf.owned(source or {}).items()
        if not (hide_price and k == "price")
    }
    lines += _owner_lines(held, {str(x["key"]): x.get("reason") for x in stored})
    left_out: tuple[str, ...] = (
        ("weight:", "margin_basis") if spec else ("bull:", "bear:", "weight:", "margin_basis")
    )
    if hide_price:
        left_out = (*left_out, "price")
    shown = {k: v for k, v in inputs.items() if not k.startswith(left_out)}
    return "\n".join([*lines, "Current model inputs:", json.dumps(shown, sort_keys=True)])


def _driver_evidence(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], spec: dcf_drivers.Spec, on: str
) -> list[str]:
    """What a driver model's levers are read against: the newest cross-check measures, company
    guidance, the multiples of the peers and the company's own, and what the spec names."""
    lines = [
        f"lever {v.key}: {v.label} ({v.unit}; {'' if v.disclosed else 'not '}disclosed by the company)"
        for v in spec.levers
    ]
    lines += [f"not modeled: {text}" for text in spec.not_modeled]
    for label, metric in spec.cross_checks:
        found = sorted(
            (
                f
                for f in facts.get(store, ticker, [metric]).facts
                if f.dims == "{}" and f.value is not None and f.period_end <= on
            ),
            key=lambda f: (f.period_end, f.period_type or ""),
        )
        by_year: dict[str, facts.ResolvedFact] = {}
        for f in found:
            if f.period_type in ("FY", "Q4"):
                yr = f.period_end[:4]
                if yr not in by_year or f.period_type == "FY":
                    by_year[yr] = f
        annuals = [by_year[yr] for yr in sorted(by_year)][-3:]
        recent = found[-3:]
        picked_map = {(f.period_end, f.period_type or ""): f for f in (*annuals, *recent)}
        newest = [picked_map[k] for k in sorted(picked_map)]
        lines += [
            f"cross-check, {label}, {f.period_type or 'period'} {f.period_end}: {f.value:g} "
            f"{f.unit or ''} {f.cite}"
            for f in newest
        ] or [f"cross-check, {label}: no figure on file"]
    seen_metrics = set(HISTORY) | set(HISTORY_EXTRA) | {m for _, m in spec.cross_checks}
    for row_key, metric in sorted(spec.historical_metrics):
        if metric in seen_metrics:
            continue
        seen_metrics.add(metric)
        found = [
            f
            for f in facts.get(store, ticker, [metric]).facts
            if f.dims == "{}" and f.value is not None and f.period_end <= on
        ]
        newest = sorted(found, key=lambda f: f.period_end)[-6:]
        lines += [
            f"historical metric, {row_key} ({metric}), {f.period_type or 'period'} {f.period_end}: "
            f"{(f'{f.value:,.0f}' if abs(f.value) >= 1_000 else f'{f.value:,.4f}'.rstrip('0').rstrip('.'))} "
            f"{f.unit or ''} {f.cite}"
            for f in newest
            if f.value is not None
        ]
    end = dt.date.fromordinal(int(inputs["fiscal_year_end"]))
    for g in dcf_readiness.guidance(store, ticker, end).values():
        unit = "" if g.line.endswith(("_margin", "_eps")) else " million"
        lines.append(
            f"company guidance for the year to {end}, {g.line}: {g.low:g} to {g.high:g}{unit} {g.cite}"
        )
    median, beside = dcf_readiness.peers(store, ticker, on)
    for p in (*median, *beside):
        shown = "no multiple on file" if p.multiple is None else f"{p.multiple:.1f}x {p.cite}"
        lines.append(
            f"peer forward P/E, {p.ticker}: {shown}"
            + (f" (outside the median: {p.reason})" if p.reason else "")
        )
    own = dcf_readiness.own_multiple(store, ticker, on)
    if own.now is not None:
        usual = "" if own.usual is None else f"; median of its history {own.usual:.1f}x"
        lines.append(f"own forward P/E: {own.now:.1f}x {own.cite}{usual} ({own.span})")
    if (past := dcf_readiness.own_trailing(store, ticker, on)) is not None:
        words = f"own trailing GAAP P/E, another basis than forward: {past.now:.1f}x {past.cite}"
        for name, value in (("low", past.low), ("median", past.usual), ("high", past.high)):
            words += "" if value is None else f"; {name} {value:.1f}x"
        words += "" if past.share is None else f"; at or above {past.share:.0%} of them"
        lines.append(f"{words} ({past.span}) {past.history}".rstrip())
    return lines


_RECORD = (
    '{"field": "%s", "anchor_class": "calculation", "anchor": "%s", '
    '"counter_argument": "The strongest reason it is wrong, and its direction.", '
    '"confidence": "medium", "observable": "Quarterly release, segment table."}'
)
_CONFLICT = (
    '"owner_conflicts": [{"input": "the overridden input, as listed", "proposed": 0.1, '
    '"conflict": "Why the evidence disagrees."}]'
)
_TEXTS = (
    '"narrative": "The story.", "reasoning": "The key judgments.",\n'
    '"consensus_comparison": "The gap to consensus and its reason.",\n' + _CONFLICT
)


def _asked(title: str, basis: str, text: str, shape: str) -> str:
    return (
        f"{title}\n\n<skill>\n{loop.skill('dcf')}\n</skill>\n\n<basis>\n{basis}\n</basis>\n\n"
        f"<evidence>\n{text}\n</evidence>\n\n{shape}"
    )


def prompt(ticker: str, text: str, names: list[str]) -> str:
    """The FCFF task. Its margins are always before stock compensation, whatever the run's basis."""
    segs = ", ".join(f'"{s}": {{"near_term_growth": 0.10, "terminal_growth": 0.03}}' for s in names)
    needed = ", ".join(f'"segments.{s}.near_term_growth"' for s in names)
    record = _RECORD % (
        "near_term_op_margin",
        "FY2025 operating income [f:ID] plus stock compensation [f:ID], over revenue [f:ID].",
    )
    basis = """Margin basis of this task: ex_sbc. Margins exclude stock compensation: start from \
the ex-SBC operating margin below, never from GAAP operating income over revenue. The model \
subtracts stock compensation itself, from each year's cash flow and from the terminal EBIT and \
EBITDA, so a GAAP margin would charge it twice. Converge capex toward maintenance (capex/D&A near \
1.0x) by the terminal year."""
    shape = f"""Give one record in "assumption_records" for each of these fields: {needed}, \
"near_term_op_margin", "terminal_op_margin", and "exit_multiple" (exit-multiple method) or \
"terminal_growth_g" (perpetuity). You may add records for the other fields. The model has one \
value for each field: propose the base case.

Return ONLY a JSON object with exactly these keys ("owner_conflicts" is [] without a conflict):
{{"segments": {{{segs}}}, "near_term_op_margin": 0.20, "terminal_op_margin": 0.25,
"tax_rate": 0.21, "capex_pct_revenue": 0.05, "terminal_capex_da": 1.05,
"terminal_method": "Exit multiple", "exit_basis": "EV/EBITDA", "exit_multiple": 15.0,
"terminal_growth_g": 0.03, {_TEXTS},
"assumption_records": [{record}]}}
terminal_method is "Exit multiple" or "Perpetuity"; exit_basis is one of {", ".join(BASES)}."""
    title = f"You are a valuation analyst setting a 10-year FCFF DCF for {ticker} in the style of "
    return _asked(title + "Aswath Damodaran.", basis, text, shape)


# What the levers of each archetype mean, where their names do not say it.
_BUILDS = {
    "capacity_capex": "The segments share one gross margin and one capital base. Capex and the "
    "growth of the segments must fit each other: say what capacity the growth needs.",
    "take_rate": "Revenue is the gross volume of a segment times its take rate. Volume growth and "
    "the take rate are separate judgments: incentives and mix move the take rate.",
    "wafer": "Revenue is wafers shipped times the price of a wafer, for each group of nodes. "
    "Shipments need capacity, and the move to newer nodes shows in the price.",
    "units_dtc": "Each channel has its own growth and gross margin, so the mix of channels moves "
    "the company's margin. Inventory is in days of the cost of goods sold before stock compensation "
    "and depreciation, the cost this model has. The reported days use the full cost, which is "
    "higher, so work the days out again on this cost: copied days give too little inventory.",
}
_SLEEVE = """ The payments and credit business adds payments volume times its take rate and the \
average credit book times its yield. Its credit losses are a cost line of their own: do not put \
them in the gross margin of that business. The debt that funds the credit book is part of that \
business and not of the company's total debt. The owners' cash in the book is the part that others \
do not fund: a lower funded share takes cash for the whole book, not only for its growth."""


def _build(spec: dcf_drivers.Spec) -> str:
    """What this kind of company's levers mean, with the names of its segments."""
    if spec.archetype not in _BUILDS:
        return ""
    named = "; ".join(
        f'"{s.key}" is {s.label}' + (f" ({s.units} times {s.price})" if s.units else "")
        for s in spec.segments
    )
    return f"\n{_BUILDS[spec.archetype]}{_SLEEVE if spec.overlay else ''} Segments: {named}."


def driver_prompt(ticker: str, text: str, engine: str, spec: dcf_drivers.Spec) -> str:
    """The task of a driver model: each lever of the spec, for each case, on the GAAP basis."""
    keys = [v.key for v in spec.levers]
    rows: list[str] = []
    for key in keys:
        lever = dcf_drivers.lever_of(engine, f"base:{key}")
        one = "[0.1, 0.1, 0.1, 0.1]" if lever and lever.anchors else "12.0"
        cases = ", ".join(f'"{case}": {one}' for case in dcf_drivers.CASES)
        rows.append(f'"{key}": {{{cases}}}')
    levers = ",\n".join(rows)
    years = ", ".join(str(y) for y in dcf_archetypes.ANCHORS)
    own = "stock compensation"
    if dcf_archetypes.ARCHETYPES[spec.archetype].depreciates:
        own += " and before depreciation, which the model charges itself from the capex you propose"
    basis = f"""Margin basis of this task: gaap. The model builds a GAAP income statement and \
charges stock compensation once, through the lever "sbc". The gross margin and operating cost \
levers are before {own}: do not put it in them as well. Never add it back to \
operating income, to cash flow or to the terminal EBITDA. The exit multiple applies to EBITDA after \
stock compensation.{_build(spec)}"""
    record = _RECORD % (keys[0], "FY2025 figure [f:ID] over revenue [f:ID].")
    shape = f"""Give each lever for bear, base and bull. A list holds the values of forecast years \
{years}; the model draws a straight line between them. Rates are decimals. Use null for a value \
that no evidence supports. Give one record in "assumption_records" for each of these fields: \
{", ".join(f'"{k}"' for k in keys)}. A record covers all three cases.

Citation hygiene for all text fields and assumption_records: place cited historical/peer/consensus \
figures in sentences with their [f:ID] or [s:ID] tokens, and state your own proposed forecast \
assumptions or exit multiples in a separate sentence without a cite token (so the citation gate \
never mistakes a proposed model input for a misquoted source figure).

Return ONLY a JSON object with exactly these keys ("owner_conflicts" is [] without a conflict). \
The values here show the shape only:
{{"levers": {{{levers}}},
{_TEXTS},
"assumption_records": [{record}]}}"""
    title = f"You are a valuation analyst setting the levers of a 10-year driver DCF for {ticker}."
    return _asked(title, basis, text, shape)


def _parse(text: str) -> dict[str, Any]:
    body = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    start, end = body.find("{"), body.rfind("}")
    try:
        raw: object = json.loads(body[start : end + 1])
    except ValueError as error:
        raise dcf.DcfError("the assumption pass returned no JSON object") from error
    if not isinstance(raw, dict):
        raise dcf.DcfError("the assumption pass returned no JSON object")
    return cast(dict[str, Any], raw)


def _num(value: object, bound: tuple[float, float]) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value) if bound[0] <= float(value) <= bound[1] else None


def _settle(store: KernelStore, text: str) -> tuple[str, list[dict[str, str]]]:
    """Render ``{f:id}`` tokens and return ``(rendered_text, failures)`` without sentences."""
    rendered, failures, _ = artifacts.settled(store, text, require_case=False)
    return rendered, [{k: v for k, v in asdict(f).items() if k != "sentence"} for f in failures]


def _gate(store: KernelStore, text: str) -> list[dict[str, str]]:
    """The gate's failures on rendered text, without the sentence: withheld prose is not stored."""
    failures, _ = artifacts.check(store, text, require_case=False)
    return [{k: v for k, v in asdict(f).items() if k != "sentence"} for f in failures]


def _key(field: str, names: list[str]) -> str | None:
    if field in _FIELD:
        return _FIELD[field]
    part = field.split(".")
    ends = {"near_term_growth": "near", "terminal_growth": "term"}
    if len(part) == 3 and part[0] == "segments" and part[1] in names and part[2] in ends:
        return f"seg:{part[1]}:{ends[part[2]]}"
    return None


def _records(
    store: KernelStore,
    got: Mapping[str, Any],
    keys: Callable[[str], str | None],
    needed: list[str],
    *,
    driver: bool = False,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each valid record keyed by the input or lever it explains (its text gated), and the issues.
    ``keys`` gives that key for a record's field; each field of ``needed`` must have a record.
    A ``driver`` model's reported or calculated anchor must also cite its figure."""
    raw = got.get("assumption_records")
    why: dict[str, dict[str, Any]] = {}
    issues: list[str] = [] if isinstance(raw, list) else ["assumption_records is not a list"]
    fields: list[str] = []
    for item in cast(list[object], raw) if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            issues.append("a record is not an object")
            continue
        rec = cast(dict[str, Any], item)
        name = str(rec.get("field") or "")
        key, bad = keys(name), []
        if key is None:
            bad.append(f"record for unknown field {name!r}")
        elif name in fields:
            bad.append(f"duplicate record for {name}")
        if rec.get("anchor_class") not in CLASSES or rec.get("confidence") not in CONFIDENCE:
            bad.append(f"{name}: anchor_class or confidence is not an allowed value")
        elif rec["anchor_class"] == "judgment" and rec["confidence"] == "high":
            bad.append(f"{name}: a judgment anchor cannot carry high confidence")
        elif (
            driver
            and rec["anchor_class"] in ("reported_fact", "calculation")
            and not re.search(r"\[[fs]:\d+\]|\{f:\d+\}", str(rec.get("anchor")))
        ):
            bad.append(f"{name}: a {rec['anchor_class']} anchor needs the cite of its figure")
        for part, cap in RECORD_TEXT.items():
            text = rec.get(part)
            if not isinstance(text, str) or not text.strip() or len(text) > cap:
                bad.append(f"{name}: {part} is empty or longer than {cap} characters")
        fields.append(name)
        if bad or key is None:
            issues += bad
            continue
        kept = {k: rec[k] for k in ("field", "anchor_class", "confidence")}
        rendered_texts: dict[str, str] = {}
        rec_failed: list[dict[str, str]] = []
        for part in RECORD_TEXT:
            rendered, failed = _settle(store, str(rec[part]).strip())
            rendered_texts[part] = rendered
            rec_failed += failed
        why[key] = kept | ({"withheld": rec_failed} if rec_failed else rendered_texts)
    issues += [f"missing record for {f}" for f in needed if f not in fields]
    return why, issues


def _prose(
    store: KernelStore, got: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, list[dict[str, str]]], list[str]]:
    """The prose that passed the gate, the failures of what was withheld, and the issues."""
    shown: dict[str, str] = {}
    withheld: dict[str, list[dict[str, str]]] = {}
    issues: list[str] = []
    for name, cap in PROSE.items():
        text = got.get(name)
        if not isinstance(text, str) or not text.strip() or len(text) > cap:
            issues.append(f"{name} is empty or longer than {cap} characters")
        else:
            rendered, failed = _settle(store, text.strip())
            if failed:
                withheld[name] = failed
            else:
                shown[name] = rendered
    return shown, withheld, issues


def _sbc_issues(
    store: KernelStore, ticker: str, got: Mapping[str, Any], sbc_pct: float, on: str
) -> list[str]:
    """The issue when the proposed near-term margin is a GAAP margin: it is not clear of the
    reported one, or its anchor cites operating income without stock compensation and the value
    is nearer the GAAP margin than the margin before stock compensation."""
    margin = _num(got.get("near_term_op_margin"), BOUNDS["near_op_margin"])
    reported, _ = dcf.sbc_basis(store, ticker, on)
    if margin is None or reported is None or sbc_pct <= dcf.SBC_MATERIAL:
        return []
    gaap = reported.value
    found = [f for f in facts.get(store, ticker, [OPERATING, SBC]).facts if f.dims == "{}"]
    raw = got.get("assumption_records")
    items = cast(list[object], raw) if isinstance(raw, list) else []
    records = [cast(dict[str, Any], r) for r in items if isinstance(r, dict)]
    anchor = " ".join(
        str(r.get("anchor")) for r in records if r.get("field") == "near_term_op_margin"
    )
    cited = {f.metric_key for f in found if f.cite in anchor}
    on_gaap = OPERATING in cited and SBC not in cited and margin < gaap + sbc_pct / 2
    if not on_gaap and not dcf.charges_sbc_twice(margin, gaap, sbc_pct):
        return []
    return [
        f"near_term_op_margin {margin:.1%} is not clear of the GAAP operating margin {gaap:.1%}, "
        "so stock compensation looks charged twice: propose the margin before stock compensation, "
        "or set a lower margin on purpose with kernel dcf edit"
    ]


def _gaap_issues(store: KernelStore, ticker: str, inputs: Mapping[str, Any], on: str) -> list[str]:
    """The issue when a ``gaap`` run's own stock compensation rate is not the reported one, so a
    margin proposed before stock compensation cannot be put on the run's basis."""
    if inputs.get("margin_basis") != "gaap":
        return []
    _, sbc = dcf.sbc_basis(store, ticker, on)
    rate = float(inputs.get("near_sbc_pct", 0.0))
    if sbc is not None and abs(rate - min(1.0, abs(sbc.value))) <= dcf.SBC_MATERIAL:
        return []
    reported = "no reported rate is on file" if sbc is None else f"reported {abs(sbc.value):.1%}"
    return [
        f"near_sbc_pct {rate:.1%} is not the reported stock compensation rate ({reported}), so a "
        "margin before stock compensation cannot be put on this run's gaap basis: set "
        "near_sbc_pct and terminal_sbc_pct with kernel dcf edit first"
    ]


@dataclass
class _Read:
    """The numbers of an answer, by run input: in range, out of range, and left as they are."""

    changes: dict[str, str] = field(default_factory=dict[str, str])
    refused: dict[str, object] = field(default_factory=dict[str, object])
    unproposed: list[str] = field(default_factory=list[str])

    def take(self, key: str, value: object, bound: tuple[float, float]) -> float | None:
        """Keep a number in range. An explicit null keeps the current value; anything else is
        refused, never clipped."""
        number = _num(value, bound)
        if number is not None:
            self.changes[key] = repr(number)
        elif value is None:
            self.unproposed.append(key)
        else:
            self.refused[key] = value
        return number


_ABSENT = "no value given"  # a field the answer leaves out is refused; a null is a stated gap


def _read_fcff(got: Mapping[str, Any], inputs: Mapping[str, Any], year1: float) -> _Read:
    out = _Read()
    segs = cast(dict[str, dict[str, object]], got.get("segments") or {})
    for s in dcf.segments(inputs):
        for name, part in (("near_term_growth", "near"), ("terminal_growth", "term")):
            out.take(f"seg:{s}:{part}", (segs.get(s) or {}).get(name, _ABSENT), BOUNDS[part])
    out.take("near_op_margin", got.get("near_term_op_margin", _ABSENT), BOUNDS["near_op_margin"])
    for key in (
        "terminal_op_margin",
        "tax_rate",
        "terminal_capex_da",
        "exit_multiple",
        "terminal_growth_g",
    ):
        out.take(key, got.get(key, _ABSENT), BOUNDS[key])
    if inputs.get("margin_basis") == "gaap":
        for key in _MARGINS.keys() & out.changes.keys():
            moved = _moved({**inputs, key: float(out.changes[key])}, -1)
            out.changes[key] = repr(moved[key])
    capex = got.get("capex_pct_revenue", _ABSENT)
    share = _num(capex, BOUNDS["capex_pct_revenue"])
    if share is not None:
        out.changes["capex_y1_m"] = repr(share * year1)
    elif capex is None:
        out.unproposed.append("capex_y1_m")
    else:
        out.refused["capex_pct_revenue"] = capex
    for key, name, allowed in (
        ("terminal_method", "terminal_method", METHODS),
        ("terminal_basis", "exit_basis", BASES),
    ):
        if got.get(name) in allowed:
            out.changes[key] = str(got[name])
        elif got.get(name, _ABSENT) is None:
            out.unproposed.append(key)
        else:
            out.refused[key] = got.get(name, _ABSENT)
    return out


def _read_drivers(got: Mapping[str, Any], engine: str, spec: dcf_drivers.Spec) -> _Read:
    """Each lever of the spec for each case at the anchor years. A list of another length is
    refused whole: its years are not known."""
    out = _Read()
    raw = got.get("levers")
    levers = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    for unknown in sorted(set(levers) - {v.key for v in spec.levers}):
        out.refused[unknown] = levers[unknown]
    for v in spec.levers:
        body = levers.get(v.key)
        cases = cast(dict[str, object], body) if isinstance(body, dict) else {}
        for case in dcf_drivers.CASES:
            key = f"{case}:{v.key}"
            lever = dcf_drivers.lever_of(engine, key)
            assert lever is not None  # the loader holds a spec to its archetype's levers
            bound, value = (lever.low, lever.high), cases.get(case, _ABSENT)
            if not lever.anchors:
                out.take(key, value, bound)
                continue
            years = cast(list[object], value) if isinstance(value, list) else []
            if value is None:
                years = [None] * len(lever.anchors)
            if len(years) != len(lever.anchors):
                out.refused[key] = value
                continue
            for year, at in zip(lever.anchors, years, strict=True):
                out.take(f"{key}:y{year}", at, bound)
    return out


def _conflicts(
    store: KernelStore,
    got: Mapping[str, Any],
    changes: Mapping[str, str],
    inputs: Mapping[str, Any],
    source: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Where the evidence disagrees with a number the owner set: that number, the pass's and its
    reason (gated). A value the pass changed without a stated conflict is one too. The run is
    never moved by it. Also the issues of the conflicts the answer states."""
    held = {k: inputs.get(k, v) for k, v in dcf.owned(source).items()}
    out: dict[str, dict[str, Any]] = {
        k: {"owner": held[k], "proposed": v} for k, v in changes.items() if k in held
    }
    issues: list[str] = []
    raw = got.get("owner_conflicts")
    for item in cast(list[object], raw) if isinstance(raw, list) else []:
        told = cast(dict[str, Any], item) if isinstance(item, dict) else {}
        key, text = str(told.get("input") or ""), told.get("conflict")
        if key not in held:
            issues.append(f"owner conflict for {key!r}, which is not a number the owner set")
            continue
        if not isinstance(text, str) or not text.strip() or len(text) > CONFLICT_TEXT:
            issues.append(f"{key}: conflict is empty or longer than {CONFLICT_TEXT} characters")
            continue
        value = told.get("proposed")
        if key in _MARGINS and spec is None and inputs.get("margin_basis") == "gaap":
            number = _num(value, BOUNDS[key])
            value = None if number is None else _moved({**inputs, key: number}, -1)[key]
        entry = out.setdefault(key, {"owner": held[key], "proposed": value})
        rendered, failed = _settle(store, text.strip())
        entry |= {"withheld": failed} if failed else {"conflict": rendered}
    return out, issues


def _driver_sbc_issues(
    store: KernelStore, ticker: str, preview: Mapping[str, Any], on: str
) -> list[str]:
    """The issue when a driver model's first year before stock compensation is not clear of the
    reported GAAP margin: its cost levers then hold the charge that the ``sbc`` lever makes."""
    rows = cast(list[dict[str, Any]], (preview.get("outputs") or {}).get("rows") or [])
    reported, _ = dcf.sbc_basis(store, ticker, on)
    if not rows or reported is None or not rows[0]["revenue"]:
        return []
    first = rows[0]
    margin = first["non_gaap_operating_income"] / first["revenue"]
    if not dcf.charges_sbc_twice(margin, reported.value, first["sbc"] / first["revenue"]):
        return []
    return [
        f"the operating margin before stock compensation in year 1 is {margin:.1%}, not clear of "
        f"the GAAP operating margin {reported.value:.1%}, so stock compensation looks charged "
        "twice: propose the margin and cost levers before stock compensation"
    ]


def _spec(ticker: str, engine: str, inputs: Mapping[str, Any]) -> dcf_drivers.Spec:
    try:
        spec = dcf_drivers.load_spec(issuers.kernel_ticker(ticker))
        if spec is None:
            raise dcf.DcfError(f"{ticker}: a driver run needs a spec in dcf_specs for this pass")
        dcf_drivers.spec_check(spec, engine, inputs)
    except dcf_drivers.SpecError as error:
        raise dcf.DcfError(str(error)) from error
    return spec


def covers(engine: str) -> bool:
    """Whether the pass can propose the inputs of a run of ``engine``."""
    return engine == "fcff" or engine in dcf_drivers.ENGINES


def _diagnostics(
    store: KernelStore,
    ticker: str,
    engine: str,
    base_row: sqlite3.Row,
    inputs: Mapping[str, Any],
    preview: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    on: str,
) -> tuple[dict[str, Any], list[str]]:
    """Deterministic post-preview diagnostics and the list of open ``REVIEW`` flag keys that
    Pass 2 must either fix or explicitly explain in ``review_reasons``."""
    outputs = cast(dict[str, Any], preview.get("outputs") or {})
    scenarios = cast(dict[str, Any], preview.get("scenarios") or {})
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    quote = store.series(f"price:{issuers.kernel_ticker(ticker)}", end=on, latest_only=True)
    live_price = (
        float(quote[0]["value"])
        if quote and quote[0]["value"] is not None
        else float(inputs.get("price") or 0.0)
    )
    price_cite = f"[s:{quote[0]['id']}]" if quote and quote[0]["value"] is not None else None
    base_val = float(outputs.get("value_per_share") or 0.0)
    prior_val = float(base_row["value"]) if base_row["value"] is not None else None

    def _by_case_round(raw: Any, ndigits: int) -> Any:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return round(float(raw), ndigits)
        if isinstance(raw, dict):
            return {
                k: round(float(v), ndigits)
                for k, v in cast(dict[str, Any], raw).items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        return None

    def _has_review(raw: Any) -> bool:
        if raw == "REVIEW":
            return True
        if isinstance(raw, dict):
            return any(v == "REVIEW" for v in cast(dict[str, Any], raw).values())
        return False

    cc_raw: Any = outputs.get("cross_check_value")
    cc_base_raw: Any = (
        cast(dict[str, Any], cc_raw).get("base") if isinstance(cc_raw, dict) else cc_raw
    )
    cc_base = (
        float(cc_base_raw)
        if isinstance(cc_base_raw, (int, float)) and not isinstance(cc_base_raw, bool)
        else None
    )
    diag: dict[str, Any] = {
        "base_value_per_share": round(base_val, 2),
        "scenarios": {
            k: round(float(cast(float, v["value_per_share"])), 2)
            for k, v in scenarios.items()
            if isinstance(v, dict) and isinstance(v.get("value_per_share"), (int, float))
        },
        "live_price": round(live_price, 2) if live_price else None,
        "live_price_cite": price_cite,
        "upside_vs_live_price": round(base_val / live_price - 1.0, 4) if live_price > 0 else None,
        "prior_run_cite": f"[s:{base_row['id']}]",
        "prior_value_per_share": round(prior_val, 2) if prior_val else None,
        "change_vs_prior": round(base_val / prior_val - 1.0, 4)
        if prior_val and prior_val > 0
        else None,
        "wacc": round(float(outputs["wacc"]), 4)
        if isinstance(outputs.get("wacc"), (int, float))
        else None,
        "cost_of_equity": round(float(outputs["cost_of_equity"]), 4)
        if isinstance(outputs.get("cost_of_equity"), (int, float))
        else None,
        "cross_check_value": round(cc_base, 2) if cc_base is not None else None,
        "cross_check_value_by_case": _by_case_round(cc_raw, 2),
        "terminal_checks": {
            "implied_g": _by_case_round(outputs.get("implied_g"), 4),
            "implied_g_check": outputs.get("implied_g_check"),
            "fade_low": _by_case_round(outputs.get("fade_low"), 2),
            "fade_high": _by_case_round(outputs.get("fade_high"), 2),
            "fade_check": outputs.get("fade_check"),
            "risk_free_rate": inputs.get("risk_free_rate"),
            "long_run_g": inputs.get("long_run_g"),
        },
    }
    if isinstance(outputs.get("exit"), dict):
        diag["exit_by_case"] = {
            case: {
                h: {
                    "exit_multiple": e.get("exit_multiple"),
                    "implied_g": round(float(cast(float, e["implied_g"])), 4)
                    if isinstance(e.get("implied_g"), (int, float))
                    else None,
                    "exit_ev_ufcf": round(float(cast(float, e["exit_ev_ufcf"])), 2)
                    if isinstance(e.get("exit_ev_ufcf"), (int, float))
                    else None,
                    "irr": round(float(cast(float, e["irr"])), 4)
                    if isinstance(e.get("irr"), (int, float))
                    else None,
                }
                for h, e in cast(dict[str, Any], horizons).items()
                if isinstance(e, dict)
            }
            for case, horizons in cast(dict[str, Any], outputs["exit"]).items()
            if isinstance(horizons, dict)
        }
    review_flags: list[str] = []
    if _has_review(outputs.get("implied_g_check")):
        review_flags.append("implied_g")
    if _has_review(outputs.get("fade_check")):
        review_flags.append("fade_check")
    if cc_base is not None and base_val > 0 and abs(cc_base / base_val - 1.0) > 0.15:
        diag["cross_check_gap"] = round(cc_base / base_val - 1.0, 4)
        review_flags.append("cross_check_gap")
    if isinstance(outputs.get("exit"), dict):
        ex = cast(dict[str, Any], outputs["exit"])
        base_h10 = cast(dict[str, Any], cast(dict[str, Any], ex.get("base") or {}).get("10") or {})
        bear_h10 = cast(dict[str, Any], cast(dict[str, Any], ex.get("bear") or {}).get("10") or {})
        base_g10: Any = base_h10.get("implied_g")
        bear_g10: Any = bear_h10.get("implied_g")
        if (
            isinstance(base_g10, (int, float))
            and isinstance(bear_g10, (int, float))
            and bear_g10 > base_g10 + 0.002
        ):
            review_flags.append("bear_implied_g_above_base")

    # Y1-Y10 base cash floor check (catches negative cash balances needing funding explanation)
    cash_vals = [
        (int(r["year"]), float(r["cash"]))
        for r in rows
        if isinstance(r.get("cash"), (int, float)) and isinstance(r.get("year"), (int, float))
    ]
    if cash_vals:
        min_yr, min_cash = min(cash_vals, key=lambda pair: pair[1])
        diag["base_min_cash"] = {"year": min_yr, "cash_m": round(min_cash, 1)}
        if min_cash < 0:
            review_flags.append("negative_cash_floor")

    # Non-monotonic 4-anchor lever paths across Bear/Base/Bull (catches V-shaped typos)
    if spec is not None:
        v_shaped: list[dict[str, Any]] = []
        for v in spec.levers:
            for case in dcf_drivers.CASES:
                vals = [inputs.get(f"{case}:{v.key}:y{y}") for y in dcf_archetypes.ANCHORS]
                if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in vals):
                    continue
                nums = [float(cast(float, x)) for x in vals]
                thresh = 15.0 if v.unit == "days" else (0.05 - 1e-9 if v.unit == "pct" else 0.0)
                if thresh <= 0:
                    continue
                for idx in range(len(nums) - 2):
                    d1, d2 = nums[idx + 1] - nums[idx], nums[idx + 2] - nums[idx + 1]
                    if d1 * d2 < 0 and abs(d1) >= thresh and abs(d2) >= thresh:
                        v_shaped.append(
                            {
                                "case": case,
                                "lever": v.key,
                                "anchors": [round(n, 4) for n in nums],
                            }
                        )
                        break
        if v_shaped:
            diag["non_monotonic_levers"] = v_shaped
            review_flags.append("non_monotonic_lever")

    # W4 working-capital sanity flags (single source of truth in dcf_check)
    try:
        wc_flags = [
            str(f) for f in dcf_check.working_capital_findings(engine, inputs, outputs, preview)
        ]
        if wc_flags:
            diag["wc_flags"] = wc_flags
            review_flags.append("wc_sanity")
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    # Dollar sensitivities (largest judgment first, deduplicated) + Rf +100bps + credit ramp
    try:
        ranked = dcf_readiness.judgments(engine, inputs)
        deduped: list[dict[str, Any]] = []
        seen_effects: set[float] = set()
        for j in ranked:
            eff = round(j.effect, 2)
            if eff in seen_effects:
                continue
            seen_effects.add(eff)
            deduped.append({"key": j.key, "label": j.label, "effect_per_share": eff})
            if len(deduped) >= 5:
                break
        diag["largest_judgments_per_share"] = deduped
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    try:
        if isinstance(inputs.get("risk_free_rate"), (int, float)):
            bumped = dict(inputs)
            bumped["risk_free_rate"] = float(inputs["risk_free_rate"]) + 0.01
            bumped_val = dcf.value_of(engine, bumped)
            if isinstance(bumped_val, (int, float)) and base_val > 0:
                diag["risk_free_plus_100bps_effect_per_share"] = round(
                    float(bumped_val) - base_val, 2
                )
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    try:
        if inputs.get("overlay") and inputs.get("open:credit_book_m"):
            y1_share = float(dcf_archetypes.yearly(inputs, "credit_funded_share", 1))
            varies = any(
                abs(float(dcf_archetypes.yearly(inputs, "credit_funded_share", y)) - y1_share)
                > 1e-4
                for y in range(2, dcf_archetypes.YEARS + 1)
            )
            if varies:
                flat_funded = {
                    k: v
                    for k, v in inputs.items()
                    if k != "credit_funded_share" and not k.startswith("credit_funded_share:")
                }
                flat_funded["credit_funded_share"] = y1_share
                flat_val = dcf.value_of(engine, flat_funded)
                if isinstance(flat_val, (int, float)) and base_val > 0:
                    diag["credit_funded_share_flat_y1_effect_per_share"] = round(
                        float(flat_val) - base_val, 2
                    )
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        pass

    # Current EV/EBITDA (Y1/Y2) and implied exit P/E (Y5/Y10) for comps context
    if rows and live_price > 0:
        shares_m = float(inputs.get("shares_m") or inputs.get("diluted_shares_m") or 0.0)
        debt_m = float(inputs.get("total_debt_m") or inputs.get("debt_m") or 0.0)
        net_debt_m = debt_m - float(inputs.get("cash_m") or 0.0)
        if shares_m > 0:
            ev_m = live_price * shares_m + net_debt_m
            ev_ebitda: dict[str, float] = {}
            for idx, lbl in ((0, "y1"), (1, "y2")):
                if idx < len(rows):
                    ebitda_val = rows[idx].get("ebitda_post_sbc") or rows[idx].get("ebitda")
                    if isinstance(ebitda_val, (int, float)) and float(ebitda_val) > 0:
                        ev_ebitda[lbl] = round(ev_m / float(ebitda_val), 2)
            if ev_ebitda:
                diag["current_ev_ebitda"] = ev_ebitda
    if isinstance(diag.get("exit_by_case"), dict) and rows:
        base_exit = cast(
            dict[str, Any], cast(dict[str, Any], diag["exit_by_case"]).get("base") or {}
        )
        raw_base_exit = cast(
            dict[str, Any],
            cast(dict[str, Any], outputs.get("exit") or {}).get("base") or {},
        )
        for h_key, row_idx in (("5", 4), ("10", 9)):
            if h_key in base_exit and row_idx < len(rows):
                ex_eq = cast(dict[str, Any], raw_base_exit.get(h_key) or {}).get("exit_equity_m")
                ni = rows[row_idx].get("net_income")
                if (
                    isinstance(ex_eq, (int, float))
                    and isinstance(ni, (int, float))
                    and float(ni) > 0
                ):
                    cast(dict[str, Any], base_exit[h_key])["implied_exit_pe"] = round(
                        float(ex_eq) / float(ni), 2
                    )

    # Model Y1/Y2 vs consensus revenue & EPS
    if rows and "fiscal_year_end" in inputs:
        first_end = dt.date.fromordinal(int(inputs["fiscal_year_end"]))
        try:
            est_rows = dcf_readiness.estimates(store, ticker, first_end, on)
        except (KeyError, ValueError, TypeError, dcf.DcfError):
            est_rows = []
        comp: list[dict[str, Any]] = []
        for e in est_rows:
            if e.year > len(rows):
                continue
            r = rows[e.year - 1]
            if e.measure == "revenue":
                pairs: list[tuple[str, Any]] = [("revenue", r.get("revenue"))]
            else:
                pairs = []
                if isinstance(r.get("non_gaap_eps"), (int, float)):
                    pairs.append(("non_gaap_eps", r.get("non_gaap_eps")))
                if isinstance(r.get("eps"), (int, float)):
                    pairs.append(("gaap_eps", r.get("eps")))
            for label, model_val in pairs:
                if isinstance(model_val, (int, float)) and e.value:
                    gap = (
                        round((float(model_val) - e.value) / abs(e.value), 4)
                        if e.value != 0
                        else None
                    )
                    comp.append(
                        {
                            "year": e.year,
                            "measure": label,
                            "model": round(float(model_val), 2),
                            "consensus": round(e.value, 2),
                            "gap_pct": gap,
                            "cite": f"[s:{e.row['id']}]",
                        }
                    )
        if comp:
            diag["consensus_vs_model"] = comp

        # Implied Q4 check (exact fiscal Q3 and prior-year Q4, same currency)
        try:
            hist = dcf_history.model_history(
                store, ticker, engine, inputs, on=on, spec=spec, outputs=outputs
            )
            hist_ccy = str(hist.get("currency") or "").upper()
            by_k: dict[str, dict[str, Any]] = {
                row["key"]: cast(dict[str, Any], row["cells"]) for row in hist.get("rows") or ()
            }
            iq4_rev: Any = cast(
                dict[str, Any], by_k.get("revenue", {}).get("implied_q4") or {}
            ).get("value")
            iq4_ebit: Any = cast(dict[str, Any], by_k.get("ebit", {}).get("implied_q4") or {}).get(
                "value"
            )
            iq4_m: Any = cast(
                dict[str, Any], by_k.get("ebit_margin", {}).get("implied_q4") or {}
            ).get("value")
            if isinstance(iq4_rev, (int, float)) and isinstance(iq4_ebit, (int, float)):

                def _same_ccy(ccy: str | None) -> bool:
                    return not hist_ccy or not ccy or ccy.upper() == hist_ccy

                def _in_window(end_str: str, lo_days: int, hi_days: int) -> bool:
                    delta = (first_end - dt.date.fromisoformat(end_str[:10])).days
                    return lo_days <= delta <= hi_days

                q_revs = sorted(
                    (
                        f
                        for f in facts.get(store, ticker, ["fin:revenue"]).facts
                        if f.dims == "{}"
                        and f.period_end <= on
                        and f.period_type
                        and f.period_type.startswith("Q")
                        and f.value is not None
                        and _same_ccy(f.currency)
                    ),
                    key=lambda f: f.period_end,
                )
                q_ebits = sorted(
                    (
                        f
                        for f in facts.get(store, ticker, ["fin:operating_income"]).facts
                        if f.dims == "{}"
                        and f.period_end <= on
                        and f.period_type
                        and f.period_type.startswith("Q")
                        and f.value is not None
                        and _same_ccy(f.currency)
                    ),
                    key=lambda f: f.period_end,
                )
                iq4_info: dict[str, Any] = {
                    "implied_q4_revenue_m": round(float(iq4_rev), 1),
                    "implied_q4_ebit_m": round(float(iq4_ebit), 1),
                    "implied_q4_ebit_margin": round(float(iq4_m), 4)
                    if isinstance(iq4_m, (int, float))
                    else None,
                }
                q4_flagged = False
                q3_ebits = [
                    f
                    for f in q_ebits
                    if f.period_type == "Q3" and _in_window(f.period_end, 60, 125)
                ]
                q3_revs = [
                    f for f in q_revs if f.period_type == "Q3" and _in_window(f.period_end, 60, 125)
                ]
                if q3_ebits:
                    q3_ebit_m = float(q3_ebits[-1].value or 0.0) / 1e6
                    iq4_info["q3_ebit_m"] = round(q3_ebit_m, 1)
                    iq4_info["q3_ebit_cite"] = q3_ebits[-1].cite
                    if q3_ebit_m > 0:
                        qoq = float(iq4_ebit) / q3_ebit_m - 1.0
                        iq4_info["qoq_ebit_change_vs_q3"] = round(qoq, 4)
                        if abs(qoq) > 0.25:
                            q4_flagged = True
                    elif float(iq4_ebit) > 0:
                        q4_flagged = True
                if q3_revs:
                    iq4_info["q3_revenue_m"] = round(float(q3_revs[-1].value or 0.0) / 1e6, 1)
                q4_prior = [
                    f
                    for f in q_ebits
                    if f.period_type == "Q4" and _in_window(f.period_end, 330, 400)
                ]
                if q4_prior:
                    p_ebit_m = float(q4_prior[-1].value or 0.0) / 1e6
                    iq4_info["prior_q4_ebit_m"] = round(p_ebit_m, 1)
                    iq4_info["prior_q4_ebit_cite"] = q4_prior[-1].cite
                    if p_ebit_m > 0:
                        yoy = float(iq4_ebit) / p_ebit_m - 1.0
                        iq4_info["yoy_ebit_change_vs_prior_q4"] = round(yoy, 4)
                        if abs(yoy) > 0.30:
                            q4_flagged = True
                    elif float(iq4_ebit) > 0:
                        q4_flagged = True
                if q4_flagged:
                    review_flags.append("implied_q4")
                diag["implied_q4"] = iq4_info
        except (KeyError, ValueError, TypeError, dcf.DcfError):
            pass

    return diag, review_flags


def _review_prompt(
    ticker: str,
    first_prompt: str,
    pass1_got: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
    review_flags: Sequence[str],
) -> str:
    """Pass 2 prompt: inspect computed preview diagnostics, optionally apply ONE consistency
    revision (never solving backward to market price), and write final prose, records, and
    keyed ``review_reasons``."""
    flags_line = ", ".join(f'"{k}"' for k in review_flags) if review_flags else "none"
    return (
        f"You are completing Pass 2 (post-preview audit and final narrative) of the DCF assumption "
        f"pass for {ticker}.\n\n"
        "Rules for Pass 2:\n"
        "- The computed diagnostics below were calculated by Python from your Pass 1 levers.\n"
        "- Do NOT solve backward to market price or to the prior DCF value. Treat fade_range as a "
        "diagnostic check, never a mandatory target.\n"
        "- You may revise levers ONLY to fix a factual or internal-consistency defect (for example: "
        "a V-shaped typo in non_monotonic_levers, bear implied_g exceeding base implied_g, "
        "an unfinanced negative cash balance in base_min_cash, an unintended implied Q4 jump, "
        "or an exit multiple that implies perpetual growth well above long-run economics without "
        "a business reason). If you revise any lever, explain the exact consistency reason in "
        '"revision_reason"; otherwise set "revision_reason" to null and return Pass 1 levers unchanged.\n'
        '- Lead "narrative" and "reasoning" with the largest value driver from '
        "largest_judgments_per_share, compare exit_multiple dollar sensitivity directly against "
        "total upside to live price (never claim upside does not rely on the exit multiple when "
        "exit_multiple sensitivity exceeds upside), state the direction of the bridge vs the prior "
        "DCF run (cite its [s:ID]), and mention the discount rate regime.\n"
        '- In "consensus_comparison", cover BOTH revenue AND earnings (EPS) using the consensus '
        "[s:ID] cites in the evidence, state whether the model sits above or below each, and label "
        "model EPS accurately (never call non_gaap_eps GAAP EPS; explicitly check whether any Y1 "
        "non-GAAP EPS gap above or below consensus comes from SBC/amortization/one-off add-backs "
        "vs operating differences).\n"
        "- In the exit_multiple record and reasoning, note how diagnostics current_ev_ebitda and "
        "exit_by_case.base implied_exit_pe qualitatively relate the EV/EBITDA exit multiple to "
        "peer forward P/Es, and mention any material shared-lever sensitivity "
        "(risk_free_plus_100bps_effect_per_share or credit_funded_share_flat_y1_effect_per_share) "
        "when present in diagnostics.\n"
        '- Every open review flag must have a concise business explanation in "review_reasons" '
        f"(required keys if still triggered: {flags_line}).\n"
        '- HARD LENGTH CAPS (enforced by save gate): "narrative" <= 3500 chars, "reasoning" <= '
        '3500 chars (hard cap 4000), "consensus_comparison" <= 2500 chars, each record "anchor" '
        '<= 650 chars (hard cap 800), "counter_argument" <= 500 chars, "observable" <= 350 chars.\n'
        "- CITATION HYGIENE (enforced by save gate): Code attaches the computed diagnostics table "
        "automatically beside your prose. Place cited historical/peer/consensus figures in sentences "
        "with their exact [f:ID] or [s:ID] tokens, and NEVER put unsaved preview numbers, proposed "
        "model inputs, or [derived] ratios in the same sentence as an unrelated cite token — describe "
        "preview/derived findings qualitatively by direction, rank, and business cause so every "
        "field passes the citation gate with zero withheld text.\n\n"
        f"<pass1_proposal>\n{json.dumps(pass1_got, indent=1)}\n</pass1_proposal>\n\n"
        f"<computed_diagnostics>\n{json.dumps(diagnostics, indent=1)}\n</computed_diagnostics>\n\n"
        "Return ONLY one JSON object with the same keys as Pass 1 plus:\n"
        '  "revision_reason": null or "short explanation of any lever consistency fix",\n'
        '  "review_reasons": {"<flag_key>": "business explanation citing [f:ID]/[s:ID] where needed"}\n\n'
        f"Reference Pass 1 context:\n{first_prompt}"
    )


def _review_issues(
    store: KernelStore,
    got: Mapping[str, Any],
    review_flags: Sequence[str],
    *,
    revised_levers: Sequence[str] = (),
) -> tuple[dict[str, str], str | None, list[str]]:
    """Gate ``review_reasons`` for open ``REVIEW`` flags and gate ``revision_reason`` when
    Pass 2 revised levers (returning rendered ``revision_reason`` when present and valid)."""
    open_set = set(review_flags)
    raw = got.get("review_reasons")
    kept: dict[str, str] = {}
    issues: list[str] = []
    if isinstance(raw, dict):
        for k, v in cast(dict[str, Any], raw).items():
            key = str(k)
            if key not in open_set:
                continue
            if not isinstance(v, str) or not v.strip() or len(v.strip()) > CONFLICT_TEXT:
                issues.append(
                    f"review_reasons.{key} is empty or longer than {CONFLICT_TEXT} characters"
                )
                continue
            text = v.strip()
            rendered, failed = _settle(store, text)
            if failed:
                first_f = failed[0]
                detail_s = f" ({first_f['detail']})" if first_f.get("detail") else ""
                issues.append(
                    f"review_reasons.{key} failed gate: {first_f['reason']} on "
                    f"{first_f['figure']!r}{detail_s}"
                )
            else:
                kept[key] = rendered
    for flag in review_flags:
        if flag not in kept:
            issues.append(f"missing review_reasons explanation for REVIEW flag {flag!r}")
    rendered_rev: str | None = None
    rev_reason = got.get("revision_reason")
    if revised_levers:
        if not isinstance(rev_reason, str) or not rev_reason.strip():
            issues.append(
                f"Pass 2 revised levers {list(revised_levers)} without a non-empty revision_reason"
            )
        elif len(rev_reason.strip()) > CONFLICT_TEXT:
            issues.append(f"revision_reason is longer than {CONFLICT_TEXT} characters")
        else:
            rev_text, failed_rev = _settle(store, rev_reason.strip())
            if failed_rev:
                first_f = failed_rev[0]
                issues.append(
                    f"revision_reason failed gate: {first_f['reason']} on {first_f['figure']!r}"
                )
            else:
                rendered_rev = rev_text
    elif isinstance(rev_reason, str) and rev_reason.strip():
        rev_text, failed_rev = _settle(store, rev_reason.strip())
        if not failed_rev:
            rendered_rev = rev_text
    return kept, rendered_rev, issues


def _failing_record_fields(
    record_issues: Sequence[str],
    withheld_records: Mapping[str, list[dict[str, str]]],
) -> set[str]:
    return {
        line.split(":", 1)[0].strip()
        for line in record_issues
        if ":" in line and not line.startswith(("review_reasons.", "revision_reason", "Pass 2 "))
    } | set(withheld_records)


def _repair_prompt(
    ticker: str,
    got: Mapping[str, Any],
    prose_issues: Sequence[str],
    record_issues: Sequence[str],
    withheld: Mapping[str, list[dict[str, str]]],
    withheld_records: Mapping[str, list[dict[str, str]]] | None = None,
    diagnostics: Mapping[str, Any] | None = None,
) -> str:
    """One targeted text-only repair pass for char-cap or citation-gate failures without
    altering any numeric lever values."""
    w_recs = dict(withheld_records or {})
    failing_fields = _failing_record_fields(record_issues, w_recs)
    raw_recs = got.get("assumption_records")
    recs: list[dict[str, Any]] = []
    if isinstance(raw_recs, list):
        for item in cast(list[object], raw_recs):
            if isinstance(item, dict):
                rec = cast(dict[str, Any], item)
                if str(rec.get("field") or "") in failing_fields:
                    recs.append(rec)
    payload: dict[str, Any] = {
        "narrative": got.get("narrative"),
        "reasoning": got.get("reasoning"),
        "consensus_comparison": got.get("consensus_comparison"),
        "review_reasons": got.get("review_reasons"),
        "revision_reason": got.get("revision_reason"),
        "failing_records": recs,
    }
    diag_block = (
        f"<final_diagnostics>\n{json.dumps(dict(diagnostics), indent=1)}\n</final_diagnostics>\n\n"
        if diagnostics
        else ""
    )
    return (
        f"Your Pass 2 DCF proposal text for {ticker} failed deterministic save-gate checks. "
        "Repair ONLY the failing prose, review_reasons, revision_reason, or record text below so "
        "every field passes the gate with zero withheld text. Do NOT alter any model levers, "
        "anchor_class, or confidence values.\n\n"
        "Hard character limits:\n"
        "- narrative <= 3500 chars\n"
        "- reasoning <= 3500 chars (hard cap 4000)\n"
        "- consensus_comparison <= 2500 chars\n"
        "- each review_reason and revision_reason <= 600 chars\n"
        "- each record anchor <= 650 chars (hard cap 800), counter_argument <= 500, observable <= 350\n\n"
        "Citation rule: every digit in a sentence that contains [f:ID] or [s:ID] must match that "
        "cited stored row. Move proposed model assumptions/multiples into a separate sentence "
        "without cite tokens, or state preview/[derived] figures in qualitative directional terms "
        "to eliminate figure_not_in_cited_source.\n\n"
        f"{diag_block}"
        f"<failures>\n{json.dumps({'prose_issues': list(prose_issues), 'record_issues': list(record_issues), 'withheld': dict(withheld), 'withheld_records': w_recs}, indent=1)}\n</failures>\n\n"
        f"<current_fields>\n{json.dumps(payload, indent=1)}\n</current_fields>\n\n"
        "Return ONLY one JSON object with keys: narrative, reasoning, consensus_comparison, "
        "review_reasons, revision_reason, and repaired_records (list of repaired record dicts for "
        "the failing fields only)."
    )


def _merge_repairs(
    base_got: Mapping[str, Any],
    repaired: Mapping[str, Any],
    *,
    failing_prose: set[str],
    failing_records: set[str],
    failing_review_keys: set[str],
    repair_revision_reason: bool,
) -> dict[str, Any]:
    """Merge ONLY allowlisted text keys for fields that actually failed; never overwrite passing
    prose or alter record metadata (``field``, ``anchor_class``, ``confidence``)."""
    merged = dict(base_got)
    for k in failing_prose:
        val = repaired.get(k)
        if isinstance(val, str) and val.strip():
            merged[k] = val
    if failing_review_keys and isinstance(repaired.get("review_reasons"), dict):
        old_rr = (
            dict(cast(dict[str, Any], base_got["review_reasons"]))
            if isinstance(base_got.get("review_reasons"), dict)
            else {}
        )
        for k in failing_review_keys:
            val = cast(dict[str, Any], repaired["review_reasons"]).get(k)
            if isinstance(val, str) and val.strip():
                old_rr[k] = val
        merged["review_reasons"] = old_rr
    if repair_revision_reason:
        val = repaired.get("revision_reason")
        if isinstance(val, str) and val.strip():
            merged["revision_reason"] = val
    fixed_recs = repaired.get("repaired_records")
    if (
        failing_records
        and isinstance(fixed_recs, list)
        and isinstance(base_got.get("assumption_records"), list)
    ):
        by_field: dict[str, dict[str, Any]] = {}
        for item in cast(list[object], fixed_recs):
            if isinstance(item, dict):
                rec = cast(dict[str, Any], item)
                fld = str(rec.get("field") or "")
                if fld in failing_records:
                    by_field[fld] = rec
        updated: list[object] = []
        for item in cast(list[object], base_got["assumption_records"]):
            if isinstance(item, dict):
                rec = dict(cast(dict[str, Any], item))
                fld = str(rec.get("field") or "")
                if fld in by_field:
                    for text_key in RECORD_TEXT:
                        new_text = by_field[fld].get(text_key)
                        if isinstance(new_text, str) and new_text.strip():
                            rec[text_key] = new_text
                updated.append(rec)
            else:
                updated.append(item)
        merged["assumption_records"] = updated
    return merged


def _gate_text(
    store: KernelStore,
    ticker: str,
    got: Mapping[str, Any],
    inputs: Mapping[str, Any],
    changes: Mapping[str, str],
    preview: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    review_flags: Sequence[str],
    on: str,
    *,
    is_review: bool,
    revised_levers: Sequence[str] = (),
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, list[dict[str, str]]],
    dict[str, str],
    str | None,
    list[str],
    list[str],
]:
    issues: list[str] = []
    review_reasons: dict[str, str] = {}
    rendered_rev: str | None = None
    if is_review:
        review_reasons, rendered_rev, rev_issues = _review_issues(
            store, got, review_flags, revised_levers=revised_levers
        )
        issues += rev_issues
    if spec is None:
        names = dcf.segments(inputs)
        method = str(changes.get("terminal_method", inputs.get("terminal_method")))
        terminal = "exit_multiple" if method == "Exit multiple" else "terminal_growth_g"
        needed = [f"segments.{s}.near_term_growth" for s in names]
        needed += ["near_term_op_margin", "terminal_op_margin", terminal]
        why, wrong = _records(store, got, lambda name: _key(name, names), needed)
        issues += wrong
        issues += _sbc_issues(store, ticker, got, float(inputs.get("near_sbc_pct", 0.0)), on)
        issues += _gaap_issues(store, ticker, inputs, on)
    else:
        levers = [v.key for v in spec.levers]
        why, wrong = _records(store, got, {k: k for k in levers}.get, levers, driver=True)
        issues += wrong + _driver_sbc_issues(store, ticker, preview, on)
    shown, withheld, prose_issues = _prose(store, got)
    return why, shown, withheld, review_reasons, rendered_rev, prose_issues, issues


def _quote_for_sync(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], on: str
) -> tuple[str | None, str | None, str | None]:
    """Latest quote price, cite, and reason when currency matches the model's trading currency."""
    quote = store.series(f"price:{issuers.kernel_ticker(ticker)}", end=on, latest_only=True)
    if not quote or quote[0]["value"] is None:
        return None, None, None
    row = quote[0]
    q_ccy = str(row["currency"] or "").strip()
    m_ccy = str(inputs.get("currency") or issuers.currency(ticker) or "").strip()
    # Case-sensitive check rejects minor-unit mismatches like GBp vs GBP
    if q_ccy and m_ccy and q_ccy != m_ccy:
        return None, None, None
    latest_price = float(row["value"])
    if inputs.get("price") == latest_price:
        return None, None, None
    cite = f"[s:{row['id']}]"
    return repr(latest_price), cite, f"Market close on {row['observed_on']} {cite}."


def propose(
    store: KernelStore,
    ticker: str,
    *,
    on: str,
    complete: Callable[[str], llm.Completion] = llm.complete,
    review: bool = False,
) -> dict[str, Any]:
    """Propose ``--set`` edits with records, gated prose, conflicts, and a valued preview.
    When ``review=True``, runs a 2-pass blind-levers -> computed-diagnostics -> review pass
    plus a 1-shot text-only gate-repair pass whenever any prose or record text is withheld."""
    base = dcf.latest(store, ticker)
    if base is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    engine = str(detail["engine"])
    if not covers(engine):
        raise dcf.DcfError(f"{ticker}: the assumption pass covers FCFF and driver runs only")
    inputs = cast(dict[str, Any], detail["inputs"])
    source = cast(dict[str, Any], detail.get("source") or {})
    spec = None if engine == "fcff" else _spec(ticker, engine, inputs)
    text = context(
        store,
        ticker,
        inputs,
        on=on,
        spec=spec,
        source=source,
        engine=engine,
        hide_price=review,
    )
    if spec is None:
        asked = prompt(ticker, text, dcf.segments(inputs))
    else:
        asked = driver_prompt(ticker, text, engine, spec)
    try:
        outcome: llm.Completion | llm.LLMError = complete(asked)
    except llm.LLMError as error:
        outcome = error
    llm.record(store, outcome, ticker=ticker, purpose=PURPOSE, prompt=asked)
    if isinstance(outcome, llm.LLMError):
        raise dcf.DcfError(f"assumption pass failed: {outcome.reason}")
    got = _parse(outcome.text)
    pass_provenance: dict[str, dict[str, str]] = {
        "pass1": {
            "model": outcome.model,
            "prompt_sha256": hashlib.sha256(asked.encode()).hexdigest(),
        }
    }

    held_owner = dcf.owned(source)
    synced_changes: dict[str, str] = {}
    sync_reasons: dict[str, str] = {}
    sync_price_cite: str | None = None
    if review:
        if "price" not in held_owner:
            sync_price, sync_price_cite, price_reason = _quote_for_sync(store, ticker, inputs, on)
            if sync_price and price_reason:
                synced_changes["price"] = sync_price
                sync_reasons["price"] = price_reason
        on_ord = dt.date.fromisoformat(on).toordinal()
        bal_ord = inputs.get("balance_date")
        fye_ord = inputs.get("fiscal_year_end")
        val_ord = inputs.get("valuation_date")
        if (
            isinstance(val_ord, (int, float))
            and "valuation_date" not in held_owner
            and isinstance(bal_ord, (int, float))
            and isinstance(fye_ord, (int, float))
            and int(bal_ord) <= on_ord <= int(fye_ord)
            and int(val_ord) < on_ord
        ):
            synced_changes["valuation_date"] = repr(on_ord)
            sync_reasons["valuation_date"] = f"Review date {on}."

    def _evaluate(
        candidate: Mapping[str, Any],
    ) -> tuple[
        _Read,
        dict[str, str],
        dict[str, dict[str, Any]],
        list[str],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
    ]:
        if spec is None:
            rd = _read_fcff(candidate, inputs, float(detail["outputs"]["rows"][0]["revenue"]))
        else:
            rd = _read_drivers(candidate, engine, spec)
        moved = {k: v for k, v in rd.changes.items() if str(inputs.get(k)) != v}
        confs, iss = _conflicts(store, candidate, moved, inputs, source, spec)
        chgs = {k: v for k, v in moved.items() if k not in confs}
        preview_chgs = {**synced_changes, **chgs}
        chk: dict[str, Any] = {}
        prv: dict[str, Any] = {}
        try:
            prv = cast(
                dict[str, Any],
                dcf.edit(
                    store, ticker, preview_chgs, on=on, preview=True, note={"assumption_pass": {}}
                ),
            )
            val: dict[str, Any] = {
                k: v["value_per_share"] for k, v in prv["scenarios"].items() if isinstance(v, dict)
            }
            chk = cast(dict[str, Any], prv["source"])
        except dcf.DcfError as error:
            val = {"error": str(error)}
        return rd, chgs, confs, iss, prv, val, chk

    read, changes, conflicts, issues, preview, valued, checks = _evaluate(got)
    audit: dict[str, Any] = {}
    diagnostics: dict[str, Any] = {}
    review_flags: list[str] = []
    revised_keys: list[str] = []
    if review:
        if not preview or "error" in valued:
            issues.append(
                f"Pass 1 preview failed; review pass did not run: {valued.get('error', 'unknown')}"
            )
        else:
            preview_inputs = cast(dict[str, Any], preview["inputs"])
            diagnostics, review_flags = _diagnostics(
                store, ticker, engine, base, preview_inputs, preview, spec, on
            )
            pass2_prompt = _review_prompt(ticker, asked, got, diagnostics, review_flags)
            try:
                outcome2: llm.Completion | llm.LLMError = complete(pass2_prompt)
            except llm.LLMError as error:
                outcome2 = error
            llm.record(
                store, outcome2, ticker=ticker, purpose=f"{PURPOSE}_review", prompt=pass2_prompt
            )
            if isinstance(outcome2, llm.LLMError):
                raise dcf.DcfError(f"assumption review pass failed: {outcome2.reason}")
            pass_provenance["pass2"] = {
                "model": outcome2.model,
                "prompt_sha256": hashlib.sha256(pass2_prompt.encode()).hexdigest(),
            }
            got2 = _parse(outcome2.text)
            before_valued = dict(valued)
            before_changes = dict(changes)
            before_flags = list(review_flags)
            read, changes, conflicts, issues, preview, valued, checks = _evaluate(got2)
            revised_keys = sorted(
                k
                for k in set(before_changes) | set(changes)
                if before_changes.get(k) != changes.get(k)
            )
            if revised_keys and not before_flags:
                issues.append(
                    f"Pass 2 revised levers {revised_keys} without any open consistency flag"
                )
            rev_reason = got2.get("revision_reason")
            audit = {
                "before_preview": before_valued,
                "after_preview": valued,
                "revised_levers": revised_keys,
                "revision_reason": rev_reason.strip() if isinstance(rev_reason, str) else None,
                "passes": pass_provenance,
            }
            if preview and "error" not in valued:
                preview_inputs2 = cast(dict[str, Any], preview["inputs"])
                diagnostics, review_flags = _diagnostics(
                    store, ticker, engine, base, preview_inputs2, preview, spec, on
                )
            else:
                diagnostics = {}
                review_flags = []
                issues.append(f"Pass 2 preview failed: {valued.get('error', 'unknown')}")
            got = got2
            outcome = outcome2

    base_issues = list(issues)
    why, shown, withheld, review_reasons, rendered_rev, prose_issues, text_issues = _gate_text(
        store,
        ticker,
        got,
        inputs,
        changes,
        preview,
        spec,
        review_flags if preview and "error" not in valued else (),
        on,
        is_review=bool(review and audit),
        revised_levers=revised_keys,
    )
    if audit and rendered_rev is not None:
        audit["revision_reason"] = rendered_rev
    # Key withheld_records by response field name (so FCFF records like segments.X.near_term_growth match)
    withheld_records = {
        str(v.get("field") or k): cast(list[dict[str, str]], v["withheld"])
        for k, v in why.items()
        if isinstance(v.get("withheld"), list)
    }
    repairable_text_issues = [
        i
        for i in text_issues
        if not any(
            marker in i
            for marker in (
                "is not clear of the GAAP operating margin",
                "is not the reported stock compensation rate",
                "stock compensation is",
            )
        )
    ]
    if (
        review
        and audit
        and (prose_issues or repairable_text_issues or withheld or withheld_records)
    ):
        failing_prose = set(withheld) | {
            name for name in PROSE if any(issue.startswith(f"{name} ") for issue in prose_issues)
        }
        failing_rec_fields = _failing_record_fields(repairable_text_issues, withheld_records)
        failing_rr_keys = {flag for flag in review_flags if flag not in review_reasons}
        repair_rev = any(
            i.startswith(("revision_reason", "Pass 2 revised levers"))
            for i in repairable_text_issues
        )
        rep_prompt = _repair_prompt(
            ticker,
            got,
            prose_issues,
            repairable_text_issues,
            withheld,
            withheld_records,
            diagnostics=diagnostics,
        )
        try:
            rep_out: llm.Completion | llm.LLMError = complete(rep_prompt)
        except llm.LLMError as error:
            rep_out = error
        llm.record(store, rep_out, ticker=ticker, purpose=f"{PURPOSE}_repair", prompt=rep_prompt)
        if not isinstance(rep_out, llm.LLMError):
            pass_provenance["repair"] = {
                "model": rep_out.model,
                "prompt_sha256": hashlib.sha256(rep_prompt.encode()).hexdigest(),
            }
            try:
                cand = _merge_repairs(
                    got,
                    _parse(rep_out.text),
                    failing_prose=failing_prose,
                    failing_records=failing_rec_fields,
                    failing_review_keys=failing_rr_keys,
                    repair_revision_reason=repair_rev,
                )
                c_why, c_shown, c_withheld, c_rr, c_rev, c_p_iss, c_t_iss = _gate_text(
                    store,
                    ticker,
                    cand,
                    inputs,
                    changes,
                    preview,
                    spec,
                    review_flags if preview and "error" not in valued else (),
                    on,
                    is_review=True,
                    revised_levers=revised_keys,
                )
                c_w_recs = sum(1 for v in c_why.values() if isinstance(v.get("withheld"), list))
                before_score = (
                    len(prose_issues) + len(text_issues) + len(withheld) + len(withheld_records)
                )
                after_score = len(c_p_iss) + len(c_t_iss) + len(c_withheld) + c_w_recs
                if after_score < before_score:
                    got = cand
                    why, shown, withheld, review_reasons, prose_issues, text_issues = (
                        c_why,
                        c_shown,
                        c_withheld,
                        c_rr,
                        c_p_iss,
                        c_t_iss,
                    )
                    if repair_rev:
                        if c_rev is not None:
                            audit["revision_reason"] = c_rev
                        elif isinstance(got.get("revision_reason"), str):
                            audit["revision_reason"] = got["revision_reason"].strip()
            except dcf.DcfError:
                pass
    issues = base_issues + text_issues
    out: dict[str, Any] = {
        "from_run": f"[s:{base['id']}]",
        "changes": changes,
        "why": why,
        "refused": read.refused,
        "unproposed": read.unproposed,
        "conflicts": conflicts,
        "prose": shown,
        "withheld": withheld,
        "record_issues": prose_issues + issues,
        "preview": valued,
        **checks,
        "label": "analyst inference: a model proposal for the owner to review, not saved",
        "model": outcome.model,
        "prompt_sha256": hashlib.sha256(asked.encode()).hexdigest(),
    }
    if synced_changes:
        out["synced_changes"] = synced_changes
    if sync_reasons:
        out["sync_reasons"] = sync_reasons
    if sync_price_cite:
        out["sync_price_cite"] = sync_price_cite
    if diagnostics:
        out["diagnostics"] = diagnostics
    if review_flags:
        out["review_flags"] = review_flags
    if review_reasons:
        out["review_reasons"] = review_reasons
    if audit:
        out["audit"] = audit
    return out


def save(store: KernelStore, ticker: str, proposal: Mapping[str, Any], *, on: str) -> sqlite3.Row:
    """Store a reviewed proposal as a new run of the run it was made from. The run's source
    keeps the prose and the records; the gate runs again on every released text."""
    base = dcf.latest(store, ticker)
    if base is None or proposal.get("from_run") != f"[s:{base['id']}]":
        raise dcf.DcfError(f"{ticker}: the run changed since this proposal; run the pass again")
    if proposal.get("record_issues"):
        raise dcf.DcfError(f"{ticker}: the proposal cannot be saved: {proposal['record_issues']}")
    edits = cast(dict[str, Any], proposal.get("changes") or {})
    if not edits:
        raise dcf.DcfError(f"{ticker}: the proposal changes no input")
    base_detail = json.loads(base["detail_json"])
    base_source = cast(dict[str, Any], base_detail.get("source") or {})
    held = dcf.owned(base_source)
    kept = {str(k): v for k, v in edits.items() if k in held}
    changes = {str(k): str(v) for k, v in edits.items() if k not in held}
    if not changes:
        raise dcf.DcfError(f"{ticker}: the proposal changes only numbers the owner set")
    # Apply the exact synced price/date that were previewed in propose() (never a silent new value)
    synced = cast(dict[str, Any], proposal.get("synced_changes") or {})
    for k, v in synced.items():
        if k not in held and k not in changes:
            changes[str(k)] = str(v)
    prose = cast(dict[str, Any], proposal.get("prose") or {})
    why = cast(dict[str, dict[str, Any]], proposal.get("why") or {})
    conflicts = cast(dict[str, dict[str, Any]], proposal.get("conflicts") or {})
    review_flags = cast(list[str], proposal.get("review_flags") or [])
    review_reasons = cast(dict[str, str], proposal.get("review_reasons") or {})
    missing_flags = [f for f in review_flags if not str(review_reasons.get(f) or "").strip()]
    if missing_flags:
        raise dcf.DcfError(
            f"{ticker}: open REVIEW flags lack explanations: {', '.join(missing_flags)}"
        )
    audit = cast(dict[str, Any], proposal.get("audit") or {})
    rev_reason = audit.get("revision_reason")
    if audit.get("revised_levers") and (not isinstance(rev_reason, str) or not rev_reason.strip()):
        raise dcf.DcfError(f"{ticker}: Pass 2 revised levers without a revision_reason")
    texts = [str(v) for k, v in prose.items() if k in PROSE] + [
        str(r[n]) for r in why.values() for n in RECORD_TEXT if n in r
    ]
    texts += [str(c["conflict"]) for c in conflicts.values() if "conflict" in c]
    texts += [str(v) for v in review_reasons.values()]
    if isinstance(rev_reason, str) and rev_reason.strip():
        texts.append(rev_reason.strip())
    if any(_gate(store, text) for text in texts):
        raise dcf.DcfError(f"{ticker}: a released text no longer passes the gate")
    note: dict[str, Any] = {
        k: proposal.get(k) for k in ("why", "prose", "withheld", "model", "prompt_sha256")
    }
    if proposal.get("diagnostics"):
        note["diagnostics"] = proposal["diagnostics"]
    if review_reasons:
        note["review_reasons"] = review_reasons
    if audit:
        note["audit"] = audit
    note |= {"kept_for_owner": kept} if kept else {}
    note |= {"owner_conflicts": conflicts} if conflicts else {}
    edit_note: dict[str, Any] = {"assumption_pass": note}
    sync_reasons = cast(dict[str, str], proposal.get("sync_reasons") or {})
    if sync_reasons:
        edit_note["reasons"] = dict(sync_reasons)
    if proposal.get("sync_price_cite"):
        edit_note["price_cite"] = str(proposal["sync_price_cite"])
    own = not store.in_transaction
    if own:
        store.begin()
    sp = "dcf_assume_save"
    store.savepoint(sp)
    try:
        row = cast(
            sqlite3.Row,
            dcf.edit(store, ticker, changes, on=on, note=edit_note),
        )
        report = dcf_check.check_run(store, row, on=on)
        if report.blocks:
            raise dcf.DcfError(
                f"{ticker}: blocked by DCF gate: {'; '.join(str(b) for b in report.blocks)}"
            )
    except Exception:
        store.rollback_to(sp)
        if own and store.in_transaction:
            store.rollback()
        raise
    store.release_savepoint(sp)
    if own and store.in_transaction:
        store.commit()
    return row
