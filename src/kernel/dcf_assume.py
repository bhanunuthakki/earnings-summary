"""``dcf_assume``: the LLM assumption pass (legacy ``refresh_dcf_assumptions``).

One membership call through ``kernel.llm`` (or two passes in ``review=True`` mode: blind levers
followed by deterministic diagnostics review) proposes the owner-set drivers from the run's
reported facts and stored consensus. The method is the live skill ``skills/dcf``; the evidence,
the margin basis and the answer's shape are built here, because they follow the engine.

The answer holds the story (``narrative``), the key judgments (``reasoning``), the gap to
consensus (``consensus_comparison``) and one record per driver (anchor class, anchor,
counter-argument, confidence, observable). Each prose piece and record passes ``artifacts.settled``
(with ``issuer_id``) or is withheld with its failures. Any withheld prose, record, or conflict
fails closed and cannot be saved. Only the ``llm_call`` row is stored until the owner saves the
reviewed proposal through the unified atomic gated ``dcf.edit``/``dcf.save`` path.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from typing import Any, cast

from kernel import (
    artifacts,
    commitments,
    dcf,
    dcf_archetypes,
    dcf_diagnostics,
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
        "sga",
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
PROSE = {"narrative": 6_000, "reasoning": 8_000, "consensus_comparison": 3_500}
RECORD_TEXT = {"anchor": 800, "counter_argument": 600, "observable": 400}
CONFLICT_TEXT = 600
REVIEW_TEXT = 1_500  # review_reasons & revision_reason caps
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


def _recent_metric_facts(
    store: KernelStore, ticker: str, key: str, on: str
) -> tuple[list[facts.ResolvedFact], str]:
    """Latest ``HISTORY_YEARS`` fiscal years plus newer quarterly/YTD facts for one metric."""
    found = sorted(
        (f for f in facts.get(store, ticker, [key]).facts if f.dims == "{}"),
        key=lambda f: (f.period_end, f.period_type or ""),
    )
    years = [f for f in found if f.period_type == "FY" and f.value is not None]
    closed = max([_years_before(on, 2), *(f.period_end for f in years)])
    first = _years_before(years[-1].period_end, HISTORY_YEARS) if years else ""
    newer = [
        f for f in found if f.period_type != "FY" and f.value is not None and f.period_end > closed
    ]
    return [f for f in years if f.period_end > first] + newer, closed


def _fmt_fact_val(value: float) -> str:
    return f"{value:,.0f}" if abs(value) >= 1_000 else f"{value:,.4f}".rstrip("0").rstrip(".")


def _reported(store: KernelStore, ticker: str, on: str) -> tuple[list[str], dict[str, str]]:
    """For every ``HISTORY`` metric: its latest fiscal years, then the quarters and year-to-date
    figures after the last one, then the operating margin before stock compensation (the model's
    margin basis) of each period that has all three figures."""
    lines: list[str] = []
    periods: dict[tuple[str, str], dict[str, facts.ResolvedFact]] = {}
    closed: dict[str, str] = {}
    stale_cutoff = _years_before(on, 3)

    def _fmt_line(key: str, f: facts.ResolvedFact) -> str:
        stale = (
            " [STALE — older than 3 years; do not cite as recent]"
            if f.period_end < stale_cutoff
            else ""
        )
        return (
            f"{key} {f.period_type or 'period'} {f.period_end}: "
            f"{f.value:,.0f} {f.unit or ''} {f.cite}{stale}"
        )

    for key in HISTORY:
        shown, closed[key] = _recent_metric_facts(store, ticker, key, on)
        for f in shown:
            periods.setdefault((f.period_end, f.period_type or "period"), {})[key] = f
        lines += [_fmt_line(key, f) for f in shown] or [f"{key}: no reported figure on file"]
    for key in HISTORY_EXTRA:
        shown, _ = _recent_metric_facts(store, ticker, key, on)
        lines += [_fmt_line(key, f) for f in shown]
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
    fiscal year, newest first."""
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
        "or YTD vs prior_YTD; cite single-fact [f:ID] tokens in prose, not [derived] ratios):"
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
            cites = "[derived]" if (unit == "pct" or len(raw_cites) != 1) else raw_cites[0]
            end_str = str(cell.get("end") or "")[:7]
            label_col = (
                f"{col}({end_str})" if col in ("ytd", "prior_ytd", "ltm") and end_str else col
            )
            parts.append(f"{label_col}={fmt} {cites}".strip())
        if parts:
            lines.append(f"history {row['key']} ({row['label']}): " + "; ".join(parts))
    return lines


def _is_stale_prose_gap(key: str) -> bool:
    """Legacy run-specific workbook waiver notes used prose sentences with spaces as keys
    (e.g. 'the parts of the $88.11 step from the earlier run'), unlike structural input keys."""
    return " " in key.strip()


def _carried_source_lines(source: Mapping[str, Any], *, hide_price: bool = False) -> list[str]:
    lines: list[str] = []
    reasons = cast(dict[str, Any], source.get("reasons") or {})
    for key in sorted(reasons):
        if hide_price and "price" in key.lower():
            continue
        if not key.startswith(("base:", "bear:", "bull:")):
            lines.append(f"carried input note {key}: {reasons[key]}")
    for key, text in sorted(cast(dict[str, Any], source.get("missing_facts") or {}).items()):
        if _is_stale_prose_gap(str(key)):
            continue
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
            trend = (
                f" (90d change {val / float(ago) - 1.0:+.1%} [derived])"
                if isinstance(ago, (int, float)) and ago > 0
                else ""
            )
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
    """Cross-check measures, spec historical metrics, company guidance, peers, and own multiples."""
    lines = [
        f"lever {v.key}: {v.label} ({v.unit}; {'' if v.disclosed else 'not '}disclosed by the company)"
        for v in spec.levers
    ]
    lines += [f"not modeled: {text}" for text in spec.not_modeled]

    def _ordered_facts(metric: str) -> list[facts.ResolvedFact]:
        return sorted(
            (
                f
                for f in facts.get(store, ticker, [metric]).facts
                if f.dims == "{}" and f.value is not None and f.period_end <= on
            ),
            key=lambda f: (f.period_end, f.period_type or ""),
        )

    for label, metric in spec.cross_checks:
        found = _ordered_facts(metric)
        by_year: dict[str, facts.ResolvedFact] = {}
        for f in found:
            if f.period_type in ("FY", "Q4"):
                yr = f.period_end[:4]
                if yr not in by_year or f.period_type == "FY":
                    by_year[yr] = f
        annuals = [by_year[yr] for yr in sorted(by_year)][-3:]
        picked_map = {(f.period_end, f.period_type or ""): f for f in (*annuals, *found[-3:])}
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
        lines += [
            f"historical metric, {row_key} ({metric}), {f.period_type or 'period'} {f.period_end}: "
            f"{_fmt_fact_val(float(f.value))} {f.unit or ''} {f.cite}"
            for f in _ordered_facts(metric)[-6:]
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

Put cited source figures ([f:ID]/[s:ID] or {{f:ID}}) in their own sentences; state proposed \
forecast inputs in separate sentences without cite tokens.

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


def _settle(
    store: KernelStore, text: str, *, issuer_id: int | None = None
) -> tuple[str, list[dict[str, str]]]:
    """Render ``{f:id}`` tokens and return ``(rendered_text, failures)`` without sentences."""
    rendered, failures, _ = artifacts.settled(store, text, require_case=False, issuer_id=issuer_id)
    return rendered, [{k: v for k, v in asdict(f).items() if k != "sentence"} for f in failures]


def _gate(store: KernelStore, text: str, *, issuer_id: int | None = None) -> list[dict[str, str]]:
    """The gate's failures on rendered text, without the sentence: withheld prose is not stored."""
    failures, _ = artifacts.check(store, text, require_case=False, issuer_id=issuer_id)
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
    issuer_id: int | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each valid record keyed by the input or lever it explains (its text settled & gated)."""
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
            rendered, failed = _settle(store, str(rec[part]).strip(), issuer_id=issuer_id)
            rendered_texts[part] = rendered
            rec_failed += failed
        if rec_failed:
            why[key] = kept | {"withheld": rec_failed}
            issues.append(f"{name}: withheld by citation gate ({rec_failed[0]['reason']})")
        else:
            why[key] = kept | rendered_texts
    issues += [f"missing record for {f}" for f in needed if f not in fields]
    return why, issues


def _prose(
    store: KernelStore, got: Mapping[str, Any], *, issuer_id: int | None = None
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
            rendered, failed = _settle(store, text.strip(), issuer_id=issuer_id)
            if failed:
                withheld[name] = failed
                issues.append(f"{name}: withheld by citation gate ({failed[0]['reason']})")
            else:
                shown[name] = rendered
    return shown, withheld, issues


def _sbc_issues(
    store: KernelStore, ticker: str, got: Mapping[str, Any], sbc_pct: float, on: str
) -> list[str]:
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
        number = _num(value, bound)
        if number is not None:
            self.changes[key] = repr(number)
        elif value is None:
            self.unproposed.append(key)
        else:
            self.refused[key] = value
        return number


_ABSENT = "no value given"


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


def _read_drivers(
    got: Mapping[str, Any],
    engine: str,
    spec: dcf_drivers.Spec,
    inputs: Mapping[str, Any] | None = None,
    held_owner: Collection[str] = (),
) -> _Read:
    """Each lever of the spec for each case at the anchor years. Also linearly interpolates any
    pre-existing non-anchor year keys (e.g. ``y3``/``y4``/``y6``-``y9``) present in ``inputs``
    (unless owner-overridden) so stale intermediate years never leave cliffs behind."""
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
            assert lever is not None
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
            anchor_eff: list[tuple[float | None, bool, bool]] = []
            for year, at in zip(lever.anchors, years, strict=True):
                a_key = f"{key}:y{year}"
                taken = out.take(a_key, at, bound)
                cur = inputs.get(a_key) if inputs is not None else None
                cur_num = (
                    float(cur)
                    if isinstance(cur, (int, float)) and not isinstance(cur, bool)
                    else None
                )
                if inputs is not None and a_key in held_owner:
                    eff = cur_num if cur_num is not None else taken
                elif taken is not None:
                    eff = taken
                else:
                    eff = cur_num
                changed = eff is not None and (cur_num is None or eff != cur_num)
                anchor_eff.append((eff, changed, taken is not None))
            if inputs is not None:
                for (a, b), ((low, low_chg, low_prop), (high, high_chg, high_prop)) in zip(
                    pairwise(lever.anchors), pairwise(anchor_eff), strict=True
                ):
                    if low is None or high is None:
                        continue
                    lo_b, hi_b = min(low, high), max(low, high)
                    for mid_y in range(a + 1, b):
                        mid_key = f"{key}:y{mid_y}"
                        if mid_key in inputs and mid_key not in held_owner:
                            mid_raw = inputs.get(mid_key)
                            mid_num = (
                                float(mid_raw)
                                if isinstance(mid_raw, (int, float))
                                and not isinstance(mid_raw, bool)
                                else None
                            )
                            out_of_band = mid_num is not None and (
                                mid_num < lo_b - 1e-9 or mid_num > hi_b + 1e-9
                            )
                            if low_chg or high_chg or (low_prop and high_prop and out_of_band):
                                interp = round(low + (high - low) * (mid_y - a) / (b - a), 6)
                                out.changes[mid_key] = repr(interp)
    return out


def _conflicts(
    store: KernelStore,
    got: Mapping[str, Any],
    changes: Mapping[str, str],
    inputs: Mapping[str, Any],
    source: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    *,
    issuer_id: int | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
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
        rendered, failed = _settle(store, text.strip(), issuer_id=issuer_id)
        if failed:
            entry |= {"withheld": failed}
            issues.append(
                f"owner conflict {key}: withheld by citation gate ({failed[0]['reason']})"
            )
        else:
            entry |= {"conflict": rendered}
    return out, issues


def _driver_sbc_issues(
    store: KernelStore, ticker: str, preview: Mapping[str, Any], on: str
) -> list[str]:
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
        "- Do NOT solve backward to market price or to the prior DCF value. Revise levers ONLY to "
        "fix a factual or internal-consistency defect (e.g. non_monotonic_levers, "
        "bear_implied_g_above_base, negative_cash_floor, implied_q4, or terminal economics). "
        'Explain any lever change in "revision_reason"; otherwise set it to null and keep Pass 1 levers.\n'
        '- Lead "narrative" and "reasoning" with rank 1 in largest_judgments_per_share (preserve '
        "exact rank ordering), cite upside_to_exit_multiple_ratio (when present) vs live price, note bridge "
        "direction vs prior run ([s:ID]), and cite current_ev_ebitda / implied_exit_pe vs peer "
        "multiples (implied_exit_pe is on paid-out GAAP post-SBC net income per "
        "implied_exit_pe_basis — NEVER compare it directly to non-GAAP consensus peer forward "
        "P/Es without stating the SBC gap). Follow terminal_checks.cross_check_formula when "
        "explaining cross_check_value. If you revise any lever in Pass 2, describe qualitative "
        "direction rather than quoting superseded Pass 1 dollar outputs.\n"
        "- Whenever a cited guidance row states a range (e.g. $52.3B-$54.3B), state the full "
        "range rather than quoting only the low end as a point figure.\n"
        '- In "consensus_comparison", cover BOTH revenue and EPS using consensus [s:ID] cites '
        "(label non_gaap_eps vs gaap_eps accurately).\n"
        '- Explain every open REVIEW flag in "review_reasons" '
        f"(required keys if still triggered: {flags_line}).\n"
        "- Length caps: narrative/reasoning <= 3500 (max 4000), consensus_comparison <= 2500, "
        "anchor <= 650 (max 800), counter_argument <= 500, observable <= 350, review_reasons <= 600.\n"
        "- Citations: put cited [f:ID]/[s:ID] or {f:ID} figures in their own sentences; state "
        "proposed inputs and preview/derived directions in separate sentences without cite tokens.\n\n"
        f"<pass1_proposal>\n{json.dumps(pass1_got, indent=1)}\n</pass1_proposal>\n\n"
        f"<computed_diagnostics>\n{json.dumps(diagnostics, indent=1)}\n</computed_diagnostics>\n\n"
        "Return ONLY one JSON object with the same keys as Pass 1 plus:\n"
        '  "revision_reason": null or "short explanation of any lever consistency fix",\n'
        '  "review_reasons": {"<flag_key>": "business explanation"}\n\n'
        f"Reference Pass 1 context:\n{first_prompt}"
    )


def _needs_prose_reconcile(
    got2: Mapping[str, Any],
    before_valued: Mapping[str, Any],
    after_valued: Mapping[str, Any],
    after_flags: Sequence[str],
) -> bool:
    """Whether Pass-2 prose quotes a superseded Pass-1 fair value or misses a post-Pass-2 flag."""
    raw_rr = got2.get("review_reasons")
    explained: set[str] = (
        {str(k) for k in cast(dict[str, Any], raw_rr)} if isinstance(raw_rr, dict) else set()
    )
    if any(flag not in explained for flag in after_flags):
        return True
    prose_blob = " ".join(
        str(got2.get(k) or "") for k in ("narrative", "reasoning", "consensus_comparison")
    )
    for case in ("bear", "base", "bull"):
        b_v, a_v = before_valued.get(case), after_valued.get(case)
        if (
            isinstance(b_v, (int, float))
            and isinstance(a_v, (int, float))
            and abs(float(b_v) - float(a_v)) >= 0.05
        ):
            for tok in (f"{float(b_v):.2f}", f"{float(b_v):,.2f}"):
                if tok in prose_blob:
                    return True
    return False


def _reconcile_prose_prompt(
    ticker: str,
    revised_keys: Sequence[str],
    pass2_got: Mapping[str, Any],
    final_diagnostics: Mapping[str, Any],
    final_flags: Sequence[str],
) -> str:
    """Compact prose-only reconciliation after Pass 2 edits levers so narrative/reasoning/
    review_reasons cite the FINAL post-Pass-2 diagnostics rather than superseded Pass-1 outputs."""
    current_prose = {
        k: pass2_got.get(k)
        for k in (
            "narrative",
            "reasoning",
            "consensus_comparison",
            "revision_reason",
            "review_reasons",
        )
        if pass2_got.get(k) is not None
    }
    flags_line = ", ".join(f'"{k}"' for k in final_flags) if final_flags else "none"
    return (
        f"You are reconciling ONLY the prose summaries for {ticker} after Pass 2 revised levers "
        f"{list(revised_keys)}. Do NOT change any numeric levers or assumption_records.\n"
        "Update ONLY narrative, reasoning, consensus_comparison, revision_reason, and "
        "review_reasons so every fair value, upside ratio, sensitivity rank, Gordon cross-check, "
        "implied exit P/E, and open REVIEW flag matches <final_diagnostics> exactly.\n"
        f"- Required review_reasons keys for open flags: {flags_line}.\n"
        "- Preserve all valid [f:ID]/[s:ID]/[p:ID] cite tokens; state model outputs/derived "
        "directions in separate sentences without cite tokens.\n"
        "- Respect length caps: narrative/reasoning <= 3500, consensus_comparison <= 2500, "
        "revision_reason/review_reasons <= 600.\n\n"
        f"<current_prose>\n{json.dumps(current_prose, indent=1)}\n</current_prose>\n\n"
        f"<final_diagnostics>\n{json.dumps(final_diagnostics, indent=1)}\n</final_diagnostics>\n\n"
        "Return ONLY a JSON object containing ONLY those updated prose keys."
    )


def _review_issues(
    store: KernelStore,
    got: Mapping[str, Any],
    review_flags: Sequence[str],
    *,
    revised_levers: Sequence[str] = (),
    issuer_id: int | None = None,
) -> tuple[dict[str, str], str | None, list[str]]:
    open_set = set(review_flags)
    raw = got.get("review_reasons")
    kept: dict[str, str] = {}
    issues: list[str] = []
    if isinstance(raw, dict):
        for k, v in cast(dict[str, Any], raw).items():
            key = str(k)
            if key not in open_set:
                continue
            if not isinstance(v, str) or not v.strip() or len(v.strip()) > REVIEW_TEXT:
                issues.append(
                    f"review_reasons.{key} is empty or longer than {REVIEW_TEXT} characters"
                )
                continue
            rendered, failed = _settle(store, v.strip(), issuer_id=issuer_id)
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
        elif len(rev_reason.strip()) > REVIEW_TEXT:
            issues.append(f"revision_reason is longer than {REVIEW_TEXT} characters")
        else:
            rev_text, failed_rev = _settle(store, rev_reason.strip(), issuer_id=issuer_id)
            if failed_rev:
                first_f = failed_rev[0]
                issues.append(
                    f"revision_reason failed gate: {first_f['reason']} on {first_f['figure']!r}"
                )
            else:
                rendered_rev = rev_text
    elif (
        isinstance(rev_reason, str)
        and rev_reason.strip()
        and len(rev_reason.strip()) <= REVIEW_TEXT
    ):
        rev_text, failed_rev = _settle(store, rev_reason.strip(), issuer_id=issuer_id)
        if not failed_rev:
            rendered_rev = rev_text
    return kept, rendered_rev, issues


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
    issuer_id: int | None = None,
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
            store, got, review_flags, revised_levers=revised_levers, issuer_id=issuer_id
        )
        issues += rev_issues
    if spec is None:
        names = dcf.segments(inputs)
        method = str(changes.get("terminal_method", inputs.get("terminal_method")))
        terminal = "exit_multiple" if method == "Exit multiple" else "terminal_growth_g"
        needed = [f"segments.{s}.near_term_growth" for s in names]
        needed += ["near_term_op_margin", "terminal_op_margin", terminal]
        why, wrong = _records(
            store, got, lambda name: _key(name, names), needed, issuer_id=issuer_id
        )
        issues += wrong
        issues += _sbc_issues(store, ticker, got, float(inputs.get("near_sbc_pct", 0.0)), on)
        issues += _gaap_issues(store, ticker, inputs, on)
    else:
        levers = [v.key for v in spec.levers]
        why, wrong = _records(
            store, got, {k: k for k in levers}.get, levers, driver=True, issuer_id=issuer_id
        )
        issues += wrong + _driver_sbc_issues(store, ticker, preview, on)
    shown, withheld, prose_issues = _prose(store, got, issuer_id=issuer_id)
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
    When ``review=True``, runs a 2-pass blind-levers -> computed-diagnostics -> review pass."""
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
    issuer_id = store.issuer_id(ticker)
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
    asked = (
        prompt(ticker, text, dcf.segments(inputs))
        if spec is None
        else driver_prompt(ticker, text, engine, spec)
    )
    try:
        outcome: llm.Completion | llm.LLMError = complete(asked)
    except llm.LLMError as error:
        outcome = error
    llm.record(store, outcome, ticker=ticker, purpose=PURPOSE, prompt=asked)
    if isinstance(outcome, llm.LLMError):
        raise dcf.DcfError(f"assumption pass failed: {outcome.reason}")
    got = _parse(outcome.text)
    final_prompt = asked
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
            rd = _read_drivers(candidate, engine, spec, inputs=inputs, held_owner=held_owner)
        moved = {k: v for k, v in rd.changes.items() if str(inputs.get(k)) != v}
        confs, iss = _conflicts(store, candidate, moved, inputs, source, spec, issuer_id=issuer_id)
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
            diagnostics, review_flags = dcf_diagnostics.compute(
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
            audit = {
                "before_preview": before_valued,
                "after_preview": valued,
                "revised_levers": revised_keys,
                "revision_reason": None,
                "passes": pass_provenance,
            }
            if preview and "error" not in valued:
                if revised_keys:
                    preview_inputs2 = cast(dict[str, Any], preview["inputs"])
                    diagnostics, review_flags = dcf_diagnostics.compute(
                        store, ticker, engine, base, preview_inputs2, preview, spec, on
                    )
                    if _needs_prose_reconcile(got2, before_valued, valued, review_flags):
                        rec_prompt = _reconcile_prose_prompt(
                            ticker, revised_keys, got2, diagnostics, review_flags
                        )
                        try:
                            rec_out: llm.Completion | llm.LLMError = complete(rec_prompt)
                        except llm.LLMError as error:
                            rec_out = error
                        llm.record(
                            store,
                            rec_out,
                            ticker=ticker,
                            purpose=f"{PURPOSE}_reconcile",
                            prompt=rec_prompt,
                        )
                        rec_status = "error"
                        if not isinstance(rec_out, llm.LLMError):
                            try:
                                rec_got = _parse(rec_out.text)
                            except dcf.DcfError:
                                rec_got = {}
                            if rec_got:
                                candidate = dict(got2)
                                for k in (
                                    "narrative",
                                    "reasoning",
                                    "consensus_comparison",
                                    "revision_reason",
                                ):
                                    if isinstance(rec_got.get(k), str) and str(rec_got[k]).strip():
                                        candidate[k] = rec_got[k]
                                raw_rec_rr = rec_got.get("review_reasons")
                                if isinstance(raw_rec_rr, dict):
                                    old_rr = (
                                        dict(cast(dict[str, Any], got2["review_reasons"]))
                                        if isinstance(got2.get("review_reasons"), dict)
                                        else {}
                                    )
                                    merged_rr = {
                                        **old_rr,
                                        **{
                                            str(rk): str(rv)
                                            for rk, rv in cast(dict[str, Any], raw_rec_rr).items()
                                            if str(rk) in review_flags
                                            and isinstance(rv, str)
                                            and rv.strip()
                                        },
                                    }
                                    candidate["review_reasons"] = merged_rr
                                # Gate-check candidate before adopting; fall back to Pass-2 prose on regression
                                _, _, base_wh, _, _, _, base_ti = _gate_text(
                                    store,
                                    ticker,
                                    got2,
                                    inputs,
                                    changes,
                                    preview,
                                    spec,
                                    review_flags,
                                    on,
                                    is_review=True,
                                    revised_levers=revised_keys,
                                    issuer_id=issuer_id,
                                )
                                _, _, cand_wh, _, _, _, cand_ti = _gate_text(
                                    store,
                                    ticker,
                                    candidate,
                                    inputs,
                                    changes,
                                    preview,
                                    spec,
                                    review_flags,
                                    on,
                                    is_review=True,
                                    revised_levers=revised_keys,
                                    issuer_id=issuer_id,
                                )
                                if len(cand_wh) <= len(base_wh) and len(cand_ti) <= len(base_ti):
                                    got2 = candidate
                                    rec_status = "applied"
                                else:
                                    rec_status = "rejected"
                            pass_provenance["pass2_reconcile"] = {
                                "model": rec_out.model,
                                "status": rec_status,
                                "prompt_sha256": hashlib.sha256(rec_prompt.encode()).hexdigest(),
                            }
                        else:
                            pass_provenance["pass2_reconcile"] = {
                                "model": rec_out.model,
                                "status": "error",
                                "prompt_sha256": hashlib.sha256(rec_prompt.encode()).hexdigest(),
                            }
            else:
                diagnostics = {}
                review_flags = []
                issues.append(f"Pass 2 preview failed: {valued.get('error', 'unknown')}")
            got = got2
            outcome = outcome2
            final_prompt = pass2_prompt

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
        issuer_id=issuer_id,
    )
    # Lean 1-shot text-only gate repair when review=True hits a stray uncited_figure or withheld field
    withheld_rec_fields = {
        str(v.get("field") or k): cast(list[dict[str, str]], v["withheld"])
        for k, v in why.items()
        if isinstance(v.get("withheld"), list)
    }
    rev_failed = any(i.startswith(("review_reasons.", "revision_reason ")) for i in text_issues)
    if review and audit and (withheld or withheld_rec_fields or rev_failed):
        failing_prose = set(withheld)
        failing_rr = {
            i.split(".", 1)[1].split(" ", 1)[0]
            for i in text_issues
            if i.startswith("review_reasons.")
        }
        repair_rev = any(i.startswith("revision_reason ") for i in text_issues)
        failing_recs: list[dict[str, Any]] = []
        raw_recs_obj = got.get("assumption_records")
        if isinstance(raw_recs_obj, list):
            for rec_item in cast(list[object], raw_recs_obj):
                if isinstance(rec_item, dict):
                    rec_d = cast(dict[str, Any], rec_item)
                    if str(rec_d.get("field") or "") in withheld_rec_fields:
                        failing_recs.append(rec_d)
        rep_payload: dict[str, Any] = {
            "failing_prose": {k: got.get(k) for k in sorted(failing_prose)},
            "failing_review_reasons": {
                k: cast(dict[str, Any], got.get("review_reasons") or {}).get(k)
                for k in sorted(failing_rr)
            },
            "failing_revision_reason": got.get("revision_reason") if repair_rev else None,
            "failing_records": failing_recs,
            "failures": {
                "withheld_prose": dict(withheld),
                "withheld_records": withheld_rec_fields,
                "text_issues": [
                    i for i in text_issues if i.startswith(("review_reasons.", "revision_reason "))
                ],
            },
        }
        rep_prompt = (
            f"Repair ONLY the failing citation-gate text fields below for {ticker}. "
            "Do NOT alter any numeric levers, anchor_class, or confidence values. "
            "Every numeric digit in a sentence must match a stored [f:ID] or [s:ID] cite in that "
            "same sentence; rewrite uncited digits (like Year 1 or model-derived numbers) in words "
            "(e.g. 'first forecast year', 'mid-horizon') or cite the stored row.\n\n"
            f"<repair_input>\n{json.dumps(rep_payload, indent=1)}\n</repair_input>\n\n"
            "Return ONLY one JSON object with optional keys: prose (dict), review_reasons (dict), "
            "revision_reason (str or null), repaired_records (list of record dicts for failing fields)."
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
                fixed = _parse(rep_out.text)
                cand = dict(got)
                if isinstance(fixed.get("prose"), dict):
                    for k in failing_prose:
                        nv = cast(dict[str, Any], fixed["prose"]).get(k)
                        if isinstance(nv, str) and nv.strip():
                            cand[k] = nv
                if failing_rr and isinstance(fixed.get("review_reasons"), dict):
                    rr_new = dict(cast(dict[str, Any], got.get("review_reasons") or {}))
                    for k in failing_rr:
                        nv = cast(dict[str, Any], fixed["review_reasons"]).get(k)
                        if isinstance(nv, str) and nv.strip():
                            rr_new[k] = nv
                    cand["review_reasons"] = rr_new
                if repair_rev and isinstance(fixed.get("revision_reason"), str):
                    cand["revision_reason"] = fixed["revision_reason"]
                if withheld_rec_fields and isinstance(fixed.get("repaired_records"), list):
                    by_f: dict[str, dict[str, Any]] = {}
                    for r_item in cast(list[object], fixed["repaired_records"]):
                        if isinstance(r_item, dict):
                            rd = cast(dict[str, Any], r_item)
                            fld_s = str(rd.get("field") or "")
                            if fld_s in withheld_rec_fields:
                                by_f[fld_s] = rd
                    updated_recs: list[object] = []
                    for item in cast(list[object], got.get("assumption_records") or []):
                        if isinstance(item, dict):
                            rec_c = dict(cast(dict[str, Any], item))
                            fld_c = str(rec_c.get("field") or "")
                            if fld_c in by_f:
                                for tk in RECORD_TEXT:
                                    nv_t: Any = by_f[fld_c].get(tk)
                                    if isinstance(nv_t, str) and nv_t.strip():
                                        rec_c[tk] = nv_t
                            updated_recs.append(rec_c)
                        else:
                            updated_recs.append(item)
                    cand["assumption_records"] = updated_recs
                c_why, c_shown, c_w, c_rr, c_rev, c_pi, c_ti = _gate_text(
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
                    issuer_id=issuer_id,
                )
                c_w_recs = sum(1 for v in c_why.values() if isinstance(v.get("withheld"), list))
                before_bad = (
                    len(withheld) + len(withheld_rec_fields) + len(prose_issues) + len(text_issues)
                )
                after_bad = len(c_w) + c_w_recs + len(c_pi) + len(c_ti)
                if after_bad < before_bad:
                    got = cand
                    (
                        why,
                        shown,
                        withheld,
                        review_reasons,
                        rendered_rev,
                        prose_issues,
                        text_issues,
                    ) = (
                        c_why,
                        c_shown,
                        c_w,
                        c_rr,
                        c_rev,
                        c_pi,
                        c_ti,
                    )
            except dcf.DcfError:
                pass
    if audit:
        audit["revision_reason"] = rendered_rev
    out: dict[str, Any] = {
        "from_run": f"[s:{base['id']}]",
        "changes": changes,
        "why": why,
        "refused": read.refused,
        "unproposed": read.unproposed,
        "conflicts": conflicts,
        "prose": shown,
        "withheld": withheld,
        "record_issues": prose_issues + issues + text_issues,
        "preview": valued,
        **checks,
        "label": "analyst inference: a model proposal for the owner to review, not saved",
        "model": outcome.model,
        "prompt_sha256": hashlib.sha256(final_prompt.encode()).hexdigest(),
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
    """Store a reviewed proposal atomically as a new run of the run it was made from.
    Fails closed on any withheld or missing required prose/record, re-gates every released
    text against ``issuer_id``, propagates ``price_cite``, and enforces ``dcf_check.check_run``
    inside the unified ``dcf.edit``/``dcf.save`` savepoint."""
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        base = dcf.latest(store, ticker)
        if base is None or proposal.get("from_run") != f"[s:{base['id']}]":
            raise dcf.DcfError(f"{ticker}: the run changed since this proposal; run the pass again")
        if proposal.get("record_issues"):
            raise dcf.DcfError(
                f"{ticker}: the proposal cannot be saved: {proposal['record_issues']}"
            )
        base_detail = json.loads(base["detail_json"])
        base_inputs = cast(dict[str, Any], base_detail.get("inputs") or {})
        base_source = cast(dict[str, Any], base_detail.get("source") or {})
        edits = cast(dict[str, Any], proposal.get("changes") or {})
        if not edits:
            raise dcf.DcfError(f"{ticker}: the proposal changes no input")
        held = dcf.owned(base_source)
        kept = {str(k): v for k, v in edits.items() if k in held}
        changes = {str(k): str(v) for k, v in edits.items() if k not in held}
        if not changes:
            raise dcf.DcfError(f"{ticker}: the proposal changes only numbers the owner set")
        withheld = cast(dict[str, Any], proposal.get("withheld") or {})
        if withheld:
            raise dcf.DcfError(
                f"{ticker}: proposal has withheld prose: {', '.join(sorted(withheld))}"
            )
        prose = cast(dict[str, Any], proposal.get("prose") or {})
        why = cast(dict[str, dict[str, Any]], proposal.get("why") or {})
        is_full_proposal = bool(set(proposal) - {"from_run", "changes"})
        if is_full_proposal:
            missing_prose = [k for k in PROSE if not str(prose.get(k) or "").strip()]
            if missing_prose:
                raise dcf.DcfError(
                    f"{ticker}: proposal is missing required prose: {', '.join(missing_prose)}"
                )
            engine = str(base_detail.get("engine") or "")
            if engine == "fcff":
                names = dcf.segments(base_inputs)
                method = str(changes.get("terminal_method", base_inputs.get("terminal_method")))
                terminal = "exit_multiple" if method == "Exit multiple" else "terminal_growth_g"
                needed_keys = [
                    *(f"seg:{s}:near" for s in names),
                    "near_op_margin",
                    "terminal_op_margin",
                    terminal,
                ]
            elif engine in dcf_drivers.ENGINES:
                spec = dcf_drivers.load_spec(issuers.kernel_ticker(ticker))
                needed_keys = [v.key for v in spec.levers] if spec is not None else []
            else:
                needed_keys = []
            missing_records = [k for k in needed_keys if k not in why]
            if missing_records:
                raise dcf.DcfError(
                    f"{ticker}: proposal is missing required records: {', '.join(missing_records)}"
                )
        bad_records = [
            k
            for k, rec in why.items()
            if rec.get("withheld") or any(not str(rec.get(n) or "").strip() for n in RECORD_TEXT)
        ]
        if bad_records:
            raise dcf.DcfError(
                f"{ticker}: proposal has withheld or incomplete records: {', '.join(sorted(bad_records))}"
            )
        conflicts = cast(dict[str, dict[str, Any]], proposal.get("conflicts") or {})
        withheld_conflicts = [k for k, c in conflicts.items() if c.get("withheld")]
        if withheld_conflicts:
            raise dcf.DcfError(
                f"{ticker}: proposal has withheld owner conflicts: {', '.join(sorted(withheld_conflicts))}"
            )
        synced = cast(dict[str, Any], proposal.get("synced_changes") or {})
        for k, v in synced.items():
            if k not in held and k not in changes:
                changes[str(k)] = str(v)
        review_flags = cast(list[str], proposal.get("review_flags") or [])
        review_reasons = cast(dict[str, str], proposal.get("review_reasons") or {})
        missing_flags = [f for f in review_flags if not str(review_reasons.get(f) or "").strip()]
        if missing_flags:
            raise dcf.DcfError(
                f"{ticker}: open REVIEW flags lack explanations: {', '.join(missing_flags)}"
            )
        audit = cast(dict[str, Any], proposal.get("audit") or {})
        rev_reason = audit.get("revision_reason")
        if audit.get("revised_levers") and (
            not isinstance(rev_reason, str) or not rev_reason.strip()
        ):
            raise dcf.DcfError(f"{ticker}: Pass 2 revised levers without a revision_reason")
        texts = [str(v) for k, v in prose.items() if k in PROSE] + [
            str(r[n]) for r in why.values() for n in RECORD_TEXT if n in r
        ]
        texts += [str(c["conflict"]) for c in conflicts.values() if "conflict" in c]
        texts += [str(v) for v in review_reasons.values()]
        if isinstance(rev_reason, str) and rev_reason.strip():
            texts.append(rev_reason.strip())
        issuer_id = store.issuer_id(ticker)
        if any(_gate(store, text, issuer_id=issuer_id) for text in texts):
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
        # Drop stale run-specific prose missing_facts carried from superseded runs (keep structural keys)
        old_missing = base_source.get("missing_facts")
        if isinstance(old_missing, dict):
            old_missing_map = cast(dict[str, Any], old_missing)
            kept_missing = {
                str(k): str(v)
                for k, v in old_missing_map.items()
                if not _is_stale_prose_gap(str(k))
            }
            if len(kept_missing) != len(old_missing_map):
                edit_note["missing_facts"] = kept_missing
        sync_reasons = cast(dict[str, str], proposal.get("sync_reasons") or {})
        if sync_reasons:
            edit_note["reasons"] = dict(sync_reasons)
        sync_price_cite = (
            str(proposal["sync_price_cite"]) if proposal.get("sync_price_cite") else None
        )
        row = cast(
            sqlite3.Row,
            dcf.edit(
                store,
                ticker,
                changes,
                on=on,
                note=edit_note,
                price_cite=sync_price_cite,
                enforce_gate=True,
            ),
        )
    except Exception:
        if own and store.in_transaction:
            store.rollback()
        raise
    if own and store.in_transaction:
        store.commit()
    return row
